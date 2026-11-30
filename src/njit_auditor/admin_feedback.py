"""Private administrator review store and web endpoints. Never used by offline routes."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from njit_auditor.general_feedback_attachments import MAX_ATTACHMENT_BYTES, valid_attachment

router = APIRouter(include_in_schema=False)
_HASHER = PasswordHasher(type=Type.ID)
_COOKIE = "__Host-njit-admin"
_LOGIN_CSRF = "__Host-njit-admin-login-csrf"
_REVIEWER_COOKIE = "njit-reviewer-beta"
_REVIEWER_LOGIN_CSRF = "njit-reviewer-beta-login-csrf"
_SECURE_REVIEWER_COOKIE = "__Host-njit-reviewer"
_SECURE_REVIEWER_LOGIN_CSRF = "__Host-njit-reviewer-login-csrf"
_REVIEWER_USERNAMES = {"soroush", "ester"}
_SESSION_SECONDS = 8 * 3600
CLASSIFICATIONS = {
    "true_positive": "True Positive",
    "false_positive": "False Positive",
    "unclear": "Unclear / Needs Clarification",
    "other": "Other",
}
STATUSES = {"Open", "In Progress", "Resolved"}
_FINDING_MAX_FILES = 3
_FINDING_REQUEST_BYTES = _FINDING_MAX_FILES * MAX_ATTACHMENT_BYTES + 16 * 1024
_FEEDBACK_SELECT = """SELECT f.*, evidence.printed_folio,
    submitter.username AS submitted_by_username,
    editor.username AS last_modified_by_username, resolver.username AS resolved_by_username
    FROM feedback AS f
    LEFT JOIN finding_feedback_page AS evidence ON evidence.feedback_id=f.id
    LEFT JOIN admins AS submitter ON submitter.id=f.submitted_by_admin_id
    LEFT JOIN admins AS editor ON editor.id=f.last_modified_by_admin_id
    LEFT JOIN admins AS resolver ON resolver.id=f.resolved_by_admin_id"""


def normalize_username(value: str) -> str:
    """Store and look up ASCII usernames in one canonical lowercase form."""
    candidate = value.strip()
    if not candidate.isascii() or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{2,31}", candidate):
        raise ValueError(
            "Username must be 3–32 ASCII letters, digits, dots, dashes, or underscores."
        )
    return candidate.lower()


def _secret_key() -> bytes | None:
    raw = os.getenv("NJIT_AUDITOR_ADMIN_SESSION_KEY", "")
    try:
        key = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        return None
    return key if len(key) >= 32 else None


def _required_key() -> bytes:
    key = _secret_key()
    if key is None:
        raise RuntimeError("Administrator session key is unavailable")
    return key


def _verified_https(request: Request) -> bool:
    return (
        not getattr(request.app.state, "offline_mode", False)
        and os.getenv("NJIT_AUDITOR_ADMIN_HTTPS_VERIFIED") == "1"
        and request.url.scheme == "https"
        and _secret_key() is not None
        and bool(os.getenv("NJIT_AUDITOR_ADMIN_DB_PATH", "").strip())
    )


def _enabled(request: Request) -> bool:
    if workspace_configured():
        return workspace_feature_enabled(request, WorkspaceFeature.ADMIN_MANAGEMENT)
    return _verified_https(request) and os.getenv("NJIT_AUDITOR_ADMIN_ENABLED") == "1"


def _db_path() -> Path:
    from njit_auditor import web_app

    raw = os.environ["NJIT_AUDITOR_ADMIN_DB_PATH"]
    path = Path(raw)
    if not path.is_absolute() or path.suffix != ".sqlite3":
        raise ValueError("Administrator database needs an absolute .sqlite3 path")
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Administrator database path may not be a symlink")
    requested_path = path
    path = path.resolve()
    repo = Path(__file__).resolve().parents[2]
    runtime = web_app.RUNTIME_DIR.resolve()
    if path.is_relative_to(repo) or path.is_relative_to(runtime):
        raise ValueError("Administrator database must be outside the repository and audit runtime")
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise ValueError("Administrator database parent must be an existing real directory")
    if os.name == "nt":
        if os.getenv("NJIT_AUDITOR_REVIEWER_WINDOWS_STORAGE") != "1":
            raise ValueError("Windows reviewer storage is disabled")
        if path != requested_path or ".." in requested_path.parts or ":" in requested_path.name:
            raise ValueError("Reviewer storage requires a canonical file path")
        try:
            from njit_auditor.windows_reviewer_storage import validate_storage
        except ImportError as exc:
            raise ValueError(
                "Windows reviewer storage requires the reviewer-windows extra"
            ) from exc
        validate_storage(requested_path)
    elif path.parent.stat().st_mode & 0o077:
        raise ValueError("Administrator database parent must be owner-only (0700)")
    return path


def _connect() -> sqlite3.Connection:
    path = _db_path()
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if os.name != "nt":
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    if os.name == "nt":
        from njit_auditor.windows_reviewer_storage import connect_private

        db = connect_private(path)
    else:
        db = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        if os.name == "nt":
            db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            schema = """
                CREATE TABLE feedback (
                    id TEXT PRIMARY KEY, audit_ref TEXT NOT NULL,
                    finding_ref TEXT NOT NULL, rule_id TEXT NOT NULL,
                    issue_type TEXT NOT NULL, pdf_page INTEGER,
                    original_confidence TEXT NOT NULL,
                    classification TEXT NOT NULL CHECK(classification IN
                        ('true_positive','false_positive','unclear','other')),
                    comment TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'Open' CHECK(status IN
                        ('Open','In Progress','Resolved')),
                    context TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, resolved_at TEXT
                );
                CREATE INDEX feedback_filter_idx ON feedback(
                    rule_id, classification, status, created_at);
                CREATE INDEX feedback_audit_idx ON feedback(audit_ref, finding_ref, created_at);
                CREATE TABLE sessions (
                    token_hash TEXT PRIMARY KEY, expires_at INTEGER NOT NULL
                );
                CREATE TABLE login_attempts (
                    bucket TEXT PRIMARY KEY, count INTEGER NOT NULL, reset_at INTEGER NOT NULL
                );
            """
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            version = 3
        elif version in (1, 2):
            if version == 1:
                # Preserve every existing review while removing the one-review-per-finding limit.
                db.execute("""CREATE TABLE feedback_v2 (
                id TEXT PRIMARY KEY, audit_ref TEXT NOT NULL,
                finding_ref TEXT NOT NULL, rule_id TEXT NOT NULL,
                issue_type TEXT NOT NULL, pdf_page INTEGER,
                original_confidence TEXT NOT NULL,
                classification TEXT NOT NULL CHECK(classification IN
                    ('true_positive','false_positive','unclear','other')),
                comment TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Open' CHECK(status IN
                    ('Open','In Progress','Resolved')),
                context TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, resolved_at TEXT
            )""")
                db.execute("INSERT INTO feedback_v2 SELECT * FROM feedback")
                db.execute("DROP TABLE feedback")
                db.execute("ALTER TABLE feedback_v2 RENAME TO feedback")
                db.execute("""CREATE INDEX feedback_filter_idx ON feedback(
                rule_id, classification, status, created_at)""")
                db.execute("""CREATE INDEX feedback_audit_idx ON feedback(
                audit_ref, finding_ref, created_at)""")
            # Old schema stored plaintext CSRF tokens. Revoke these sessions on upgrade.
            db.execute("DROP TABLE sessions")
            db.execute("""CREATE TABLE sessions (
                token_hash TEXT PRIMARY KEY, expires_at INTEGER NOT NULL
            )""")
            version = 3
        if version == 3:
            db.execute("""CREATE TABLE admins (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                active INTEGER NOT NULL CHECK(active IN (0,1)),
                created_at TEXT NOT NULL,
                display_name TEXT
            )""")
            for column in (
                "submitted_by_admin_id", "last_modified_by_admin_id", "resolved_by_admin_id"
            ):
                db.execute(f"ALTER TABLE feedback ADD COLUMN {column} TEXT REFERENCES admins(id)")
            # Shared-password sessions carry no individual identity and cannot survive migration.
            db.execute("DROP TABLE sessions")
            db.execute("""CREATE TABLE sessions (
                token_hash TEXT PRIMARY KEY,
                admin_id TEXT NOT NULL REFERENCES admins(id),
                expires_at INTEGER NOT NULL
            )""")
            db.execute("CREATE INDEX sessions_admin_idx ON sessions(admin_id)")
            db.execute("""CREATE TABLE feedback_deletions (
                feedback_id TEXT PRIMARY KEY,
                audit_ref TEXT NOT NULL,
                finding_ref TEXT NOT NULL,
                deleted_by_admin_id TEXT NOT NULL REFERENCES admins(id),
                deleted_at TEXT NOT NULL
            )""")
            version = 4
        if version == 4:
            db.execute("ALTER TABLE admins ADD COLUMN role TEXT NOT NULL DEFAULT 'admin' "
                       "CHECK(role IN ('admin','reviewer'))")
            db.execute("PRAGMA user_version=5")
        elif version != 5:
            raise RuntimeError("Unsupported administrator database schema")
        db.execute("""CREATE TABLE IF NOT EXISTS general_feedback (
            id TEXT PRIMARY KEY,
            submitted_by_admin_id TEXT NOT NULL REFERENCES admins(id),
            comment TEXT NOT NULL,
            attachment_name TEXT,
            attachment_data BLOB,
            created_at TEXT NOT NULL,
            CHECK(comment <> '' OR attachment_data IS NOT NULL)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS general_feedback_created_idx "
                   "ON general_feedback(created_at)")
        # Additive version-5 tables keep old binaries and backups readable.
        db.execute("""CREATE TABLE IF NOT EXISTS finding_feedback_page (
            feedback_id TEXT PRIMARY KEY REFERENCES feedback(id) ON DELETE CASCADE,
            printed_folio TEXT NOT NULL
        )""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS finding_feedback_attachments (
            id TEXT PRIMARY KEY,
            feedback_id TEXT NOT NULL REFERENCES feedback(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK(position BETWEEN 1 AND {_FINDING_MAX_FILES}),
            name TEXT NOT NULL,
            content BLOB NOT NULL CHECK(length(content) BETWEEN 1 AND {MAX_ATTACHMENT_BYTES}),
            UNIQUE(feedback_id, position)
        )""")
        db.commit()
    except Exception:
        db.rollback()
        db.close()
        raise
    return db


