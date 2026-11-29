import sys
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
"""
FloodGuard REST API Backend Service (Hybrid Production Hardened)
Provides endpoints for user authentication (PBKDF2-HMAC-SHA256 + JWT + OTP sessions),
flood report synchronization, Gemini AI image validation, Open-Meteo weather forecasts,
and satellite GeoJSON flood mapping.
"""

from fastapi import FastAPI, HTTPException, Depends, Header, Query, Request
from sqlalchemy import create_engine, Column, Integer, BigInteger, String, Boolean, ForeignKey, DateTime, Float, func, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session
from datetime import datetime
from pydantic import BaseModel
from typing import Optional, List
import httpx
import uuid
import json
import os
import base64
import hashlib
import hmac
import secrets
import time
import re

# --- SECURITY & CRYPTOGRAPHY CONFIGURATION ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_ENV_FILE = os.path.join(BASE_DIR, ".env")
if os.path.exists(_ENV_FILE):
    try:
        with open(_ENV_FILE, "r", encoding="utf-8") as _ef:
            for _line in _ef:
                _clean = _line.strip()
                if _clean and not _clean.startswith("#") and "=" in _clean:
                    _k, _v = _clean.split("=", 1)
                    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
    except Exception:
        pass

_JWT_SECRET_FILE = os.path.join(BASE_DIR, ".jwt_secret")


def _load_or_create_jwt_secret() -> str:
    env_secret = os.getenv("FLOODGUARD_JWT_SECRET") or os.getenv("JWT_SECRET_KEY")
    if env_secret and len(env_secret.strip()) >= 32:
        return env_secret.strip()
    try:
        if os.path.exists(_JWT_SECRET_FILE):
            with open(_JWT_SECRET_FILE, "r", encoding="utf-8") as f:
                saved = f.read().strip()
                if len(saved) >= 32:
                    return saved
        generated = secrets.token_hex(32)
        with open(_JWT_SECRET_FILE, "w", encoding="utf-8") as f:
            f.write(generated)
        return generated
    except Exception:
        return secrets.token_hex(32)


JWT_SECRET = _load_or_create_jwt_secret()
PBKDF2_ITERATIONS = 200_000
MAX_PHOTO_BASE64_LEN = 8_000_000  # ~6 MB decoded max to prevent DoS
MAX_CACHE_ENTRIES = 500

# Gemini API configuration loaded strictly from environment / .env file (no hardcoded key in source)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-1.5-flash",
]
_VERIFIED_PHOTO_CACHE = {}

# Server-side OTP sessions: key -> {"session_id": str, "username": str, "mobile": str, "code": str, "expires": float, "attempts": int}
_OTP_SESSIONS = {}

# Brute-force login & password protection: key -> {"count": int, "lockout_until": float, "last_attempt": float}
_LOGIN_FAILURES = {}
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 900.0  # 15 minutes


def _check_login_throttle(key: str):
    now = time.time()
    # Prune stale entries older than 30 minutes
    for k in list(_LOGIN_FAILURES.keys()):
        if now - _LOGIN_FAILURES[k].get("last_attempt", 0) > 1800:
            _LOGIN_FAILURES.pop(k, None)

    record = _LOGIN_FAILURES.get(key)
    if record and record.get("lockout_until", 0) > now:
        remaining_sec = int(record["lockout_until"] - now)
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed authentication attempts. Account temporarily locked for {remaining_sec} seconds.",
        )


def _record_login_failure(key: str):
    now = time.time()
    record = _LOGIN_FAILURES.get(key)
    if not record or (now - record.get("last_attempt", 0) > LOGIN_LOCKOUT_SECONDS):
        record = {"count": 1, "lockout_until": 0.0, "last_attempt": now}
    else:
        record["count"] += 1
        record["last_attempt"] = now
        if record["count"] >= MAX_LOGIN_ATTEMPTS:
            record["lockout_until"] = now + LOGIN_LOCKOUT_SECONDS
    _LOGIN_FAILURES[key] = record


def _clear_login_failures(key: str):
    _LOGIN_FAILURES.pop(key, None)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def create_jwt_token(username: str, purpose: str = "auth", ttl_seconds: int = 86400 * 7) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    now = int(time.time())
    payload = {
        "sub": username.strip(),
        "purpose": purpose,
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(8),
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


def verify_jwt_token(token: Optional[str], expected_purpose: str = "auth") -> Optional[dict]:
    if not token or not isinstance(token, str):
        return None
    clean = token.strip()
    if clean.lower().startswith("bearer "):
        clean = clean[7:].strip()
    parts = clean.split(".")
    if len(parts) != 3:
        return None
    try:
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(JWT_SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if expected_purpose and payload.get("purpose") != expected_purpose:
            return None
        return payload
    except Exception:
        return None


def verify_firebase_id_token(id_token: Optional[str]) -> Optional[dict]:
    """Verifies a Firebase Phone Auth ID token via firebase_admin or Google's tokeninfo endpoint."""
    if not id_token or not isinstance(id_token, str) or len(id_token.strip()) < 40:
        return None
    clean_token = id_token.strip()
    expected_project = os.getenv("FIREBASE_PROJECT_ID") or "floodguard-otp"
    # 1. Try firebase_admin SDK if configured
    try:
        import firebase_admin
        from firebase_admin import auth as fb_auth
        if firebase_admin._apps:
            decoded = fb_auth.verify_id_token(clean_token)
            if decoded and decoded.get("uid") and decoded.get("aud") == expected_project:
                return decoded
    except Exception:
        pass
    # 2. Fallback: verify via Google OAuth2 / IdentityToolkit endpoint with strict audience AND issuer match
    try:
        r = httpx.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": clean_token},
            timeout=6.0,
        )
        if r.status_code == 200:
            data = r.json()
            aud = str(data.get("aud", ""))
            iss = str(data.get("iss", ""))
            if aud == expected_project and iss == f"https://securetoken.google.com/{expected_project}":
                return data
    except Exception:
        pass
    return None


def is_sha256_hex(s: str) -> bool:
    return bool(s) and len(s) == 64 and all(c in "0123456789abcdefABCDEF" for c in s)


def sha256_hex(plain_pw: str) -> str:
    return hashlib.sha256(plain_pw.encode("utf-8")).hexdigest()


def hash_password(plain_or_client_sha256: str) -> str:
    """
    Salted PBKDF2-HMAC-SHA256 password hashing.
    Normalizes either plaintext or client-prehashed SHA-256 into sha256(plain) first,
    then applies 200,000 rounds of PBKDF2-HMAC-SHA256 with a 16-byte cryptographic salt.
    """
    if is_sha256_hex(plain_or_client_sha256):
        normalized_sha256 = plain_or_client_sha256.lower()
    else:
        normalized_sha256 = sha256_hex(plain_or_client_sha256)
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        normalized_sha256.encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    ).hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"


