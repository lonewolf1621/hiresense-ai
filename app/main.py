import logging
import os

# One readable line per event, with level and source; LOG_LEVEL=DEBUG shows step-by-step detail.
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

from fastapi import FastAPI, HTTPException, Depends, UploadFile, File, Form, Header, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from starlette.concurrency import run_in_threadpool
from typing import Optional, List, Dict, Literal
import uvicorn
from contextlib import asynccontextmanager
import os
from datetime import datetime, timedelta
import jwt
from passlib.context import CryptContext
import uuid
import secrets
import threading

from config.firebase_config import db, storage_bucket
from app.services.firestore_service import FirestoreService
from app.services.cloud_storage_service import CloudStorageService
from app.services import matcher, job_feeds
from app import admin, password_reset, rate_limit
from app.usage_store import store as usage
import time as _time
from fastapi import Request
log = logging.getLogger(__name__)

# ============= CONFIG =============
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    # No hard-coded fallback: tokens are signed with a random per-process key,
    # so they stop working after a restart. Set SECRET_KEY in production.
    SECRET_KEY = secrets.token_urlsafe(32)
    log.warning("[CONFIG] SECRET_KEY not set; using a random key for this process")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30

FIREBASE_AVAILABLE = db is not None
log.info(f"Firebase Available: {FIREBASE_AVAILABLE}")

# Without Firebase, accounts live in memory (cleared on restart) but passwords
# are still hashed and checked, so the demo behaves like the real thing.
_DEMO_USERS: Dict[str, Dict] = {}
_DEMO_RESUMES: Dict[str, Dict[str, Dict]] = {}
_DEMO_LOCK = threading.Lock()
MAX_RESUME_BYTES = 5 * 1024 * 1024
RESUME_EXTENSIONS = (".pdf", ".docx", ".txt")

ALLOWED_ORIGINS = [o.strip() for o in os.getenv(
    "ALLOWED_ORIGINS",
    "https://hiresense-ai-vishal.streamlit.app,http://localhost:8501,http://127.0.0.1:8501",
).split(",") if o.strip()]

# Password hashing – bcrypt requires passwords ≤ 72 bytes
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def safe_hash_password(password: str) -> str:
    """Hash password after truncating to 72 bytes if necessary."""
    try:
        # Encode to UTF-8 and limit to 72 bytes
        if isinstance(password, str):
            password_bytes = password.encode('utf-8')
            if len(password_bytes) > 72:
                password_bytes = password_bytes[:72]
            password = password_bytes.decode('utf-8', errors='ignore')
        
        return pwd_context.hash(password)
    except Exception as e:
        log.error(f"[ERROR] Hash password failed: {e}")
        raise

