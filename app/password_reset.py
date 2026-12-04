"""Forgot password: one-time 6-digit codes sent by email.

Flow: the user asks for a code (POST /api/auth/password-reset/request), we
email it, they type it with a new password (POST /api/auth/password-reset/confirm).

Email goes through Brevo's HTTPS API, because Render's free plan blocks the
normal email ports (SMTP 25/465/587). Set in Render:
  BREVO_API_KEY   - Brevo → Settings → SMTP & API → API keys
  EMAIL_FROM      - a sender address verified in Brevo (Senders, domains & IPs)
  EMAIL_FROM_NAME - optional, default "HireSense AI"

Safety:
- The answer to a code request is the same whether or not the email has an
  account, and the email is sent in the background, so nobody can use this to
  find out who is registered.
- Codes are stored only as hashes, expire after 15 minutes, work once, and are
  cancelled after 5 wrong tries. Requests are rate-limited per email and per client.
- A successful reset signs the account out everywhere (older tokens stop working).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple

import requests

CODE_TTL_SECONDS = 15 * 60
MAX_WRONG_CODES = 5
MAX_REQUESTS_PER_EMAIL_PER_HOUR = 3
MAX_REQUESTS_PER_CLIENT_PER_HOUR = 10
BREVO_URL = "https://api.brevo.com/v3/smtp/email"

_lock = threading.Lock()
_codes: Dict[str, dict] = {}                                    # email -> {hash, salt, expires, wrong}
_by_email: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=20))
_by_client: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=50))


def email_configured() -> bool:
    return bool(os.getenv("BREVO_API_KEY") and os.getenv("EMAIL_FROM"))


def _hash(code: str, salt: bytes) -> str:
    return hashlib.sha256(salt + code.encode()).hexdigest()


def _recent(q: Deque[float], now: float) -> int:
    return sum(1 for t in q if now - t < 3600)


def allow_request(email: str, client: str) -> bool:
    """Rate limit code requests; records the attempt when allowed."""
    now = time.time()
    with _lock:
        if _recent(_by_client[client], now) >= MAX_REQUESTS_PER_CLIENT_PER_HOUR:
            return False
        _by_client[client].append(now)
        if _recent(_by_email[email], now) >= MAX_REQUESTS_PER_EMAIL_PER_HOUR:
            return False
        _by_email[email].append(now)
    return True


def new_code(email: str) -> str:
    """Create a fresh code for this email (replacing any earlier one)."""
    code = f"{secrets.randbelow(10**6):06d}"
    salt = secrets.token_bytes(16)
    with _lock:
        _codes[email] = {"hash": _hash(code, salt), "salt": salt,
                         "expires": time.time() + CODE_TTL_SECONDS, "wrong": 0}
    return code


def check_code(email: str, code: str) -> Tuple[bool, str]:
    """Use up a code. Returns (ok, reason) where reason is shown to the user on failure."""
    code = (code or "").strip()
    with _lock:
        entry = _codes.get(email)
        if not entry or entry["expires"] < time.time():
            _codes.pop(email, None)
            return False, "This code has expired or is not valid. Please ask for a new one."
        if not hmac.compare_digest(entry["hash"], _hash(code, entry["salt"])):
            entry["wrong"] += 1
            left = MAX_WRONG_CODES - entry["wrong"]
            if left <= 0:
                _codes.pop(email, None)
                return False, "Too many wrong codes. Please ask for a new one."
            return False, f"Wrong code. {left} tries left."
        _codes.pop(email, None)
    return True, ""


def reset_state() -> None:
    with _lock:
        _codes.clear(); _by_email.clear(); _by_client.clear()


# ---------------------------------------------------------------- email
def _message(name: Optional[str], code: str) -> str:
    from html import escape
    minutes = CODE_TTL_SECONDS // 60
    hello = f"Hi {escape(name)}," if name else "Hi,"
    return (f"<p>{hello}</p><p>Your HireSense AI password reset code is:</p>"
            f"<p style='font-size:28px;font-weight:bold;letter-spacing:6px'>{code}</p>"
            f"<p>Enter it on the login page within {minutes} minutes to choose a new password.</p>"
            "<p>If you didn't ask to reset your password, you can ignore this email; "
            "your password won't change.</p><p>— HireSense AI</p>")


def send_code_email(to: str, name: Optional[str], code: str) -> None:
    """Send the code with Brevo. Raises on failure (the caller logs it)."""
    html = _message(name, code)
    r = requests.post(BREVO_URL, timeout=15, headers={
        "api-key": os.environ["BREVO_API_KEY"], "accept": "application/json",
        "content-type": "application/json",
    }, json={
        "sender": {"email": os.environ["EMAIL_FROM"], "name": os.getenv("EMAIL_FROM_NAME", "HireSense AI")},
        "to": [{"email": to, **({"name": name} if name else {})}],
        "subject": "Your HireSense AI password reset code",
        "htmlContent": html,
    })
    if r.status_code >= 300:
        raise RuntimeError(f"Brevo answered {r.status_code}: {r.text[:200]}")
