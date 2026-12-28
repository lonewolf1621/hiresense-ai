"""Daily usage history for the owner: requests, feature use and unique visitors.

Counts are kept per UTC day. With USAGE_FIRESTORE_CREDENTIALS set (a Google
service-account JSON, pasted as the value or given as a file path), each day
is saved to Firestore collection ``usage_daily`` so the history survives the
free server sleeping, restarting and redeploying. Without it the history
lives in memory only.

This store is separate from user accounts: turning it on does not move
accounts into Firebase.

Privacy: no IP addresses, user agents or emails are stored. A visitor is a
short keyed hash that changes every day, so visitors cannot be followed
from one day to the next; it is only used to count distinct visitors.
"""
from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set
import logging

log = logging.getLogger(__name__)

COLLECTION = "usage_daily"
FLUSH_EVERY_SECONDS = 60
MAX_VISITORS_PER_DAY = 20000      # keeps a day's document well under Firestore's 1 MB limit
MEMORY_DAYS = 90

# Successful calls (status < 400) to these routes count as feature use.
FEATURES = {
    ("POST", "/api/match"): "cv_matches",
    ("POST", "/api/match/file"): "cv_matches",
    ("POST", "/api/match/rank"): "cv_rankings",
    ("POST", "/api/match/rank/files"): "cv_rankings",
    ("POST", "/api/jobs/search"): "job_searches",
    ("POST", "/api/resumes/upload"): "resume_uploads",
    ("POST", "/api/applications"): "jobs_tracked",
    ("POST", "/api/auth/register"): "signups",
    ("POST", "/api/auth/login"): "logins",
    ("POST", "/api/auth/password-reset/confirm"): "password_resets",
}
# "Was this score about right?" answers from the matcher (no CV text is stored).
FEEDBACK = ("about_right", "too_high", "too_low")
COUNTERS = ["requests", "errors_5xx", *sorted(set(FEATURES.values())), *(f"feedback_{v}" for v in FEEDBACK)]

# Not real usage: uptime pings, docs, the admin panel itself.
IGNORED = ("/", "/health", "/docs", "/redoc", "/openapi.json")

_lock = threading.Lock()


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _hash_key() -> bytes:
    key = os.getenv("USAGE_SALT") or os.getenv("SECRET_KEY") or os.getenv("ADMIN_TOKEN")
    return key.encode() if key else _RANDOM_KEY


_RANDOM_KEY = secrets.token_bytes(32)


def visitor_hash(raw_id: str, day: Optional[str] = None) -> str:
    """Daily-rotating keyed hash of a visitor id; the raw id is never stored."""
    msg = f"{day or _today()}|{raw_id}".encode()
    return hmac.new(_hash_key(), msg, hashlib.sha256).hexdigest()[:16]


# ---------------------------------------------------------------- backend
def _firestore_client():
    creds = os.getenv("USAGE_FIRESTORE_CREDENTIALS", "").strip()
    if not creds:
        return None
    try:
        from google.cloud import firestore
        from google.oauth2 import service_account
        info = json.loads(creds) if creds.startswith("{") else json.load(open(creds))
        cred = service_account.Credentials.from_service_account_info(info)
        return firestore.Client(project=info.get("project_id"), credentials=cred)
    except Exception as e:  # never break the API because analytics failed
        log.warning(f"[USAGE] Firestore not available, keeping usage in memory: {e}")
        return None