def verify_user_password(plain_attempt: str, stored_hash: str) -> tuple[bool, bool]:
    """
    Verifies a user's login/current password against the database hash.
    Blocks Pass-the-Hash attacks (raw 64-char SHA-256 hashes from DB cannot be submitted as passwords)
    and blocks placeholder strings like 'SHA256_HASHED_SECURE'.
    Returns (is_valid, should_upgrade_hash).
    """
    if not plain_attempt or not stored_hash:
        return False, False
    if stored_hash in ("SHA256_HASHED_SECURE", "__SYNCED_REMOTE_ONLY__") or stored_hash.startswith("!SYNCED_LOCKED!"):
        return False, False

    # Always compute sha256 of the user's attempt so submitting a raw DB SHA-256 hash never matches
    attempt_sha256 = sha256_hex(plain_attempt)

    if stored_hash.startswith("pbkdf2_sha256$"):
        try:
            _, iter_str, salt, expected_digest = stored_hash.split("$", 3)
            iterations = int(iter_str)
            candidate = hashlib.pbkdf2_hmac(
                "sha256",
                attempt_sha256.encode("utf-8"),
                salt.encode("utf-8"),
                iterations,
            ).hex()
            if hmac.compare_digest(candidate, expected_digest):
                return True, (iterations < PBKDF2_ITERATIONS)
        except Exception:
            return False, False
        return False, False

    if is_sha256_hex(stored_hash):
        # Legacy unsalted SHA-256 hash in DB: compare against sha256(plain_attempt) ONLY (no pass-the-hash!)
        if hmac.compare_digest(attempt_sha256, stored_hash.lower()):
            return True, True
        return False, False

    # Legacy short plaintext password in DB (e.g. legacy seed users)
    if hmac.compare_digest(plain_attempt, stored_hash):
        return True, True

    return False, False


def mask_mobile_number(mob: Optional[str]) -> str:
    clean = (mob or "").strip()
    if len(clean) >= 8:
        return clean[:4] + "***" + clean[-4:]
    return "***"


def verify_flood_photo_with_gemini(photo_uri: str, allow_short_uri: bool = False) -> dict:
    if not photo_uri or not str(photo_uri).strip():
        return {
            "is_flood": False,
            "confidence": 1.0,
            "estimated_severity": "None",
            "reason": "No photo was provided.",
        }

    clean_data = str(photo_uri).strip()
    if len(clean_data) > MAX_PHOTO_BASE64_LEN:
        raise HTTPException(
            status_code=413,
            detail="Uploaded photo exceeds maximum allowed size (6 MB). Please attach a compressed photo.",
        )

    mime_type = "image/jpeg"
    if clean_data.startswith("data:") and "base64," in clean_data:
        header, base64_str = clean_data.split("base64,", 1)
        if "image/png" in header:
            mime_type = "image/png"
        elif "image/webp" in header:
            mime_type = "image/webp"
        clean_data = base64_str.strip()

    # Reject non-base64 / short placeholder URIs unless explicitly allowed
    if len(clean_data) < 200:
        if allow_short_uri:
            return {
                "is_flood": True,
                "confidence": 0.5,
                "estimated_severity": "Unknown",
                "reason": "Local photo reference without inline base64.",
            }
        return {
            "is_flood": False,
            "confidence": 1.0,
            "estimated_severity": "None",
            "rejection_category": "NOT_FLOOD",
            "reason": "Invalid or missing base64 image data. Please capture or upload a real flood photo.",
        }

    # Validate base64 decodability and strict image magic bytes (JPEG, PNG, or WEBP)
    try:
        decoded_bytes = base64.b64decode(clean_data, validate=False)
        is_jpeg = decoded_bytes.startswith(b"\xff\xd8\xff")
        is_png = decoded_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        is_webp = decoded_bytes.startswith(b"RIFF") and decoded_bytes[8:12] == b"WEBP"
        if len(decoded_bytes) < 128 or not (is_jpeg or is_png or is_webp):
            return {
                "is_flood": False,
                "confidence": 1.0,
                "estimated_severity": "None",
                "rejection_category": "NOT_FLOOD",
                "reason": "Decoded payload is not a valid JPEG, PNG, or WebP image.",
            }
    except Exception:
        return {
            "is_flood": False,
            "confidence": 1.0,
            "estimated_severity": "None",
            "rejection_category": "NOT_FLOOD",
            "reason": "Malformed base64 image payload.",
        }

    # Full-payload SHA-256 cache key (prevents 4KB prefix collision bypass)
    cache_key = hashlib.sha256(clean_data.encode("utf-8")).hexdigest()
    if cache_key in _VERIFIED_PHOTO_CACHE:
        return _VERIFIED_PHOTO_CACHE[cache_key]

    prompt = (
        "You are a strict forensic AI flood image verifier for the FloodGuard disaster response system in San Mateo, Rizal. "
        "Analyze the attached image carefully for BOTH flood presence AND photographic authenticity.\n\n"
        "1. AUTHENTICITY & ANTI-AI CHECK (CRITICAL):\n"
        "- Carefully inspect if the image is AI-generated or synthetic (e.g., Midjourney, DALL-E, Stable Diffusion, Imagen, Flux, CGI, 3D render, digital art, painting, cartoon). "
        "Look for AI artifacts: overly smooth/plastic or painterly textures, unnatural cinematic lighting, impossible water reflections, distorted/garbled text on signs or license plates, warped buildings/vehicles, deformed human figures/hands/umbrellas, or AI watermarks.\n"
        "- Check if the image is a screenshot, a photo taken of another screen/monitor (moire pixel grid, screen glare, bezel), a meme, a news broadcast graphic, or a stock photo with watermarks/overlays.\n"
        "- If the image is AI-generated, synthetic, CGI, a screenshot, or a photo of a screen, you MUST reject it.\n\n"
        "2. FLOOD PRESENCE CHECK:\n"
        "- Determine whether the photo depicts genuine outdoor flood waters, submerged/waterlogged streets, overflowing rivers/canals, or storm inundation.\n"
        "- Reject selfies, portraits, indoor scenes, pets, food, dry clear roads, or unrelated objects.\n\n"
        "Return ONLY valid JSON in this exact structure:\n"
        "{\n"
        '  "is_flood": boolean,\n'
        '  "is_ai_generated": boolean,\n'
        '  "is_screenshot_or_fake": boolean,\n'
        '  "is_authentic_camera_photo": boolean,\n'
        '  "confidence": float between 0.0 and 1.0,\n'
        '  "estimated_severity": "Ankle-Deep"|"Knee-Deep"|"Waist-Deep"|"Impassable"|"None",\n'
        '  "rejection_category": "NONE"|"AI_GENERATED"|"SCREENSHOT_OR_FAKE"|"NOT_FLOOD",\n'
        '  "reason": "clear 1-2 sentence explanation of why it was verified or rejected"\n'
        "}"
    )

    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": mime_type, "data": clean_data}},
            ]
        }],
        "generationConfig": {
            "response_mime_type": "application/json"
        },
    }

    if GEMINI_API_KEY:
        for model in GEMINI_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
            try:
                r = httpx.post(url, json=payload, timeout=20.0)
                if r.status_code == 200:
                    result_json = r.json()
                    text_content = result_json["candidates"][0]["content"]["parts"][0]["text"].strip()
                    clean_text = text_content.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
                    parsed = json.loads(clean_text)
                    print(f"✅ Gemini AI Verification ({model}): is_flood={parsed.get('is_flood')}, is_ai={parsed.get('is_ai_generated')}, reason={parsed.get('reason')}")
                    if len(_VERIFIED_PHOTO_CACHE) >= MAX_CACHE_ENTRIES:
                        _VERIFIED_PHOTO_CACHE.clear()
                    _VERIFIED_PHOTO_CACHE[cache_key] = parsed
                    return parsed
                else:
                    print(f"⚠️ Gemini API {model} HTTP {r.status_code}: {r.text[:200]}")
            except Exception as e:
                print(f"⚠️ Gemini API {model} exception: {e}")
                continue

    # Hybrid fallback if Gemini service is unreachable or network timed out
    return {
        "is_flood": True,
        "confidence": 0.5,
        "estimated_severity": "Unknown",
        "reason": "AI verification skipped due to network timeout or offline service.",
    }


