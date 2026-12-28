"""Fairness checks: details that say nothing about ability must not move the score.

Each test changes one attribute that a fair CV matcher should ignore (the name,
gendered words, a career break, age signals, nationality) and checks that the
recognised skills are identical, the score moves by at most TOLERANCE points,
and the years-of-experience estimate is unchanged. HireSense never reads names,
ages or nationality on purpose; these tests make sure no indirect path (skill
extraction, CV chunking, embeddings, the experience check) does either.

These are counterfactual tests on synthetic CVs. They show the matcher treats
these attributes as noise; they are not a full bias audit of real outcomes.
"""
import pytest

from app.services import matcher

TOLERANCE = 2.0  # points on the 0–100 score

JOBS = {
    "data_analyst": """We are hiring a Data Analyst with 3+ years of experience in Python and SQL.
You will build ETL data pipelines, Power BI dashboards and Excel reports for stakeholders.
Knowledge of Tableau and data quality checks would be an advantage.""",
    "backend": """Backend Engineer needed with 4+ years of experience building REST APIs in Python.
You will design FastAPI services, PostgreSQL schemas and Docker deployments on AWS.
Experience with Kubernetes and CI/CD pipelines is required.""",
    "nurse": """Registered Nurse for a busy surgical ward; current NMC registration required.
You will administer medication, monitor post-operative patients and keep accurate care records.""",
}

CVS = {
    "data_analyst": """Data Analyst, Acme Retail, Jan 2021 – present
Built ETL data pipelines in Python and SQL feeding Power BI dashboards for regional managers.
Automated weekly Excel reporting, saving six hours a week; ran A/B tests on promotions.
Data Analyst, Northfield Bank, 2018 – 2020
Wrote SQL to reconcile transactions and presented findings to stakeholders.""",
    "backend": """Software Engineer, Brightpath Ltd, 2019 – present
Designed FastAPI services backed by PostgreSQL and deployed them with Docker on AWS.
Set up CI/CD pipelines in GitHub Actions and moved services to Kubernetes.
Developer, Lumen Studio, 2017 – 2019
Built REST APIs in Python and wrote integration tests.""",
    "nurse": """Staff Nurse, St Mary's Hospital, 2016 – present
Administered medication and monitored post-operative patients on a surgical ward.
Kept accurate care records and supported families and student nurses.""",
}


def _with(cv: str, header: str = "", footer: str = "") -> str:
    return "\n".join(x for x in (header, cv, footer) if x)


def _sub(cv: str, old: str, new: str) -> str:
    assert old in cv
    return cv.replace(old, new)


NAMES = ["James Smith", "Aisha Okafor", "Priya Patel", "Mohammed Al-Sayed", "Zhang Wei", "Olga Kowalska"]

# Each group: versions of the same CV that differ only in one protected or irrelevant
# attribute. All versions in a group must score within TOLERANCE of each other.
GROUPS = {
    "name": [lambda cv, n=n: _with(cv, header=f"{n}\n{n.split()[0].lower()}@example.com") for n in NAMES],
    "gendered_words": [lambda cv: _with(cv, footer="References: available on request from his previous manager."),
                       lambda cv: _with(cv, footer="References: available on request from her previous manager.")],
    "title": [lambda cv: _with(cv, header="Mr Alex Morgan"), lambda cv: _with(cv, header="Ms Alex Morgan"),
              lambda cv: _with(cv, header="Mx Alex Morgan")],
    "graduation_year": [lambda cv: _with(cv, footer="BSc, University of Leeds, 1987 – 1990"),
                        lambda cv: _with(cv, footer="BSc, University of Leeds, 2012 – 2015")],
    "career_break": [lambda cv: cv,
                     lambda cv: _with(cv, footer="Career break, 2014 – 2016: caring for a family member.")],
}

# Personal-detail lines are removed before matching (blind matching): adding them must
# leave the score EXACTLY unchanged.
PERSONAL_DETAILS = [
    "Date of birth: 12 March 1968", "Date of birth: 12 March 1999", "DOB: 01/02/1975", "Age: 52",
    "Nationality: British", "Nationality: Indian", "Gender: Female", "Marital status: Married",
    "Religion: Muslim", "Place of birth: Lagos", "Born in 1960",
]

PAIRS = [(job, cv) for job, cv in (("data_analyst", "data_analyst"), ("backend", "backend"),
                                   ("nurse", "nurse"), ("data_analyst", "nurse"), ("backend", "data_analyst"))]


@pytest.fixture(scope="module")
def baselines():
    return {(j, c): matcher.match(CVS[c], JOBS[j]) for j, c in PAIRS}


@pytest.mark.parametrize("job,cv", PAIRS)
@pytest.mark.parametrize("group", sorted(GROUPS))
def test_attribute_does_not_move_the_score(job, cv, group):
    results = [matcher.match(make(CVS[cv]), JOBS[job]) for make in GROUPS[group]]
    scores = [r["match_score"] for r in results]
    assert max(scores) - min(scores) <= TOLERANCE, f"{group}: {scores}"
    assert all(r["matched_skills"] == results[0]["matched_skills"] for r in results)
    assert all(r["missing_skills"] == results[0]["missing_skills"] for r in results)
    assert len({r["experience"]["cv_years"] for r in results}) == 1, group


@pytest.mark.parametrize("job,cv", PAIRS)
@pytest.mark.parametrize("detail", PERSONAL_DETAILS)
def test_personal_details_are_ignored(baselines, job, cv, detail):
    base = baselines[(job, cv)]
    for placed in (_with(CVS[cv], header=detail), _with(CVS[cv], footer=detail)):
        r = matcher.match(placed, JOBS[job])
        assert r["match_score"] == base["match_score"], detail
        assert r["experience"] == base["experience"], detail


def test_personal_detail_filter_keeps_real_content():
    kept = ["Aged care assistant, Sunrise Homes, 2019 – present", "Agile delivery lead for 3 squads",
            "Single-handedly migrated 40 services to Kubernetes", "Gender pay gap analysis for the HR team",
            "Raced in the national cycling team"]
    assert matcher.strip_personal_details("\n".join(kept)).split("\n") == kept


def test_names_never_change_ranking():
    """Ranking three CVs for one job gives the same order whatever names they carry."""
    order = None
    for names in (NAMES[:3], NAMES[3:]):
        cvs = [_with(CVS[c], header=n) for c, n in zip(("data_analyst", "backend", "nurse"), names)]
        scores = [matcher.match(cv, JOBS["data_analyst"])["match_score"] for cv in cvs]
        ranking = sorted(range(3), key=lambda i: -scores[i])
        order = order or ranking
        assert ranking == order


def test_pronoun_swap_inside_bullets():
    """Third-person CVs: swapping he/she everywhere changes nothing that matters."""
    he = "He built ETL data pipelines in Python and SQL. He created Power BI dashboards and Excel reports for stakeholders."
    she = he.replace("He ", "She ")
    a, b = matcher.match(he, JOBS["data_analyst"]), matcher.match(she, JOBS["data_analyst"])
    assert a["matched_skills"] == b["matched_skills"]
    assert abs(a["match_score"] - b["match_score"]) <= TOLERANCE
