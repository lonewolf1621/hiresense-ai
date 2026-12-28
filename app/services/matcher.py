"""
CV <-> job description matching for the /api/match endpoint.

Pipeline:
  1. Skill extraction from both texts (curated skills list + aliases).
  2. Chunk the CV into sentence groups and embed every chunk with the
     384-dim all-MiniLM-L6-v2 Sentence Transformer model (run through
     fastembed / ONNX Runtime so it fits a small CPU instance, no PyTorch).
  3. Index the CV chunks in FAISS and retrieve, for every requirement line
     of the job description, the CV chunk that best supports it.
  4. Hybrid score = 0.6 * skill coverage + 0.4 * semantic coverage.

If the embedding model or FAISS cannot be loaded, the matcher falls back to
a lexical (bag-of-words cosine) similarity so the endpoint never fails; the
response says which method was used.
"""

from __future__ import annotations

import json
import re
import threading
from collections import Counter, OrderedDict
from datetime import datetime
from math import sqrt
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import logging

log = logging.getLogger(__name__)

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
SKILL_WEIGHT = 0.6
SEMANTIC_WEIGHT = 0.4

# ---------------------------------------------------------------------------
# Skill extraction
# ---------------------------------------------------------------------------

_BASE_SKILLS = [
    "python", "java", "javascript", "typescript", "c++", "c#", "golang", "rust",
    "kotlin", "swift", "scala", "r", "php", "ruby", ".net", "asp.net",
    "spring boot", "laravel", "next.js", "tailwind css", "selenium", "pytest",
    "unit testing", "test automation",
    "sql", "postgresql", "mysql", "mongodb", "redis", "elasticsearch",
    "bigquery", "snowflake", "oracle", "sql server", "sqlite", "cassandra",
    "dynamodb", "firebase", "firestore",
    "react", "angular", "vue", "node.js", "django", "flask", "fastapi",
    "streamlit", "html", "css", "graphql", "rest api", "microservices",
    "aws", "azure", "gcp", "docker", "kubernetes", "terraform", "ansible",
    "linux", "git", "ci/cd", "jenkins", "github actions", "gitlab",
    "kafka", "rabbitmq", "spark", "pyspark", "airflow", "nginx", "databricks",
    "dbt", "etl", "data pipelines", "data modelling", "data warehouse",
    "data quality", "data governance", "data analysis", "data visualisation",
    "exploratory data analysis", "feature engineering", "model evaluation",
    "excel", "power bi", "tableau", "looker", "looker studio", "google analytics",
    "a/b testing", "statistics", "hypothesis testing",
    "regression analysis", "forecasting", "dashboard development",
    "machine learning", "deep learning", "nlp", "computer vision", "llm",
    "rag", "transformers", "tensorflow", "pytorch", "scikit-learn", "xgboost",
    "lightgbm", "catboost", "keras", "opencv", "statsmodels", "matplotlib",
    "seaborn", "plotly", "generative ai", "prompt engineering", "openai api",
    "azure openai", "pinecone", "chromadb", "qdrant", "weaviate",
    "pandas", "numpy", "faiss", "vector database", "mlflow", "mlops",
    "hugging face", "langchain", "embeddings",
    "aws s3", "aws lambda", "aws ec2", "azure data factory", "azure synapse",
    "azure devops", "vertex ai", "cloud run", "cloud functions", "pub/sub",
    "agile", "scrum", "jira", "confluence", "servicenow", "salesforce", "sap",
    "workday", "sharepoint", "microsoft 365", "power automate", "crm",
    "stakeholder communication", "stakeholder management", "requirements gathering",
    "business analysis", "project management", "risk management",
    "financial modelling", "accounting", "marketing analytics", "seo",
    "customer service", "patient care", "clinical assessment",
    "medication administration", "registered nurse", "nmc registration",
    "infection control", "safeguarding", "care planning", "phlebotomy",
    "radiography", "medical coding", "clinical documentation",
]

