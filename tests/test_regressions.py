"""Regression tests for the 2026-12-13 HireSense trust/demo fixes."""
import io
import uuid

import docx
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
    at = AppTest.from_file("streamlit_app.py").run(timeout=30)
    assert not at.exception
    assert {"🔓 Login", "✍️ Register", "Try sample CV + job",
            "Clear CV, job and result", "Unlock"} <= {b.label for b in at.button}

    next(b for b in at.button if b.label == "Try sample CV + job").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["match_uploader_version"] == 1
    assert "Data Analyst" in next(x.value for x in at.text_area if x.key == "match_cv_text")
    assert "Data Analyst" in next(x.value for x in at.text_area if x.key == "shared_jd_text")

    next(b for b in at.button if b.label == "Clear CV, job and result").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["match_uploader_version"] == 2
    assert next(x.value for x in at.text_area if x.key == "match_cv_text") == ""
    assert next(x.value for x in at.text_area if x.key == "shared_jd_text") == ""

    next(b for b in at.button if b.label == "Unlock").click().run(timeout=30)
    assert not at.exception
    assert "Enter the admin token." in [w.value for w in at.warning]
