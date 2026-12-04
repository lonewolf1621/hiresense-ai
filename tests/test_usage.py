"""Daily usage history: feature counts, unique visitors, privacy and Firestore saving."""
import pytest
from fastapi.testclient import TestClient
from google.cloud import firestore

from app import admin, usage_store
from app.main import app
from app.usage_store import UsageStore, store

client = TestClient(app)
TOKEN = "test-admin-token-" + "x" * 24
H = {"X-Admin-Token": TOKEN}
CV = "Python developer with FastAPI, SQL and Docker experience. " * 3
JD = "We need a Python developer who knows FastAPI, SQL and Docker. " * 3


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    admin._failures.clear()
    store.reset()
    yield
    store.reset()


def today(**kw):
    return client.get("/api/admin/usage", params={"days": 7}, headers=H, **kw).json()


def test_usage_requires_admin_token():
    assert client.get("/api/admin/usage").status_code == 401


def test_counts_features_and_visitors():
    a, b = {"X-Visitor-Id": "session-aaaa"}, {"X-Visitor-Id": "session-bbbb"}
    assert client.post("/api/match", json={"resume_text": CV, "job_description": JD}, headers=a).status_code == 200
    client.post("/api/match", json={"resume_text": CV, "job_description": JD}, headers=a)
    client.post("/api/match", json={"resume_text": "short", "job_description": "short"}, headers=b)  # 422: not a match
    client.get("/api/status", headers=b)
    u = today()
    day = u["days"][-1]
    assert len(u["days"]) == 7
    assert day["cv_matches"] == 2
    assert day["requests"] == 3                 # the /api/status poll is not a request
    assert day["unique_visitors"] == 2
    assert u["totals"]["visitor_days"] == 2 and u["store"]["backend"].startswith("memory")


def test_signups_and_logins_counted():
    email = "usage-test@example.com"
    client.post("/api/auth/register", json={"email": email, "password": "correct-horse-1", "name": "U"})
    client.post("/api/auth/login", json={"email": email, "password": "correct-horse-1"})
    client.post("/api/auth/login", json={"email": email, "password": "wrong-password-1"})
    day = today()["days"][-1]
    assert day["signups"] == 1 and day["logins"] == 1


def test_health_docs_and_admin_not_counted():
    client.get("/health"); client.get("/"); client.get("/openapi.json")
    client.get("/api/admin/stats", headers=H)
    day = today()["days"][-1]
    assert day["requests"] == 0 and day["unique_visitors"] == 0


def test_visitor_ids_are_hashed_and_rotate_daily():
    h1 = usage_store.visitor_hash("session-aaaa", "2026-01-01")
    assert len(h1) == 16 and "session" not in h1
    assert h1 == usage_store.visitor_hash("session-aaaa", "2026-01-01")
    assert h1 != usage_store.visitor_hash("session-aaaa", "2026-01-02")
    client.get("/api/status", headers={"X-Visitor-Id": "session-secret-1234"})
    assert "session-secret-1234" not in str(store._visitors)


# ------------------------------------------------------------ Firestore saving
class FakeDoc:
    def __init__(self, id_, data):
        self.id, self._d = id_, data

    def to_dict(self):
        return dict(self._d)


class FakeFirestore:
    """Applies Increment / ArrayUnion like Firestore does; can be told to fail."""

    def __init__(self):
        self.docs, self.fail, self.staged = {}, False, []

    def batch(self):
        self.staged = []
        return self

    def collection(self, name):
        return self

    def document(self, id_):
        return id_

    def set(self, id_, data, merge):
        self.staged.append((id_, data))

    def _apply(self, id_, data):
        doc = self.docs.setdefault(id_, {})
        for k, v in data.items():
            if isinstance(v, firestore.Increment):
                doc[k] = doc.get(k, 0) + v.value
            elif isinstance(v, firestore.ArrayUnion):
                doc[k] = sorted(set(doc.get(k, [])) | set(v.values))
            else:
                doc[k] = v

    def commit(self):                      # all-or-nothing, like a real batch
        if self.fail:
            raise RuntimeError("network down")
        for id_, data in self.staged:
            self._apply(id_, data)

    def where(self, *a):
        return self

    def stream(self):
        return [FakeDoc(k, v) for k, v in self.docs.items()]


def test_firestore_flush_keeps_history_across_restart():
    db = FakeFirestore()
    s1 = UsageStore(db)
    s1.record("POST", "/api/jobs/search", 200, "v1")
    s1.record("POST", "/api/jobs/search", 200, "v2")
    s1.flush()
    s1.record("POST", "/api/jobs/search", 200, "v1")   # same visitor again after a save
    s1.flush()
    s2 = UsageStore(db)                                   # "restart": new process, same database
    day = s2.history(1)[0]
    assert day["job_searches"] == 3 and day["requests"] == 3 and day["unique_visitors"] == 2
    assert s1.status()["backend"] == "firestore" and s1.status()["last_error"] is None


def test_failed_save_is_retried_without_losing_counts():
    db = FakeFirestore()
    s = UsageStore(db)
    s.record("POST", "/api/match", 200, "v1")
    db.fail = True
    s.flush()
    assert s.status()["last_error"] and s.history(1)[0]["cv_matches"] == 1
    db.fail = False
    s.flush()
    assert not s._counts and db.docs and s.history(1)[0]["cv_matches"] == 1


def test_bad_credentials_fall_back_to_memory(monkeypatch):
    monkeypatch.setenv("USAGE_FIRESTORE_CREDENTIALS", "{not json")
    assert usage_store._firestore_client() is None