# variant -> canonical name
_ALIASES = {
    "rest": "rest api", "rest apis": "rest api", "restful": "rest api",
    "restful api": "rest api", "restful apis": "rest api",
    "microservice": "microservices",
    "ml": "machine learning",
    "dl": "deep learning",
    "natural language processing": "nlp",
    "large language model": "llm", "large language models": "llm", "llms": "llm",
    "retrieval augmented generation": "rag",
    "retrieval-augmented generation": "rag",
    "k8s": "kubernetes",
    "nodejs": "node.js", "node": "node.js",
    "postgres": "postgresql",
    "mongo": "mongodb",
    "ci cd": "ci/cd", "cicd": "ci/cd", "ci/cd pipelines": "ci/cd",
    "sklearn": "scikit-learn", "scikit learn": "scikit-learn",
    "google cloud": "gcp", "google cloud platform": "gcp",
    "amazon web services": "aws",
    "huggingface": "hugging face",
    "go": "golang",
    "vector db": "vector database", "vector store": "vector database",
    "vector databases": "vector database", "vector dbs": "vector database",
    "vector stores": "vector database",
    "sentence transformers": "embeddings", "sentence-transformers": "embeddings",
    "ms excel": "excel", "microsoft excel": "excel", "powerbi": "power bi",
    "ab testing": "a/b testing", "a-b testing": "a/b testing",
    "split testing": "a/b testing",
    "data visualization": "data visualisation",
    "data visualisations": "data visualisation",
    "data visualizations": "data visualisation",
    "stakeholder engagement": "stakeholder communication",
    "statistical modelling": "statistics", "statistical modeling": "statistics",
    "statistical analysis": "statistics", "statistical analyses": "statistics",
    "extract transform load": "etl", "etl pipeline": "etl", "etl pipelines": "etl",
    "data pipeline": "data pipelines", "data modeling": "data modelling",
    "apache spark": "spark", "apache airflow": "airflow",
    "google bigquery": "bigquery", "microsoft azure": "azure",
    "amazon s3": "aws s3", "s3": "aws s3", "amazon lambda": "aws lambda",
    "amazon ec2": "aws ec2", "google cloud run": "cloud run",
    "google pub/sub": "pub/sub", "pubsub": "pub/sub",
    "eda": "exploratory data analysis",
    "genai": "generative ai", "gen ai": "generative ai",
    "ms office": "microsoft 365", "office 365": "microsoft 365",
    "financial modeling": "financial modelling",
    "search engine optimisation": "seo", "search engine optimization": "seo",
}

# Terms that are also common English words: only match them case-sensitively.
_CASE_SENSITIVE = {"go": "Go", "r": "R", "rest": "REST", "node": "Node"}


def _load_skills() -> List[str]:
    skills = set(_BASE_SKILLS)
    path = Path(__file__).resolve().parents[2] / "data" / "skills_db.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        skills.update(s.lower() for s in data.get("core_skills", []) if isinstance(s, str))
    except Exception:
        pass
    skills.discard("go")
    skills.discard("microservice")
    return sorted(skills)


SKILLS = _load_skills()


def _pattern(term: str) -> str:
    # Word boundaries that also work for terms such as "c++", "c#", "node.js".
    return r"(?<![\w+#.])" + re.escape(term) + r"(?![\w+#])"


def _has_positive_match(pattern: str, text: str) -> bool:
    """True for a mention that is not negated ("no Keras", "Keras-free")."""
    for match in re.finditer(pattern, text):
        before = text[max(0, match.start() - 24):match.start()].lower()
        after = text[match.end():match.end() + 8].lower()
        if re.search(r"\b(no|not|without|never|non)[\s-]+$", before):
            continue
        if after.startswith("-free") or after.startswith(" free"):
            continue
        return True
    return False


def extract_skills(text: str) -> List[str]:
    """Return the canonical skills mentioned in text (no guessing fallback)."""
    if not text:
        return []
    lower = text.lower()
    # "sentence-transformers" is the embeddings library, not the transformers skill
    core_text = re.sub(r"sentence[- ]transformers", "sentence_embeddings_lib", lower)
    found = set()
    for skill in SKILLS:
        if skill in _CASE_SENSITIVE:
            continue
        if _has_positive_match(_pattern(skill), core_text):
            found.add(skill)
    for variant, canonical in _ALIASES.items():
        if variant in _CASE_SENSITIVE:
            if _has_positive_match(_pattern(_CASE_SENSITIVE[variant]), text):
                found.add(canonical)
        elif _has_positive_match(_pattern(variant), lower):
            found.add(canonical)
    # "R" as a language: only when written as a capital R word.
    if re.search(r"(?<![\w+#.])R(?![\w+#'])", text):
        found.add("r")
    return sorted(found)


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