def safe_verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify password with 72-byte limit."""
    try:
        if isinstance(plain_password, str):
            password_bytes = plain_password.encode('utf-8')
            if len(password_bytes) > 72:
                password_bytes = password_bytes[:72]
            plain_password = password_bytes.decode('utf-8', errors='ignore')
        
        return pwd_context.verify(plain_password, hashed_password)
    except Exception as e:
        log.error(f"[ERROR] Verify password failed: {e}")
        return False

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create JWT access token."""
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def verify_token(token: str) -> Dict:
    """Verify JWT token."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub = payload.get("sub")
        if not sub:
            raise HTTPException(status_code=401, detail="Invalid token")
        return {"user_id": sub, "tv": payload.get("tv", 0)}
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

# FastAPI App
@asynccontextmanager
async def lifespan(_app):
    # Start loading the embedding model so the first match request is fast.
    matcher.warm_up()
    yield
    # Render stops the server when it sleeps: save the usage counts first.
    usage.flush()


app = FastAPI(
    lifespan=lifespan,
    title="HireSense API",
    version="1.0.0",
    description="Smart Resume and Job Matching Platform",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def _rate_limit(request: Request, call_next):
    """Per-visitor limits on the public match and feedback endpoints."""
    group = rate_limit.group_for(request.url.path) if request.method == "POST" else None
    if group:
        wait = rate_limit.check(group, _visitor_id(request))
        if wait is not None:
            admin.log_event("rate_limited", group=group, path=request.url.path)
            return JSONResponse(
                status_code=429, headers={"Retry-After": str(wait)},
                content={"detail": f"You're sending requests very quickly. Please wait {wait} "
                                   f"second{'s' if wait != 1 else ''} and try again."})
    return await call_next(request)


@app.middleware("http")
async def _metrics(request: Request, call_next):
    start = _time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        path = getattr(route, "path", request.url.path)
        admin.record_request(request.method, path, status, (_time.perf_counter() - start) * 1000)
        usage.record(request.method, path, status, _visitor_id(request))


def _visitor_id(request: Request) -> str:
    """Raw id for counting unique visitors; only a daily-rotating hash of it is kept.

    The Streamlit front end calls the API from its own server, so it sends a
    per-browser-session id in X-Visitor-Id. Direct API callers are told apart
    by address and user agent.
    """
    vid = request.headers.get("x-visitor-id", "").strip()
    if 8 <= len(vid) <= 64:
        return "s:" + vid
    ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else ""))
    return f"a:{ip}|{request.headers.get('user-agent', '')[:200]}"


def _demo_user_by_id(uid: str):
    return next((u for u in _DEMO_USERS.values() if u["id"] == uid), None)


# ============= MODELS =============
def _clean_text(value, max_length: int):
    if value is None:
        return ""
    value = str(value).strip()
    if len(value) > max_length:
        raise ValueError(f"must be at most {max_length} characters")
    return value


def _clean_list(values):
    cleaned = []
    for value in values or []:
        item = _clean_text(value, 80)
        if item and item not in cleaned:
            cleaned.append(item)
    if len(cleaned) > 50:
        raise ValueError("must contain at most 50 items")
    return cleaned


class UserRegister(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    name: str = Field(..., min_length=1, max_length=100)
    phone: Optional[str] = Field("", max_length=30)

    @field_validator("email", "name", "phone", mode="before")
    @classmethod
    def _trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        if not value:
            raise ValueError("name is required")
        return value


class UserLogin(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email", mode="before")
    @classmethod
    def _trim_email(cls, value):
        return value.strip() if isinstance(value, str) else value


class UserProfile(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    phone: str = Field("", max_length=30)
    experience: int = Field(0, ge=0, le=50)
    skills: List[str] = Field(default_factory=list, max_length=50)
    targetRoles: List[str] = Field(default_factory=list, max_length=50)
    targetCities: List[str] = Field(default_factory=list, max_length=50)
    targetCompanies: List[str] = Field(default_factory=list, max_length=50)

    @field_validator("name", "phone", mode="before")
    @classmethod
    def _trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value):
        if not value:
            raise ValueError("name is required")
        return value

    @field_validator("skills", "targetRoles", "targetCities", "targetCompanies")
    @classmethod
    def _lists(cls, values):
        return _clean_list(values)


class JobApplication(BaseModel):
    jobId: str = Field(..., min_length=1, max_length=200)
    jobTitle: str = Field(..., min_length=1, max_length=300)
    company: str = Field(..., min_length=1, max_length=300)
    matchScore: Optional[float] = Field(None, ge=0, le=100)
    url: Optional[str] = Field("", max_length=2000)
    location: Optional[str] = Field("", max_length=300)
    source: Optional[str] = Field("", max_length=100)
    status: Optional[str] = "Applied"
    notes: Optional[str] = Field("", max_length=2000)

    @field_validator("jobId", "jobTitle", "company", "url", "location", "source", "notes", mode="before")
    @classmethod
    def _trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("jobId", "jobTitle", "company")
    @classmethod
    def _required_not_blank(cls, value):
        if not value:
            raise ValueError("field is required")
        return value

    @field_validator("status")
    @classmethod
    def _status(cls, value):
        value = (value or "Applied").strip()
        if value not in APPLICATION_STATUSES:
            raise ValueError(f"status must be one of {APPLICATION_STATUSES}")
        return value

class JobSearch(BaseModel):
    keyword: str = Field(..., min_length=2, max_length=100)
    location: Optional[str] = Field("", max_length=100, description='Optional: city or region, "Remote", or empty for anywhere')
    source: Optional[str] = Field(None, description="Optional: Remotive, Arbeitnow or Adzuna; empty for all")
    country: Optional[str] = Field(None, description="Optional country code: gb, in, us, ca, ie, de, nl, fr, au, sg")

# ============= DEPENDENCY =============
async def get_current_user(authorization: Optional[str] = Header(None)):
    """Require a valid 'Authorization: Bearer <token>' header."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated",
                            headers={"WWW-Authenticate": "Bearer"})
    payload = verify_token(authorization.split(" ", 1)[1].strip())
    if not FIREBASE_AVAILABLE:
        u = _demo_user_by_id(payload.get("user_id"))
        if not u:
            raise HTTPException(status_code=401, detail="Account no longer exists")
        if u.get("locked"):
            raise HTTPException(status_code=403, detail="Account suspended by the administrator")
        if payload.get("tv", 0) != u.get("token_version", 0):
            raise HTTPException(status_code=401, detail="Your password was changed. Please log in again.")
    return payload

# ============= AUTH ROUTES =============
@app.post("/api/auth/register")
async def register(user: UserRegister):
    """Register a new user account."""
    admin.feature_on("registration_enabled")
    log.debug("[REGISTER] Attempt")
    try:
        user_id = str(uuid.uuid4())
        log.debug(f"[REGISTER] Generated user_id: {user_id}")
        
        # Hash password with 72-byte safety
        hashed = safe_hash_password(user.password)
        log.debug("[REGISTER] Password hashed successfully")

        if FIREBASE_AVAILABLE:
            log.debug("[REGISTER] Checking if email exists in Firebase")
            exists = list(db.collection('users').where('email', '==', user.email).stream())
            if exists:
                log.debug("[REGISTER] Email already exists")
                raise HTTPException(status_code=400, detail="Email already exists")
            
            log.debug("[REGISTER] Creating user in Firebase")
            db.collection('users').document(user_id).set({
                'email': user.email,
                'name': user.name,
                'phone': user.phone,
                'password': hashed,
                'profile': {
                    'experience': 0,
                    'skills': [],
                    'targetRoles': [],
                    'targetCities': [],
                    'targetCompanies': [],
                    'createdAt': datetime.now()
                }
            })
            log.debug("[REGISTER] User created in Firebase")
        else:
            key = user.email.lower()
            with _DEMO_LOCK:
                if key in _DEMO_USERS:
                    raise HTTPException(status_code=400, detail="Email already exists")
                _DEMO_USERS[key] = {"id": user_id, "name": user.name, "email": user.email,
                                    "phone": user.phone or "", "password": hashed,
                                    "profile": {"experience": 0, "skills": [], "targetRoles": [],
                                                "targetCities": [], "targetCompanies": []},
                                    "created": datetime.utcnow().isoformat(timespec="seconds"),
                                    "locked": False, "last_login": None}
            log.debug("[REGISTER] Created in-memory demo user")

        token = create_access_token({"sub": user_id})
        admin.log_event("user_registered", email=user.email)
        
        return {
            "message": "User registered successfully",
            "user_id": user_id,
            "name": user.name,
            "email": user.email,
            "access_token": token,
            "token_type": "bearer"
        }
    except HTTPException as e:
        log.info(f"[REGISTER] HTTPException: {e.detail}")
        raise
    except Exception as e:
        log.error(f"[REGISTER] ERROR: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/auth/login")