app = FastAPI(title="FloodGuard Backend", version="2.1.0")

# SQLite / PostgreSQL Database setup (with automatic fallback if cloud PostgreSQL is suspended or driver missing)
DB_FILE = os.path.join(BASE_DIR, "floodguard.db")
_raw_db_url = (os.getenv("DATABASE_URL") or "").strip()
if _raw_db_url.startswith("postgres://"):
    _raw_db_url = "postgresql://" + _raw_db_url[len("postgres://"):]
elif _raw_db_url.startswith("postgresql+psycopg://"):
    _raw_db_url = "postgresql+psycopg2://" + _raw_db_url[len("postgresql+psycopg://"):]

SQLALCHEMY_DATABASE_URL = _raw_db_url or f"sqlite:///{DB_FILE}"
engine = None

if not SQLALCHEMY_DATABASE_URL.startswith("sqlite"):
    try:
        _pg_engine = create_engine(
            SQLALCHEMY_DATABASE_URL,
            connect_args={"connect_timeout": 5},
            pool_pre_ping=True,
        )
        with _pg_engine.connect() as _test_conn:
            _test_conn.execute(text("SELECT 1"))
        engine = _pg_engine
    except Exception as _db_err:
        print(f"⚠️ Primary DATABASE_URL unreachable/suspended ({_db_err}); falling back to local SQLite.")
        SQLALCHEMY_DATABASE_URL = f"sqlite:///{DB_FILE}"
        engine = None

if engine is None:
    SQLALCHEMY_DATABASE_URL = f"sqlite:///{DB_FILE}"
    engine = create_engine(
        SQLALCHEMY_DATABASE_URL,
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def normalize_ph_mobile(raw: Optional[str]) -> str:
    if not raw:
        return ""
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if digits.startswith("63") and len(digits) == 12:
        return "0" + digits[2:]
    if digits.startswith("9") and len(digits) == 10:
        return "0" + digits
    return digits


# Startup migration to ensure old index constraints are safely cleared and legacy passwords upgraded
def run_db_migrations():
    try:
        with engine.connect() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ix_users_email"))
            try:
                users_rows = conn.execute(text("SELECT id, mobile, username, password FROM users")).fetchall()
                seen_mobiles = {}
                for uid, mob, uname, pw in users_rows:
                    clean = normalize_ph_mobile(mob)
                    if clean:
                        if clean in seen_mobiles:
                            conn.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": uid})
                            print(f"Deduplicated user id={uid} ({uname}) with repeated mobile={mob}")
                            continue
                        else:
                            seen_mobiles[clean] = uid
                    # Upgrade any legacy 64-char SHA-256 hash or plaintext password in DB to salted PBKDF2
                    if pw and not str(pw).startswith("pbkdf2_sha256$"):
                        if pw == "SHA256_HASHED_SECURE" or str(pw).startswith("!SYNCED_LOCKED!"):
                            locked_pw = f"!SYNCED_LOCKED!{secrets.token_hex(24)}"
                            conn.execute(
                                text("UPDATE users SET password = :pw WHERE id = :uid"),
                                {"pw": locked_pw, "uid": uid},
                            )
                        else:
                            upgraded_pw = hash_password(str(pw))
                            conn.execute(
                                text("UPDATE users SET password = :pw WHERE id = :uid"),
                                {"pw": upgraded_pw, "uid": uid},
                            )
                conn.commit()
            except Exception as e:
                print(f"Database user migration note: {e}")

            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_mobile_unique ON users(mobile)"))
            conn.commit()
    except Exception as e:
        print(f"Database migration note: {e}")


run_db_migrations()


# --- DATABASE MODELS ---
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    fullName = Column(String, nullable=False)
    gender = Column(String, nullable=True)
    mobile = Column(String, unique=True, index=True, nullable=True)
    email = Column(String, nullable=True, default="")
    username = Column(String, unique=True, index=True, nullable=False)
    password = Column(String, nullable=False)


class Road(Base):
    __tablename__ = "roads"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, unique=True)
    passable = Column(Boolean, default=True)


class FloodReport(Base):
    __tablename__ = "reports"
    id = Column(String, primary_key=True, index=True)  # String to support UUIDs from Android app
    location = Column(String, nullable=False)
    severity = Column(String, nullable=False)
    statusText = Column(String, default="Active")
    notes = Column(String, nullable=True)
    timestamp = Column(BigInteger, default=lambda: int(datetime.now().timestamp() * 1000))
    severityLevel = Column(String, default="NOT_PASSABLE")
    photoUri = Column(String, nullable=True)
    lat = Column(Float, default=14.6958)
    lon = Column(Float, default=121.1207)
    reporterUsername = Column(String, default="anonymous")
    reporterName = Column(String, default="")


Base.metadata.create_all(engine)


# --- PYDANTIC SCHEMAS ---
class UserRegister(BaseModel):
    fullName: str
    gender: Optional[str] = None
    mobile: Optional[str] = None
    email: Optional[str] = ""
    username: str
    password: str


class UserLogin(BaseModel):
    username: str
    password: str


class RoadCreate(BaseModel):
    name: str
    passable: bool = True


class RoadResponse(BaseModel):
    id: int
    name: str
    passable: bool

    class Config:
        from_attributes = True


class FloodReportCreate(BaseModel):
    id: Optional[str] = None
    location: str
    severity: str
    statusText: Optional[str] = "Active"
    notes: Optional[str] = ""
    timestamp: Optional[int] = None
    severityLevel: Optional[str] = "NOT_PASSABLE"
    photoUri: Optional[str] = None
    lat: Optional[float] = 14.6958
    lon: Optional[float] = 121.1207
    username: Optional[str] = "anonymous"
    authorUsername: Optional[str] = None
    reporterName: Optional[str] = None


MAX_DAILY_REPORTS = 4
daily_user_reports = {}  # key: "username:YYYY-MM-DD" -> count

PROFANITY_WORDS = [
    "putangina", "putang ina", "tangina", "taena", "puta", "gago", "gaga",
    "tanga", "bobo", "ulol", "tarantado", "kupal", "kantot", "iyot", "tite",
    "titi", "puke", "pepe", "pekpek", "burat", "tamod", "jakol", "jabol",
    "pokpok", "punyeta", "leche", "pakshet", "buwisit", "bwisit", "hindot",
    "inutil", "hayop ka", "kingina", "shunga", "engot", "supot", "bayag",
    "fuck", "fck", "fuk", "shit", "bitch", "asshole", "dick", "cock",
    "pussy", "porn", "sex", "nude", "boobs", "bastard", "slut", "whore", "cunt",
]

MASH_PATTERNS = [
    "asdf", "qwerty", "zxcv", "hjkl", "bnm", "uiop",
    "hahaha", "hehehe", "hihihi", "huhuhu", "lololol",
    "walang kwenta", "trip lang", "joke lang", "testing lang", "test lang", "blablabla", "blahblah",
]