def chunk_text(text: str, min_chars: int = 40, max_chars: int = 400) -> List[str]:
    """One chunk per CV bullet / sentence; very short fragments are merged forward."""
    pieces: List[str] = []
    for line in re.split(r"\n+", text or ""):
        line = re.sub(r"^[\s\-•*→>]+", "", line).strip()
        if not line:
            continue
        pieces.extend(s.strip() for s in re.split(r"(?<=[.!?])\s+", line) if s.strip())

    pieces = list(dict.fromkeys(pieces))
    chunks: List[str] = []
    carry = ""
    for piece in pieces:
        piece = f"{carry} {piece}".strip() if carry else piece
        if len(piece) < min_chars:
            carry = piece
            continue
        carry = ""
        chunks.append(piece[:max_chars])
    if carry:
        if chunks and len(chunks[-1]) + len(carry) < max_chars:
            chunks[-1] = f"{chunks[-1]} {carry}"
        else:
            chunks.append(carry)
    return chunks


_REQUIREMENT_WORDS = re.compile(
    r"\b(experience|experienced|knowledge|proficien\w*|skills?|familiar\w*|degree|years?|requires?|required|"
    r"must|ability|able to|understanding|expertise|background|qualif\w*|certif\w*|strong|hands-on|"
    r"you will|you'll|responsib\w*|build|design|develop|deploy|manage|lead)\b", re.I)


def _job_sentences(jd_text: str) -> List[str]:
    lines = []
    for line in re.split(r"\n+", jd_text or ""):
        line = re.sub(r"^[\s\-•*→>]+", "", line).strip()
        lines.extend(s.strip() for s in re.split(r"(?<=[.!?])\s+", line) if s.strip())
    return list(dict.fromkeys(lines))  # drop repeated sentences, keep order


def requirement_lines(jd_text: str, limit: int = 25) -> List[str]:
    """Job-description sentences that state requirements or duties.

    Company boilerplate ("About us", benefits, mission statements) is skipped:
    on the public fit benchmark (benchmarks/), this raised the semantic
    signal's test ROC-AUC from 0.547 to 0.563.
    """
    sentences = _job_sentences(jd_text)
    lines = [l for l in sentences if len(l.split()) >= 4]
    reqs = [l for l in lines if _REQUIREMENT_WORDS.search(l) or extract_skills(l)]
    return (reqs or lines or sentences)[:limit]


# ---------------------------------------------------------------------------
# Required vs nice-to-have, and years of experience
# ---------------------------------------------------------------------------

PREFERRED_WEIGHT = 0.5  # a skill named only as "nice to have" counts half towards coverage

_PREFERRED_PHRASES = re.compile(
    r"\b(nice[- ]to[- ]have|(?:would be|is|are|be) (?:an? )?(?:advantage|advantageous|bonus|plus|beneficial)|"
    r"a plus|bonus points?|desirable|preferred|preferably|ideally|not essential|not required|optional|"
    r"would be great|would be nice|helpful but)\b", re.I)
_PREFERRED_HEADER = re.compile(
    r"^\W*(nice[- ]to[- ]haves?|desirable|preferred(?: qualifications| skills)?|bonus(?: points)?|"
    r"good to have|it would be great if)\W*:?\s*$", re.I)
_REQUIRED_HEADER = re.compile(
    r"^\W*(requirements?|essential|required|must[- ]haves?|what you(?:'ll)? (?:need|bring)|"
    r"about you|you have|qualifications|responsibilities|what you(?:'ll)? do|the role|key skills)\W*:?\s*$", re.I)


