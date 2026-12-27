"""Regression tests for the 2026-12-13 HireSense trust/demo fixes."""
import io
from pathlib import Path
import uuid

import docx

# Absolute path: newer Streamlit resolves AppTest paths against the test file, not the cwd
APP_FILE = str(Path(__file__).resolve().parent.parent / "streamlit_app.py")
from fastapi.testclient import TestClient

from app.main import app
from app.services import matcher

client = TestClient(app)

CV = """Data Analyst with Python, SQL, Excel and Power BI experience.
Built ETL data pipelines and dashboards for stakeholder communication.
Ran A/B testing and statistical analysis with pandas, Tableau and dbt."""

JD = """We need a Data Analyst with Python, SQL, Excel and Power BI.
You will build ETL data pipelines and dashboards for stakeholders.
Experience with A/B testing, statistics, data visualisation and stakeholder communication is required."""


def _auth():
    email = f"r{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/register", json={
        "email": f"  {email}  ", "password": "correct-horse-1", "name": "  Regression User  "})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Regression User"
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_expanded_skill_vocabulary_and_aliases():
    skills = matcher.extract_skills(
        "Power BI, MS Excel, A/B testing, data visualization, stakeholder communication, "
        "ETL data pipelines, Tableau, Looker, dbt, PySpark, Databricks, Azure Data Factory, "
        "AWS S3, Vertex AI and statistics")
    assert {
        "power bi", "excel", "a/b testing", "data visualisation",
        "stakeholder communication", "etl", "data pipelines", "tableau", "looker",
        "dbt", "pyspark", "databricks", "azure data factory", "aws s3",
        "vertex ai", "statistics",
    } <= set(skills)


def test_data_analyst_skills_are_matched_not_claimed_missing():
    result = matcher.match(CV, JD)
    assert {"python", "sql", "excel", "power bi", "etl", "a/b testing"} <= set(result["matched_skills"])
    # "statistical analysis" in the CV satisfies "statistics" in the job (seen on the live sample)
    assert "statistics" in result["matched_skills"] and "statistics" not in result["missing_skills"]
    assert "statistical analysis" not in result.get("extra_skills", [])
    assert result["skill_score"] is not None and result["skill_score"] > 50
    assert result["confidence"] in {"medium", "high"}
    assert result["low_signal"] is False


def test_gibberish_is_low_confidence_and_capped():
    gibberish_cv = "asdf qwer zxcv hjkl uiop nmqw erty dfgh cvbn xswq azsx dcvr fghj"
    gibberish_jd = "zxcv asdf qwer hjkl uiop nmqw erty dfgh cvbn xswq azsx dcvr fghj"
    result = matcher.match(gibberish_cv, gibberish_jd)
    assert result["low_signal"] is True
    assert result["confidence"] == "low"
    assert result["score_band"] == "Low confidence"
    assert result["match_score"] <= 15
    assert all(item["strength"] == "low confidence" for item in result["evidence"])


def test_no_recognised_job_skills_is_explained():
    jd = ("We are looking for a friendly person to join our busy local team and help "
          "customers every day with general duties, teamwork and reliable attendance.")
    result = matcher.match(CV, jd)
    assert result["skill_score"] is None
    assert result["recognised_job_skills"] == 0
    assert "not available" in result["skill_coverage_note"]


def test_evidence_preserves_job_order_and_has_strength():
    jd = """Experience with Python and SQL is required for this engineering role.
You will deploy Docker services on AWS for production customers.
Experience with Kubernetes and Terraform is required for platform work.
You will build React dashboards for internal operations teams."""
    result = matcher.match(CV + "\nBuilt Python and SQL services with Docker on AWS.", jd, top_k=4)
    requirements = [item["requirement"] for item in result["evidence"]]
    positions = [jd.index(req) for req in requirements]
    assert positions == sorted(positions)
    assert all(item["strength"] in {"strong", "partial", "weak", "missing"}
               for item in result["evidence"])


def test_suggestions_do_not_encourage_false_credentials():
    jd = ("We need a Registered Nurse with NMC registration and medication administration "
          "experience to provide patient care in a busy hospital ward every day.")
    result = matcher.match(CV, jd)
    text = " ".join(result["suggestions"]).lower()
    assert "only if this is true" in text
    assert "do not claim qualifications" in text