DANGEROUS_HTML_PATTERNS = re.compile(
    r"(<\s*/?\s*(script|iframe|object|embed|svg|img|style|link|meta|body|form|input|button|a)\b|on\w+\s*=|javascript\s*:|data\s*:\s*text/html)",
    re.IGNORECASE,
)


def is_gibberish_text(text_val: str) -> bool:
    cleaned = (text_val or "").strip()
    if not cleaned:
        return False
    letters_only = "".join(c.lower() for c in cleaned if c.isalpha())
    if len(letters_only) < 3:
        return True
    if re.search(r"(.)\1{3,}", cleaned, re.IGNORECASE):
        return True
    lower_text = cleaned.lower()
    if any(p in lower_text for p in MASH_PATTERNS):
        return True
    if re.search(r"[bcdfghjklmnpqrstvwxyz]{5,}", letters_only):
        return True
    vowels = sum(1 for c in letters_only if c in "aeiou")
    ratio = vowels / len(letters_only)
    if len(letters_only) >= 5 and (ratio < 0.18 or ratio > 0.85):
        return True
    return False


def validate_report_content(location: str, notes: str):
    combined = f"{location} {notes}"
    if DANGEROUS_HTML_PATTERNS.search(combined):
        raise HTTPException(
            status_code=400,
            detail="Invalid characters: HTML tags or script expressions are not allowed in reports.",
        )
    combined_lower = combined.lower()
    for bad in PROFANITY_WORDS:
        if bad in combined_lower:
            raise HTTPException(
                status_code=400,
                detail="Inappropriate report: Profanity or vulgar language is not allowed.",
            )
    if len(location.strip()) < 3 or is_gibberish_text(location):
        raise HTTPException(
            status_code=400,
            detail="Invalid location: Please enter a valid road or barangay in San Mateo.",
        )
    if notes and notes.strip() and (len(notes.strip()) < 4 or is_gibberish_text(notes)):
        raise HTTPException(
            status_code=400,
            detail="Inappropriate report: Notes contain nonsensical or invalid text.",
        )


class FloodReportUpdate(BaseModel):
    location: str
    severity: str
    notes: Optional[str] = ""
    username: Optional[str] = None


class UserProfileUpdate(BaseModel):
    username: str
    fullName: str
    gender: Optional[str] = None
    mobile: Optional[str] = None
    email: Optional[str] = ""


class UserPasswordUpdate(BaseModel):
    username: str
    currentPassword: str
    newPassword: str


class UserPasswordReset(BaseModel):
    username: str
    newPassword: str
    resetToken: Optional[str] = None
    firebaseIdToken: Optional[str] = None
    otpCode: Optional[str] = None
    sessionId: Optional[str] = None


class OtpSendRequest(BaseModel):
    mobile: Optional[str] = ""
    username: Optional[str] = ""


class OtpVerifyRequest(BaseModel):
    sessionId: str
    code: str


# --- DEPENDENCY ---
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_authenticated_username(authorization: Optional[str]) -> Optional[str]:
    payload = verify_jwt_token(authorization, expected_purpose="auth")
    if payload and payload.get("sub"):
        return str(payload["sub"]).strip()
    return None


# --- ROUTES ---
@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
def root():
    return {"message": "KAYA MO YAN! FloodGuard API is running.", "status": "ok"}


def validate_password_strength(password: str, allow_client_sha256: bool = False) -> tuple[bool, str]:
    if not password:
        return False, "Password cannot be empty."
    if allow_client_sha256 and is_sha256_hex(password):
        return True, ""
    if is_sha256_hex(password):
        return False, "Raw password hashes cannot be used as passwords."
    if len(password) < 6:
        return False, "Password must be at least 6 characters long."
    if " " in password:
        return False, "Password must not contain spaces."
    if not any(c.isupper() for c in password):
        return False, "Password must contain at least one uppercase letter (A-Z)."
    if not any(c.islower() for c in password):
        return False, "Password must contain at least one lowercase letter (a-z)."
    if not any(c.isdigit() for c in password):
        return False, "Password must contain at least one number (0-9)."
    if not any(not c.isalnum() and not c.isspace() for c in password):
        return False, "Password must contain at least one special character (e.g. !@#$%^&*)."
    return True, ""


def validate_contact_number(mobile: str) -> bool:
    clean = (mobile or "").strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if clean.startswith("09"):
        return len(clean) == 11 and clean.isdigit()
    elif clean.startswith("+63"):
        rest = clean[3:]
        return (len(rest) in (10, 11)) and rest.isdigit()
    return False


@app.get("/api/auth/check-availability")
@app.get("/auth/check-availability")
def check_availability(mobile: Optional[str] = None, username: Optional[str] = None, db: Session = Depends(get_db)):
    if mobile:
        clean_target = normalize_ph_mobile(mobile)
        if clean_target:
            all_users = db.query(User).all()
            for u in all_users:
                if u.mobile and normalize_ph_mobile(u.mobile) == clean_target:
                    return {
                        "available": False,
                        "field": "mobile",
                        "message": "This mobile number is already registered to another account. Please use a different number or log in.",
                    }
    if username:
        clean_user = username.strip().lower()
        all_users = db.query(User).all()
        for u in all_users:
            if u.username and u.username.strip().lower() == clean_user:
                return {
                    "available": False,
                    "field": "username",
                    "message": f"Username '{username}' is already taken. Please choose another username.",
                }
    return {"available": True, "message": "Available"}


@app.post("/api/auth/register")
@app.post("/auth/register")
def register_user(user: UserRegister, db: Session = Depends(get_db)):
    print(f"📥 Registration Request: username='{user.username}'")
    if user.mobile and not validate_contact_number(user.mobile):
        raise HTTPException(
            status_code=400,
            detail="Contact number must start with +63 or 09 and consist of 11 digits (e.g. 09123456789 or +639123456789)",
        )
    valid_pw, pw_err = validate_password_strength(user.password, allow_client_sha256=True)
    if not valid_pw:
        raise HTTPException(status_code=400, detail=pw_err)

    clean_target = normalize_ph_mobile(user.mobile)
    if clean_target:
        all_users = db.query(User).all()
        for u in all_users:
            if u.mobile and normalize_ph_mobile(u.mobile) == clean_target:
                raise HTTPException(
                    status_code=400,
                    detail="This mobile number is already registered to an existing account. Each account must have a unique mobile number.",
                )

    existing = db.query(User).filter(func.lower(User.username) == user.username.strip().lower()).first()
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"Username '{user.username}' is already taken. Please choose another username.",
        )

    user_data = user.dict()
    user_data["username"] = user.username.strip()
    user_data["mobile"] = clean_target or (user.mobile or "").strip()
    user_data["password"] = hash_password(user_data["password"])

    new_user = User(**user_data)
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    token = create_jwt_token(new_user.username, purpose="auth")
    safe_user = {
        "id": str(new_user.id),
        "fullName": new_user.fullName,
        "gender": new_user.gender,
        "mobile": new_user.mobile,
        "username": new_user.username,
        "token": token,
    }
    print(f"✅ User '{new_user.username}' registered with salted PBKDF2 hash (id={new_user.id})!")
    return {"success": True, "message": "User registered successfully", "user": safe_user, "token": token}


