"""Per-visitor rate limits for the public, unauthenticated endpoints.

Matching is CPU-heavy and needs no account, so without a limit one script could
keep the free server busy for everyone. Limits are per visitor: the Streamlit
front end calls the API from its own server, so visitors are told apart by the
X-Visitor-Id header it sends (one id per browser session), and direct API
callers by their address.

Defaults (override with environment variables):
  RATE_LIMIT_MATCH_PER_MINUTE=20, RATE_LIMIT_MATCH_PER_HOUR=200
  RATE_LIMIT_FEEDBACK_PER_MINUTE=10, RATE_LIMIT_FEEDBACK_PER_HOUR=60
"""
from __future__ import annotations

import math
import os
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple

GROUPS = {
    # path prefix -> group name
    "/api/match": "match",
    "/api/feedback": "feedback",
}
DEFAULTS = {"match": (20, 200), "feedback": (10, 60)}

_lock = threading.Lock()
_hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)


def group_for(path: str) -> Optional[str]:
    for prefix, group in GROUPS.items():
        if path == prefix or path.startswith(prefix + "/"):
            return group
    return None


def limits(group: str) -> Tuple[int, int]:
    per_min, per_hour = DEFAULTS[group]
    g = group.upper()
    return (int(os.getenv(f"RATE_LIMIT_{g}_PER_MINUTE", per_min)),
            int(os.getenv(f"RATE_LIMIT_{g}_PER_HOUR", per_hour)))


def check(group: str, visitor: str, now: Optional[float] = None) -> Optional[int]:
    """Record a request. Returns None if allowed, else seconds to wait."""
    now = time.time() if now is None else now
    per_min, per_hour = limits(group)
    with _lock:
        q = _hits[(group, visitor)]
        while q and now - q[0] >= 3600:
            q.popleft()
        last_minute = [t for t in q if now - t < 60]
        if len(last_minute) >= per_min:
            return max(1, math.ceil(60 - (now - last_minute[0])))
        if len(q) >= per_hour:
            return max(1, math.ceil(3600 - (now - q[0])))
        q.append(now)
        if len(_hits) > 50_000:  # forget idle visitors so memory stays bounded
            for key in [k for k, v in _hits.items() if not v or now - v[-1] >= 3600]:
                _hits.pop(key, None)
    return None


def reset() -> None:
    with _lock:
        _hits.clear()
