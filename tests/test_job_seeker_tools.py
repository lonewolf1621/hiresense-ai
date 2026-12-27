"""Job-seeker tools: before/after re-score, one CV vs several jobs, PDF report."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

APP_FILE = str(Path(__file__).resolve().parent.parent / "streamlit_app.py")


@pytest.fixture
def app_test(monkeypatch):
    """The Streamlit app with its API calls answered in-process by the real API."""
    import requests
    from streamlit.testing.v1 import AppTest
    from app.main import app

    api = TestClient(app)

    class Resp:
        def __init__(self, r):
            self.status_code, self.text, self._r = r.status_code, r.text, r

        def json(self):
            return self._r.json()

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]   # http://host:8000/api/match -> /api/match
        return Resp(api.post(path, json=json))

    class Empty:
        status_code, text = 200, ""

        def json(self):
            return {}

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", lambda *a, **k: Empty())
    return AppTest.from_file(APP_FILE).run(timeout=60)


def _area(at, key):
    return next(x for x in at.text_area if x.key == key)


def test_before_after_shows_change_for_same_job(app_test):
    at = app_test
    at.button(key="match_sample_btn").click().run(timeout=60)
    at.button(key="match_btn").click().run(timeout=60)
    assert not at.exception
    first = at.session_state["match_result"]["match_score"]
    assert "match_delta" not in at.session_state

    cv = _area(at, "match_cv_text")
    cv.input(cv.value + "\nRan data quality checks and built data visualisation in Tableau.").run(timeout=60)
    at.button(key="match_btn").click().run(timeout=60)
    assert not at.exception
    delta = at.session_state["match_delta"]
    assert {"data quality", "data visualisation"} <= set(delta["gained"])
    assert at.session_state["match_result"]["match_score"] >= first
    assert any("Compared with your previous CV" in i.value for i in at.info)
    assert "pts vs your previous CV" in at.metric[0].delta


def test_new_job_resets_before_after(app_test):
    at = app_test
    at.button(key="match_sample_btn").click().run(timeout=60)
    at.button(key="match_btn").click().run(timeout=60)
    jd = _area(at, "jd_single")
    jd.input(jd.value + " Experience with Looker is a plus.").run(timeout=60)
    at.button(key="match_btn").click().run(timeout=60)
    assert "match_delta" not in at.session_state


def test_compare_one_cv_against_several_jobs(app_test):
    at = app_test
    at.radio(key="match_mode").set_value("Compare one CV against several jobs").run(timeout=60)
    at.button(key="cmp_sample_btn").click().run(timeout=60)
    assert "Data Analyst" in _area(at, "cmp_cv").value
    at.button(key="cmp_btn").click().run(timeout=60)
    assert not at.exception
    rows = at.session_state["cmp_result"]
    assert [r["job"] for r in rows][0] == "Data Analyst"
    assert rows[-1]["job"] == "Registered Nurse"
    assert rows[0]["match_score"] > rows[-1]["match_score"]
    table = at.dataframe[0].value
    assert list(table["Rank"]) == [1, 2, 3]


def test_compare_needs_two_jobs(app_test):
    at = app_test
    at.radio(key="match_mode").set_value("Compare one CV against several jobs").run(timeout=60)
    at.button(key="cmp_sample_btn").click().run(timeout=60)
    next(x for x in at.text_area if x.key == "cmp_jd_1").input("").run(timeout=60)
    next(x for x in at.text_area if x.key == "cmp_jd_2").input("").run(timeout=60)
    at.button(key="cmp_btn").click().run(timeout=60)
    assert any("at least two job descriptions" in w.value for w in at.warning)


def test_cv_edits_carry_between_single_and_compare(app_test):
    at = app_test
    at.button(key="match_sample_btn").click().run(timeout=60)
    at.radio(key="match_mode").set_value("Compare one CV against several jobs").run(timeout=60)
    cmp_cv = _area(at, "cmp_cv")
    assert "Power BI" in cmp_cv.value
    cmp_cv.input(cmp_cv.value + "\nAlso mentored two junior analysts.").run(timeout=60)
    at.radio(key="match_mode").set_value("One CV, detailed report").run(timeout=60)
    assert _area(at, "match_cv_text").value.endswith("Also mentored two junior analysts.")
    # the single-mode sample still works after visiting compare mode
    at.radio(key="match_mode").set_value("Compare one CV against several jobs").run(timeout=60)
    at.radio(key="match_mode").set_value("One CV, detailed report").run(timeout=60)
    at.button(key="match_clear_btn").click().run(timeout=60)
    at.button(key="match_sample_btn").click().run(timeout=60)
    assert "Power BI" in _area(at, "match_cv_text").value


def test_pdf_report_is_a_pdf_and_survives_unicode():
    import streamlit_app

    result = {
        "match_score": 0.84, "skill_score": 0.85, "semantic_score": 0.82,
        "score_band": "Strong indicative match", "evidence_confidence": "high",
        "matched_skills": ["python", "power bi"], "missing_skills": ["data quality"],
        "extra_skills": ["pandas"],
        "evidence": [{"requirement": "Python → SQL “pipelines” • dashboards…", "cv_evidence": "Built ETL — 6 hours/week",
                      "strength": "strong", "similarity": 0.8}],
        "suggestions": ["Only if true, name: data quality ≥ 1 year. Ünïcødé ☃ 中文"],
    }
    pdf = streamlit_app.match_report_pdf(result)
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000