@contextmanager
def _connection() -> Iterator[sqlite3.Connection]:
    db = _connect()
    try:
        with db:
            yield db
    finally:
        db.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _token_hash(token: str) -> str:
    return hmac.new(_required_key(), b"session:" + token.encode(), hashlib.sha256).hexdigest()


def _session_csrf(token: str) -> str:
    return hmac.new(_required_key(), b"csrf:" + token.encode(), hashlib.sha256).hexdigest()


def _reviewer_enabled(request: Request) -> bool:
    if workspace_configured():
        return workspace_enabled(request)
    return (
        not getattr(request.app.state, "offline_mode", False)
        and os.getenv("NJIT_AUDITOR_REVIEWER_HTTP_BETA_ENABLED") == "1"
        and request.url.scheme == "http"
        and _secret_key() is not None
        and bool(os.getenv("NJIT_AUDITOR_ADMIN_DB_PATH", "").strip())
    )


def workspace_configured() -> bool:
    return os.getenv("NJIT_AUDITOR_REVIEWER_WORKSPACE_ENABLED") == "1"


class WorkspaceFeature(str, Enum):
    FEEDBACK_HISTORY = "FEEDBACK_HISTORY"
    RESPONSES = "RESPONSES"
    AUDIT_HISTORY = "AUDIT_HISTORY"
    DOCUMENT_STORAGE = "DOCUMENT_STORAGE"
    ATTACHMENT_STORAGE = "ATTACHMENT_STORAGE"
    ADMIN_MANAGEMENT = "ADMIN_MANAGEMENT"
    HISTORICAL_MIGRATION = "HISTORICAL_MIGRATION"


def workspace_feature_configured(feature: WorkspaceFeature) -> bool:
    return os.getenv(f"NJIT_AUDITOR_WORKSPACE_{feature.value}") == "1"


def workspace_feature_enabled(request: Request, feature: WorkspaceFeature) -> bool:
    if not (os.name == "posix" and workspace_configured() and _verified_https(request)):
        return False
    if not workspace_feature_configured(feature):
        return False
    if feature is WorkspaceFeature.DOCUMENT_STORAGE:
        return workspace_feature_configured(WorkspaceFeature.AUDIT_HISTORY)
    if feature is WorkspaceFeature.ADMIN_MANAGEMENT:
        return os.getenv("NJIT_AUDITOR_ADMIN_ENABLED") == "1"
    return feature is not WorkspaceFeature.HISTORICAL_MIGRATION


