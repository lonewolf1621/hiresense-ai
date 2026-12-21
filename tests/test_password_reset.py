"""Forgot password: emailed 6-digit codes, limits, no account enumeration, sign-out everywhere."""
import uuid

import pytest
from fastapi.testclient import TestClient

from app import admin, password_reset
from app.main import app

client = TestClient(app)
REAL_SEND = password_reset.send_code_email
REQ, CONF = "/api/auth/password-reset/request", "/api/auth/password-reset/confirm"


@pytest.fixture(autouse=True)
def mail(monkeypatch):
    """Capture emails instead of calling Brevo."""
    sent = []
    monkeypatch.setenv("BREVO_API_KEY", "test-key")
    monkeypatch.setenv("EMAIL_FROM", "owner@example.com")
    monkeypatch.setattr(password_reset, "send_code_email", lambda to, name, code: sent.append((to, name, code)))
    password_reset.reset_state()
    yield sent
    password_reset.reset_state()


def _user(password="old-password-1"):
    email = f"r{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/register", json={"email": email, "password": password, "name": "Reset Test"})
    assert r.status_code == 200
    return email, r.json()["access_token"]


def _login(email, password):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def test_full_reset_flow_and_old_sessions_signed_out(mail):
    email, old_token = _user()
    r = client.post(REQ, json={"email": email})
    assert r.status_code == 200 and len(mail) == 1
    to, name, code = mail[0]
    assert to == email and name == "Reset Test" and len(code) == 6 and code.isdigit()
    r = client.post(CONF, json={"email": email, "code": code, "new_password": "new-password-2"})
    assert r.status_code == 200, r.text
    assert _login(email, "old-password-1").status_code == 401
    new_login = _login(email, "new-password-2")
    assert new_login.status_code == 200
    assert client.get("/api/profile", headers={"Authorization": f"Bearer {old_token}"}).status_code == 401
    new_token = new_login.json()["access_token"]
    assert client.get("/api/profile", headers={"Authorization": f"Bearer {new_token}"}).status_code == 200
    # a code works once
    assert client.post(CONF, json={"email": email, "code": code, "new_password": "third-password-3"}).status_code == 400


def test_unknown_email_gets_same_answer_and_no_email(mail):
    known, _ = _user()
    a = client.post(REQ, json={"email": known})
    b = client.post(REQ, json={"email": "nobody-here@example.com"})
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    assert [m[0] for m in mail] == [known]


def test_wrong_codes_limited(mail):
    email, _ = _user()
    client.post(REQ, json={"email": email})
    real = mail[0][2]
    wrong = "000000" if real != "000000" else "111111"
    for i in range(4):
        r = client.post(CONF, json={"email": email, "code": wrong, "new_password": "new-password-2"})
        assert r.status_code == 400 and "tries left" in r.json()["detail"]
    assert "Too many" in client.post(CONF, json={"email": email, "code": wrong,
                                                 "new_password": "new-password-2"}).json()["detail"]
    # the real code no longer works after too many wrong tries
    assert client.post(CONF, json={"email": email, "code": real, "new_password": "new-password-2"}).status_code == 400
    assert _login(email, "old-password-1").status_code == 200


def test_expired_code_rejected(mail, monkeypatch):
    email, _ = _user()
    client.post(REQ, json={"email": email})
    password_reset._codes[email]["expires"] = 0
    r = client.post(CONF, json={"email": email, "code": mail[0][2], "new_password": "new-password-2"})
    assert r.status_code == 400 and "expired" in r.json()["detail"]


def test_requests_rate_limited_per_email(mail):
    email, _ = _user()
    for _ in range(3):
        assert client.post(REQ, json={"email": email}).status_code == 200
    assert client.post(REQ, json={"email": email}).status_code == 429
    assert len(mail) == 3
    # only the newest code works
    if mail[0][2] != mail[2][2]:
        assert client.post(CONF, json={"email": email, "code": mail[0][2], "new_password": "new-password-2"}).status_code == 400
    assert client.post(CONF, json={"email": email, "code": mail[2][2], "new_password": "new-password-2"}).status_code == 200


def test_suspended_account_gets_no_code(mail, monkeypatch):
    token = "test-admin-token-" + "x" * 24
    monkeypatch.setenv("ADMIN_TOKEN", token)
    admin._failures.clear()
    email, _ = _user()
    client.post(f"/api/admin/users/{email}/suspend", headers={"X-Admin-Token": token})
    assert client.post(REQ, json={"email": email}).status_code == 200
    assert mail == []


def test_not_configured_says_so(monkeypatch):
    monkeypatch.delenv("BREVO_API_KEY")
    r = client.post(REQ, json={"email": "anyone@example.com"})
    assert r.status_code == 503 and "isn't set up" in r.json()["detail"]


def test_codes_stored_hashed_and_not_logged(mail):
    email, _ = _user()
    client.post(REQ, json={"email": email})
    code = mail[0][2]
    assert code not in str(password_reset._codes)
    assert code not in str(admin.recent(500, "events"))


def test_brevo_request_shape(monkeypatch):
    """The real sender calls Brevo's API with the verified sender and the code."""
    calls = []

    class R:
        status_code, text = 201, "{}"

    monkeypatch.setenv("BREVO_API_KEY", "k")
    monkeypatch.setenv("EMAIL_FROM", "owner@example.com")
    monkeypatch.setattr(password_reset.requests, "post", lambda url, **kw: calls.append((url, kw)) or R())
    REAL_SEND("u@example.com", "<b>Ann</b>", "123456")
    url, kw = calls[0]
    assert url == "https://api.brevo.com/v3/smtp/email" and kw["headers"]["api-key"] == "k"
    body = kw["json"]
    assert body["sender"]["email"] == "owner@example.com" and body["to"] == [{"email": "u@example.com", "name": "<b>Ann</b>"}]
    assert "123456" in body["htmlContent"] and "<b>Ann</b>" not in body["htmlContent"]


def test_status_says_whether_reset_email_works(monkeypatch):
    """The front end hides the reset form when email isn't configured."""
    assert client.get("/api/status").json()["password_reset_email"] is True     # fixture sets both vars
    monkeypatch.delenv("BREVO_API_KEY")
    assert client.get("/api/status").json()["password_reset_email"] is False
