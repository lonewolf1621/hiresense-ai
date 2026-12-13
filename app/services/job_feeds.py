"""Live job listings with full job descriptions, from public job-board APIs.

Sources (queried in parallel, results cached for 30 minutes):

* Remotive   – remote jobs worldwide, no key needed (https://remotive.com).
* Arbeitnow  – jobs across Europe, many remote, no key needed (https://www.arbeitnow.com).
* Adzuna     – UK, US, India and 16 more countries; used only when the
               ADZUNA_APP_ID and ADZUNA_APP_KEY environment variables are set
               (free key from https://developer.adzuna.com). Adzuna returns a
               shortened description; the full advert is behind its link.

Each job is returned in one shape: id, title, company, location, country,
remote, description (plain text), url, source, posted, salary.
"""
from __future__ import annotations

import hashlib
import html as html_lib
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup

TIMEOUT = 15
CACHE_TTL = 30 * 60
HEADERS = {"User-Agent": "HireSense/1.0 (portfolio project; github.com/lonewolf1621/hiresense-ai)"}

# Adzuna country codes (https://developer.adzuna.com/overview).
# Country names and major cities -> country code (also Adzuna's country codes).
COUNTRY_NAMES = {
    "uk": "gb", "united kingdom": "gb", "gb": "gb", "great britain": "gb", "england": "gb",
    "scotland": "gb", "wales": "gb", "northern ireland": "gb",
    "india": "in", "us": "us", "usa": "us", "united states": "us", "germany": "de", "france": "fr",
    "netherlands": "nl", "the netherlands": "nl", "holland": "nl", "canada": "ca", "australia": "au",
    "ireland": "ie", "spain": "es", "italy": "it", "poland": "pl", "singapore": "sg",
    "new zealand": "nz", "south africa": "za", "austria": "at", "belgium": "be", "switzerland": "ch",
    "brazil": "br", "mexico": "mx",
}
CITIES = {
    **dict.fromkeys(["london", "manchester", "birmingham", "edinburgh", "glasgow", "leeds", "bristol",
                     "cambridge", "oxford", "belfast", "cardiff", "liverpool", "newcastle", "sheffield",
                     "nottingham", "reading"], "gb"),
    **dict.fromkeys(["bangalore", "bengaluru", "mumbai", "delhi", "new delhi", "hyderabad", "chennai",
                     "pune", "kolkata", "gurgaon", "gurugram", "noida", "ahmedabad", "visakhapatnam",
                     "vizag", "kochi", "jaipur", "coimbatore"], "in"),
    **dict.fromkeys(["amsterdam", "rotterdam", "utrecht", "the hague", "den haag", "eindhoven",
                     "groningen", "delft", "leiden"], "nl"),
    **dict.fromkeys(["sydney", "melbourne", "brisbane", "perth", "adelaide", "canberra"], "au"),
    **dict.fromkeys(["berlin", "munich", "münchen", "hamburg", "frankfurt", "cologne", "köln",
                     "stuttgart", "düsseldorf", "dusseldorf", "leipzig", "dresden", "nuremberg"], "de"),
    **dict.fromkeys(["paris", "lyon", "toulouse", "marseille", "nantes", "lille"], "fr"),
    **dict.fromkeys(["dublin", "cork", "galway", "limerick"], "ie"),
    **dict.fromkeys(["toronto", "vancouver", "montreal", "ottawa", "calgary", "waterloo"], "ca"),
    **dict.fromkeys(["new york", "san francisco", "seattle", "austin", "boston", "chicago",
                     "los angeles", "denver"], "us"),
}
ADZUNA_COUNTRIES = {**COUNTRY_NAMES, **CITIES}