async def login(user: UserLogin):
    """Login with email and password."""
    try:
        if FIREBASE_AVAILABLE:
            log.debug("[LOGIN] Checking Firebase")
            docs = list(db.collection('users').where('email', '==', user.email).stream())
            if not docs:
                log.debug("[LOGIN] User not found")
                raise HTTPException(status_code=401, detail="Invalid credentials")
            
            udoc = docs[0]
            udata = udoc.to_dict()
            uid = udoc.id
            
            log.debug("[LOGIN] Verifying password")
            if not safe_verify_password(user.password, udata.get('password', '')):
                log.debug("[LOGIN] Password incorrect")
                raise HTTPException(status_code=401, detail="Invalid credentials")
            
            log.debug("[LOGIN] Login successful")
        else:
            udata = _DEMO_USERS.get(user.email.lower())
            if not udata or not safe_verify_password(user.password, udata["password"]):
                admin.log_event("login_failed", email=user.email.lower())
                raise HTTPException(status_code=401, detail="Invalid credentials")
            if udata.get("locked"):
                admin.log_event("login_blocked_suspended", email=udata["email"])
                raise HTTPException(status_code=403, detail="Account suspended by the administrator")
            udata["last_login"] = datetime.utcnow().isoformat(timespec="seconds")
            uid = udata["id"]
            admin.log_event("login_success", email=udata["email"])

        # tv: bumped on password reset so tokens issued before it stop working
        token = create_access_token({"sub": uid, "tv": udata.get("token_version", 0)})
        return {
            "message": "Login successful",
            "user_id": uid,
            "name": udata.get('name', 'User'),
            "email": udata.get('email'),
            "access_token": token,
            "token_type": "bearer"
        }
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"[LOGIN] ERROR: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

# ============= PROFILE ROUTES =============
# ============= MATCH FEEDBACK =============
class MatchFeedback(BaseModel):
    verdict: Literal["about_right", "too_high", "too_low"]
    score: Optional[float] = Field(None, ge=0, le=100)
    mode: Literal["single", "compare", "rank"] = "single"
    comment: Optional[str] = Field(None, max_length=300)


@app.post("/api/feedback")
async def match_feedback(body: MatchFeedback):
    """'Was this score about right?' — counted per day; no CV or job text is stored."""
    usage.count(f"feedback_{body.verdict}")
    admin.log_event("match_feedback", verdict=body.verdict, score=body.score, mode=body.mode,
                    comment=(body.comment or "").strip()[:300] or None)
    return {"message": "Thanks — your feedback helps improve the matcher."}


# ============= FORGOT PASSWORD =============
class ResetRequest(BaseModel):
    email: EmailStr

class ResetConfirm(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")
    new_password: str = Field(..., min_length=8, max_length=128)

RESET_SENT = ("If an account exists for that email, we've sent it a 6-digit code. "
              "It expires in 15 minutes; check your spam folder too.")


def _client_ip(request: Request) -> str:
    return (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else "unknown"))


def _find_user(email: str) -> Optional[Dict]:
    """The account for this email as {'name', 'locked', 'ref'}, or None."""
    if FIREBASE_AVAILABLE:
        docs = list(db.collection('users').where('email', '==', email).stream())
        if not docs:
            return None
        d = docs[0].to_dict()
        return {"name": d.get("name"), "locked": bool(d.get("locked")), "ref": docs[0].reference}
    u = _DEMO_USERS.get(email.lower())
    return {"name": u["name"], "locked": bool(u.get("locked")), "ref": u} if u else None


def _send_reset_email(email: str, name: Optional[str], code: str) -> None:
    try:
        password_reset.send_code_email(email, name, code)
        admin.log_event("password_reset_email_sent", email=email)
    except Exception as e:
        log.error(f"[RESET] Email to {email} failed: {e}")
        admin.log_event("password_reset_email_failed", email=email, error=str(e)[:200])