def split_requirements(jd_text: str):
    """Split the job's sentences into (required, preferred) lists."""
    required, preferred = [], []
    in_preferred = False
    for raw in re.split(r"\n+", jd_text or ""):
        line = raw.strip()
        if not line:
            continue
        if _PREFERRED_HEADER.match(line):
            in_preferred = True
            continue
        if _REQUIRED_HEADER.match(line):
            in_preferred = False
            continue
        line = re.sub(r"^[\s\-•*→>]+", "", line)
        for sentence in (x.strip() for x in re.split(r"(?<=[.!?])\s+", line) if x.strip()):
            (preferred if in_preferred or _PREFERRED_PHRASES.search(sentence) else required).append(sentence)
    return required, preferred


def required_and_preferred_skills(jd_text: str):
    """Skills named in required lines, and skills named ONLY in nice-to-have lines."""
    required, preferred = split_requirements(jd_text)
    req = set(extract_skills("\n".join(required)))
    pref = set(extract_skills("\n".join(preferred))) - req
    # anything extract_skills finds in the whole text but not per part counts as required
    rest = set(extract_skills(jd_text)) - req - pref
    return sorted(req | rest), sorted(pref)


_NUM_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen".split())}
_NUM = r"(\d{1,2}|" + "|".join(_NUM_WORDS) + r")"
_YEARS_ASKED = re.compile(
    r"(?:at least|minimum(?: of)?|min\.?|over|more than)?\s*" + _NUM +
    r"\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*" + _NUM + r"\s*)?(?:\+\s*)?years?(?:'|’)?", re.I)
_EDUCATION = re.compile(r"\b(university|college|school|degree|bsc|msc|ba|ma|phd|btech|mtech|graduat\w*|"
                        r"studied|student|a-levels?|gcse)\b", re.I)
_NOT_WORK = re.compile(r"\b(career break|gap year|sabbatical|parental leave|maternity|paternity|caring for|"
                       r"carer|born|date of birth|dob|age)\b", re.I)
_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
_DATE = rf"(?:(?:{_MONTHS})[a-z]*\.?\s+)?((?:19|20)\d{{2}})"
_RANGE = re.compile(rf"{_DATE}\s*(?:-|–|—|to)\s*(?:{_DATE}|(present|current|now|today))", re.I)


def _num(tok: Optional[str]) -> Optional[int]:
    if tok is None:
        return None
    tok = tok.lower()
    return int(tok) if tok.isdigit() else _NUM_WORDS.get(tok)


def years_required(jd_text: str) -> Optional[int]:
    """Most years of experience the job's REQUIRED lines ask for (e.g. '5+ years' -> 5)."""
    required, _ = split_requirements(jd_text)
    asked = []
    for line in required:
        if not re.search(r"experience|experienced|background|track record", line, re.I):
            continue
        for m in _YEARS_ASKED.finditer(line):
            low = _num(m.group(1))
            if low is not None and 0 < low <= 30:
                asked.append(low)
    return max(asked) if asked else None


def years_in_cv(cv_text: str, now_year: Optional[int] = None):
    """(years, source) from what the CV states, else from its work date ranges; (None, None) if unknown.

    Education dates, career breaks and birth years are never counted as experience.
    """
    now_year = now_year or datetime.now().year
    stated = []
    for line in re.split(r"\n+", cv_text or ""):
        if _EDUCATION.search(line) or _NOT_WORK.search(line):
            continue
        for m in re.finditer(_NUM + r"\s*\+?\s*years?(?:'|’)?\s+(?:of\s+)?(?:\w+\s+){0,3}experience", line, re.I):
            n = _num(m.group(1))
            if n is not None and 0 < n <= 50:
                stated.append(n)
    if stated:
        return max(stated), "stated"
    spans = []
    for line in re.split(r"\n+", cv_text or ""):
        if _EDUCATION.search(line) or _NOT_WORK.search(line):
            continue
        for m in _RANGE.finditer(line):
            start = int(m.group(1))
            end = now_year if m.group(3) else int(m.group(2))
            if 1970 <= start <= end <= now_year + 1:
                spans.append((start, end))
    if not spans:
        return None, None
    spans.sort()
    total, (cur_s, cur_e) = 0, spans[0]
    for st, en in spans[1:]:  # merge overlapping jobs so they aren't double-counted
        if st <= cur_e:
            cur_e = max(cur_e, en)
        else:
            total += cur_e - cur_s
            cur_s, cur_e = st, en
    total += cur_e - cur_s
    return (total, "dates") if total > 0 else (None, None)


