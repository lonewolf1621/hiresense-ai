"""Required vs nice-to-have skills, and the years-of-experience check."""
import pytest

from app.services import matcher as m

JD = """We are hiring a Data Analyst with 3+ years of experience in Python and SQL.
You will build ETL data pipelines, Power BI dashboards and Excel reports for stakeholders.
Knowledge of Tableau, dbt and data quality checks would be an advantage.
Nice to have:
- Airflow
- Experience with AWS
Requirements:
- Strong stakeholder communication"""


def test_split_by_phrase_and_by_heading():
    required, preferred = m.split_requirements(JD)
    assert any("Tableau" in p for p in preferred)
    assert "Airflow" in preferred and "Experience with AWS" in preferred
    assert "Strong stakeholder communication" in required        # a new heading ends the nice-to-have block
    assert all("would be an advantage" not in r for r in required)


def test_skill_sets():
    req, pref = m.required_and_preferred_skills(JD)
    assert {"python", "sql", "etl", "power bi", "excel", "stakeholder communication"} <= set(req)
    assert {"tableau", "dbt", "data quality", "airflow", "aws"} <= set(pref)
    assert not set(req) & set(pref)


def test_skill_named_as_required_and_preferred_counts_as_required():
    req, pref = m.required_and_preferred_skills("Python is required.\nPython 3.12 experience would be a plus.")
    assert "python" in req and "python" not in pref


def test_nice_to_have_skills_count_half():
    cv = "Data Analyst with Python, SQL, Excel, ETL, Power BI and stakeholder communication experience."
    r = m.match(cv, JD)
    assert set(r["missing_nice_to_have_skills"]) == {"tableau", "dbt", "data quality", "airflow", "aws"}
    assert r["missing_required_skills"] == [sk for sk in r["missing_skills"] if sk not in r["nice_to_have_skills"]]
    n_req = len(r["matched_skills"]) + len(r["missing_required_skills"])
    expected = len(r["matched_skills"]) / (n_req + m.PREFERRED_WEIGHT * len(r["missing_nice_to_have_skills"]))
    assert r["skill_score"] == pytest.approx(round(expected * 100, 1), abs=0.1)
    assert r["skill_score"] > 100 * len(r["matched_skills"]) / len(r["matched_skills"] + r["missing_skills"])


@pytest.mark.parametrize("text,years", [
    ("3+ years of experience in Python", 3), ("Minimum of five years' experience in finance.", 5),
    ("3-5 years experience required", 3), ("At least 2 years of commercial experience.", 2),
    ("You will have 10+ years of experience leading teams.", 10), ("Experience with SQL is essential.", None),
    ("We have been trading for 25 years and offer great benefits.", None),
    ("5+ years of experience with Kubernetes would be a plus.", None),   # nice-to-have only
])
def test_years_required(text, years):
    assert m.years_required(text) == years


@pytest.mark.parametrize("cv,years,source", [
    ("Data Analyst with three years of experience in Python.", 3, "stated"),
    ("Engineer with 7+ years' commercial experience.", 7, "stated"),
    ("Analyst, Acme, Jan 2019 – Dec 2021\nSenior Analyst, Beta, 2021 - present", 2026 - 2019, "dates"),
    ("Analyst, Acme, 2015 – 2017\nAnalyst, Beta, 2016 – 2018", 3, "dates"),          # overlap counted once
    ("BSc Maths, University of Leeds, 2015 – 2018\nCareer break, 2012 – 2014", None, None),
    ("Built dashboards in Power BI.", None, None),
])
def test_years_in_cv(cv, years, source):
    assert m.years_in_cv(cv, now_year=2026) == (years, source)


def test_experience_gap_is_flagged_but_not_scored():
    cv = "Data Analyst with two years of experience in Python, SQL, Excel, ETL and Power BI."
    r = m.match(cv, JD)
    assert r["experience"] == {"required_years": 3, "cv_years": 2, "cv_years_source": "stated", "gap": True}
    longer = m.match(cv.replace("two years", "five years"), JD)
    assert longer["experience"]["gap"] is False
    assert abs(longer["match_score"] - r["match_score"]) <= 2   # informational only, not a penalty


def test_suggestion_when_years_unknown():
    r = m.match("Built ETL pipelines in Python and SQL and Power BI dashboards for stakeholders.", JD)
    assert r["experience"]["cv_years"] is None
    assert any("3+ years" in s for s in r["suggestions"])