# Countries offered in the UI: code -> (name, words that mark a remote job as open to it).
COUNTRIES = {
    "gb": ("United Kingdom", ["uk", "united kingdom", "europe", "emea"]),
    "in": ("India", ["india", "asia", "apac"]),
    "us": ("United States", ["usa", "us", "united states", "americas", "north america"]),
    "ca": ("Canada", ["canada", "americas", "north america"]),
    "ie": ("Ireland", ["ireland", "europe", "emea"]),
    "de": ("Germany", ["germany", "europe", "emea"]),
    "nl": ("Netherlands", ["netherlands", "europe", "emea"]),
    "fr": ("France", ["france", "europe", "emea"]),
    "au": ("Australia", ["australia", "apac"]),
    "sg": ("Singapore", ["singapore", "asia", "apac"]),
}
GLOBAL_WORDS = ("worldwide", "anywhere", "global")
INDEED_DOMAINS = {
    "us": ("Indeed", "www.indeed.com"), "nl": ("Indeed Netherlands", "nl.indeed.com"),
    "de": ("Indeed Germany", "de.indeed.com"), "fr": ("Indeed France", "fr.indeed.com"),
    "ie": ("Indeed Ireland", "ie.indeed.com"), "ca": ("Indeed Canada", "ca.indeed.com"),
    "sg": ("Indeed Singapore", "sg.indeed.com"),
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def job_site_links(keyword: str, location: str = "", country: Optional[str] = None) -> List[Dict]:
    """Search links on the job sites people actually use in that country.

    These sites have no public API, so HireSense links to their own search
    results for the same keyword and location instead of copying listings.
    """
    from urllib.parse import quote_plus
    kw, loc = (keyword or "").strip(), (location or "").strip()
    k, l, ks, ls = quote_plus(kw), quote_plus(loc), _slug(kw), _slug(loc)
    cc = (country or "").lower()
    place = loc or (COUNTRIES[cc][0] if cc in COUNTRIES else "")
    links = [{"name": "LinkedIn", "url": f"https://www.linkedin.com/jobs/search/?keywords={k}&location={quote_plus(place)}"}]
    if cc == "in":
        links += [
            {"name": "Naukri", "url": f"https://www.naukri.com/{ks}-jobs" + (f"-in-{ls}" if ls else "")},
            {"name": "Indeed India", "url": f"https://in.indeed.com/jobs?q={k}&l={l}"},
            {"name": "foundit", "url": f"https://www.foundit.in/srp/results?query={k}" + (f"&locations={l}" if loc else "")},
            {"name": "Internshala", "url": f"https://internshala.com/jobs/{ks}-jobs" + (f"-in-{ls}" if ls else "") + "/"},
            {"name": "Shine", "url": f"https://www.shine.com/job-search/{ks}-jobs" + (f"-in-{ls}" if ls else "")},
        ]
    elif cc == "gb":
        links += [
            {"name": "Indeed UK", "url": f"https://uk.indeed.com/jobs?q={k}&l={l}"},
            {"name": "Reed", "url": f"https://www.reed.co.uk/jobs/{ks}-jobs" + (f"-in-{ls}" if ls else "")},
            {"name": "Totaljobs", "url": f"https://www.totaljobs.com/jobs/{ks}" + (f"/in-{ls}" if ls else "")},
            {"name": "CV-Library", "url": f"https://www.cv-library.co.uk/{ks}-jobs" + (f"-in-{ls}" if ls else "")},
        ]
    elif cc == "au":
        links += [
            {"name": "Seek", "url": f"https://www.seek.com.au/{ks}-jobs" + (f"/in-{ls}" if ls else "")},
            {"name": "Indeed Australia", "url": f"https://au.indeed.com/jobs?q={k}&l={l}"},
        ]
    elif cc in INDEED_DOMAINS:
        name, domain = INDEED_DOMAINS[cc]
        links.append({"name": name, "url": f"https://{domain}/jobs?q={k}&l={l}"})
    else:
        links.append({"name": "Indeed", "url": f"https://www.indeed.com/jobs?q={k}&l={quote_plus(place)}"})
    return links


_cache: Dict[tuple, tuple] = {}
_cache_lock = threading.Lock()


def html_to_text(html: str) -> str:
    """Convert feed HTML (including entity-encoded HTML) to safe plain text.

    Some feeds, notably Adzuna, return descriptions such as
    ``&lt;p&gt;About &amp;amp; role&lt;/p&gt;``.  BeautifulSoup alone treats
    that as literal text, so unescape first (repeatedly, for double-encoded
    payloads), remove executable/non-content elements, then preserve basic
    paragraph and bullet structure.
    """
    if not html:
        return ""
    text = str(html)
    for _ in range(3):
        unescaped = html_lib.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    soup = BeautifulSoup(text, "lxml")
    for tag in soup.find_all(["script", "style", "noscript", "iframe", "svg", "head"]):
        tag.decompose()
    for li in soup.find_all("li"):
        li.insert_before("\n• ")
    for tag in soup.find_all(["p", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6",
                              "ul", "ol", "tr", "blockquote", "section", "article"]):
        tag.insert_after("\n")
    text = soup.get_text()
    # A final unescape handles entities that were intentionally nested in
    # text nodes; then collapse only horizontal whitespace and blank lines.
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# Descriptive alias used at search/display boundaries.
clean_job_description = html_to_text


def _job_id(source: str, key: str) -> str:
    return f"{source.lower()}-" + hashlib.sha1(key.encode()).hexdigest()[:12]


def _words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9+#.]+", (text or "").lower()) if w]


def _normalise_phrase(text: str) -> str:
    """Lower-case, punctuation-light text for phrase/token relevance checks."""
    text = re.sub(r"[^a-z0-9+#.]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", text).strip()


def _token_variants(word: str) -> set:
    variants = {word}
    if word.endswith("ies") and len(word) > 4:
        variants.add(word[:-3] + "y")
    if word.endswith("s") and len(word) > 3:
        variants.add(word[:-1])
    if word == "analytics":
        variants.add("analytic")
    if word == "analytic":
        variants.add("analytics")
    return variants


def _contains_token(text: str, word: str) -> bool:
    tokens = set(_words(text))
    return bool(tokens & _token_variants(word))


def _contains_phrase(text: str, phrase: str) -> bool:
    return f" {_normalise_phrase(phrase)} " in f" {_normalise_phrase(text)} "


_QUERY_EXPANSIONS = {
    "ml": ["machine learning"],
    "ai": ["artificial intelligence"],
    "bi": ["business intelligence"],
    "data analyst": ["analytics analyst", "data analytics", "business intelligence analyst",
                      "reporting analyst", "analytics engineer"],
    "machine learning engineer": ["ml engineer", "ai engineer", "machine learning"],
    "ml engineer": ["machine learning engineer", "ai engineer", "machine learning"],
    "ai engineer": ["artificial intelligence engineer", "machine learning engineer", "ml engineer"],
    "data scientist": ["data science", "machine learning scientist"],
    "data engineer": ["analytics engineer", "data platform engineer"],
}


def relevance_score(job: Dict, keyword: str) -> int:
    """Score title/tags strongly and description weakly for a search phrase.

    This is a gate against broad job-board search results: a Data Analyst
    search should not surface sales, office-assistant, service-desk or writer
    roles merely because a long description mentions data once.
    """
    query = _normalise_phrase(keyword)
    words = [w for w in _words(query) if w not in {"senior", "junior", "lead", "principal", "staff"}]
    if not words:
        return 100
    title = job.get("title", "")
    tags = " ".join(str(t) for t in job.get("tags", []) or [])
    description = job.get("description", "")
    score = 0

    expansions = _QUERY_EXPANSIONS.get(query, [])
    if _contains_phrase(title, query):
        score = max(score, 100)
    elif any(_contains_phrase(title, phrase) for phrase in expansions):
        score = max(score, 92)
    elif all(_contains_token(title, w) for w in words):
        score = max(score, 85)
    else:
        title_hits = sum(_contains_token(title, w) for w in words)
        if title_hits:
            score = max(score, 18 * title_hits)
        # Genuine neighbouring analytics titles for analyst searches.
        if "analyst" in words and any(_contains_token(title, w) for w in
                                       ("analyst", "analytics", "reporting")) and any(
                _contains_phrase(title, phrase) for phrase in
                ("data", "analytics", "business intelligence", "reporting", "insight", "insights")):
            score = max(score, 62)
        if "engineer" in words and _contains_token(title, "engineer") and title_hits >= 2:
            score = max(score, 62)

    if _contains_phrase(tags, query) or any(_contains_phrase(tags, p) for p in expansions):
        score = max(score, 60)
    elif all(_contains_token(tags, w) for w in words):
        score = max(score, 52)
    else:
        tag_hits = sum(_contains_token(tags, w) for w in words)
        if tag_hits:
            score = max(score, 12 * tag_hits)

    if _contains_phrase(description, query) or any(_contains_phrase(description, p) for p in expansions):
        score = max(score, 34)
        # A generic shared word such as "analyst" is not enough: an IT
        # Service Desk Analyst is not a Data Analyst just because the long
        # description mentions the searched role.
        specific_title_hit = any(_contains_token(title, w) for w in words
                                 if w not in {"analyst", "engineer", "manager", "developer"})
        if specific_title_hit:
            score = max(score, 52)
    elif all(_contains_token(description, w) for w in words):
        score = max(score, 24)
        specific_title_hit = any(_contains_token(title, w) for w in words
                                 if w not in {"analyst", "engineer", "manager", "developer"})
        if specific_title_hit:
            score = max(score, 46)
    # Clearly different functions stay below the multi-word gate unless the
    # exact searched phrase is in the title (e.g. "Sales Data Analyst").
    different_function = any(_contains_phrase(title, phrase) for phrase in (
        "service desk", "help desk", "office assistant", "inside sales",
        "sales representative", "customer support", "freelance writer",
        "product manager", "produktspezialist", "produktmanager"))
    if different_function and not _contains_phrase(title, query):
        score = min(score, 40)
    return score


def _is_relevant(job: Dict, keyword: str) -> bool:
    words = _words(keyword)
    threshold = 20 if len(words) <= 1 else 45
    return relevance_score(job, keyword) >= threshold


def _matches_keyword(job: Dict, keyword: str) -> bool:
    return _is_relevant(job, keyword)


_CURRENCY_BY_COUNTRY = {
    "gb": "£", "in": "₹", "us": "$", "ca": "$", "au": "$", "sg": "S$",
    "de": "€", "fr": "€", "nl": "€", "ie": "€",
}


def _format_salary_amount(amount: float, currency: str) -> str:
    if amount >= 1000:
        value = amount / 1000
        text = f"{value:.1f}".rstrip("0").rstrip(".") + "k"
    elif amount == int(amount):
        text = f"{int(amount):,}"
    else:
        text = f"{amount:,.2f}".rstrip("0").rstrip(".")
    return f"{currency}{text}" if currency else text


def normalise_salary(raw, country: Optional[str] = None) -> str:
    """Return a clean salary string, or '' when the source value is unsafe.

    Job feeds occasionally emit malformed values such as ``35, 3k-52k``.
    Displaying those verbatim damages trust, so ambiguous values are omitted
    rather than guessed.
    """
    if raw is None:
        return ""
    if isinstance(raw, (int, float)):
        if raw <= 0:
            return ""
        return _format_salary_amount(float(raw), _CURRENCY_BY_COUNTRY.get((country or "").lower(), ""))
    text = str(raw).strip()
    if not text or text.lower() in {"competitive", "not disclosed", "undisclosed", "n/a"}:
        return ""
    # The known malformed pattern has a comma used as a broken thousands
    # separator followed by another k amount; never show it verbatim.
    if re.search(r"\d\s*,\s*\d+(?:\.\d+)?\s*k\b", text, re.I):
        return ""
    currency = ""
    for symbol in ("S$", "£", "€", "₹", "$"):
        if symbol in text:
            currency = symbol
            break
    if not currency:
        code = re.search(r"\b(GBP|EUR|USD|INR|CAD|AUD|SGD)\b", text, re.I)
        if code:
            currency = {"GBP": "£", "EUR": "€", "USD": "$", "INR": "₹",
                        "CAD": "$", "AUD": "$", "SGD": "S$"}[code.group(1).upper()]
    explicit_currency = bool(currency)
    if not currency and country:
        currency = _CURRENCY_BY_COUNTRY.get(country.lower(), "")
    amounts = []
    for match in re.finditer(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(k)?\b", text, re.I):
        amount = float(match.group(1).replace(",", ""))
        if match.group(2):
            amount *= 1000
        amounts.append(amount)
    if not amounts or len(amounts) > 2 or any(a <= 0 for a in amounts):
        return ""
    # Reject implausible bare numbers that are probably years, IDs or counts.
    if not explicit_currency and not re.search(r"\bk\b|salary|per\s+(year|annum|month|hour)|/\s*(year|month|hour)", text, re.I):
        if max(amounts) < 10000:
            return ""
    if len(amounts) == 2 and amounts[1] < amounts[0]:
        return ""
    period = ""
    if re.search(r"per\s+hour|hourly|/\s*(hour|hr)\b", text, re.I):
        period = "/hour"
    elif re.search(r"per\s+month|monthly|/\s*month\b", text, re.I):
        period = "/month"
    if len(amounts) == 2 and amounts[0] != amounts[1]:
        return (f"{_format_salary_amount(amounts[0], currency)}–"
                f"{_format_salary_amount(amounts[1], currency)}{period}")
    return f"{_format_salary_amount(amounts[0], currency)}{period}"


def classify(job: Dict, location: str = "", country: Optional[str] = None) -> Optional[str]:
    """How a job fits the (optional) country and city/region.

    Returns "local" (based there), "remote_country" (remote, open to that
    country or region), "remote_worldwide" (remote, open anywhere), "any"
    (no filter given) or None (does not fit).
    """
    loc = (location or "").strip().lower()
    remote_only = loc == "remote"
    if loc in {"any", "anywhere", "worldwide", "all", "remote"}:
        loc = ""
    cc = (country or "").lower() or ADZUNA_COUNTRIES.get(loc, "")
    if loc in COUNTRY_NAMES:          # the location just names a country
        loc = ""
    if remote_only and not job["remote"]:
        return None

    place = (job["location"] + " " + job.get("country", "")).lower()
    scope = job.get("remote_scope", "").lower()
    worldwide = job["remote"] and (not scope or any(w in scope for w in GLOBAL_WORDS))

    if not cc and not loc:
        return "any"
    if cc in COUNTRIES:
        name, words = COUNTRIES[cc]
        country_places = [k for k, v in ADZUNA_COUNTRIES.items() if v == cc and len(k) > 2]
        in_country = (job.get("country", "").lower() == cc or name.lower() in place
                      or any(re.search(rf"\b{re.escape(p)}\b", place) for p in country_places))
        if in_country and not job["remote"] and (not loc or loc in place):
            return "local"
        if job["remote"]:
            if in_country or any(w in scope for w in words):
                return "remote_country"
            if worldwide:
                return "remote_worldwide"
        return None
    # A city/region with no known country.
    if loc in place and not job["remote"]:
        return "local"
    if job["remote"] and loc in scope:
        return "remote_country"
    return "remote_worldwide" if worldwide else None


def _matches_location(job: Dict, location: str, country: Optional[str] = None) -> bool:
    return classify(job, location, country) is not None


def fetch_remotive(keyword: str) -> List[Dict]:
    r = requests.get("https://remotive.com/api/remote-jobs", params={"search": keyword, "limit": 100},
                     headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    jobs = []
    for j in r.json().get("jobs", []):
        scope = j.get("candidate_required_location") or "Worldwide"
        jobs.append({
            "id": _job_id("remotive", str(j.get("id") or j.get("url"))),
            "title": j.get("title", ""),
            "company": j.get("company_name", ""),
            "location": f"Remote ({scope})",
            "remote_scope": scope,
            "country": "",
            "remote": True,
            "description": html_to_text(j.get("description", "")),
            "url": j.get("url", ""),
            "source": "Remotive",
            "posted": (j.get("publication_date") or "")[:10],
            "salary": normalise_salary(j.get("salary") or ""),
            "tags": j.get("tags") or [],
        })
    return jobs


def fetch_arbeitnow(keyword: str, pages: int = 2) -> List[Dict]:
    jobs = []
    for page in range(1, pages + 1):
        r = requests.get("https://www.arbeitnow.com/api/job-board-api", params={"page": page},
                         headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        for j in r.json().get("data", []):
            created = j.get("created_at")
            jobs.append({
                "id": _job_id("arbeitnow", j.get("slug") or j.get("url", "")),
                "title": j.get("title", ""),
                "company": j.get("company_name", ""),
                "location": j.get("location", "") + (" · remote" if j.get("remote") else ""),
                "remote_scope": "Europe" if j.get("remote") else "",
                "country": "",
                "remote": bool(j.get("remote")),
                "description": html_to_text(j.get("description", "")),
                "url": j.get("url", ""),
                "source": "Arbeitnow",
                "posted": datetime.fromtimestamp(created, timezone.utc).strftime("%Y-%m-%d") if created else "",
                "salary": "",
                "tags": (j.get("tags") or []) + (j.get("job_types") or []),
            })
    return [j for j in jobs if _matches_keyword(j, keyword)]


def adzuna_enabled() -> bool:
    return bool(os.getenv("ADZUNA_APP_ID") and os.getenv("ADZUNA_APP_KEY"))


def fetch_adzuna(keyword: str, location: str, country: Optional[str]) -> List[Dict]:
    if not adzuna_enabled():
        return []
    loc = (location or "").strip().lower()
    cc = (country or ADZUNA_COUNTRIES.get(loc) or "gb").lower()
    # A country name picks the Adzuna country; a city or region is passed as "where".
    is_country = loc in COUNTRY_NAMES
    where = "" if is_country or loc in {"", "remote", "any", "anywhere", "worldwide", "all"} else location
    params = {"app_id": os.getenv("ADZUNA_APP_ID"), "app_key": os.getenv("ADZUNA_APP_KEY"),
              "what": keyword, "results_per_page": 30, "content-type": "application/json"}
    if where:
        params["where"] = where
    r = requests.get(f"https://api.adzuna.com/v1/api/jobs/{cc}/search/1", params=params,
                     headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    jobs = []
    for j in r.json().get("results", []):
        lo, hi = j.get("salary_min"), j.get("salary_max")
        salary = (normalise_salary(f"{lo}-{hi}", cc) if lo and hi and lo != hi
                  else normalise_salary(lo, cc))
        jobs.append({
            "id": _job_id("adzuna", str(j.get("id"))),
            "title": j.get("title", ""),
            "company": (j.get("company") or {}).get("display_name", ""),
            "location": (j.get("location") or {}).get("display_name", ""),
            "remote_scope": "",
            "country": cc.upper(),
            "remote": "remote" in (j.get("title", "") + j.get("description", "")).lower(),
            "description": html_to_text(j.get("description", "")) + "\n\n(Shortened by Adzuna; full advert at the link.)",
            "url": j.get("redirect_url", ""),
            "source": "Adzuna",
            "posted": (j.get("created") or "")[:10],
            "salary": salary,
            "tags": [],
        })
    return jobs


def _cached(key: tuple, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def available_sources() -> List[str]:
    return ["Remotive", "Arbeitnow"] + (["Adzuna"] if adzuna_enabled() else [])


def search(keyword: str, location: str = "", source: Optional[str] = None,
           country: Optional[str] = None, limit: int = 50) -> Dict:
    """Search every enabled source; return jobs with full descriptions plus per-source status."""
    keyword = (keyword or "").strip()
    wanted = {s.lower() for s in available_sources()}
    if source and source.lower() != "all":
        wanted &= {source.lower()}

    tasks = {
        "remotive": lambda: _cached(("remotive", keyword.lower()), lambda: fetch_remotive(keyword)),
        "arbeitnow": lambda: _cached(("arbeitnow", keyword.lower()), lambda: fetch_arbeitnow(keyword)),
        "adzuna": lambda: _cached(("adzuna", keyword.lower(), (location or "").lower(), country),
                                  lambda: fetch_adzuna(keyword, location, country)),
    }
    status, jobs = {}, []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {name: pool.submit(fn) for name, fn in tasks.items() if name in wanted}
        for name, fut in futures.items():
            try:
                found = fut.result()
                kept = []
                for j in found:
                    score = relevance_score(j, keyword)
                    if score < (20 if len(_words(keyword)) <= 1 else 45):
                        continue
                    # Adzuna already filtered by country/location server-side.
                    fit = "local" if name == "adzuna" else classify(j, location, country)
                    if fit:
                        salary_country = j.get("country") or (country if name == "adzuna" else None)
                        kept.append({**j, "fit": fit, "relevance_score": score,
                                     "title": clean_job_description(j.get("title", "")),
                                     "company": clean_job_description(j.get("company", "")),
                                     "location": clean_job_description(j.get("location", "")),
                                     "description": clean_job_description(j.get("description", "")),
                                     "salary": normalise_salary(j.get("salary", ""), salary_country)})
                found = kept
                jobs.extend(found)
                status[name] = {"ok": True, "count": len(found)}
            except Exception as e:  # one feed failing must not break the search
                status[name] = {"ok": False, "error": type(e).__name__}

    order = {"local": 0, "remote_country": 1, "any": 1, "remote_worldwide": 2}
    jobs.sort(key=lambda x: x.get("posted", ""), reverse=True)
    jobs.sort(key=lambda x: order.get(x.get("fit"), 3))   # location fit second
    jobs.sort(key=lambda x: x.get("relevance_score", 0), reverse=True)  # relevance first
    seen, unique = set(), []
    for j in jobs:
        k = (j["title"].lower(), j["company"].lower())
        if k not in seen:
            seen.add(k)
            unique.append(j)
    fits = {f: sum(j.get("fit") == f for j in unique) for f in ("local", "remote_country", "remote_worldwide")}
    return {"total": len(unique), "jobs": unique[:limit], "sources": status, "fit_counts": fits,
            "other_sites": job_site_links(keyword, location, country or ADZUNA_COUNTRIES.get((location or "").strip().lower()))}