def test_profile_persists_in_demo_mode():
    headers = _auth()
    payload = {
        "name": "Updated User", "phone": "+44 7000 000000", "experience": 3,
        "skills": ["Python", "Power BI", "Python"], "targetRoles": ["ML Engineer"],
        "targetCities": ["London", "Remote"], "targetCompanies": ["Startup"],
    }
    r = client.put("/api/profile", json=payload, headers=headers)
    assert r.status_code == 200, r.text
    profile = client.get("/api/profile", headers=headers).json()
    assert profile["name"] == "Updated User"
    assert profile["profile"]["experience"] == 3
    assert profile["profile"]["skills"] == ["Python", "Power BI"]
    assert profile["profile"]["targetRoles"] == ["ML Engineer"]
    assert client.put("/api/profile", json={**payload, "experience": 99}, headers=headers).status_code == 422
    assert client.put("/api/profile", json={**payload, "name": "   "}, headers=headers).status_code == 422


def test_resume_upload_list_view_delete_demo_mode():
    headers = _auth()
    r = client.post(
        "/api/resumes/upload", headers=headers,
        data={"name": "Data Analyst CV", "isPrimary": "true"},
        files={"file": ("cv.txt", CV.encode(), "text/plain")})
    assert r.status_code == 200, r.text
    resume = r.json()["resume"]
    assert resume["gcsUrl"] is None
    assert resume["storage"] == "demo-memory"
    assert "Power BI" in resume["text"]

    duplicate = client.post(
        "/api/resumes/upload", headers=headers,
        data={"name": "data analyst cv", "isPrimary": "false"},
        files={"file": ("cv2.txt", CV.encode(), "text/plain")})
    assert duplicate.status_code == 409

    listed = client.get("/api/resumes", headers=headers).json()["resumes"]
    assert [item["id"] for item in listed] == [resume["id"]]
    assert listed[0]["isPrimary"] is True

    assert client.delete(f"/api/resumes/{resume['id']}", headers=headers).status_code == 200
    assert client.get("/api/resumes", headers=headers).json()["resumes"] == []
    assert client.delete(f"/api/resumes/{resume['id']}", headers=headers).status_code == 404