@app.post("/api/auth/password-reset/request")
async def password_reset_request(body: ResetRequest, request: Request, background: BackgroundTasks):
    """Email a 6-digit reset code. Same answer whether or not the account exists."""
    if not password_reset.email_configured():
        raise HTTPException(status_code=503, detail="Password reset by email isn't set up yet. "
                                                    "Please contact the site owner.")
    email = body.email.lower()
    if not password_reset.allow_request(email, _client_ip(request)):
        raise HTTPException(status_code=429, detail="Too many reset requests. Please try again in an hour.")
    user = await run_in_threadpool(_find_user, body.email)
    if user and not user["locked"]:
        background.add_task(_send_reset_email, body.email, user["name"], password_reset.new_code(email))
    admin.log_event("password_reset_requested", email=email, account_found=bool(user))
    return {"message": RESET_SENT}


@app.post("/api/auth/password-reset/confirm")
async def password_reset_confirm(body: ResetConfirm):
    """Set a new password with the emailed code. Signs the account out everywhere."""
    email = body.email.lower()
    ok, reason = password_reset.check_code(email, body.code)
    user = await run_in_threadpool(_find_user, body.email) if ok else None
    if not user:
        admin.log_event("password_reset_failed", email=email)
        raise HTTPException(status_code=400, detail=reason or "This code has expired or is not valid. "
                                                              "Please ask for a new one.")
    hashed = safe_hash_password(body.new_password)
    if FIREBASE_AVAILABLE:
        await run_in_threadpool(user["ref"].update, {"password": hashed})
    else:
        with _DEMO_LOCK:   # bumping the version signs out every existing session
            user["ref"].update(password=hashed, token_version=user["ref"].get("token_version", 0) + 1)
    admin.log_event("password_reset_done", email=email)
    return {"message": "Password changed. You can now log in with your new password."}


_PROFILE_DEFAULTS = {"experience": 0, "skills": [], "targetRoles": [],
                     "targetCities": [], "targetCompanies": []}


def _profile_response(email, name, phone, profile):
    merged = {**_PROFILE_DEFAULTS, **(profile or {})}
    return {"email": email, "name": name, "phone": phone or "", "profile": merged}


@app.get("/api/profile")
async def get_profile(current_user: dict = Depends(get_current_user)):
    """Get user profile."""
    uid = current_user["user_id"]
    if not FIREBASE_AVAILABLE:
        demo = _demo_user_by_id(uid)
        if not demo:
            raise HTTPException(status_code=404, detail="Account not found")
        return _profile_response(demo["email"], demo["name"], demo.get("phone"), demo.get("profile"))
    data = await run_in_threadpool(FirestoreService.get_user_profile, uid)
    if not data:
        raise HTTPException(status_code=404, detail="Profile not found")
    return _profile_response(data.get("email", ""), data.get("name", ""),
                             data.get("phone", ""), data.get("profile"))


@app.put("/api/profile")
async def update_profile(profile: UserProfile, current_user: dict = Depends(get_current_user)):
    """Update user profile. Demo mode persists in memory until the API restarts."""
    uid = current_user["user_id"]
    profile_data = {k: getattr(profile, k) for k in _PROFILE_DEFAULTS}
    if not FIREBASE_AVAILABLE:
        with _DEMO_LOCK:
            demo = _demo_user_by_id(uid)
            if not demo:
                raise HTTPException(status_code=404, detail="Account not found")
            demo.update(name=profile.name, phone=profile.phone, profile=profile_data)
        return {"message": "Profile updated successfully",
                **_profile_response(demo["email"], demo["name"], demo["phone"], demo["profile"])}
    success = await run_in_threadpool(
        FirestoreService.update_user_profile, uid,
        {"name": profile.name, "phone": profile.phone, "profile": profile_data})
    if not success:
        raise HTTPException(status_code=500, detail="Update failed")
    return {"message": "Profile updated successfully"}


# ============= RESUME ROUTES =============
def _public_resume(record: Dict) -> Dict:
    """Resume metadata/text for the owner; never invent a storage URL."""
    return {
        "id": record.get("id"),
        "name": record.get("name"),
        "filename": record.get("filename"),
        "isPrimary": bool(record.get("isPrimary")),
        "uploadedDate": record.get("uploadedDate"),
        "sizeBytes": record.get("sizeBytes"),
        "storage": record.get("storage"),
        "gcsUrl": record.get("gcsUrl"),
        "text": record.get("text", ""),
        "textCharacters": len(record.get("text") or ""),
    }


