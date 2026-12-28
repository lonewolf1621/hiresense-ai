import hashlib
import html as html_lib
from pathlib import Path
import io
import re
import streamlit as st
import requests
import json
from datetime import datetime
import pandas as pd
from streamlit_option_menu import option_menu
import time

# ============= CONFIG =============
import os
API_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8000/api")
st.set_page_config(page_title="HireSense AI", page_icon="🎯", layout="wide")

# ============= SESSION STATE =============
if 'token' not in st.session_state:
    st.session_state.token = None
if 'user_id' not in st.session_state:
    st.session_state.user_id = None
if 'user_name' not in st.session_state:
    st.session_state.user_name = None

# ============= HELPER FUNCTIONS =============
if 'visitor_id' not in st.session_state:
    # Anonymous id for this browser session, so the owner's usage page can count
    # unique visitors (the API only keeps a daily-rotating hash of it).
    import uuid
    st.session_state.visitor_id = uuid.uuid4().hex


def visitor_headers():
    if not st.session_state.get("visitor_id"):
        import uuid
        st.session_state.visitor_id = uuid.uuid4().hex
    return {"X-Visitor-Id": st.session_state.visitor_id}


def get_headers():
    """Get request headers with auth token"""
    if st.session_state.get("token"):
        return {"Authorization": f"Bearer {st.session_state.token}", **visitor_headers()}
    return visitor_headers()

API_TIMEOUT = 90  # the free Render API can take ~1 minute to wake from sleep
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


def _hash_text(*parts):
    return hashlib.sha256("\0".join(str(x or "") for x in parts).encode("utf-8")).hexdigest()


def _file_signature(uploaded):
    if uploaded is None:
        return None
    data = uploaded.getvalue()
    return (uploaded.name, len(data), hashlib.sha256(data).hexdigest())


def _rounded_percent(value):
    return int(round(float(value or 0)))


def _set_flash(message, kind="success"):
    """Queue a confirmation that survives the rerun after an action."""
    st.session_state.flash_message = (kind, message)


def _show_flash():
    flash = st.session_state.pop("flash_message", None)
    if not flash:
        return
    kind, message = flash
    if kind == "error":
        st.error(message)
    elif kind == "warning":
        st.warning(message)
    elif kind == "info":
        st.info(message)
    else:
        st.success(message)
    try:
        st.toast(message)
    except Exception:
        pass


def _clear_session_state(state, preserve_registration=False):
    """Clear account/widget state on logout, preserving harmless caches.

    ``preserve_registration`` is used only for an explicit logout: a queued
    Enter-plus-click registration submission can be delivered after the
    auto-login/logout transition, and the short-lived guard must survive that
    transition so it is ignored instead of reaching the API as a duplicate.
    It is deliberately not preserved after an expired-token/demo-reset clear,
    where the account may no longer exist and re-registering must be allowed.
    """
    preserve_keys = ["visitor_id", "api_wake_started", "site_status",
                     "status_checked", "flash_message"]
    if preserve_registration:
        preserve_keys += ["registration_guard", "registration_completed_key"]
    preserve = {key: state[key] for key in preserve_keys if key in state}
    for key in list(state.keys()):
        del state[key]
    state.update(preserve)
    state["token"] = None
    state["user_id"] = None
    state["user_name"] = None


def _filtered_applications(apps, status_filter):
    if status_filter == "All":
        return list(apps)
    return [a for a in apps if a.get("status") == status_filter]


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _is_valid_email(email):
    return bool(_EMAIL_RE.match((email or "").strip()))


def _auth_failure_message(status_code, detail, had_token, endpoint):
    """Message for an expired/invalid account token, or None if not auth expiry.

    Login/register/password-reset 401s are ordinary credential failures and
    must not clear a session or be described as an expired demo account.
    """
    if status_code != 401 or not had_token:
        return None
    if (endpoint or "").startswith(("/auth/login", "/auth/register", "/auth/password-reset")):
        return None
    detail_text = str(detail or "")
    if detail_text not in {
        "Invalid token", "Token expired", "Not authenticated",
        "Account no longer exists", "Your password was changed. Please log in again.",
    }:
        return None
    return ("Your session has expired or the demo server restarted and reset demo accounts. "
            "Please log in again; if this was a demo account, register again.")


def _handle_auth_failure(status_code, detail, endpoint):
    """Clear a dead account session and return to login; returns True if handled."""
    message = _auth_failure_message(
        status_code, detail, bool(st.session_state.get("token")), endpoint)
    if not message:
        return False
    _set_flash(message, "warning")
    _clear_session_state(st.session_state)
    st.rerun()
    return True  # pragma: no cover - st.rerun raises in Streamlit