def test_resume_upload_validation_and_docx_tables():
    headers = _auth()
    bad_type = client.post(
        "/api/resumes/upload", headers=headers, data={"name": "Bad"},
        files={"file": ("cv.exe", b"MZ", "application/octet-stream")})
    assert bad_type.status_code == 415

    too_big = client.post(
        "/api/resumes/upload", headers=headers, data={"name": "Big"},
        files={"file": ("cv.txt", b"x" * (5 * 1024 * 1024 + 1), "text/plain")})
    assert too_big.status_code == 413

    document = docx.Document()
    document.add_paragraph("Data Analyst CV with Python and SQL experience for reporting teams.")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Power BI"
    table.rows[0].cells[1].text = "A/B testing"
    buf = io.BytesIO()
    document.save(buf)
    r = client.post(
        "/api/resumes/upload", headers=headers, data={"name": "Table CV"},
        files={"file": ("cv.docx", buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    assert r.status_code == 200, r.text
    assert "Power BI | A/B testing" in r.json()["resume"]["text"]


def test_application_validation_update_delete_and_missing():
    headers = _auth()
    invalid_score = client.post("/api/applications", headers=headers, json={
        "jobId": "job-1", "jobTitle": "ML Engineer", "company": "Acme", "matchScore": 101})
    assert invalid_score.status_code == 422
    invalid_status = client.post("/api/applications", headers=headers, json={
        "jobId": "job-1", "jobTitle": "ML Engineer", "company": "Acme", "status": "Bogus"})
    assert invalid_status.status_code == 422

    created = client.post("/api/applications", headers=headers, json={
        "jobId": "job-1", "jobTitle": "ML Engineer", "company": "Acme",
        "matchScore": 82, "status": "Saved"})
    assert created.status_code == 200, created.text
    app_id = created.json()["application_id"]
    assert client.put(f"/api/applications/{app_id}?status=Interview", headers=headers).status_code == 200
    assert client.put("/api/applications/missing?status=Interview", headers=headers).status_code == 404
    assert client.delete(f"/api/applications/{app_id}", headers=headers).status_code == 200
    assert client.delete(f"/api/applications/{app_id}", headers=headers).status_code == 404


def test_rank_one_file_and_confidence_fields():
    r = client.post("/api/match/rank/files", data={"job_description": JD},
                    files=[("files", ("cv.txt", CV.encode(), "text/plain"))])
    assert r.status_code == 200, r.text
    ranked = r.json()["ranking"][0]
    assert ranked["rank"] == 1
    assert ranked["confidence"] in {"medium", "high"}
    assert ranked["score_band"]


def test_admin_empty_and_invalid_token_rejected(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin-token-" + "x" * 24)
    from app import admin
    admin._failures.clear()
    assert client.get("/api/admin/stats", headers={"X-Admin-Token": ""}).status_code == 401
    admin._failures.clear()
    assert client.get("/api/admin/stats", headers={"X-Admin-Token": "wrong-token-value-123456"}).status_code == 401
    admin._failures.clear()


def test_streamlit_helpers_empty_filter_profile_options_and_logout_state():
    import streamlit_app

    apps = [{"id": "1", "status": "Applied"}, {"id": "2", "status": "Saved"}]
    assert streamlit_app._filtered_applications(apps, "Interview") == []
    assert streamlit_app._filtered_applications(apps, "Saved") == [apps[1]]
    assert "Data Analyst" in streamlit_app.PROFILE_ROLE_OPTIONS
    assert "London" in streamlit_app.PROFILE_CITY_OPTIONS

    state = {
        "visitor_id": "visitor", "api_wake_started": True,
        "site_status": {"maintenance_banner": ""}, "status_checked": 123,
        "flash_message": ("success", "Logged out"), "token": "secret-token",
        "user_id": "u1", "user_name": "Dummy", "admin_token": "admin",
        "job_results": {"jobs": []}, "match_cv_text": "private CV",
        "login_password": "password", "confirm_delete_resume_id": "r1",
    }
    streamlit_app._clear_session_state(state)
    assert state["visitor_id"] == "visitor"
    assert state["flash_message"] == ("success", "Logged out")
    assert state["token"] is None and state["user_id"] is None and state["user_name"] is None
    assert not ({"admin_token", "job_results", "match_cv_text", "login_password",
                 "confirm_delete_resume_id"} & set(state))


def test_streamlit_apptest_sample_clear_and_admin_empty_warning(monkeypatch):
    import requests
    from streamlit.testing.v1 import AppTest

    class FakeResponse:
        status_code = 200

        def json(self):
            return {}

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse())
    at = AppTest.from_file(APP_FILE).run(timeout=30)
    assert not at.exception
    # The name sits above the tabs (always visible); the uptime check waits for "HireSense"
    assert any("HireSense AI" in m.value for m in at.main.markdown)
    assert at.tabs[0].label.startswith("🧠")
    assert {"🔓 Login", "✍️ Register", "Try sample CV + job",
            "Clear CV, job and result", "Unlock"} <= {b.label for b in at.button}

    next(b for b in at.button if b.label == "Try sample CV + job").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["match_uploader_version"] == 1
    assert "Data Analyst" in next(x.value for x in at.text_area if x.key == "match_cv_text")
    assert "Data Analyst" in next(x.value for x in at.text_area if x.key == "jd_single")

    # Switching to rank mode and back keeps both boxes (they used to come back empty)
    at.radio(key="match_mode").set_value("Rank several CVs for one job").run(timeout=30)
    assert "Data Analyst" in next(x.value for x in at.text_area if x.key == "jd_rank")
    assert "Try 3 sample CVs + job" in {b.label for b in at.button}
    at.radio(key="match_mode").set_value("One CV, detailed report").run(timeout=30)
    assert "Data Analyst" in next(x.value for x in at.text_area if x.key == "match_cv_text")
    assert "Data Analyst" in next(x.value for x in at.text_area if x.key == "jd_single")

    next(b for b in at.button if b.label == "Clear CV, job and result").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["match_uploader_version"] == 2
    assert next(x.value for x in at.text_area if x.key == "match_cv_text") == ""
    assert next(x.value for x in at.text_area if x.key == "jd_single") == ""

    next(b for b in at.button if b.label == "Unlock").click().run(timeout=30)
    assert not at.exception
    assert "Enter the admin token." in [w.value for w in at.warning]


def test_prose_nonsense_without_recognised_skills_is_low_evidence_confidence():
    cv = ("The purple kettle dances quietly beside a thoughtful window while "
          "paper clouds gather over the sleepy garden every morning.")
    jd = ("A velvet staircase whispers gently under moonlit bridges as silver "
          "teapots wander through the quiet orchard after midnight.")
    result = matcher.match(cv, jd)
    assert result["recognised_job_skills"] == 0
    assert result["skill_score"] is None
    assert result["low_signal"] is True
    assert result["confidence"] == "low"
    assert result["evidence_confidence"] == "low"
    assert result["score_band"] == "Low confidence"
    assert result["match_score"] <= 15
    assert "no recognised job skills" in " ".join(result["suggestions"]).lower()


def test_weak_real_cv_keeps_evidence_confidence_separate_from_match_quality():
    nurse_cv = ("Registered Nurse with patient care, medication administration, "
                "clinical documentation, safeguarding and ward teamwork experience. "
                "Assessed patients and maintained accurate clinical records every shift.")
    result = matcher.match(nurse_cv, JD)
    assert result["match_score"] < 35
    assert result["evidence_confidence"] in {"medium", "high"}
    assert result["low_signal"] is False


def _minimal_pdf(text):
    """Small valid one-page PDF with extractable text (no extra dependency)."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def test_pdf_resume_upload_list_view_delete_demo_mode():
    headers = _auth()
    pdf = _minimal_pdf("Data Analyst CV Python SQL Power BI Excel A/B testing stakeholder communication")
    r = client.post(
        "/api/resumes/upload", headers=headers,
        data={"name": "PDF Data Analyst CV", "isPrimary": "true"},
        files={"file": ("cv.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    resume = r.json()["resume"]
    assert resume["filename"] == "cv.pdf"
    assert resume["isPrimary"] is True
    assert "Power BI" in resume["text"]
    assert resume["gcsUrl"] is None

    listed = client.get("/api/resumes", headers=headers).json()["resumes"]
    assert [item["id"] for item in listed] == [resume["id"]]
    assert "Power BI" in listed[0]["text"]  # View/preview data path

    assert client.delete(f"/api/resumes/{resume['id']}", headers=headers).status_code == 200
    assert client.get("/api/resumes", headers=headers).json()["resumes"] == []


def test_streamlit_email_auth_cleaning_expander_and_registration_helpers():
    import streamlit_app

    assert streamlit_app._is_valid_email("dummy@example.com")
    assert streamlit_app._is_valid_email(" dummy+test@example.co.uk ")
    assert not streamlit_app._is_valid_email("not-an-email")
    assert not streamlit_app._is_valid_email("dummy@")
    assert not streamlit_app._is_valid_email("dummy@example")

    assert streamlit_app._auth_failure_message(401, "Invalid token", True, "/profile")
    assert streamlit_app._auth_failure_message(401, "Account no longer exists", True, "/applications")
    assert streamlit_app._auth_failure_message(401, "Invalid credentials", True, "/auth/login") is None
    assert streamlit_app._auth_failure_message(401, "Invalid token", False, "/profile") is None
    assert streamlit_app._auth_failure_message(500, "Invalid token", True, "/profile") is None

    cleaned = streamlit_app._clean_job_description(
        "&lt;p&gt;About &amp;amp; role&lt;/p&gt;&lt;ul&gt;&lt;li&gt;SQL&lt;/li&gt;&lt;/ul&gt;"
        "&lt;script&gt;bad()&lt;/script&gt;")
    assert cleaned == "About & role\n\n• SQL"

    state = {}
    assert streamlit_app._job_expanded("job-1", state) is False
    streamlit_app._mark_job_expanded("job-1", state)
    assert streamlit_app._job_expanded("job-1", state) is True
    assert streamlit_app._job_expanded("job-2", state) is False

    key = streamlit_app._registration_attempt_key(" Dummy ", "DUMMY@example.com", " 123 ", "password-1")
    assert key == streamlit_app._registration_attempt_key("dummy", "dummy@example.com", "123", "password-1")
    assert key != streamlit_app._registration_attempt_key("dummy", "dummy@example.com", "123", "password-2")


def test_streamlit_login_invalid_email_is_specific(monkeypatch):
    import requests
    from streamlit.testing.v1 import AppTest

    class FakeResponse:
        status_code = 200

        def json(self):
            return {}

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse())
    at = AppTest.from_file(APP_FILE).run(timeout=30)
    next(x for x in at.text_input if x.key == "login_email").set_value("not-an-email")
    next(x for x in at.text_input if x.key == "login_password").set_value("wrong-password")
    next(b for b in at.button if b.label == "🔓 Login").click().run(timeout=30)
    assert not at.exception
    assert "Enter a valid email address." in [w.value for w in at.warning]


def test_registration_guard_survives_logout_but_expires_and_clears_on_reset():
    import streamlit_app

    state = {"visitor_id": "v", "token": "tok", "user_id": "u", "user_name": "Dummy"}
    streamlit_app._remember_completed_registration(
        state, "Dummy", "dummy@example.com", "123", "password-1", now=1000.0)
    # While signed in, a queued second submission is ignored as already signed in.
    msg = streamlit_app._registration_guard_message(
        state, "Dummy", "dummy@example.com", "123", "password-1", now=1005.0)
    assert msg == "✅ You are already signed in."

    # Explicit logout preserves the guard: a stale Enter-plus-click submit
    # delivered after logout must not reach the API as a duplicate.
    streamlit_app._clear_session_state(state, preserve_registration=True)
    assert state["token"] is None and "registration_guard" in state
    msg = streamlit_app._registration_guard_message(
        state, "Dummy", "DUMMY@example.com", "123", "password-1", now=1010.0)
    assert "already submitted" in msg
    # A different email is a genuine new registration, not guarded.
    assert streamlit_app._registration_guard_message(
        state, "Other", "other@example.com", "", "password-2", now=1010.0) is None
    # After the guard window, the same attempt reaches the API again and gets
    # the clean duplicate message there.
    assert streamlit_app._registration_guard_message(
        state, "Dummy", "dummy@example.com", "123", "password-1",
        now=1000.0 + streamlit_app.REGISTRATION_GUARD_SECONDS + 1) is None
    assert "registration_guard" not in state

    # Expired-token/demo-reset clearing must not preserve the guard, because
    # the account may have been reset and re-registering must be allowed.
    state2 = {"visitor_id": "v", "token": "tok"}
    streamlit_app._remember_completed_registration(
        state2, "Dummy", "dummy@example.com", "", "password-1", now=1000.0)
    streamlit_app._clear_session_state(state2)
    assert "registration_guard" not in state2
    assert streamlit_app._registration_guard_message(
        state2, "Dummy", "dummy@example.com", "", "password-1", now=1005.0) is None


def test_dedupe_jobs_renders_each_advert_once():
    import streamlit_app

    jobs = [
        {"id": "a1", "title": "Data Analyst", "company": "Acme", "location": "London",
         "url": "https://example.com/jobs/1", "fit": "remote_worldwide",
         "description": "short", "salary": ""},
        # Same advert from another feed: different id/url, identical header,
        # local fit and richer fields.
        {"id": "b2", "title": "Data Analyst", "company": "Acme", "location": "London",
         "url": "https://other.example/apply", "fit": "local",
         "description": "a much longer description", "salary": "£50k"},
        # Exact duplicate id.
        {"id": "a1", "title": "Data Analyst", "company": "Acme", "location": "London",
         "url": "https://example.com/jobs/1", "fit": "local", "description": "short"},
        {"id": "c3", "title": "ML Engineer", "company": "Beta", "location": "Remote",
         "url": "https://example.com/jobs/2", "fit": "remote_worldwide",
         "description": "python"},
    ]
    unique = streamlit_app._dedupe_jobs(jobs)
    assert [j["id"] for j in unique] == ["a1", "c3"]
    assert unique[0]["fit"] == "local"                 # local copy preferred
    assert unique[0]["salary"] == "£50k"               # richer fields merged
    assert unique[0]["description"] == "a much longer description"
    assert streamlit_app._dedupe_jobs([]) == []


def test_tracking_response_saved_to_applied_and_no_downgrade():
    import streamlit_app

    job = {"id": "job-1", "title": "Data Analyst", "company": "Acme"}
    state = {}
    flash = streamlit_app._apply_tracking_response(
        state, job, "Saved",
        {"message": "Application saved", "application_id": "app-1",
         "status": "Saved", "updated": False})
    assert state["job_tracking_state"]["job-1"] == "Saved"
    assert state["job_tracking_application_ids"]["job-1"] == "app-1"
    assert flash.startswith("✅ Saved:")

    flash = streamlit_app._apply_tracking_response(
        state, job, "Applied",
        {"message": "Updated to Applied", "application_id": "app-1",
         "status": "Applied", "previous_status": "Saved", "updated": True})
    assert state["job_tracking_state"]["job-1"] == "Applied"
    assert "moved from Saved" in flash

    flash = streamlit_app._apply_tracking_response(
        state, job, "Saved",
        {"message": "Already tracked", "application_id": "app-1",
         "status": "Applied", "updated": False})
    assert state["job_tracking_state"]["job-1"] == "Applied"
    assert "not downgraded" in flash


def test_streamlit_register_double_submit_calls_api_once(monkeypatch):
    import requests
    from streamlit.testing.v1 import AppTest

    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload
            self.text = ""

        def json(self):
            return self._payload

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse({}))

    def fake_request(method, url, json=None, headers=None, timeout=None):
        calls.append((method, url))
        if url.endswith("/auth/register"):
            return FakeResponse({"access_token": "tok", "user_id": "u1", "name": "Dummy"})
        if url.endswith("/applications"):
            return FakeResponse({"applications": [], "statuses": ["Saved", "Applied"]})
        return FakeResponse({})

    monkeypatch.setattr(requests, "request", fake_request)
    at = AppTest.from_file(APP_FILE).run(timeout=30)
    next(x for x in at.text_input if x.key == "reg_name").set_value("Dummy")
    next(x for x in at.text_input if x.key == "reg_email").set_value("dummy@example.com")
    next(x for x in at.text_input if x.key == "reg_password").set_value("password-1")
    register = next(b for b in at.button if b.label == "✍️ Register")
    register.click().click().run(timeout=30)  # Enter + click double-submit
    assert not at.exception
    assert [c for c in calls if c[1].endswith("/auth/register")] == [
        ("POST", "http://localhost:8000/api/auth/register")]
    assert at.session_state["token"] == "tok"
    assert "registration_guard" in at.session_state


def test_streamlit_job_card_save_then_applied_single_card(monkeypatch):
    import requests
    from streamlit.testing.v1 import AppTest

    responses = [
        {"message": "Application saved", "application_id": "app-1",
         "status": "Saved", "updated": False},
        {"message": "Updated to Applied", "application_id": "app-1",
         "status": "Applied", "previous_status": "Saved", "updated": True},
    ]
    calls = []

    class FakeResponse:
        status_code = 200
        text = ""

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    def fake_request(method, url, json=None, headers=None, timeout=None):
        calls.append(json)
        return FakeResponse(responses.pop(0))

    monkeypatch.setattr(requests, "request", fake_request)
    script = """
import streamlit_app
job = {"id": "job-1", "title": "Data Analyst", "company": "Acme",
       "location": "London", "source": "Adzuna", "url": "https://example.com/j",
       "description": "Python SQL Power BI role with stakeholder communication."}
streamlit_app.render_job(job, {}, "Data Analyst CV with Python and SQL experience.")
"""
    at = AppTest.from_string(script).run(timeout=30)
    assert not at.exception
    assert [b.key for b in at.button].count("applied_job-1") == 1

    next(b for b in at.button if b.label == "⭐ Save for later").click().run(timeout=30)
    assert not at.exception
    assert [b.key for b in at.button].count("applied_job-1") == 1  # no duplicate card
    assert at.session_state["job_tracking_state"]["job-1"] == "Saved"
    assert at.session_state["job_tracking_application_ids"]["job-1"] == "app-1"

    next(b for b in at.button if b.label == "✅ Mark as applied").click().run(timeout=30)
    assert not at.exception
    assert [b.key for b in at.button].count("applied_job-1") == 1
    assert at.session_state["job_tracking_state"]["job-1"] == "Applied"
    assert "moved from Saved" in at.session_state["flash_message"][1]
    assert [c["status"] for c in calls] == ["Saved", "Applied"]