@app.post("/api/resumes/upload")
async def upload_resume(
    file: UploadFile = File(...),
    name: str = Form(...),
    isPrimary: bool = Form(False),
    current_user: dict = Depends(get_current_user)
):
    """Upload a PDF/DOCX/TXT resume (max 5 MB).

    Demo mode keeps metadata and extracted text in API memory until restart.
    Firebase mode uploads the bytes to Cloud Storage and stores metadata/text
    in Firestore; if storage is unavailable the request fails instead of
    returning a fake URL.
    """
    uid = current_user["user_id"]
    clean_name = (name or "").strip()
    if not clean_name or len(clean_name) > 100:
        raise HTTPException(status_code=422, detail="Resume name is required (max 100 characters)")
    filename = (file.filename or "").strip()
    if not filename.lower().endswith(RESUME_EXTENSIONS):
        raise HTTPException(status_code=415, detail="Upload a PDF, DOCX or TXT file")
    contents = await file.read(MAX_RESUME_BYTES + 1)
    if not contents:
        raise HTTPException(status_code=422, detail="The uploaded file is empty")
    if len(contents) > MAX_RESUME_BYTES:
        raise HTTPException(status_code=413, detail="Resume file larger than 5 MB")
    try:
        text = extract_cv_text(filename, contents)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=422, detail="Could not read text from this file")
    if len(text.strip()) < 50:
        raise HTTPException(status_code=422, detail="Too little text found in the resume (is it a scanned image?)")

    rid = str(uuid.uuid4())
    record = {
        "id": rid, "name": clean_name, "filename": filename,
        "isPrimary": bool(isPrimary),
        "uploadedDate": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "sizeBytes": len(contents), "text": text[:30000],
        "storage": "firebase" if FIREBASE_AVAILABLE else "demo-memory",
        "gcsUrl": None,
    }
    if FIREBASE_AVAILABLE:
        existing = await run_in_threadpool(FirestoreService.get_user_resumes, uid)
        if any((r.get("name") or "").lower() == clean_name.lower() for r in existing):
            raise HTTPException(status_code=409, detail="A resume with this name already exists")
        url = await run_in_threadpool(
            CloudStorageService.upload_resume_bytes, uid, contents, f"{rid}-{filename}")
        if not url:
            raise HTTPException(status_code=502, detail="Resume storage is unavailable; nothing was saved")
        record["gcsUrl"] = url
        if isPrimary:
            for old in existing:
                if old.get("isPrimary") and old.get("id"):
                    await run_in_threadpool(FirestoreService.update_resume, uid, old["id"], {"isPrimary": False})
        if not await run_in_threadpool(FirestoreService.save_resume, uid, rid, record):
            await run_in_threadpool(CloudStorageService.delete_resume, uid, f"{rid}-{filename}")
            raise HTTPException(status_code=500, detail="Resume metadata could not be saved")
    else:
        with _DEMO_LOCK:
            resumes = _DEMO_RESUMES.setdefault(uid, {})
            if any(r["name"].lower() == clean_name.lower() for r in resumes.values()):
                raise HTTPException(status_code=409, detail="A resume with this name already exists")
            if isPrimary:
                for old in resumes.values():
                    old["isPrimary"] = False
            resumes[rid] = record
    admin.log_event("resume_uploaded", storage=record["storage"])
    return {"message": "Resume uploaded", "resume_id": rid, "resume": _public_resume(record)}


@app.get("/api/resumes")
async def get_resumes(current_user: dict = Depends(get_current_user)):
    """Get all user resumes, newest first."""
    uid = current_user["user_id"]
    if FIREBASE_AVAILABLE:
        resumes = await run_in_threadpool(FirestoreService.get_user_resumes, uid)
    else:
        resumes = list(_DEMO_RESUMES.get(uid, {}).values())
    resumes = sorted(resumes or [], key=lambda r: r.get("uploadedDate") or "", reverse=True)
    return {"resumes": [_public_resume(r) for r in resumes]}


@app.delete("/api/resumes/{resume_id}")
async def delete_resume(resume_id: str, current_user: dict = Depends(get_current_user)):
    """Delete one resume record (and its stored file in Firebase mode)."""
    uid = current_user["user_id"]
    if not FIREBASE_AVAILABLE:
        with _DEMO_LOCK:
            removed = _DEMO_RESUMES.get(uid, {}).pop(resume_id, None)
        if not removed:
            raise HTTPException(status_code=404, detail="Resume not found")
        return {"message": "Resume deleted"}
    resumes = await run_in_threadpool(FirestoreService.get_user_resumes, uid)
    record = next((r for r in resumes if r.get("id") == resume_id), None)
    if not record:
        raise HTTPException(status_code=404, detail="Resume not found")
    if not await run_in_threadpool(FirestoreService.delete_resume, uid, resume_id):
        raise HTTPException(status_code=500, detail="Delete failed")
    filename = record.get("filename") or ""
    if filename:
        await run_in_threadpool(CloudStorageService.delete_resume, uid, f"{resume_id}-{filename}")
    return {"message": "Resume deleted"}


# ============= JOB ROUTES =============
# Jobs seen in recent searches, so a job can be fetched again by id.
_JOB_INDEX: Dict[str, Dict] = {}
# Applications per user when Firebase is not configured (cleared on restart).
_DEMO_APPS: Dict[str, Dict[str, Dict]] = {}
APPLICATION_STATUSES = ["Saved", "Applied", "Interview", "Offer", "Rejected"]


@app.get("/api/jobs/sources")
async def job_sources():
    """Which live job feeds are enabled."""
    return {"sources": job_feeds.available_sources(),
            "countries": [{"code": c, "name": n} for c, (n, _) in job_feeds.COUNTRIES.items()]}


@app.post("/api/jobs/search")
async def search_jobs(search: JobSearch, current_user: dict = Depends(get_current_user)):
    """Search live job feeds; every job includes its full description and original link."""
    admin.feature_on("job_search_enabled")
    result = await run_in_threadpool(job_feeds.search, search.keyword, search.location,
                                     search.source, search.country)
    for job in result["jobs"]:
        _JOB_INDEX[job["id"]] = job
    if len(_JOB_INDEX) > 5000:  # keep memory bounded on a small instance
        for k in list(_JOB_INDEX)[:-2000]:
            _JOB_INDEX.pop(k, None)
    return result


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, current_user: dict = Depends(get_current_user)):
    """A job from a recent search, with its full description."""
    job = _JOB_INDEX.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found (search again to refresh)")
    return job


