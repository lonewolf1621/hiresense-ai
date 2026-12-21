"""Job search and application tracking (job feeds are mocked; no network)."""
import uuid

from fastapi.testclient import TestClient

from app.main import app
from app.services import job_feeds

client = TestClient(app)

JOB = {"id": "remotive-abc", "title": "Machine Learning Engineer", "company": "Acme",
       "location": "Remote (UK)", "remote_scope": "UK", "country": "", "remote": True,
       "description": "We need Python, PyTorch and MLOps experience.", "url": "https://example.com/job",
       "source": "Remotive", "posted": "2026-11-20", "salary": "", "tags": ["python"]}


def _token():
    email = f"j{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/register", json={"email": email, "password": "correct-horse-1", "name": "J"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_html_to_text_keeps_structure():
    text = job_feeds.html_to_text("<p>About</p><ul><li>Python</li><li>SQL</li></ul>")
    assert "About" in text and "• Python" in text and "• SQL" in text and "<" not in text


def test_location_filter():
    onsite = {**JOB, "remote": False, "location": "London", "remote_scope": ""}
    assert job_feeds._matches_location(onsite, "london")
    assert not job_feeds._matches_location(onsite, "berlin")
    assert job_feeds._matches_location(JOB, "United Kingdom")          # remote, UK allowed
    assert job_feeds._matches_location(JOB, "")                       # anywhere
    assert not job_feeds._matches_location({**JOB, "remote_scope": "USA only", "location": "Remote (USA only)"}, "uk")


def test_search_survives_a_failing_feed(monkeypatch):
    monkeypatch.setattr(job_feeds, "fetch_remotive", lambda kw: [JOB])
    def boom(kw):
        raise TimeoutError()
    monkeypatch.setattr(job_feeds, "fetch_arbeitnow", boom)
    job_feeds._cache.clear()
    out = job_feeds.search("machine learning", "uk")
    assert out["total"] == 1 and out["sources"]["remotive"]["ok"]
    assert out["sources"]["arbeitnow"] == {"ok": False, "error": "TimeoutError"}


def test_search_endpoint_returns_full_description(monkeypatch):
    monkeypatch.setattr(job_feeds, "search", lambda *a, **k: {"total": 1, "jobs": [JOB], "sources": {}})
    h = _token()
    r = client.post("/api/jobs/search", json={"keyword": "ml", "location": "UK"}, headers=h)
    assert r.status_code == 200 and r.json()["jobs"][0]["description"].startswith("We need")
    assert client.get(f"/api/jobs/{JOB['id']}", headers=h).json()["company"] == "Acme"
    assert client.get("/api/jobs/missing", headers=h).status_code == 404
    assert client.post("/api/jobs/search", json={"keyword": "ml"}).status_code == 401


def test_applications_are_tracked_updated_and_deleted():
    h = _token()
    body = {"jobId": JOB["id"], "jobTitle": JOB["title"], "company": "Acme", "url": JOB["url"]}
    r = client.post("/api/applications", json=body, headers=h)
    assert r.status_code == 200
    aid = r.json()["application_id"]
    assert client.post("/api/applications", json=body, headers=h).json()["message"] == "Already tracked"

    apps = client.get("/api/applications", headers=h).json()["applications"]
    assert len(apps) == 1 and apps[0]["status"] == "Applied" and apps[0]["appliedDate"]

    assert client.put(f"/api/applications/{aid}?status=Interview", headers=h).status_code == 200
    assert client.get("/api/applications", headers=h).json()["applications"][0]["status"] == "Interview"
    assert client.put(f"/api/applications/{aid}?status=Bogus", headers=h).status_code == 422

    other = _token()
    assert client.get("/api/applications", headers=other).json()["applications"] == []

    assert client.delete(f"/api/applications/{aid}", headers=h).status_code == 200
    assert client.get("/api/applications", headers=h).json()["applications"] == []


def test_country_filter_india_and_uk():
    blr = {**JOB, "remote": False, "location": "Bangalore", "remote_scope": ""}
    london = {**JOB, "remote": False, "location": "London", "remote_scope": ""}
    india_remote = {**JOB, "location": "Remote (India)", "remote_scope": "India"}
    assert job_feeds._matches_location(blr, "", "in")
    assert not job_feeds._matches_location(london, "", "in")
    assert job_feeds._matches_location(london, "", "gb")
    assert job_feeds._matches_location(india_remote, "bangalore", "in")
    assert not job_feeds._matches_location(india_remote, "", "gb")


def test_job_site_links_per_country():
    india = {s["name"]: s["url"] for s in job_feeds.job_site_links("data scientist", "Pune", "in")}
    assert {"LinkedIn", "Naukri", "Indeed India", "foundit", "Internshala", "Shine"} <= set(india)
    assert india["Naukri"] == "https://www.naukri.com/data-scientist-jobs-in-pune"
    uk = {s["name"] for s in job_feeds.job_site_links("python", "", "gb")}
    assert {"LinkedIn", "Indeed UK", "Reed", "Totaljobs", "CV-Library"} <= uk
    assert {s["name"] for s in job_feeds.job_site_links("python")} == {"LinkedIn", "Indeed"}


def test_search_needs_only_a_keyword(monkeypatch):
    monkeypatch.setattr(job_feeds, "search", lambda *a, **k: {"total": 0, "jobs": [], "sources": {}})
    assert client.post("/api/jobs/search", json={"keyword": "python"}, headers=_token()).status_code == 200


def test_worldwide_remote_is_labelled_and_local_jobs_come_first(monkeypatch):
    worldwide = {**JOB, "id": "w", "title": "Python Dev", "company": "W", "location": "Remote (Worldwide)",
                 "remote_scope": "Worldwide", "posted": "2026-11-24"}
    amsterdam = {**JOB, "id": "a", "title": "Python Dev", "company": "NL", "location": "Amsterdam",
                 "remote": False, "remote_scope": "", "posted": "2026-11-01"}
    sydney = {**JOB, "id": "s", "title": "Python Dev", "company": "AU", "location": "Sydney",
              "remote": False, "remote_scope": "", "posted": "2026-11-02"}
    monkeypatch.setattr(job_feeds, "fetch_remotive", lambda kw: [worldwide])
    monkeypatch.setattr(job_feeds, "fetch_arbeitnow", lambda kw: [amsterdam, sydney])
    job_feeds._cache.clear()
    nl = job_feeds.search("python", "", country="nl")
    assert [j["company"] for j in nl["jobs"]] == ["NL", "W"]          # local first, then worldwide
    assert nl["jobs"][1]["fit"] == "remote_worldwide"
    assert nl["fit_counts"] == {"local": 1, "remote_country": 0, "remote_worldwide": 1}
    job_feeds._cache.clear()
    au = job_feeds.search("python", "", country="au")
    assert [j["company"] for j in au["jobs"]] == ["AU", "W"]


def test_data_analyst_relevance_gate_drops_unrelated_remotive_titles(monkeypatch):
    titles = [
        "Data Analyst", "Senior Data Analyst", "Analytics Engineer",
        "Business Intelligence Analyst", "Produktspezialist", "Produktmanager",
        "Remote Office Assistant", "Inside Sales Representative",
        "IT Service Desk Analyst", "Freelance Writer",
    ]
    jobs = [{**JOB, "id": f"job-{i}", "title": title, "company": f"Company {i}",
             "location": "Remote (Worldwide)", "remote_scope": "Worldwide",
             "description": "Data analyst role using SQL and Python for reporting.",
             "tags": ["data"], "salary": "35, 3k-52k", "posted": "2026-12-13"}
            for i, title in enumerate(titles)]
    monkeypatch.setattr(job_feeds, "fetch_remotive", lambda kw: jobs)
    monkeypatch.setattr(job_feeds, "fetch_arbeitnow", lambda kw: [])
    job_feeds._cache.clear()
    out = job_feeds.search("Data Analyst", "London", country="gb")
    kept = [j["title"] for j in out["jobs"]]
    assert kept[:2] == ["Data Analyst", "Senior Data Analyst"] or set(kept[:2]) == {
        "Data Analyst", "Senior Data Analyst"}
    assert {"Analytics Engineer", "Business Intelligence Analyst"} <= set(kept)
    assert not ({"Produktspezialist", "Produktmanager", "Remote Office Assistant",
                 "Inside Sales Representative", "IT Service Desk Analyst",
                 "Freelance Writer"} & set(kept))
    assert all(j["salary"] == "" for j in out["jobs"])  # malformed salary omitted
    assert [j["relevance_score"] for j in out["jobs"]] == sorted(
        [j["relevance_score"] for j in out["jobs"]], reverse=True)


def test_salary_normalisation_formats_or_omits():
    assert job_feeds.normalise_salary("35, 3k-52k", "gb") == ""
    assert job_feeds.normalise_salary("$50k - $70k") == "$50k–$70k"
    assert job_feeds.normalise_salary("£35,000-£52,000") == "£35k–£52k"
    assert job_feeds.normalise_salary("35000-52000", "gb") == "£35k–£52k"
    assert job_feeds.normalise_salary(45000, "gb") == "£45k"
    assert job_feeds.normalise_salary("$25 per hour") == "$25/hour"
    assert job_feeds.normalise_salary("Competitive", "gb") == ""
    assert job_feeds.normalise_salary("2026", "gb") == ""  # bare year-like values are not trusted


def test_html_to_text_unescapes_encoded_markup_and_removes_scripts():
    encoded = (
        "&lt;p&gt;About &amp;amp; the role&lt;/p&gt;"
        "&lt;ul&gt;&lt;li&gt;Python &amp;amp; SQL&lt;/li&gt;"
        "&lt;li&gt;Power BI&lt;/li&gt;&lt;/ul&gt;"
        "&lt;script&gt;alert('x')&lt;/script&gt;"
        "&lt;p&gt;Second paragraph&lt;br&gt;Next line&lt;/p&gt;"
    )
    text = job_feeds.html_to_text(encoded)
    assert "About & the role" in text
    assert "• Python & SQL" in text
    assert "• Power BI" in text
    assert "Second paragraph\nNext line" in text
    assert "<p>" not in text and "&lt;" not in text and "alert" not in text

    double_encoded = "&amp;lt;p&amp;gt;Data &amp;amp;amp; Analytics&amp;lt;/p&amp;gt;"
    assert job_feeds.clean_job_description(double_encoded) == "Data & Analytics"


def test_saved_job_transitions_to_applied_and_never_downgrades():
    h = _token()
    body = {"jobId": "saved-then-applied", "jobTitle": "Data Analyst",
            "company": "Acme", "url": "https://example.com/da", "status": "Saved"}
    saved = client.post("/api/applications", json=body, headers=h)
    assert saved.status_code == 200, saved.text
    assert saved.json()["status"] == "Saved" and saved.json()["updated"] is False
    aid = saved.json()["application_id"]

    # Re-saving is idempotent.
    again = client.post("/api/applications", json=body, headers=h).json()
    assert again["message"] == "Already tracked" and again["status"] == "Saved"
    assert again["application_id"] == aid and again["updated"] is False

    # Mark as applied moves the existing Saved record to Applied.
    applied = client.post("/api/applications",
                          json={**body, "status": "Applied", "matchScore": 79},
                          headers=h).json()
    assert applied["message"] == "Updated to Applied"
    assert applied["previous_status"] == "Saved" and applied["status"] == "Applied"
    assert applied["updated"] is True and applied["application_id"] == aid
    apps = client.get("/api/applications", headers=h).json()["applications"]
    assert len(apps) == 1 and apps[0]["status"] == "Applied" and apps[0]["matchScore"] == 79

    # Save after Applied must not downgrade.
    downgrade = client.post("/api/applications", json=body, headers=h).json()
    assert downgrade["message"] == "Already tracked" and downgrade["status"] == "Applied"
    assert client.get("/api/applications", headers=h).json()["applications"][0]["status"] == "Applied"

    # Nor may Save/Mark-as-applied downgrade a later stage.
    assert client.put(f"/api/applications/{aid}?status=Interview", headers=h).status_code == 200
    for status in ("Saved", "Applied"):
        resp = client.post("/api/applications", json={**body, "status": status}, headers=h).json()
        assert resp["status"] == "Interview" and resp["updated"] is False
    assert client.get("/api/applications", headers=h).json()["applications"][0]["status"] == "Interview"