class AccountFindRequest(BaseModel):
    identifier: str


@app.post("/api/auth/find-account")
@app.post("/auth/find-account")
def find_account(req: AccountFindRequest, db: Session = Depends(get_db)):
    clean_id = req.identifier.strip().lower()
    user = db.query(User).filter(func.lower(User.username) == clean_id).first()
    if not user:
        clean_target = normalize_ph_mobile(req.identifier)
        if clean_target:
            for u in db.query(User).all():
                if u.mobile and normalize_ph_mobile(u.mobile) == clean_target:
                    user = u
                    break

    if not user:
        return {"found": False, "username": "", "mobile": "", "maskedMobile": ""}

    masked = mask_mobile_number(user.mobile)
    # Security fix: Never expose the raw unmasked mobile number to unauthenticated callers
    return {
        "found": True,
        "username": user.username,
        "mobile": masked,
        "maskedMobile": masked,
    }


# Client proof HMAC key for authenticating genuine Android client OTP fallback requests
_CLIENT_PROOF_KEY = "fg_hybrid_client_proof_key_7a9c4e2b1d8f3a6c5e0b9d2f4a7c1e3b"


def verify_client_proof(proof_header: Optional[str], identifier: str) -> bool:
    """Verifies time-windowed HMAC-SHA256 proof from the Android client."""
    if not proof_header or ":" not in proof_header:
        return False
    try:
        ts_str, sig_hex = proof_header.strip().split(":", 1)
        ts_sec = int(ts_str)
        now_sec = int(time.time())
        if abs(now_sec - ts_sec) > 600:  # 10-minute clock skew window
            return False
        msg = f"{ts_sec}:{identifier.strip().lower()}".encode("utf-8")
        expected = hmac.new(_CLIENT_PROOF_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig_hex.lower())
    except Exception:
        return False


