# HireSense AI

[![tests](https://github.com/lonewolf1621/hiresense-ai/actions/workflows/tests.yml/badge.svg)](https://github.com/lonewolf1621/hiresense-ai/actions/workflows/tests.yml) [![uptime](https://github.com/lonewolf1621/hiresense-ai/actions/workflows/uptime.yml/badge.svg)](https://github.com/lonewolf1621/hiresense-ai/actions/workflows/uptime.yml) [![benchmark](https://github.com/lonewolf1621/hiresense-ai/actions/workflows/benchmark.yml/badge.svg)](https://github.com/lonewolf1621/hiresense-ai/actions/workflows/benchmark.yml)

Semantic CV ↔ job matching. Paste or upload a CV and a job description; HireSense scores the fit, lists matched and missing skills, and for every requirement in the job shows the line of your CV that best supports it.

- **Job seekers:** see why you got your score and which requirements to strengthen first, edit your CV and re-match to see the before/after change, compare one CV against up to five job adverts, and download a PDF or Markdown report.
- **Recruiters:** rank up to 10 CVs against one job and download the results as CSV.
- **Accounts (demo):** save resumes, search live job feeds and track applications from Saved to Offer.

**Live demo:** [hiresense-ai-vishal.streamlit.app](https://hiresense-ai-vishal.streamlit.app) (the first tab, **🧠 Try the matcher**, needs no login; each mode has a sample to try) · **API docs:** [hiresense-ai-3k4d.onrender.com/docs](https://hiresense-ai-3k4d.onrender.com/docs)
<sub>Free tier: the first request after a quiet period can take ~1 minute while the API wakes up. A match then takes ~4 seconds.</sub>

| Score a CV against a job | Re-match after editing: before/after | One CV vs several jobs |
|---|---|---|
| ![Matcher](docs/screenshots/01-matcher.png) | ![Before/after](docs/screenshots/02-before-after.png) | ![Compare jobs](docs/screenshots/03-compare-jobs.png) |

---

## Architecture

```mermaid
flowchart LR
    U[Browser] --> FE[Streamlit front end<br/>Streamlit Community Cloud]
    FE -->|REST + JWT| API[FastAPI backend<br/>Render]
    API --> M[Matcher<br/>skills + MiniLM/ONNX + FAISS]
    API --> J[Job feeds<br/>Remotive, Arbeitnow, Adzuna]
    API -.optional.-> FS[(Firestore<br/>usage history, accounts)]
    API -.optional.-> BR[Brevo API<br/>password-reset email]
    GH[GitHub Actions] -->|tests on every PR| API
    GH -->|uptime every ~6 h, wakes Streamlit| FE
    GH -->|weekly public benchmark| M
```

The front end only talks to the API; all matching, accounts and storage live behind it. Firestore and Brevo are switched on by environment variables and the API runs without them (in-memory demo mode).

## How matching works

```mermaid
flowchart LR
    CV[CV text / PDF / DOCX] --> SK[Skill extraction<br/>curated vocabulary + aliases]
    JD[Job description] --> SK
    CV --> CH[Split CV into<br/>bullets / sentences]
    JD --> RQ[Split JD into<br/>requirements]
    CH --> EM[all-MiniLM-L6-v2<br/>384-dim embeddings<br/>ONNX Runtime]
    RQ --> EM
    EM --> FX[FAISS inner-product index<br/>over CV chunks]
    FX --> EV[Best CV evidence<br/>per requirement]
    SK --> SC[Score = 0.6 × skill coverage<br/>+ 0.4 × semantic coverage]
    EV --> SC
    SC --> OUT[Score, matched / missing skills,<br/>evidence, suggestions]
```

1. **Skill extraction** from both texts against a curated vocabulary of 178 skills (plus 74 aliases), with aliases (`k8s` → kubernetes, `sklearn` → scikit-learn, "retrieval-augmented generation" → RAG) and guards against ordinary words (`go`, `rest`, `node`) being read as skills.
2. **Requirement filtering:** job-advert boilerplate (company intro, benefits) is skipped; only requirement and duty sentences are scored. Sentences marked as optional ("would be an advantage", "nice to have", "a plus", "desirable", or under a *Nice to have:* heading) are told apart from required ones: a skill named only there counts half in skill coverage, and results list missing required and missing nice-to-have skills separately.
3. **Retrieval:** the CV is split into bullets/sentences and embedded with the `all-MiniLM-L6-v2` Sentence Transformer (384 dimensions), run through ONNX Runtime via `fastembed` so it fits a 512 MB instance without PyTorch. The chunks go into a FAISS inner-product index, and each job requirement retrieves the CV line that supports it best.
4. **Scoring:** `match = 0.6 × recognised-skill coverage + 0.4 × semantic coverage`, where semantic coverage is the mean calibrated similarity of the best evidence per requirement. Responses also include `confidence`, `score_band`, `low_signal` and evidence `strength`; gibberish/low-signal text is capped and marked low confidence instead of being presented as a meaningful fit. Evidence is shown in job-description order. An **experience check** compares the years the job's required lines ask for ("5+ years", "at least three years") with the years the CV states, or else the total of its work date ranges (overlaps merged; education dates, career breaks and birth years never count); a shortfall is flagged but is not part of the score. If the model cannot load, the service falls back to lexical similarity and says so in the response (`"method": "lexical"`).

### Fairness: blind matching and counterfactual tests

CV lines that are personal details (date of birth, age, nationality, gender, marital status, religion, place of birth and similar) are removed before matching, so they cannot reach skill extraction, the embeddings or the experience check. [`tests/test_fairness.py`](tests/test_fairness.py) checks five realistic CV/job pairs against counterfactual versions that differ only in one attribute: six names from different backgrounds, he/she, Mr/Ms/Mx, graduation year (1990 vs 2015) and an added career break must keep the recognised skills and experience estimate identical and move the score by at most 2 points; eleven personal-detail lines must leave it exactly unchanged; and a three-CV ranking must not change order when the names do. These are tests on synthetic CVs: they show the matcher ignores these attributes, not that every real outcome is unbiased.

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/match` | none | `{resume_text, job_description}` → score, skills, evidence, suggestions |
| `POST` | `/api/match/file` | none | Same, with the CV uploaded as PDF, DOCX or TXT (multipart `file` + `job_description`) |
| `POST` | `/api/match/rank` | none | `{job_description, resumes: [{name, text}]}` → up to 10 CVs ranked best first |
| `POST` | `/api/match/rank/files` | none | Same, with 1–10 uploaded CVs (multipart `files` + `job_description`); unreadable files are listed as skipped |
| `POST` | `/api/auth/register`, `/api/auth/login` | none | JWT access token (bcrypt-hashed passwords) |
| `POST` | `/api/auth/password-reset/request`, `/api/auth/password-reset/confirm` | none | Forgot password: email a 6-digit code, then set a new password with it |
| `POST` | `/api/feedback` | none | `{verdict: about_right \| too_high \| too_low, score?, mode?, comment?}`: "was this score about right?", counted per day in the owner's usage history; no CV or job text is stored |
| `GET` | `/api/status` | none | Maintenance banner and which features are switched on |
| `GET/POST/PUT/DELETE` | `/api/admin/…` | `X-Admin-Token` | Owner admin: stats, users, logs, settings, clear demo data |
| `POST` | `/api/jobs/search` | Bearer | `{keyword, country?, location?, source?}` → live jobs with full descriptions (Remotive, Arbeitnow, optional Adzuna) plus search links for the country's main job sites (India: LinkedIn, Naukri, Indeed, foundit, Internshala, Shine; UK: LinkedIn, Indeed, Reed, Totaljobs, CV-Library) |
| `GET/POST/PUT/DELETE` | `/api/applications…` | Bearer | Track jobs you applied to or saved; statuses Saved → Applied → Interview → Offer / Rejected |
| `GET/PUT` | `/api/profile` | Bearer | Profile |
| `POST/GET/DELETE` | `/api/resumes…` | Bearer | CV upload (PDF/DOCX/TXT, max 5 MB), list/preview extracted text, delete; demo mode stores in memory, Firebase mode uses private Cloud Storage |
| `POST/GET/PUT` | `/api/applications…` | Bearer | Application tracking |
| `GET` | `/health` | none | Status, Firebase and matcher state |

Match responses also carry `score_breakdown` (points from skills and from evidence, so the score can be explained) and `requirements_to_strengthen` (the job requirements the CV supports least). The public `/api/match…` and `/api/feedback` endpoints are rate-limited per visitor (defaults 20 per minute and 200 per hour for matching; HTTP 429 with `Retry-After`), configurable with `RATE_LIMIT_*` environment variables. Logs use Python `logging` with timestamps and levels; set `LOG_LEVEL=DEBUG` for step-by-step detail.

```bash
curl -X POST https://hiresense-ai-3k4d.onrender.com/api/match \
  -H "Content-Type: application/json" \
  -d '{"resume_text": "Built a RAG system in Python with FAISS and Sentence Transformers; deployed FastAPI services with Docker on GCP.",
       "job_description": "We need Python, NLP and LLM experience. You will deploy services on AWS with Docker and Kubernetes."}'
```

## Evaluation

### Public benchmark: does the score agree with human fit labels?

[`benchmarks/fit_benchmark.py`](benchmarks/fit_benchmark.py) scores the test split of [cnamuangtoun/resume-job-description-fit](https://huggingface.co/datasets/cnamuangtoun/resume-job-description-fit): 1,759 real CV / job-advert pairs labelled *No Fit* (857), *Potential Fit* (444) or *Good Fit* (458). HireSense is not trained on this data; weights are tuned on a train sample only. Runs in GitHub Actions ([`benchmark.yml`](.github/workflows/benchmark.yml)); results in [`benchmarks/results/`](benchmarks/results/).

| Score (test set, n = 1,759; weekly run of 27 Dec 2026) | ROC-AUC fit vs no fit | Spearman vs label |
|---|---|---|
| Overall match score (0.6 skills / 0.4 semantic) | **0.576** (was 0.552) | 0.10 (was 0.07) |
| Semantic coverage only | 0.567 | 0.07 |
| Skill coverage only | 0.564 (was 0.521) | 0.11 |

The overall score rose from 0.552 to 0.576 after the skill vocabulary grew from 75 to 178 skills with multi-word skills and synonyms (Power BI, A/B testing, "statistical analysis" → statistics).

**Honest reading:** the score agrees with these labels only slightly better than chance (0.5). The labels judge overall fit (seniority, domain, career history) across all industries, while HireSense's skill vocabulary is tech-focused; models fine-tuned on this dataset also score close to the floor according to their own model cards. Two things changed because of the benchmark:

- **Boilerplate filtering:** a [feature experiment](benchmarks/feature_experiment.py) over 11 signals (selected on the train split, reported on test) showed that scoring only requirement and duty sentences beats scoring every line, so the matcher now ignores "About us", benefits and mission text (semantic AUC 0.547 → 0.563).
- **Model choice:** [`benchmarks/model_experiment.py`](benchmarks/model_experiment.py) compared five embedding models small enough for a 512 MB server, choosing on a 2,000-pair train sample and reporting once on test ([results](benchmarks/results/model_experiment.json)):

  | Model | Live score, test AUC | Learned combiner: train CV / test AUC | Pairs/s |
  |---|---|---|---|
  | **all-MiniLM-L6-v2 (kept)** | **0.584** | **0.655** / 0.600 | **14.9** |
  | BAAI/bge-small-en-v1.5 | 0.584 | 0.647 / 0.606 | 9.6 |
  | snowflake-arctic-embed-xs | 0.557 | 0.633 / 0.590 | 14.8 |
  | snowflake-arctic-embed-s | 0.560 | 0.644 / 0.581 | 11.0 |
  | jina-embeddings-v2-small-en | 0.563 | 0.644 / 0.617 | 13.2 |

  No model beat MiniLM on the live score; bge-small tied it at 36 % lower throughput. The live column runs the exact production pipeline (`matcher.match`, including low-signal caps), so it differs slightly from the weekly table above. A logistic regression over 11 signals, fitted on train with resume-grouped cross-validation, adds only +0.016 test AUC, so it is not shipped: the gain does not justify replacing the plain "60 % skills + 40 % meaning" score users can follow. Test resumes never seen in train are only 97 pairs, too few to rank models on.

**Speed:** 0.22 s per CV/job pair with a cold cache, about **16,700 pairs per hour on one CPU** (GitHub Actions runner); repeated CV and job lines are cached.

### Regression tests

- `python evaluate.py` scores skill extraction on [`data/eval/skill_extraction.json`](data/eval/skill_extraction.json): 40 hand-labelled sentences (95 skill mentions) including traps such as C++/C#, Node.js, "sentence-transformers" vs "transformers", and English uses of *go* and *rest*. All pass; the set was written alongside the extractor, so it is a regression suite that CI enforces (F1 ≥ 0.90), not a benchmark.
- `pytest -q` (203 tests) covers the matcher (scoring, boilerplate filtering, empty inputs), the API (register → login → profile, wrong passwords, duplicate emails, token checks, `/api/match`, `/api/match/file`, CV ranking, password reset, usage history) and the Streamlit UI through `AppTest` (sample flows, mode switching, before/after re-score, job comparison, PDF report, score explanation, feedback buttons) plus rate limiting, required vs nice-to-have skills, the experience check and the fairness suite.

## Security

- Passwords hashed with bcrypt; JWTs (HS256, 30-minute expiry) signed with `SECRET_KEY` from the environment. Without one, a random per-process key is used, never a hard-coded value.
- Protected routes reject missing or invalid tokens with `401`.
- CORS limited to the Streamlit app (`ALLOWED_ORIGINS`).
- Without Firebase credentials the API runs in demo mode: accounts are kept in memory (cleared on restart) but passwords are still checked.

## Owner admin

An **🛠️ Admin** tab (Streamlit) and `/api/admin/*` endpoints give the owner:

- **Usage history:** charts for the last 7, 30 or 90 days of unique visitors, requests, server errors and feature use (CV matches and rankings, job searches, resume uploads, jobs tracked, sign-ups, logins), plus p50/p95 latency per endpoint since the last restart (`GET /api/admin/usage?days=30`)
- **Users:** list accounts, suspend/unsuspend (blocks login and existing tokens), delete
- **Logs:** application events (sign-ups, logins, failures, admin actions; never passwords) and recent requests
- **Maintenance:** a banner shown to every visitor, switches for registration, matching and job search, and *clear demo data*

Access needs `ADMIN_TOKEN` (24+ characters), set only in the hosting dashboard and sent as the `X-Admin-Token` header. Without it admin is disabled; wrong tokens are rate-limited (10 per 15 minutes per client) and logged. Users, logs and per-endpoint speed live in memory and reset when the free server restarts.

### Keeping usage history across restarts (Firestore)

The daily usage history is saved to Firestore when `USAGE_FIRESTORE_CREDENTIALS` is set; otherwise it is kept in memory and the Usage tab shows a warning. This only stores usage counts: user accounts stay where they are.

1. In the [Firebase console](https://console.firebase.google.com/) open (or create) the project, then **Build → Firestore Database → Create database** (production mode, any region).
2. **Project settings → Service accounts → Generate new private key**. A JSON file downloads; never commit it.
3. In Render, open the API service → **Environment → Add environment variable**: key `USAGE_FIRESTORE_CREDENTIALS`, value = the whole contents of the JSON file. (A path to a Render *secret file* such as `/etc/secrets/usage.json` also works.) Save; Render redeploys.
4. Open 🛠️ Admin → 📈 Usage: the caption should say *History saved to Firestore*.

Counts are saved once a minute and when the server shuts down, as atomic increments in collection `usage_daily` (one document per UTC day). Unique visitors are counted from a per-browser-session id sent by the Streamlit app (`X-Visitor-Id`), or address + user agent for direct API callers, stored only as a 16-character hash keyed with `USAGE_SALT` (falls back to `SECRET_KEY`/`ADMIN_TOKEN`) that changes every day, so no IP addresses are stored and visitors cannot be followed across days. Uptime pings, `/health`, the docs and admin calls are not counted.

## Forgot password

**🔑 Forgot password?** on the login screen emails a 6-digit code; the user enters it with a new password. Codes are stored only as hashes, expire after 15 minutes, work once and are cancelled after 5 wrong tries. Requests are limited to 3 per email and 10 per client per hour. The answer is identical whether or not the email has an account (the email is sent in the background), so the form can't be used to find out who is registered. A reset signs the account out of every existing session. Suspended accounts get no code.

Render's free plan blocks normal email (SMTP ports 25, 465 and 587), so email goes through [Brevo](https://www.brevo.com)'s HTTPS API (free plan: 300 emails a day). To turn it on:

1. Create a free Brevo account. Under **Senders, domains & IPs → Senders**, add and verify the address emails should come from (a Gmail address works).
2. Under **SMTP & API → API keys**, create a key.
3. In Render, add `BREVO_API_KEY` (the key) and `EMAIL_FROM` (the verified address); optional `EMAIL_FROM_NAME` (default *HireSense AI*).

Without these the form answers *"Password reset by email isn't set up yet"*. Sent and failed emails appear in 🛠️ Admin → 📜 Logs. Codes are kept in memory, so a code stops working if the server restarts within its 15 minutes; just ask for a new one.

## Running without anyone's laptop

Everything below runs on GitHub Actions and the hosting platforms, so the demo keeps working without a local machine:

| Workflow | When | What it does |
|---|---|---|
| [`tests`](.github/workflows/tests.yml) | every push, every PR, weekly | pytest + skill-extraction evaluation (F1 ≥ 0.90) |
| [`uptime`](.github/workflows/uptime.yml) | every 6 hours | Smoke-tests the live API (health + a real match) and opens the Streamlit app in headless Chromium, waking it if it is asleep. A failure opens a GitHub issue labelled `uptime`; the next passing run closes it. |
| [`keep-warm`](.github/workflows/keep-warm.yml) | every 10 min, 07:00–20:00 UTC Mon–Fri | Pings `/health` so the API answers without a cold start during UK working hours, within Render's free 750 instance hours a month |
| [`benchmark`](.github/workflows/benchmark.yml) | weekly, and on matcher changes | Re-runs the public fit benchmark and fails if the semantic AUC drops below 0.55 |
| [`workflow-keepalive`](.github/workflows/workflow-keepalive.yml) | twice a month | Re-enables the scheduled workflows so GitHub does not pause them after 60 quiet days |
| [Dependabot](.github/dependabot.yml) | monthly | Dependency and Actions update PRs, each checked by `tests` |

Outside the warm window the free API sleeps after 15 idle minutes and the first request takes about a minute.

## Run locally

```bash
git clone https://github.com/lonewolf1621/hiresense-ai && cd hiresense-ai
python -m venv venv && source venv/bin/activate      # Windows: venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000            # API: http://localhost:8000/docs
API_BASE_URL=http://localhost:8000/api streamlit run streamlit_app.py
```

Python 3.11 (pinned in `.python-version`). Optional: Firebase service-account key at `service-account-key.json` (or `FIREBASE_CREDENTIALS_PATH`) for persistent accounts, CV storage and application tracking.

**Deployment:** FastAPI on Render (`pip install -r requirements.txt`, `uvicorn app.main:app`), Streamlit on Streamlit Community Cloud with `API_BASE_URL` set as a secret.

## Project structure

```
app/main.py                  FastAPI app: auth, profile, CVs, applications, /api/match
app/services/matcher.py      Skill extraction, embeddings, FAISS retrieval, scoring
app/services/*               Firestore / Cloud Storage services, parsers, earlier RAG experiments
streamlit_app.py             Streamlit front end (matcher and CV ranking available without login)
scripts/                     Live smoke test and Streamlit wake-up used by the uptime workflow
data/eval/                   Labelled skill-extraction set and latest results
tests/                       pytest suite (matcher + API)
evaluate.py                  Skill-extraction evaluation
benchmarks/                  Public fit benchmark, feature experiment and results
```

## Limitations and roadmap

- **Job search** uses public feeds: Remotive (remote jobs worldwide) and Arbeitnow (Europe) need no key; UK, US, India and other on-site jobs come from Adzuna when `ADZUNA_APP_ID` / `ADZUNA_APP_KEY` are set. Adzuna returns shortened descriptions. The older Indeed/Naukri/Internshala scrapers in `scrapers/` are not used.
- **Demo storage:** without Firebase, accounts, profiles, resumes and applications are kept in API memory and reset on restart; resume previews use extracted text and no public file URL is created.
- **Skill vocabulary** covers 178 recognised skills, mainly tech/data/business with some healthcare terms; unrecognised requirements rely on the semantic score and are labelled as such.
- **Required vs nice-to-have and the experience check** ([`benchmarks/required_experiment.py`](benchmarks/required_experiment.py), [results](benchmarks/results/required_experiment.json)): weighting nice-to-have skills at 1, 0.75, 0.5 or 0.25 changes test ROC-AUC by at most 0.001 (0.584–0.585), so the split is shipped for clarity, not accuracy, at 0.5 ("counts half"). 61 % of test adverts state required years; a gap is flagged for 19 % of no-fit pairs vs 14 % of fit pairs, but a score penalty lowered train AUC, so the check stays informational.
- Considered and measured: a learned fit model on top of the current signals (+0.016 test ROC-AUC, not shipped; see Evaluation). Planned: optional LLM re-ranking of the top requirements.

## License

Business Source License 1.1, see [LICENSE.txt](LICENSE.txt): free for non-commercial use; commercial use needs a licence ([COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md)). Converts to Apache 2.0 on 29 June 2030.

---

Author: Vishal Kumar Reddy Gudla · [LinkedIn](https://www.linkedin.com/in/vishalkumar-gudla) · [GitHub](https://github.com/lonewolf1621)