# ============= APPLICATION ROUTES =============
@app.post("/api/applications")
async def apply_job(application: JobApplication, current_user: dict = Depends(get_current_user)):
    """Track a job you applied to (or saved). Applying itself happens on the job's own site.

    Re-tracking the same job is idempotent, with one transition: a job that
    was only Saved moves to Applied when the user later clicks
    "Mark as applied". It never downgrades (Save after Applied/Interview
    leaves the existing status untouched).
    """
    uid = current_user["user_id"]
    aid = str(uuid.uuid4())
    record = application.model_dump()
    record.update({"id": aid,
                   "appliedDate": datetime.utcnow().strftime("%Y-%m-%d")})

    def _already(existing):
        previous = existing.get("status") or "Applied"
        return previous, {
            "message": "Already tracked",
            "application_id": existing.get("id"),
            "status": previous,
            "previous_status": previous,
            "updated": False,
        }

    def _transition_updates():
        updates = {"appliedDate": record["appliedDate"]}
        if record.get("matchScore") is not None:
            updates["matchScore"] = record["matchScore"]
        return updates

    if FIREBASE_AVAILABLE:
        existing_apps = await run_in_threadpool(FirestoreService.get_user_applications, uid)
        for existing in existing_apps or []:
            if existing.get("jobId") == record["jobId"]:
                previous, payload = _already(existing)
                if previous == "Saved" and record.get("status") == "Applied":
                    if not await run_in_threadpool(
                            FirestoreService.update_application_status,
                            uid, existing.get("id"), "Applied", _transition_updates()):
                        raise HTTPException(status_code=404, detail="Application not found")
                    payload.update({"message": "Updated to Applied", "status": "Applied",
                                    "updated": True})
                return payload
        if not await run_in_threadpool(FirestoreService.save_job_application, uid, aid, record):
            raise HTTPException(status_code=500, detail="Save failed")
    else:
        with _DEMO_LOCK:
            apps = _DEMO_APPS.setdefault(uid, {})
            for existing in apps.values():
                if existing["jobId"] == record["jobId"]:
                    previous, payload = _already(existing)
                    if previous == "Saved" and record.get("status") == "Applied":
                        existing.update({"status": "Applied", **_transition_updates()})
                        payload.update({"message": "Updated to Applied",
                                        "status": "Applied", "updated": True})
                    return payload
            apps[aid] = record
    return {"message": "Application saved", "application_id": aid,
            "status": record.get("status"), "previous_status": None, "updated": False}


@app.get("/api/applications")
async def get_applications(current_user: dict = Depends(get_current_user)):
    """Your tracked applications, newest first."""
    uid = current_user["user_id"]
    if FIREBASE_AVAILABLE:
        apps = FirestoreService.get_user_applications(uid) or []
    else:
        apps = list(_DEMO_APPS.get(uid, {}).values())
    apps.sort(key=lambda a: a.get("appliedDate", ""), reverse=True)
    return {"applications": apps, "statuses": APPLICATION_STATUSES}


@app.put("/api/applications/{app_id}")
async def update_application(app_id: str, status: str, current_user: dict = Depends(get_current_user)):
    """Change an application's status (Saved, Applied, Interview, Offer, Rejected)."""
    if status not in APPLICATION_STATUSES:
        raise HTTPException(status_code=422, detail=f"Status must be one of {APPLICATION_STATUSES}")
    uid = current_user["user_id"]
    if FIREBASE_AVAILABLE:
        if not await run_in_threadpool(FirestoreService.update_application_status, uid, app_id, status):
            raise HTTPException(status_code=404, detail="Application not found")
    else:
        app_rec = _DEMO_APPS.get(uid, {}).get(app_id)
        if not app_rec:
            raise HTTPException(status_code=404, detail="Application not found")
        app_rec["status"] = status
    return {"message": "Updated", "status": status}


@app.delete("/api/applications/{app_id}")
async def delete_application(app_id: str, current_user: dict = Depends(get_current_user)):
    uid = current_user["user_id"]
    if FIREBASE_AVAILABLE:
        if not await run_in_threadpool(FirestoreService.delete_application, uid, app_id):
            raise HTTPException(status_code=404, detail="Application not found")
        return {"message": "Deleted"}
    if not _DEMO_APPS.get(uid, {}).pop(app_id, None):
        raise HTTPException(status_code=404, detail="Application not found")
    return {"message": "Deleted"}

# ============= MATCHING =============
class MatchRequest(BaseModel):
    resume_text: str = Field(..., min_length=50, max_length=30000)
    job_description: str = Field(..., min_length=50, max_length=30000)


@app.post("/api/match")
async def match_cv_to_job(req: MatchRequest):
    """Score a CV against a job description.

    Returns an overall match score, skill coverage, semantic coverage,
    matched/missing skills, and for the top requirements the CV line that
    best supports each one (retrieved with FAISS over MiniLM embeddings).
    """
    admin.feature_on("matching_enabled")
    try:
        return await run_in_threadpool(matcher.match, req.resume_text, req.job_description)
    except Exception as e:
        log.error(f"[MATCH] ERROR: {e}")
        raise HTTPException(status_code=500, detail="Matching failed")

MAX_CV_BYTES = 5 * 1024 * 1024