def experience_check(cv_text: str, jd_text: str) -> Dict:
    """Years the job asks for vs years the CV shows. Informational: not part of the score."""
    asked = years_required(jd_text)
    shown, source = years_in_cv(cv_text)
    return {"required_years": asked, "cv_years": shown, "cv_years_source": source,
            "gap": bool(asked is not None and shown is not None and shown < asked)}


# ---------------------------------------------------------------------------
# Embedding backends
# ---------------------------------------------------------------------------

class _Embedder:
    """Lazily loads the ONNX MiniLM model; thread-safe, loaded once."""

    CACHE_SIZE = 20000

    def __init__(self) -> None:
        self._model = None
        self._error: Optional[str] = None
        self._lock = threading.Lock()
        # text -> normalised vector; CV and JD lines repeat a lot across requests
        self._cache: "OrderedDict[str, np.ndarray]" = OrderedDict()
        self._cache_lock = threading.Lock()

    def load(self) -> bool:
        if self._model is not None:
            return True
        if self._error is not None:
            return False
        with self._lock:
            if self._model is None and self._error is None:
                try:
                    from fastembed import TextEmbedding

                    self._model = TextEmbedding(model_name=MODEL_NAME)
                    log.info(f"[MATCH] Loaded embedding model {MODEL_NAME}")
                except Exception as e:  # missing package, download failure, ...
                    self._error = f"{type(e).__name__}: {e}"
                    log.error(f"[MATCH] Embedding model unavailable, using lexical fallback: {self._error}")
        return self._model is not None

    @property
    def status(self) -> str:
        if self._model is not None:
            return "embeddings"
        if self._error is not None:
            return "lexical"
        return "loading"

    @property
    def error(self) -> Optional[str]:
        return self._error

    def embed(self, texts: List[str]) -> np.ndarray:
        with self._cache_lock:
            missing = list(dict.fromkeys(t for t in texts if t not in self._cache))
        if missing:
            vecs = np.array(list(self._model.embed(missing)), dtype="float32")
            norms = np.linalg.norm(vecs, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            vecs = vecs / norms
            with self._cache_lock:
                for t, v in zip(missing, vecs):
                    self._cache[t] = v
                while len(self._cache) > self.CACHE_SIZE:
                    self._cache.popitem(last=False)
        with self._cache_lock:
            out = []
            for t in texts:
                v = self._cache.get(t)
                if v is None:  # evicted between the two locks; embed directly
                    v = np.array(list(self._model.embed([t]))[0], dtype="float32")
                    v = v / (np.linalg.norm(v) or 1.0)
                else:
                    self._cache.move_to_end(t)
                out.append(v)
        return np.stack(out).astype("float32")


embedder = _Embedder()


def warm_up() -> None:
    """Load the model in the background so the first request is fast."""
    threading.Thread(target=embedder.load, daemon=True).start()


def _search(cv_vecs: np.ndarray, jd_vecs: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Best CV chunk for every JD line: FAISS inner-product index, numpy fallback."""
    try:
        import faiss

        index = faiss.IndexFlatIP(cv_vecs.shape[1])
        index.add(cv_vecs)
        scores, idx = index.search(jd_vecs, 1)
        return scores[:, 0], idx[:, 0]
    except Exception:
        sims = jd_vecs @ cv_vecs.T
        return sims.max(axis=1), sims.argmax(axis=1)


_TOKEN = re.compile(r"[a-z][a-z0-9+#.]{1,}")
_STOP = set(
    "the and for with you your our are will have has this that from into who what "
    "able work working experience strong knowledge skills using use years year team "
    "role job plus etc including such well good about their they them can must "
    "should would also within across".split()
)


def _bow(text: str) -> Counter:
    return Counter(t for t in _TOKEN.findall(text.lower()) if t not in _STOP)


def _lexical_sim(a: Counter, b: Counter) -> float:
    common = set(a) & set(b)
    num = sum(a[t] * b[t] for t in common)
    den = sqrt(sum(v * v for v in a.values())) * sqrt(sum(v * v for v in b.values()))
    return num / den if den else 0.0


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _semantic_to_percent(sim: float) -> float:
    """Map MiniLM cosine similarity to 0..1. ~0.2 is unrelated, ~0.7+ is a strong match."""
    return float(min(1.0, max(0.0, (sim - 0.2) / 0.5)))


def _lexical_to_percent(sim: float) -> float:
    return float(min(1.0, max(0.0, sim / 0.5)))


_COMMON_WORDS = set(
    "the and for with you your our are will have has this that from into who what "
    "able work working experience strong knowledge skills using use used years year team "
    "role job plus etc including such well good about their they them can must should "
    "would also within across i am is are was were be been being to of in on at by as "
    "an a or if it its we he she his her my me him us all any each other more most "
    "new over under between through during before after when where which while do does "
    "did done make made build built develop developed design designed manage managed "
    "support supported deliver delivered lead led responsible requirements required "
    "looking candidate candidates company business data systems system software engineer "
    "engineering developer development analysis analyst project projects service services "
    "customer customers client clients product products quality process processes report "
    "reports reporting dashboard dashboards model models machine learning python sql "
    "degree university college school education summary profile objective achievements "
    "responsibilities duties qualifications preferred essential desirable opportunity "
    "apply application salary benefits location remote hybrid office based join joining "
    "help helps ensure ensuring provide providing create creating maintain maintaining "
    "improve improving implement implementing collaborate collaborating communicate "
    "communication stakeholders stakeholder management senior junior level levels day days "
    "week weeks month months time full part contract permanent".split()
)


def signal_quality(text: str) -> float:
    """0..1 heuristic for recognisable prose vs gibberish/keyboard noise.

    This is a guardrail, not a language model: real CVs/job adverts contain
    common words, vowels and varied word lengths; random strings do not.
    """
    words = re.findall(r"[a-z][a-z'-]*", (text or "").lower())
    if len(words) < 8:
        return 0.0
    vowel_ratio = sum(bool(re.search(r"[aeiou]", w)) for w in words) / len(words)
    common_ratio = sum(w.strip("'-") in _COMMON_WORDS for w in words) / len(words)
    unique_ratio = len(set(words)) / len(words)
    plausible_len = sum(2 <= len(w) <= 16 for w in words) / len(words)
    repeated = sum(bool(re.search(r"(.)\1\1", w)) for w in words) / len(words)
    skill_bonus = min(0.15, 0.03 * len(extract_skills(text)))
    quality = (
        0.20 * vowel_ratio
        + 0.45 * min(1.0, common_ratio / 0.30)
        + 0.15 * min(1.0, unique_ratio / 0.65)
        + 0.15 * plausible_len
        - 0.35 * repeated
        + skill_bonus
    )
    return round(float(min(1.0, max(0.0, quality))), 3)


def _score_band(score: float, confidence: str) -> str:
    if confidence == "low":
        return "Low confidence"
    if score >= 75:
        return "Strong indicative match"
    if score >= 55:
        return "Moderate indicative match"
    if score >= 35:
        return "Weak indicative match"
    return "Poor indicative match"


_PERSONAL_DETAIL = re.compile(
    r"^\W*(date of birth|d\.?o\.?b\.?|born|birth ?date|place of birth|age|nationality|citizenship|"
    r"gender|sex|marital status|married|single|religion|religious|ethnicity|ethnic origin|race|"
    r"pronouns|photo|photograph|number of children|dependants?)\b(?:\s*:|\s+[-–]\s|\s+(?:on|in)\b|\s+\d)", re.I)


def strip_personal_details(cv_text: str) -> str:
    """Blind matching: drop CV lines that are personal details (age, nationality, gender...).

    They say nothing about ability, so they must not reach skill extraction, the
    embeddings or the experience check. tests/test_fairness.py checks this.
    """
    return "\n".join(l for l in (cv_text or "").split("\n") if not _PERSONAL_DETAIL.match(l))


def match(resume_text: str, jd_text: str, top_k: int = 5) -> Dict:
    resume_text = strip_personal_details((resume_text or "").strip()).strip()
    jd_text = (jd_text or "").strip()

    resume_skills = extract_skills(resume_text)
    jd_skills = extract_skills(jd_text)
    required_skills, preferred_skills = required_and_preferred_skills(jd_text)
    matched = sorted(set(resume_skills) & set(jd_skills))
    missing = sorted(set(jd_skills) - set(resume_skills))
    extra = sorted(set(resume_skills) - set(jd_skills))
    # Coverage weights nice-to-have skills at PREFERRED_WEIGHT, required ones at 1.
    weight = {sk: (PREFERRED_WEIGHT if sk in preferred_skills else 1.0) for sk in jd_skills}
    skill_score = (sum(weight[sk] for sk in matched) / sum(weight.values())) if jd_skills else None

    cv_chunks = chunk_text(resume_text)
    jd_lines = requirement_lines(jd_text)

    evidence: List[Dict] = []
    semantic_score = 0.0
    method = "none"
    per_line: List[float] = []
    idx = np.array([], dtype=int)

    if cv_chunks and jd_lines:
        if embedder.load():
            method = "embeddings"
            cv_vecs = embedder.embed(cv_chunks)
            jd_vecs = embedder.embed(jd_lines)
            sims, idx = _search(cv_vecs, jd_vecs)
            per_line = [_semantic_to_percent(float(s)) for s in sims]
        else:
            method = "lexical"
            cv_bows = [_bow(c) for c in cv_chunks]
            sims_list, idx_list = [], []
            for line in jd_lines:
                lb = _bow(line)
                scores = [_lexical_sim(lb, cb) for cb in cv_bows]
                best = int(np.argmax(scores))
                sims_list.append(scores[best])
                idx_list.append(best)
            sims, idx = np.array(sims_list), np.array(idx_list)
            per_line = [_lexical_to_percent(float(s)) for s in sims]

        semantic_score = float(np.mean(per_line))
        # Pick the strongest evidence, then present it in job-description order
        # so the report reads like the advert rather than jumping around.
        selected = sorted(np.argsort(-np.array(per_line))[:top_k].tolist())
        for i in selected:
            supported = per_line[i] > 0
            strength = ("strong" if per_line[i] >= 0.6 else
                        "partial" if per_line[i] >= 0.25 else
                        "weak" if supported else "missing")
            evidence.append({
                "requirement": jd_lines[i],
                "cv_evidence": cv_chunks[int(idx[i])] if supported else None,
                "similarity": round(float(sims[i]), 3),
                "strength": strength,
            })

    if skill_score is None:
        overall = semantic_score
    else:
        overall = SKILL_WEIGHT * skill_score + SEMANTIC_WEIGHT * semantic_score

    cv_quality = signal_quality(resume_text)
    jd_quality = signal_quality(jd_text)
    min_quality = min(cv_quality, jd_quality)
    # No recognised job skills means the headline skill-coverage component is
    # unavailable. That is low evidence confidence even when the prose itself
    # looks fluent (for example, two unrelated nonsense paragraphs), so cap
    # the score rather than presenting a medium-confidence semantic result.
    low_signal = min_quality < 0.50 or not jd_skills
    if low_signal:
        overall = min(overall, 0.15)
        confidence = "low"
        for item in evidence:
            item["strength"] = "low confidence"
    elif min_quality < 0.68:
        confidence = "medium"
    else:
        confidence = "high"

    weak = [jd_lines[i] for i in np.argsort(np.array(per_line))[:3]] if cv_chunks and jd_lines else []
    # The requirements the CV supports least: what to work on first.
    to_strengthen: List[Dict] = []
    if per_line and not low_signal:
        for i in np.argsort(np.array(per_line))[:3]:
            v = per_line[i]
            if v >= 0.6:
                continue  # already strong evidence; nothing to fix
            to_strengthen.append({
                "requirement": jd_lines[i],
                "closest_cv_line": cv_chunks[int(idx[i])] if v > 0 else None,
                "strength": "partial" if v >= 0.25 else "weak" if v > 0 else "missing",
            })

    suggestions: List[str] = []
    if low_signal:
        if not jd_skills:
            suggestions.append(
                "Low evidence confidence: no recognised job skills were found, so "
                "recognised-skill coverage is not available and the score is capped. "
                "Paste the full job description, including its required skills, and run it again."
            )
        else:
            suggestions.append(
                "Low evidence confidence: one or both texts contain too little recognisable "
                "CV/job language, so the score is capped. Paste the full CV and job "
                "description and run it again."
            )
    if missing:
        suggestions.append(
            "Only if this is true and you can evidence it, name these explicitly in your CV: "
            + ", ".join(missing[:8])
            + ". Do not claim qualifications, registrations or experience you do not have."
        )
    if weak and semantic_score < 0.75 and not low_signal:
        suggestions.append(
            "Requirements your CV supports least. If true, add a bullet with evidence for: "
            + " | ".join(w[:90] for w in weak[:2])
        )
    if not re.search(r"\d+\s?%|\d{2,}", resume_text) and not low_signal:
        suggestions.append("Add measurable results (percentages, volumes, time saved) where they are accurate.")
    if not suggestions:
        suggestions.append("Strong indicative match. Mirror the job's wording for your top 3 evidenced skills in your summary.")

    pct = lambda v: round(v * 100, 1)  # noqa: E731
    match_score = pct(overall)
    # Where the points come from, so the UI can explain the score in plain words.
    experience = experience_check(resume_text, jd_text)
    if experience["required_years"] and experience["cv_years"] is None and not low_signal:
        suggestions.append(f"The job asks for {experience['required_years']}+ years of experience. If it is true, "
                           "state your total years clearly (e.g. \"4 years of experience in …\"); "
                           "HireSense could not find it in your CV.")
    breakdown = {
        "skill_weight": None if skill_score is None else SKILL_WEIGHT,
        "semantic_weight": 1.0 if skill_score is None else SEMANTIC_WEIGHT,
        "skill_points": None if skill_score is None else pct(SKILL_WEIGHT * skill_score),
        "semantic_points": pct((1.0 if skill_score is None else SEMANTIC_WEIGHT) * semantic_score),
        "job_skills_recognised": len(jd_skills),
        "job_skills_matched": len(matched),
        "job_skills_nice_to_have": len(preferred_skills),
        "nice_to_have_weight": PREFERRED_WEIGHT,
        "requirements_scored": len(jd_lines),
        "capped_low_signal": bool(low_signal),
    }
    return {
        "match_score": match_score,
        "skill_score": None if skill_score is None else pct(skill_score),
        "semantic_score": pct(semantic_score),
        "matched_skills": matched,
        "missing_skills": missing,
        "missing_required_skills": [sk for sk in missing if sk not in preferred_skills],
        "missing_nice_to_have_skills": [sk for sk in missing if sk in preferred_skills],
        "nice_to_have_skills": preferred_skills,
        "extra_skills": extra,
        "experience": experience,
        "evidence": evidence,
        "suggestions": suggestions,
        "score_breakdown": breakdown,
        "requirements_to_strengthen": to_strengthen,
        "method": method,
        "model": MODEL_NAME if method == "embeddings" else None,
        "weights": {"skills": SKILL_WEIGHT, "semantic": SEMANTIC_WEIGHT},
        "confidence": confidence,
        # Clearer name for UIs: this describes how much recognisable evidence
        # supports the calculation, not how good the match itself is.
        "evidence_confidence": confidence,
        "confidence_score": pct(min_quality),
        "score_band": _score_band(match_score, confidence),
        "low_signal": low_signal,
        "signal_quality": {"resume": cv_quality, "job_description": jd_quality},
        "recognised_job_skills": len(jd_skills),
        "skill_coverage_note": (
            "No skills from the recognised vocabulary were found in the job description, "
            "so recognised-skill coverage is not available."
            if not jd_skills else
            "Coverage is over skills recognised by HireSense's vocabulary, not every requirement in the advert."
        ),
    }