def _clean_job_description(text):
    """Defensive display cleanup for entity-encoded HTML from any job feed."""
    if not text:
        return ""
    cleaned = str(text)
    for _ in range(3):
        unescaped = html_lib.unescape(cleaned)
        if unescaped == cleaned:
            break
        cleaned = unescaped
    # Remove executable/non-content blocks before generic tag stripping.
    cleaned = re.sub(r"<(script|style|noscript|iframe|svg|head)\b[^>]*>.*?</\1\s*>",
                     "", cleaned, flags=re.I | re.S)
    cleaned = re.sub(r"<li\b[^>]*>", "\n• ", cleaned, flags=re.I)
    cleaned = re.sub(r"</li\s*>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"</(p|div|h[1-6]|ul|ol|tr|blockquote|section|article)\s*>",
                     "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = html_lib.unescape(cleaned)
    cleaned = re.sub(r"[ \t\xa0]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _mark_job_expanded(job_id, state=None):
    (st.session_state if state is None else state)["expanded_job_id"] = job_id


def _job_expanded(job_id, state=None):
    return (st.session_state if state is None else state).get("expanded_job_id") == job_id


def _job_identity_keys(job):
    """Keys that identify the same advert across feeds/sections."""
    keys = []
    if job.get("id"):
        keys.append(("id", str(job["id"])))
    url = (job.get("url") or "").strip().lower().rstrip("/")
    if url:
        keys.append(("url", url))
    title = re.sub(r"\s+", " ", (job.get("title") or "").strip().lower())
    company = re.sub(r"\s+", " ", (job.get("company") or "").strip().lower())
    location = re.sub(r"\s+", " ", (job.get("location") or "").strip().lower())
    if title and company:
        # Same title/company/location from two feeds is the same advert with
        # an identical card header; rendering both looks like a duplicate.
        keys.append(("advert", title, company, location))
    return keys


def _dedupe_jobs(jobs):
    """Each advert once, in feed order, keeping the richest/local copy."""
    unique, seen = [], {}
    for job in jobs or []:
        keys = _job_identity_keys(job)
        match = next((seen[k] for k in keys if k in seen), None)
        if match is None:
            kept = dict(job)
            unique.append(kept)
            for key in keys:
                seen[key] = kept
            continue
        # Merge anything the kept copy lacks; prefer a local listing and the
        # longer description so de-duplication never loses information.
        for field, value in job.items():
            if value and not match.get(field):
                match[field] = value
        if len(job.get("description") or "") > len(match.get("description") or ""):
            match["description"] = job["description"]
        if job.get("fit") == "local" and match.get("fit") != "local":
            match.update({k: job[k] for k in ("fit", "location", "remote", "url")
                          if job.get(k)})
        for key in keys:
            seen.setdefault(key, match)
    return unique


def _apply_tracking_response(state, job, requested_status, resp):
    """Update session tracking from an /applications response; return flash text.

    The API is authoritative: it transitions Saved -> Applied and refuses to
    downgrade Applied/Interview back to Saved, returning the real status.
    """
    resp = resp or {}
    existing_status = state.setdefault("job_tracking_state", {}).get(job["id"])
    status = resp.get("status") or existing_status or requested_status
    state["job_tracking_state"][job["id"]] = status
    if resp.get("application_id"):
        state.setdefault("job_tracking_application_ids", {})[job["id"]] = resp["application_id"]
    title = f"{job['title']} at {job['company']}"
    if resp.get("updated") and status == "Applied":
        return f"✅ Applied: {title} — moved from Saved in My Applications."
    if resp.get("message") == "Already tracked":
        if requested_status == "Saved" and status != "Saved":
            return (f"ℹ️ Already in My Applications as {status}: {title} "
                    f"(not downgraded to Saved).")
        return f"ℹ️ Already in My Applications as {status}: {title}."
    return f"✅ {status}: {title} — see My Applications."


def _registration_attempt_key(name, email, phone, password):
    return _hash_text(name.strip().lower(), email.strip().lower(), phone.strip(), password)


# A double-submit (Enter in the password field, then a click on Register in
# the still-visible old form) is delivered seconds later, sometimes after
# auto-login and even after a logout. Remember the completed registration
# briefly in this browser session so the repeat is ignored. The window is
# short so a genuinely new attempt later still reaches the API and gets the
# clean "already exists, log in instead" message.
REGISTRATION_GUARD_SECONDS = 600


def _remember_completed_registration(state, name, email, phone, password, now=None):
    state["registration_guard"] = {
        "attempt_key": _registration_attempt_key(name, email, phone, password),
        "email_key": _hash_text(email.strip().lower()),
        "completed_at": time.time() if now is None else now,
    }
    # Kept for backward compatibility with the earlier guard.
    state["registration_completed_key"] = state["registration_guard"]["attempt_key"]


def _registration_guard_message(state, name, email, phone, password, now=None):
    """Message if this submit repeats a just-completed registration, else None."""
    guard = state.get("registration_guard") or {}
    if not guard:
        return None
    completed_at = guard.get("completed_at") or 0
    if (time.time() if now is None else now) - completed_at > REGISTRATION_GUARD_SECONDS:
        state.pop("registration_guard", None)
        state.pop("registration_completed_key", None)
        return None
    attempt_key = _registration_attempt_key(name, email, phone, password)
    email_key = _hash_text(email.strip().lower())
    if guard.get("attempt_key") == attempt_key or guard.get("email_key") == email_key:
        if state.get("token"):
            return "✅ You are already signed in."
        return ("This registration was already submitted in this browser session. "
                "Log in with the email and password you chose.")
    return None


PROFILE_ROLE_OPTIONS = ["ML Engineer", "AI Engineer", "Data Scientist", "Data Analyst",
                        "Data Engineer", "Software Engineer", "Senior Developer", "Tech Lead",
                        "Architect", "Manager", "Freelancer"]
PROFILE_CITY_OPTIONS = ["London", "Manchester", "Birmingham", "Leeds", "Edinburgh", "Glasgow",
                        "Bangalore", "Hyderabad", "Pune", "Delhi", "Mumbai", "Remote"]


def wake_api():
    """Start waking the API in the background as soon as someone opens the app."""
    if st.session_state.get("api_wake_started"):
        return
    st.session_state.api_wake_started = True
    import threading
    root = API_BASE_URL[:-4] if API_BASE_URL.endswith("/api") else API_BASE_URL

    def _wake():
        try:
            requests.get(f"{root}/health", timeout=API_TIMEOUT)
        except requests.exceptions.RequestException:
            pass

    threading.Thread(target=_wake, daemon=True).start()


def api_call(method, endpoint, data=None):
    """Call the API; returns (ok, json_or_message)."""
    url = f"{API_BASE_URL}{endpoint}"
    try:
        response = requests.request(method, url, json=data, headers=get_headers(), timeout=API_TIMEOUT)
    except requests.exceptions.Timeout:
        return False, "The server is still waking up (free hosting sleeps when idle). Please try again in a few seconds."
    except requests.exceptions.ConnectionError:
        return False, "Could not reach the server. Please try again in a minute."
    except Exception as e:
        return False, str(e)
    if response.status_code in (200, 201):
        return True, response.json()
    try:
        detail = response.json().get("detail", response.text)
    except ValueError:
        detail = response.text or f"HTTP {response.status_code}"
    if isinstance(detail, list):  # FastAPI validation errors
        detail = "; ".join(f"{d.get('loc', [''])[-1]}: {d.get('msg')}" for d in detail)
    _handle_auth_failure(response.status_code, detail, endpoint)
    return False, detail

# ============= AUTH PAGES =============
def forgot_password_box():
    """Two steps: email me a code, then enter the code and a new password."""
    if (st.session_state.get("site_status") or {}).get("password_reset_email") is False:
        # Email sending isn't configured on the API yet: say so plainly instead of a dead form.
        st.caption("🔑 Forgot your password? Email reset isn't switched on in this demo yet. "
                   "Demo accounts are cleared when the server restarts, so you can simply register again.")
        return
    with st.expander("🔑 Forgot password?", expanded=bool(st.session_state.get("reset_email"))):
        if not st.session_state.get("reset_email"):
            with st.form("reset_request"):
                email = st.text_input("Your account email", placeholder="your@email.com")
                if st.form_submit_button("Email me a reset code", width="stretch"):
                    email = email.strip()
                    if not email:
                        st.warning("Enter the email you registered with.")
                    elif not _is_valid_email(email):
                        st.warning("Enter a valid email address.")
                    else:
                        with st.spinner("Sending… (up to a minute if the server was asleep)"):
                            ok, resp = api_call("POST", "/auth/password-reset/request", {"email": email})
                        if ok:
                            st.session_state.reset_email = email
                            st.session_state.reset_notice = resp["message"]
                            st.rerun()
                        else:
                            st.error(resp)
            return

        st.info(st.session_state.get("reset_notice", "Check your email for a 6-digit code."))
        with st.form("reset_confirm"):
            st.text_input("Email", st.session_state.reset_email, disabled=True)
            code = st.text_input("6-digit code", max_chars=6)
            new_pw = st.text_input("New password", type="password", placeholder="At least 8 characters")
            new_pw2 = st.text_input("Repeat new password", type="password")
            if st.form_submit_button("Set new password", width="stretch"):
                if len(code.strip()) != 6 or not code.strip().isdigit():
                    st.warning("The code is 6 digits.")
                elif len(new_pw) < 8:
                    st.warning("The new password needs at least 8 characters.")
                elif new_pw != new_pw2:
                    st.warning("The two passwords don't match.")
                else:
                    ok, resp = api_call("POST", "/auth/password-reset/confirm", {
                        "email": st.session_state.reset_email, "code": code.strip(), "new_password": new_pw})
                    if ok:
                        st.session_state.reset_email = None
                        st.success(f"✅ {resp['message']}")
                    else:
                        st.error(resp)
        a, b = st.columns(2)
        if a.button("Send a new code", width="stretch", key="reset_resend"):
            ok, resp = api_call("POST", "/auth/password-reset/request", {"email": st.session_state.reset_email})
            st.success("New code sent if the account exists.") if ok else st.error(resp)
        if b.button("Use a different email", width="stretch", key="reset_back"):
            st.session_state.reset_email = None
            st.rerun()


def _register_account():
    """Register form callback.

    Running this as the form-submit callback (instead of handling the click
    after rendering half the page and then calling ``st.rerun()``) means the
    account is created before the next render, so the authenticated page is
    rendered exactly once. A queued second submission (Enter + click) runs
    this again with the token/guard already set and is ignored.
    """
    name = (st.session_state.get("reg_name") or "").strip()
    reg_email = (st.session_state.get("reg_email") or "").strip()
    phone = (st.session_state.get("reg_phone") or "").strip()
    reg_password = st.session_state.get("reg_password") or ""

    if st.session_state.get("token"):
        _set_flash("✅ You are already signed in.", "info")
        return
    guard_message = _registration_guard_message(
        st.session_state, name, reg_email, phone, reg_password)
    if guard_message:
        _set_flash(guard_message, "info")
        return
    if not name or not reg_email or not reg_password:
        _set_flash("Please fill in name, email and password.", "warning")
        return
    if not _is_valid_email(reg_email):
        _set_flash("Enter a valid email address.", "warning")
        return
    if len(reg_password) < 8:
        _set_flash("Password needs at least 8 characters.", "warning")
        return

    success, response = api_call("POST", "/auth/register", {
        "name": name, "email": reg_email, "password": reg_password, "phone": phone})
    if success:
        _remember_completed_registration(
            st.session_state, name, reg_email, phone, reg_password)
        st.session_state.token = response.get("access_token")
        st.session_state.user_id = response.get("user_id")
        st.session_state.user_name = response.get("name")
        _set_flash("✅ Account created successfully!")
    elif "already exists" in str(response).lower():
        _set_flash("An account with this email already exists. Log in instead, "
                   "or use Forgot password if you do not remember your password.",
                   "warning")
    else:
        _set_flash(f"❌ Registration failed: {response}", "error")


def login_page():
    """Login page"""
    st.subheader("Log in or create a demo account")
    
    with st.container():
        col1, col2 = st.columns([1, 1])
        
        with col1:
            st.markdown("---")
            st.subheader("Login to Your Account")
            
            with st.form("login_form"):
                email = st.text_input("Email", placeholder="your@email.com", key="login_email")
                password = st.text_input("Password", type="password", placeholder="Enter password",
                                         key="login_password")
                login_clicked = st.form_submit_button("🔓 Login", width="stretch")
            if login_clicked:
                email = email.strip()
                if email and not _is_valid_email(email):
                    st.warning("Enter a valid email address.")
                elif email and password:
                    with st.spinner("Logging in… (up to a minute if the server was asleep)"):
                        success, response = api_call("POST", "/auth/login", {
                            "email": email,
                            "password": password
                        })
                    
                    if success:
                        st.session_state.token = response.get('access_token')
                        st.session_state.user_id = response.get('user_id')
                        st.session_state.user_name = response.get('name')
                        st.success("✅ Login successful!")
                        time.sleep(1)
                        st.rerun()
                    else:
                        st.error(f"❌ Login failed: {response}")
                else:
                    st.warning("Please enter email and password")

            forgot_password_box()
            
            st.markdown("---")
            st.markdown("### Don't have an account?")
            st.write("Create one in the Create New Account section.")
        
        with col2:
            st.markdown("---")
            st.subheader("Create New Account")
            
            with st.form("register_form"):
                name = st.text_input("Full Name", placeholder="John Doe", key="reg_name")
                reg_email = st.text_input("Email", placeholder="your@email.com", key="reg_email")
                phone = st.text_input("Phone", placeholder="+44 7XXX XXXXXX", key="reg_phone")
                reg_password = st.text_input("Password", type="password",
                                             placeholder="At least 8 characters", key="reg_password")
                st.caption("Demo mode: accounts are kept in memory and reset when the free server restarts. "
                           "The CV matcher needs no account.")
                # Callback (not post-render handling + st.rerun): a queued
                # Enter-plus-click second submission is checked against the
                # token/guard set by the first, before anything re-renders.
                st.form_submit_button("✍️ Register", width="stretch",
                                      on_click=_register_account)

# ============= DASHBOARD PAGES =============
def dashboard_page():
    """Main dashboard"""
    st.title(f"👋 Welcome, {st.session_state.user_name}!")
    ok, resp = api_call("GET", "/applications")
    if not ok:
        st.error(f"Could not load your dashboard: {resp}")
        return
    apps = resp.get("applications", [])
    scored = [a["matchScore"] for a in apps if a.get("matchScore") is not None]

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("📋 Tracked jobs", len(apps))
    c2.metric("✅ Applied", sum(a.get("status") == "Applied" for a in apps))
    c3.metric("🗣️ Interviews", sum(a.get("status") == "Interview" for a in apps))
    c4.metric("⭐ Avg match", f"{sum(scored) / len(scored):.0f}%" if scored else "—")

    st.markdown("---")
    st.subheader("Recent applications")
    if apps:
        df = pd.DataFrame(apps[:8])
        cols = [c for c in ["jobTitle", "company", "status", "matchScore", "appliedDate"] if c in df]
        st.dataframe(df[cols], width="stretch", hide_index=True)
    else:
        st.info("No applications yet. Start in 💼 Find Jobs.")
    st.caption("Demo mode: accounts and applications are kept in memory and reset when the free server restarts.")


def profile_page():
    """User profile page"""
    st.title("👤 My Profile")
    
    success, response = api_call("GET", "/profile", None)
    
    if success:
        profile = response.get('profile', {})
        
        col1, col2 = st.columns(2)
        
        with col1:
            name = st.text_input("Full Name", value=response.get('name', ''))
            email = st.text_input("Email", value=response.get('email', ''), disabled=True)
            phone = st.text_input("Phone", value=response.get('phone', ''))
        
        with col2:
            experience = st.number_input("Years of Experience", min_value=0, max_value=50,
                                         value=int(profile.get('experience', 0) or 0), step=1)
            skill_options = ["Python", "SQL", "Excel", "Power BI", "Tableau", "Java", "JavaScript",
                             "TypeScript", "AWS", "Azure", "GCP", "Docker", "Kubernetes", "React",
                             "Node.js", "Machine Learning", "Data Analysis", "ETL", "Spark",
                             "Airflow", "dbt", "Statistics", "A/B Testing", "Stakeholder Communication"]
            skill_options += [x for x in profile.get('skills', []) if x not in skill_options]
            skills = st.multiselect(
                "Skills", skill_options,
                default=profile.get('skills', [])
            )
        
        st.markdown("---")
        
        col1, col2, col3 = st.columns(3)
        
        with col1:
            role_options = list(PROFILE_ROLE_OPTIONS)
            role_options += [x for x in profile.get('targetRoles', []) if x not in role_options]
            target_roles = st.multiselect(
                "Target Roles", role_options,
                default=profile.get('targetRoles', [])
            )
        
        with col2:
            city_options = list(PROFILE_CITY_OPTIONS)
            city_options += [x for x in profile.get('targetCities', []) if x not in city_options]
            target_cities = st.multiselect(
                "Target Cities", city_options,
                default=profile.get('targetCities', [])
            )
        
        with col3:
            company_options = ["Google", "Microsoft", "Amazon", "Meta", "Apple", "Tesla", "Startup", "NHS", "Banking", "Consulting"]
            company_options += [x for x in profile.get('targetCompanies', []) if x not in company_options]
            target_companies = st.multiselect(
                "Target Companies", company_options,
                default=profile.get('targetCompanies', [])
            )
        
        if st.button("💾 Save Profile", width="stretch"):
            if not name.strip():
                st.warning("Name is required.")
                return
            update_data = {
                "name": name.strip(),
                "phone": phone.strip(),
                "experience": int(experience),
                "skills": skills,
                "targetRoles": target_roles,
                "targetCities": target_cities,
                "targetCompanies": target_companies
            }
            
            success, response = api_call("PUT", "/profile", update_data)
            
            if success:
                st.session_state.user_name = update_data["name"]
                _set_flash("✅ Profile updated successfully!")
                st.rerun()
            else:
                st.error(f"❌ Failed to update profile: {response}")
    else:
        st.error(f"Failed to load profile: {response}")

def resumes_page():
    """Resume management page (demo storage resets when the API restarts)."""
    st.title("📄 My Resumes")
    st.caption("Demo mode: resumes are kept in API memory and reset when the free server restarts. "
               "Upload PDF, DOCX or TXT, maximum 5 MB.")

    col1, col2 = st.columns([3, 1])
    with col1:
        st.subheader("Upload New Resume")
    with col2:
        if st.button("🔄 Refresh", width="stretch", key="resumes_refresh"):
            st.rerun()

    uploaded_file = st.file_uploader("Choose a PDF, DOCX or TXT file", type=["pdf", "docx", "txt"],
                                     key="resume_upload_file")
    upload_sig = _file_signature(uploaded_file)
    if upload_sig != st.session_state.get("resume_upload_sig"):
        st.session_state.resume_upload_sig = upload_sig
        st.session_state.resume_upload_name = Path(uploaded_file.name).stem if uploaded_file else ""
    resume_name = st.text_input("Resume Name",
                                placeholder="e.g., ML_Engineer_Resume", key="resume_upload_name")
    is_primary = st.checkbox("Set as Primary Resume", key="resume_upload_primary")

    if st.button("📤 Upload Resume", width="stretch", key="resume_upload_btn"):
        if not uploaded_file:
            st.warning("Choose a resume file first.")
        elif not resume_name.strip():
            st.warning("Give the resume a name.")
        elif len(uploaded_file.getvalue()) > MAX_UPLOAD_BYTES:
            st.error("Resume file is larger than 5 MB.")
        else:
            files = {"file": (uploaded_file.name, uploaded_file.getvalue(),
                              uploaded_file.type or "application/octet-stream")}
            data = {"name": resume_name.strip(), "isPrimary": str(bool(is_primary)).lower()}
            try:
                with st.spinner("Uploading… (up to a minute if the server was asleep)"):
                    response = requests.post(f"{API_BASE_URL}/resumes/upload", files=files, data=data,
                                             headers=get_headers(), timeout=API_TIMEOUT)
            except requests.exceptions.Timeout:
                st.error("Upload timed out while the server was waking up. Please try again.")
            except requests.exceptions.RequestException as e:
                st.error(f"Could not reach the server: {e}")
            else:
                if response.status_code in (200, 201):
                    _set_flash("✅ Resume uploaded successfully!")
                    st.rerun()
                else:
                    try:
                        detail = response.json().get("detail", response.text)
                    except ValueError:
                        detail = response.text or f"HTTP {response.status_code}"
                    _handle_auth_failure(response.status_code, detail, "/resumes/upload")
                    st.error(f"❌ Upload failed: {detail}")

    st.markdown("---")
    st.subheader("Your Resumes")
    success, response = api_call("GET", "/resumes", None)
    if not success:
        st.error(f"Could not load resumes: {response}")
        return
    resumes = response.get("resumes", [])
    if not resumes:
        st.info("No resumes uploaded yet")
        return

    for resume in resumes:
        rid = resume.get("id") or resume.get("name")
        col1, col2, col3 = st.columns([3, 1, 1])
        with col1:
            primary = " ⭐ Primary" if resume.get("isPrimary") else ""
            st.write(f"📄 **{resume.get('name')}**{primary}")
            size_kb = (resume.get("sizeBytes") or 0) / 1024
            st.caption(f"{resume.get('filename') or ''} · {size_kb:.0f} KB · "
                       f"Uploaded: {resume.get('uploadedDate') or 'N/A'}")
        with col2:
            if st.button("👁️ View", key=f"view_{rid}", width="stretch"):
                st.session_state.view_resume_id = rid
        with col3:
            if st.button("🗑️ Delete", key=f"del_{rid}", width="stretch"):
                st.session_state.confirm_delete_resume_id = rid
                st.rerun()
        if st.session_state.get("confirm_delete_resume_id") == rid:
            st.warning(f"Delete resume “{resume.get('name')}”? This cannot be undone in demo mode.")
            confirm_col, cancel_col = st.columns(2)
            if confirm_col.button("Confirm delete resume", key=f"confirm_del_resume_{rid}",
                                  width="stretch"):
                ok, resp = api_call("DELETE", f"/resumes/{rid}")
                st.session_state.pop("confirm_delete_resume_id", None)
                if ok:
                    if st.session_state.get("view_resume_id") == rid:
                        st.session_state.view_resume_id = None
                    _set_flash("✅ Resume deleted.")
                else:
                    _set_flash(f"Delete failed: {resp}", "error")
                st.rerun()
            if cancel_col.button("Cancel", key=f"cancel_del_resume_{rid}", width="stretch"):
                st.session_state.pop("confirm_delete_resume_id", None)
                st.rerun()
        if st.session_state.get("view_resume_id") == rid:
            with st.expander(f"Preview: {resume.get('name')}", expanded=True):
                if resume.get("gcsUrl"):
                    st.link_button("Open stored file (temporary link)", resume["gcsUrl"])
                text = resume.get("text") or ""
                if text:
                    st.text_area("Extracted text", text, height=320, disabled=True,
                                 key=f"resume_text_{rid}")
                    st.download_button("Download extracted text", text,
                                       file_name=f"{resume.get('name') or 'resume'}.txt",
                                       mime="text/plain", key=f"resume_dl_{rid}")
                else:
                    st.info("No extracted-text preview is stored for this resume.")
        st.divider()



def track_job(job, status, score=None):
    """Save/Applied button callback.

    Callbacks run before the page re-renders, so the whole job list is drawn
    exactly once with the new tracking state. Handling the click inline and
    calling st.rerun() halfway through the list left the previous render's
    cards on screen next to the new partial render (duplicate job cards).
    """
    _mark_job_expanded(job["id"])
    ok, resp = api_call("POST", "/applications", {
        "jobId": job["id"], "jobTitle": job["title"], "company": job["company"],
        "matchScore": score, "url": job.get("url", ""), "location": job.get("location", ""),
        "source": job.get("source", ""), "status": status,
    })
    if ok:
        _set_flash(_apply_tracking_response(st.session_state, job, status, resp))
    else:
        _set_flash(f"Could not save: {resp}", "error")


def match_job(job, cv_text):
    """Match-my-CV button callback (see track_job for why this is a callback)."""
    _mark_job_expanded(job["id"])
    ok, result = api_call("POST", "/match", {
        "resume_text": cv_text,
        "job_description": _clean_job_description(job.get("description", ""))[:30000]})
    if ok:
        st.session_state.setdefault("job_scores", {})[job["id"]] = result
        _mark_job_expanded(job["id"])
    else:
        _set_flash(f"Matching failed: {result}", "error")


def jobs_page():
    """Live job search with full job descriptions."""
    st.title("💼 Find Jobs")
    st.caption("Live listings from Remotive (remote, worldwide) and Arbeitnow (Europe), plus Adzuna "
               "(UK, India, US and more) when its API key is configured, with quick links to LinkedIn, "
               "Naukri, Indeed, foundit, Internshala, Shine, Reed and others. Only the job title is required.")

    if "job_sources" not in st.session_state:
        ok, src = api_call("GET", "/jobs/sources")
        if ok:
            st.session_state.job_sources = src.get("sources", [])
            st.session_state.job_countries = src.get("countries", [])
    countries = st.session_state.get("job_countries", [])

    keyword = st.text_input("Job title or skill", placeholder="e.g. machine learning engineer", key="job_kw")
    c1, c2, c3 = st.columns(3)
    country_names = ["Any country"] + [c["name"] for c in countries]
    country_name = c1.selectbox("Country (optional)", country_names, key="job_country")
    location = c2.text_input("City / region (optional)", placeholder='e.g. Bangalore, London, or "Remote"',
                             key="job_loc")
    source = c3.selectbox("Source (optional)", ["All sources"] + st.session_state.get("job_sources", []),
                          key="job_src")
    country = next((c["code"] for c in countries if c["name"] == country_name), None)

    with st.expander("📄 Optional: add your CV to score each job against it"):
        st.caption("Privacy: the CV is sent to the matching API only when you click Match my CV. "
                   "It is not saved to your account by this page.")
        cv_file = st.file_uploader("CV (PDF, DOCX or TXT, max 5 MB)", type=["pdf", "docx", "txt"], key="jobs_cv")
        cv_sig = _file_signature(cv_file)
        if cv_sig != st.session_state.get("jobs_cv_sig"):
            st.session_state.jobs_cv_sig = cv_sig
            st.session_state.jobs_cv_text = extract_file_text(cv_file) if cv_file else ""
            st.session_state.job_scores = {}
        if st.session_state.get("jobs_cv_text"):
            st.caption(f"CV loaded ({len(st.session_state.jobs_cv_text)} characters).")

    if st.button("🔍 Search", type="primary", width="stretch", key="job_search_btn"):
        if len(keyword.strip()) < 2:
            st.warning("Enter a job title or skill")
            return
        with st.spinner("Searching live job boards…"):
            ok, resp = api_call("POST", "/jobs/search", {
                "keyword": keyword, "location": location.strip(), "country": country,
                "source": None if source == "All sources" else source})
        if not ok:
            st.error(f"Search failed: {resp}")
            return
        resp["searched_for"] = ", ".join(x for x in [location.strip(), country_name if country else ""] if x)
        resp["search_signature"] = _hash_text(keyword.strip().lower(), location.strip().lower(), country, source)
        st.session_state.job_results = resp
        st.session_state.job_scores = {}
        st.session_state.pop("expanded_job_id", None)

    result = st.session_state.get("job_results")
    if not result:
        return
    current_signature = _hash_text(keyword.strip().lower(), location.strip().lower(), country, source)
    stale_search = result.get("search_signature") not in (None, current_signature)
    if stale_search:
        st.warning("Search inputs changed. The jobs below are from the previous search — "
                   "click Search again to refresh them. Match buttons are disabled until then.")
    # Same advert can arrive from two feeds (or in both sections); render once.
    jobs = _dedupe_jobs(result.get("jobs", []))
    failed = [n for n, v in result.get("sources", {}).items() if not v.get("ok")]
    st.success(f"{len(jobs)} jobs found")
    fits = {fit: sum(j.get("fit") == fit for j in jobs)
            for fit in ("local", "remote_country", "remote_worldwide")}
    where = result.get("searched_for", "")
    if where:
        st.markdown(f"📍 **{fits.get('local', 0)}** in {where} · 🌐 **{fits.get('remote_country', 0) + fits.get('remote_worldwide', 0)}** remote")
    if failed:
        st.caption("Unavailable right now: " + ", ".join(failed))
    other = result.get("other_sites", [])
    if other:
        st.markdown("**Search the same role on other job sites:**")
        for col, site in zip(st.columns(len(other)), other):
            col.link_button(site["name"], site["url"], width="stretch")
    if not jobs:
        st.info('No matches. Try a broader title, or set Location to "Remote" or leave it empty.')

    scores = {} if stale_search else st.session_state.setdefault("job_scores", {})
    cv_text = "" if stale_search else st.session_state.get("jobs_cv_text", "")
    onsite = [j for j in jobs if j.get("fit") == "local" or (j.get("fit") == "any" and not j.get("remote"))]
    onsite_objects = {id(j) for j in onsite}
    remote = [j for j in jobs if id(j) not in onsite_objects]
    remote.sort(key=lambda j: 0 if j.get("fit") == "remote_country" else 1)  # open to the country first

    # Belt and braces: a job id is rendered at most once across both sections,
    # so widget keys (applied_/save_/match_/jd_<id>) stay unique and stable.
    rendered_job_ids = set()

    def render_once(job):
        if job["id"] in rendered_job_ids:
            return
        rendered_job_ids.add(job["id"])
        render_job(job, scores, cv_text)

    st.subheader(f"📍 Jobs in {where} ({len(onsite)})" if where else f"📍 On-site jobs ({len(onsite)})")
    if onsite:
        for job in onsite:
            render_once(job)
    else:
        st.caption(f"No on-site jobs{' in ' + where if where else ''} from the built-in feeds for this search. "
                   "Use the job-site buttons above for local listings.")

    if remote:
        st.markdown("---")
        st.subheader(f"🌐 Remote jobs ({len(remote)})")
        st.caption("Work from anywhere they allow: 🌍 open to your chosen country or region, 🌐 open worldwide.")
        for job in remote:
            render_once(job)


def render_job(job, scores, cv_text):
    """One job as an expander with actions and its full description."""
    jid = job["id"]
    badge = {"local": "📍 ", "remote_country": "🌍 ", "remote_worldwide": "🌐 "}.get(job.get("fit"), "")
    header = f"{badge}{job['title']} · {job['company']} · {job['location']}"
    if jid in scores:
        header = f"[{_rounded_percent(scores[jid]['match_score'])}% match] " + header
    # The header changes when a score badge is added, which otherwise makes
    # Streamlit treat this as a different expander and collapse it on rerun.
    with st.expander(header, expanded=_job_expanded(jid)):
        meta = [f"**Source:** {job['source']}"]
        if job.get("posted"):
            meta.append(f"**Posted:** {job['posted']}")
        if job.get("salary"):
            meta.append(f"**Salary:** {job['salary']}")
        st.markdown(" · ".join(meta))

        b1, b2, b3, b4 = st.columns(4)
        if job.get("url"):
            b1.link_button("🔗 Apply on site", job["url"], width="stretch")
        score = scores.get(jid, {}).get("match_score")
        tracked_status = st.session_state.get("job_tracking_state", {}).get(jid)
        if tracked_status:
            st.caption(f"Tracking status: {tracked_status}")
        # on_click callbacks: the action completes before the list re-renders
        # once, instead of st.rerun() mid-list leaving duplicate stale cards.
        # Mark as applied stays enabled from Saved so Saved -> Applied works;
        # Save is disabled once Saved/Applied so it cannot downgrade.
        b2.button("✅ Applied" if tracked_status == "Applied" else "✅ Mark as applied",
                  key=f"applied_{jid}", width="stretch",
                  disabled=tracked_status == "Applied",
                  on_click=track_job, args=(job, "Applied", score))
        b3.button("⭐ Saved" if tracked_status in {"Saved", "Applied"} else "⭐ Save for later",
                  key=f"save_{jid}", width="stretch",
                  disabled=tracked_status in {"Saved", "Applied"},
                  on_click=track_job, args=(job, "Saved", score))
        b4.button("🧠 Match my CV", key=f"match_{jid}", width="stretch",
                  disabled=not cv_text, on_click=match_job, args=(job, cv_text))

        if jid in scores:
            m = scores[jid]
            evidence_confidence = m.get("evidence_confidence", m.get("confidence", "—"))
            st.markdown(f"**Match {_rounded_percent(m['match_score'])}%** "
                        f"({m.get('score_band', 'indicative')}, evidence confidence: {evidence_confidence}) · matched: "
                        f"{', '.join(m['matched_skills']) or '—'} · missing: {', '.join(m['missing_skills']) or '—'}")
            if m.get("low_signal"):
                st.warning("Low evidence confidence: too little recognisable skill/CV/job signal, "
                           "so this score is capped and should not be treated as a real fit score.")

        st.text_area("Job description",
                     _clean_job_description(job.get("description", "")) or "No description provided.",
                     height=320, disabled=True, key=f"jd_{jid}")


def applications_page():
    """Applications you are tracking."""
    st.title("📋 My Applications")
    ok, resp = api_call("GET", "/applications")
    if not ok:
        st.error(f"Could not load applications: {resp}")
        return
    apps = resp.get("applications", [])
    statuses = resp.get("statuses", ["Saved", "Applied", "Interview", "Offer", "Rejected"])
    if not apps:
        st.info("Nothing tracked yet. In 💼 Find Jobs, open a job and click ✅ Mark as applied or ⭐ Save for later.")
        return

    counts = {s: sum(a.get("status") == s for a in apps) for s in statuses}
    for col, s in zip(st.columns(len(statuses)), statuses):
        col.metric(s, counts[s])
    status_filter = st.selectbox("Show", ["All"] + statuses, key="app_filter")
    st.markdown("---")
    visible_apps = _filtered_applications(apps, status_filter)
    if not visible_apps:
        st.info(f"No applications with status “{status_filter}” yet. Choose All to see every tracked job.")
        return

    for a in visible_apps:
        c1, c2, c3, c4 = st.columns([4, 2, 1, 1])
        title = f"**{a.get('jobTitle')}** · {a.get('company')}"
        if a.get("url"):
            title += f"  \n[open advert]({a['url']})"
        c1.markdown(title)
        c1.caption(" · ".join(x for x in [a.get("location"), a.get("source"), a.get("appliedDate")] if x))
        current = a.get("status", "Applied")
        new = c2.selectbox("Status", statuses, index=statuses.index(current) if current in statuses else 1,
                           key=f"status_{a['id']}", label_visibility="collapsed")
        if new != current:
            ok, r = api_call("PUT", f"/applications/{a['id']}?status={new}")
            if ok:
                _set_flash(f"✅ Status updated to {new}: {a.get('jobTitle')}")
                st.rerun()
            st.error(f"Update failed: {r}")
        c3.write(f"⭐ {_rounded_percent(a['matchScore'])}%" if a.get("matchScore") is not None else "—")
        if c4.button("🗑️", key=f"del_app_{a['id']}", help="Remove"):
            st.session_state.confirm_delete_application_id = a["id"]
            st.rerun()
        if st.session_state.get("confirm_delete_application_id") == a["id"]:
            st.warning(f"Remove “{a.get('jobTitle')}” from My Applications?")
            confirm_col, cancel_col = st.columns(2)
            if confirm_col.button("Confirm remove", key=f"confirm_del_app_{a['id']}",
                                  width="stretch"):
                ok, r = api_call("DELETE", f"/applications/{a['id']}")
                st.session_state.pop("confirm_delete_application_id", None)
                if ok:
                    _set_flash(f"✅ Removed from My Applications: {a.get('jobTitle')}")
                else:
                    _set_flash(f"Delete failed: {r}", "error")
                st.rerun()
            if cancel_col.button("Cancel", key=f"cancel_del_app_{a['id']}", width="stretch"):
                st.session_state.pop("confirm_delete_application_id", None)
                st.rerun()
        st.divider()

# ============= CV <-> JOB MATCHER =============
def extract_file_text(uploaded):
    """Read text from an uploaded PDF, DOCX or TXT file (max 5 MB).

    Uses getvalue()/BytesIO so repeated Streamlit reruns read the same bytes
    instead of an already-consumed upload stream. DOCX tables are included.
    """
    if uploaded is None:
        return ""
    data = uploaded.getvalue()
    if len(data) > MAX_UPLOAD_BYTES:
        st.error(f"{uploaded.name} is larger than 5 MB.")
        return ""
    name = uploaded.name.lower()
    try:
        if name.endswith(".pdf"):
            import pdfplumber
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                return "\n".join(page.extract_text() or "" for page in pdf.pages)
        if name.endswith(".docx"):
            import docx
            document = docx.Document(io.BytesIO(data))
            lines = [para.text for para in document.paragraphs]
            for table in document.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        lines.append(" | ".join(cells))
            return "\n".join(line for line in lines if line.strip())
        if name.endswith(".txt"):
            return data.decode("utf-8-sig", errors="ignore")
        st.error(f"Unsupported file type: {uploaded.name}. Upload PDF, DOCX or TXT.")
        return ""
    except Exception as e:
        st.error(f"Could not read {uploaded.name}: {e}")
        return ""


SAMPLE_CV = """Data Analyst with three years of experience in Python, SQL, Excel and Power BI.
Built ETL data pipelines and dashboards for stakeholder communication across operations teams.
Ran A/B testing and statistical analysis, improving reporting quality and saving 6 hours per week.
Used pandas, Tableau and dbt to model data and present clear recommendations to managers."""

SAMPLE_JD = """We are hiring a Data Analyst with strong Python and SQL experience.
You will build ETL data pipelines, Power BI dashboards and Excel reports for stakeholders.
Experience with A/B testing, statistics, data visualisation and stakeholder communication is required.
Knowledge of Tableau, dbt and data quality checks would be an advantage."""


SAMPLE_RANK_CVS = {
    "sample_strong_data_analyst.txt": SAMPLE_CV,
    "sample_reporting_analyst.txt": """Reporting Analyst with two years of experience producing weekly Excel reports.
Maintained spreadsheets and pivot tables for the finance team and answered ad-hoc data requests.
Some SQL for pulling sales figures; presented monthly results to department managers.""",
    "sample_registered_nurse.txt": """Registered Nurse with five years of experience on a busy surgical ward.
Administered medication, monitored patients after surgery and kept accurate care records.
Trained new nursing staff and worked closely with doctors, families and pharmacy teams.""",
}


def _matcher_privacy_notice():
    st.info("Privacy/demo notice: CVs and job descriptions are sent to the matching API to calculate "
            "the score. This matcher does not save them to an account. Demo accounts and saved "
            "resumes/applications are kept in memory and reset when the free server restarts. "
            "Do not upload documents you are not comfortable sending to the demo API.")


def _set_jd(text: str) -> None:
    """Replace the job description in every mode (sample / clear buttons)."""
    st.session_state._jd_store = text
    st.session_state._owner_jd_store = None


def _set_cv(text: str) -> None:
    """Replace the CV text in every mode."""
    st.session_state._cv_store = text
    st.session_state._owner_cv_store = None


def _shared_area(label: str, height: int, key: str, store: str) -> str:
    """A text box whose value is shared by the boxes of the other modes.

    Streamlit forgets or resets a widget's value when it isn't drawn, so a box
    shared between modes used to come back empty. Keep the value in `store` and
    load it into whichever box is drawn when the mode changes.
    """
    owner = f"_owner{store}"
    if st.session_state.get(owner) != key or key not in st.session_state:
        st.session_state[key] = st.session_state.get(store, "")
        st.session_state[owner] = key
    value = st.text_area(label, height=height, key=key)
    st.session_state[store] = value
    return value


def _jd_area(label: str, height: int, key: str) -> str:
    return _shared_area(label, height, key, "_jd_store")


def match_page():
    """Score a CV against a job description with the /api/match endpoint."""
    st.title("🧠 CV ↔ Job Matcher")
    st.caption("Recognised-skill coverage + semantic evidence matching. Scores are indicative, "
               "not a hiring decision; evidence confidence describes how recognisable the CV/job evidence is, "
               "not how good the match is.")
    _matcher_privacy_notice()

    mode = st.radio("Mode", ["One CV, detailed report", "Rank several CVs for one job",
                             "Compare one CV against several jobs"],
                    horizontal=True, key="match_mode")
    if mode.startswith("Rank"):
        rank_section()
        return
    if mode.startswith("Compare"):
        compare_section()
        return

    sample_col, clear_col = st.columns(2)
    if sample_col.button("Try sample CV + job", width="stretch", key="match_sample_btn"):
        _set_cv(SAMPLE_CV)
        _set_jd(SAMPLE_JD)
        st.session_state.match_cv_from_file = False
        st.session_state.match_cv_sig = None
        st.session_state.match_uploader_version = st.session_state.get("match_uploader_version", 0) + 1
        st.session_state.pop("match_result", None)
        st.session_state.pop("match_result_hash", None)
    if clear_col.button("Clear CV, job and result", width="stretch", key="match_clear_btn"):
        _set_cv("")
        _set_jd("")
        st.session_state.match_cv_from_file = False
        st.session_state.match_cv_sig = None
        st.session_state.match_uploader_version = st.session_state.get("match_uploader_version", 0) + 1
        st.session_state.pop("match_result", None)
        st.session_state.pop("match_result_hash", None)

    col1, col2 = st.columns(2)
    with col1:
        st.subheader("Your CV")
        uploader_key = f"match_cv_file_{st.session_state.get('match_uploader_version', 0)}"
        cv_file = st.file_uploader("Upload CV (PDF, DOCX or TXT, max 5 MB)",
                                   type=["pdf", "docx", "txt"], key=uploader_key)
        cv_sig = _file_signature(cv_file)
        if st.session_state.get("_owner_cv_store") != "match_cv_text":
            st.session_state.match_cv_text = st.session_state.get("_cv_store", "")
            st.session_state._owner_cv_store = "match_cv_text"
        if cv_sig != st.session_state.get("match_cv_sig"):
            st.session_state.match_cv_sig = cv_sig
            if cv_file:
                st.session_state.match_cv_text = extract_file_text(cv_file)
                st.session_state.match_cv_from_file = True
            elif st.session_state.get("match_cv_from_file"):
                st.session_state.match_cv_text = ""
                st.session_state.match_cv_from_file = False
        cv_text = _shared_area("…or paste it", 300, "match_cv_text", "_cv_store")
        st.caption(f"{len(cv_text.strip())} characters")
    with col2:
        st.subheader("Job description")
        jd_text = _jd_area("Paste the job description", 380, "jd_single")
        st.caption(f"{len(jd_text.strip())} characters")

    current_hash = _hash_text(cv_text, jd_text)
    if st.button("🔍 Match", type="primary", width="stretch", key="match_btn"):
        if len(cv_text.strip()) < 50 or len(jd_text.strip()) < 50:
            st.warning("Please provide at least 50 characters for both the CV and the job description.")
            return
        with st.spinner("Matching… (the free server can take up to a minute to wake up)"):
            try:
                resp = requests.post(
                    f"{API_BASE_URL}/match",
                    json={"resume_text": cv_text, "job_description": jd_text},
                    headers=visitor_headers(), timeout=120,
                )
            except requests.exceptions.Timeout:
                st.error("Matching timed out while the server was waking up. Please try again.")
                return
            except requests.exceptions.RequestException as e:
                st.error(f"Could not reach the matching service: {e}")
                return
        if resp.status_code != 200:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text[:300]
            if resp.status_code == 429:
                st.warning(f"⏳ {detail}")
            else:
                st.error(f"Matching failed ({resp.status_code}): {detail}")
            return
        new = resp.json()
        old = st.session_state.get("match_result")
        jd_hash = _hash_text(jd_text)
        if old and st.session_state.get("match_result_jd") == jd_hash \
                and st.session_state.get("match_result_hash") != current_hash:
            # Same job, edited CV: show what changed since the previous version.
            st.session_state.match_delta = {
                "points": _rounded_percent(new["match_score"]) - _rounded_percent(old["match_score"]),
                "gained": sorted(set(new["matched_skills"]) - set(old["matched_skills"])),
                "lost": sorted(set(old["matched_skills"]) - set(new["matched_skills"])),
            }
        else:
            st.session_state.pop("match_delta", None)
        st.session_state.match_result = new
        st.session_state.match_result_hash = current_hash
        st.session_state.match_result_jd = jd_hash

    result = st.session_state.get("match_result")
    if not result:
        return
    if st.session_state.get("match_result_hash") != current_hash:
        st.warning("Inputs changed since this result was calculated. The old score and report are "
                   "hidden — click Match again for the current CV and job description.")
        return

    st.markdown("---")
    overall = _rounded_percent(result["match_score"])
    st.subheader(f"{result.get('score_band', 'Indicative match')} · evidence confidence: "
                 f"{result.get('evidence_confidence', result.get('confidence', '—'))}")
    if result.get("low_signal"):
        st.warning("Low evidence confidence: too little recognisable skill/CV/job signal, "
                   "so the score is capped and should not be treated as a real fit score.")
    delta = st.session_state.get("match_delta")
    m1, m2, m3 = st.columns(3)
    m1.metric("Overall match", f"{overall}%",
              delta=f"{delta['points']:+d} pts vs your previous CV" if delta else None)
    m2.metric("Recognised-skill coverage",
              "n/a" if result.get("skill_score") is None else f"{_rounded_percent(result['skill_score'])}%")
    m3.metric("Semantic coverage", f"{_rounded_percent(result['semantic_score'])}%")
    st.progress(overall / 100)
    if delta:
        bits = []
        if delta["gained"]:
            bits.append("now covers " + ", ".join(delta["gained"]))
        if delta["lost"]:
            bits.append("no longer shows " + ", ".join(delta["lost"]))
        st.info("Compared with your previous CV for this job: " + ("; ".join(bits) if bits else
                "the same recognised skills; the change comes from how your experience is worded."))
    else:
        st.caption("Tip: edit your CV above and click Match again to see the before/after change.")
    st.caption(result.get("skill_coverage_note") or
               "Skill coverage is over recognised skills only, not every requirement in the advert.")
    st.caption("Score guide: 75–100 strong, 55–74 moderate, 35–54 weak, below 35 poor. "
               "Always check the evidence below; the percentage is indicative.")
    exp = result.get("experience") or {}
    if exp.get("required_years"):
        if exp.get("gap"):
            st.warning(f"⏳ This job asks for {exp['required_years']}+ years of experience; your CV shows about "
                       f"{exp['cv_years']} ({'stated' if exp.get('cv_years_source') == 'stated' else 'from your job dates'}). "
                       "This is not part of the score, but employers often screen on it.")
        elif exp.get("cv_years") is not None:
            st.caption(f"✅ Experience: the job asks for {exp['required_years']}+ years; your CV shows about "
                       f"{exp['cv_years']}.")
        else:
            st.caption(f"ℹ️ The job asks for {exp['required_years']}+ years of experience; HireSense couldn't find "
                       "your total years in the CV.")
    explain = score_explanation(result)
    if explain:
        with st.expander("🧮 Why this score?"):
            for line in explain:
                st.markdown(f"- {line}")

    todo = result.get("requirements_to_strengthen") or []
    if todo:
        st.subheader("🎯 Strengthen these first")
        st.caption("The job requirements your CV supports least. Only add evidence that is true.")
        for item in todo:
            label = {"missing": "🔴 not covered", "weak": "🟠 weak evidence",
                     "partial": "🟡 partly covered"}.get(item["strength"], item["strength"])
            st.markdown(f"**{label}** · {item['requirement']}")
            if item.get("closest_cv_line"):
                st.caption(f"Closest line in your CV: {item['closest_cv_line']}")
            else:
                st.caption("Nothing in your CV addresses this yet.")

    s1, s2, s3 = st.columns(3)
    with s1:
        st.markdown("**✅ Matched skills**")
        st.write(", ".join(result["matched_skills"]) or "—")
    with s2:
        req_missing = result.get("missing_required_skills", result["missing_skills"])
        nice_missing = result.get("missing_nice_to_have_skills", [])
        st.markdown("**❌ Missing (required)**")
        st.write(", ".join(req_missing) or "—")
        if nice_missing:
            st.markdown("**◻️ Missing (nice to have)**")
            st.write(", ".join(nice_missing))
            st.caption("Nice-to-have skills count half towards coverage.")
    with s3:
        st.markdown("**➕ Extra skills in your CV**")
        st.write(", ".join(result["extra_skills"]) or "—")

    st.subheader("Evidence: requirement → best supporting CV line")
    st.caption("Shown in job-description order. Strength is strong, partial, weak or missing.")
    for ev in result.get("evidence", []):
        st.markdown(f"**Requirement:** {ev['requirement']}")
        if ev.get("cv_evidence"):
            st.markdown(f"> {ev['cv_evidence']}")
        else:
            st.markdown("> _No supporting line found in your CV_")
        st.caption(f"Evidence strength: {ev.get('strength', '—')} · similarity {ev['similarity']:.2f}")

    st.subheader("Suggestions")
    for tip in result.get("suggestions", []):
        st.write(f"• {tip}")

    d1, d2 = st.columns(2)
    d1.download_button("⬇️ Download report (PDF)", data=match_report_pdf(result),
                       file_name="hiresense_match_report.pdf", mime="application/pdf",
                       key="match_report_pdf_dl", width="stretch")
    d2.download_button("⬇️ Download report (Markdown)", data=match_report(result),
                       file_name="hiresense_match_report.md", mime="text/markdown",
                       key="match_report_dl", width="stretch")
    feedback_buttons(result, current_hash)
    method = result.get("method")
    if method == "embeddings":
        w = result.get("weights") or {}
        st.caption(f"How this was scored: {round(w.get('skills', 0.6) * 100)}% recognised skills + "
                   f"{round(w.get('semantic', 0.4) * 100)}% meaning-based evidence match "
                   "(MiniLM sentence embeddings with FAISS search).")
    elif method:
        st.caption("Method: lexical fallback (embedding model not loaded yet). Try again in a minute.")


def match_report(result):
    """A Markdown summary of one match result, for download."""
    lines = [
        "# HireSense match report", "",
        f"- Overall match: {_rounded_percent(result['match_score'])}%",
        f"- Score band: {result.get('score_band', 'Indicative match')}",
        f"- Evidence confidence: {result.get('evidence_confidence', result.get('confidence', '—'))} "
        "(how recognisable the evidence is, not match quality)",
        "- Recognised-skill coverage: " + (
            "n/a" if result.get("skill_score") is None
            else f"{_rounded_percent(result['skill_score'])}%"),
        f"- Semantic coverage: {_rounded_percent(result['semantic_score'])}%",
        f"- Note: {result.get('skill_coverage_note', 'Coverage is over recognised skills only.')}",
        "",
        "## Skills",
        f"- Matched: {', '.join(result['matched_skills']) or '—'}",
        f"- Missing (required): {', '.join(result.get('missing_required_skills', result['missing_skills'])) or '—'}",
        f"- Missing (nice to have): {', '.join(result.get('missing_nice_to_have_skills', [])) or '—'}",
        f"- Extra in CV: {', '.join(result['extra_skills']) or '—'}", "",
        "## Evidence (requirement → best CV line, job-description order)",
    ]
    for ev in result.get("evidence", []):
        lines.append(f"- **{ev['requirement']}**")
        lines.append(
            f"  - {ev.get('cv_evidence') or 'No supporting line found'} "
            f"(strength: {ev.get('strength', '—')}, similarity {ev['similarity']:.2f})")
    if result.get("requirements_to_strengthen"):
        lines += ["", "## Strengthen these first"] + [
            f"- **[{i['strength']}]** {i['requirement']}  \n  closest CV line: {i.get('closest_cv_line') or 'none yet'}"
            for i in result["requirements_to_strengthen"]]
    lines += ["", "## Suggestions"] + [f"- {t}" for t in result.get("suggestions", [])]
    lines += ["", f"_Method: {result.get('method')} · model {result.get('model')}_"]
    return "\n".join(lines)


def score_explanation(result) -> list[str]:
    """Plain-English lines explaining where the score's points come from."""
    b = result.get("score_breakdown")
    if not b:
        return []
    total = _rounded_percent(result["match_score"])
    lines = []
    if b.get("skill_points") is not None:
        nice = b.get("job_skills_nice_to_have") or 0
        lines.append(f"**{round(b['skill_points'])} points from skills:** your CV shows "
                     f"{b['job_skills_matched']} of the {b['job_skills_recognised']} skills HireSense "
                     f"recognised in the job ({round(b['skill_weight'] * 100)}% of the score"
                     + (f"; {nice} of them are nice-to-have and count half" if nice else "") + ").")
        lines.append(f"**{round(b['semantic_points'])} points from evidence:** how closely your CV lines "
                     f"match the meaning of the {b['requirements_scored']} job requirements "
                     f"({round(b['semantic_weight'] * 100)}% of the score).")
    else:
        lines.append(f"**All {total} points come from evidence:** no skills from HireSense's vocabulary were "
                     f"found in the job, so the score is based only on how closely your CV matches the "
                     f"{b['requirements_scored']} requirements.")
    if b.get("capped_low_signal"):
        lines.append("**Capped at 15:** there was too little recognisable CV/job language to trust a higher score.")
    else:
        lines.append(f"**Total: {total}%.** To raise it, cover the missing skills (only if true) and add "
                     "concrete evidence for the requirements listed under *Strengthen these first*.")
    return lines


def feedback_buttons(result, result_hash: str) -> None:
    """'Was this score about right?' — one answer per result, sent without any CV text."""
    st.markdown("**Was this score about right?**")
    if st.session_state.get("feedback_sent_for") == result_hash:
        st.caption("✅ Thanks — your feedback helps improve the matcher.")
        return
    choices = [("👍 About right", "about_right"), ("📈 Too high", "too_high"), ("📉 Too low", "too_low")]
    for col, (label, verdict) in zip(st.columns(3), choices):
        if col.button(label, key=f"fb_{verdict}", width="stretch"):
            ok, resp = api_call("POST", "/feedback", {
                "verdict": verdict, "score": result.get("match_score"), "mode": "single"})
            if ok:
                st.session_state.feedback_sent_for = result_hash
                st.rerun()
            else:
                st.warning(resp)


_PDF_CHARS = {"–": "-", "—": "-", "‘": "'", "’": "'", "“": '"', "”": '"', "•": "-",
              "→": "->", "↔": "<->", "…": "...", "·": "-", "≥": ">=", "≤": "<=", "\u00a0": " "}


def _pdf_text(text) -> str:
    """The built-in PDF fonts are Latin-1 only: swap common symbols, drop the rest."""
    text = "".join(_PDF_CHARS.get(c, c) for c in str(text))
    return text.encode("latin-1", "replace").decode("latin-1")


def match_report_pdf(result) -> bytes:
    """A one-to-two page PDF version of the match report."""
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    def heading(text, size=13):
        pdf.ln(2)
        pdf.set_font("Helvetica", "B", size)
        pdf.multi_cell(0, 8, _pdf_text(text), new_x="LMARGIN", new_y="NEXT")

    def para(text, size=10, style=""):
        pdf.set_font("Helvetica", style, size)
        pdf.multi_cell(0, 5.5, _pdf_text(text), new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(0, 10, "HireSense AI - match report", new_x="LMARGIN", new_y="NEXT")
    para(f"Generated {datetime.now().strftime('%d %b %Y %H:%M')} · scores are indicative, not a hiring decision.",
         9, "I")
    heading(f"{_rounded_percent(result['match_score'])}% overall · {result.get('score_band', 'Indicative match')}", 15)
    skill = "n/a" if result.get("skill_score") is None else f"{_rounded_percent(result['skill_score'])}%"
    para(f"Recognised-skill coverage: {skill}    Semantic coverage: {_rounded_percent(result['semantic_score'])}%    "
         f"Evidence confidence: {result.get('evidence_confidence', result.get('confidence', '-'))}")
    para(result.get("skill_coverage_note") or "Coverage is over recognised skills only.", 9, "I")

    heading("Skills")
    para("Matched: " + (", ".join(result["matched_skills"]) or "-"))
    para("Missing (required): " + (", ".join(result.get("missing_required_skills", result["missing_skills"])) or "-"))
    para("Missing (nice to have): " + (", ".join(result.get("missing_nice_to_have_skills", [])) or "-"))
    exp = result.get("experience") or {}
    if exp.get("required_years"):
        para(f"Experience: job asks for {exp['required_years']}+ years; CV shows "
             f"{exp['cv_years'] if exp.get('cv_years') is not None else 'no clear total'}"
             + (" (gap)" if exp.get("gap") else "") + ". Not part of the score.")
    para("Extra in your CV: " + (", ".join(result["extra_skills"]) or "-"))

    heading("Evidence: requirement -> best supporting CV line")
    for ev in result.get("evidence", []):
        para(ev["requirement"], 10, "B")
        para(f"   {ev.get('cv_evidence') or 'No supporting line found in the CV'}")
        para(f"   strength: {ev.get('strength', '-')} · similarity {ev['similarity']:.2f}", 8, "I")

    if result.get("requirements_to_strengthen"):
        heading("Strengthen these first")
        for item in result["requirements_to_strengthen"]:
            para(f"[{item['strength']}] {item['requirement']}", 10, "B")
            para(f"   closest CV line: {item.get('closest_cv_line') or 'none yet'}", 9)

    heading("Suggestions")
    for tip in result.get("suggestions", []):
        para(f"- {tip}")
    pdf.ln(3)
    para("Made with HireSense AI · hiresense-ai-vishal.streamlit.app", 8, "I")
    return bytes(pdf.output())


SAMPLE_COMPARE_JOBS = [
    ("Data Analyst", SAMPLE_JD),
    ("BI Reporting Analyst", """BI Reporting Analyst to maintain Excel and Power BI reports for the finance team.
You will write SQL queries, automate monthly reporting and present results to managers.
Experience with data quality checks and stakeholder communication is essential."""),
    ("Registered Nurse", """Registered Nurse for a busy surgical ward. You must hold current NMC registration.
Responsibilities include administering medication, monitoring patients after surgery,
keeping accurate care records and supporting families and junior nursing staff."""),
]


def compare_section():
    """One CV against 2-5 job adverts: which job fits best, and what each one is missing."""
    st.caption("Paste your CV once and up to five job adverts to see which role fits you best.")
    n_key = "cmp_n_jobs"
    sample_col, clear_col = st.columns(2)
    if sample_col.button("Try sample CV + 3 jobs", width="stretch", key="cmp_sample_btn"):
        _set_cv(SAMPLE_CV)
        st.session_state[n_key] = len(SAMPLE_COMPARE_JOBS)
        for i, (title, jd) in enumerate(SAMPLE_COMPARE_JOBS):
            st.session_state[f"cmp_title_{i}"] = title
            st.session_state[f"cmp_jd_{i}"] = jd
        st.session_state.pop("cmp_result", None)
    if clear_col.button("Clear jobs and result", width="stretch", key="cmp_clear_btn"):
        for i in range(5):
            st.session_state[f"cmp_title_{i}"] = ""
            st.session_state[f"cmp_jd_{i}"] = ""
        st.session_state.pop("cmp_result", None)

    cv_text = _shared_area("Your CV (shared with the other modes)", 220, "cmp_cv", "_cv_store")
    st.session_state.setdefault(n_key, 3)
    n = st.number_input("Number of jobs", min_value=2, max_value=5, step=1, key=n_key)
    jobs = []
    for i in range(int(n)):
        with st.expander(f"Job {i + 1}: {st.session_state.get(f'cmp_title_{i}') or 'untitled'}",
                         expanded=not st.session_state.get(f"cmp_jd_{i}")):
            title = st.text_input("Job title (optional)", key=f"cmp_title_{i}")
            jd = st.text_area("Job description", height=160, key=f"cmp_jd_{i}")
            jobs.append((title.strip() or f"Job {i + 1}", jd))

    current_hash = _hash_text(cv_text, json.dumps(jobs))
    if st.button("⚖️ Compare jobs", type="primary", width="stretch", key="cmp_btn"):
        ready = [(t, jd) for t, jd in jobs if len(jd.strip()) >= 50]
        if len(cv_text.strip()) < 50:
            st.warning("Please provide at least 50 characters of CV text.")
            return
        if len(ready) < 2:
            st.warning("Add at least two job descriptions (50+ characters each), "
                       "or click Try sample CV + 3 jobs.")
            return
        rows, errors = [], []
        progress = st.progress(0.0, text="Scoring jobs…")
        for k, (title, jd) in enumerate(ready):
            try:
                resp = requests.post(f"{API_BASE_URL}/match",
                                     json={"resume_text": cv_text, "job_description": jd},
                                     headers=visitor_headers(), timeout=120)
                if resp.status_code == 200:
                    rows.append({"job": title, **resp.json()})
                else:
                    try:
                        why = resp.json().get("detail", resp.status_code)
                    except ValueError:
                        why = resp.status_code
                    errors.append(f"{title}: {why}")
            except requests.exceptions.RequestException as e:
                errors.append(f"{title}: {e}")
            progress.progress((k + 1) / len(ready), text=f"Scored {k + 1} of {len(ready)}")
        progress.empty()
        if errors:
            st.error("Some jobs could not be scored: " + "; ".join(errors))
        if not rows:
            return
        st.session_state.cmp_result = sorted(rows, key=lambda r: r["match_score"], reverse=True)
        st.session_state.cmp_result_hash = current_hash

    rows = st.session_state.get("cmp_result")
    if not rows:
        return
    if st.session_state.get("cmp_result_hash") != current_hash:
        st.warning("Inputs changed since this comparison. Click Compare jobs again.")
        return
    st.markdown("---")
    best = rows[0]
    st.subheader(f"Best fit: {best['job']} · {_rounded_percent(best['match_score'])}%")
    table = pd.DataFrame([{
        "Rank": i + 1, "Job": r["job"], "Match %": _rounded_percent(r["match_score"]),
        "Skills %": None if r.get("skill_score") is None else _rounded_percent(r["skill_score"]),
        "Semantic %": _rounded_percent(r["semantic_score"]),
        "Band": r.get("score_band", ""),
        "Missing (required)": ", ".join(r.get("missing_required_skills", r["missing_skills"])[:6]) + (
            f" +{len(r.get('missing_required_skills', r['missing_skills'])) - 6} more"
            if len(r.get("missing_required_skills", r["missing_skills"])) > 6 else ""),
        "Experience": (f"needs {r['experience']['required_years']}+ yrs" + (" ⚠️" if r["experience"]["gap"] else "")
                       if (r.get("experience") or {}).get("required_years") else ""),
    } for i, r in enumerate(rows)])
    if not table["Experience"].astype(bool).any():
        table = table.drop(columns=["Experience"])   # none of the jobs state required years
    st.dataframe(table, hide_index=True, width="stretch",
                 column_config={"Match %": st.column_config.ProgressColumn(
                     "Match %", min_value=0, max_value=100, format="%d%%")})
    st.download_button("⬇️ Download comparison (CSV)", data=table.to_csv(index=False),
                       file_name="hiresense_job_comparison.csv", mime="text/csv", key="cmp_csv_dl")
    for i, r in enumerate(rows):
        with st.expander(f"#{i + 1} {r['job']} — {_rounded_percent(r['match_score'])}% "
                         f"({r.get('score_band', '')})"):
            st.markdown("**Matched:** " + (", ".join(r["matched_skills"]) or "—"))
            st.markdown("**Missing (required):** " + (", ".join(r.get("missing_required_skills", r["missing_skills"])) or "—"))
            if r.get("missing_nice_to_have_skills"):
                st.markdown("**Missing (nice to have):** " + ", ".join(r["missing_nice_to_have_skills"]))
            for tip in r.get("suggestions", []):
                st.write(f"• {tip}")


def rank_section():
    """Rank 1–10 CVs against one job with /api/match/rank/files."""
    sample_col, clear_col = st.columns(2)
    if sample_col.button("Try 3 sample CVs + job", width="stretch", key="rank_sample_btn"):
        _set_jd(SAMPLE_JD)
        st.session_state.rank_use_samples = True
        st.session_state.rank_uploader_version = st.session_state.get("rank_uploader_version", 0) + 1
        st.session_state.pop("rank_result", None)
        st.session_state.pop("rank_result_hash", None)
    if clear_col.button("Clear ranking inputs and result", width="stretch", key="rank_clear_btn"):
        _set_jd("")
        st.session_state.rank_use_samples = False
        st.session_state.rank_uploader_version = st.session_state.get("rank_uploader_version", 0) + 1
        st.session_state.pop("rank_result", None)
        st.session_state.pop("rank_result_hash", None)
    uploader_key = f"rank_files_{st.session_state.get('rank_uploader_version', 0)}"
    files = st.file_uploader("Upload 1–10 CVs (PDF, DOCX or TXT, max 5 MB each)",
                             type=["pdf", "docx", "txt"], accept_multiple_files=True, key=uploader_key)
    jd_text = _jd_area("Job description", 250, "jd_rank")
    st.caption(f"{len(jd_text.strip())} characters · the job description is shared with single-match mode.")
    if files:
        st.session_state.rank_use_samples = False      # real uploads replace the samples
    use_samples = bool(st.session_state.get("rank_use_samples")) and not files
    if use_samples:
        st.caption("Using 3 sample CVs: " + ", ".join(SAMPLE_RANK_CVS) + ". Upload your own files to replace them.")
    file_sigs = [_file_signature(f) for f in files] if files else (["samples"] if use_samples else [])
    current_hash = _hash_text(jd_text, json.dumps(file_sigs))

    if st.button("🏆 Rank CVs", type="primary", width="stretch", key="rank_btn"):
        if (not files and not use_samples) or (files and len(files) > 10):
            st.warning("Upload between 1 and 10 CVs, or click Try 3 sample CVs + job.")
            return
        oversized = [f.name for f in files or [] if len(f.getvalue()) > MAX_UPLOAD_BYTES]
        if oversized:
            st.error("These files are larger than 5 MB: " + ", ".join(oversized))
            return
        if len(jd_text.strip()) < 50:
            st.warning("The job description needs at least 50 characters.")
            return
        if use_samples:
            payload = [("files", (n, t.encode(), "text/plain")) for n, t in SAMPLE_RANK_CVS.items()]
        else:
            payload = [("files", (f.name, f.getvalue(), f.type or "application/octet-stream")) for f in files]
        with st.spinner("Ranking… (the free server can take up to a minute to wake up)"):
            try:
                resp = requests.post(f"{API_BASE_URL}/match/rank/files", data={"job_description": jd_text},
                                     files=payload, headers=visitor_headers(), timeout=300)
            except requests.exceptions.Timeout:
                st.error("Ranking timed out while the server was waking up. Please try again.")
                return
            except requests.exceptions.RequestException as e:
                st.error(f"Could not reach the matching service: {e}")
                return
        if resp.status_code != 200:
            try:
                detail = resp.json().get("detail", resp.text)
            except ValueError:
                detail = resp.text[:300]
            if resp.status_code == 429:
                st.warning(f"⏳ {detail}")
            else:
                st.error(f"Ranking failed ({resp.status_code}): {detail}")
            return
        st.session_state.rank_result = resp.json()
        st.session_state.rank_result_hash = current_hash

    result = st.session_state.get("rank_result")
    if not result:
        return
    if st.session_state.get("rank_result_hash") != current_hash:
        st.warning("Ranking inputs changed since this result was calculated. The old ranking and CSV "
                   "are hidden — click Rank CVs again for the current files and job description.")
        return

    def _short_skills(skills, limit=4):
        if not skills:
            return "—"
        extra = len(skills) - limit
        return ", ".join(skills[:limit]) + (f" +{extra} more" if extra > 0 else "")

    rows = [{
        "Rank": r["rank"], "CV": r["name"], "Match %": _rounded_percent(r["match_score"]),
        "Evidence confidence": r.get("evidence_confidence", r.get("confidence")) or "—",
        "Skills %": None if r["skill_score"] is None else _rounded_percent(r["skill_score"]),
        "Semantic %": _rounded_percent(r["semantic_score"]),
        "Missing skills": r["missing_skills"],
    } for r in result["ranking"]]
    table = pd.DataFrame([{**row, "Missing skills": _short_skills(row["Missing skills"])} for row in rows])
    csv_table = pd.DataFrame([{**row, "Missing skills": ", ".join(row["Missing skills"])} for row in rows])
    st.dataframe(
        table, hide_index=True, width="stretch",
        height=35 * (len(table) + 1) + 3,
        column_config={
            "Rank": st.column_config.NumberColumn("Rank", width="small", format="%d"),
            "CV": st.column_config.TextColumn("CV", width="medium"),
            "Match %": st.column_config.ProgressColumn("Match %", min_value=0, max_value=100,
                                                       format="%d%%", width="small"),
            "Evidence confidence": st.column_config.TextColumn("Evidence confidence", width="medium"),
            "Skills %": st.column_config.NumberColumn("Skills %", width="small", format="%d%%"),
            "Semantic %": st.column_config.NumberColumn("Semantic %", width="small", format="%d%%"),
            "Missing skills": st.column_config.TextColumn("Missing skills", width="medium"),
        },
    )
    st.download_button("⬇️ Download ranking (CSV)", data=csv_table.to_csv(index=False),
                       file_name="hiresense_ranking.csv", mime="text/csv", key="rank_dl")
    for r in result["ranking"]:
        with st.expander(f"#{r['rank']} {r['name']} — {_rounded_percent(r['match_score'])}% "
                         f"({r.get('score_band', 'indicative')}, evidence confidence: "
                         f"{r.get('evidence_confidence', r.get('confidence', '—'))})"):
            if r.get("low_signal"):
                st.warning("Low evidence confidence for this CV/job pair; score capped.")
            st.write("**Matched:** " + (", ".join(r["matched_skills"]) or "—"))
            st.write("**Missing:** " + (", ".join(r["missing_skills"]) or "—"))
            for ev in r.get("top_evidence", []):
                st.markdown(f"- {ev['requirement']}  \n  > {ev.get('cv_evidence') or '_no supporting line_'}"
                            f"  \n  Strength: {ev.get('strength', '—')}")
    for skipped in result.get("skipped", []):
        st.caption(f"Skipped {skipped['name']}: {skipped['reason']}")


# ============= ADMIN (owner only) =============
def admin_call(method, path, **kwargs):
    headers = {"X-Admin-Token": st.session_state.get("admin_token", "")}
    try:
        r = requests.request(method, f"{API_BASE_URL}/admin{path}", headers=headers, timeout=API_TIMEOUT, **kwargs)
    except requests.exceptions.RequestException as e:
        return False, f"Could not reach the server: {e}"
    try:
        body = r.json()
    except ValueError:
        body = {"detail": r.text}
    return r.ok, body if r.ok else body.get("detail", f"HTTP {r.status_code}")


FEATURE_LABELS = {"cv_matches": "CV matches", "cv_rankings": "CV rankings", "job_searches": "Job searches",
                  "resume_uploads": "Resume uploads", "jobs_tracked": "Jobs tracked", "signups": "Sign-ups",
                  "logins": "Logins", "password_resets": "Password resets"}


def usage_section(pd):
    """Daily usage history (kept across restarts when Firestore is connected)."""
    days = st.radio("Period", [7, 30, 90], index=1, horizontal=True, key="adm_days",
                    format_func=lambda d: f"Last {d} days")
    ok, u = admin_call("GET", "/usage", params={"days": days})
    if not ok:
        st.error(u)
        return
    store = u["store"]
    if store["backend"] == "firestore":
        saved = (datetime.fromtimestamp(store["last_saved"]).strftime("%H:%M:%S")
                 if store["last_saved"] else "not yet")
        st.caption(f"History saved to Firestore every {store['save_every_seconds']}s · last saved {saved} · days in UTC")
    else:
        st.warning("Usage history is in memory and is lost when the server restarts. "
                   "Persistent usage storage is not configured.")
    if store.get("last_error"):
        st.error(f"Last save error: {store['last_error']}")

    t = u["totals"]
    m = st.columns(5)
    m[0].metric("Visitor-days", t["visitor_days"], help="Distinct visitors per day, added up over the period")
    m[1].metric("CV matches", t["cv_matches"] + t["cv_rankings"])
    m[2].metric("Job searches", t["job_searches"])
    m[3].metric("Sign-ups", t["signups"])
    m[4].metric("Server errors", t["errors_5xx"])
    fb = {k: t.get(f"feedback_{k}", 0) for k in ("about_right", "too_high", "too_low")}
    n_fb = sum(fb.values())
    if n_fb:
        st.caption(f"Match feedback: 👍 {fb['about_right']} about right · 📈 {fb['too_high']} too high · "
                   f"📉 {fb['too_low']} too low — {round(100 * fb['about_right'] / n_fb)}% about right "
                   f"({n_fb} answers). Comments are in 📜 Logs as match_feedback.")
    else:
        st.caption("Match feedback: no answers yet in this period.")

    df = pd.DataFrame(u["days"])
    df["date"] = pd.to_datetime(df["date"])
    if df[["requests", "unique_visitors"]].to_numpy().sum() == 0:
        st.info("No usage recorded in this period yet.")
        return
    st.markdown("**Visitors and requests per day**")
    st.line_chart(df.rename(columns={"unique_visitors": "Visitors", "requests": "Requests"}),
                  x="date", y=["Visitors", "Requests"])
    st.markdown("**Feature use per day**")
    feats = df.rename(columns=FEATURE_LABELS)
    st.bar_chart(feats, x="date", y=[v for v in FEATURE_LABELS.values() if feats[v].sum() > 0] or ["CV matches"])
    if df["errors_5xx"].sum():
        st.markdown("**Server errors per day**")
        st.bar_chart(df.rename(columns={"errors_5xx": "5xx errors"}), x="date", y="5xx errors")
    with st.expander("Daily table"):
        table = df.assign(date=df["date"].dt.strftime("%Y-%m-%d")).iloc[::-1]
        st.dataframe(table.rename(columns={"unique_visitors": "visitors", **FEATURE_LABELS}),
                     hide_index=True, width="stretch")


def admin_page():
    """Owner dashboard: usage, users, logs and maintenance controls."""
    st.title("🛠️ Admin")
    if not st.session_state.get("admin_token"):
        st.caption("Owner only. Enter the admin token configured for this deployment.")
        with st.form("admin_login"):
            token = st.text_input("Admin token", type="password")
            if st.form_submit_button("Unlock"):
                if not token.strip():
                    st.warning("Enter the admin token.")
                else:
                    st.session_state.admin_token = token.strip()
                    ok, resp = admin_call("GET", "/stats")
                    if not ok:
                        st.session_state.admin_token = ""
                        st.error(resp)
                    else:
                        st.rerun()
        return

    c1, c2 = st.columns([4, 1])
    if c2.button("Lock admin", width="stretch"):
        st.session_state.admin_token = ""
        st.rerun()
    ok, stats = admin_call("GET", "/stats")
    if not ok:
        st.error(stats)
        return
    up = stats["uptime_seconds"]
    m = st.columns(5)
    m[0].metric("Users", stats["users"]["total"])
    m[1].metric("Suspended", stats["users"]["suspended"])
    m[2].metric("Applications", stats["applications"]["total"])
    m[3].metric("Matcher", stats["matcher"])
    m[4].metric("Up for", f"{up // 3600}h {up % 3600 // 60}m")
    c1.caption(f"Storage: {stats['storage']} · job feeds: {', '.join(stats['job_feeds'])}")

    tabs = st.tabs(["📈 Usage", "👥 Users", "📜 Logs", "⚙️ Maintenance"])
    import pandas as pd
    with tabs[0]:
        usage_section(pd)
        with st.expander("Per-endpoint speed and errors (since the last restart)"):
            if stats["endpoints"]:
                st.dataframe(pd.DataFrame(stats["endpoints"]), hide_index=True, width="stretch")
            else:
                st.info("No requests recorded since the last restart.")
            if stats["events"]:
                st.write("**Events since restart:** " + " · ".join(f"{k}: {v}" for k, v in stats["events"].items()))

    with tabs[1]:
        ok, users = admin_call("GET", "/users")
        if not ok:
            st.info(users)
        elif not users["users"]:
            st.info("No accounts yet.")
        else:
            st.dataframe(pd.DataFrame(users["users"]), hide_index=True, width="stretch")
            email = st.selectbox("Account", [u["email"] for u in users["users"]], key="adm_user")
            a, b, c = st.columns(3)
            if a.button("Suspend", width="stretch"):
                st.toast(str(admin_call("POST", f"/users/{email}/suspend")[1])); st.rerun()
            if b.button("Unsuspend", width="stretch"):
                st.toast(str(admin_call("POST", f"/users/{email}/unsuspend")[1])); st.rerun()
            confirm = c.checkbox("Confirm delete", key="adm_del_ok")
            if c.button("Delete account", width="stretch", disabled=not confirm):
                st.toast(str(admin_call("DELETE", f"/users/{email}")[1])); st.rerun()

    with tabs[2]:
        kind = st.radio("Show", ["events", "requests"], horizontal=True, key="adm_kind")
        ok, logs = admin_call("GET", "/logs", params={"kind": kind, "limit": 200})
        if ok and logs["items"]:
            df = pd.DataFrame(logs["items"])
            df["ts"] = pd.to_datetime(df["ts"], unit="s").dt.strftime("%Y-%m-%d %H:%M:%S")
            st.dataframe(df, hide_index=True, width="stretch")
        else:
            st.info("Nothing logged since the last restart." if ok else logs)

    with tabs[3]:
        ok, cfg = admin_call("GET", "/settings")
        if ok:
            with st.form("adm_settings"):
                banner = st.text_input("Maintenance banner (shown to everyone; empty = none)", cfg["maintenance_banner"])
                reg = st.toggle("Registration open", cfg["registration_enabled"])
                mat = st.toggle("CV matching on", cfg["matching_enabled"])
                job = st.toggle("Job search on", cfg["job_search_enabled"])
                if st.form_submit_button("Save settings"):
                    ok2, r = admin_call("PUT", "/settings", json={"maintenance_banner": banner, "registration_enabled": reg,
                                                                 "matching_enabled": mat, "job_search_enabled": job})
                    st.success("Saved") if ok2 else st.error(r)
        st.markdown("---")
        st.write("**Clear demo data**: removes every demo account and application.")
        sure = st.text_input("Type DELETE to confirm", key="adm_clear")
        if st.button("Clear all demo data", disabled=sure != "DELETE"):
            ok3, r = admin_call("POST", "/clear-demo-data", params={"confirm": "DELETE"})
            st.success(f"Removed {r['users_removed']} accounts") if ok3 else st.error(r)


def show_banner():
    """Owner-set maintenance banner, checked at most once a minute."""
    now = time.time()
    if now - st.session_state.get("status_checked", 0) > 60:
        try:
            st.session_state.site_status = requests.get(f"{API_BASE_URL}/status", headers=visitor_headers(), timeout=5).json()
        except Exception:
            st.session_state.site_status = {}
        st.session_state.status_checked = now
    banner = (st.session_state.get("site_status") or {}).get("maintenance_banner")
    if banner:
        st.warning(f"📢 {banner}")


# ============= MAIN APP =============
def main():
    """Main app logic"""
    wake_api()
    show_banner()
    _show_flash()

    if not st.session_state.token:
        # Product name above the tabs, so it's visible whichever tab is open (the uptime
        # check also looks for "HireSense" in the visible page).
        st.markdown("## 🎯 HireSense AI")
        st.caption("Smart resume & job matching: score a CV against a job, rank several CVs, track applications.")
        # Matcher first: it needs no account, and it's what visitors come to try.
        match_tab, login_tab, admin_tab = st.tabs(["🧠 Try the matcher (no login)", "🔐 Login / Register", "🛠️ Admin"])
        with login_tab:
            login_page()
        with match_tab:
            match_page()
        with admin_tab:
            admin_page()
    else:
        # Sidebar
        with st.sidebar:
            st.title("🎯 HireSense AI")
            st.write(f"Welcome, **{st.session_state.user_name}**")
            
            selected = option_menu(
                menu_title="Menu",
                options=["Dashboard", "Match CV", "Profile", "Resumes", "Find Jobs", "Applications", "Admin", "Logout"],
                icons=["speedometer2", "bullseye", "person", "file-earmark", "briefcase", "clipboard", "tools", "box-arrow-right"],
                menu_icon="cast",
                default_index=0,
            )
            
            st.markdown("---")
            
            if selected == "Logout":
                _set_flash("✅ Logged out successfully!")
                # Keep the short-lived registration guard so a queued
                # double-submit delivered after logout is still ignored.
                _clear_session_state(st.session_state, preserve_registration=True)
                st.rerun()
        
        # Main content
        if selected == "Dashboard":
            dashboard_page()
        elif selected == "Match CV":
            match_page()
        elif selected == "Profile":
            profile_page()
        elif selected == "Resumes":
            resumes_page()
        elif selected == "Find Jobs":
            jobs_page()
        elif selected == "Applications":
            applications_page()
        elif selected == "Admin":
            admin_page()

if __name__ == "__main__":
    main()