def extract_cv_text(filename: str, data: bytes) -> str:
    """Text from a PDF, DOCX or TXT CV."""
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        import io
        import pdfplumber
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    if name.endswith(".docx"):
        import io
        import docx
        document = docx.Document(io.BytesIO(data))
        lines = [p.text for p in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if cells:
                    lines.append(" | ".join(cells))
        return "\n".join(line for line in lines if line.strip())
    if name.endswith(".txt"):
        return data.decode("utf-8-sig", errors="ignore")
    raise HTTPException(status_code=415, detail="Upload a PDF, DOCX or TXT file")


@app.post("/api/match/file")
async def match_cv_file_to_job(
    file: UploadFile = File(..., description="CV as PDF, DOCX or TXT (max 5 MB)"),
    job_description: str = Form(..., min_length=50, max_length=30000),
):
    """Same as /api/match, but takes the CV as an uploaded file."""
    admin.feature_on("matching_enabled")
    data = await file.read()
    if len(data) > MAX_CV_BYTES:
        raise HTTPException(status_code=413, detail="CV file larger than 5 MB")
    try:
        text = extract_cv_text(file.filename, data)
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"[MATCH] Could not read {file.filename}: {e}")
        raise HTTPException(status_code=422, detail="Could not read text from this file")
    if len(text.strip()) < 50:
        raise HTTPException(status_code=422, detail="Too little text found in the CV (is it a scanned image?)")
    result = await run_in_threadpool(matcher.match, text, job_description)
    result["cv_characters"] = len(text)
    return result


MAX_RANK_FILES = 10


def _rank(cvs: List[Dict[str, str]], job_description: str) -> Dict:
    """Score every CV against one job and return them best first."""
    ranked = []
    for cv in cvs:
        r = matcher.match(cv["text"], job_description, top_k=3)
        ranked.append({
            "name": cv["name"],
            "match_score": r["match_score"],
            "skill_score": r["skill_score"],
            "semantic_score": r["semantic_score"],
            "matched_skills": r["matched_skills"],
            "missing_skills": r["missing_skills"],
            "confidence": r.get("confidence"),
            "evidence_confidence": r.get("evidence_confidence", r.get("confidence")),
            "score_band": r.get("score_band"),
            "low_signal": r.get("low_signal", False),
            "top_evidence": r["evidence"][:3],
        })
    ranked.sort(key=lambda x: x["match_score"], reverse=True)
    for i, item in enumerate(ranked, 1):
        item["rank"] = i
    return {"count": len(ranked), "ranking": ranked, "method": matcher.embedder.status}


class RankRequest(BaseModel):
    job_description: str = Field(..., min_length=50, max_length=30000)
    resumes: List[Dict[str, str]] = Field(
        ..., min_length=1, max_length=MAX_RANK_FILES,
        description='List of {"name": "...", "text": "..."} (1–10 CVs)',
    )


@app.post("/api/match/rank")
async def rank_cvs(req: RankRequest):
    """Rank several CVs (as text) against one job description."""
    admin.feature_on("matching_enabled")
    cvs = []
    for i, cv in enumerate(req.resumes, 1):
        text = (cv.get("text") or "").strip()
        if len(text) < 50:
            raise HTTPException(status_code=422, detail=f"CV {i} has fewer than 50 characters")
        if len(text) > 30000:
            raise HTTPException(status_code=422, detail=f"CV {i} is longer than 30000 characters")
        cvs.append({"name": cv.get("name") or f"CV {i}", "text": text})
    return await run_in_threadpool(_rank, cvs, req.job_description)


@app.post("/api/match/rank/files")
async def rank_cv_files(
    files: List[UploadFile] = File(..., description="1–10 CVs as PDF, DOCX or TXT (max 5 MB each)"),
    job_description: str = Form(..., min_length=50, max_length=30000),
):
    """Rank several uploaded CVs against one job description, best match first."""
    admin.feature_on("matching_enabled")
    if not files or len(files) > MAX_RANK_FILES:
        raise HTTPException(status_code=422, detail=f"Upload between 1 and {MAX_RANK_FILES} CVs")
    cvs, skipped = [], []
    for f in files:
        data = await f.read()
        if len(data) > MAX_CV_BYTES:
            skipped.append({"name": f.filename, "reason": "larger than 5 MB"})
            continue
        try:
            text = extract_cv_text(f.filename, data)
        except HTTPException as e:
            skipped.append({"name": f.filename, "reason": e.detail})
            continue
        except Exception:
            skipped.append({"name": f.filename, "reason": "could not read text"})
            continue
        if len(text.strip()) < 50:
            skipped.append({"name": f.filename, "reason": "too little text (scanned image?)"})
            continue
        cvs.append({"name": f.filename, "text": text[:30000]})
    if not cvs:
        raise HTTPException(status_code=422, detail={"message": "No readable CVs", "skipped": skipped})
    result = await run_in_threadpool(_rank, cvs, job_description)
    result["skipped"] = skipped
    return result

# ============= ADMIN (owner only) =============
class AdminSettings(BaseModel):
    maintenance_banner: Optional[str] = Field(None, max_length=300)
    registration_enabled: Optional[bool] = None
    matching_enabled: Optional[bool] = None
    job_search_enabled: Optional[bool] = None