class UsageStore:
    def __init__(self, client=None):
        self.client = client
        self.backend = "firestore" if client is not None else "memory (resets on restart)"
        self.last_error: Optional[str] = None
        self.last_flush: Optional[float] = None
        # Not yet saved (Firestore) or the whole history (memory).
        self._counts: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._visitors: Dict[str, Set[str]] = defaultdict(set)
        # Visitors already saved today, so a visitor is only sent once per day.
        self._saved_visitors: Dict[str, Set[str]] = defaultdict(set)

    # ---------------------------------------------------------- recording
    def record(self, method: str, route: str, status: int, visitor: Optional[str]) -> None:
        if route in IGNORED or route.startswith("/api/admin"):
            return
        day = _today()
        with _lock:
            c = self._counts[day]
            # The front end polls /api/status once a minute per open page: it marks
            # a visitor as present but is not counted as a request.
            if route != "/api/status":
                c["requests"] += 1
            if status >= 500:
                c["errors_5xx"] += 1
            feature = FEATURES.get((method, route))
            if feature and status < 400:
                c[feature] += 1
            if visitor:
                h = visitor_hash(visitor, day)
                seen = self._visitors[day]
                if h not in seen and h not in self._saved_visitors[day] and len(seen) < MAX_VISITORS_PER_DAY:
                    seen.add(h)
            if self.client is None:
                self._trim_memory()

    def count(self, counter: str) -> None:
        """Add one to a named daily counter (e.g. feedback_about_right)."""
        if counter not in COUNTERS:
            raise ValueError(f"unknown counter {counter}")
        with _lock:
            self._counts[_today()][counter] += 1
            if self.client is None:
                self._trim_memory()

    def _trim_memory(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=MEMORY_DAYS)).strftime("%Y-%m-%d")
        for d in [d for d in self._counts if d < cutoff]:
            self._counts.pop(d, None)
            self._visitors.pop(d, None)

    # ---------------------------------------------------------- saving
    def flush(self) -> None:
        """Send pending counts to Firestore as atomic increments."""
        if self.client is None:
            return
        from google.cloud import firestore
        with _lock:
            counts, visitors = self._counts, self._visitors
            self._counts = defaultdict(lambda: defaultdict(int))
            self._visitors = defaultdict(set)
        if not counts and not visitors:
            return
        try:
            batch = self.client.batch()
            for day in set(counts) | set(visitors):
                doc = {k: firestore.Increment(v) for k, v in counts.get(day, {}).items() if v}
                if visitors.get(day):
                    doc["visitors"] = firestore.ArrayUnion(sorted(visitors[day]))
                doc["date"] = day
                batch.set(self.client.collection(COLLECTION).document(day), doc, merge=True)
            batch.commit()
            with _lock:
                for day, v in visitors.items():
                    self._saved_visitors[day] |= v
                for d in [d for d in self._saved_visitors if d < _today()]:
                    self._saved_visitors.pop(d)
            self.last_flush, self.last_error = time.time(), None
        except Exception as e:
            self.last_error = str(e)[:300]
            log.error(f"[USAGE] Flush failed, will retry: {e}")
            with _lock:  # put the counts back so nothing is lost
                for day, c in counts.items():
                    for k, v in c.items():
                        self._counts[day][k] += v
                for day, v in visitors.items():
                    self._visitors[day] |= v

    # ---------------------------------------------------------- reading
    def history(self, days: int = 30) -> List[dict]:
        """One row per day, oldest first, including days with no traffic."""
        days = min(max(days, 1), 365)
        now = datetime.now(timezone.utc)
        dates = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
        stored: Dict[str, dict] = {}
        if self.client is not None:
            try:
                q = (self.client.collection(COLLECTION)
                     .where("date", ">=", dates[0]).where("date", "<=", dates[-1]))
                stored = {d.id: d.to_dict() for d in q.stream()}
            except Exception as e:
                self.last_error = str(e)[:300]
        rows = []
        with _lock:
            for day in dates:
                saved = stored.get(day, {})
                pending = self._counts.get(day, {})
                row = {"date": day}
                for k in COUNTERS:
                    row[k] = int(saved.get(k, 0)) + int(pending.get(k, 0))
                row["unique_visitors"] = len(set(saved.get("visitors", [])) | self._visitors.get(day, set()))
                rows.append(row)
        return rows

    def status(self) -> dict:
        return {"backend": self.backend, "last_saved": self.last_flush, "last_error": self.last_error,
                "save_every_seconds": FLUSH_EVERY_SECONDS if self.client is not None else None}

    def reset(self) -> None:
        """Clear unsaved/in-memory counts (saved Firestore history is kept)."""
        with _lock:
            self._counts.clear(); self._visitors.clear(); self._saved_visitors.clear()


store = UsageStore(_firestore_client())


def _flush_loop() -> None:
    while True:
        time.sleep(FLUSH_EVERY_SECONDS)
        store.flush()


if store.client is not None:
    threading.Thread(target=_flush_loop, daemon=True, name="usage-flush").start()
    atexit.register(store.flush)   # Render stops the server when it sleeps; save first