def workspace_enabled(request: Request) -> bool:
    """Whether account-scoped reviewer routes may use the HTTPS session."""
    return any(workspace_feature_enabled(request, feature) for feature in (
        WorkspaceFeature.FEEDBACK_HISTORY, WorkspaceFeature.AUDIT_HISTORY,
    ))


def feedback_attachments_allowed(request: Request) -> bool:
    return not workspace_configured() or workspace_feature_enabled(
        request, WorkspaceFeature.ATTACHMENT_STORAGE,
    )


def _multipart(request: Request) -> bool:
    return request.headers.get("content-type", "").split(";", 1)[0] == "multipart/form-data"


def _reviewer_cookie(request: Request, *, login: bool = False) -> str:
    if workspace_enabled(request):
        return _SECURE_REVIEWER_LOGIN_CSRF if login else _SECURE_REVIEWER_COOKIE
    return _REVIEWER_LOGIN_CSRF if login else _REVIEWER_COOKIE


def _reviewer_session_key(request: Request, token: str) -> str:
    # Invalidate HTTP credentials at the HTTPS boundary even if a cookie is renamed.
    return _token_hash("https-reviewer:" + token if workspace_enabled(request) else token)


def _session_for(request: Request, cookie: str, role: str) -> dict[str, Any] | None:
    if role == "admin" and not _enabled(request):
        return None
    if role == "reviewer" and not _reviewer_enabled(request):
        return None
    token = request.cookies.get(cookie, "")
    if not token or len(token) > 128:
        return None
    try:
        with _connection() as db:
            row = db.execute(
                """SELECT s.expires_at, a.id AS admin_id, a.username, a.display_name
                FROM sessions AS s JOIN admins AS a ON a.id=s.admin_id
                WHERE s.token_hash=? AND a.active=1 AND a.role=?""",
                ((_reviewer_session_key(request, token) if role == "reviewer"
                  else _token_hash(token)), role),
            ).fetchone()
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None
    if row is None or row["expires_at"] <= int(time.time()):
        return None
    return {**dict(row), "csrf_token": _session_csrf(token)}


def session(request: Request) -> dict[str, Any] | None:
    return _session_for(request, _COOKIE, "admin")


def reviewer_session(request: Request) -> dict[str, Any] | None:
    return _session_for(request, _reviewer_cookie(request), "reviewer")


def _origin_ok(request: Request, *, reviewer: bool = False) -> bool:
    expected = f"{'http' if reviewer and not workspace_enabled(request) else 'https'}://" \
               f"{request.url.netloc}"
    return request.headers.get("origin") == expected