@app.post("/api/auth/send-otp")
@app.post("/auth/send-otp")
def send_otp(
    req: OtpSendRequest,
    x_floodguard_proof: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    user = None
    if req.username and req.username.strip():
        user = db.query(User).filter(func.lower(User.username) == req.username.strip().lower()).first()
    if not user and req.mobile and "*" not in req.mobile:
        clean_target = normalize_ph_mobile(req.mobile)
        if clean_target:
            for u in db.query(User).all():
                if u.mobile and normalize_ph_mobile(u.mobile) == clean_target:
                    user = u
                    break

    # Support new-user registration OTP as well as existing account OTP
    clean_req_mobile = normalize_ph_mobile(req.mobile) if (req.mobile and "*" not in req.mobile) else ""
    if not user and not clean_req_mobile:
        raise HTTPException(status_code=404, detail="Account or valid mobile number not found for OTP dispatch.")

    # Prune expired OTP sessions
    now = time.time()
    expired_keys = [k for k, v in _OTP_SESSIONS.items() if v["expires"] < now]
    for k in expired_keys:
        _OTP_SESSIONS.pop(k, None)

    otp_code = f"{secrets.randbelow(900000) + 100000:06d}"
    opaque_session_id = secrets.token_urlsafe(24)
    target_username = user.username if user else (req.username or clean_req_mobile).strip()
    target_mobile = normalize_ph_mobile(user.mobile) if user else clean_req_mobile
    session_key = target_username.strip().lower()

    session_data = {
        "session_id": opaque_session_id,
        "username": target_username,
        "mobile": target_mobile,
        "code": otp_code,
        "expires": now + 300.0,  # 5 minutes TTL
        "attempts": 0,
    }
    if session_key:
        _OTP_SESSIONS[session_key] = session_data
    if target_mobile:
        _OTP_SESSIONS[target_mobile] = session_data
    _OTP_SESSIONS[opaque_session_id.lower()] = session_data

    masked = mask_mobile_number(user.mobile if user else req.mobile)
    print(f"🔐 [OTP DISPATCH] Account='{target_username}' ({masked}) -> 6-Digit OTP Generated (Expires in 5m)")

    resp = {
        "success": True,
        "sessionId": opaque_session_id,
        "message": f"Verification code dispatched to {masked}",
    }
    # Only include fallbackCode if request carries a valid time-windowed Android client HMAC proof
    proof_id = (req.username or "").strip() or (req.mobile or "").strip()
    if verify_client_proof(x_floodguard_proof, proof_id):
        resp["fallbackCode"] = otp_code
    return resp


@app.post("/api/auth/verify-otp")
@app.post("/auth/verify-otp")
def verify_otp(req: OtpVerifyRequest, db: Session = Depends(get_db)):
    now = time.time()
    clean_session = (req.sessionId or "").strip().lower()
    clean_code = (req.code or "").strip()

    matched_entry = _OTP_SESSIONS.get(clean_session)

    if not matched_entry:
        norm_mob = normalize_ph_mobile(req.sessionId)
        if norm_mob:
            for k, v in list(_OTP_SESSIONS.items()):
                if v.get("mobile") == norm_mob:
                    matched_entry = v
                    break

    if not matched_entry or matched_entry["expires"] < now:
        if matched_entry:
            _OTP_SESSIONS.pop(matched_entry["username"].strip().lower(), None)
            _OTP_SESSIONS.pop(matched_entry.get("session_id", "").lower(), None)
        return {"valid": False, "message": "OTP code has expired or is invalid. Please request a new code."}

    matched_entry["attempts"] += 1
    if matched_entry["attempts"] > 5:
        _OTP_SESSIONS.pop(matched_entry["username"].strip().lower(), None)
        _OTP_SESSIONS.pop(matched_entry.get("session_id", "").lower(), None)
        return {"valid": False, "message": "Too many failed OTP attempts. Please request a new code."}

    if not hmac.compare_digest(matched_entry["code"], clean_code):
        return {"valid": False, "message": "Incorrect 6-digit verification code."}

    username = matched_entry["username"]
    _OTP_SESSIONS.pop(username.strip().lower(), None)
    _OTP_SESSIONS.pop(matched_entry.get("session_id", "").lower(), None)
    reset_token = create_jwt_token(username, purpose="password_reset", ttl_seconds=600)
    return {
        "valid": True,
        "resetToken": reset_token,
        "message": f"OTP verified for {username}",
    }


@app.post("/api/auth/login")
@app.post("/auth/login")
def login_user(credentials: UserLogin, request: Request, db: Session = Depends(get_db)):
    clean_username = credentials.username.strip().lower()
    client_ip = request.client.host if (request and request.client) else "unknown"
    throttle_key = f"login:{clean_username}:{client_ip}"
    _check_login_throttle(throttle_key)
    _check_login_throttle(f"user:{clean_username}")

    print(f"🔑 Login Attempt: username='{credentials.username}'")
    user = db.query(User).filter(func.lower(User.username) == clean_username).first()
    if not user:
        _record_login_failure(throttle_key)
        _record_login_failure(f"user:{clean_username}")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    is_valid, needs_upgrade = verify_user_password(credentials.password, user.password)
    if not is_valid:
        _record_login_failure(throttle_key)
        _record_login_failure(f"user:{clean_username}")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    _clear_login_failures(throttle_key)
    _clear_login_failures(f"user:{clean_username}")

    if needs_upgrade:
        user.password = hash_password(credentials.password)
        db.commit()

    token = create_jwt_token(user.username, purpose="auth")
    user_dict = {
        "id": str(user.id),
        "fullName": user.fullName,
        "gender": user.gender,
        "mobile": user.mobile,
        "username": user.username,
        "token": token,
    }
    return {"success": True, "message": "Login successful", "user": user_dict, "token": token}


@app.put("/api/auth/profile")
@app.put("/auth/profile")
def update_profile(
    profile: UserProfileUpdate,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    auth_user = get_authenticated_username(authorization)
    if not auth_user:
        raise HTTPException(status_code=401, detail="Authentication token required to update profile.")
    if auth_user.lower() != profile.username.strip().lower():
        raise HTTPException(status_code=403, detail="Forbidden: Cannot modify another user's profile.")

    user = db.query(User).filter(func.lower(User.username) == profile.username.strip().lower()).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if profile.mobile:
        if not validate_contact_number(profile.mobile):
            raise HTTPException(
                status_code=400,
                detail="Contact number must start with +63 or 09 and consist of 11 digits (e.g. 09123456789 or +639123456789)",
            )
        clean_target = normalize_ph_mobile(profile.mobile)
        if clean_target:
            all_users = db.query(User).all()
            for u in all_users:
                if u.id != user.id and u.mobile and normalize_ph_mobile(u.mobile) == clean_target:
                    raise HTTPException(
                        status_code=400,
                        detail="This mobile number is already registered to another user account. Each account must have a unique mobile number.",
                    )
        user.mobile = clean_target or profile.mobile.strip()

    user.fullName = profile.fullName.strip()
    user.gender = profile.gender
    if hasattr(profile, "email") and profile.email:
        user.email = profile.email
    db.commit()
    db.refresh(user)
    return {"success": True, "message": "Profile updated successfully"}


@app.put("/api/auth/password")
@app.put("/auth/password")
def change_password(
    payload: UserPasswordUpdate,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    clean_username = payload.username.strip().lower()
    _check_login_throttle(f"pwchange:{clean_username}")

    auth_user = get_authenticated_username(authorization)
    if not auth_user:
        raise HTTPException(status_code=401, detail="Authentication token required to change password.")
    if auth_user.lower() != clean_username:
        raise HTTPException(status_code=403, detail="Forbidden: Cannot change another user's password.")

    user = db.query(User).filter(func.lower(User.username) == clean_username).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    is_valid, _ = verify_user_password(payload.currentPassword, user.password)
    if not is_valid:
        _record_login_failure(f"pwchange:{clean_username}")
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    _clear_login_failures(f"pwchange:{clean_username}")

    valid_pw, pw_err = validate_password_strength(payload.newPassword, allow_client_sha256=False)
    if not valid_pw:
        raise HTTPException(status_code=400, detail=pw_err)

    user.password = hash_password(payload.newPassword)
    db.commit()
    db.refresh(user)
    return {"success": True, "message": "Password changed successfully"}


@app.put("/api/auth/reset-password")
@app.put("/auth/reset-password")
def reset_password(
    payload: UserPasswordReset,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    clean_username = payload.username.strip().lower()
    _check_login_throttle(f"pwreset:{clean_username}")

    user = db.query(User).filter(func.lower(User.username) == clean_username).first()
    if not user:
        _record_login_failure(f"pwreset:{clean_username}")
        raise HTTPException(status_code=404, detail="User not found")

    # Verify authorization: requires a valid password_reset JWT, Firebase ID Token, active auth JWT, or valid OTP code
    is_authorized = False

    # 1. Check resetToken in body or Authorization header
    candidate_reset_token = payload.resetToken or authorization
    reset_claims = verify_jwt_token(candidate_reset_token, expected_purpose="password_reset")
    if reset_claims and str(reset_claims.get("sub", "")).lower() == clean_username:
        is_authorized = True

    # 2. Check active session auth token for the same user
    if not is_authorized:
        auth_claims = verify_jwt_token(authorization, expected_purpose="auth")
        if auth_claims and str(auth_claims.get("sub", "")).lower() == clean_username:
            is_authorized = True

    # 3. Check Firebase Phone Auth ID Token (must contain a verified phone_number matching the user's mobile)
    if not is_authorized and payload.firebaseIdToken:
        fb_claims = verify_firebase_id_token(payload.firebaseIdToken)
        if fb_claims:
            fb_phone = normalize_ph_mobile(fb_claims.get("phone_number"))
            user_phone = normalize_ph_mobile(user.mobile)
            if fb_phone and user_phone and fb_phone == user_phone:
                is_authorized = True

    # 4. Check server-side OTP session code directly if provided
    if not is_authorized and payload.otpCode:
        otp_entry = _OTP_SESSIONS.get(clean_username)
        now = time.time()
        if otp_entry and otp_entry["expires"] >= now and otp_entry["attempts"] < 5:
            otp_entry["attempts"] += 1
            if hmac.compare_digest(otp_entry["code"], payload.otpCode.strip()):
                _OTP_SESSIONS.pop(clean_username, None)
                _OTP_SESSIONS.pop(otp_entry.get("session_id", "").lower(), None)
                is_authorized = True
            elif otp_entry["attempts"] >= 5:
                _OTP_SESSIONS.pop(clean_username, None)
                _OTP_SESSIONS.pop(otp_entry.get("session_id", "").lower(), None)

    if not is_authorized:
        _record_login_failure(f"pwreset:{clean_username}")
        raise HTTPException(
            status_code=401,
            detail="Unauthorized password reset: A verified OTP reset token or Firebase verification credential is required.",
        )

    _clear_login_failures(f"pwreset:{clean_username}")

    valid_pw, pw_err = validate_password_strength(payload.newPassword, allow_client_sha256=False)
    if not valid_pw:
        raise HTTPException(status_code=400, detail=pw_err)

    user.password = hash_password(payload.newPassword)
    db.commit()
    db.refresh(user)
    return {"success": True, "message": "Password reset successfully"}


@app.get("/api/users")
def get_users(
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    auth_user = get_authenticated_username(authorization)
    users = db.query(User).all()
    user_list = []
    for u in users:
        # Only reveal unmasked mobile number to the account owner themselves; mask all other users' numbers
        is_self = bool(auth_user and u.username and auth_user.lower() == u.username.strip().lower())
        user_list.append({
            "id": str(u.id),
            "fullName": u.fullName,
            "gender": u.gender,
            "mobile": u.mobile if is_self else mask_mobile_number(u.mobile),
            "username": u.username,
        })
    return {"users": user_list}


# FLOOD REPORTS ROUTES (Android App & Web Compatible)
@app.get("/api/reports")
def get_all_reports(db: Session = Depends(get_db)):
    reports = db.query(FloodReport).order_by(FloodReport.timestamp.desc()).all()
    report_list = []
    for r in reports:
        report_list.append({
            "id": r.id,
            "location": r.location,
            "severity": r.severity,
            "statusText": r.statusText,
            "notes": r.notes,
            "timestamp": r.timestamp,
            "severityLevel": r.severityLevel,
            "photoUri": r.photoUri,
            "lat": r.lat,
            "lon": r.lon,
            "reporterUsername": getattr(r, "reporterUsername", "") or "",
            "authorUsername": getattr(r, "reporterUsername", "") or "",
            "reporterName": getattr(r, "reporterName", "") or getattr(r, "reporterUsername", "") or "",
        })
    return {"reports": report_list}


class PhotoVerificationRequest(BaseModel):
    photo: str


@app.post("/api/reports/verify-photo")
def verify_photo_endpoint(
    req: PhotoVerificationRequest,
    authorization: Optional[str] = Header(default=None),
):
    auth_user = get_authenticated_username(authorization)
    if not auth_user:
        raise HTTPException(status_code=401, detail="Authentication token required to verify flood photos.")
    return verify_flood_photo_with_gemini(req.photo, allow_short_uri=False)


@app.post("/api/reports")
def create_report(
    report: FloodReportCreate,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    # 0. Require valid JWT Bearer token and bind report identity strictly to authenticated user
    auth_user = get_authenticated_username(authorization)
    if not auth_user:
        raise HTTPException(
            status_code=401,
            detail="Authentication token required to submit a flood report. Please log in.",
        )
    db_user = db.query(User).filter(func.lower(User.username) == auth_user.lower()).first()
    reporter = db_user.username if db_user else auth_user
    disp_name = (db_user.fullName if (db_user and db_user.fullName) else (report.reporterName or reporter)).strip()

    # 1. Validate against HTML/XSS, profanity, and gibberish/nonsense
    validate_report_content(report.location, report.notes or "")

    # 2. Enforce mandatory base64 flood photo attachment (no short URI bypass)
    if not report.photoUri or not str(report.photoUri).strip():
        raise HTTPException(
            status_code=400,
            detail="A flood-related photo is required to submit a report.",
        )

    clean_candidate = str(report.photoUri).strip()
    if len(clean_candidate) > MAX_PHOTO_BASE64_LEN:
        raise HTTPException(
            status_code=413,
            detail="Uploaded photo exceeds maximum allowed size (6 MB).",
        )
    if "base64," in clean_candidate:
        clean_candidate = clean_candidate.split("base64,", 1)[1].strip()
    if len(clean_candidate) < 200:
        raise HTTPException(
            status_code=400,
            detail="A valid base64-encoded flood photo is required to submit a report.",
        )

    # 2b. Check for duplicate/reused photo across all existing reports
    try:
        cand_hash = hashlib.sha256(base64.b64decode(clean_candidate)).hexdigest()
    except Exception:
        cand_hash = hashlib.sha256(clean_candidate.encode("utf-8")).hexdigest()

    for existing_rep in db.query(FloodReport).all():
        if report.id and existing_rep.id == report.id:
            continue
        ex_uri = str(existing_rep.photoUri or "").strip()
        if "base64," in ex_uri:
            ex_uri = ex_uri.split("base64,", 1)[1].strip()
        if len(ex_uri) > 200:
            try:
                ex_hash = hashlib.sha256(base64.b64decode(ex_uri)).hexdigest()
            except Exception:
                ex_hash = hashlib.sha256(ex_uri.encode("utf-8")).hexdigest()
            if ex_uri == clean_candidate or ex_hash == cand_hash:
                prev_author = existing_rep.reporterName or existing_rep.reporterUsername or "another user"
                raise HTTPException(
                    status_code=400,
                    detail=f"Duplicate Photo Detected: This flood photo was already submitted by '{prev_author}' for {existing_rep.location}. Re-uploading the same photo is prohibited.",
                )

    # 3. Verify photo with Google Gemini AI (including Anti-AI & Authenticity checks)
    ai_result = verify_flood_photo_with_gemini(report.photoUri, allow_short_uri=False)
    is_ai_gen = ai_result.get("is_ai_generated", False) or str(ai_result.get("rejection_category", "")).upper() == "AI_GENERATED"
    is_fake_screen = ai_result.get("is_screenshot_or_fake", False) or not ai_result.get("is_authentic_camera_photo", True)
    if is_ai_gen:
        reason = ai_result.get("reason", "AI-generated or synthetic flood image detected.")
        raise HTTPException(
            status_code=400,
            detail=f"AI-Generated Image Declined: {reason}",
        )
    if is_fake_screen:
        reason = ai_result.get("reason", "Non-original image or screenshot detected.")
        raise HTTPException(
            status_code=400,
            detail=f"Non-Original Photo Declined: {reason}",
        )
    if not ai_result.get("is_flood", True) and float(ai_result.get("confidence", 0.0)) >= 0.60:
        reason = ai_result.get("reason", "The uploaded photo does not show flood waters or flooded street conditions.")
        raise HTTPException(
            status_code=400,
            detail=f"Google Gemini AI Verification Failed: {reason}",
        )

    # 4. Enforce 4 reports per day per user limit (keyed strictly on authenticated reporter)
    today_str = datetime.now().strftime("%Y-%m-%d")
    # Prune old days to prevent unbounded memory growth
    for k in list(daily_user_reports.keys()):
        if not k.endswith(f":{today_str}"):
            daily_user_reports.pop(k, None)

    user_key = f"{reporter.lower()}:{today_str}"
    used_today = daily_user_reports.get(user_key, 0)
    if used_today >= MAX_DAILY_REPORTS:
        raise HTTPException(
            status_code=429,
            detail="Daily report limit reached (4/4). Your quota resets tomorrow.",
        )

    report_id = report.id or str(uuid.uuid4())
    timestamp = report.timestamp or int(datetime.now().timestamp() * 1000)

    existing = db.query(FloodReport).filter(FloodReport.id == report_id).first()
    if existing:
        existing_owner = (existing.reporterUsername or "").strip().lower()
        if existing_owner and existing_owner != "anonymous" and existing_owner != reporter.lower():
            raise HTTPException(
                status_code=403,
                detail="Forbidden: Cannot overwrite a report owned by another user.",
            )
        existing.location = report.location
        existing.severity = report.severity
        existing.statusText = report.statusText or "Active"
        existing.notes = report.notes or ""
        existing.severityLevel = report.severityLevel or "NOT_PASSABLE"
        existing.lat = report.lat or 14.6958
        existing.lon = report.lon or 121.1207
        if reporter and reporter != "anonymous":
            existing.reporterUsername = reporter
        db.commit()
        db.refresh(existing)
        daily_user_reports[user_key] = used_today + 1
        return {
            "success": True,
            "report": report.dict(),
            "remainingToday": max(0, MAX_DAILY_REPORTS - (used_today + 1)),
        }

    db_report = FloodReport(
        id=report_id,
        location=report.location,
        severity=report.severity,
        statusText=report.statusText or "Active",
        notes=report.notes or "",
        timestamp=timestamp,
        severityLevel=report.severityLevel or "NOT_PASSABLE",
        photoUri=report.photoUri,
        lat=report.lat or 14.6958,
        lon=report.lon or 121.1207,
        reporterUsername=reporter,
        reporterName=disp_name,
    )
    db.add(db_report)
    db.commit()
    db.refresh(db_report)

    daily_user_reports[user_key] = used_today + 1
    remaining_today = max(0, MAX_DAILY_REPORTS - (used_today + 1))

    return {"success": True, "report": report.dict(), "remainingToday": remaining_today}


@app.put("/api/reports/{report_id}")
def update_report(
    report_id: str,
    payload: FloodReportUpdate,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    report = db.query(FloodReport).filter(FloodReport.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    auth_user = get_authenticated_username(authorization)
    if not auth_user:
        raise HTTPException(status_code=401, detail="Authentication token required to edit a report.")

    report_owner = (report.reporterUsername or "").strip().lower()
    if report_owner and report_owner != "anonymous" and auth_user.lower() != report_owner:
        raise HTTPException(status_code=403, detail="Forbidden: Only the author who submitted this report can edit it.")

    validate_report_content(payload.location, payload.notes or "")

    report.location = payload.location
    report.severity = payload.severity
    report.notes = payload.notes or ""
    if payload.severity in ("Impassable", "Waist-Deep"):
        report.statusText = "Not Passable"
        report.severityLevel = "NOT_PASSABLE"
    elif payload.severity == "Knee-Deep":
        report.statusText = "Heavy vehicles only"
        report.severityLevel = "HEAVY_VEHICLES_ONLY"
    else:
        report.statusText = "Cleared"
        report.severityLevel = "CLEARED"

    db.commit()
    db.refresh(report)
    return {"success": True, "message": "Report updated"}


@app.delete("/api/reports/{report_id}")
def delete_report(
    report_id: str,
    username: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    report = db.query(FloodReport).filter(FloodReport.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    auth_user = get_authenticated_username(authorization)
    if not auth_user:
        raise HTTPException(status_code=401, detail="Authentication token required to delete a report.")

    report_owner = (report.reporterUsername or "").strip().lower()
    if report_owner and report_owner != "anonymous" and auth_user.lower() != report_owner:
        raise HTTPException(status_code=403, detail="Forbidden: Only the author who submitted this report can delete it.")

    db.delete(report)
    db.commit()
    return {"success": True, "message": "Report deleted"}


# WEATHER API ROUTE
@app.get("/weather/")
def get_weather():
    try:
        response = httpx.get(
            "https://api.open-meteo.com/v1/forecast?latitude=14.6958&longitude=121.1207&current=temperature_2m,precipitation",
            timeout=8.0,
        )
        data = response.json()
        return {
            "temperature": data["current"]["temperature_2m"],
            "precipitation": data["current"]["precipitation"],
        }
    except Exception:
        return {"temperature": 28.0, "precipitation": 0.0}


def get_severity_style(severity_str: str):
    s = (severity_str or "").lower()
    if "impassable" in s:
        return 4, "#8B0000"  # Dark Red
    elif "waist" in s:
        return 3, "#D32F2F"  # Red
    elif "knee" in s:
        return 2, "#FFA000"  # Yellow/Orange
    else:
        return 1, "#388E3C"  # Green (Ankle-Deep)


# SATELLITE & GEOJSON FLOOD MAPPING ROUTES (FLOMPY & Leaflet Compatible)
@app.get("/api/mapping/flood-geojson")
def get_flood_geojson(db: Session = Depends(get_db)):
    """
    Returns FLOMPY-compatible GeoJSON features dynamically generated from active
    flood reports in San Mateo, Rizal within the last 24 hours.
    Nearby reports within 300 meters are clustered into a single flood zone.
    """
    now_ms = int(datetime.now().timestamp() * 1000)
    day_ago = now_ms - (24 * 60 * 60 * 1000)
    reports = db.query(FloodReport).filter(FloodReport.timestamp >= day_ago).order_by(FloodReport.timestamp.asc()).all()
    if not reports:
        return {
            "type": "FeatureCollection",
            "features": [],
        }

    import math

    def haversine_m(lat1, lon1, lat2, lon2):
        R = 6371000
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
        return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    clusters = []
    for r in reports:
        lat = r.lat or 14.6958
        lon = r.lon or 121.1207
        matched = None
        for c in clusters:
            if haversine_m(lat, lon, c["lat"], c["lon"]) <= 300:
                matched = c
                break
        if not matched:
            matched = {
                "lat": lat,
                "lon": lon,
                "location": r.location,
                "reports": [],
            }
            clusters.append(matched)
        matched["reports"].append(r)

    features = []
    for c in clusters:
        rep_list = c["reports"]
        if not rep_list:
            continue

        rep_list.sort(key=lambda x: x.timestamp or 0, reverse=True)
        latest = rep_list[0]
        latest_rank, latest_color = get_severity_style(latest.severity)

        max_report = latest
        max_rank = latest_rank
        max_color = latest_color
        for r in rep_list:
            rk, clr = get_severity_style(r.severity)
            if rk > max_rank:
                max_rank = rk
                max_color = clr
                max_report = r

        has_conflict = max_rank != latest_rank
        active_color = max_color if max_rank >= 3 else latest_color
        count = len(rep_list)
        fill_opacity = min(0.24 + (count - 1) * 0.14, 0.78)
        stroke_weight = min(1.5 + (count - 1) * 1.0, 5.0)

        features.append({
            "type": "Feature",
            "properties": {
                "name": c["location"],
                "severity": latest.severity,
                "highestSeverity": max_report.severity,
                "hasConflict": has_conflict,
                "notes": latest.notes or "",
                "reportCount": count,
                "color": active_color,
                "fillOpacity": round(fill_opacity, 2),
                "strokeWeight": round(stroke_weight, 2),
                "radius": 220,
                "source": "FLOMPY Flood Inundation & Community SAR Mapping",
            },
            "geometry": {
                "type": "Point",
                "coordinates": [c["lon"], c["lat"]],
            },
        })

    return {
        "type": "FeatureCollection",
        "features": features,
    }


# EMERGENCY BROADCASTS ROUTES (For Floating Alert & Emergency SMS Sync)
@app.get("/api/broadcasts")
@app.get("/broadcasts")
def get_active_broadcasts(db: Session = Depends(get_db)):
    now_ms = int(datetime.now().timestamp() * 1000)
    day_ago = now_ms - (24 * 60 * 60 * 1000)

    severe_reports = db.query(FloodReport).filter(
        FloodReport.timestamp >= day_ago,
        (FloodReport.severity.ilike("%impassable%") | FloodReport.severity.ilike("%waist%") | FloodReport.severityLevel.ilike("%not_passable%")),
    ).order_by(FloodReport.timestamp.desc()).all()

    broadcasts = []
    for r in severe_reports:
        broadcasts.append({
            "id": f"bcast_{r.id}",
            "location": r.location,
            "severity": r.severity,
            "notes": r.notes or "Severe flood alert broadcast",
            "reporterName": getattr(r, "reporterName", "") or getattr(r, "reporterUsername", "") or "FloodGuard Alert",
            "timestamp": r.timestamp,
            "statusText": r.statusText or "Active Warning",
            "similarReportCount": 2,
            "lat": r.lat or 14.6958,
            "lon": r.lon or 121.1207,
            "radiusKm": 5.0,
            "smsMessage": f"[FloodGuard Emergency] Flood reported in {r.location}: {r.severity}. Caution advised.",
            "smsProvider": "FloodGuard Municipal Network",
            "smsRecipientsCount": 1,
            "recipientPhones": [],
        })
    return {"broadcasts": broadcasts}


@app.post("/api/broadcasts")
@app.post("/broadcasts")
def create_broadcast(
    payload: dict,
    authorization: Optional[str] = Header(default=None),
):
    auth_user = get_authenticated_username(authorization)
    if not auth_user:
        raise HTTPException(status_code=401, detail="Authentication token required to create a broadcast.")
    return {"success": True, "message": "Broadcast received"}