@app.get("/api/status")
async def public_status():
    """Public: maintenance banner and which features are on (used by the front end)."""
    return {**admin.settings, "password_reset_email": password_reset.email_configured()}


@app.get("/api/admin/stats", dependencies=[Depends(admin.require_admin)])
async def admin_stats():
    users = list(_DEMO_USERS.values())
    apps = [a for per_user in _DEMO_APPS.values() for a in per_user.values()]
    by_status: Dict[str, int] = {}
    for a in apps:
        by_status[a.get("status", "?")] = by_status.get(a.get("status", "?"), 0) + 1
    return {
        "uptime_seconds": admin.uptime_seconds(),
        "storage": "firebase" if FIREBASE_AVAILABLE else "in-memory (resets on restart)",
        "matcher": matcher.embedder.status,
        "users": {"total": len(users), "suspended": sum(bool(u.get("locked")) for u in users)},
        "applications": {"total": len(apps), "by_status": by_status},
        "events": admin.event_counts(),
        "endpoints": admin.endpoint_stats(),
        "job_feeds": job_feeds.available_sources(),
        "usage_store": usage.status(),
    }


@app.get("/api/admin/usage", dependencies=[Depends(admin.require_admin)])
async def admin_usage(days: int = 30):
    """Daily history: requests, 5xx errors, unique visitors and feature use (UTC days)."""
    rows = await run_in_threadpool(usage.history, days)
    totals = {k: sum(r[k] for r in rows) for k in rows[0] if k not in ("date", "unique_visitors")}
    totals["visitor_days"] = sum(r["unique_visitors"] for r in rows)   # a visitor on 3 days counts 3 times
    return {"days": rows, "totals": totals, "store": usage.status()}


@app.get("/api/admin/users", dependencies=[Depends(admin.require_admin)])
async def admin_users():
    if FIREBASE_AVAILABLE:
        raise HTTPException(status_code=501, detail="User management for Firebase is done in the Firebase console")
    return {"users": [{"email": u["email"], "name": u["name"], "created": u.get("created"),
                       "last_login": u.get("last_login"), "suspended": bool(u.get("locked")),
                       "applications": len(_DEMO_APPS.get(u["id"], {}))} for u in _DEMO_USERS.values()]}


def _admin_find(email: str) -> Dict:
    u = _DEMO_USERS.get(email.lower())
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    return u


@app.post("/api/admin/users/{email}/suspend", dependencies=[Depends(admin.require_admin)])
async def admin_suspend(email: str):
    _admin_find(email)["locked"] = True
    admin.log_event("admin_suspended_user", email=email.lower())
    return {"ok": True}


@app.post("/api/admin/users/{email}/unsuspend", dependencies=[Depends(admin.require_admin)])
async def admin_unsuspend(email: str):
    _admin_find(email)["locked"] = False
    admin.log_event("admin_unsuspended_user", email=email.lower())
    return {"ok": True}


@app.delete("/api/admin/users/{email}", dependencies=[Depends(admin.require_admin)])
async def admin_delete_user(email: str):
    u = _admin_find(email)
    with _DEMO_LOCK:
        _DEMO_USERS.pop(email.lower(), None)
        _DEMO_APPS.pop(u["id"], None)
        _DEMO_RESUMES.pop(u["id"], None)
    admin.log_event("admin_deleted_user", email=email.lower())
    return {"ok": True}


@app.get("/api/admin/logs", dependencies=[Depends(admin.require_admin)])
async def admin_logs(kind: str = "events", limit: int = 100):
    if kind not in ("events", "requests"):
        raise HTTPException(status_code=422, detail="kind must be 'events' or 'requests'")
    return {"kind": kind, "items": admin.recent(min(max(limit, 1), 300), kind)}


@app.get("/api/admin/settings", dependencies=[Depends(admin.require_admin)])
async def admin_get_settings():
    return admin.settings


@app.put("/api/admin/settings", dependencies=[Depends(admin.require_admin)])
async def admin_put_settings(body: AdminSettings):
    changes = {k: v for k, v in body.model_dump().items() if v is not None}
    admin.settings.update(changes)
    admin.log_event("admin_changed_settings", **{k: str(v) for k, v in changes.items()})
    return admin.settings


@app.post("/api/admin/clear-demo-data", dependencies=[Depends(admin.require_admin)])
async def admin_clear(confirm: str = ""):
    if confirm != "DELETE":
        raise HTTPException(status_code=422, detail="Pass ?confirm=DELETE to remove all demo users and applications")
    with _DEMO_LOCK:
        n = len(_DEMO_USERS)
        _DEMO_USERS.clear()
        _DEMO_APPS.clear()
        _DEMO_RESUMES.clear()
    admin.reset_metrics()
    usage.reset()
    admin.log_event("admin_cleared_demo_data", users_removed=n)
    return {"ok": True, "users_removed": n}


# ============= MISC ROUTES =============
@app.get("/health")
async def health():
    """Health check endpoint."""
    return {
        "status": "ok",
        "firebase": FIREBASE_AVAILABLE,
        "matcher": matcher.embedder.status,
    }

@app.get("/")
async def root():
    """Root endpoint."""
    return {
        "message": "HireSense API",
        "version": "1.0.0",
        "docs": "/docs",
        "firebase": FIREBASE_AVAILABLE
    }

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)