async def _form(request: Request, *, limit: int = 12000) -> dict[str, str]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    if content_type != "application/x-www-form-urlencoded":
        raise ValueError("Unsupported form type")
    if int(request.headers.get("content-length", "0") or "0") > limit:
        raise ValueError("Form too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise ValueError("Form too large")
    try:
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError as exc:
        raise ValueError("Invalid form encoding") from exc
    if any(len(values) != 1 for values in parsed.values()):
        raise ValueError("Duplicate form field")
    return {key: values[0] for key, values in parsed.items()}


def _csrf_ok(request: Request, submitted: str, authenticated: dict[str, Any] | None,
             *, reviewer: bool = False) -> bool:
    if not _origin_ok(request, reviewer=reviewer):
        return False
    expected = (
        authenticated["csrf_token"] if authenticated else request.cookies.get(
            _reviewer_cookie(request, login=True) if reviewer else _LOGIN_CSRF, "")
    )
    return (bool(expected) and str(expected).isascii() and isinstance(submitted, str)
            and submitted.isascii() and hmac.compare_digest(str(expected), submitted))


def _deny(request: Request, status: int = 403, message: str = "Administrator access unavailable.",
          login_csrf: str = "") -> HTMLResponse:
    from njit_auditor import web_app

    response = web_app._render(
        request, "admin_login.html", {"error": message, "login_csrf": login_csrf}, status
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _require(request: Request) -> dict[str, Any] | None:
    return session(request)


def _authorization_current(db: sqlite3.Connection, request: Request, admin_id: str,
                           *, reviewer: bool = False) -> bool:
    """Recheck revocation under the same write lock used for the feedback change."""
    token = request.cookies.get(_reviewer_cookie(request) if reviewer else _COOKIE, "")
    if not token:
        return False
    row = db.execute(
        """SELECT 1 FROM sessions AS s JOIN admins AS a ON a.id=s.admin_id
        WHERE s.token_hash=? AND s.admin_id=? AND s.expires_at>? AND a.active=1 AND a.role=?""",
        ((_reviewer_session_key(request, token) if reviewer else _token_hash(token)),
         admin_id, int(time.time()), "reviewer" if reviewer else "admin"),
    ).fetchone()
    return row is not None


def _rate_bucket(request: Request) -> str:
    # Never persist raw client IPs; the configured key is outside this database.
    key = _required_key()
    ip = request.client.host if request.client else "unknown"
    return hmac.new(key, ip.encode(), hashlib.sha256).hexdigest()


def _rate_limited(db: sqlite3.Connection, bucket: str, now: int) -> bool:
    for key, limit in ((bucket, 5), ("global", 30)):
        row = db.execute(
            "SELECT count, reset_at FROM login_attempts WHERE bucket=?", (key,)
        ).fetchone()
        if row and row["reset_at"] > now and row["count"] >= limit:
            return True
    return False


def _record_failure(db: sqlite3.Connection, bucket: str, now: int) -> None:
    for key in (bucket, "global"):
        db.execute("""INSERT INTO login_attempts(bucket,count,reset_at) VALUES (?,1,?)
            ON CONFLICT(bucket) DO UPDATE SET
            count=CASE WHEN reset_at<=? THEN 1 ELSE count+1 END,
            reset_at=CASE WHEN reset_at<=? THEN excluded.reset_at ELSE reset_at END""",
            (key, now + 900, now, now))


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return _HASHER.hash(secrets.token_urlsafe(32))


@router.get("/admin/login", response_class=HTMLResponse)
async def login_page(request: Request) -> Response:
    from njit_auditor import web_app

    if not _enabled(request):
        return _deny(request, 503)
    if session(request):
        return RedirectResponse("/admin/feedback", status_code=303)
    csrf = secrets.token_urlsafe(32)
    response = web_app._render(request, "admin_login.html", {"login_csrf": csrf})
    response.set_cookie(_LOGIN_CSRF, csrf, secure=True, httponly=True, samesite="strict", path="/")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/admin/login")
async def login(request: Request) -> Response:
    if not _enabled(request):
        return _deny(request, 503)
    try:
        form = await _form(request)
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        csrf = str(form.get("csrf_token", ""))
    except (ValueError, TypeError):
        return _deny(request)
    if not _csrf_ok(request, csrf, None):
        return _deny(request)
    try:
        canonical = normalize_username(username)
    except ValueError:
        canonical = ""
    now = int(time.time())
    bucket = _rate_bucket(request)
    denial_status = 0
    token = ""
    with _connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
        db.execute("DELETE FROM login_attempts WHERE reset_at<=?", (now,))
        if _rate_limited(db, bucket, now):
            denial_status = 429
        else:
            account = db.execute(
                "SELECT id,password_hash,active FROM admins WHERE username=? AND role='admin'",
                (canonical,)
            ).fetchone()
            usable = bool(account and account["active"] and
                          str(account["password_hash"]).startswith("$argon2id$"))
            candidate_hash = str(account["password_hash"]) if usable else _dummy_hash()
            try:
                valid = bool(_HASHER.verify(candidate_hash, password)) and usable
            except (VerificationError, InvalidHashError):
                valid = False
            if not valid:
                _record_failure(db, bucket, now)
                denial_status = 401
            else:
                db.execute("DELETE FROM login_attempts WHERE bucket=?", (bucket,))
                token = secrets.token_urlsafe(32)
                db.execute("INSERT INTO sessions VALUES (?,?,?)", (
                    _token_hash(token), account["id"], now + _SESSION_SECONDS
                ))
    if denial_status:
        message = ("Too many login attempts. Try again later." if denial_status == 429
                   else "Invalid username or password.")
        return _deny(request, denial_status, message, csrf)
    response = RedirectResponse("/admin/feedback", status_code=303)
    response.set_cookie(_COOKIE, token, secure=True, httponly=True, samesite="strict",
                        path="/", max_age=_SESSION_SECONDS)
    response.delete_cookie(_LOGIN_CSRF, path="/", secure=True, httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/admin/logout")
async def logout(request: Request) -> Response:
    auth = _require(request)
    if auth is None:
        return _deny(request)
    try:
        form = await _form(request)
    except (ValueError, TypeError):
        return _deny(request, 400)
    if not _csrf_ok(request, str(form.get("csrf_token", "")), auth):
        return _deny(request)
    with _connection() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (
            _token_hash(request.cookies.get(_COOKIE, "")),))
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return response


def _reviewer_next(request: Request, value: str) -> str:
    if re.fullmatch(r"/audits/[A-Za-z0-9_-]{1,100}", value):
        return value
    return "/reviewer/workspace" if workspace_enabled(request) else "/"


def _reviewer_deny(request: Request, status: int = 403,
                   message: str = "Reviewer access unavailable.",
                   login_csrf: str = "", next_url: str = "/") -> HTMLResponse:
    from njit_auditor import web_app

    response = web_app._render(request, "reviewer_login.html", {
        "error": message, "login_csrf": login_csrf, "next_url": next_url,
    }, status)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/reviewer/login", response_class=HTMLResponse)
async def reviewer_login_page(request: Request) -> Response:
    from njit_auditor import web_app

    if not _reviewer_enabled(request):
        return _reviewer_deny(request, 503)
    next_url = _reviewer_next(request, request.query_params.get("next", ""))
    if reviewer_session(request):
        return RedirectResponse(next_url, status_code=303)
    csrf = secrets.token_urlsafe(32)
    response = web_app._render(request, "reviewer_login.html", {
        "login_csrf": csrf, "next_url": next_url,
    })
    response.set_cookie(_reviewer_cookie(request, login=True), csrf,
                        secure=workspace_enabled(request), httponly=True,
                        samesite="strict", path="/")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/reviewer/login")
async def reviewer_login(request: Request) -> Response:
    if not _reviewer_enabled(request):
        return _reviewer_deny(request, 503)
    try:
        form = await _form(request)
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        csrf = str(form.get("csrf_token", ""))
        next_url = _reviewer_next(request, str(form.get("next", "")))
    except (ValueError, TypeError):
        return _reviewer_deny(request)
    if not _csrf_ok(request, csrf, None, reviewer=True):
        return _reviewer_deny(request)
    try:
        canonical = normalize_username(username)
    except ValueError:
        canonical = ""
    now = int(time.time())
    bucket = _rate_bucket(request)
    denial_status = 0
    token = ""
    with _connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
        db.execute("DELETE FROM login_attempts WHERE reset_at<=?", (now,))
        if _rate_limited(db, bucket, now):
            denial_status = 429
        else:
            account = db.execute(
                "SELECT id,password_hash,active FROM admins WHERE username=? AND role='reviewer'",
                (canonical if workspace_enabled(request) or canonical in _REVIEWER_USERNAMES
                 else "",),
            ).fetchone()
            usable = bool(account and account["active"] and
                          str(account["password_hash"]).startswith("$argon2id$"))
            candidate_hash = str(account["password_hash"]) if usable else _dummy_hash()
            try:
                valid = bool(_HASHER.verify(candidate_hash, password)) and usable
            except (VerificationError, InvalidHashError):
                valid = False
            if not valid:
                _record_failure(db, bucket, now)
                denial_status = 401
            else:
                db.execute("DELETE FROM login_attempts WHERE bucket=?", (bucket,))
                token = secrets.token_urlsafe(32)
                db.execute("INSERT INTO sessions VALUES (?,?,?)", (
                    _reviewer_session_key(request, token), account["id"], now + _SESSION_SECONDS
                ))
    if denial_status:
        message = ("Too many login attempts. Try again later." if denial_status == 429
                   else "Invalid username or password.")
        return _reviewer_deny(request, denial_status, message, csrf, next_url)
    response = RedirectResponse(next_url, status_code=303)
    response.set_cookie(_reviewer_cookie(request), token, secure=workspace_enabled(request),
                        httponly=True,
                        samesite="strict", path="/", max_age=_SESSION_SECONDS)
    response.delete_cookie(_reviewer_cookie(request, login=True), path="/",
                           secure=workspace_enabled(request),
                           httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/reviewer/logout")
async def reviewer_logout(request: Request) -> Response:
    auth = reviewer_session(request)
    if auth is None:
        return _reviewer_deny(request)
    try:
        form = await _form(request)
    except (ValueError, TypeError):
        return _reviewer_deny(request, 400)
    if not _csrf_ok(request, str(form.get("csrf_token", "")), auth, reviewer=True):
        return _reviewer_deny(request)
    with _connection() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (
            _reviewer_session_key(request, request.cookies.get(_reviewer_cookie(request), "")),))
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(_reviewer_cookie(request), path="/", secure=workspace_enabled(request),
                           httponly=True, samesite="strict")
    return response


def _feedback_with_attachments(
    db: sqlite3.Connection, sql: str, params: list[str | int],
) -> list[dict[str, Any]]:
    records = [dict(row) for row in db.execute(sql, params)]
    if not records:
        return records
    by_id = {record["id"]: record for record in records}
    for record in records:
        record["attachments"] = []
    ids = list(by_id)
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        placeholders = ",".join("?" for _ in batch)
        for row in db.execute(
            "SELECT id, feedback_id, name, length(content) AS size "
            f"FROM finding_feedback_attachments WHERE feedback_id IN ({placeholders}) "
            "ORDER BY position", batch,
        ):
            by_id[row["feedback_id"]]["attachments"].append(dict(row))
    return records


def list_feedback(
    *, page: int = 1, owner_id: str | None = None, **filters: str,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[str] = []
    if owner_id is not None:
        clauses.append("f.submitted_by_admin_id=?")
        params.append(owner_id)
    for field in ("rule_id", "classification", "status"):
        if filters.get(field):
            clauses.append(f"f.{field}=?")
            params.append(filters[field])
    if filters.get("from_date"):
        clauses.append("f.created_at>=?")
        params.append(filters["from_date"])
    if filters.get("to_date"):
        clauses.append("f.created_at<?")
        params.append(filters["to_date"] + "T23:59:59.999999+00:00")
    sql = _FEEDBACK_SELECT + (" WHERE " + " AND ".join(clauses) if clauses else "")
    with _connection() as db:
        return _feedback_with_attachments(
            db, sql + " ORDER BY f.created_at DESC, f.id DESC LIMIT 100 OFFSET ?",
            [*params, (page - 1) * 100],
        )


def list_feedback_for_audit(audit_ref: str, *, owner_id: str | None = None) -> list[dict[str, Any]]:
    params: list[str | int] = [audit_ref]
    sql = _FEEDBACK_SELECT + " WHERE f.audit_ref=?"
    if owner_id is not None:
        sql += " AND f.submitted_by_admin_id=?"
        params.append(owner_id)
    with _connection() as db:
        return _feedback_with_attachments(
            db, sql + " ORDER BY f.created_at DESC, f.id DESC", params,
        )


@router.get("/admin/feedback", response_class=HTMLResponse)
@router.get("/reviewer/finding-feedback", response_class=HTMLResponse)
async def dashboard(request: Request) -> Response:
    from njit_auditor import web_app

    reviewer_view = request.url.path == "/reviewer/finding-feedback"
    auth = reviewer_session(request) if reviewer_view else _require(request)
    if auth is None:
        return _general_deny(request, reviewer=reviewer_view)
    if workspace_configured():
        if reviewer_view and not workspace_feature_enabled(
            request, WorkspaceFeature.FEEDBACK_HISTORY,
        ):
            return _general_deny(request, 404, reviewer=True)
        location = ("/reviewer/workspace/feedback?type=finding" if reviewer_view
                    else "/admin/feedback-progress")
        return RedirectResponse(location, status_code=303, headers={"Cache-Control": "no-store"})
    filters = {key: request.query_params.get(key, "") for key in
               ("rule_id", "classification", "status", "from_date", "to_date")}
    if (filters["classification"] not in (*CLASSIFICATIONS, "")
            or filters["status"] not in (*STATUSES, "")):
        return _general_deny(request, 400, reviewer=reviewer_view)
    if any(len(value) > 100 for value in filters.values()):
        return _general_deny(request, 400, reviewer=reviewer_view)
    try:
        page = int(request.query_params.get("page", "1"))
    except ValueError:
        return _general_deny(request, 400, reviewer=reviewer_view)
    if not 1 <= page <= 100000:
        return _general_deny(request, 400, reviewer=reviewer_view)
    records = list_feedback(page=page, owner_id=auth["admin_id"] if reviewer_view else None,
                            **filters)
    page_filters = {key: value for key, value in filters.items() if value}
    def page_url(target: int) -> str:
        return request.url.path + urlencode({**page_filters, "page": target})

    response = web_app._render(request, "admin_feedback.html", {
        "feedback": records, "filters": filters, "page": page,
        "reviewer_view": reviewer_view, "dashboard_url": request.url.path,
        "previous_url": page_url(page - 1) if page > 1 else "",
        "next_url": page_url(page + 1) if len(records) == 100 else "",
        "classifications": CLASSIFICATIONS, "statuses": sorted(STATUSES),
        "notice": request.query_params.get("notice", "")[:100],
    })
    response.headers["Cache-Control"] = "no-store"
    return response



_GENERAL_ATTACHMENT_BYTES = MAX_ATTACHMENT_BYTES
_GENERAL_REQUEST_BYTES = _GENERAL_ATTACHMENT_BYTES + 16 * 1024
_valid_general_attachment = valid_attachment


def _general_auth(request: Request) -> tuple[dict[str, Any] | None, bool]:
    legacy = not workspace_configured()
    reviewer_allowed = legacy or workspace_feature_enabled(
        request, WorkspaceFeature.FEEDBACK_HISTORY,
    )
    if not legacy and reviewer_allowed and request.url.path.startswith("/reviewer/"):
        reviewer = reviewer_session(request)
        if reviewer is not None:
            return reviewer, True
    admin = session(request)
    if admin is not None:
        return admin, False
    return (reviewer_session(request) if reviewer_allowed else None), True


def _general_deny(request: Request, status: int = 403, message: str = "Access unavailable.",
                  *, reviewer: bool = True) -> HTMLResponse:
    if reviewer:
        return _reviewer_deny(request, status, message)
    return _deny(request, status, message)


@router.get("/reviewer/general-feedback", response_class=HTMLResponse)
async def general_feedback_page(request: Request) -> Response:
    from njit_auditor import web_app

    auth, is_reviewer = _general_auth(request)
    if auth is None:
        return _general_deny(request)
    try:
        values = []
        for key, default in (("page", "1"), ("page_size", "100")):
            supplied = request.query_params.getlist(key)
            value = supplied[0] if supplied else default
            if len(supplied) > 1 or not re.fullmatch(r"[1-9][0-9]{0,17}", value):
                raise ValueError("Invalid pagination")
            values.append(int(value))
        page, page_size = values
        if page_size > 100:
            raise ValueError("Invalid page size")
    except ValueError:
        return _general_deny(request, 400, "Invalid feedback page.", reviewer=is_reviewer)
    with _connection() as db:
        attachment_name = "g.attachment_name" if feedback_attachments_allowed(request) else "NULL"
        query = f"""SELECT g.id, g.comment, {attachment_name} AS attachment_name, g.created_at,
            a.username AS submitted_by FROM general_feedback g
            JOIN admins a ON a.id=g.submitted_by_admin_id"""
        where = " WHERE g.submitted_by_admin_id=?" if is_reviewer else ""
        params = (auth["admin_id"],) if is_reviewer else ()
        total = db.execute("SELECT count(*) FROM general_feedback g" + where, params).fetchone()[0]
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages:
            return _general_deny(request, 400, "Invalid feedback page.", reviewer=is_reviewer)
        rows = db.execute(query + where + " ORDER BY g.created_at DESC, g.id DESC LIMIT ? OFFSET ?",
                          (*params, page_size, (page - 1) * page_size)).fetchall()
    def page_url(number: int) -> str:
        return "/reviewer/general-feedback?" + urlencode({"page": number, "page_size": page_size})

    response = web_app._render(request, "general_feedback.html", {
        "items": [dict(row) for row in rows],
        "general_csrf_token": auth["csrf_token"],
        "general_reviewer": is_reviewer,
        "notice": request.query_params.get("notice") == "saved",
        "max_attachment_mb": _GENERAL_ATTACHMENT_BYTES // (1024 * 1024),
        "page": page, "total_pages": total_pages,
        "previous_url": page_url(page - 1) if page > 1 else "",
        "next_url": page_url(page + 1) if page < total_pages else "",
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/reviewer/general-feedback")
async def save_general_feedback(request: Request) -> Response:
    auth, is_reviewer = _general_auth(request)
    if auth is None:
        return _general_deny(request)
    if not _origin_ok(request, reviewer=is_reviewer):
        return _general_deny(request)
    allow_attachments = feedback_attachments_allowed(request)
    if _multipart(request) and not allow_attachments:
        return _general_deny(request, 404, "Attachments unavailable.", reviewer=is_reviewer)
    if not _multipart(request) and allow_attachments:
        return _general_deny(request, 400, "Use the feedback form.", reviewer=is_reviewer)
    try:
        declared = int(request.headers.get("content-length", "0") or "0")
    except ValueError:
        return _general_deny(request, 400, "Invalid request.", reviewer=is_reviewer)
    if declared > _GENERAL_REQUEST_BYTES:
        return _general_deny(request, 413, "Attachment is too large.", reviewer=is_reviewer)

    async def limited_stream() -> AsyncGenerator[bytes, None]:
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > _GENERAL_REQUEST_BYTES:
                raise ValueError("Request too large")
            yield chunk

    attachment: UploadFile | None = None
    form: FormData | None = None
    try:
        if workspace_configured():
            form = await _finding_form(request, max_bytes=_GENERAL_REQUEST_BYTES,
                                       max_files=1, memory_only=True)
        else:
            form = await MultiPartParser(request.headers, limited_stream(),
                                         max_files=1, max_fields=3,
                                         max_part_size=12000).parse()
        fields = form.multi_items()
        if len(fields) != len({name for name, _ in fields}):
            raise ValueError("Duplicate form field")
        if set(form.keys()) - {"csrf_token", "comment", "attachment", "retain_attachments"}:
            raise ValueError("Unexpected form field")
        csrf = form.get("csrf_token")
        comment = form.get("comment", "")
        candidate = form.get("attachment")
        if not isinstance(csrf, str) or not isinstance(comment, str):
            raise ValueError("Invalid form field")
        if candidate is not None and candidate != "" and not isinstance(candidate, UploadFile):
            raise ValueError("Invalid attachment")
        attachment = candidate if isinstance(candidate, UploadFile) else None
        if not _csrf_ok(request, csrf, auth, reviewer=is_reviewer):
            return _general_deny(request)
        comment = comment.strip()
        if len(comment) > 4000:
            raise ValueError("Comment too long")
        filename: str | None = None
        content: bytes | None = None
        if attachment is not None and attachment.filename:
            if workspace_enabled(request) and form.get("retain_attachments") != "yes":
                return _general_deny(request, 400, "Authorize retention of the selected file.",
                                     reviewer=is_reviewer)
            filename = attachment.filename
            if (len(filename) > 120 or "\x00" in filename
                    or filename != Path(filename).name
                    or "\\" in filename):
                raise ValueError("Invalid attachment name")
            content = await attachment.read(_GENERAL_ATTACHMENT_BYTES + 1)
            if len(content) > _GENERAL_ATTACHMENT_BYTES:
                return _general_deny(request, 413, "Attachment is too large.",
                                     reviewer=is_reviewer)
            if not await run_in_threadpool(_valid_general_attachment, filename, content):
                raise ValueError("Unsupported attachment")
        if not comment and content is None:
            raise ValueError("Write a comment or attach a file")
        with _connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _authorization_current(db, request, auth["admin_id"],
                                          reviewer=is_reviewer):
                return _general_deny(request)
            db.execute("""INSERT INTO general_feedback
                (id,submitted_by_admin_id,comment,attachment_name,attachment_data,created_at)
                VALUES (?,?,?,?,?,?)""",
                (secrets.token_urlsafe(16), auth["admin_id"], comment,
                 filename, content, _now()))
    except (sqlite3.Error, OSError):
        return _general_deny(request, 503, "Your feedback was not saved. Please try again.",
                             reviewer=is_reviewer)
    except (ValueError, TypeError, MultiPartException, UnicodeDecodeError):
        return _general_deny(request, 400, "Invalid feedback or attachment.",
                             reviewer=is_reviewer)
    finally:
        if form is not None:
            await form.close()
    return RedirectResponse("/reviewer/general-feedback?notice=saved", status_code=303)


@router.get("/reviewer/general-feedback/{feedback_id}/attachment")
async def download_general_attachment(request: Request, feedback_id: str) -> Response:
    if not feedback_attachments_allowed(request):
        return _general_deny(request, 404, "Attachment unavailable.")
    auth, is_reviewer = _general_auth(request)
    if auth is None:
        return _general_deny(request)
    with _connection() as db:
        row = db.execute("""SELECT submitted_by_admin_id,attachment_name,attachment_data
            FROM general_feedback WHERE id=?""", (feedback_id,)).fetchone()
    if row is None or row["attachment_data"] is None or (
            is_reviewer and row["submitted_by_admin_id"] != auth["admin_id"]):
        return _general_deny(request, 404, "Attachment unavailable.",
                             reviewer=is_reviewer)
    return _private_attachment(row["attachment_name"], bytes(row["attachment_data"]))


def _private_attachment(filename: str | None, content: bytes) -> Response:
    encoded = quote(filename or "attachment", safe="")
    return Response(content, media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    })


@router.get("/feedback/{feedback_id}/attachments/{attachment_id}")
async def download_finding_attachment(
    request: Request, feedback_id: str, attachment_id: str,
) -> Response:
    if not feedback_attachments_allowed(request):
        return _general_deny(request, 404, "Attachment unavailable.")
    auth, is_reviewer = _general_auth(request)
    if auth is None:
        return _general_deny(request)
    with _connection() as db:
        db.execute("BEGIN")
        if not _authorization_current(db, request, auth["admin_id"], reviewer=is_reviewer):
            return _general_deny(request, reviewer=is_reviewer)
        query = """SELECT a.name, a.content FROM finding_feedback_attachments a
                   JOIN feedback f ON f.id=a.feedback_id WHERE f.id=? AND a.id=?"""
        params = [feedback_id, attachment_id]
        if is_reviewer:
            query += " AND f.submitted_by_admin_id=?"
            params.append(auth["admin_id"])
        row = db.execute(query, params).fetchone()
    if row is None:
        return _general_deny(request, 404, "Attachment unavailable.", reviewer=is_reviewer)
    return _private_attachment(row["name"], bytes(row["content"]))


class _FindingMultipart(MultiPartParser):
    finished = False

    def on_end(self) -> None:
        self.finished = True
        super().on_end()


class _FindingInputError(MultiPartException):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


async def _finding_form(
    request: Request, *, max_bytes: int = _FINDING_REQUEST_BYTES,
    max_files: int = _FINDING_MAX_FILES, max_fields: int = 3, memory_only: bool = False,
) -> FormData:
    if request.headers.get("content-type", "").split(";", 1)[0] != "multipart/form-data":
        try:
            return FormData(await _form(request))
        except (ValueError, TypeError, ClientDisconnect) as exc:
            raise _FindingInputError("Use the feedback form and try again.") from exc

    declared = request.headers.get("content-length")
    if declared is not None:
        if not re.fullmatch(r"[0-9]{1,12}", declared):
            raise _FindingInputError("Invalid upload length.")
        if int(declared) > max_bytes:
            raise _FindingInputError("The files exceed the total upload limit.", 413)

    async def limited_stream() -> AsyncGenerator[bytes, None]:
        total = 0
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > max_bytes:
                    raise _FindingInputError("The files exceed the total upload limit.", 413)
                yield chunk
        except ClientDisconnect as exc:
            raise _FindingInputError("The upload was interrupted. Please try again.") from exc
        if not parser.finished or (declared is not None and total != int(declared)):
            raise _FindingInputError("The upload was incomplete. Please try again.")

    parser = _FindingMultipart(request.headers, limited_stream(), max_files=max_files,
                               max_fields=max_fields, max_part_size=16000 if memory_only else 12000)
    if memory_only:
        parser.spool_max_size = max_bytes
    return await parser.parse()


async def _finding_files(form: FormData) -> list[tuple[str, bytes]]:
    files: list[tuple[str, bytes]] = []
    for part in form.getlist("attachment"):
        if not isinstance(part, UploadFile):
            raise _FindingInputError("Select files using the attachment field.")
        name = part.filename or ""
        if not name and part.size == 0:  # Unselected HTML file control.
            continue
        if (not name or len(name) > 120 or name != Path(name).name or "\\" in name
                or any(not c.isprintable() for c in name)):
            raise _FindingInputError("Use an attachment name of up to 120 printable characters.")
        content = await part.read(MAX_ATTACHMENT_BYTES + 1)
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise _FindingInputError(f"{name} exceeds the 4 MiB file limit.", 413)
        if not await run_in_threadpool(valid_attachment, name, content):
            raise _FindingInputError(f"{name} is not a supported PNG, JPEG, PDF, or DOCX file.")
        files.append((name, content))
    return files


@router.post("/audits/{job_id}/feedback/{finding_id}")
async def save_finding_feedback(request: Request, job_id: str, finding_id: str) -> Response:
    from njit_auditor import web_app

    auth, is_reviewer = _general_auth(request)
    wants_json = request.headers.get("accept") == "application/json"

    def fail(status: int, message: str) -> Response:
        if wants_json:
            return JSONResponse({"message": message}, status_code=status,
                                headers={"Cache-Control": "no-store"})
        return _general_deny(request, status, message, reviewer=is_reviewer)

    if auth is None or not _origin_ok(request, reviewer=is_reviewer):
        return fail(403, "Sign in again before submitting feedback.")
    if _multipart(request) and not feedback_attachments_allowed(request):
        return fail(404, "Attachments unavailable.")
    try:
        secure_workspace = workspace_configured()
        form = await _finding_form(request, max_fields=4 if secure_workspace else 3,
                                   memory_only=secure_workspace)
        try:
            text_fields = ("csrf_token", "classification", "comment")
            single = (*text_fields, "retain_attachments") if secure_workspace else text_fields
            if (set(form.keys()) - {*single, "attachment"}
                    or any(len(form.getlist(key)) > 1 for key in single)):
                raise _FindingInputError("The feedback form contains unexpected fields.")
            csrf, classification, comment = (form.get(key, "") for key in text_fields)
            if not isinstance(csrf, str) or not _csrf_ok(request, csrf, auth, reviewer=is_reviewer):
                return fail(403, "Sign in again before submitting feedback.")
            if (not isinstance(classification, str) or classification not in CLASSIFICATIONS
                    or not isinstance(comment, str) or len(comment) > 4000):
                return fail(400, "Choose a classification and limit comments to 4000 characters.")
            files = await _finding_files(form)
            if secure_workspace and files and form.get("retain_attachments") != "yes":
                return fail(400, "Authorize retention of the selected files.")
        finally:
            await form.close()
    except _FindingInputError as exc:
        return fail(exc.status, exc.message)
    except MultiPartException as exc:
        if exc.message.startswith("Too many files"):
            return fail(400, f"Choose at most {_FINDING_MAX_FILES} attachments.")
        return fail(400, "The upload could not be read. Select the files again and retry.")
    except (ValueError, OSError):
        return fail(400, "The upload could not be read. Select the files again and retry.")

    web_app.cleanup_expired_jobs()
    job = web_app._get_job(job_id)
    if job is None or job.state != "complete" or job.audit_type != "pdf":
        return fail(404, "This audit has expired or is unavailable.")
    raw_index = web_app.parse_finding_id(finding_id)
    if raw_index is None or raw_index < 0:
        return fail(404, "This finding is unavailable.")
    finding = next((f for f in job.findings if f.get("finding_id") == finding_id), None)
    if finding is None:
        return fail(404, "This finding is unavailable.")
    rule_id = str(finding.get("rule_id", ""))
    issue_type = str(finding.get("issue_type", ""))
    confidence = str(finding.get("confidence_level", ""))
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,50}", rule_id):
        return fail(400, "This finding has an invalid rule reference.")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", issue_type):
        issue_type = "unspecified"
    if confidence not in {"high", "medium", "low"}:
        confidence = "unknown"
    page = web_app._coerce_page_number(finding.get("page"))
    printed_folio = job.manuscript_page_labels.get(page) if page is not None else None
    receipt = secrets.token_urlsafe(16)
    now = _now()
    try:
        with _connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _authorization_current(db, request, auth["admin_id"], reviewer=is_reviewer):
                return fail(403, "Sign in again before submitting feedback.")
            db.execute("""INSERT INTO feedback(id,audit_ref,finding_ref,rule_id,issue_type,
                pdf_page,original_confidence,classification,comment,status,context,created_at,updated_at,
                submitted_by_admin_id,last_modified_by_admin_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                receipt, job_id, finding_id, rule_id, issue_type, page,
                confidence, classification, comment, "Open", f"Rule {rule_id}; issue {issue_type}",
                now, now, auth["admin_id"], auth["admin_id"],
            ))
            if printed_folio and re.fullmatch(
                r"(?:[0-9]{1,6}|[IVXLCDMivxlcdm]{1,12})", printed_folio,
            ):
                db.execute("INSERT INTO finding_feedback_page VALUES (?,?)",
                           (receipt, printed_folio))
            db.executemany(
                "INSERT INTO finding_feedback_attachments (id,feedback_id,position,name,content) "
                "VALUES (?,?,?,?,?)",
                ((secrets.token_urlsafe(16), receipt, index, name, data)
                 for index, (name, data) in enumerate(files, 1)),
            )
    except (sqlite3.Error, OSError):
        return fail(503, "Feedback and attachments were not saved. Please try again.")
    anchor = quote(str(finding.get("problem_anchor", "")))
    location = f"/audits/{quote(job_id)}?feedback=saved#{anchor}"
    if wants_json:
        return JSONResponse({"location": location, "receipt": receipt},
                            status_code=201, headers={"Cache-Control": "no-store"})
    return RedirectResponse(location, status_code=303)


@router.post("/admin/feedback/{feedback_id}")
async def update_feedback(request: Request, feedback_id: str) -> Response:
    auth = _require(request)
    if auth is None:
        return _deny(request)
    if workspace_configured():
        return _deny(request, 409, "Use the feedback management page for a recorded update.")
    try:
        form = await _form(request)
    except (ValueError, TypeError):
        return _deny(request, 400)
    if not _csrf_ok(request, str(form.get("csrf_token", "")), auth):
        return _deny(request)
    action = str(form.get("action", "save"))
    if action not in {"save", "delete"}:
        return _deny(request, 400)
    denial_status = 0
    with _connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not _authorization_current(db, request, auth["admin_id"]):
            return _deny(request)
        row = db.execute("SELECT * FROM feedback WHERE id=?", (feedback_id,)).fetchone()
        if row is None:
            denial_status = 404
        elif action == "delete":
            if str(form.get("confirm_delete", "")) != "yes":
                denial_status = 400
            else:
                db.execute("""INSERT INTO feedback_deletions
                    (feedback_id,audit_ref,finding_ref,deleted_by_admin_id,deleted_at)
                    VALUES (?,?,?,?,?)""", (
                    feedback_id, row["audit_ref"], row["finding_ref"], auth["admin_id"], _now()
                ))
                db.execute("DELETE FROM feedback WHERE id=?", (feedback_id,))
        else:
            classification = str(form.get("classification", row["classification"]))
            comment = str(form.get("comment", row["comment"]))
            status = str(form.get("status", row["status"]))
            if (classification not in CLASSIFICATIONS or status not in STATUSES
                    or len(comment) > 4000):
                denial_status = 400
            else:
                resolved_at = row["resolved_at"]
                resolved_by = row["resolved_by_admin_id"]
                if status == "Resolved" and row["status"] != "Resolved":
                    resolved_at = _now()
                    resolved_by = auth["admin_id"]
                elif status != "Resolved":
                    resolved_at = None
                    resolved_by = None
                db.execute("""UPDATE feedback SET classification=?,comment=?,status=?,
                    updated_at=?,resolved_at=?,last_modified_by_admin_id=?,resolved_by_admin_id=?
                    WHERE id=?""",
                    (classification, comment, status, _now(), resolved_at, auth["admin_id"],
                     resolved_by, feedback_id))
    if denial_status:
        return _deny(request, denial_status)
    return RedirectResponse("/admin/feedback?notice=saved", status_code=303)
