"""Score explanation, 'strengthen these first', match feedback and rate limits."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import admin, rate_limit
from app.main import app
from app.services import matcher
from app.usage_store import store

client = TestClient(app)
CV = ("Data Analyst with three years of experience in Python, SQL, Excel and Power BI.\n"
      "Built ETL data pipelines and dashboards for stakeholder communication across operations teams.\n"
      "Ran A/B testing and statistical analysis, improving reporting quality and saving 6 hours per week.")
JD = ("We are hiring a Data Analyst with strong Python and SQL experience.\n"
      "You will build ETL data pipelines, Power BI dashboards and Excel reports for stakeholders.\n"
      "Knowledge of Tableau, dbt and data quality checks would be an advantage.\n"
      "You must hold a valid UK driving licence and be willing to travel to client sites.")


# ------------------------------------------------------------ explanation
def test_breakdown_adds_up_to_the_score():
    r = matcher.match(CV, JD)
    b = r["score_breakdown"]
    assert b["skill_weight"] == 0.6 and b["semantic_weight"] == 0.4
    assert abs(b["skill_points"] + b["semantic_points"] - r["match_score"]) <= 0.2
    assert b["job_skills_matched"] == len(r["matched_skills"])
    assert b["job_skills_recognised"] == len(r["matched_skills"]) + len(r["missing_skills"])
    assert b["capped_low_signal"] is False


def test_strengthen_list_names_the_uncovered_requirement():
    todo = matcher.match(CV, JD)["requirements_to_strengthen"]
    assert 1 <= len(todo) <= 3
    licence = next(t for t in todo if "driving licence" in t["requirement"])
    assert licence["strength"] in ("missing", "weak")
    assert all(t["strength"] in ("missing", "weak", "partial") for t in todo)


def test_no_skills_in_job_explains_semantic_only():
    r = matcher.match(CV, "We want a friendly person who enjoys working with others and learning new things every day.")
    b = r["score_breakdown"]
    assert b["skill_points"] is None and b["semantic_weight"] == 1.0
    assert b["capped_low_signal"] is True and r["requirements_to_strengthen"] == []


def test_ui_explanation_text():
    import streamlit_app
    lines = streamlit_app.score_explanation(matcher.match(CV, JD))
    text = " ".join(lines)
    assert "points from skills" in text and "points from evidence" in text and "Total:" in text


# ------------------------------------------------------------ feedback
@pytest.fixture
def fresh(monkeypatch):
    rate_limit.reset()
    store.reset()
    yield
    rate_limit.reset()
    store.reset()


def test_feedback_counts_by_day_without_cv_text(fresh, monkeypatch):
    token = "test-admin-token-" + "x" * 24
    monkeypatch.setenv("ADMIN_TOKEN", token)
    admin._failures.clear()
    for v in ("about_right", "about_right", "too_high"):
        assert client.post("/api/feedback", json={"verdict": v, "score": 84.0}).status_code == 200
    day = client.get("/api/admin/usage", params={"days": 1}, headers={"X-Admin-Token": token}).json()["days"][-1]
    assert day["feedback_about_right"] == 2 and day["feedback_too_high"] == 1 and day["feedback_too_low"] == 0


@pytest.mark.parametrize("body", [{"verdict": "great"}, {"verdict": "too_low", "score": 140},
                                  {"verdict": "too_low", "comment": "x" * 301}])
def test_feedback_validation(fresh, body):
    assert client.post("/api/feedback", json=body).status_code == 422


# ------------------------------------------------------------ rate limits
def test_match_rate_limit_per_visitor(fresh, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MATCH_PER_MINUTE", "3")
    a, b = {"X-Visitor-Id": "visitor-aaaa"}, {"X-Visitor-Id": "visitor-bbbb"}
    body = {"resume_text": CV, "job_description": JD}
    for _ in range(3):
        assert client.post("/api/match", json=body, headers=a).status_code == 200
    r = client.post("/api/match", json=body, headers=a)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert "wait" in r.json()["detail"]
    # another visitor is unaffected, and non-match endpoints are not limited
    assert client.post("/api/match", json=body, headers=b).status_code == 200
    assert client.get("/health", headers=a).status_code == 200


def test_rate_limit_window_slides():
    rate_limit.reset()
    import os
    os.environ["RATE_LIMIT_FEEDBACK_PER_MINUTE"] = "2"
    try:
        assert rate_limit.check("feedback", "v1", now=1000) is None
        assert rate_limit.check("feedback", "v1", now=1001) is None
        wait = rate_limit.check("feedback", "v1", now=1002)
        assert wait == 58
        assert rate_limit.check("feedback", "v1", now=1061) is None   # first hit has left the window
    finally:
        os.environ["RATE_LIMIT_FEEDBACK_PER_MINUTE"] = "100000"
        rate_limit.reset()


def test_group_mapping():
    assert rate_limit.group_for("/api/match") == "match"
    assert rate_limit.group_for("/api/match/rank/files") == "match"
    assert rate_limit.group_for("/api/matchmaker") is None
    assert rate_limit.group_for("/api/feedback") == "feedback"
    assert rate_limit.group_for("/api/auth/login") is None


# ------------------------------------------------------------ UI
def test_ui_strengthen_section_and_feedback_buttons(monkeypatch):
    import requests
    from streamlit.testing.v1 import AppTest

    api = TestClient(app)
    sent = []

    class Resp:
        def __init__(self, r):
            self.status_code, self.text, self._r = r.status_code, r.text, r

        def json(self):
            return self._r.json()

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        return Resp(api.post("/" + url.split("://", 1)[1].split("/", 1)[1], json=json))

    def fake_request(method, url, json=None, headers=None, timeout=None, **kw):
        sent.append((url, json))
        return Resp(api.request(method, "/" + url.split("://", 1)[1].split("/", 1)[1], json=json))

    class Empty:
        status_code, text = 200, ""

        def json(self):
            return {}

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "request", fake_request)
    monkeypatch.setattr(requests, "get", lambda *a, **k: Empty())
    at = AppTest.from_file(str(Path(__file__).resolve().parent.parent / "streamlit_app.py")).run(timeout=60)
    at.button(key="match_sample_btn").click().run(timeout=60)
    at.button(key="match_btn").click().run(timeout=60)
    assert not at.exception
    assert any(e.label == "🧮 Why this score?" for e in at.expander)
    at.button(key="fb_too_low").click().run(timeout=60)
    assert not at.exception
    assert any(u.endswith("/feedback") and j["verdict"] == "too_low" for u, j in sent)
    assert "fb_about_right" not in {b.key for b in at.button}   # one answer per result
    assert any("Thanks" in c.value for c in at.caption)
