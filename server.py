# server.py
import atexit
import base64
import collections
import ctypes
import hashlib
import heapq
import hmac
import ipaddress
import json
import logging
import logging.handlers
import os
import time
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import uuid
import winreg
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, List, Optional

# Frozen windowed apps (PyInstaller with console=False) leave
# sys.stdout / sys.stderr as None. Uvicorn's logging config calls
# .isatty() on them, which crashes with AttributeError. Give them
# a real (discarding) stream so logging can be configured. The app
# still logs to its file handler in logs/j_cloud_server.log.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import psutil

import pystray
import requests

if TYPE_CHECKING:
    from typing import Protocol

    class _TrayIconProtocol(Protocol):
        def notify(self, message: str, title: str | None = None) -> None: ...

        @property
        def title(self) -> str: ...

        @title.setter
        def title(self, value: str) -> None: ...

        def update_menu(self) -> None: ...

        @property
        def menu(self) -> object: ...

        @menu.setter
        def menu(self, value: object) -> None: ...

        def run(self, setup: object = None) -> None: ...

    _tray_icon: Optional[_TrayIconProtocol] = None
else:
    _tray_icon = None
from jcloud_restart import RestartController, probe_health, run_server_loop
import jcloud_pairing_recovery as pairing_recovery

# Chunked framing for /api/v1/files/{upload,download,preview}/e2e. The
# v1 tunnel layer cannot carry file bodies (whole-body GCM buffers the
# file), so these three routes frame chunks instead. No new key: the
# session key below is the v1 one.
import stream_e2e
from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware
from PIL import Image, ImageDraw
from pydantic import BaseModel
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    create_engine,
)
from sqlalchemy.orm import (
    Session,
    declarative_base,
    relationship,
    sessionmaker,
)

# =========================================================
# D56 cleanup: timezone-aware UTC "now"
# =========================================================


def _utcnow() -> datetime:
    """Replacement for the deprecated datetime.utcnow().

    datetime.utcnow() is scheduled for removal in a future Python
    version, but its NAIVE UTC value is what every comparison and
    every SQLAlchemy DateTime column in this server relies on.
    ``datetime.now(timezone.utc)`` is the non-deprecated way to
    get the same instant; dropping the tzinfo keeps the stored and
    compared values naive exactly as before, so nothing downstream
    (DB rows, session expiry checks, pairing TTLs) changes.

    Call ``_utcnow()`` everywhere in this file instead of
    ``datetime.utcnow()`` - including as a bare reference such as
    ``Column(DateTime, default=_utcnow)``.
    """

    return datetime.now(timezone.utc).replace(tzinfo=None)


# =========================================================
# App Directory Resolution
# =========================================================


# Works both as a script and a packaged executable.
def _get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)

    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = _get_app_dir()


# =========================================================
# User Data Directory Resolution
# =========================================================
#
# Credentials, tokens, databases, logs and configuration should
# be stored in a user-specific location, not in the installation
# directory. This ensures:
# - Standard users can write without elevation
# - Data survives application updates/uninstalls
# - Data is backed up with user profile
# - Follows Windows best practices
# =========================================================


def _get_user_data_dir() -> str:
    """Get the user-specific data directory for J-Cloud.

    An explicit ``MY_CLOUD_USER_DATA_DIR`` (or ``USER_DATA_DIR``) override
    wins. Tests rely on this so their fixture data can never resolve to the
    live ``%LOCALAPPDATA%\\J-Cloud`` credentials.

    Otherwise uses %LOCALAPPDATA%\\J-Cloud on Windows, ~/.local/share/j-cloud
    on Linux, and ~/Library/Application Support/J-Cloud on macOS.
    """
    override = os.environ.get("MY_CLOUD_USER_DATA_DIR") or os.environ.get(
        "USER_DATA_DIR"
    )

    if override:
        return os.path.abspath(os.path.expanduser(override))

    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            base = os.path.expanduser(r"~\AppData\Local")
        return os.path.join(base, "J-Cloud")
    elif sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/J-Cloud")
    else:
        base = os.environ.get("XDG_DATA_HOME")
        if not base:
            base = os.path.expanduser("~/.local/share")
        return os.path.join(base, "j-cloud")


USER_DATA_DIR = _get_user_data_dir()


# Ensure the user data directory exists
logger = logging.getLogger("j_cloud")
try:
    os.makedirs(USER_DATA_DIR, exist_ok=True)
except Exception as e:
    logger.warning("Could not create user data directory %s: %s", USER_DATA_DIR, e)


# =========================================================
# Upload Limits
# =========================================================
#
# Default maximum upload size: 2 GB.
#
# Override with MY_CLOUD_MAX_UPLOAD_MB. If the variable is
# absent or invalid, the default is used.

DEFAULT_MAX_UPLOAD_MB = 2048


def _max_upload_bytes() -> int:
    """Resolve the upload size cap, falling back to the default."""

    raw = os.getenv("MY_CLOUD_MAX_UPLOAD_MB")

    if raw:
        try:
            value = int(str(raw).strip())
            if value > 0:
                return value * 1024 * 1024
        except (TypeError, ValueError):
            logger.warning("Invalid MY_CLOUD_MAX_UPLOAD_MB=%r; using default.", raw)

    return DEFAULT_MAX_UPLOAD_MB * 1024 * 1024


MAX_UPLOAD_BYTES = _max_upload_bytes()

# Copy chunk size for bounded streaming.
UPLOAD_CHUNK_BYTES = 1024 * 1024

# Windows device names that cannot be used as file or folder names.
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
}


def _max_upload_bytes() -> int:
    """Resolve the upload size cap, falling back to the default."""

    raw = os.getenv("MY_CLOUD_MAX_UPLOAD_MB")

    if raw:
        try:
            value = int(str(raw).strip())
            if value > 0:
                return value * 1024 * 1024
        except (TypeError, ValueError):
            logger.warning("Invalid MY_CLOUD_MAX_UPLOAD_MB=%r; using default.", raw)

    return DEFAULT_MAX_UPLOAD_MB * 1024 * 1024


MAX_UPLOAD_BYTES = _max_upload_bytes()

# Copy chunk size for bounded streaming.
UPLOAD_CHUNK_BYTES = 1024 * 1024

# Windows device names that cannot be used as file or folder names.
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
}


def _is_reserved_windows_name(name: str) -> bool:
    """
    True when the name cannot exist on Windows.

    Covers reserved device names (CON, PRN, ... LPT9), including the
    common extension form (CON.txt), and names ending in a dot or a
    space, which Windows silently strips.
    """

    if not name:
        return True

    if name.endswith(".") or name.endswith(" "):
        return True

    stem = name.split(".")[0].strip().upper()

    return stem in _WINDOWS_RESERVED_NAMES


# =========================================================
# Logging Setup
# =========================================================

LOG_DIR = os.path.join(USER_DATA_DIR, "logs")

os.makedirs(LOG_DIR, exist_ok=True)

LOG_FILE = os.path.join(LOG_DIR, "j_cloud_server.log")

logger = logging.getLogger("j_cloud")

logger.setLevel(logging.INFO)

_console_handler = logging.StreamHandler()

_console_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
)

_file_handler = logging.handlers.RotatingFileHandler(
    LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
)

_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

logger.addHandler(_console_handler)

logger.addHandler(_file_handler)

logger.propagate = False


# =========================================================
# Pairing Code
# =========================================================

PAIRING_CODE_TTL = timedelta(minutes=5)

_pairing_code = f"{secrets.randbelow(1_000_000):06d}"

_pairing_code_expires_at = _utcnow() + PAIRING_CODE_TTL


# =========================================================
# Database Setup
# =========================================================

DATABASE_URL = f"sqlite:///{os.path.join(USER_DATA_DIR, 'j_cloud.db')}"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


# =========================================================
# Database Models
# =========================================================


# =========================================================
# Sandbox Root
# =========================================================
#
# The single folder J-Cloud is allowed to serve.
#
# Every path the phone can browse, download, upload,
# rename, delete or create must resolve inside this
# folder. "Allowed folders" are sub-scopes WITHIN it.
#
# Resolution order:
#
#   1. MY_CLOUD_ROOT environment variable (services /
#      managed deployments).
#   2. "sandbox_root.txt" next to the server, written by
#      the local setup step.
#   3. First run: C:\\Users\\<current Windows user>\\MyCloud
#      is created and used as the safe default.
#
# The root is never chosen by, or changed from, the phone.

SANDBOX_ROOT_FILENAME = "sandbox_root.txt"

DEFAULT_ROOT_FOLDER_NAME = "MyCloud"


def _normalise_root(path: str) -> str:
    """Canonical form of a candidate sandbox root."""

    expanded = os.path.expanduser(str(path).strip().strip('"').strip("'"))

    return os.path.normcase(os.path.realpath(os.path.abspath(expanded)))


def default_sandbox_root() -> str:
    r"""The safe first-run default: the Windows user profile directory.

    Obtained dynamically via os.path.expanduser("~"). Never the whole
    profile is authorised for access - only explicitly added subfolders
    are served.
    """

    return os.path.expanduser("~")


def _load_sandbox_root():
    """Read the configured sandbox root, without creating anything."""

    env_root = os.getenv("MY_CLOUD_ROOT")

    if env_root and env_root.strip():
        return _normalise_root(env_root)

    stored = os.path.join(USER_DATA_DIR, SANDBOX_ROOT_FILENAME)

    if os.path.exists(stored):

        try:
            with open(stored, "r", encoding="utf-8") as handle:
                value = handle.read().strip()

        except OSError as exc:

            logger.error("Could not read sandbox root file: %s", exc)

            return None

        if value:
            return _normalise_root(value)

    return None


def _persist_sandbox_root(normalised: str) -> None:
    """Write the resolved root to disk and cache it in-process."""

    global SANDBOX_ROOT

    stored = os.path.join(USER_DATA_DIR, SANDBOX_ROOT_FILENAME)

    with open(stored, "w", encoding="utf-8") as handle:
        handle.write(normalised)

    SANDBOX_ROOT = normalised


def set_sandbox_root(path: str) -> str:
    """Set and persist the sandbox root. Local owner action only.

    Raises ValueError so callers can render a plain message.
    Never reachable from an HTTP endpoint the phone can call.
    """

    if not path or not str(path).strip():
        raise ValueError("A folder path is required.")

    expanded = os.path.expanduser(str(path).strip().strip('"').strip("'"))

    if not os.path.isdir(expanded):
        raise ValueError("That folder does not exist on this laptop.")

    normalised = _normalise_root(expanded)

    _persist_sandbox_root(normalised)

    logger.info("J-Cloud folder set to: %s", normalised)

    return normalised


class CodedHTTPException(HTTPException):
    """D05: an HTTPException with a stable, machine-readable code.

    The reply keeps the same "detail" text the app already shows and
    adds "code" beside it (and an X-JCloud-Error header, for HEAD
    replies that carry no body). Codes are part of the contract with
    the app: rename one only together with the app.
    """

    def __init__(self, status_code: int, code: str, detail=None, headers=None):
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code


def ensure_sandbox_root() -> str:
    r"""Return the root, creating the safe default on first run.

    The default is the Windows user profile directory (obtained dynamically
    via os.path.expanduser("~")). The profile itself is the sandbox boundary,
    not an authorised folder - only explicitly added subfolders are served.
    Local (owner-side) call only.
    """

    global SANDBOX_ROOT

    if SANDBOX_ROOT and os.path.isdir(SANDBOX_ROOT):
        return SANDBOX_ROOT

    candidate = default_sandbox_root()

    try:
        if not os.path.isdir(candidate):
            os.makedirs(candidate, exist_ok=True)
    except OSError as exc:

        logger.error("Could not access the default sandbox root: %s", exc)

        raise CodedHTTPException(
            status_code=503,
            code="folder_setup_failed",
            detail=(
                "J-Cloud could not set up its folder on this laptop. "
                "Choose a folder in J-Cloud Server to continue."
            ),
        )

    normalised = _normalise_root(candidate)

    _persist_sandbox_root(normalised)

    logger.info("Default sandbox root set to: %s", normalised)

    return normalised


SANDBOX_ROOT = _load_sandbox_root()


def require_sandbox_root() -> str:
    """Return the configured root, or refuse the request.

    Never creates anything. If no root is configured the
    caller is told the server is not set up yet.
    """

    if not SANDBOX_ROOT:

        raise CodedHTTPException(
            status_code=503,
            code="folder_not_set",
            detail=(
                "J-Cloud is not set up yet. Open J-Cloud Server "
                "on your laptop and choose the folder you want to share."
            ),
        )

    if not os.path.isdir(SANDBOX_ROOT):

        raise CodedHTTPException(
            status_code=503,
            code="folder_missing",
            detail=(
                "The folder J-Cloud shares is no longer on this laptop. Open "
                "J-Cloud Server and choose the folder again."
            ),
        )

    return SANDBOX_ROOT

def is_inside_sandbox(path: str) -> bool:
    """True when the resolved path stays inside the sandbox root."""

    if not SANDBOX_ROOT:
        return False

    resolved = _canonical_path(path)

    root = _normalise_root(SANDBOX_ROOT)

    return resolved == root or resolved.startswith(root + os.sep)


# =========================================================
# Logging Setup
# =========================================================

LOG_DIR = os.path.join(USER_DATA_DIR, "logs")

os.makedirs(LOG_DIR, exist_ok=True)

LOG_FILE = os.path.join(LOG_DIR, "j_cloud_server.log")

logger = logging.getLogger("j_cloud")

logger.setLevel(logging.INFO)

# This logging setup appears twice in this file (owner decision
# 3 Oct: keep the repeated section). Attach the handlers only if
# the first copy has not, so each line is logged once and the log
# file is opened by one handler only.
if not logger.handlers:

    _console_handler = logging.StreamHandler()

    _console_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    )

    _file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )

    _file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    )

    logger.addHandler(_console_handler)

    logger.addHandler(_file_handler)

logger.propagate = False


# =========================================================
# Pairing Code
# =========================================================

PAIRING_CODE_TTL = timedelta(minutes=5)

_pairing_code = f"{secrets.randbelow(1_000_000):06d}"

_pairing_code_expires_at = _utcnow() + PAIRING_CODE_TTL


# =========================================================
# Database Setup
# =========================================================

DATABASE_URL = f"sqlite:///{os.path.join(USER_DATA_DIR, 'j_cloud.db')}"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


# =========================================================
# Database Models
# =========================================================


class UserModel(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)

    username = Column(String, unique=True, index=True, nullable=False)

    password_hash = Column(String, nullable=False)

    password_salt = Column(String, nullable=False)

    created_at = Column(DateTime, default=_utcnow)

    devices = relationship("DeviceModel", back_populates="owner")

    sessions = relationship("SessionModel", back_populates="user")


class DeviceModel(Base):
    __tablename__ = "devices"

    id = Column(Integer, primary_key=True, index=True)

    device_name = Column(String, nullable=False)

    device_token = Column(String, unique=True, index=True, nullable=False)

    is_active = Column(Boolean, default=True)

    created_at = Column(DateTime, default=_utcnow)

    user_id = Column(Integer, ForeignKey("users.id"))

    owner = relationship("UserModel", back_populates="devices")


class SessionModel(Base):
    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True, index=True)

    token = Column(String, unique=True, index=True, nullable=False)

    user_id = Column(Integer, ForeignKey("users.id"))

    device_id = Column(Integer, ForeignKey("devices.id"), nullable=True)

    created_at = Column(DateTime, default=_utcnow)

    expires_at = Column(DateTime, nullable=False)

    user = relationship("UserModel", back_populates="sessions")


class AllowedFolderModel(Base):
    __tablename__ = "allowed_folders"

    id = Column(Integer, primary_key=True, index=True)

    folder_alias = Column(String, nullable=False)

    absolute_path = Column(String, unique=True, nullable=False)

    is_active = Column(Boolean, default=True)


Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()

    try:
        yield db

    finally:
        db.close()


# =========================================================
# FastAPI App Configuration
# =========================================================

# ---------------------------------------------------------
# Interactive API documentation
# ---------------------------------------------------------
#
# /docs, /redoc and /openapi.json describe every route to anyone
# who can reach the server. They are for local development only:
# a frozen (packaged) laptop server leaves them off. Running
# server.py from source keeps them on, and JCLOUD_ENV can force
# either mode (development/dev/local on, production/prod off).


def _api_docs_enabled() -> bool:

    environment = (os.getenv("JCLOUD_ENV") or "").strip().lower()

    if environment in ("production", "prod"):
        return False

    if environment in ("development", "dev", "local"):
        return True

    return not getattr(sys, "frozen", False)


_API_DOCS_KWARGS = (
    {}
    if _api_docs_enabled()
    else {"docs_url": None, "redoc_url": None, "openapi_url": None}
)


app = FastAPI(
    title="J-Cloud Server",
    description=(
        "Local self-hosted server with database "
        "management for personal cloud storage"
    ),
    version="0.7.0",
    **_API_DOCS_KWARGS,
)


@app.exception_handler(CodedHTTPException)
async def coded_http_exception_handler(request: Request, exc: CodedHTTPException):
    headers = dict(exc.headers or {})
    headers["X-JCloud-Error"] = exc.code

    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code},
        headers=headers,
    )


app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)


# =========================================================
# Upload Size Limit Middleware
# =========================================================
#
# F-2 Fix: Reject oversized uploads before the body is read.
# FastAPI/Starlette may buffer the entire request body before the handler runs,
# so we check Content-Length header here and reject with 413 if too large.
# This prevents memory/disk exhaustion from LAN attackers.
#


class UploadSizeLimitMiddleware(BaseHTTPMiddleware):
    """
    Middleware that checks Content-Length for the upload endpoint
    and rejects with 413 if the declared size exceeds MAX_UPLOAD_BYTES.
    
    This provides defense-in-depth alongside the handler's streaming check,
    ensuring oversized uploads are rejected before any body is read.
    """
    
    async def dispatch(self, request, call_next):
        if request.url.path == "/api/v1/files/upload":
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    length = int(content_length)
                    if length > MAX_UPLOAD_BYTES:
                        logger.warning(
                            "Upload rejected: Content-Length %d exceeds limit %d",
                            length, MAX_UPLOAD_BYTES
                        )
                        return JSONResponse(
                            status_code=413,
                            content={
                                "detail": "File is too large. The maximum upload size is "
                                f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
                            },
                        )
                except ValueError:
                    # Invalid Content-Length - let the handler decide
                    pass
        
        return await call_next(request)


app.add_middleware(UploadSizeLimitMiddleware)


# =========================================================
# Download Timing (diagnostic only)
# =========================================================
#
# Where a download spends its time before the phone gets response
# headers: the path/usage checks run before FileResponse can send
# anything. This middleware measures that wait and the total body
# time without touching the response, so a reported "download
# hangs then the relay reconnects" can be attributed to a stage
# instead of guessed at.
#
# Pure ASGI, not BaseHTTPMiddleware: the body is passed through
# message by message and never buffered or re-framed. Only the
# download route is measured; every other request is untouched.


class DownloadTimingMiddleware:
    """Log time-to-headers and total time for one download route."""

    _WATCHED_PATH = "/api/v1/files/download"

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") != self._WATCHED_PATH:
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        headers_at = None
        status_code = None
        request_id = uuid.uuid4().hex[:8]

        # Request.state reads this dict; the endpoint logs the same id so
        # the usage-check line can be matched to the header timing line.
        scope.setdefault("state", {})["download_timing_id"] = request_id

        async def timed_send(message):
            nonlocal headers_at, status_code

            if message["type"] == "http.response.start" and headers_at is None:
                headers_at = time.monotonic()
                status_code = message.get("status")
                logger.info(
                    "Download timing [%s]: response headers after %.1f ms "
                    "(status=%s)",
                    request_id,
                    (headers_at - started) * 1000.0,
                    status_code,
                )

            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        except Exception:
            logger.exception(
                "Download timing [%s]: failed after %.1f ms (headers_sent=%s)",
                request_id,
                (time.monotonic() - started) * 1000.0,
                headers_at is not None,
            )
            raise
        else:
            finished = time.monotonic()

            if headers_at is None:
                logger.warning(
                    "Download timing [%s]: finished after %.1f ms without "
                    "response headers",
                    request_id,
                    (finished - started) * 1000.0,
                )
                return

            logger.info(
                "Download timing [%s]: body finished after %.1f ms "
                "(headers=%.1f ms, body=%.1f ms, status=%s)",
                request_id,
                (finished - started) * 1000.0,
                (headers_at - started) * 1000.0,
                (finished - headers_at) * 1000.0,
                status_code,
            )


# =========================================================
# Tunnel E2E (Cloudflare Quick Tunnel)
# =========================================================
#
# Cloudflare terminates TLS for the Quick Tunnel, so without this
# layer it can read every request and response body. The phone and
# this server share a 32-byte traffic key that the online backend
# mints (derived, never stored) and hands to each side over its own
# channel — never through the tunnel being protected. The laptop's
# own /api/v1/devices must never carry it: that response travels
# through the tunnel.
#
# The wire format is the relay's, unchanged:
#
#     u8  version (1) | 12B nonce | AES-256-GCM ct+tag
#
# Scope is JSON endpoints only. Upload, download and preview stream
# file bytes, and whole-body AES-GCM would buffer an entire file in
# memory — the exhaustion path UploadSizeLimitMiddleware exists to
# close. They keep TLS-to-Cloudflare.
#
# Plain ASGI middleware, not BaseHTTPMiddleware, because it must
# (a) replay the decrypted bytes as the request body and
# (b) rebuild the response with a correct Content-Length. The auth
# dependencies are untouched: this layer sits in front of routing and
# never replaces require_auth or require_subscription_access.

_TUNNEL_E2E_HEADER = "x-jcloud-e2e"
_TUNNEL_E2E_MARKER = "v1"

# Paths the phone encrypts. Prefix match; JSON bodies only.
_TUNNEL_E2E_PREFIXES = (
    "/api/v1/files/browse",
    "/api/v1/files/rename",
    "/api/v1/files/delete",
    "/api/v1/files/copy",
    "/api/v1/files/move",
    "/api/v1/folders/allow",
    "/api/v1/folders/allowed",
    "/api/v1/storage",
    "/api/v1/exports",
    "/api/v1/system/info",
    "/api/v1/system/restart",
)

# Paths that MUST arrive encrypted. Empty until the phone build that
# sends the marker has rolled out; then paths are added one at a time.
_TUNNEL_E2E_REQUIRED: set[str] = set()

_tunnel_e2e_key: bytes | None = None
_tunnel_e2e_epoch: int = 0
_tunnel_e2e_lock = threading.Lock()


def _tunnel_e2e_is_scoped(path: str) -> bool:
    return path.startswith(_TUNNEL_E2E_PREFIXES)


def _tunnel_e2e_is_required(path: str) -> bool:
    return any(
        path == required or path.startswith(required + "/")
        for required in _TUNNEL_E2E_REQUIRED
    )


def set_tunnel_e2e_key(key_b64: str | None, epoch: int = 0) -> bool:
    """Store the key the online backend returns at registration."""
    global _tunnel_e2e_key, _tunnel_e2e_epoch

    if not key_b64:
        return False

    try:
        key = base64.b64decode(key_b64)
    except Exception:  # noqa: BLE001 - malformed key must not crash startup
        logger.warning("Tunnel E2E key was not valid base64; ignoring it.")
        return False

    if len(key) != 32:
        logger.warning(
            "Tunnel E2E key had length %d, expected 32; ignoring it.",
            len(key),
        )
        return False

    with _tunnel_e2e_lock:
        _tunnel_e2e_key = key
        _tunnel_e2e_epoch = int(epoch or 0)

    logger.info("Tunnel E2E key stored, epoch=%s", _tunnel_e2e_epoch)
    return True


async def _tunnel_e2e_read_body(receive) -> bytes:
    """Read the whole request body from the ASGI receive channel."""
    body = b""
    more = True

    while more:
        message = await receive()

        if message["type"] != "http.request":
            break

        body += message.get("body", b"")
        more = message.get("more_body", False)

    return body


def _tunnel_e2e_encrypting_send(key: bytes, send):
    """Encrypt application/json response bodies, preserving length."""

    from relay_client import e2e_encrypt

    buffered: list[bytes] = []
    start_message: dict | None = None

    async def wrapped(message):
        nonlocal start_message

        if message["type"] == "http.response.start":
            response_headers = Headers(raw=message.get("headers", []))
            content_type = response_headers.get("content-type", "")

            if content_type.lower().startswith("application/json"):
                start_message = message
                buffered.clear()
                return

            await send(message)
            return

        if message["type"] == "http.response.body" and start_message is not None:
            buffered.append(message.get("body", b""))

            if message.get("more_body", False):
                return

            body = b"".join(buffered)
            buffered.clear()

            # The plaintext Content-Length must not survive: Starlette
            # only writes a length when one is absent, so keeping it
            # would truncate or hang the encrypted response.
            kept = [
                (name, value)
                for name, value in start_message.get("headers", [])
                if name.lower()
                not in (
                    b"content-length",
                    b"transfer-encoding",
                    b"content-encoding",
                    b"cache-control",
                )
            ]

            if body:
                body_out = e2e_encrypt(key, body)
                kept.append((b"x-jcloud-e2e", b"v1"))
                kept.append((b"cache-control", b"no-store"))
            else:
                # 204/304 and empty bodies: nothing to encrypt.
                body_out = b""

            kept.append((b"content-length", str(len(body_out)).encode("ascii")))

            await send(
                {
                    "type": "http.response.start",
                    "status": start_message["status"],
                    "headers": kept,
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": body_out,
                    "more_body": False,
                }
            )
            start_message = None
            return

        await send(message)

    return wrapped


class TunnelE2EMiddleware:
    """Body-only E2E for the Cloudflare Quick Tunnel path."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        path = scope.get("path", "")

        # Relay traffic is already encrypted end to end at the mux
        # layer (relay_client._E2E_*). HTTP E2E is neither applied nor
        # demanded there.
        if headers.get("x-jcloud-relay") is not None:
            await self.app(scope, receive, send)
            return

        scoped = _tunnel_e2e_is_scoped(path)
        marker = headers.get(_TUNNEL_E2E_HEADER) == _TUNNEL_E2E_MARKER

        if _tunnel_e2e_is_required(path) and not marker:
            await JSONResponse(
                status_code=403,
                content={"detail": "This endpoint requires E2E encryption."},
                headers={"X-JCloud-Error": "tunnel_e2e_required"},
            )(scope, receive, send)
            return

        if not (scoped and marker):
            await self.app(scope, receive, send)
            return

        with _tunnel_e2e_lock:
            key = _tunnel_e2e_key

        if key is None:
            logger.warning("Tunnel E2E request refused: key not ready yet.")
            await JSONResponse(
                status_code=503,
                content={
                    "detail": "Tunnel E2E key is not ready. Try again shortly."
                },
                headers={"X-JCloud-Error": "tunnel_e2e_not_ready"},
            )(scope, receive, send)
            return

        from cryptography.exceptions import InvalidTag
        from relay_client import e2e_decrypt

        body = await _tunnel_e2e_read_body(receive)

        if body:
            try:
                body = e2e_decrypt(key, body)
            except InvalidTag:
                logger.warning(
                    "Tunnel E2E decryption failed for %s (epoch=%s).",
                    path,
                    _tunnel_e2e_epoch,
                )
                await JSONResponse(
                    status_code=400,
                    content={"detail": "E2E decryption failed."},
                    headers={"X-JCloud-Error": "tunnel_e2e_decrypt_failed"},
                )(scope, receive, send)
                return

        delivered = False

        async def replay_receive():
            nonlocal delivered

            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}

            return {"type": "http.disconnect"}

        await self.app(scope, replay_receive, _tunnel_e2e_encrypting_send(key, send))


app.add_middleware(TunnelE2EMiddleware)

# Outermost: measures from the request reaching the app to the first
# response byte going out, including every middleware and dependency.
app.add_middleware(DownloadTimingMiddleware)


class SlowRequestMiddleware:
    """Log any /api/v1 request that takes longer than a second.

    Added 2026-12-11: an 11.7 s request appeared in the relay log with no
    way to name the endpoint (RELAY_MUX_FAIRNESS_DESIGN.md §1). Logs the
    method, path and duration only - never headers, tokens or bodies.
    """

    _THRESHOLD_SECONDS = 1.0

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        if not path.startswith("/api/v1"):
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        status_code = None

        async def timed_send(message):
            nonlocal status_code

            if message["type"] == "http.response.start":
                status_code = message.get("status")

            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            elapsed = time.monotonic() - started

            if elapsed >= self._THRESHOLD_SECONDS:
                logger.info(
                    "Slow request: %s %s took %.0f ms (status=%s)",
                    scope.get("method", "?"),
                    path,
                    elapsed * 1000.0,
                    status_code,
                )


app.add_middleware(SlowRequestMiddleware)


# =========================================================
# Local IP
# =========================================================


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        s.connect(("8.8.8.8", 80))

        ip = s.getsockname()[0]

        s.close()

        return ip

    except Exception:
        return "127.0.0.1"


# =========================================================
# Password Hashing
# =========================================================


def _hash_password(password: str, salt: str) -> str:

    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000
    ).hex()


def _make_salt() -> str:
    return secrets.token_hex(16)


def verify_password(password: str, salt: str, expected_hash: str) -> bool:

    return secrets.compare_digest(_hash_password(password, salt), expected_hash)


# =========================================================
# Pairing Code Management
# =========================================================

# S4: wrong codes are limited per source (phone address, or the
# real client address for tunnel requests), so one guesser can no
# longer lock everyone out. Separately, every wrong code counts
# against the CURRENT code: after PAIRING_CODE_MAX_WRONG wrong
# codes in total the laptop makes a new code, so guessers spread
# over many addresses still get only a few tries per code.

PAIRING_MAX_ATTEMPTS = 5  # per source, before that source is locked

PAIRING_LOCKOUT_DURATION = timedelta(minutes=2)

PAIRING_CODE_MAX_WRONG = 5  # all sources together, per code

PAIRING_SOURCE_IDLE_RESET = timedelta(minutes=15)

PAIRING_MAX_TRACKED_SOURCES = 1024

# source -> {"fails": int, "last_fail": datetime, "locked_until": datetime | None}
_pairing_sources = {}

_pairing_code_wrong = 0

_pairing_security_lock = threading.Lock()


def get_pairing_code():
    global _pairing_code
    global _pairing_code_expires_at

    now = _utcnow()

    if now >= _pairing_code_expires_at:

        _pairing_code = f"{secrets.randbelow(1_000_000):06d}"

        _pairing_code_expires_at = now + PAIRING_CODE_TTL

    return _pairing_code


def _rotate_pairing_code(now) -> None:
    """Make a new pairing code immediately. Caller holds the lock."""

    global _pairing_code
    global _pairing_code_expires_at
    global _pairing_code_wrong

    _pairing_code = f"{secrets.randbelow(1_000_000):06d}"

    _pairing_code_expires_at = now + PAIRING_CODE_TTL

    _pairing_code_wrong = 0


def pairing_source(request: Request) -> str:
    """Who is trying to pair, for per-source limits.

    Tunnel requests reach us from cloudflared on loopback, so the
    real client is CF-Connecting-IP (set by Cloudflare, which a
    tunnel client cannot override). A LAN client's own address is
    used as-is; its headers are ignored.
    """

    peer = getattr(request.client, "host", None) or "unknown"

    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return peer[:64]

    if address.is_loopback:
        forwarded = (request.headers.get("cf-connecting-ip") or "").strip()

        if forwarded:
            return "tunnel:" + forwarded[:64]

    return peer


def _prune_pairing_sources(now) -> None:
    """Forget idle, unlocked sources and cap memory. Caller holds the lock."""

    for key in list(_pairing_sources):
        entry = _pairing_sources[key]
        locked = entry["locked_until"] is not None and now < entry["locked_until"]

        if not locked and now - entry["last_fail"] >= PAIRING_SOURCE_IDLE_RESET:
            del _pairing_sources[key]

    if len(_pairing_sources) > PAIRING_MAX_TRACKED_SOURCES:
        oldest = sorted(
            _pairing_sources, key=lambda k: _pairing_sources[k]["last_fail"]
        )

        for key in oldest[: len(_pairing_sources) - PAIRING_MAX_TRACKED_SOURCES]:
            del _pairing_sources[key]


def check_pairing_attempt(pairing_code: str, source: str = "unknown"):
    global _pairing_code_wrong

    with _pairing_security_lock:

        now = _utcnow()

        _prune_pairing_sources(now)

        entry = _pairing_sources.get(source)

        # -------------------------------------------------
        # This source is locked
        # -------------------------------------------------

        if entry is not None and entry["locked_until"] is not None:

            if now < entry["locked_until"]:

                remaining_seconds = max(
                    1, int((entry["locked_until"] - now).total_seconds())
                )

                raise CodedHTTPException(
                    status_code=429,
                    code="pairing_locked",
                    detail=(
                        "Too many wrong pairing codes from this phone. "
                        f"Try again in about {remaining_seconds} seconds."
                    ),
                )

            # Lock expired: start fresh.
            del _pairing_sources[source]
            entry = None

        current_code = get_pairing_code()

        # -------------------------------------------------
        # Correct code
        # -------------------------------------------------

        if secrets.compare_digest(pairing_code, current_code):

            _pairing_sources.pop(source, None)

            logger.info("Valid pairing code submitted.")

            return

        # -------------------------------------------------
        # Wrong code: count it for this source and this code
        # -------------------------------------------------

        if entry is None:
            entry = {"fails": 0, "last_fail": now, "locked_until": None}
            _pairing_sources[source] = entry

        entry["fails"] += 1
        entry["last_fail"] = now

        _pairing_code_wrong += 1

        logger.warning(
            "Failed pairing-code attempt (source %s/%s, code %s/%s).",
            entry["fails"],
            PAIRING_MAX_ATTEMPTS,
            _pairing_code_wrong,
            PAIRING_CODE_MAX_WRONG,
        )

        source_locked = entry["fails"] >= PAIRING_MAX_ATTEMPTS

        if source_locked:
            entry["locked_until"] = now + PAIRING_LOCKOUT_DURATION
            entry["fails"] = 0

            logger.warning("Pairing locked for one source for 2 minutes.")

        code_changed = _pairing_code_wrong >= PAIRING_CODE_MAX_WRONG

        if code_changed:
            _rotate_pairing_code(now)

            logger.warning(
                "Pairing code changed after %s wrong attempts.",
                PAIRING_CODE_MAX_WRONG,
            )

        if source_locked:
            raise CodedHTTPException(
                status_code=429,
                code="pairing_locked",
                detail=(
                    "Too many wrong pairing codes from this phone. "
                    "Pairing is locked on this phone for 2 minutes."
                    + (" The laptop has also made a new code." if code_changed else "")
                ),
            )

        if code_changed:
            raise CodedHTTPException(
                status_code=429,
                code="pairing_code_changed",
                detail=(
                    "Too many wrong pairing codes. The laptop has made a "
                    "new code: open Show pairing code in J-Cloud Server "
                    "on the laptop and enter the new one."
                ),
            )

        raise HTTPException(status_code=400, detail="Invalid pairing code")


# =========================================================
# S9: laptop certificate and check-code pairing
# =========================================================
#
# The laptop has its own key and certificate (lan_tls folder inside the
# user data directory). The private key never leaves the laptop. Phones on the
# same Wi-Fi talk HTTPS to LAN_HTTPS_PORT and accept only this
# certificate, which they save when they pair.
#
# Check-code pairing (newer app):
#   1. POST /api/v1/system/pair/start -> session_id, the certificate's
#      SHA-256 and a commitment to a secret laptop value.
#   2. POST /api/v1/system/pair/reveal with the phone's random value
#      -> the laptop reveals its value and shows the 6-digit check
#      code on screen. Allowed once per session.
#   3. The phone checks the commitment, works out the same code and
#      asks the user to type the code shown on the laptop. Only if
#      they match does it call /api/v1/system/pair with session_id.
# Neither side can pick its value after seeing the other's, so a fake
# laptop has a 1-in-a-million chance per attempt. Codes and secret
# values are never logged.

LAN_HTTPS_PORT = 8443

LAN_TLS_DIR = os.path.join(USER_DATA_DIR, "lan_tls")

LAN_CERT_FILE = os.path.join(LAN_TLS_DIR, "laptop_cert.pem")

LAN_KEY_FILE = os.path.join(LAN_TLS_DIR, "laptop_key.pem")

PAIR_COMMIT_LABEL = b"j-cloud-pair-commit-v1"

PAIR_CODE_LABEL = b"j-cloud-pair-code-v1"

PAIR_SESSION_TTL = timedelta(minutes=5)

PAIR_SESSION_MAX_WRONG = 3

# SHA-256 of the certificate (DER), lower-case hex. None means the
# certificate could not be loaded and secure connections are off.
_lan_cert_sha256: Optional[str] = None

# One check-code session at a time; a newer request replaces it.
_pair_session: Optional[dict] = None

_pair_session_lock = threading.Lock()

# Package C (Decision 32 / E-1 Option B): one state-changing pairing
# transaction at a time on this laptop. Non-blocking by design: a competing
# request is refused with the busy outcome rather than queued or retried.
# The lock serializes across sessions and routes; the per-session claim in
# check_pairing_session_attempt stays underneath it and still decides whether
# one particular session may proceed.
_pairing_transaction_lock = threading.Lock()

_pair_popup_open = False


def _busy_pairing_error() -> CodedHTTPException:
    """The explicit busy outcome, reusing the sentence the phone already knows.

    The phone classifies this by code, never by text; keeping the wording
    verbatim means no new compatibility surface.
    """

    return CodedHTTPException(
        status_code=409,
        code="pairing_in_progress",
        detail="This pairing request is already being completed. Please wait.",
    )


@contextmanager
def _pairing_transaction():
    """Hold the laptop-wide pairing lock, or refuse immediately as busy."""

    if not _pairing_transaction_lock.acquire(blocking=False):
        raise _busy_pairing_error()

    try:
        yield
    finally:
        _pairing_transaction_lock.release()


def _serialized_pairing(endpoint):
    """Run one pairing endpoint inside the laptop-wide transaction lock."""

    @wraps(endpoint)
    def wrapped(*args, **kwargs):
        with _pairing_transaction():
            return endpoint(*args, **kwargs)

    return wrapped


def _load_or_create_lan_certificate() -> str:
    """Return the certificate's SHA-256, creating key + certificate once."""

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def public_der(public_key) -> bytes:
        return public_key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    have_cert = os.path.exists(LAN_CERT_FILE)
    have_key = os.path.exists(LAN_KEY_FILE)

    if have_cert and have_key:
        with open(LAN_CERT_FILE, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())

        with open(LAN_KEY_FILE, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)

        if public_der(cert.public_key()) != public_der(key.public_key()):
            raise ValueError("the laptop key and certificate do not belong together")

        return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()

    if have_cert or have_key:
        # Never replace half a pair silently: that would change the
        # laptop's identity and every phone would have to pair again.
        raise ValueError(
            "only one of laptop_cert.pem / laptop_key.pem exists in " + LAN_TLS_DIR
        )

    os.makedirs(LAN_TLS_DIR, exist_ok=True)

    key = ec.generate_private_key(ec.SECP256R1())

    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "J-Cloud laptop")])

    now = _utcnow()

    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )

    # O_EXCL: never overwrite an existing key.
    fd = os.open(LAN_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

    with os.fdopen(fd, "wb") as f:
        f.write(key_pem)

    with open(LAN_CERT_FILE, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))

    logger.info("S9: created a new laptop key and certificate in %s.", LAN_TLS_DIR)

    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def init_lan_certificate() -> None:

    global _lan_cert_sha256

    try:
        _lan_cert_sha256 = _load_or_create_lan_certificate()

        logger.info(
            "S9: laptop certificate ready (SHA-256 %s...).", _lan_cert_sha256[:16]
        )

    except Exception as e:
        _lan_cert_sha256 = None

        logger.error(
            "S9: secure same-Wi-Fi connections are OFF - laptop certificate "
            "problem: %s",
            e,
        )


def _pair_commitment(cert_sha256: str, laptop_nonce: bytes) -> str:
    return hashlib.sha256(
        PAIR_COMMIT_LABEL + bytes.fromhex(cert_sha256) + laptop_nonce
    ).hexdigest()


def _pair_check_code(cert_sha256: str, laptop_nonce: bytes, phone_nonce: bytes) -> str:
    digest = hashlib.sha256(
        PAIR_CODE_LABEL + bytes.fromhex(cert_sha256) + laptop_nonce + phone_nonce
    ).digest()

    # First 4 bytes, big-endian, so the phone can do the same with a
    # plain int.
    return f"{int.from_bytes(digest[:4], 'big') % 1_000_000:06d}"


def _raise_if_source_locked(source: str) -> None:
    """Refuse a source that the S4 limits have locked."""

    with _pairing_security_lock:

        now = _utcnow()

        entry = _pairing_sources.get(source)

        if entry is None or entry["locked_until"] is None:
            return

        if now < entry["locked_until"]:
            remaining_seconds = max(
                1, int((entry["locked_until"] - now).total_seconds())
            )

            raise CodedHTTPException(
                status_code=429,
                code="pairing_locked",
                detail=(
                    "Too many wrong pairing codes from this phone. "
                    f"Try again in about {remaining_seconds} seconds."
                ),
            )

        del _pairing_sources[source]


def _record_pairing_failure(source: str) -> bool:
    """Count a wrong check code for this source. True if now locked."""

    with _pairing_security_lock:

        now = _utcnow()

        _prune_pairing_sources(now)

        entry = _pairing_sources.get(source)

        if entry is None:
            entry = {"fails": 0, "last_fail": now, "locked_until": None}
            _pairing_sources[source] = entry

        entry["fails"] += 1
        entry["last_fail"] = now

        if entry["fails"] >= PAIRING_MAX_ATTEMPTS:
            entry["locked_until"] = now + PAIRING_LOCKOUT_DURATION
            entry["fails"] = 0

            logger.warning("Pairing locked for one source for 2 minutes.")

            return True

        return False


def _pair_session_ended_error() -> CodedHTTPException:
    return CodedHTTPException(
        status_code=400,
        code="pairing_session_ended",
        detail="This pairing request has ended. Start pairing again on the phone.",
    )


def _get_live_pair_session(session_id: str, source: str) -> dict:
    """The current session if it matches. Caller holds _pair_session_lock."""

    global _pair_session

    session = _pair_session

    if session is None:
        raise _pair_session_ended_error()

    if _utcnow() >= session["expires"]:
        _pair_session = None
        raise _pair_session_ended_error()

    if not secrets.compare_digest(str(session_id), session["id"]):
        raise _pair_session_ended_error()

    if session["source"] != source:
        raise _pair_session_ended_error()

    return session


def check_pairing_session_attempt(session_id: str, code: str, source: str) -> None:
    """Validate and atomically claim one check-code pairing session."""

    global _pair_session

    _raise_if_source_locked(source)

    with _pair_session_lock:

        session = _get_live_pair_session(session_id, source)

        if session["code"] is None:
            raise _pair_session_ended_error()

        if session.get("in_progress"):
            raise CodedHTTPException(
                status_code=409,
                code="pairing_in_progress",
                detail="This pairing request is already being completed. Please wait.",
            )

        if secrets.compare_digest(str(code), session["code"]):
            session["in_progress"] = True
            logger.info("Valid check code submitted; pairing session claimed.")
            return

        session["wrong"] += 1

        session_over = session["wrong"] >= PAIR_SESSION_MAX_WRONG

        if session_over:
            _pair_session = None

    logger.warning("Failed check-code attempt.")

    if _record_pairing_failure(source):
        raise CodedHTTPException(
            status_code=429,
            code="pairing_locked",
            detail=(
                "Too many wrong pairing codes from this phone. "
                "Pairing is locked on this phone for 2 minutes."
            ),
        )

    if session_over:
        raise _pair_session_ended_error()

    # Package A: the phone must be able to tell an ordinary wrong code
    # from any other 400 without matching on the message text.
    raise CodedHTTPException(
        status_code=400,
        code="pairing_code_invalid",
        detail="Invalid pairing code",
    )


def _end_pair_session(session_id: str) -> None:

    global _pair_session

    with _pair_session_lock:
        if _pair_session is not None and secrets.compare_digest(
            str(session_id), _pair_session["id"]
        ):
            _pair_session = None


def _release_pairing_session_claim(session_id: str) -> None:
    """Make a retryable claim available, unless the session has expired."""
    global _pair_session

    with _pair_session_lock:
        session = _pair_session
        if session is None or not secrets.compare_digest(
            str(session_id), session["id"]
        ):
            return
        if _utcnow() >= session["expires"]:
            _pair_session = None
            return
        session["in_progress"] = False


def _pairing_session_transaction(endpoint):
    """Claim a session and clean up its claim after the transaction stops."""
    @wraps(endpoint)
    def wrapped(pair_req, request, db):
        if not pair_req.session_id:
            return endpoint(pair_req, request, db)

        session_id = pair_req.session_id
        # A competing request must never clean up the first request's claim.
        check_pairing_session_attempt(
            session_id, pair_req.pairing_code, pairing_source(request)
        )
        succeeded = False
        try:
            response = endpoint(pair_req, request, db)
            succeeded = True
            return response
        finally:
            if not succeeded:
                # Decision 29 / Package A: no failure outcome is allowed
                # to leave the claim retryable from an HTTP response. A
                # busy or uncoded 409, an invalid code, a recovery
                # refusal and a registration conflict all end the
                # attempt; the phone must start a new pairing.
                _end_pair_session(session_id)

    return wrapped


class PairingRecovery:
    """Runs one recovery-aware pairing or Resume with account authority.

    Every intent is recorded before the corresponding side effect. A failed
    intent stops the flow; no state-changing step is retried automatically.
    """

    def __init__(self, client, attempt: dict, work: str, phase: str):
        self.client = client
        self.attempt_id = str(attempt["attempt_id"])
        self.device_id = attempt.get("device_id")
        self.work = work
        self.phase = phase
        self.expires_at = attempt.get("expires_at")

    @classmethod
    def begin(cls, access_token: str, device_id: str, session_id: str, recovery: dict):
        client = pairing_recovery.AccountRecoveryClient(ONLINE_BACKEND_URL, access_token)
        try:
            created = client.create_attempt(
                device_id=device_id,
                pairing_session_id=session_id,
                phone_device_id=recovery["phone_device_id"],
                phone_secret=recovery["attempt_secret"],
                client_version=recovery.get("client_version"),
                replace_attempt_id=recovery.get("replace_attempt_id"),
            )
        except pairing_recovery.RecoveryUnsupported:
            return None
        except pairing_recovery.RecoveryError as exc:
            raise _recovery_stopped(exc, "attempt start")
        work = created.get("initial_work_token")
        if not work:
            # An idempotent retry must not be given a second initial token.
            raise CodedHTTPException(
                status_code=409,
                code="recovery_already_started",
                detail=(
                    "This pairing was already recorded. Open the app and tap "
                    "Resume pairing to continue."
                ),
            )
        instance = cls(client, {**created, "device_id": device_id}, work, "initial")
        _save_recovery_local(instance.attempt_id, device_id)
        _save_recovery_display(instance.attempt_id, instance.expires_at, "waiting")
        return instance

    def intent(self, step: str, evidence=None) -> str:
        key = pairing_recovery.new_step_key()
        try:
            self.client.intent(self.attempt_id, step, key, evidence or {}, self.work)
        except pairing_recovery.RecoveryError as exc:
            raise _recovery_stopped(exc, step)
        return key

    def complete(self, step: str, key: str, evidence=None):
        try:
            return self.client.complete(
                self.attempt_id, step, key, evidence or {}, self.work
            )
        except pairing_recovery.RecoveryError as exc:
            raise _recovery_stopped(exc, step)

    def perform(self, step: str, key: str) -> dict:
        try:
            return self.client.perform(self.attempt_id, step, key, self.work)
        except pairing_recovery.RecoveryError as exc:
            raise _recovery_stopped(exc, step)

    def verify(self, step: str, token_sha256: str | None = None) -> dict:
        try:
            return self.client.verify(
                self.attempt_id, step, self.work, token_sha256
            )
        except pairing_recovery.RecoveryError as exc:
            raise _recovery_stopped(exc, step)

    def finish(self):
        key = self.intent(pairing_recovery.STEP_COMPLETED)
        self.complete(pairing_recovery.STEP_COMPLETED, key)
        clear_recovery_local()


_RECOVERY_CODES = {
    "recovery_already_started",
    "recovery_attempt_pending",
    "recovery_secret_mismatch",
    "recovery_superseded",
    "recovery_device_revoked",
    "recovery_step_not_verified",
    "recovery_step_key_stale",
    "recovery_step_already_performed",
    "recovery_unreachable",
}


def _recovery_stopped(exc, step: str | None = None) -> CodedHTTPException:
    """Map a recovery failure to a calm, non-success response.

    The laptop's log is the only durable record of why an account-side
    recovery call failed: the machine code survives, but the account's status
    line, the step it stopped at, and whether the outcome was ever
    established do not all reach the log otherwise. Telling an abandoned
    call the account is still executing from a definite refusal is what
    decides whether Resume pairing can simply continue, so those are written
    here. The account's message and the work authorization are not.
    """
    code = exc.code if exc.code in _RECOVERY_CODES else "recovery_unknown"
    if isinstance(exc, pairing_recovery.RecoveryUnsupported):
        code = "recovery_unsupported"
    cause = getattr(exc, "cause", "") or ""
    logger.warning(
        "Account recovery stopped at %s: account returned status %s "
        "(code %s, outcome %s) after %.1fs%s; the pairing was not confirmed.",
        step or "attempt start",
        exc.status_code,
        code,
        "unknown" if exc.unknown else "refused",
        getattr(exc, "elapsed", 0.0) or 0.0,
        f", transport {cause}" if cause else "",
    )
    return CodedHTTPException(
        status_code=503 if exc.unknown else 409,
        code=code,
        detail=(
            exc.detail
            or "Pairing recovery could not be confirmed. Open the app and "
            "tap Resume pairing to check what completed."
        ),
    )


def _save_recovery_local(attempt_id: str, device_id: str, **extra) -> None:
    try:
        existing = load_recovery_local() or {}
        payload = {
            "attempt_id": attempt_id,
            "laptop_device_id": device_id,
            "created_at": existing.get("created_at") or _utcnow().isoformat(),
        }
        payload.update({key: value for key, value in extra.items() if value is not None})
        _write_secret(RECOVERY_STATE_FILE, json.dumps(payload))
    except Exception as exc:
        logger.warning("Could not save the local recovery record: %s", exc)


def load_recovery_local() -> dict | None:
    try:
        raw = _read_secret(RECOVERY_STATE_FILE)
        if not raw:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("attempt_id"):
            return None
        return data
    except Exception as exc:
        logger.warning("Could not read the local recovery record: %s", exc)
        return None


def _save_recovery_display(
    attempt_id: str | None,
    expires_at=None,
    state: str = "waiting",
    last_checked=None,
) -> None:
    """Write the display-only copy. Never read for authorization."""
    payload = {
        "attempt_id": attempt_id,
        "state": state,
        "expires_at": (
            expires_at.isoformat()
            if hasattr(expires_at, "isoformat")
            else expires_at
        ),
        "last_checked_at": (
            last_checked.isoformat()
            if hasattr(last_checked, "isoformat")
            else last_checked
        ),
    }
    try:
        if attempt_id is None:
            if os.path.exists(RECOVERY_DISPLAY_FILE):
                os.remove(RECOVERY_DISPLAY_FILE)
        else:
            _write_secret(RECOVERY_DISPLAY_FILE, json.dumps(payload))
    except Exception as exc:
        logger.warning("Could not update the recovery display: %s", exc)


def load_recovery_display() -> dict | None:
    try:
        raw = _read_secret(RECOVERY_DISPLAY_FILE)
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def clear_recovery_local() -> None:
    for path in (RECOVERY_STATE_FILE, RECOVERY_DISPLAY_FILE):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path, exc)


def refresh_recovery_display_on_startup() -> None:
    """Read-only summary refresh. Never resumes or changes account state."""
    record = load_recovery_local()
    if not record:
        return
    attempt_id = record.get("attempt_id")
    device_id = record.get("laptop_device_id") or get_persisted_device_id()
    token = _online_user_token
    if not token or not device_id:
        _save_recovery_display(attempt_id, None, "account_unavailable", _utcnow())
        return
    client = pairing_recovery.AccountRecoveryClient(ONLINE_BACKEND_URL, token)
    try:
        summary = client.summary(attempt_id, device_id)
    except pairing_recovery.RecoveryError as exc:
        if exc.status_code == 404:
            clear_recovery_local()
            return
        _save_recovery_display(attempt_id, None, "unknown", _utcnow())
        return
    state = summary.get("state") or "unknown"
    if state in ("completed", "cancelled", "expired", "invalid"):
        clear_recovery_local()
        return
    _save_recovery_display(attempt_id, summary.get("expires_at"), state, _utcnow())


def _current_check_code_text() -> Optional[str]:
    """Tray text for the live check code, or None."""

    with _pair_session_lock:
        session = _pair_session

        if (
            session is None
            or session["code"] is None
            or _utcnow() >= session["expires"]
        ):
            return None

        return (
            f"Pairing request from {session['source']}.\n"
            "Type this check code on the phone:\n\n"
            f"    {session['code']}"
        )


def _show_check_code_popup(code: str, source: str) -> None:
    """Show the check code on the laptop screen, one window at a time."""

    global _pair_popup_open

    if _pair_popup_open:
        # The tray's Show pairing code always has the newest code.
        return

    _pair_popup_open = True

    message = (
        f"A phone at {source} wants to pair with this laptop.\n\n"
        "Type this check code on the phone:\n\n"
        f"    {code}\n\n"
        "If you did not start pairing, ignore this. If the phone says the "
        "code does not match, open Show pairing code in the tray for the "
        "newest code."
    )

    def worker():
        global _pair_popup_open

        try:
            import ctypes

            # Information icon, always on top, brought to the front.
            ctypes.windll.user32.MessageBoxW(
                0,
                message,
                "J-Cloud - Check code",
                0x00000040 | 0x00040000 | 0x00010000,
            )

        except Exception as e:
            # Never log the code itself.
            logger.error("Could not display the check code: %s", e)

        finally:
            _pair_popup_open = False

    threading.Thread(target=worker, daemon=True).start()


# =========================================================
# Device Pairing
# =========================================================


def try_pair_device(
    db: Session,
    user: UserModel,
    device_name: Optional[str],
    device_token: Optional[str],
    allow_account_transfer: bool = False,
) -> Optional[DeviceModel]:
    """
    Binds a device token to a user.

    Returns the DeviceModel so that the session
    can be linked to the device and later revoked.
    """

    if not device_token:
        return None

    existing = (
        db.query(DeviceModel).filter(DeviceModel.device_token == device_token).first()
    )

    # -----------------------------------------------------
    # New device
    # -----------------------------------------------------

    if existing is None:

        new_device = DeviceModel(
            device_name=(device_name or "Unnamed device"),
            device_token=device_token,
            user_id=user.id,
        )

        db.add(new_device)

        db.commit()

        db.refresh(new_device)

        logger.info(
            "New device paired: '%s' for user '%s'",
            new_device.device_name,
            user.username,
        )

        return new_device

    # -----------------------------------------------------
    # Device was revoked. A different account may reclaim it only through
    # the fully authorized online pairing flow.
    # -----------------------------------------------------
    if (
        not existing.is_active
        and existing.user_id != user.id
        and not allow_account_transfer
    ):
        logger.warning(
            "Revoked device transfer blocked without full pairing authorization "
            "(device_id=%s).",
            existing.id,
        )
        raise HTTPException(
            status_code=403,
            detail=("This device is already paired " "to a different account."),
        )

    # -----------------------------------------------------

    if not existing.is_active:

        logger.info(
            "Reactivating previously revoked local "
            "device_id=%s for user='%s' after "
            "successful online verification.",
            existing.id,
            user.username,
        )

        # Ownership changes and same-owner reactivation must not revive
        # authentication issued for this device's previous relationship.
        db.query(SessionModel).filter(SessionModel.device_id == existing.id).delete(
            synchronize_session=False
        )

        existing.is_active = True

        existing.user_id = user.id

        existing.device_name = device_name or existing.device_name or "Unnamed device"

        db.commit()
        db.refresh(existing)

        return existing

    # -----------------------------------------------------
    # Device belongs to another account (and is active)
    # Only the full pairing flow may set allow_account_transfer, and only
    # after the online backend has registered this device to the new account
    # and issued it a fresh device session. Other local registration callers
    # retain the cross-account ownership check.
    if existing.user_id != user.id and allow_account_transfer:
        logger.warning(
            "Transferring locally active device_id=%s to user='%s' after "
            "successful online registration and device-session issuance.",
            existing.id,
            user.username,
        )

        db.query(SessionModel).filter(SessionModel.device_id == existing.id).delete(
            synchronize_session=False
        )
        existing.user_id = user.id
        existing.device_name = device_name or existing.device_name or "Unnamed device"
        db.commit()
        db.refresh(existing)
        return existing

    # Device belongs to another account (and is active)
    # -----------------------------------------------------

    if existing.user_id != user.id:

        logger.warning(
            "Device token reuse across accounts blocked " "(device_id=%s).", existing.id
        )

        raise HTTPException(
            status_code=403,
            detail=("This device is already paired " "to a different account."),
        )

    # -----------------------------------------------------
    # Update device name if necessary
    # -----------------------------------------------------

    if device_name and existing.device_name != device_name:

        existing.device_name = device_name

        db.commit()

    return existing


# =========================================================
# Session Tokens
# =========================================================

SESSION_LIFETIME = timedelta(days=30)


def issue_session(db: Session, user_id: int, device_id: Optional[int] = None) -> str:

    token = secrets.token_urlsafe(32)

    session = SessionModel(
        token=token,
        user_id=user_id,
        device_id=device_id,
        expires_at=(_utcnow() + SESSION_LIFETIME),
    )

    db.add(session)

    db.commit()

    return token


def require_auth(
    request: Request,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> UserModel:
    global _last_refresh_failure

    # D54b: request is needed by the outage fallback below, which
    # calls is_remote_cloudflare_request(request). Without it a slow
    # online backend turned into a NameError and a 500.

    # -----------------------------------------------------
    # Local session authentication
    # -----------------------------------------------------

    if not authorization or not authorization.startswith("Bearer "):

        raise HTTPException(
            status_code=401, detail=("Missing or malformed " "Authorization header.")
        )

    token = authorization.removeprefix("Bearer ").strip()

    session = db.query(SessionModel).filter(SessionModel.token == token).first()

    if not session:

        logger.warning("Rejected request with " "invalid/unknown token.")

        raise HTTPException(
            status_code=401, detail=("Invalid or expired " "session token.")
        )

    # -----------------------------------------------------
    # Session expiration
    # -----------------------------------------------------

    if session.expires_at < _utcnow():

        db.delete(session)
        db.commit()

        logger.info("Session expired for user_id=%s", session.user_id)

        raise HTTPException(
            status_code=401, detail=("Session expired. " "Please log in again.")
        )

    # -----------------------------------------------------
    # Device authentication + online revocation check
    # -----------------------------------------------------

    if session.device_id is not None:

        device = (
            db.query(DeviceModel).filter(DeviceModel.id == session.device_id).first()
        )

        # Local device must exist and be active.
        if device is None or not device.is_active:

            logger.warning(
                "Rejected session for revoked " "or missing device_id=%s",
                session.device_id,
            )

            db.delete(session)
            db.commit()

            raise HTTPException(
                status_code=401,
                detail=(
                    "This device has been revoked. " "Please pair the laptop again."
                ),
            )

        # -------------------------------------------------
        # Check device status with Online Backend
        # -------------------------------------------------

        device_id = device.device_token

        # Request classification is computed once. Only a LAN request may
        # use the persisted last-verified offline fallback; remote (Quick
        # Tunnel) and relay requests keep their existing strict/budgeted
        # paths unchanged.
        is_relay_request = bool(request.headers.get("X-JCloud-Relay"))
        is_remote_request = is_remote_cloudflare_request(request)
        is_lan_request = not is_remote_request and not is_relay_request

        used_last_verified_fallback = False
        verified_online = False
        request.state.online_signin = "ok"

        if not _online_user_token:

            logger.warning(
                "Cannot verify online device status: " "no online access token."
            )

            if is_lan_request and _last_verified_device_active(device_id):

                logger.info(
                    "No online access token; allowing LAN access on the "
                    "persisted last-verified ACTIVE verdict for device_id=%s.",
                    device_id,
                )

                _mark_device_status_offline_retry(device_id)
                request.state.online_signin = "unavailable"
                used_last_verified_fallback = True
                online_status = "active"

            else:

                raise CodedHTTPException(
                    status_code=503,
                    code="laptop_signin_unavailable",
                    detail=(
                        "This laptop couldn't confirm its J-Cloud sign-in right "
                        "now. Your phone pairing is intact; please try again in a "
                        "moment."
                    ),
                )

        else:

            # -------------------------------------------------
            # D56: a LAN request must not wait on the online backend
            # on EVERY request. Each verification costs up to 10s when
            # the online backend is slow (twice that when the access
            # token needs a refresh), which blew past the phone's 15s
            # request timeout and produced "TimeoutException" and
            # "Connection closed before full header" errors in the app.
            #
            # A local request therefore skips the synchronous online
            # re-check while a fresh cached ACTIVE verdict exists for
            # its device - the same grace the outage fallback below
            # already grants. It pays the online round trip at most
            # once per DEVICE_STATUS_GRACE_SECONDS.
            #
            # A remote request keeps the strict rule: verified against
            # the online backend on every request, never granted
            # grace. A stale cache can never promote a revoked device,
            # because a non-active verdict is still handled exactly
            # as before whenever the check does run.
            # -------------------------------------------------

            # Relay traffic (X-JCloud-Relay) is tunneled through the laptop's
            # own relay client — it's local traffic, not public internet.
            # Grant it the same cached-status grace as LAN requests.
            skip_online_status_check = (
                _cached_device_status(device_id) == "active"
                and (not is_remote_request or is_relay_request)
            )

            _lan_status_done = False

            try:

                if skip_online_status_check:

                    logger.debug(
                        "Online device status re-check skipped on fresh cached "
                        "ACTIVE verdict for device_id=%s.",
                        device_id,
                    )

                    online_status = "active"

                elif (
                    is_lan_request
                    and _device_status_offline_retry_active(device_id)
                    and _last_verified_device_active(device_id)
                ):

                    logger.info(
                        "Online verification in the offline retry window; "
                        "using the last-verified ACTIVE verdict for device_id=%s.",
                        device_id,
                    )

                    request.state.online_signin = "unavailable"
                    used_last_verified_fallback = True
                    online_status = "active"

                elif (
                    is_lan_request or is_relay_request
                ) and _last_verified_device_active(device_id):

                    logger.info(
                        "LAN access on the last-verified ACTIVE verdict; "
                        "checking online in the background for device_id=%s.",
                        device_id,
                    )

                    # Stale-while-revalidate: allow now and run one bounded
                    # background verification. No persisted timestamp is
                    # extended here; only a real online ACTIVE answer does.
                    _start_or_join_device_status_verification(device_id)
                    online_status = "active"
                    _lan_status_done = True

                else:

                    # -------------------------------------------------
                    # LAN single-flight online verification.
                    # A LAN request starts or joins one bounded
                    # background check for this device instead of each
                    # request repeating the online round trip. The
                    # result is applied to cache/revocation state once
                    # and shared by every waiter.
                    # Remote requests keep the existing direct online check.
                    # Relay requests use the same bounded background
                    # verification as LAN requests (they are tunneled
                    # through the laptop's own relay client).
                    # -------------------------------------------------

                    if is_lan_request or is_relay_request:

                        entry = _start_or_join_device_status_verification(device_id)

                        entry["event"].wait(
                            LAN_DEVICE_STATUS_VERIFY_DEADLINE_SECONDS
                        )

                        if not entry.get("applied"):

                            _expire_device_status_verification(device_id, entry)

                            entry["event"].wait(
                                LAN_DEVICE_STATUS_VERIFY_DEADLINE_SECONDS
                            )

                        outcome = entry.get("outcome")
                        code = entry.get("code")
                        status = entry.get("status")

                        if outcome == "ok":

                            online_status = "active"
                            verified_online = True
                            _lan_status_done = True

                        elif outcome == "revoked":

                            online_status = status or "revoked"
                            _lan_status_done = True

                        else:

                            # unavailable / refresh_refused: fall back to
                            # the last-verified ACTIVE verdict when it
                            # exists, else fail closed.

                            if _last_verified_device_active(device_id):

                                logger.info(
                                    "Device status verification returned %s; "
                                    "allowing access on the last-verified ACTIVE "
                                    "verdict for device_id=%s.",
                                    outcome,
                                    device_id,
                                )

                                _mark_device_status_offline_retry(device_id)
                                request.state.online_signin = "unavailable"
                                used_last_verified_fallback = True
                                online_status = "active"
                                verified_online = False

                            else:

                                logger.warning(
                                    "Device status verification returned %s for "
                                    "device_id=%s.", outcome, device_id
                                )

                                raise CodedHTTPException(
                                    status_code=503,
                                    code=code or "laptop_signin_unavailable",
                                    detail=(
                                        "This laptop couldn't confirm its J-Cloud "
                                        "sign-in right now. Your phone pairing is "
                                        "intact; check the laptop's internet "
                                        "connection and try again."
                                    ),
                                )

                    else:

                        status_timeout = 10

                        status_response = requests.get(
                            f"{ONLINE_BACKEND_URL}/api/v1/devices/" f"{device_id}/status",
                            headers={"Authorization": f"Bearer {_online_user_token}"},
                            timeout=status_timeout,
                        )

                    # ---------------------------------------------
                    # Access token expired → refresh and retry
                    # ---------------------------------------------

                    if (
                        not is_lan_request
                        and status_response is not None
                        and status_response.status_code == 401
                    ):

                        logger.info(
                            "Online access token expired while "
                            "checking device status. Refreshing..."
                        )

                        refreshed = False
                        refresh_status = None

                        if is_lan_request:

                            # Clear the shared failure marker so a retryable
                            # outcome (transport error, timeout, lock wait,
                            # 5xx) can be told apart from a definitive
                            # 401/403 refusal.
                            _last_refresh_failure = None

                            refreshed = refresh_online_access_token(
                                timeout=LAN_DEVICE_STATUS_REFRESH_TIMEOUT
                            )

                            if _last_refresh_failure is not None:
                                refresh_status = _last_refresh_failure[0]

                        else:

                            refreshed = refresh_online_access_token()

                        if not refreshed:

                            if (
                                is_lan_request
                                and refresh_status not in (401, 403)
                                and _last_verified_device_active(device_id)
                            ):

                                logger.info(
                                    "LAN token refresh got no definitive "
                                    "answer; allowing LAN access on the "
                                    "last-verified ACTIVE verdict for device_id=%s.",
                                    device_id,
                                )

                                _mark_device_status_offline_retry(device_id)
                                request.state.online_signin = "unavailable"
                                used_last_verified_fallback = True
                                online_status = "active"

                            else:

                                if is_lan_request and refresh_status in (401, 403):
                                    # A definitive refresh refusal is an explicit
                                    # verdict: drop the persisted ACTIVE record
                                    # so a later no-token LAN request cannot
                                    # fall back to it.
                                    _clear_device_status(device_id)

                                logger.warning(
                                    "Unable to refresh online access "
                                    "token while checking device status."
                                )

                                raise CodedHTTPException(
                                    status_code=503,
                                    code="laptop_signin_unavailable",
                                    detail=(
                                        "This laptop couldn't renew its J-Cloud "
                                        "sign-in right now. Your phone pairing is "
                                        "intact; check the laptop's internet connection "
                                        "and try again."
                                    ),
                                )

                        else:

                            status_response = requests.get(
                                f"{ONLINE_BACKEND_URL}/api/v1/devices/" f"{device_id}/status",
                                headers={"Authorization": f"Bearer {_online_user_token}"},
                                timeout=status_timeout,
                            )

                    # ---------------------------------------------
                    # Online backend must successfully verify device
                    # ---------------------------------------------

                    if not used_last_verified_fallback and not _lan_status_done:

                        if status_response.status_code == 404:
                            # Device not found - account deleted or device revoked
                            logger.warning(
                                "Online device not found (404): account deleted or device revoked for device_id=%s",
                                device_id,
                            )
                            _clear_device_status(device_id)
                            device.is_active = False
                            db.query(SessionModel).filter(
                                SessionModel.device_id == device.id
                            ).delete(synchronize_session=False)
                            db.commit()
                            raise HTTPException(
                                status_code=401,
                                detail=(
                                    "This device has been revoked. " "Please pair the laptop again."
                                ),
                            )

                        if status_response.status_code != 200:

                            if (
                                is_lan_request
                                and status_response.status_code >= 500
                                and _last_verified_device_active(device_id)
                            ):

                                logger.info(
                                    "Online backend unavailable (HTTP %s); "
                                    "allowing LAN access on the last-verified "
                                    "ACTIVE verdict for device_id=%s.",
                                    status_response.status_code,
                                    device_id,
                                )

                                _mark_device_status_offline_retry(device_id)
                                request.state.online_signin = "unavailable"
                                used_last_verified_fallback = True
                                online_status = "active"

                            else:

                                logger.warning(
                                    "Online device status check failed: " "%s - %s",
                                    status_response.status_code,
                                    status_response.text,
                                )

                                raise CodedHTTPException(
                                    status_code=503,
                                    code="online_error",
                                    detail=(
                                        "J-Cloud online couldn't confirm this phone right now. Try "
                                        "again in a moment."
                                    ),
                                )

                        else:

                            online_device = status_response.json()

                            online_status = online_device.get("status")
                            verified_online = True

                # -------------------------------------------------
                # Device has been revoked online
                # -------------------------------------------------

                if not used_last_verified_fallback:

                    if online_status != "active":

                        # ---------------------------------------------
                        # Explicit non-active verdict: drop any cached
                        # ACTIVE for this device so a later outage can
                        # never resurrect it.
                        # ---------------------------------------------

                        _clear_device_status(device_id)

                        logger.warning(
                            "ONLINE DEVICE REVOCATION DETECTED: " "device_id=%s status=%s",
                            device_id,
                            online_status,
                        )

                        # Disable the local device.
                        device.is_active = False

                        # Delete all local sessions for this device.
                        db.query(SessionModel).filter(
                            SessionModel.device_id == device.id
                        ).delete(synchronize_session=False)

                        db.commit()

                        raise HTTPException(
                            status_code=401,
                            detail=(
                                "This device has been revoked. " "Please pair the laptop again."
                            ),
                        )

                    # ---------------------------------------------
                    # Explicit ACTIVE: remember it so a subsequent
                    # transient outage can be bridged for LAN access.
                    # Only a real online verification refreshes the
                    # in-memory grace and the persisted record: a cache
                    # skip or an offline fallback must never extend the
                    # last-verified age cap.
                    # ---------------------------------------------

                    if online_status == "active" and verified_online:

                        _cache_device_status(device_id, online_status)
                        request.state.online_signin = "ok"

            except requests.RequestException as e:

                logger.warning(
                    "Could not reach Online Control Backend "
                    "while verifying device status: %s",
                    e,
                )

                # ---------------------------------------------
                # Network failure only.
                #
                # A remote request never receives grace: it must be
                # verified against the online backend every time.
                #
                # A LAN request may continue when a fresh-enough
                # persisted ACTIVE verdict exists for THIS device; it
                # then continues through the session-user and
                # active-pairing checks below instead of returning
                # early. Relay keeps its existing fresh in-memory grace
                # path unchanged.
                # ---------------------------------------------

                if is_lan_request and _last_verified_device_active(device_id):

                    logger.info(
                        "Online backend unreachable; allowing LAN access "
                        "on the persisted last-verified ACTIVE verdict "
                        "for device_id=%s.",
                        device_id,
                    )

                    _mark_device_status_offline_retry(device_id)
                    request.state.online_signin = "unavailable"
                    used_last_verified_fallback = True
                    online_status = "active"

                elif (
                    (not is_remote_request or is_relay_request)
                    and _cached_device_status(device_id) == "active"
                ):

                    logger.info(
                        "Online backend unreachable; allowing %s access "
                        "on cached device status for device_id=%s.",
                        "relay" if is_relay_request else "LAN",
                        device_id,
                    )

                    user = (
                        db.query(UserModel).filter(UserModel.id == session.user_id).first()
                    )

                    if user:

                        return user

                    raise CodedHTTPException(
                        status_code=503,
                        code="online_unreachable",
                        detail=(
                            "The laptop couldn't reach J-Cloud online to confirm this "
                            "phone. Check the laptop's internet connection and try again."
                        ),
                    )

                else:

                    # Fail closed.
                    raise CodedHTTPException(
                        status_code=503,
                        code="online_unreachable",
                        detail=(
                            "The laptop couldn't reach J-Cloud online to confirm this "
                            "phone. Check the laptop's internet connection and try again."
                        ),
                    )

    # -----------------------------------------------------
    # Find session user
    # -----------------------------------------------------

    user = db.query(UserModel).filter(UserModel.id == session.user_id).first()

    if not user:

        db.delete(session)
        db.commit()

        raise HTTPException(status_code=401, detail=("Session user no longer exists."))

    # -----------------------------------------------------
    # Single-account enforcement.
    #
    # This laptop serves ONE paired online account at a time.
    # A session belonging to a superseded account must not run
    # under the currently paired account's online token, or one
    # user's files and daily quota would be evaluated and metered
    # against another's account.
    #
    # The active pairing is recorded at pair time. When it exists
    # and disagrees with this session, refuse the request and drop
    # the stale session so the phone is prompted to pair again.
    #
    # If no pairing state exists (older installs, or a failed
    # write at pair time), we do NOT block: we fall back to the
    # previous behaviour rather than locking the user out.
    # -----------------------------------------------------

    active_paired_user_id = load_active_pairing()

    if active_paired_user_id is not None and active_paired_user_id != user.id:

        logger.warning(
            "Rejected session for superseded account: "
            "session user_id=%s, active paired user_id=%s.",
            user.id,
            active_paired_user_id,
        )

        db.delete(session)
        db.commit()

        raise HTTPException(
            status_code=401,
            detail=(
                "This laptop is now paired to a different account. "
                "Please pair again."
            ),
        )

    return user


def is_remote_cloudflare_request(request: Request) -> bool:
    """
    Decide whether a request should be treated as REMOTE access.

    The socket peer is the authoritative signal; Cloudflare
    headers are only consulted for loopback traffic, because
    cloudflared forwards genuine Quick Tunnel requests to this
    process over loopback.

        loopback peer  -> remote ONLY with a Cloudflare header
        private peer   -> local, headers ignored entirely
        anything else  -> remote (directly reachable client)

    A LAN client can therefore never promote itself to remote by
    injecting CF-Ray or CF-Connecting-IP: private peers are
    classified before the headers are even read.

    The peer is resolved with the standard-library ipaddress
    module so IPv4 and IPv6 are handled uniformly.

    If the peer cannot be determined or parsed, the request is
    treated as REMOTE. Failing closed here means an unreadable
    peer keeps the Premium requirement in place rather than
    silently granting local access.
    """

    peer = getattr(request.client, "host", None)

    if not peer:
        return True

    try:
        address = ipaddress.ip_address(peer)

    except ValueError:
        # Not a parseable address. Fail closed.
        return True

    # -----------------------------------------------------
    # Case-insensitive header lookup: HTTP header names are
    # case-insensitive, and a client may send any casing.
    # -----------------------------------------------------

    has_cloudflare_header = bool(
        request.headers.get("CF-Ray")
        or request.headers.get("CF-Connecting-IP")
        or request.headers.get("cf-ray")
        or request.headers.get("cf-connecting-ip")
        # R-15: requests forwarded by the laptop's own relay client
        # arrive on loopback (127.0.0.1) exactly like cloudflared's;
        # the relay bridge injects this marker after the request line.
        or request.headers.get("X-JCloud-Relay")
    )

    # -----------------------------------------------------
    # Loopback: the cloudflared forwarding path.
    # -----------------------------------------------------

    if address.is_loopback:
        return has_cloudflare_header

    # -----------------------------------------------------
    # Private / LAN range: always local, whatever headers
    # the client supplied.
    # -----------------------------------------------------

    if address.is_private:
        return False

    # -----------------------------------------------------
    # Anything else is a directly reachable client.
    # -----------------------------------------------------

    return True


# =========================================================
# Cloudflare Quick Tunnel Manager
# =========================================================

CLOUDFLARED_BINARY = os.path.join(APP_DIR, "cloudflared.exe")

# When frozen (PyInstaller one-folder build), bundled binaries live in
# _internal/ beside the executable, not at the app root. Fall back to that
# location so Quick Tunnel works after install without cloudflared on PATH.
if getattr(sys, "frozen", False):
    _internal_candidate = os.path.join(APP_DIR, "_internal", "cloudflared.exe")
    if os.path.exists(_internal_candidate):
        CLOUDFLARED_BINARY = _internal_candidate

# Set when cloudflared is absent, so the tray can say WHY remote
# access is unavailable rather than showing a vague status.
_cloudflared_missing = False

_tunnel_process: subprocess.Popen | None = None

_tunnel_url: str | None = None

# Quick Tunnel lifecycle state. _tunnel_lifecycle_lock guards process
# identity, the generation counter, URL publication time and the single
# retry timer/token/backoff. _tunnel_url_lock still guards the URL value.
_tunnel_lifecycle_lock = threading.RLock()
_tunnel_online_url_lock = threading.Lock()
_tunnel_generation = 0
_tunnel_url_published_at: float | None = None
_tunnel_retry_timer: threading.Timer | None = None
_tunnel_retry_token = 0
_tunnel_retry_attempt = 0

_TUNNEL_RETRY_BACKOFF_SECONDS = (5, 15, 60, 120, 300)
_TUNNEL_STABLE_SECONDS = 120.0
_TUNNEL_EXIT_WAIT_SECONDS = 5.0
_TUNNEL_ONLINE_CLEAR_TIMEOUT = 10

# ---------------------------------------------------------
# Device-status grace cache (M4-A3).
#
# In-memory only: it bridges a transient online-backend outage
# for LAN access. It is deliberately NOT persisted, so a process
# restart starts with no grace at all and fails closed until the
# backend can be reached once.
#
# Keyed by device_token. A device's successful verification must
# never authorize a different device.
#
# Only successful "active" verdicts are stored. No tokens, no
# user records, no subscription data.
# ---------------------------------------------------------

DEVICE_STATUS_GRACE_SECONDS = 120

# Owner-approved cap on the persisted last-verified ACTIVE record. A
# record older than this no longer grants LAN offline fallback.
DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS = 7 * 24 * 60 * 60

# After a LAN request falls back to the last-verified ACTIVE verdict,
# later LAN requests reuse it for this long before trying the Online
# Backend again, so an outage does not cost a verification timeout per
# request.
DEVICE_STATUS_OFFLINE_RETRY_SECONDS = 30.0

# Bounded timeouts for LAN online verification so an outage cannot hold
# a LAN request for the old 10 s (twice when the access token needs a
# refresh). Remote and relay requests keep their existing timeout.
LAN_DEVICE_STATUS_VERIFY_TIMEOUT = (2, 4)
LAN_DEVICE_STATUS_REFRESH_TIMEOUT = 4

# Wall-clock budget for one LAN online device-status verification, including
# DNS lookup and token refresh. Request threads never wait longer than this.
LAN_DEVICE_STATUS_VERIFY_DEADLINE_SECONDS = 12.0

# Protected JSON record of the last ONLINE-verified ACTIVE verdict:
# {"device_token", "status", "verified_at", "online_user_id"}.
# Only written after a real backend ACTIVE check, never refreshed by a
# cached grace skip or an offline fallback.
DEVICE_LAST_VERIFIED_FILE = os.path.join(
    USER_DATA_DIR,
    ".device_last_verified",
)

_device_status_cache = {}

_device_status_cache_lock = threading.Lock()

_device_status_offline_retry_until = {}

# Single-flight registry for LAN online device-status verification.
# Keyed by device_token. Each entry holds an Event, outcome, timestamps and a
# generation. The lock is never held across network or database I/O.
_device_status_verifications = {}
_device_status_verifications_lock = threading.Lock()
_device_status_verification_generation = 0


def _online_account_id_from_pairing() -> int | None:
    record = load_pairing_record()
    if not record:
        return None
    value = record.get("online_user_id")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _persist_last_verified_device(device_token: str) -> None:
    try:
        payload = {
            "device_token": device_token,
            "status": "active",
            "verified_at": time.time(),
            "online_user_id": _online_account_id_from_pairing(),
        }
        _write_secret(DEVICE_LAST_VERIFIED_FILE, json.dumps(payload))
    except Exception as e:
        logger.warning("Could not persist last verified device status: %s", e)


def _cache_device_status(device_token: str, status: str) -> None:
    """Record a successful ACTIVE verdict for this device."""

    if status != "active":
        return

    with _device_status_cache_lock:
        _device_status_cache[device_token] = {
            "status": "active",
            "checked_at": time.time(),
        }
        _device_status_offline_retry_until.pop(device_token, None)

    _persist_last_verified_device(device_token)


def _cached_device_status(device_token: str):
    """
    Return "active" while a fresh cached verdict exists, else None.

    An entry older than DEVICE_STATUS_GRACE_SECONDS is treated as
    absent and dropped.
    """

    with _device_status_cache_lock:

        entry = _device_status_cache.get(device_token)

        if not entry:
            return None

        if time.time() - entry["checked_at"] >= DEVICE_STATUS_GRACE_SECONDS:

            _device_status_cache.pop(device_token, None)

            return None

        return "active" if entry["status"] == "active" else None


def _last_verified_device_active(device_token: str) -> bool:
    """Return True when a fresh-enough persisted ACTIVE verdict exists.

    The record must be for this device, status ``active``, bound to the
    current paired online account when both ids are present, and no older
    than DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS. Anything corrupt, missing,
    mismatched or expired fails closed.
    """

    try:
        raw = _read_secret(DEVICE_LAST_VERIFIED_FILE)

        if not raw:
            return False

        data = json.loads(raw)

        if not isinstance(data, dict):
            return False

        if data.get("device_token") != device_token:
            return False

        if data.get("status") != "active":
            return False

        try:
            verified_at = float(data.get("verified_at", 0))
        except (TypeError, ValueError):
            return False

        if verified_at <= 0:
            return False

        age = time.time() - verified_at

        if age < 0:
            return False

        if age >= DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS:
            logger.info(
                "Persisted last-verified device status is older than the "
                "%s s cap; ignoring it for device_id=%s.",
                DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS,
                device_token,
            )
            return False

        stored_online_id = data.get("online_user_id")
        current_online_id = _online_account_id_from_pairing()

        if stored_online_id is not None and current_online_id is not None:
            try:
                if int(stored_online_id) != int(current_online_id):
                    return False
            except (TypeError, ValueError):
                return False

        return True

    except Exception as e:
        logger.warning(
            "Could not read persisted last verified device status: %s", e
        )
        return False


def _remove_persisted_device_status(device_token: str) -> None:
    try:
        raw = _read_secret(DEVICE_LAST_VERIFIED_FILE)

        if raw:
            try:
                data = json.loads(raw)
            except ValueError:
                data = None

            if isinstance(data, dict):
                stored = data.get("device_token")
                if stored is not None and stored != device_token:
                    return

        if os.path.exists(DEVICE_LAST_VERIFIED_FILE):
            os.remove(DEVICE_LAST_VERIFIED_FILE)

    except Exception as e:
        logger.warning(
            "Could not clear persisted last verified device status: %s", e
        )


def _clear_device_status(device_token: str) -> None:
    """Drop any cached or persisted verdict for this device."""

    with _device_status_cache_lock:
        _device_status_cache.pop(device_token, None)
        _device_status_offline_retry_until.pop(device_token, None)

    _remove_persisted_device_status(device_token)


def _device_status_offline_retry_active(device_token: str) -> bool:
    with _device_status_cache_lock:
        until = _device_status_offline_retry_until.get(device_token)
        if not until or time.time() >= until:
            _device_status_offline_retry_until.pop(device_token, None)
            return False
        return True


def _mark_device_status_offline_retry(device_token: str) -> None:
    with _device_status_cache_lock:
        _device_status_offline_retry_until[device_token] = (
            time.time() + DEVICE_STATUS_OFFLINE_RETRY_SECONDS
        )


def _verify_lan_online_device_status(device_id: str, deadline: float | None = None):
    """Run the existing online status sequence for a LAN background check.

    Returns a dict with kind "ok" | "unavailable" | "revoked" |
    "refresh_refused", an optional error code, and optional online status.
    No cache, file or database state is changed here.
    """

    global _last_refresh_failure

    if not _online_user_token:
        return {"kind": "unavailable", "code": "laptop_signin_unavailable"}

    status_url = f"{ONLINE_BACKEND_URL}/api/v1/devices/{device_id}/status"
    status_headers = {"Authorization": f"Bearer {_online_user_token}"}

    try:
        status_response = requests.get(
            status_url,
            headers=status_headers,
            timeout=LAN_DEVICE_STATUS_VERIFY_TIMEOUT,
        )

        if status_response.status_code == 401:
            logger.info(
                "Online access token expired while checking device status. "
                "Refreshing..."
            )

            if deadline is not None and time.monotonic() >= deadline:
                return {"kind": "unavailable", "code": "online_unreachable"}

            _last_refresh_failure = None
            refresh_timeout = LAN_DEVICE_STATUS_REFRESH_TIMEOUT

            if deadline is not None:
                refresh_timeout = max(
                    0.1, min(float(refresh_timeout), deadline - time.monotonic())
                )

            refreshed = refresh_online_access_token(timeout=refresh_timeout)
            refresh_status = (
                _last_refresh_failure[0] if _last_refresh_failure is not None else None
            )

            if not refreshed:
                logger.warning(
                    "Unable to refresh online access token while checking "
                    "device status."
                )
                if refresh_status in (401, 403):
                    return {
                        "kind": "refresh_refused",
                        "code": "laptop_signin_unavailable",
                    }
                return {
                    "kind": "unavailable",
                    "code": "laptop_signin_unavailable",
                }

            if deadline is not None and time.monotonic() >= deadline:
                return {"kind": "unavailable", "code": "online_unreachable"}

            status_response = requests.get(
                status_url,
                headers={"Authorization": f"Bearer {_online_user_token}"},
                timeout=LAN_DEVICE_STATUS_VERIFY_TIMEOUT,
            )

    except requests.RequestException as e:
        logger.warning(
            "Could not reach Online Control Backend while verifying device "
            "status: %s",
            e,
        )
        return {"kind": "unavailable", "code": "online_unreachable"}

    if status_response.status_code == 404:
        logger.warning(
            "Online device not found (404): account deleted or device revoked "
            "for device_id=%s",
            device_id,
        )
        return {"kind": "revoked", "status": "404"}

    if status_response.status_code != 200:
        logger.warning(
            "Online device status check failed: %s - %s",
            status_response.status_code,
            status_response.text,
        )
        return {"kind": "unavailable", "code": "online_error"}

    try:
        online_device = status_response.json()
        online_status = online_device.get("status")
    except Exception:
        logger.warning("Online device status response was not valid JSON.")
        return {"kind": "unavailable", "code": "online_error"}

    if online_status != "active":
        return {"kind": "revoked", "status": online_status}

    return {"kind": "ok"}


def _apply_lan_device_revocation(device_id: str, online_status) -> None:
    """Clear device verdicts and disable the local device and its sessions."""

    _clear_device_status(device_id)

    logger.warning(
        "ONLINE DEVICE REVOCATION DETECTED: device_id=%s status=%s",
        device_id,
        online_status,
    )

    try:
        db = SessionLocal()
        try:
            device = (
                db.query(DeviceModel)
                .filter(DeviceModel.device_token == device_id)
                .first()
            )

            if device is not None:
                device.is_active = False
                db.query(SessionModel).filter(
                    SessionModel.device_id == device.id
                ).delete(synchronize_session=False)
                db.commit()
        finally:
            db.close()
    except Exception:
        logger.exception(
            "Could not deactivate locally revoked device_id=%s", device_id
        )


def _complete_device_status_verification(
    entry: dict,
    outcome: str,
    code: str | None = None,
    status: str | None = None,
) -> bool:
    """Apply one verification outcome once and wake all waiters."""

    device_id = entry["device_id"]

    with _device_status_verifications_lock:
        if entry.get("applied"):
            return False
        if _device_status_verifications.get(device_id) is not entry:
            return False

        entry["applied"] = True
        entry["outcome"] = outcome
        entry["code"] = code
        entry["status"] = status

        timer = entry.get("timer")
        if timer is not None:
            timer.cancel()

    if outcome == "ok":
        _cache_device_status(device_id, "active")
    elif outcome == "revoked":
        _apply_lan_device_revocation(device_id, status)
    elif outcome == "refresh_refused":
        _clear_device_status(device_id)
    else:
        _mark_device_status_offline_retry(device_id)

    with _device_status_verifications_lock:
        if _device_status_verifications.get(device_id) is entry:
            _device_status_verifications.pop(device_id, None)
        entry["event"].set()

    elapsed_ms = (time.monotonic() - entry["started_at"]) * 1000.0
    logger.info(
        "LAN background device verification finished: device_id=%s "
        "outcome=%s elapsed_ms=%.0f",
        device_id,
        outcome,
        elapsed_ms,
    )
    return True


def _expire_device_status_verification(device_id: str, entry: dict) -> None:
    """Mark a verification attempt failed after the wall-clock deadline."""

    with _device_status_verifications_lock:
        if _device_status_verifications.get(device_id) is not entry:
            return
        if entry.get("applied") or entry.get("expired"):
            return
        entry["expired"] = True

    _complete_device_status_verification(
        entry, "unavailable", "online_unreachable", None
    )


def _run_lan_device_status_verification(device_id: str, entry: dict) -> None:
    """Background worker: one bounded online verification for a LAN device."""

    started_at = entry["started_at"]
    deadline = started_at + LAN_DEVICE_STATUS_VERIFY_DEADLINE_SECONDS

    try:
        result = _verify_lan_online_device_status(device_id, deadline=deadline)
    except Exception:
        logger.exception(
            "LAN device status verification failed for device_id=%s", device_id
        )
        result = {"kind": "unavailable", "code": "online_unreachable"}

    if time.monotonic() >= deadline:
        result = {"kind": "unavailable", "code": "online_unreachable"}

    with _device_status_verifications_lock:
        if entry.get("expired") or entry.get("applied"):
            return
        if _device_status_verifications.get(device_id) is not entry:
            return

    _complete_device_status_verification(
        entry,
        result.get("kind", "unavailable"),
        result.get("code"),
        result.get("status"),
    )


def _start_or_join_device_status_verification(device_id: str) -> dict:
    """Return the current in-flight entry, or start one background worker."""

    global _device_status_verification_generation

    start_worker = False

    with _device_status_verifications_lock:
        entry = _device_status_verifications.get(device_id)

        if entry is None:
            _device_status_verification_generation += 1
            entry = {
                "device_id": device_id,
                "event": threading.Event(),
                "outcome": None,
                "code": None,
                "status": None,
                "started_at": time.monotonic(),
                "generation": _device_status_verification_generation,
                "expired": False,
                "applied": False,
                "timer": None,
            }
            _device_status_verifications[device_id] = entry

            timer = threading.Timer(
                LAN_DEVICE_STATUS_VERIFY_DEADLINE_SECONDS,
                _expire_device_status_verification,
                args=(device_id, entry),
            )
            timer.daemon = True
            entry["timer"] = timer
            timer.start()
            start_worker = True

    if start_worker:
        worker = threading.Thread(
            target=_run_lan_device_status_verification,
            args=(device_id, entry),
            name=f"lan-device-status-{device_id}",
            daemon=True,
        )
        worker.start()

    return entry


_online_user_token: str | None = None
_online_refresh_token: str | None = None

# D54: why the most recent online registration failed, as
# (kind, detail). kind is one of: limit, removed, auth,
# unreachable, other. None after a successful registration.
_last_registration_failure: tuple[str, str] | None = None
# P2/P3: why the last laptop token refresh failed: (status, retry_after).
# status 0 means the online backend could not be reached.
_last_refresh_failure: tuple[int, int] | None = None

# ---------------------------------------------------------
# Reactivation state.
#
# True when the Online Backend has told us this laptop was
# removed from the account and must be explicitly reactivated
# before it can register again (the backend answers normal
# registration with 409 in that case). The Flutter app reads
# this from GET /api/v1/system/info and offers the reactivate
# action, which calls POST /api/v1/system/reactivate below.
# ---------------------------------------------------------

_reactivation_required: bool = False


def set_reactivation_required(value: bool) -> None:
    global _reactivation_required

    _reactivation_required = bool(value)


def is_reactivation_required() -> bool:
    return _reactivation_required


# ---------------------------------------------------------
# State files.
#
# Resolved from USER_DATA_DIR so credentials are stored in a
# user-specific location, not in the installation directory.
# This allows standard users to write without elevation and
# ensures data survives application updates/uninstalls.
# ---------------------------------------------------------

ONLINE_TOKEN_FILE = os.path.join(
    USER_DATA_DIR,
    ".online_user_token",
)

REFRESH_TOKEN_FILE = os.path.join(
    USER_DATA_DIR,
    ".online_refresh_token",
)

DEVICE_ID_FILE = os.path.join(
    USER_DATA_DIR,
    ".device_id",
)

# ---------------------------------------------------------
# Pairing state.
#
# Records WHICH local user the laptop is currently paired to.
# This laptop serves ONE online account at a time; when a
# different account pairs, the previous account's sessions are
# invalidated and this file is rewritten. It lets require_auth
# refuse a stale session belonging to a superseded account,
# closing the cross-account metering defect WITHOUT any change
# to the database schema.
#
# Stored beside the token/device files, following the identical
# frozen-aware APP_DIR rule (Batch 4A).
# ---------------------------------------------------------

PAIRING_STATE_FILE = os.path.join(
    USER_DATA_DIR,
    ".pairing_state",
)

# Recovery Step 5 local records. Both are DPAPI-protected on Windows.
# The state record holds only the attempt id and device binding; the display
# copy is rendered for the tray/system status and is NEVER read to authorize
# Resume. The phone secret, ticket, and tokens are never written here.
RECOVERY_STATE_FILE = os.path.join(
    USER_DATA_DIR,
    ".pairing_recovery_state",
)

RECOVERY_DISPLAY_FILE = os.path.join(
    USER_DATA_DIR,
    ".pairing_recovery_display",
)

# ---------------------------------------------------------
# Quick Tunnel Remote Access Mode.
#
# Controls whether the Cloudflare Quick Tunnel starts automatically
# ("automatic") or only when explicitly enabled by the user ("manual").
# Persisted across restarts so the user's preference is respected.
# ---------------------------------------------------------

QUICK_TUNNEL_MODE_FILE = os.path.join(
    USER_DATA_DIR,
    ".quick_tunnel_mode",
)

DEFAULT_QUICK_TUNNEL_MODE = "automatic"  # Preserves existing behaviour for upgrades

VALID_QUICK_TUNNEL_MODES = {"automatic", "manual"}

# ---------------------------------------------------------
# Auto-start preference.
#
# Controls whether the server starts automatically at Windows sign-in.
# Persisted across restarts so the user's preference is respected.
# ---------------------------------------------------------

AUTO_START_FILE = os.path.join(
    USER_DATA_DIR,
    ".auto_start",
)

DEFAULT_AUTO_START = True  # Preserves existing behaviour for upgrades


def load_auto_start() -> bool:
    """Load the user's auto-start preference.

    Returns True if auto-start is enabled, False otherwise.
    Defaults to True for backward compatibility.
    """
    try:
        if os.path.exists(AUTO_START_FILE):
            with open(AUTO_START_FILE, "r", encoding="utf-8") as f:
                value = f.read().strip().lower()
                return value == "enabled"
    except Exception as e:
        logger.warning("Failed to load auto-start preference: %s", e)
    return DEFAULT_AUTO_START


def save_auto_start(enabled: bool) -> bool:
    """Save the user's auto-start preference.

    Returns True on success, False on failure.
    """
    try:
        with open(AUTO_START_FILE, "w", encoding="utf-8") as f:
            f.write("enabled" if enabled else "disabled")
        logger.info("Auto-start preference saved: %s", "enabled" if enabled else "disabled")
        return True
    except Exception as e:
        logger.error("Failed to save auto-start preference: %s", e)
        return False


def get_auto_start() -> bool:
    """Get the current auto-start preference."""
    return load_auto_start()


def load_quick_tunnel_mode() -> str:
    """Load the user's Quick Tunnel mode preference.

    Returns "automatic" or "manual". Defaults to "automatic" for
    backward compatibility with existing installations.
    """
    try:
        if os.path.exists(QUICK_TUNNEL_MODE_FILE):
            with open(QUICK_TUNNEL_MODE_FILE, "r", encoding="utf-8") as f:
                mode = f.read().strip().lower()
                if mode in VALID_QUICK_TUNNEL_MODES:
                    return mode
    except Exception as e:
        logger.warning("Failed to load Quick Tunnel mode: %s", e)
    return DEFAULT_QUICK_TUNNEL_MODE


def save_quick_tunnel_mode(mode: str) -> bool:
    """Save the user's Quick Tunnel mode preference.

    Returns True on success, False on failure.
    """
    mode = mode.strip().lower()
    if mode not in VALID_QUICK_TUNNEL_MODES:
        logger.error("Invalid Quick Tunnel mode: %s", mode)
        return False
    try:
        with open(QUICK_TUNNEL_MODE_FILE, "w", encoding="utf-8") as f:
            f.write(mode)
        logger.info("Quick Tunnel mode saved: %s", mode)
        return True
    except Exception as e:
        logger.error("Failed to save Quick Tunnel mode: %s", e)
        return False


def get_quick_tunnel_mode() -> str:
    """Get the current Quick Tunnel mode (cached or loaded)."""
    return load_quick_tunnel_mode()


def save_active_pairing(local_user_id: int, online_user_id: int | None = None) -> bool:
    """Persist which local user the laptop is paired to, and the online
    account id that local user corresponds to.

    The on-disk record is JSON: {"local_user_id": N, "online_user_id": M}.
    The online id lets get_or_create_local_user link an online account to
    its local user by a STABLE identifier instead of by username (which is
    not unique online), closing the identity-collision defect with no
    change to the database schema.

    A bare legacy value (a lone integer) is still read by
    load_active_pairing() for backward compatibility.
    """
    try:
        payload = {"local_user_id": int(local_user_id)}

        if online_user_id is not None:
            payload["online_user_id"] = int(online_user_id)

        _write_secret(PAIRING_STATE_FILE, json.dumps(payload))

        logger.info(
            "Active pairing saved: local user_id=%s, online id=%s.",
            payload["local_user_id"],
            payload.get("online_user_id"),
        )
        return True

    except Exception as e:
        logger.error("Failed to save active pairing: %s", e)
        return False


def load_active_pairing() -> int | None:
    """Return the paired LOCAL user id, or None if unpaired/unreadable.

    Accepts both the current JSON record and a legacy bare integer.
    """
    record = load_pairing_record()

    if record is None:
        return None

    return record.get("local_user_id")


def load_pairing_record() -> dict | None:
    """Return the full pairing record, or None if unpaired/unreadable.

    Shape: {"local_user_id": int, "online_user_id": int | None}.
    A legacy bare-integer file is upgraded to this shape on read.
    """
    try:
        raw = _read_secret(PAIRING_STATE_FILE)

        if raw is not None:

            raw = raw.strip()

            if not raw:
                return None

            # Current format: a JSON object.
            try:
                data = json.loads(raw)

                if isinstance(data, dict):

                    local_id = data.get("local_user_id")

                    if local_id is None:
                        return None

                    return {
                        "local_user_id": int(local_id),
                        "online_user_id": (
                            int(data["online_user_id"])
                            if data.get("online_user_id") is not None
                            else None
                        ),
                    }

            except (ValueError, TypeError):
                pass

            # Legacy format: a bare integer local user id.
            return {"local_user_id": int(raw), "online_user_id": None}

    except Exception as e:
        logger.error("Failed to load pairing record: %s", e)

    return None


# ---------------------------------------------------------
# Secret storage (Windows DPAPI).
#
# Tokens, device id and pairing state are encrypted at rest
# with DPAPI so a copied file is useless on another machine
# or under another Windows account. CryptProtectData ties the
# ciphertext to the CURRENT Windows user.
#
# Cryptography is done with ctypes against crypt32.dll - no
# new dependency. On other systems see S10 below (owner-only file).
#
# Every file that predates this change is still read: the
# loader tries DPAPI first and falls back to plaintext, so the
# upgrade is seamless and no saved session is lost.
# ---------------------------------------------------------

DPAPI_MAGIC = b"DPAPI1:"


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_available() -> bool:
    return os.name == "nt"


def _dpapi_encrypt(plaintext: str) -> bytes | None:
    """Encrypt a UTF-8 string with DPAPI. None if unavailable/failed."""
    if not _dpapi_available():
        return None

    try:
        import ctypes
        from ctypes import wintypes

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32

        data = plaintext.encode("utf-8")

        blob_in = _DataBlob(
            len(data),
            ctypes.cast(
                ctypes.create_string_buffer(data, len(data)),
                ctypes.POINTER(ctypes.c_char),
            ),
        )
        blob_out = _DataBlob()

        if not crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            0,
            ctypes.byref(blob_out),
        ):
            return None

        try:
            encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)

        return encrypted

    except Exception as e:
        logger.warning("DPAPI encrypt unavailable: %s", e)
        return None


def _dpapi_decrypt(ciphertext: bytes) -> str | None:
    """Decrypt DPAPI ciphertext. None if unavailable/failed."""
    if not _dpapi_available():
        return None

    try:
        import ctypes

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32

        blob_in = _DataBlob(
            len(ciphertext),
            ctypes.cast(
                ctypes.create_string_buffer(ciphertext, len(ciphertext)),
                ctypes.POINTER(ctypes.c_char),
            ),
        )
        blob_out = _DataBlob()

        if not crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            0,
            ctypes.byref(blob_out),
        ):
            return None

        try:
            plain = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)

        return plain.decode("utf-8")

    except Exception as e:
        logger.warning("DPAPI decrypt unavailable: %s", e)
        return None


# S10 (4 Oct, owner decisions): a token or the pairing record is
# never written unprotected. If protection fails, the save is
# refused with a warning, and the existing file is left untouched
# so a previously valid secret is never destroyed by a failed write.
# Only the device id (an identifier, not a secret) may still fall
# back to a plain file, because a lost id would register this laptop
# again as a new one.
#
# Protection by platform:
#   Windows : DPAPI (tied to this Windows account), as before.
#   Others  : a file readable by this OS user only (mode 0600),
#             the standard for secrets on Linux and macOS.
# _secret_protection() is the single place to add an OS keychain
# later for full cross-platform support.

SECRET_FILE_MODE = 0o600


class SecretStorageError(Exception):
    """A secret could not be saved with protection."""


def _secret_protection() -> str:
    """'dpapi' on Windows, 'owner_only' on other systems."""
    return "dpapi" if _dpapi_available() else "owner_only"


def _write_owner_only(path: str, data: bytes) -> bool:
    """Write data readable by this OS user only. False if not possible."""
    tmp = path + ".tmp"

    try:
        if os.path.exists(tmp):
            os.remove(tmp)

        # Created with 0600 from the start: never briefly readable
        # by others.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, SECRET_FILE_MODE)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            os.close(fd)

        os.chmod(tmp, SECRET_FILE_MODE)

        if os.stat(tmp).st_mode & 0o077:
            # The file system ignores permissions (e.g. FAT/exFAT).
            os.remove(tmp)
            return False

        os.replace(tmp, path)
        return True

    except OSError as e:
        logger.warning("Owner-only secret write failed for %s: %s", path, e)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def _store_protected(path: str, value: str) -> bool:
    """Save value with this platform's protection. False if not possible.

    Leaves an existing file untouched on failure.

    Writes atomically (temp file + os.replace) so concurrent readers
    never see a partially written or truncated file. This matters when
    _read_secret() calls _upgrade_plain_secret() on a pre-existing
    plain-text file under concurrent load.
    """
    if _secret_protection() == "dpapi":
        encrypted = _dpapi_encrypt(value)

        if encrypted is None:
            return False

        # Unique per writer: two concurrent saves must never share a temp
        # file, or one os.replace() can move the other's half-written data.
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(DPAPI_MAGIC + encrypted)
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return False
        return True

    return _write_owner_only(path, value.encode("utf-8"))


def _write_secret(path: str, value: str, *, allow_unprotected: bool = False) -> None:
    """Write a secret with this platform's protection.

    If protection is not possible:
      - allow_unprotected=True (device id only): plain file, as before.
      - otherwise: the existing file is left untouched and
        SecretStorageError is raised. Callers already catch and log it;
        the value stays in memory for this run only, and the previous
        valid token on disk is preserved.
    """
    if _store_protected(path, value):
        return

    name = os.path.basename(path)

    if allow_unprotected:
        logger.warning(
            "Could not protect %s; saved it as a plain file (not a secret).",
            name,
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write(value)
        return

    logger.warning(
        "SECURITY: %s was NOT saved because it could not be protected "
        "(%s). The previous file, if any, is left untouched. It is kept "
        "in memory until the server stops; you may need to sign in or "
        "pair again after a restart.",
        name,
        _secret_protection(),
    )
    raise SecretStorageError(f"Could not protect {name}")


def _upgrade_plain_secret(path: str, value: str) -> None:
    """S10: re-save an older plain-text secret file with protection.

    Best effort: on failure the existing file is kept so nothing is
    lost, and a warning is logged.
    """
    name = os.path.basename(path)

    try:
        if _store_protected(path, value):
            logger.info("Re-saved %s with protection (%s).", name, _secret_protection())
        else:
            logger.warning("%s is still a plain file: protection unavailable.", name)
    except Exception as e:
        logger.warning("Could not re-save %s with protection: %s", name, e)


def _read_secret(path: str) -> str | None:
    """Read a secret written by _write_secret.

    DPAPI files (magic-prefixed) are decrypted. Any other file is read
    as text; an older plain-text file is re-saved with protection
    (on Windows: DPAPI; elsewhere: tightened to owner-only).
    """
    if not os.path.exists(path):
        return None

    with open(path, "rb") as f:
        raw = f.read()

    if raw.startswith(DPAPI_MAGIC):
        plain = _dpapi_decrypt(raw[len(DPAPI_MAGIC) :])
        if plain is not None:
            return plain
        logger.error("Could not decrypt %s (DPAPI)", path)
        return None

    try:
        value = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None

    if value:
        if _secret_protection() == "dpapi":
            _upgrade_plain_secret(path, value)
        else:
            try:
                loose = os.stat(path).st_mode & 0o077
            except OSError:
                loose = 0
            if loose:
                _upgrade_plain_secret(path, value)

    return value


def save_online_user_token(token: str):
    try:
        _write_secret(ONLINE_TOKEN_FILE, token)

        logger.info("Online user token saved successfully.")

    except Exception as e:
        logger.error("Failed to save online user token: %s", e)


def save_online_refresh_token(token: str) -> bool:
    """Persist the refresh token. Returns True only after a checked write."""
    try:
        _write_secret(REFRESH_TOKEN_FILE, token)
        logger.info("Online refresh token saved successfully.")
        return True
    except Exception as e:
        logger.error("Failed to save online refresh token: %s", e)
        return False


def request_online_refresh_token(
    user_token: str,
    device_id: str,
) -> str | None:

    try:
        response = requests.post(
            f"{ONLINE_BACKEND_URL}/api/v1/auth/device-session",
            headers={
                "Authorization": f"Bearer {user_token}",
                "Content-Type": "application/json",
            },
            json={
                "device_id": device_id,
            },
            timeout=10,
        )

        if response.status_code != 200:

            logger.warning(
                "Failed to create online refresh session: %s - %s",
                response.status_code,
                response.text,
            )

            return None

        data = response.json()

        refresh_token = data.get("refresh_token")

        if not refresh_token:

            logger.warning("Online backend did not return " "a refresh token.")

            return None

        logger.info("Online refresh session created successfully.")

        return refresh_token

    except requests.RequestException as e:

        logger.warning(
            "Could not create online refresh session: %s",
            e,
        )

        return None


def load_online_user_token():
    global _online_user_token

    try:
        token = _read_secret(ONLINE_TOKEN_FILE)

        if token:
            _online_user_token = token

            logger.info("Online user token restored successfully.")

            return True

    except Exception as e:
        logger.error("Failed to load online user token: %s", e)

    return False


_tunnel_url_lock = threading.Lock()

# Correct Cloudflare Quick Tunnel URL pattern.
# D54b: quick-tunnel names are always hyphenated words. Requiring a
# hyphen stops cloudflared's own error lines, which mention
# https://api.trycloudflare.com, from being taken as the tunnel URL.
TUNNEL_URL_PATTERN = re.compile(
    r"https://[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)+\.trycloudflare\.com"
)


def load_online_refresh_token():
    global _online_refresh_token

    try:
        token = _read_secret(REFRESH_TOKEN_FILE)

        if token:
            _online_refresh_token = token

            logger.info("Online refresh token restored successfully.")

            return True

    except Exception as e:
        logger.error("Failed to load online refresh token: %s", e)

    return False


def get_tunnel_url() -> str | None:

    with _tunnel_url_lock:
        return _tunnel_url


def _publish_tunnel_url_online(url: str, token: str) -> None:
    """Register a URL online only while it is still the current URL."""

    try:
        with _tunnel_online_url_lock:
            if get_tunnel_url() != url:
                return
            register_with_online_backend(token, url)
    except Exception:
        logger.exception("Tunnel URL online registration failed.")


def _clear_published_tunnel_url_online() -> None:
    """Clear the online URL only while the local URL is still empty."""

    try:
        with _tunnel_online_url_lock:
            if get_tunnel_url() is not None:
                return
            if not _online_user_token:
                return
            if not _clear_tunnel_url_online():
                logger.warning(
                    "The dead Quick Tunnel URL could not be cleared online; "
                    "it may stay published until the next registration."
                )
    except Exception:
        logger.exception("Tunnel URL online clear failed.")


def _clear_tunnel_url_online() -> bool:
    """Ask the online backend to clear this laptop's dead tunnel URL.

    Uses the dedicated clear endpoint (not device registration, which
    would reactivate/rotate keys). Refreshes once on 401. Never raises.
    """

    global _online_user_token

    token = _online_user_token

    if not token:
        return False

    device_id = get_or_create_device_id()

    if not device_id:
        return False

    url = f"{ONLINE_BACKEND_URL}/api/v1/devices/tunnel-url"
    payload = {"device_id": device_id, "tunnel_url": None}

    def _send(bearer: str):
        return requests.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {bearer}"},
            timeout=_TUNNEL_ONLINE_CLEAR_TIMEOUT,
        )

    try:
        res = _send(token)

        if res.status_code == 401:
            if not refresh_online_access_token():
                logger.warning(
                    "Could not refresh online token to clear tunnel URL."
                )
                return False
            token = _online_user_token
            if not token:
                return False
            res = _send(token)

        if res.status_code == 200:
            logger.info("Dead Quick Tunnel URL cleared on the online backend.")
            return True

        logger.warning(
            "Online tunnel URL clear failed: %s - %s", res.status_code, res.text
        )
        return False
    except Exception as e:
        logger.warning("Online tunnel URL clear failed: %s", e)
        return False


def _set_tunnel_url(url: str | None):

    global _tunnel_url, _tunnel_url_published_at

    with _tunnel_url_lock:
        _tunnel_url = url

    with _tunnel_lifecycle_lock:
        if url:
            _tunnel_url_published_at = time.monotonic()
        else:
            _tunnel_url_published_at = None

    # -----------------------------------------------------
    # A None url means the tunnel is being cleared, not
    # published. Do not register anything in that case.
    # -----------------------------------------------------

    if not url:

        logger.info("Cloudflare Quick Tunnel URL cleared.")

        return

    logger.info("Cloudflare Quick Tunnel active: %s", url)

    # -----------------------------------------------------
    # Automatically register the new tunnel URL online
    # -----------------------------------------------------

    if _online_user_token:

        threading.Thread(
            target=_publish_tunnel_url_online,
            args=(url, _online_user_token),
            name="tunnel-url-register",
            daemon=True,
        ).start()

        logger.info("Tunnel URL sent to Online Control Backend.")

    else:

        logger.info(
            "No online user token available yet. "
            "Tunnel URL will be registered after pairing."
        )


def _tunnel_is_current_locked(process: subprocess.Popen, generation: int) -> bool:
    return _tunnel_process is process and _tunnel_generation == generation


def _read_cloudflared_output(process: subprocess.Popen, generation: int = 0):
    """Read cloudflared stderr, publish the URL, and clean up on exit."""

    stderr = process.stderr

    if stderr is None:
        return

    tail = collections.deque(maxlen=20)

    try:

        for line in iter(stderr.readline, ""):

            if not line:
                break

            line = line.strip()

            if not line:
                continue

            logger.debug("[cloudflared] %s", line)
            tail.append(line)

            with _tunnel_lifecycle_lock:

                if not _tunnel_is_current_locked(process, generation):
                    continue

                if get_tunnel_url() is None:

                    match = TUNNEL_URL_PATTERN.search(line)

                    if match:

                        _set_tunnel_url(match.group(0))

    finally:

        # -------------------------------------------------
        # The stderr stream closed: this process has exited.
        # Get its exit code and keep the last stderr lines so the
        # cause is visible at WARNING level.
        # -------------------------------------------------

        exit_code = None

        try:
            exit_code = process.wait(timeout=_TUNNEL_EXIT_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            exit_code = process.poll()
        except Exception:
            exit_code = process.poll()

        last_lines = list(tail)[-5:]
        published = None
        current = False

        global _tunnel_process, _tunnel_retry_attempt

        with _tunnel_lifecycle_lock:

            # Clear the globals ONLY when they still point at THIS
            # process/generation. If a replacement tunnel already
            # started, an old reader can never clear its successor,
            # publish nothing, or schedule a retry for it.
            if _tunnel_is_current_locked(process, generation):

                current = True
                published_at = _tunnel_url_published_at
                published = get_tunnel_url()
                _tunnel_process = None
                _set_tunnel_url(None)

                if (
                    published_at is not None
                    and time.monotonic() - published_at >= _TUNNEL_STABLE_SECONDS
                ):
                    _tunnel_retry_attempt = 0

                _schedule_tunnel_retry_locked()

        if current:

            logger.warning(
                "cloudflared process exited (exit_code=%s); tunnel reference "
                "cleared. Last stderr: %s",
                exit_code,
                " | ".join(last_lines) if last_lines else "(none)",
            )

            try:
                _refresh_tray_menu()
            except Exception:
                logger.debug(
                    "Could not refresh tray menu after tunnel exit", exc_info=True
                )

            if published and _online_user_token:
                threading.Thread(
                    target=_clear_published_tunnel_url_online,
                    name="tunnel-url-clear",
                    daemon=True,
                ).start()


def _schedule_tunnel_retry_locked() -> None:
    """Schedule at most one Automatic-mode retry. Caller holds the lock."""

    global _tunnel_retry_timer, _tunnel_retry_token, _tunnel_retry_attempt

    if get_quick_tunnel_mode() != "automatic":
        logger.info("Quick Tunnel exited; Manual mode - no automatic restart.")
        return

    if _tunnel_retry_timer is not None:
        return

    index = min(_tunnel_retry_attempt, len(_TUNNEL_RETRY_BACKOFF_SECONDS) - 1)
    delay = _TUNNEL_RETRY_BACKOFF_SECONDS[index]
    _tunnel_retry_attempt += 1
    _tunnel_retry_token += 1
    token = _tunnel_retry_token

    timer = threading.Timer(delay, _run_tunnel_retry, args=(token,))
    timer.daemon = True
    _tunnel_retry_timer = timer
    timer.start()

    logger.warning(
        "Quick Tunnel exited; automatic retry in %s s (attempt %s).",
        delay,
        _tunnel_retry_attempt,
    )


def _run_tunnel_retry(token: int) -> None:
    global _tunnel_retry_timer

    started = None

    with _tunnel_lifecycle_lock:

        if token != _tunnel_retry_token:
            return

        _tunnel_retry_timer = None

        if get_quick_tunnel_mode() != "automatic":
            return

        started = _spawn_cloudflared_locked(
            local_port=8000,
            binary_path=CLOUDFLARED_BINARY,
            reset_backoff=False,
        )

    if started is not None:
        _after_cloudflared_started(*started)


def _spawn_cloudflared_locked(
    local_port: int,
    binary_path: str,
    *,
    reset_backoff: bool,
):
    """Start cloudflared under the lifecycle lock; returns (proc, gen)."""

    global _tunnel_process, _tunnel_generation, _cloudflared_missing
    global _tunnel_retry_timer, _tunnel_retry_token, _tunnel_retry_attempt
    global _tunnel_url_published_at

    if reset_backoff:
        _tunnel_retry_attempt = 0

    _tunnel_retry_token += 1
    timer = _tunnel_retry_timer
    _tunnel_retry_timer = None
    if timer is not None:
        timer.cancel()

    # -----------------------------------------------------
    # A LIVE process means the tunnel is already running.
    # A process object that exists but has exited is stale.
    # -----------------------------------------------------

    if _tunnel_process is not None and _tunnel_process.poll() is None:
        return None

    if _tunnel_process is not None:
        logger.info("Replacing an exited cloudflared process.")

    _tunnel_generation += 1
    generation = _tunnel_generation
    _tunnel_process = None
    _tunnel_url_published_at = None

    # Always clear a stale URL before spawning so the replacement
    # process can publish its own URL. Passing None does not register
    # anything online.
    if get_tunnel_url() is not None:
        _set_tunnel_url(None)

    try:

        # On Windows, CREATE_NO_WINDOW prevents cloudflared.exe from opening a
        # visible black console window. On other platforms the flag is irrelevant
        # and omitted (subprocess raises ValueError if creationflags is passed on
        # non-Windows).
        _creation_flags = (
            subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        )

        process = subprocess.Popen(
            [binary_path, "tunnel", "--url", f"http://127.0.0.1:{local_port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            creationflags=_creation_flags,
        )

    except FileNotFoundError:

        _cloudflared_missing = True

        logger.warning(
            "cloudflared binary not found on PATH. "
            "Remote access via Quick Tunnel is "
            "disabled for this session."
        )

        return None

    _tunnel_process = process

    return process, generation


def _after_cloudflared_started(process: subprocess.Popen, generation: int) -> None:
    threading.Thread(
        target=_read_cloudflared_output,
        args=(process, generation),
        name="cloudflared-reader",
        daemon=True,
    ).start()

    atexit.register(stop_cloudflare_tunnel)

    logger.info("cloudflared tunnel process started (pid=%s)", process.pid)


def start_cloudflare_tunnel(local_port: int, binary_path: str = CLOUDFLARED_BINARY):

    started = None

    with _tunnel_lifecycle_lock:
        started = _spawn_cloudflared_locked(
            local_port=local_port,
            binary_path=binary_path,
            reset_backoff=True,
        )

    if started is not None:
        _after_cloudflared_started(*started)


def stop_cloudflare_tunnel():

    global _tunnel_process, _tunnel_generation, _tunnel_retry_timer
    global _tunnel_retry_token, _tunnel_retry_attempt, _tunnel_url_published_at

    with _tunnel_lifecycle_lock:

        _tunnel_retry_token += 1
        timer = _tunnel_retry_timer
        _tunnel_retry_timer = None
        if timer is not None:
            timer.cancel()

        _tunnel_generation += 1
        process = _tunnel_process
        _tunnel_process = None
        _tunnel_retry_attempt = 0
        _tunnel_url_published_at = None
        _set_tunnel_url(None)

    # Deliberate stop: terminate outside the lock, never a crash, and
    # never schedules a retry.
    if process is not None and process.poll() is None:
        try:
            process.terminate()
            logger.info("cloudflared tunnel process terminated.")
        except Exception:
            logger.warning(
                "Could not terminate cloudflared process.", exc_info=True
            )


def _start_tunnel_after_restart() -> None:
    """Start the tunnel after a tray restart only in Automatic mode."""

    if get_quick_tunnel_mode() == "automatic":
        start_cloudflare_tunnel(local_port=8000)
    else:
        logger.info(
            "Quick Tunnel mode: Manual - skipping automatic start after restart"
        )


# =========================================================
# System Tray
# =========================================================

# Set once the startup notification has been shown, so it is
# displayed exactly once per process start. A healthy tray restart clears
# it and re-announces, because the servers (and therefore the user's
# expectation) came back up again.
_startup_notified: bool = False

# False in environments where the PowerShell toast transport must not be
# used (headless runs, policy-restricted machines). The startup
# notification then falls back to the tray balloon. The tray menu
# toggles this, so it is the user's persisted preference, not a constant.
# ---------------------------------------------------------

TOAST_PREFERENCE_FILE = os.path.join(
    USER_DATA_DIR,
    ".toast_enabled",
)

DEFAULT_TOAST_ENABLED = True  # Preserves existing behaviour for upgrades


def load_toast_enabled() -> bool:
    """Load the user's Windows toast preference.

    Returns True when the modern toast is wanted, False when the user
    chose the balloon instead. Defaults to True for backward
    compatibility with existing installations.
    """
    try:
        if os.path.exists(TOAST_PREFERENCE_FILE):
            with open(TOAST_PREFERENCE_FILE, "r", encoding="utf-8") as f:
                return f.read().strip().lower() == "enabled"
    except Exception as e:
        logger.warning("Failed to load toast preference: %s", e)
    return DEFAULT_TOAST_ENABLED


def save_toast_enabled(enabled: bool) -> bool:
    """Save the user's Windows toast preference. True on success."""
    try:
        with open(TOAST_PREFERENCE_FILE, "w", encoding="utf-8") as f:
            f.write("enabled" if enabled else "disabled")
        logger.info("Toast preference saved: %s", "enabled" if enabled else "disabled")
        return True
    except Exception as e:
        logger.error("Failed to save toast preference: %s", e)
        return False


def get_toast_enabled() -> bool:
    """Get the current toast preference (True = modern Windows toast)."""
    return load_toast_enabled()


_show_toast_windows: bool = load_toast_enabled()

# =========================================================
# Controlled restart (system tray)
# =========================================================

# The serve loop publishes its current uvicorn servers here so the tray
# can ask them to stop gracefully. The process itself (and therefore the
# tray icon) stays alive across the restart.
_SERVERS_LOCK = threading.Lock()
_active_servers: list = []

# Set when the tray accepts a restart, cleared once the old servers have
# stopped and the loop is ready to start again.
_restart_pending = threading.Event()

# Also written to disk: the Windows runner uses it as a fallback if this
# process dies during a requested restart (it then starts it again at
# once instead of treating the exit as a crash).
_RESTART_FLAG = os.path.join(LOG_DIR, "restart_requested.flag")
_RESTART_LOG = os.path.join(LOG_DIR, "server_restart.log")
_HEALTH_URL = "http://127.0.0.1:8000/api/v1/health"


def _current_servers() -> list:

    with _SERVERS_LOCK:
        return list(_active_servers)


def _write_restart_log(message: str) -> None:

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        line = f"{datetime.now().isoformat(timespec='seconds')} {message}\n"
        with open(_RESTART_LOG, "a", encoding="utf-8") as handle:
            handle.write(line)
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not write the restart log: %s", exc)


def _notify_tray(message: str, title: str = "J-Cloud Server") -> None:

    icon = _tray_icon

    if icon is None:
        return

    try:
        icon.notify(message, title)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not show the tray notification: %s", exc)


# The exact title/message of the startup notification. A healthy tray
# restart re-announces this same text.
_STARTUP_MESSAGE = "J-Cloud has started running, right click the icon for more settings"
_STARTUP_TITLE = "J-Cloud"

# Windows groups toasts by an AppUserModelID. The tray icon is registered
# separately by pystray; this ID only tells the shell which app a toast
# came from, so the toast renders as a real Windows notification rather
# than a generic "PowerShell" message.
_TOAST_APP_ID = "JCloud.Server.Tray"


def _toast_powershell_script(message: str, title: str) -> str:
    """Build the PowerShell script that shows one modern Windows toast.

    The script exits non-zero when a toast could not be shown, so the
    caller can fall back to the tray balloon.
    """

    title_literal = _powershell_literal(title)
    body_literal = _powershell_literal(message)

    # ToastText02: a bold title line above the body.
    xml_literal = _powershell_literal(
        "<toast><visual><binding template=\"ToastText02\">"
        "<text id=\"1\">" + title + "</text>"
        "<text id=\"2\">" + message + "</text>"
        "</binding></visual></toast>"
    )

    app_id_literal = _powershell_literal(_TOAST_APP_ID)

    signature = (
        "using System;\n"
        "using System.Runtime.InteropServices;\n"
        "public class JCloudToastAumid {\n"
        "    [DllImport(\"shell32.dll\", CharSet = CharSet.Unicode)]\n"
        "    public static extern int SetCurrentProcessExplicitAppUserModelID(string value);\n"
        "}\n"
    )

    return (
        "$ErrorActionPreference = 'Stop'\n"
        "$appId = " + app_id_literal + "\n"
        "try {\n"
        # A real WinRT toast needs the projection loaded first.
        "    Add-Type -AssemblyName 'System.Runtime.WindowsRuntime'\n"
        "    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        "    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] | Out-Null\n"
        "    [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        # Setting the process AUMID makes Windows show the toast under this
        # app; the default (unset) identity renders as "PowerShell".
        "    $signature = @'\n" + signature + "'@\n"
        "    if (-not ('JCloudToastAumid' -as [type])) {\n"
        "        Add-Type -TypeDefinition $signature | Out-Null\n"
        "    }\n"
        "    if ('JCloudToastAumid' -as [type]) {\n"
        "        [void][JCloudToastAumid]::SetCurrentProcessExplicitAppUserModelID($appId)\n"
        "    }\n"
        "    $title = " + title_literal + "\n"
        "    $body = " + body_literal + "\n"
        "    $xml = " + xml_literal + "\n"
        "    $document = New-Object -TypeName 'Windows.Data.Xml.Dom.XmlDocument'\n"
        # LoadXml throws on malformed XML; $ErrorActionPreference='Stop'
        # plus the catch below turn that into a non-zero exit.
        "    [void]$document.LoadXml($xml)\n"
        "    $toast = New-Object -TypeName 'Windows.UI.Notifications.ToastNotification' -ArgumentList $document\n"
        "    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)\n"
        "    $notifier.Show($toast)\n"
        "} catch {\n"
        "    Write-Error $_\n"
        "    exit 1\n"
        "}\n"
    )


def _show_toast(message: str, title: str) -> bool:
    """Show one modern Windows toast. True only when it really posted.

    ``winsdk``/``winrt`` cannot be installed here: neither publishes a
    cp314 wheel and their sdist needs a C toolchain this machine does not
    have (that build failed on CMAKE_CXX_COMPILER), so the supported
    stdlib route is a short documented WinRT call through PowerShell. It
    is not screen scraping: the WinRT projection does the work.
    """

    if sys.platform != "win32" or not _show_toast_windows:
        return False

    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _toast_powershell_script(message, title),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not show the Windows toast: %s", exc)
        return False

    if result.returncode != 0:
        logger.warning(
            "The Windows toast could not be shown (exit %s): %s",
            result.returncode,
            (result.stderr or "").strip()[:200],
        )
        return False

    return True


def _notify_startup_once() -> None:

    global _startup_notified

    if _startup_notified:
        return

    _startup_notified = True

    # Prefer the modern toast. The balloon is the fallback for machines
    # where the toast transport is unavailable (a headless run with no
    # tray icon, or a policy that blocks PowerShell).
    if _show_toast(_STARTUP_MESSAGE, _STARTUP_TITLE):
        return

    _notify_tray(_STARTUP_MESSAGE, _STARTUP_TITLE)


_restart_controller = RestartController(
    servers_provider=_current_servers,
    probe=lambda: probe_health(_HEALTH_URL),
    notify=_notify_tray,
    log=logger.info,
)


def _confirm_server_restart() -> bool:
    """Native Yes/No confirmation, matching the tray's other dialogs."""

    try:
        result = ctypes.windll.user32.MessageBoxW(
            0,
            "Restart the J-Cloud server now?\n\n"
            "Transfers that are running may be interrupted.",
            "J-Cloud Server",
            0x00000004 | 0x00000020,  # MB_YESNO | MB_ICONQUESTION
        )
        return result == 6  # IDYES
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not show the restart confirmation: %s", exc)
        return False


def _begin_server_restart(reason: str) -> tuple[bool, str]:
    """Start a restart unless one is already running.

    Shared by the tray item and the phone endpoint. The caller has
    already asked the user for confirmation.
    """

    accepted, why = _restart_controller.request()

    if not accepted:
        return False, why

    _restart_pending.set()

    try:
        with open(_RESTART_FLAG, "w", encoding="utf-8") as handle:
            handle.write(datetime.now().isoformat(timespec="seconds"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not write the restart flag: %s", exc)

    _write_restart_log(f"Restart requested by {reason}.")

    icon = _tray_icon

    if icon is not None:
        try:
            icon.title = "J-Cloud Server - restarting..."
            icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    return True, ""


def _on_tray_restart_server(icon, item):

    if _restart_controller.busy:
        return

    if not _confirm_server_restart():
        logger.info("Restart cancelled by the user.")
        return

    accepted, reason = _begin_server_restart("the system tray")

    if not accepted:
        logger.warning("Restart refused: %s", reason)
        _notify_tray(reason)


def _report_server_restarted() -> None:
    """B2f: tell the online backend this laptop's server came back.

    The account's other paired phones then get one generic push. Sends
    only the laptop id and a random restart id - no reason, address or
    session data. Best-effort, in its own thread: a failure here can
    never delay or undo the restart.
    """

    def send():
        try:
            if not _online_user_token:
                return

            device_id = get_or_create_device_id()

            if not device_id:
                return

            url = f"{ONLINE_BACKEND_URL}/api/v1/notifications/b2/laptop-restart"
            body = {
                "device_id": device_id,
                "restart_id": uuid.uuid4().hex,
            }

            def post():
                return requests.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {_online_user_token}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                    timeout=10,
                )

            response = post()
            if response.status_code == 401 and refresh_online_access_token():
                response = post()
            if response.status_code not in (200, 202):
                logger.info(
                    "Restart notice not queued (HTTP %s)", response.status_code
                )
        except Exception as e:  # noqa: BLE001
            logger.info("Restart notice not sent (%s)", type(e).__name__)

    try:
        threading.Thread(target=send, name="restart-notice", daemon=True).start()
    except Exception as e:  # noqa: BLE001
        logger.info("Restart notice not started (%s)", type(e).__name__)


def _verify_restart() -> None:
    """Health-check the restarted server, then clear the restart state."""

    healthy = _restart_controller.verify()

    if healthy:
        try:
            os.remove(_RESTART_FLAG)
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not clear the restart flag: %s", exc)

        # Only a healthy server is announced to the other devices.
        _report_server_restarted()

    _write_restart_log(
        "Restart verified; the server is healthy."
        if healthy
        else "Restart failed; the server did not pass its health check."
    )

    icon = _tray_icon

    if icon is not None:
        try:
            icon.title = "J-Cloud Server"
            icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    if healthy:
        # The servers came back, so tell the user the same thing a fresh
        # start tells them. The tray restart never re-runs the startup
        # event, so the once-only guard is cleared here instead.
        global _startup_notified
        _startup_notified = False
        _notify_startup_once()


def _make_tray_image() -> Image.Image:

    size = 64

    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    draw = ImageDraw.Draw(image)

    draw.ellipse((4, 4, size - 4, size - 4), fill=(255, 214, 10, 255))

    return image


def _tray_status_text() -> str:

    if _restart_controller.busy:
        return "Restarting the server..."

    tunnel = get_tunnel_url()

    # S9 Stage 3: port 8000 is this laptop only, so only HTTPS is shown.
    if _lan_cert_sha256:
        lines = [f"Local: https://{get_local_ip()}:{LAN_HTTPS_PORT}"]
    else:
        lines = ["Local: unavailable (secure Wi-Fi off - see log)"]

    if tunnel:

        lines.append(f" Remote: {tunnel}")

    elif _cloudflared_missing:

        lines.append("Remote: unavailable (cloudflared not installed)")

    else:

        lines.append("Remote: not ready yet")

    # Show the secondary remote (Quick Tunnel) mode
    mode = get_quick_tunnel_mode()
    mode_display = "Auto" if mode == "automatic" else "Manual"
    lines.append(f"Remote (Secondary): {mode_display}")

    return "\n".join(lines)


def _on_tray_open_logs(icon, item):

    try:

        os.startfile(LOG_DIR)

    except Exception as e:

        logger.error("Could not open log folder: %s", e)


def _on_tray_copy_tunnel_url(icon, item):

    tunnel = get_tunnel_url()

    if tunnel:

        try:

            import subprocess as sp

            sp.run(["clip"], input=tunnel.encode("utf-8"), check=True)

            logger.info("Tunnel URL copied to clipboard.")

        except Exception as e:

            logger.error("Could not copy tunnel URL " "to clipboard: %s", e)


def _on_tray_quit(icon, item):

    logger.info("Quit requested from system tray.")

    _report_presence_stopping()

    stop_cloudflare_tunnel()

    icon.stop()

    os._exit(0)


def _is_tunnel_running() -> bool:
    """Check if the cloudflared tunnel process is currently running."""
    with _tunnel_lifecycle_lock:
        return _tunnel_process is not None and _tunnel_process.poll() is None


def _on_tray_enable_quick_tunnel(icon, item):
    """Manually start the Quick Tunnel (for Manual mode)."""
    if _is_tunnel_running():
        logger.info("Quick Tunnel already running")
        return
    logger.info("Starting Quick Tunnel manually via tray")
    start_cloudflare_tunnel(local_port=8000)
    # Update tray menu to reflect new state
    _refresh_tray_menu()


def _on_tray_disable_quick_tunnel(icon, item):
    """Manually stop the Quick Tunnel (for Manual mode)."""
    if not _is_tunnel_running():
        logger.info("Quick Tunnel not running")
        return
    logger.info("Stopping Quick Tunnel manually via tray")
    stop_cloudflare_tunnel()
    # Update tray menu to reflect new state
    _refresh_tray_menu()


def _refresh_tray_menu():
    """Refresh the tray menu to reflect current tunnel state."""
    global _tray_icon
    if _tray_icon is not None:
        _tray_icon.menu = _build_tray_menu()
        _tray_icon.update_menu()


def _on_tray_set_quick_tunnel_mode(icon, item):
    """Toggle between Automatic and Manual Quick Tunnel mode."""
    current = get_quick_tunnel_mode()
    new_mode = "manual" if current == "automatic" else "automatic"
    if save_quick_tunnel_mode(new_mode):
        logger.info("Quick Tunnel mode changed to: %s", new_mode)
        # If switching to automatic, start the tunnel if none is running.
        if new_mode == "automatic":
            if not _is_tunnel_running():
                start_cloudflare_tunnel(local_port=8000)
        # Switching to manual always stops the tunnel and cancels any retry.
        elif new_mode == "manual":
            stop_cloudflare_tunnel()
        _refresh_tray_menu()
    else:
        logger.error("Failed to change Quick Tunnel mode")


def _apply_firewall_rules_with_elevation() -> bool:
    """Apply or repair the rules and record the verified outcome.

    Reuses the single existing repair path. Returns True only when both
    rules were read back and matched after the attempt.
    """
    if _ensure_windows_firewall_rules(allow_elevation=True):
        _set_firewall_state(FIREWALL_STATE_ENABLED, "rules verified")
        return True

    if _load_firewall_permission():
        # The user's decision still stands; only the rules are wrong, so
        # keep offering repair instead of silently revoking.
        _set_firewall_state(FIREWALL_STATE_REPAIR, "repair did not verify")
    else:
        _set_firewall_state(FIREWALL_STATE_PERMISSION, "permission not granted")

    return False


def _on_tray_grant_firewall_permission(icon, item):
    """Grant firewall permission and create or repair the rules.

    This is the only path that grants permission, and it may raise a UAC
    prompt because the user explicitly asked for LAN access.
    """
    if not _save_firewall_permission(True):
        logger.error("Failed to save firewall permission")
        return

    logger.info("Firewall permission recorded; applying Windows Firewall rules.")

    if _apply_firewall_rules_with_elevation():
        logger.info("Firewall permission granted; LAN rules applied and verified")
        _notify_tray(
            "LAN pairing is now enabled on this Wi-Fi network.",
            "J-Cloud",
        )
    else:
        logger.error(
            "Firewall rules were not applied; LAN pairing stays unavailable."
        )
        # The grant never took effect, so ask again instead of leaving the
        # tray claiming access that was not verified.
        _save_firewall_permission(False)
        _set_firewall_state(FIREWALL_STATE_PERMISSION, "grant did not complete")
        _notify_tray(
            "LAN pairing is still disabled: the Windows Firewall rules could "
            'not be applied. Choose "Grant firewall permission" to try again.',
            "J-Cloud",
        )

    _refresh_tray_menu()


def _on_tray_repair_firewall_rules(icon, item):
    """Repair broken rules without revoking an existing permission.

    Used when permission was already granted but the rules point at an
    old executable, are disabled or are missing. Elevation is requested
    here because the user chose the action.
    """
    logger.info("Firewall repair requested from the system tray.")

    if _apply_firewall_rules_with_elevation():
        logger.info("Firewall repair succeeded; LAN rules verified")
        _notify_tray(
            "LAN pairing is now enabled on this Wi-Fi network.",
            "J-Cloud",
        )
    else:
        logger.error(
            "Firewall repair did not complete; LAN pairing stays unavailable."
        )
        _notify_tray(
            "LAN pairing is still unavailable: the Windows Firewall rules "
            'could not be applied. Choose "Repair firewall rules" to try again.',
            "J-Cloud",
        )

    _refresh_tray_menu()


def _on_tray_deny_firewall_permission(icon, item):
    """Deny firewall permission."""
    if _save_firewall_permission(False):
        logger.info("Firewall permission denied by user")
        _set_firewall_state(FIREWALL_STATE_PERMISSION, "permission revoked")
        _refresh_tray_menu()
    else:
        logger.error("Failed to save firewall permission")


def _on_tray_enable_auto_start(icon, item):
    """Enable automatic startup at Windows sign-in."""
    if not save_auto_start(True):
        logger.error("Failed to save auto-start preference")
        return

    logger.info("Auto-start enabled by user")

    if not _manage_auto_start_task(True):
        # The preference is saved before the task exists. Take it back so
        # the tray never claims an auto-start that was not registered.
        save_auto_start(False)
        _notify_tray(
            "J-Cloud could not enable auto-start. It will still start "
            "when you open it.",
            "J-Cloud",
        )

    _refresh_tray_menu()


def _on_tray_disable_auto_start(icon, item):
    """Disable automatic startup at Windows sign-in."""
    if save_auto_start(False):
        logger.info("Auto-start disabled by user")
        _manage_auto_start_task(False)
        _refresh_tray_menu()
    else:
        logger.error("Failed to save auto-start preference")


def _on_tray_enable_toasts(icon, item):
    """Post notifications as modern Windows toasts again."""
    if not save_toast_enabled(True):
        logger.error("Failed to save toast preference")
        return

    logger.info("Windows toast notifications enabled by user")

    global _show_toast_windows
    _show_toast_windows = True

    _refresh_tray_menu()


def _on_tray_disable_toasts(icon, item):
    """Stop using the Windows toast transport (the tray balloon is used)."""
    if not save_toast_enabled(False):
        logger.error("Failed to save toast preference")
        return

    logger.info("Windows toast notifications disabled by user")

    global _show_toast_windows
    _show_toast_windows = False

    _refresh_tray_menu()


AUTO_START_TASK_NAME = "J-Cloud Server"

# Windows keeps this handle for the whole process lifetime. A second
# launch (the sign-in task racing a manual start) must exit before it
# starts a relay client or binds the HTTP/HTTPS listeners.
_SINGLE_INSTANCE_MUTEX_NAME = "Local\\JCloudServer.SingleInstance"
_ERROR_ALREADY_EXISTS = 183
_single_instance_mutex = None


def _acquire_single_instance_lock() -> bool:
    """Return False when another J-Cloud server already owns this session."""

    global _single_instance_mutex

    if os.name != "nt":
        return True

    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = (
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        )
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

        handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX_NAME)

        if not handle:
            # Never refuse to start because the check itself failed.
            logger.warning(
                "Single-instance check unavailable (error %s); starting anyway.",
                kernel32.GetLastError(),
            )
            return True

        if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False

        _single_instance_mutex = handle
        return True

    except Exception as exc:  # noqa: BLE001
        logger.warning("Single-instance check failed; starting anyway: %s", exc)
        return True


def _current_windows_user() -> str:
    """Return the account the per-user scheduled task runs as."""

    domain = os.getenv("USERDOMAIN") or os.getenv("COMPUTERNAME") or ""
    user = os.getenv("USERNAME") or ""

    return f"{domain}\\{user}" if domain else user


def _powershell_literal(value: str) -> str:
    """Quote a value for PowerShell, including paths with spaces."""

    return "'" + value.replace("'", "''") + "'"


def _auto_start_task_action():
    """Return the scheduled-task action for this deployment.

    The installed (frozen) app is the server, so its task runs
    JCloudServer.exe directly: no PowerShell, no console window and no
    helper that only exists in a source checkout. A source checkout still
    uses run_server_background.ps1, which supplies the venv interpreter
    and the crash restart for ``python server.py``.
    """

    if getattr(sys, "frozen", False):
        executable = os.path.abspath(sys.executable)

        if not os.path.isfile(executable):
            logger.warning("Auto-start executable not found: %s", executable)
            return None

        return {
            "execute": executable,
            "arguments": "",
            "working_directory": APP_DIR,
            "restart_on_failure": True,
        }

    runner = os.path.join(APP_DIR, "run_server_background.ps1")

    if not os.path.isfile(runner):
        logger.warning("Runner script not found: %s", runner)
        return None

    return {
        "execute": "powershell.exe",
        "arguments": f'-NoProfile -File "{runner}"',
        "working_directory": APP_DIR,
        "restart_on_failure": False,
    }


def _manage_auto_start_task(enable: bool) -> bool:
    """Create or remove the Windows scheduled task for auto-start.

    Returns True on success, False on failure.
    """

    try:
        import subprocess

        task_name = AUTO_START_TASK_NAME
        user = _current_windows_user()

        # A windowed build must not flash a console when it registers
        # the task at startup.
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        if enable:
            action = _auto_start_task_action()

            if action is None:
                return False

            new_action = (
                "$action = New-ScheduledTaskAction "
                f"-Execute {_powershell_literal(action['execute'])} "
                f"-WorkingDirectory {_powershell_literal(action['working_directory'])}"
            )

            if action["arguments"]:
                new_action += " -Argument " + _powershell_literal(
                    action["arguments"]
                )

            settings = (
                "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                "-ExecutionTimeLimit ([TimeSpan]::Zero) "
                "-MultipleInstances IgnoreNew -StartWhenAvailable"
            )

            if action["restart_on_failure"]:
                # The old runner restarted a crashed server; Task Scheduler
                # does that natively. A tray Quit exits 0 and is not a
                # failure, so it is never restarted.
                settings += (
                    " -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)"
                )

            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"{new_action}; "
                f"$trigger = New-ScheduledTaskTrigger -AtLogOn -User {_powershell_literal(user)}; "
                "$trigger.Delay = 'PT30S'; "
                f"$principal = New-ScheduledTaskPrincipal -UserId {_powershell_literal(user)} -LogonType Interactive -RunLevel Limited; "
                f"$settings = New-ScheduledTaskSettingsSet {settings}; "
                f"Register-ScheduledTask -TaskName {_powershell_literal(task_name)} -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force",
            ]
        else:
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"Unregister-ScheduledTask -TaskName {_powershell_literal(task_name)} -Confirm:$false -ErrorAction SilentlyContinue",
            ]

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=creationflags,
        )

        if result.returncode == 0:
            logger.info("Auto-start task %s", "created" if enable else "removed")
            return True

        logger.warning(
            "Failed to %s auto-start task: %s",
            "create" if enable else "remove",
            result.stderr,
        )
        return False

    except Exception as e:
        logger.error("Error managing auto-start task: %s", e)
        return False


def _on_tray_show_pairing_code(icon, item):
    """
    Show the current pairing code in a native Windows message box.

    The code is displayed only, never logged. get_pairing_code()
    is called fresh, so an expired code has already been replaced
    by the time it is shown.
    """

    # S9 Stage 3: only check-code pairing exists, so only its code is
    # shown. The old tray code is no longer accepted.
    message = _current_check_code_text() or (
        "No pairing request right now.\n\n"
        "In the J-Cloud app, open Pair Your Laptop and tap Start "
        "pairing. A check code will appear here and in a pop-up."
    )

    try:

        import ctypes

        ctypes.windll.user32.MessageBoxW(
            0,
            message,
            "J-Cloud - Pairing Code",
            0x00000040,
        )

    except Exception as e:

        # Never log the code itself.
        logger.error("Could not display the pairing code: %s", e)


def _confirm_recovery_cancel() -> bool:
    """Native confirmation. Cancellation never claims to undo work."""
    try:
        result = ctypes.windll.user32.MessageBoxW(
            0,
            "Cancel the interrupted pairing on J-Cloud online?\n\n"
            "Steps that already completed are not undone. The phone will "
            "need a fresh pairing.",
            "J-Cloud Server",
            0x00000004 | 0x00000020,  # MB_YESNO | MB_ICONQUESTION
        )
        return result == 6  # IDYES
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not show the recovery cancellation dialog: %s", exc)
        return False


def _on_tray_cancel_pairing_recovery(icon, item):
    record = load_recovery_local()
    if not record or not record.get("attempt_id"):
        _notify_tray("There is no interrupted pairing to cancel.")
        return
    if not _confirm_recovery_cancel():
        return
    token = _online_user_token
    if not token and load_online_user_token():
        token = _online_user_token
    if not token:
        _notify_tray(
            "J-Cloud online is needed to cancel. The pairing attempt "
            "remains pending and will expire on its own."
        )
        return
    client = pairing_recovery.AccountRecoveryClient(ONLINE_BACKEND_URL, token)
    try:
        client.cancel(
            record["attempt_id"],
            device_id=record.get("laptop_device_id") or get_persisted_device_id(),
        )
    except pairing_recovery.RecoveryError as exc:
        if exc.status_code == 404:
            clear_recovery_local()
            _notify_tray("The interrupted pairing had already ended.")
        else:
            _notify_tray(
                "Could not reach J-Cloud online, so the attempt was not "
                "cancelled. It remains pending and will expire on its own."
            )
        return
    clear_recovery_local()
    _refresh_tray_menu()
    _notify_tray("The interrupted pairing was cancelled. Completed steps were not undone.")


def _build_tray_menu() -> "pystray.Menu":
    """Build the tray menu dynamically based on current Quick Tunnel mode and state."""
    menu_items = [
        pystray.MenuItem(lambda item: _tray_status_text(), None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Show pairing code", _on_tray_show_pairing_code),
    ]
    recovery_display = load_recovery_display() or {}
    if recovery_display.get("attempt_id"):
        menu_items.append(
            pystray.MenuItem(
                "Pairing interrupted — waiting for phone", None, enabled=False
            )
        )
        menu_items.append(
            pystray.MenuItem(
                "Cancel interrupted pairing", _on_tray_cancel_pairing_recovery
            )
        )
    menu_items.extend([
        pystray.MenuItem("Copy remote URL", _on_tray_copy_tunnel_url),
        pystray.MenuItem("Open logs folder", _on_tray_open_logs),
        pystray.Menu.SEPARATOR,
    ])

    # Add Quick Tunnel controls based on mode
    mode = get_quick_tunnel_mode()
    tunnel_running = _is_tunnel_running()

    if mode == "manual":
        # Manual mode: show enable/disable actions
        menu_items.append(
            pystray.MenuItem(
                "Enable Remote (Secondary)" if not tunnel_running else "Disable Remote (Secondary)",
                _on_tray_enable_quick_tunnel if not tunnel_running else _on_tray_disable_quick_tunnel,
                enabled=not _cloudflared_missing,
            )
        )
        if tunnel_running:
            menu_items.append(
                pystray.MenuItem("Remote (Secondary): ACTIVE", None, enabled=False),
            )
        else:
            menu_items.append(
                pystray.MenuItem("Remote (Secondary): INACTIVE", None, enabled=False),
            )
        menu_items.append(
            pystray.MenuItem(
                "Switch to Automatic mode",
                _on_tray_set_quick_tunnel_mode,
            ),
        )
    else:
        # Automatic mode: show status and option to switch
        if tunnel_running:
            menu_items.append(
                pystray.MenuItem("Remote (Secondary): ACTIVE (Automatic)", None, enabled=False),
            )
        else:
            menu_items.append(
                pystray.MenuItem("Remote (Secondary): INACTIVE (Automatic)", None, enabled=False),
            )
        menu_items.append(
            pystray.MenuItem(
                "Switch to Manual mode",
                _on_tray_set_quick_tunnel_mode,
            ),
        )

    # Add firewall permission controls
    menu_items.append(pystray.Menu.SEPARATOR)
    menu_items.extend(_firewall_menu_items())

    # Add auto-start controls
    menu_items.append(pystray.Menu.SEPARATOR)
    auto_start_enabled = get_auto_start()
    if auto_start_enabled:
        menu_items.append(
            pystray.MenuItem("Auto-start: Enabled (starts at sign-in)", None, enabled=False),
        )
        menu_items.append(
            pystray.MenuItem(
                "Disable auto-start",
                _on_tray_disable_auto_start,
            ),
        )
    else:
        menu_items.append(
            pystray.MenuItem("Auto-start: Disabled", None, enabled=False),
        )
        menu_items.append(
            pystray.MenuItem(
                "Enable auto-start (start at sign-in)",
                _on_tray_enable_auto_start,
            ),
        )

    # Add notification controls
    menu_items.append(pystray.Menu.SEPARATOR)
    if get_toast_enabled():
        menu_items.append(
            pystray.MenuItem("Notifications: Windows toast", None, enabled=False),
        )
        menu_items.append(
            pystray.MenuItem(
                "Use the tray balloon only (no modern toast)",
                _on_tray_disable_toasts,
            ),
        )
    else:
        menu_items.append(
            pystray.MenuItem("Notifications: tray balloon only", None, enabled=False),
        )
        menu_items.append(
            pystray.MenuItem(
                "Use modern Windows toasts",
                _on_tray_enable_toasts,
            ),
        )

    menu_items.extend([
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Restart Server",
            _on_tray_restart_server,
            enabled=lambda item: not _restart_controller.busy,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit J-Cloud Server", _on_tray_quit),
    ])

    return pystray.Menu(*menu_items)


def start_tray_icon():

    global _tray_icon

    menu = _build_tray_menu()

    _tray_icon = pystray.Icon("j_cloud", _make_tray_image(), "J-Cloud Server", menu)

    threading.Thread(target=_tray_icon.run, daemon=True).start()

    logger.info("System tray icon started.")


# =========================================================
# Startup
# =========================================================


@app.on_event("startup")
def startup_db_seed():

    # -----------------------------------------------------
    # J-Cloud never exposes the user's home profile directly.
    #
    # On first run it creates <home>\MyCloud as the initial
    # allowed folder. The sandbox root itself (the home
    # directory) is never authorised for access - only
    # explicitly added subfolders are served.
    # -----------------------------------------------------

    db = SessionLocal()

    try:

        root = SANDBOX_ROOT or ensure_sandbox_root()

        if not os.path.isdir(root):

            logger.warning("Configured sandbox root is missing: %s", root)

            return

        if not is_inside_sandbox(root):

            logger.error("Configured sandbox root failed validation: %s", root)

            return

        existing_folders = db.query(AllowedFolderModel).count()

        if existing_folders == 0:

            # Seed the MyCloud subdirectory, never the home directory itself.
            mycloud_dir = os.path.join(root, DEFAULT_ROOT_FOLDER_NAME)

            try:
                os.makedirs(mycloud_dir, exist_ok=True)
            except OSError as exc:
                logger.error("Could not create J-Cloud folder: %s", exc)
                return

            if not is_inside_sandbox(mycloud_dir):

                logger.error("J-Cloud folder failed validation: %s", mycloud_dir)

                return

            default_folder = AllowedFolderModel(
                folder_alias="J-Cloud",
                absolute_path=os.path.normpath(mycloud_dir),
            )

            db.add(default_folder)

            db.commit()

            logger.info("Seeded J-Cloud folder: %s", default_folder.absolute_path)

    finally:

        db.close()


@app.on_event("startup")
def startup_cloudflare_tunnel():

    # Respect user's Quick Tunnel mode preference
    mode = get_quick_tunnel_mode()
    if mode == "automatic":
        logger.info("Quick Tunnel mode: Automatic - starting tunnel on demand")
        start_cloudflare_tunnel(local_port=8000)
    else:
        logger.info("Quick Tunnel mode: Manual - tunnel will not start automatically")
        # Do not start tunnel automatically in manual mode


@app.on_event("startup")
def startup_auto_start_task():
    """Manage the Windows scheduled task for auto-start based on user preference."""
    if load_auto_start():
        if not _manage_auto_start_task(True):
            logger.error(
                "Auto-start is enabled but its Windows task could not be "
                "registered; J-Cloud will not start at sign-in."
            )
    else:
        _manage_auto_start_task(False)


@app.on_event("startup")
def startup_log_banner():

    logger.info("=" * 50)

    logger.info("J-Cloud Server starting — version 0.7.0")

    if _lan_cert_sha256:
        logger.info(
            "Local network address: https://%s:%s", get_local_ip(), LAN_HTTPS_PORT
        )
    else:
        logger.warning("Local network address: none (secure Wi-Fi is off).")

    logger.info(
        "J-Cloud folder: %s",
        SANDBOX_ROOT if SANDBOX_ROOT else "(not set)",
    )

    logger.info("Log file: %s", LOG_FILE)

    logger.info("=" * 50)

    start_tray_icon()

    # Tell the user the server started successfully. The tray icon now
    # exists, so the balloon fallback can be shown. This runs inside the
    # FastAPI startup event, which only runs on the first process start
    # (tray restarts use lifespan="off"); a successful tray restart
    # clears the guard in _verify_restart so this text is announced again.
    # It is best-effort and never blocks or delays startup.
    _notify_startup_once()


@app.on_event("startup")
def startup_recovery_display():
    """Refresh the display-only recovery summary once. Never resume."""

    def worker():
        try:
            time.sleep(1.5)
            if not _online_user_token:
                load_online_user_token()
            refresh_recovery_display_on_startup()
        except Exception as exc:
            logger.warning("Could not refresh the recovery display: %s", exc)

    threading.Thread(target=worker, daemon=True).start()


# =========================================================
# Pydantic Schemas
# =========================================================


class UserCreate(BaseModel):

    username: str

    password: str

    device_name: Optional[str] = None

    device_token: Optional[str] = None


class DeviceRegister(BaseModel):

    device_name: str

    device_token: str


class FolderAdd(BaseModel):

    folder_alias: str

    absolute_path: str


class FileItem(BaseModel):

    name: str

    path: str

    is_directory: bool

    size_bytes: int

    modified_time: str


class DirectoryContents(BaseModel):

    current_path: str

    items: List[FileItem]

    # F3 / D02: paging. total is the full number of entries in the
    # folder; offset and limit describe the page returned (limit None
    # means the whole folder, which is what older apps get).
    total: Optional[int] = None

    offset: int = 0

    limit: Optional[int] = None


class RenameRequest(BaseModel):

    old_path: str

    new_name: str


class DeleteRequest(BaseModel):

    target_path: str


class CreateFolderRequest(BaseModel):

    parent_directory: Optional[str] = None

    folder_name: str


class CopyRequest(BaseModel):

    source_paths: List[str]

    destination_directory: str

    conflict_resolution: Optional[str] = "rename"  # rename, replace, skip


class MoveRequest(BaseModel):

    source_paths: List[str]

    destination_directory: str

    conflict_resolution: Optional[str] = "rename"  # rename, replace, skip


# =========================================================
# System & Setup Endpoints
# =========================================================


# F9: public health check.
#
# No sign-in, so the app can find this laptop on the network and
# check the tunnel before it has a session. It says only that a
# J-Cloud laptop server is running and which version: no paths,
# account, pairing or device details.
@app.api_route("/api/v1/health", methods=["GET", "HEAD"])
def health():

    # F10: the app shows cloud saves only when "exports" is listed.
    # S9: "lan_tls" means check-code pairing and HTTPS on
    # lan_https_port are available.
    features = ["exports"]

    if _lan_cert_sha256:
        features.append("lan_tls")

    return {
        "status": "ok",
        "service": "j-cloud-laptop",
        "version": app.version,
        "features": features,
        "lan_https_port": LAN_HTTPS_PORT if _lan_cert_sha256 else None,
    }


# =========================================================
# Local Session Renewal
# =========================================================


class LocalRenewalRequest(BaseModel):
    device_id: str


@app.post("/api/v1/auth/local-renewal")
def local_renewal(
    request: Request,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    """
    Renew a local session token using the phone's online access JWT.
    
    The phone presents its online access token. The laptop validates it
    with the online backend, then verifies the laptop's device identity
    belongs to that user by calling /auth/device-session.

    If the laptop has lost its own online refresh token, this is also the
    only path that may recover it: /auth/device-session issues a fresh
    refresh token for the SAME device id after proving that the phone's
    account owns that device.
    """

    global _online_refresh_token

    # Captured before any work: False means the laptop has no usable
    # online sign-in, so this request is a recovery attempt.
    had_refresh_token = bool(_online_refresh_token)
    
    # Extract phone's online access token
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Missing or malformed Authorization header.",
        )
    
    phone_user_token = authorization.removeprefix("Bearer ").strip()
    
    if not phone_user_token:
        raise HTTPException(
            status_code=401,
            detail="Invalid authorization token.",
        )
    
    # Validate phone's token with online backend (no local JWT_SECRET)
    try:
        phone_user = validate_phone_user_token(phone_user_token)
    except requests.RequestException:
        raise CodedHTTPException(
            status_code=503,
            code="online_unreachable",
            detail=(
                "Could not verify authentication with online service. "
                "Please check internet connection and try again."
            ),
        )
    
    if not phone_user:
        # Token invalid, expired, or forbidden
        raise HTTPException(
            status_code=401,
            detail="Online authentication token is invalid or expired.",
        )
    
    phone_user_id = phone_user.get("id")
    if not phone_user_id:
        raise HTTPException(
            status_code=401,
            detail="Invalid token payload.",
        )
    
    # Read persisted device identity (read-only, no creation)
    device_token = get_persisted_device_id()
    if not device_token:
        raise HTTPException(
            status_code=404,
            detail="Laptop device identity not found. Please pair again.",
        )

    # ---------------------------------------------------------
    # Local ownership checks (before any token is minted)
    # ---------------------------------------------------------
    device_record = (
        db.query(DeviceModel)
        .filter(DeviceModel.device_token == device_token)
        .first()
    )

    if device_record is None:
        # The persisted identity is not a device this laptop registered.
        # That is a missing pairing record, not a revocation: 404 lets the
        # phone ask for a fresh pairing without clearing anything.
        raise HTTPException(
            status_code=404,
            detail="Laptop device identity is not registered. Please pair again.",
        )

    if not device_record.is_active:
        # A revoked device must never receive a new local session, and a
        # recovery attempt must never resurrect it.
        raise HTTPException(
            status_code=403,
            detail="This laptop has been revoked. Please pair again.",
        )

    pairing_record = load_pairing_record()

    if pairing_record is not None:
        paired_local_user = pairing_record.get("local_user_id")

        if paired_local_user is not None and int(paired_local_user) != int(
            device_record.user_id
        ):
            raise HTTPException(
                status_code=401,
                detail=(
                    "This laptop is now paired to a different account. "
                    "Please pair again."
                ),
            )

        paired_online_user = pairing_record.get("online_user_id")

        if paired_online_user is not None:
            try:
                paired_online_user = int(paired_online_user)
            except (TypeError, ValueError):
                paired_online_user = None

            if (
                paired_online_user is not None
                and paired_online_user != int(phone_user_id)
            ):
                raise HTTPException(
                    status_code=401,
                    detail=(
                        "This laptop is now paired to a different account. "
                        "Please pair again."
                    ),
                )

    # Recovery mints a laptop refresh token. Restrict that credential
    # operation to LAN/relay requests; a remote tunnel caller may still
    # renew an existing session but may not recreate a lost sign-in.
    if not had_refresh_token:
        is_relay_request = bool(request.headers.get("X-JCloud-Relay"))

        if is_remote_cloudflare_request(request) and not is_relay_request:
            logger.warning(
                "Refused laptop sign-in recovery over a remote tunnel request."
            )
            raise CodedHTTPException(
                status_code=503,
                code="laptop_signin_unavailable",
                detail=(
                    "The laptop could not renew its sign-in for this remote "
                    "request. Try again on the local network."
                ),
            )
    
    # Verify device ownership via online backend
    # This calls /auth/device-session with the PHONE's token
    # Backend checks: device.device_id == requested AND device.user_id == phone_user_id
    #
    # D54-style serialisation: device-session REVOKES the laptop's
    # previous refresh session and issues a new refresh token. The call
    # and the persistence of its result must therefore happen under the
    # same lock. Otherwise two concurrent renewals can finish out of
    # order and leave the OLDER, already-revoked token on disk, so the
    # next background refresh presents a spent token and the backend
    # revokes the whole session family. Serialising calls keeps the
    # persisted token equal to the newest one the backend issued.
    try:
        with _online_refresh_lock:
            response = requests.post(
                f"{ONLINE_BACKEND_URL}/api/v1/auth/device-session",
                headers={
                    "Authorization": f"Bearer {phone_user_token}",
                    "Content-Type": "application/json",
                },
                json={"device_id": device_token},
                timeout=10,
            )

            if response.status_code == 404:
                # Device not registered to this user
                raise HTTPException(
                    status_code=404,
                    detail="This laptop is not registered to your account.",
                )

            if response.status_code == 403:
                # Device revoked
                raise HTTPException(
                    status_code=403,
                    detail="This laptop has been revoked. Please pair again.",
                )

            if response.status_code != 200:
                logger.warning(
                    "Device-session verification failed: %s - %s",
                    response.status_code,
                    response.text,
                )
                raise CodedHTTPException(
                    status_code=503,
                    code="online_error",
                    detail=(
                        "Could not verify device authorization. Please try again."
                    ),
                )

            # Success - backend rotated the laptop's online refresh token
            # The response contains the new refresh_token
            data = response.json()
            new_refresh_token = data.get("refresh_token")

            if new_refresh_token:
                # Persist the rotated refresh token
                _online_refresh_token = new_refresh_token
                save_online_refresh_token(new_refresh_token)
                logger.info("Laptop online refresh token rotated during renewal.")

                if not had_refresh_token:
                    # This renewal recovered a laptop that had lost its
                    # sign-in. Exchange the new refresh token for an access
                    # token now (unlocked variant: this thread already holds
                    # _online_refresh_lock). If that exchange fails
                    # temporarily the refresh token is still persisted, so
                    # the next authenticated request can retry.
                    if _refresh_online_access_token_locked():
                        logger.info(
                            "Recovered laptop online sign-in during local renewal."
                        )
                    else:
                        logger.warning(
                            "Laptop sign-in refresh token restored, but the "
                            "access token could not be refreshed yet."
                        )

    except requests.RequestException as e:
        logger.warning("Could not reach online backend for device verification: %s", e)
        raise CodedHTTPException(
            status_code=503,
            code="online_unreachable",
            detail=(
                "Could not verify device authorization. Please check internet connection."
            ),
        )
    
    # Find or create local user for this online account
    local_user = get_or_create_local_user(db, phone_user)
    
    # Issue new local session token
    local_token = issue_session(db, local_user.id, device_id=None)
    
    logger.info("Local session renewed for user_id=%s", local_user.id)
    
    return {
        "local_token": local_token,
        "expires_at": (_utcnow() + SESSION_LIFETIME).isoformat(),
    }


# =========================================================
# Public System Status (minimal, no auth)
# =========================================================


@app.get("/api/v1/system/status")
def system_status():
    """
    Public health check endpoint.
    
    Returns minimal information: service status, version, pairing existence,
    and LAN TLS availability. No device IDs, tokens, or sensitive data.
    
    Neither `paired` nor `local_pairing_record_exists` claims that online
    authorization is currently valid. They describe local pairing state only.
    This endpoint makes no network request to the online backend.
    """
    # Check if a local pairing record exists (device identity persisted on disk)
    device_token = get_persisted_device_id()
    local_pairing_record_exists = bool(device_token) and device_token.strip() != ""    # `paired` means: a local device identity exists on disk AND a
    # corresponding local DeviceModel record exists for it. It does NOT mean
    # online authorization is currently valid — that is a separate question
    # answered by the online backend.
    #
    # `local_pairing_record_exists` only means a device identity file exists
    # on disk; it does not require a matching DeviceModel record. The two
    # fields can diverge: file present but no DB record => true, false.
    paired = False
    if local_pairing_record_exists:
        db = SessionLocal()
        try:
            # Check if a DeviceModel record matches this device identity
            paired = (
                db.query(DeviceModel)
                .filter(DeviceModel.device_token == device_token)
                .first()
                is not None
            )
        finally:
            db.close()
    
    features = ["exports"]
    if _lan_cert_sha256:
        features.append("lan_tls")
    
    recovery_display = load_recovery_display() or {}
    pending_recovery = bool(
        recovery_display.get("attempt_id")
        and recovery_display.get("state") not in (None, "completed", "cancelled")
    )

    return {
        "status": "ok",
        "service": "j-cloud-laptop",
        "version": app.version,
        "paired": paired,
        "local_pairing_record_exists": local_pairing_record_exists,
        "lan_tls_available": bool(_lan_cert_sha256),
        "lan_https_port": LAN_HTTPS_PORT if _lan_cert_sha256 else None,
        "home_directory": os.path.expanduser("~"),
        # Display-only; never used to authorize Resume.
        "pending_pairing_recovery": pending_recovery,
        "last_checked_at": recovery_display.get("last_checked_at"),
    }


@app.get("/")
def root(current_user: dict = Depends(require_auth)):

    return {"status": "online"}


@app.get("/api/v1/system/tunnel-url")
def get_tunnel_url_endpoint(current_user: dict = Depends(require_auth)):

    return {"tunnel_url": get_tunnel_url()}


@app.get("/api/v1/storage")
def get_storage_info(current_user: UserModel = Depends(require_auth)):

    root_drive = "C:\\" if os.name == "nt" else "/"

    total, used, free = shutil.disk_usage(root_drive)

    return {
        "used_bytes": used,
        "total_bytes": total,
        "free_bytes": free,
        "used_gb": round(used / (1024**3), 2),
        "total_gb": round(total / (1024**3), 2),
    }


# =========================================================
# Online Backend Registration & Pairing Config
# =========================================================

ONLINE_BACKEND_URL = os.getenv(
    "ONLINE_BACKEND_URL", "https://j-cloud-online.fastapicloud.dev"
)

_subscription_cache = {
    "plan": "LOCKED",
    "status": "inactive",
    "checked_at": 0,
}

# Protected JSON record of the last successful subscription verdict:
# {"plan", "status", "checked_at", "online_user_id"}. Restored at
# startup so LAN browsing survives an offline restart, and served
# immediately to LAN requests while it exists.
SUBSCRIPTION_CACHE_FILE = os.path.join(
    USER_DATA_DIR,
    ".subscription_cache",
)

# Owner-approved cap on how long a subscription verdict may be served
# without a successful check against the Online Backend.
#
# ``checked_at`` is only written by a *successful* fetch, so a laptop
# with internet keeps this fresh (the 5-minute cache window below does
# that on its own). The cap only bites once the laptop has been unable
# to reach the backend for longer than this, and it is what stops the
# offline LAN window from being unbounded: without it, a record written
# the last day the laptop saw the internet would keep granting file
# access indefinitely, limited only by the 30-day local session token.
#
# It is deliberately the SAME bound as
# DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS, not its own number: the offline
# LAN window then has exactly one expiry moment, and a change to the
# device cap cannot silently open a longer entitlement window (or
# shorten one). Raising either cap alone now requires editing the other
# too, which keeps the two records from drifting apart.
SUBSCRIPTION_CACHE_MAX_AGE_SECONDS = DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS

# One deadline covers the whole pre-header download preflight
# (subscription check + usage call). It stays well inside the phone's
# 30 s response-head timer, leaving room for the relay leg. A tight
# deadline can only deny a request, never grant one.
DOWNLOAD_PREFLIGHT_BUDGET_SECONDS = 12.0

# Guards _subscription_cache reads and writes. The cache warmer and
# request handlers can refresh concurrently, so a plain assignment is
# not enough to make the pair (plan, status, checked_at) consistent.
_subscription_cache_lock = threading.RLock()

# Serialises subscription fetches. Without this, a periodic warm and a
# request can stampede the backend and both spend the same access token.
_subscription_fetch_lock = threading.Lock()

# True when the most recent forced fetch reached the backend and got a
# 200. The cache warmer uses this to back off; it is diagnostic state,
# never an access decision.
_subscription_last_fetch_ok = True

# Incremented whenever the cached account changes. A fetch that started
# under the previous account must not write its verdict after a re-pair.
_subscription_cache_generation = 0

# When the request path last ATTEMPTED a subscription fetch, successful or
# not. Only a successful fetch writes ``checked_at``, so without this stamp a
# failing backend made every later relayed request repeat the fetch and queue
# on ``_subscription_fetch_lock`` - one backend timeout per request. A recent
# attempt reuses the cached verdict instead.
_subscription_last_attempt_at = 0.0

# How long a failed attempt suppresses the next fetch. Longer than one slow
# backend round trip, far shorter than the 300 s verdict window, so a
# recovered backend is still noticed promptly.
SUBSCRIPTION_FETCH_RETRY_SECONDS = 30.0

# A relayed request that already has a cached verdict must not queue behind a
# live fetch for longer than this. With no verdict at all it keeps the
# unbounded wait: there is nothing to fall back on, and refusing outright
# would deny a freshly paired, legitimately entitled phone.
RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS = 2.0


def _remaining_seconds(deadline):
    """Seconds left before a monotonic deadline (None means unlimited)."""

    if deadline is None:
        return None

    return deadline - time.monotonic()


def _preflight_expired(deadline):
    remaining = _remaining_seconds(deadline)

    return remaining is not None and remaining <= 0


def _bounded_timeout(deadline, limit):
    """A requests timeout no larger than the budget still available.

    Returns ``limit`` unchanged when there is no deadline, so existing
    callers keep their exact behavior. Returns None when the budget is
    already spent, so the caller can stop before opening a socket.
    """

    remaining = _remaining_seconds(deadline)

    if remaining is None:
        return limit

    if remaining <= 0:
        return None

    return max(0.1, min(float(limit), remaining))


def _preflight_timeout_error(stage):
    """The coded reply used when the download preflight budget is spent."""

    logger.warning("Download preflight budget exhausted during %s.", stage)

    return CodedHTTPException(
        status_code=503,
        code="download_preflight_timeout",
        detail=(
            "J-Cloud couldn't finish checking this download in time. "
            "The laptop's internet connection may be slow; try again."
        ),
    )


def reset_subscription_cache():
    """Reset the cached subscription to its unloaded state.

    Called when the laptop is re-paired to a different account so the
    previous account's plan cannot be served to the new account (or
    vice versa) while the cache is still within its 5-minute window.
    """
    global _subscription_cache, _subscription_cache_generation
    global _subscription_last_attempt_at

    _subscription_last_attempt_at = 0.0

    with _subscription_cache_lock:

        _subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }

        _subscription_cache_generation += 1

        _clear_persisted_subscription_cache()

    logger.info("Subscription cache reset (account changed).")


def _subscription_verdict_available() -> bool:
    """True once a fetch has produced a verdict for the current account."""

    with _subscription_cache_lock:
        return _subscription_cache["checked_at"] > 0


def _subscription_verdict_fresh() -> bool:
    """True when the cached verdict is recent enough to still be served.

    Companion to [_subscription_verdict_available]: a verdict can exist
    and still be too old to trust offline. ``checked_at`` is only ever
    written by a successful fetch, so an old stamp means every fetch
    since then failed to reach the Online Backend. Anything missing,
    unparseable or dated in the future fails closed, exactly as the
    persisted last-verified device record does.
    """

    try:
        with _subscription_cache_lock:
            checked_at = float(_subscription_cache.get("checked_at", 0))
    except (TypeError, ValueError):
        return False

    if checked_at <= 0:
        return False

    if time.time() - checked_at < 0:
        return False

    return (
        time.time() - checked_at
        < SUBSCRIPTION_CACHE_MAX_AGE_SECONDS
    )


def _persist_subscription_cache(plan: str, status: str, checked_at: float) -> None:
    try:
        payload = {
            "plan": plan,
            "status": status,
            "checked_at": checked_at,
            "online_user_id": _online_account_id_from_pairing(),
        }
        _write_secret(SUBSCRIPTION_CACHE_FILE, json.dumps(payload))
    except Exception as e:
        logger.warning("Could not persist subscription cache: %s", e)


def _clear_persisted_subscription_cache() -> None:
    try:
        if os.path.exists(SUBSCRIPTION_CACHE_FILE):
            os.remove(SUBSCRIPTION_CACHE_FILE)
    except OSError as e:
        logger.warning("Could not clear persisted subscription cache: %s", e)


def _load_persisted_subscription_cache() -> bool:
    """Restore the persisted subscription verdict when it matches the pairing."""

    global _subscription_cache

    try:
        raw = _read_secret(SUBSCRIPTION_CACHE_FILE)

        if not raw:
            return False

        data = json.loads(raw)

        if not isinstance(data, dict):
            return False

        plan = str(data.get("plan", "")).upper()
        status = str(data.get("status", "")).lower()

        try:
            checked_at = float(data.get("checked_at", 0))
        except (TypeError, ValueError):
            return False

        if plan not in ("LOCKED", "BASIC", "PREMIUM") or not status:
            return False

        if checked_at <= 0:
            return False

        if time.time() - checked_at >= SUBSCRIPTION_CACHE_MAX_AGE_SECONDS:
            logger.info(
                "Persisted subscription verdict is older than the %s s "
                "cap; ignoring it.",
                SUBSCRIPTION_CACHE_MAX_AGE_SECONDS,
            )
            return False

        stored_online_id = data.get("online_user_id")
        current_online_id = _online_account_id_from_pairing()

        if stored_online_id is not None and current_online_id is not None:
            try:
                if int(stored_online_id) != int(current_online_id):
                    return False
            except (TypeError, ValueError):
                return False

        with _subscription_cache_lock:
            _subscription_cache = {
                "plan": plan,
                "status": status,
                "checked_at": checked_at,
            }

        logger.info(
            "Persisted subscription cache restored: %s / %s", plan, status
        )
        return True

    except Exception as e:
        logger.warning("Could not load persisted subscription cache: %s", e)
        return False


def get_online_subscription_status(force=False, fail_closed=False, deadline=None):
    """Return the cached (or freshly fetched) subscription.

    ``deadline`` is an optional ``time.monotonic()`` budget shared with the
    usage check. When it is spent, the check stops before opening a socket
    and returns the cached verdict; it never grants access. ``None`` keeps
    the old unbounded behavior for every non-download caller.
    """

    global _subscription_cache, _subscription_last_fetch_ok, _subscription_cache_generation
    global _subscription_last_attempt_at

    # No online account yet
    if not _online_user_token:
        return {
            "plan": "LOCKED",
            "status": "inactive",
        }

    # Use cached result for 5 minutes unless forced
    #
    # The 5-minute window is a freshness optimisation for a verdict that
    # already passed the age cap above (``_subscription_verdict_fresh``),
    # so it can only ever return a capped verdict here.
    now = time.time()

    def cached_status(require_fresh=False):
        # fail_closed exists to refuse remote access when the backend
        # cannot be checked. A fetch that ANOTHER request just completed
        # is a successful check, so it must not be turned into LOCKED.
        if fail_closed and not require_fresh:
            return {
                "plan": "LOCKED",
                "status": "inactive",
            }

        # The age cap applies to EVERY caller, including LAN. A verdict
        # past the cap was written before the laptop last saw the backend
        # more than SUBSCRIPTION_CACHE_MAX_AGE_SECONDS ago, so no backend
        # answer backs it any more. Serving it here - from the retry
        # window, an exhausted deadline, a failed refresh or a non-200 -
        # is what would make the offline LAN window unbounded: the
        # require_auth device cap is the only other bound and raising
        # either one alone must not open a longer entitlement window.
        # ``require_fresh`` is set only after another request wrote a new
        # ``checked_at``, which by construction is inside the cap.
        if not require_fresh and not _subscription_verdict_fresh():
            logger.warning(
                "Cached subscription verdict is older than the %s s cap; "
                "denying access instead of serving it.",
                SUBSCRIPTION_CACHE_MAX_AGE_SECONDS,
            )
            return {
                "plan": "LOCKED",
                "status": "inactive",
            }

        with _subscription_cache_lock:
            return {
                "plan": _subscription_cache["plan"],
                "status": _subscription_cache["status"],
            }

    with _subscription_cache_lock:
        cached_at = _subscription_cache["checked_at"]
        attempted_at = _subscription_last_attempt_at
        generation = _subscription_cache_generation

    if not force and now - cached_at < 300:

        return cached_status()

    # The last attempt may have FAILED, which leaves ``checked_at`` old.
    # Reuse the cached verdict for a short window instead of making every
    # later request (each relayed upload chunk, each retried download) spend
    # its own backend timeout, serialised behind the single-flight lock.
    if not force and now - attempted_at < SUBSCRIPTION_FETCH_RETRY_SECONDS:

        logger.info(
            "Subscription check failed or was skipped recently; "
            "using the cached subscription."
        )

        return cached_status()

    if _preflight_expired(deadline):
        logger.warning(
            "Download preflight budget exhausted before the subscription "
            "check; using the cached subscription."
        )
        return cached_status()

    requested_at = now
    wait = _remaining_seconds(deadline)

    if wait is None:
        acquired = _subscription_fetch_lock.acquire()
    else:
        acquired = _subscription_fetch_lock.acquire(timeout=max(0.1, wait))

    if not acquired:
        logger.warning(
            "Download preflight budget exhausted waiting for another "
            "subscription refresh; using the cached subscription."
        )
        return cached_status()

    try:

        # Another request or the cache warmer may have refreshed while we
        # waited. Reuse that result instead of presenting a second fetch.
        with _subscription_cache_lock:
            refreshed_while_waiting = (
                _subscription_cache["checked_at"] >= requested_at
            )
            attempted_while_waiting = (
                _subscription_last_attempt_at > attempted_at
            )

        if refreshed_while_waiting:
            # The cache write proves a fetch succeeded after we arrived;
            # use its verdict even for a fail-closed remote caller.
            return cached_status(require_fresh=True)

        if attempted_while_waiting:
            # Another caller's attempt ran while we queued and did not
            # produce a fresh verdict (handled above). Repeating that round
            # trip is what made a burst of relayed chunks pay one timeout
            # each. ``cached_status()`` still fails closed for a remote
            # caller, because only a completed fetch can grant.
            logger.info(
                "Subscription check already attempted while queued; "
                "using the cached subscription."
            )

            return cached_status()

        timeout = _bounded_timeout(deadline, 5)

        if timeout is None:

            logger.warning(
                "Download preflight budget exhausted before the subscription "
                "request; using the cached subscription."
            )

            return cached_status()

        # Stamp the attempt before opening a socket. A failure leaves
        # ``checked_at`` untouched, and this stamp is what stops the next
        # relayed request from repeating the same timeout.
        with _subscription_cache_lock:
            _subscription_last_attempt_at = time.time()

        response = requests.get(
            f"{ONLINE_BACKEND_URL}/api/v1/subscriptions/status",
            headers={"Authorization": f"Bearer {_online_user_token}"},
            timeout=timeout,
        )

        # -------------------------------------------------
        # Access token expired → refresh and retry
        # -------------------------------------------------

        if response.status_code == 401:

            logger.info(
                "Online access token expired while "
                "checking subscription. Refreshing..."
            )

            refresh_timeout = _bounded_timeout(deadline, 10)

            if refresh_timeout is None:

                _subscription_last_fetch_ok = False

                logger.warning(
                    "Download preflight budget exhausted before the token "
                    "refresh; using the cached subscription."
                )

                return cached_status()

            if refresh_online_access_token(timeout=refresh_timeout):

                logger.info(
                    "Online access token refreshed. " "Retrying subscription check..."
                )

                retry_timeout = _bounded_timeout(deadline, 5)

                if retry_timeout is None:

                    _subscription_last_fetch_ok = False

                    logger.warning(
                        "Download preflight budget exhausted after the token "
                        "refresh; using the cached subscription."
                    )

                    return cached_status()

                response = requests.get(
                    f"{ONLINE_BACKEND_URL}/api/v1/subscriptions/status",
                    headers={"Authorization": f"Bearer {_online_user_token}"},
                    timeout=retry_timeout,
                )

            else:

                _subscription_last_fetch_ok = False

                logger.warning(
                    "Unable to refresh online access token "
                    "while checking subscription."
                )

                return cached_status()

        if response.status_code != 200:

            _subscription_last_fetch_ok = False

            logger.warning(
                "Subscription check failed: HTTP %s",
                response.status_code,
            )

            return cached_status()

        data = response.json()

        plan = str(data.get("plan", "LOCKED")).upper()

        status = str(data.get("status", "inactive")).lower()

        with _subscription_cache_lock:

            if generation != _subscription_cache_generation:

                logger.info(
                    "Subscription fetch discarded: the paired account "
                    "changed while the check was in flight."
                )

                return cached_status()

            checked_at = time.time()

            _subscription_cache = {
                "plan": plan,
                "status": status,
                "checked_at": checked_at,
            }

            _persist_subscription_cache(plan, status, checked_at)

        _subscription_last_fetch_ok = True

        logger.info(
            "J-CLOUD SUBSCRIPTION: %s / %s",
            plan,
            status,
        )

        return {
            "plan": plan,
            "status": status,
        }

    except requests.RequestException as e:

        _subscription_last_fetch_ok = False

        logger.warning(
            "Subscription check unavailable: %s",
            e,
        )

        return cached_status()

    finally:

        _subscription_fetch_lock.release()


def refresh_subscription_cache() -> dict:
    """Force a fresh subscription fetch from the Online Backend.

    Bypasses the 5-minute cache so the laptop immediately reflects
    a trial activation (or any other entitlement change) made on
    the backend. Returns the same shape as get_online_subscription_status.
    """
    global _subscription_cache, _subscription_cache_generation

    if not _online_user_token:
        with _subscription_cache_lock:
            _subscription_cache = {
                "plan": "LOCKED",
                "status": "inactive",
                "checked_at": 0,
            }
            _subscription_cache_generation += 1
        return {"plan": "LOCKED", "status": "inactive"}

    # Force a fresh fetch by resetting the cache timestamp, then let
    # get_online_subscription_status do the real work. The write is
    # guarded so a concurrent warm/read never sees a half-built cache;
    # the generation bump discards a slower fetch that started earlier
    # and would otherwise overwrite this forced result.
    with _subscription_cache_lock:
        _subscription_cache["checked_at"] = 0
        _subscription_cache_generation += 1

    return get_online_subscription_status(force=True)


# ---------------------------------------------------------
# Online cache warmer
# ---------------------------------------------------------
#
# A download waits on the subscription cache and, for Basic, on the usage
# call before it can send response headers. A cold cache or an access
# token that expires mid-request can spend 5 s + 10 s + 5 s inside that
# wait. This daemon keeps both warm in the background so the request path
# normally finds a fresh cache and a valid token.
#
# It is started from the ``__main__`` entrypoint, not at import time, so
# tests that import ``server.app`` never spawn a network thread. It makes
# no access decision: every gate still runs on the request path.

ONLINE_CACHE_WARM_SECONDS = 240.0
ONLINE_CACHE_RETRY_SECONDS = 900.0
ONLINE_CACHE_MAX_RETRY_SECONDS = 1800.0
ONLINE_TOKEN_REFRESH_WINDOW_SECONDS = 300.0
ONLINE_TOKEN_UNKNOWN_REFRESH_SECONDS = 3000.0


def _jwt_seconds_remaining(token, now=None):
    """Seconds until a JWT's ``exp``, without verifying its signature.

    Used only to schedule a refresh. Returns None when the token is not
    a decodable JWT; no token value is ever logged.
    """

    if not token:
        return None

    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        expiry = float(data["exp"])
    except Exception:  # noqa: BLE001 - opaque/malformed token is not fatal
        return None

    return expiry - (time.time() if now is None else now)


class OnlineCacheWarmer(threading.Thread):
    """Keep the access token and the 5-minute subscription cache warm."""

    def __init__(self):
        super().__init__(name="jcloud-online-cache-warmer", daemon=True)
        self._stop_event = threading.Event()
        self._last_unknown_refresh = 0.0

    def stop(self):
        self._stop_event.set()

    def _refresh_access_token_if_needed(self) -> bool:
        remaining = _jwt_seconds_remaining(_online_user_token)
        now = time.time()

        if remaining is None:
            # Opaque token: no safe expiry to read, so refresh on a fixed
            # 50-minute cadence instead of guessing.
            if now - self._last_unknown_refresh < ONLINE_TOKEN_UNKNOWN_REFRESH_SECONDS:
                return True

            self._last_unknown_refresh = now

        elif remaining > ONLINE_TOKEN_REFRESH_WINDOW_SECONDS:
            return True

        if not refresh_online_access_token(timeout=10):
            logger.warning("Online cache warmer: access token refresh failed.")
            return False

        return True

    def _tick(self) -> bool:
        """Refresh the token and subscription once. False means back off."""

        # The uvicorn startup event restores these too; loading here makes
        # the very first tick (which runs before that event) useful.
        if not _online_user_token:
            load_online_user_token()

        if not _online_refresh_token:
            load_online_refresh_token()

        if not _online_user_token:
            return True

        if _online_refresh_token:
            if not self._refresh_access_token_if_needed():
                return False

        subscription = get_online_subscription_status(force=True)

        if not _subscription_last_fetch_ok:
            logger.warning(
                "Online cache warmer: subscription refresh failed (cached plan=%s).",
                subscription.get("plan", "?"),
            )
            return False

        return True

    def run(self):
        failures = 0

        while not self._stop_event.is_set():
            try:
                ok = self._tick()
            except Exception as exc:  # noqa: BLE001 - the thread must survive
                logger.warning("Online cache warmer tick failed: %s", exc)
                ok = False

            if ok:
                failures = 0
                delay = ONLINE_CACHE_WARM_SECONDS
            else:
                failures += 1
                delay = (
                    ONLINE_CACHE_RETRY_SECONDS
                    if failures == 1
                    else ONLINE_CACHE_MAX_RETRY_SECONDS
                )

            self._stop_event.wait(delay)


@app.post("/api/v1/subscriptions/trial/activate")
def activate_free_trial(current_user: UserModel = Depends(require_auth)):
    """Proxy trial activation to the Online Backend and refresh the
    local subscription cache so the app unlocks immediately.

    The client calls this instead of hitting the backend directly so
    the laptop server can invalidate its 5-minute subscription cache
    after a successful activation. Without this, the app stays locked
    for up to 5 minutes even though the backend has already activated
    the trial.
    """
    if not _online_user_token:
        raise HTTPException(
            status_code=401,
            detail="No online account is paired.",
        )

    try:
        response = requests.post(
            f"{ONLINE_BACKEND_URL}/api/v1/subscriptions/trial/activate",
            headers={"Authorization": f"Bearer {_online_user_token}"},
            timeout=10,
        )
    except requests.RequestException as e:
        logger.warning("Trial activation proxy failed: %s", e)
        raise HTTPException(
            status_code=502,
            detail="Unable to reach the Online Backend.",
        )

    if response.status_code != 200:
        logger.warning(
            "Trial activation proxy returned HTTP %s: %s",
            response.status_code,
            response.text[:200],
        )
        raise HTTPException(
            status_code=response.status_code,
            detail=response.json().get("detail", "Trial activation failed."),
        )

    # Activation succeeded — force-refresh the local cache so the
    # app sees Premium immediately instead of waiting up to 5 minutes.
    refresh_subscription_cache()

    logger.info(
        "Trial activated for user %s and subscription cache refreshed.",
        current_user.username,
    )
    return response.json()


def require_subscription_access(
    request: Request, current_user: UserModel = Depends(require_auth)
) -> UserModel:

    # Relay traffic is tunneled local traffic — use cached subscription
    # like LAN, not force-closed remote checks.
    is_relay_request = bool(request.headers.get("X-JCloud-Relay"))
    is_remote_request = is_remote_cloudflare_request(request)
    is_lan_request = not is_remote_request and not is_relay_request

    # Downloads are the only flow that waits on the online checks after
    # the phone has already sent the request. Give the subscription check
    # and the usage check ONE budget, so neither can silently spend the
    # other's time; the endpoint reuses this value for consume_online_usage.
    download_deadline = None

    if request.url.path == "/api/v1/files/download":

        download_deadline = (
            time.monotonic() + DOWNLOAD_PREFLIGHT_BUDGET_SECONDS
        )

        request.state.download_deadline = download_deadline

    # Normal check:
    # Local access can use the existing subscription-cache behavior.
    #
    # A relayed request that already has a verdict must not queue behind a
    # live fetch (the Quick Tunnel transfer case): give it a short decision
    # budget. With no verdict at all it keeps the unbounded wait, so a
    # freshly paired phone is not denied before its first successful check.
    check_deadline = download_deadline

    if (
        is_relay_request
        and check_deadline is None
        and _subscription_verdict_available()
    ):

        check_deadline = time.monotonic() + RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS

    if is_lan_request and _subscription_verdict_fresh():

        # LAN requests with an existing verdict (in memory or restored from
        # the persisted offline cache) use it immediately. They must not
        # wait on a background/live online refresh just because the
        # 5-minute freshness window expired or the laptop's online token is
        # missing; the background warmer still refreshes it when online.
        #
        # Freshness, not mere availability, is the condition: a verdict can
        # exist and be older than the cap, and serving that one would give
        # an offline laptop an unbounded entitlement. Past the cap the
        # request falls through to a real fetch, and if that fetch cannot
        # reach the backend it is refused rather than served from disk.
        with _subscription_cache_lock:
            subscription = {
                "plan": _subscription_cache["plan"],
                "status": _subscription_cache["status"],
            }

    else:

        subscription = get_online_subscription_status(deadline=check_deadline)

    # Remote Cloudflare access:
    # Always perform a fresh check and fail closed if the
    # Online Backend cannot verify the subscription.
    if is_remote_request and not is_relay_request:

        subscription = get_online_subscription_status(
            force=True,
            fail_closed=True,
            deadline=download_deadline,
        )

        if subscription["plan"] != "PREMIUM" or subscription["status"] != "active":
            logger.warning(
                "Blocked remote access for user '%s': subscription=%s/%s",
                current_user.username,
                subscription["plan"],
                subscription["status"],
            )

            raise HTTPException(
                status_code=403,
                detail=("Premium subscription is required " "for remote access."),
            )

    plan = subscription["plan"]
    status = subscription["status"]

    if plan not in ("BASIC", "PREMIUM") or status != "active":
        logger.warning(
            "Blocked file access for user '%s': " "subscription=%s/%s",
            current_user.username,
            plan,
            status,
        )

        raise HTTPException(
            status_code=403,
            detail=(
                "An active Basic or Premium subscription "
                "is required to access cloud files."
            ),
        )

    return current_user


def require_premium_access(
    current_user: UserModel = Depends(require_auth),
) -> UserModel:
    subscription = get_online_subscription_status()

    if subscription["plan"] != "PREMIUM" or subscription["status"] != "active":
        logger.warning(
            "Blocked folder creation for user '%s': subscription=%s/%s",
            current_user.username,
            subscription["plan"],
            subscription["status"],
        )

        raise HTTPException(
            status_code=403,
            detail="Premium subscription is required to create folders.",
        )

    return current_user


def consume_online_usage(operation: str, deadline=None):
    """
    Ask the Online Backend for permission to perform
    an upload or download.

    Premium:
        Unlimited — allowed immediately.

    Basic:
        Online Backend checks and consumes one daily allowance.

    Locked:
        Blocked.

    ``deadline`` is an optional ``time.monotonic()`` budget shared with
    the subscription check. When it is spent, a Basic check that still
    needs the backend fails with ``download_preflight_timeout`` instead
    of letting the phone time out waiting for headers. ``None`` keeps
    the old unbounded behavior for uploads and existing callers.
    """

    operation = operation.strip().lower()

    if operation not in ("upload", "download"):
        raise HTTPException(
            status_code=400,
            detail="Invalid usage operation.",
        )

    # No online account/token
    if not _online_user_token:
        raise HTTPException(
            status_code=403,
            detail="Online account authentication required.",
        )

    # Check current subscription (same budget as this usage call).
    subscription = get_online_subscription_status(deadline=deadline)

    plan = subscription["plan"]
    status = subscription["status"]

    # Locked users cannot perform file operations
    if plan == "LOCKED" or status != "active":
        raise HTTPException(
            status_code=403,
            detail="An active subscription is required.",
        )

    # Premium is unlimited
    if plan == "PREMIUM":
        return {
            "allowed": True,
            "plan": "PREMIUM",
            "unlimited": True,
        }

    # Basic must ask the Online Backend
    if plan == "BASIC":
        timeout = _bounded_timeout(deadline, 5)

        if timeout is None:
            raise _preflight_timeout_error("usage check")

        try:
            response = requests.post(
                f"{ONLINE_BACKEND_URL}/api/v1/usage/consume",
                headers={
                    "Authorization": f"Bearer {_online_user_token}",
                    "Content-Type": "application/json",
                },
                json={
                    "operation": operation,
                },
                timeout=timeout,
            )

            # -------------------------------------------------
            # Access token expired → refresh and retry
            # -------------------------------------------------

            if response.status_code == 401:

                logger.info(
                    "Online access token expired while "
                    "consuming usage. Refreshing..."
                )

                refresh_timeout = _bounded_timeout(deadline, 10)

                if refresh_timeout is None:
                    raise _preflight_timeout_error("token refresh")

                if refresh_online_access_token(timeout=refresh_timeout):

                    logger.info(
                        "Online access token refreshed. " "Retrying usage check..."
                    )

                    retry_timeout = _bounded_timeout(deadline, 5)

                    if retry_timeout is None:
                        raise _preflight_timeout_error("usage retry")

                    response = requests.post(
                        f"{ONLINE_BACKEND_URL}/api/v1/usage/consume",
                        headers={
                            "Authorization": f"Bearer {_online_user_token}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "operation": operation,
                        },
                        timeout=retry_timeout,
                    )

                else:

                    logger.warning(
                        "Unable to refresh online access token "
                        "while consuming usage."
                    )

                    if _preflight_expired(deadline):
                        raise _preflight_timeout_error("token refresh")

                    raise CodedHTTPException(
                        status_code=503,
                        code="laptop_signin_unavailable",
                        detail=(
                            "This laptop couldn't renew its J-Cloud sign-in "
                            "right now. Your phone pairing is intact; check the "
                            "laptop's internet connection and try again."
                        ),
                    )

        except requests.RequestException as e:

            logger.error(
                "Usage check unavailable: %s",
                e,
            )

            # A request that ran out the shared budget is a timeout, not a
            # generic outage: report the code the app can act on.
            if _preflight_expired(deadline):
                raise _preflight_timeout_error("usage check")

            # Fail closed so Basic users cannot bypass
            # the daily limit if the Online Backend is down.
            raise CodedHTTPException(
                status_code=503,
                code="online_unreachable",
                detail=(
                    "The laptop couldn't reach J-Cloud online to check your "
                    "daily limit. Check its internet connection and try again."
                ),
            )

        if response.status_code == 200:

            data = response.json()

            logger.info(
                "J-CLOUD USAGE ALLOWED: %s / %s",
                operation,
                plan,
            )

            return data

        if response.status_code == 429:

            try:
                detail = response.json().get(
                    "detail",
                    "Daily usage limit reached.",
                )
            except Exception:
                detail = "Daily usage limit reached."

            # S6. The Online Backend sends a structured detail
            # ({"message", "operation", "used", "limit"}). The app
            # only reads a plain-text detail, so pass the message on.
            if isinstance(detail, dict):
                detail = str(detail.get("message") or "Daily usage limit reached.")
            elif not isinstance(detail, str) or not detail.strip():
                detail = "Daily usage limit reached."

            logger.warning(
                "J-CLOUD USAGE LIMIT REACHED: %s",
                operation,
            )

            raise HTTPException(
                status_code=429,
                detail=detail,
            )

        if response.status_code == 403:

            try:
                detail = response.json().get(
                    "detail",
                    "Subscription access denied.",
                )
            except Exception:
                detail = "Subscription access denied."

            raise HTTPException(
                status_code=403,
                detail=detail,
            )

        logger.error(
            "Usage check failed: HTTP %s",
            response.status_code,
        )

        raise CodedHTTPException(
            status_code=503,
            code="usage_check_failed",
            detail=(
                "J-Cloud online couldn't check your daily limit right now. "
                "Try again in a moment."
            ),
        )

    raise HTTPException(
        status_code=403,
        detail="Invalid subscription plan.",
    )


def check_online_usage_allowance(operation: str) -> None:
    """
    S6. Read-only pre-check, run BEFORE an upload is saved.

    Premium:
        Unlimited - returns immediately, no network call.

    Basic:
        Asks the Online Backend how much allowance is left
        (GET /api/v1/usage/status). Raises 429 when none is
        left. Consumes nothing.

    Locked / inactive:
        403, same as consume_online_usage.

    Fails closed (503) if the Online Backend cannot be
    reached. Nothing has been saved at that point, so a
    refusal here never loses a file.
    """

    operation = operation.strip().lower()

    if operation not in ("upload", "download"):
        raise HTTPException(
            status_code=400,
            detail="Invalid usage operation.",
        )

    if not _online_user_token:
        raise HTTPException(
            status_code=403,
            detail="Online account authentication required.",
        )

    subscription = get_online_subscription_status()

    plan = subscription["plan"]
    status = subscription["status"]

    if plan == "LOCKED" or status != "active":
        raise HTTPException(
            status_code=403,
            detail="An active subscription is required.",
        )

    if plan == "PREMIUM":
        return

    if plan != "BASIC":
        raise HTTPException(
            status_code=403,
            detail="Invalid subscription plan.",
        )

    unavailable = CodedHTTPException(
        status_code=503,
        code="usage_check_unavailable",
        detail=(
            "Your daily limit couldn't be checked right now. Try again in " "a moment."
        ),
    )

    def _get_usage_status():
        # Reads the global at call time, so a refreshed
        # token is picked up on the retry.
        return requests.get(
            f"{ONLINE_BACKEND_URL}/api/v1/usage/status",
            headers={"Authorization": f"Bearer {_online_user_token}"},
            timeout=5,
        )

    try:
        response = _get_usage_status()

        if response.status_code == 401:

            logger.info(
                "Online access token expired while "
                "checking usage allowance. Refreshing..."
            )

            if refresh_online_access_token():
                response = _get_usage_status()
            else:
                logger.warning(
                    "Unable to refresh online access token "
                    "while checking usage allowance."
                )
                raise unavailable

    except requests.RequestException as e:

        logger.error("Usage allowance check unavailable: %s", e)

        raise unavailable

    if response.status_code != 200:

        logger.error(
            "Usage allowance check failed: HTTP %s",
            response.status_code,
        )

        raise unavailable

    try:
        data = response.json()
        online_plan = str(data.get("plan") or "").upper()
        used = int(data.get(f"{operation}s_used") or 0)
        limit = data.get(f"{operation}s_limit")
        limit = None if limit is None else int(limit)
    except (ValueError, TypeError, AttributeError) as e:

        logger.error("Usage allowance response unreadable: %s", e)

        raise unavailable

    # The laptop's plan cache can be up to 5 minutes old; the
    # Online Backend's answer is fresher.
    if online_plan == "LOCKED":
        raise HTTPException(
            status_code=403,
            detail="An active subscription is required.",
        )

    # No limit reported (e.g. Premium online). The post-save
    # consume still makes the final decision.
    if limit is None:
        return

    if used >= limit:

        logger.warning(
            "J-CLOUD USAGE LIMIT REACHED (pre-check): %s %s/%s",
            operation,
            used,
            limit,
        )

        raise HTTPException(
            status_code=429,
            detail=f"Daily {operation} limit reached.",
        )


def _live_paired_devices(db):
    """Active devices that still have an unexpired local phone session.

    A device row alone can be a leftover from a superseded account. A live
    session is the local evidence that a phone is still paired to it.
    """
    now = _utcnow()

    return (
        db.query(DeviceModel)
        .join(SessionModel, SessionModel.device_id == DeviceModel.id)
        .filter(
            DeviceModel.is_active.is_(True),
            SessionModel.expires_at > now,
        )
        .distinct()
        .all()
    )


def _has_paired_device_evidence() -> bool:
    """True when this laptop has any record of an existing pairing."""
    if load_pairing_record() is not None:
        return True

    db = SessionLocal()

    try:
        return bool(_live_paired_devices(db))
    except Exception as e:  # noqa: BLE001 - evidence check must not crash callers
        logger.warning("Could not inspect local pairing evidence: %s", e)
        return False
    finally:
        db.close()


def reconcile_pairing_identity() -> bool:
    """Recover the persisted laptop identity from verified local DB state.

    Only acts when the database provides ONE unambiguous paired device: an
    active device row with an unexpired local session. Several live devices
    mean more than one account has a session on this laptop, and guessing
    could hand the pairing to the wrong account; in that case this does
    nothing and the caller must refuse to mint a new identity.

    A persisted identity that matches an existing device row is never
    replaced. Returns True when the persisted identity is trustworthy.
    """
    db = SessionLocal()

    try:
        persisted = get_persisted_device_id()

        if persisted:
            row = (
                db.query(DeviceModel)
                .filter(DeviceModel.device_token == persisted)
                .first()
            )

            if row is not None:
                # Known identity: never overwrite it. Restore the pairing
                # record only when this is provably the single live pairing.
                if row.is_active:
                    candidates = _live_paired_devices(db)

                    if len(candidates) == 1 and candidates[0].id == row.id:
                        if load_pairing_record() is None:
                            save_active_pairing(row.user_id)

                return True

        candidates = _live_paired_devices(db)

        if len(candidates) != 1:
            if candidates:
                logger.warning(
                    "Laptop identity not reconciled: %d active devices have "
                    "live local sessions. Refusing to guess which account is "
                    "paired.",
                    len(candidates),
                )
            return False

        device = candidates[0]

        _write_secret(DEVICE_ID_FILE, device.device_token, allow_unprotected=True)

        if load_pairing_record() is None:
            save_active_pairing(device.user_id)

        logger.info(
            "Recovered laptop device identity %s from the local pairing database.",
            device.device_token,
        )

        return True
    except Exception as e:  # noqa: BLE001 - startup recovery is best effort
        logger.error("Laptop identity reconciliation failed: %s", e)
        return False
    finally:
        db.close()


# S6-3: mirror of the online backend's MAX_DEVICE_ID_LENGTH
# (online_backend.py). The laptop does not import that module; it restates
# the bound so an id the backend will refuse can be recognised locally and
# re-minted instead of being trusted forever.
_DEVICE_ID_MAX_LENGTH = 64


def _is_device_identity(value) -> bool:
    """True when [value] is a laptop device identity, not stray file contents.

    The persisted identity is minted as ``laptop-<hex>`` and the online
    backend stores whatever string it is sent. One predicate decides this
    for both accessors below, so a corrupted ``.device_id`` cannot be
    trusted by one path and refused by the other.

    A bare ``laptop-`` is not an identity: it has no id part. Requiring a
    non-empty suffix matters because the online backend rejects a value
    with no suffix, and a laptop that kept presenting one would never
    reconcile.

    S6-3: the rule below mirrors the online backend's ``_normalize_device_id``
    (online_backend.py) for laptop ids - a ``laptop-`` prefix, a non-empty
    ASCII alphanumeric suffix, and at most ``_DEVICE_ID_MAX_LENGTH``
    characters. The old laxer rule (prefix plus any non-empty suffix, any
    length) accepted ids the backend answers 400 to: such an id was trusted
    locally forever and refused forever, with no self-repair. Requiring the
    same set the backend requires makes "accepted here" and "storable
    online" one set, so an id that can never register falls through to
    reconciliation and a re-mint - the path a clearly corrupt id already
    takes - instead of wedging the laptop. This moves the predicate towards
    the stricter of the two domains, never away from it.
    """

    if not isinstance(value, str) or not value.startswith("laptop-"):
        return False

    suffix = value[len("laptop-") :]

    return (
        bool(suffix)
        and suffix.isascii()
        and suffix.isalnum()
        and len(value) <= _DEVICE_ID_MAX_LENGTH
    )


def get_or_create_device_id() -> str:

    existing = _read_secret(DEVICE_ID_FILE)

    # A present-but-corrupt file is not an identity. Falling through lets
    # reconcile_pairing_identity() recover the real token from unambiguous
    # local DB state instead of handing stray bytes to the online backend.
    if _is_device_identity(existing):

        return existing

    if existing:

        logger.warning(
            "Ignoring a corrupted laptop device identity in %s; "
            "reconciling identity instead.",
            DEVICE_ID_FILE,
        )

    if reconcile_pairing_identity():

        recovered = _read_secret(DEVICE_ID_FILE)

        if _is_device_identity(recovered):

            return recovered

    # Never mint a replacement identity while this laptop has pairing
    # evidence: the new id is unknown online and would be rejected or create
    # a duplicate device. Re-pairing must recover the established identity.
    if _has_paired_device_evidence():

        logger.error(
            "Refusing to create a new laptop device identity: an existing "
            "pairing is present but no device identity could be verified."
        )

        return ""

    new_id = f"laptop-{uuid.uuid4().hex[:8]}"

    # S10: an identifier, not a secret - may fall back to a plain file.
    _write_secret(DEVICE_ID_FILE, new_id, allow_unprotected=True)

    return new_id


def get_persisted_device_id() -> str | None:
    """
    Read the existing persisted laptop device identity.
    
    Does NOT create a new identity - returns None if missing or corrupt.
    Used by renewal flow where device identity must already exist.
    """
    existing = _read_secret(DEVICE_ID_FILE)
    if _is_device_identity(existing):
        return existing
    return None


# =========================================================
# Online Backend Registration
# =========================================================


def _registration_detail(res) -> str:
    try:
        body = res.json()
        if isinstance(body, dict) and isinstance(body.get("detail"), str):
            return body["detail"]
    except Exception:
        pass
    return (res.text or "")[:200]


def _registration_code(res) -> str | None:
    """Package A: the stable code the online backend sent, if any."""
    try:
        body = res.json()
        if isinstance(body, dict) and isinstance(body.get("code"), str):
            code = body["code"].strip()
            if code:
                return code
    except Exception:
        pass

    headers = getattr(res, "headers", None) or {}
    code = headers.get("X-JCloud-Error")
    if isinstance(code, str) and code.strip():
        return code.strip()

    return None


def _record_registration_failure(res) -> None:
    # D54: remember why the online backend refused registration so
    # pair_device() can tell the phone the real reason.
    global _last_registration_failure

    detail = _registration_detail(res)

    if res.status_code == 403:
        kind = "limit"
    elif res.status_code == 409:
        # Package A / E-5 Option A: the only registration 409 is an
        # active device owned by another account. It never means this
        # laptop was removed, so no reactivation state may follow from
        # it, coded or not.
        kind = "device_conflict"
    elif res.status_code == 401:
        kind = "auth"
    elif res.status_code >= 500:
        kind = "unreachable"
    else:
        kind = "other"

    _last_registration_failure = (
        kind,
        f"{res.status_code}: {detail}" if kind == "other" else detail,
    )


def _refresh_rate_limited_message() -> str | None:
    # P3: a 429 from the laptop's own token refresh is a wait, not an
    # expired sign-in.
    if _last_refresh_failure and _last_refresh_failure[0] == 429:
        wait = _last_refresh_failure[1]
        when = f"Wait {wait} seconds" if wait > 0 else "Wait a few minutes"
        return f"Too many sign-in attempts from this laptop. {when}, then try again."
    return None


def reactivate_removed_laptop(user_token: str) -> None:
    """
    D60: the user confirmed on the phone that they want this removed
    laptop back. Ask the online backend to reactivate it for the
    account that owns user_token (the token pairing just checked).

    Returns only when the device is active again. Any refusal raises an
    HTTPException with a message the phone can show. The backend checks
    that the laptop belongs to this account and applies the Basic
    one-laptop limit, so neither is decided here.
    """
    device_id = get_or_create_device_id()

    if not device_id:

        raise CodedHTTPException(
            status_code=503,
            code="laptop_identity_missing",
            detail=(
                "The laptop cannot confirm its own device identity. Restart "
                "J-Cloud Server and try again."
            ),
        )

    url = f"{ONLINE_BACKEND_URL}/api/v1/devices/{device_id}/reactivate"

    try:
        res = requests.post(
            url,
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=15,
        )
    except requests.RequestException as e:
        logger.warning(
            "Could not reach Online Backend to reactivate during pairing: %s", e
        )
        raise CodedHTTPException(
            status_code=503,
            code="online_unreachable",
            detail=(
                "The laptop couldn't reach J-Cloud online. Check its "
                "internet connection and try again."
            ),
        )

    if res.status_code == 200:
        set_reactivation_required(False)
        logger.info("Laptop reactivated during pairing: device_id=%s", device_id)
        return

    detail = _registration_detail(res)
    logger.warning(
        "Reactivation during pairing refused (%s): %s", res.status_code, detail
    )

    if res.status_code == 403:
        # Basic's one-laptop limit counts LAPTOP rows only (0016), so a
        # refusal here is always about another laptop and never about the
        # account's own phone. The backend's detail already names the row
        # it wants revoked; a sentence of our own is added only when it
        # was silent, and that sentence names what the count can block on.
        # Nothing here may describe a phone row as a laptop.
        base = detail.strip()
        if not base:
            base = (
                "Your Basic plan supports one active laptop only. "
                "Remove your other laptop from your device list, "
                "then pair again."
            )
        raise HTTPException(status_code=403, detail=base)

    if res.status_code == 404:
        raise HTTPException(
            status_code=404,
            detail=(
                "This laptop isn't on the account you're signed in to, so it "
                "can't be reactivated. Sign in with the account it was paired to."
            ),
        )

    if res.status_code == 401:
        raise HTTPException(
            status_code=400,
            detail=(
                "Your sign-in expired. Sign out of the app and back in, "
                "then pair again."
            ),
        )

    if res.status_code == 429:
        message = "Too many attempts. Wait a moment, then try again."
        try:
            body = res.json()
            inner = body.get("detail") if isinstance(body, dict) else None
            if isinstance(inner, dict) and isinstance(inner.get("message"), str):
                message = inner["message"]
            elif isinstance(inner, str):
                message = inner
        except Exception:
            pass
        raise HTTPException(status_code=429, detail=message)

    raise HTTPException(
        status_code=502,
        detail=(
            f"The laptop couldn't be reactivated (error {res.status_code}). "
            "Please try again."
        ),
    )


def raise_registration_error() -> None:
    """
    D54: stop pairing with a message the phone can show, instead of
    carrying on to a refresh-session request that cannot succeed.
    """
    kind, detail = _last_registration_failure or ("other", "unknown error")

    if kind == "limit":
        # Basic's one-laptop limit counts LAPTOP rows only (0016), so a
        # refusal is always about another laptop and never about the
        # account's own phone. The backend's detail already names the row
        # it wants revoked; a sentence of our own is added only when it
        # was silent, and that sentence names what the count can block on.
        # Nothing here may describe a phone row as a laptop.
        base = detail.strip()
        if not base:
            base = (
                "Your Basic plan supports one active laptop only. "
                "Remove your other laptop from your device list, "
                "then pair again."
            )
        raise HTTPException(status_code=403, detail=base)

    if kind == "device_conflict":
        # Package A: a stable, truthful code. An active device owned by
        # another account is not removal, so no reactivation is offered.
        raise CodedHTTPException(
            status_code=409,
            code="device_registered_to_other_account",
            detail=(
                detail.strip()
                or (
                    "This laptop is already registered to another active "
                    "account. Contact support if this is an error."
                )
            ),
        )

    if kind == "rate_limited":
        raise HTTPException(status_code=429, detail=detail)

    if kind == "auth":
        # 400, not 401: the phone's laptop session is not the problem.
        raise HTTPException(
            status_code=400,
            detail=(
                "Your sign-in expired. Sign out of the app and back in, "
                "then pair again."
            ),
        )

    if kind == "unreachable":
        raise CodedHTTPException(
            status_code=503,
            code="online_unreachable",
            detail=(
                "The laptop couldn't reach J-Cloud online. Check its "
                "internet connection and try again."
            ),
        )

    raise HTTPException(
        status_code=502,
        detail=(
            f"The laptop couldn't register with your account ({detail}). "
            "Please try again."
        ),
    )


def register_with_online_backend(user_token: str, tunnel_url: str | None = None):
    """
    Registers this local server instance
    with the central online backend.
    """

    global _last_registration_failure
    _last_registration_failure = None

    device_id = get_or_create_device_id()

    if not device_id:

        _last_registration_failure = "laptop_identity_missing"
        logger.error(
            "Registration skipped: no verifiable laptop device identity."
        )

        return None

    device_name = socket.gethostname()

    local_ip = get_local_ip()

    url = f"{ONLINE_BACKEND_URL}" "/api/v1/devices/register"

    payload = {
        "device_id": device_id,
        "device_name": device_name,
        "local_ip": local_ip,
        "tunnel_url": tunnel_url,
    }

    logger.info("REGISTERING ONLINE: tunnel_url=%s", tunnel_url)

    def send_registration(token: str):
        headers = {"Authorization": f"Bearer {token}"}

        # 15 s: the online backend can take several seconds to wake up.
        return requests.post(url, json=payload, headers=headers, timeout=15)

    try:

        # -------------------------------------------------
        # First registration attempt
        # -------------------------------------------------

        res = send_registration(user_token)

        if res.status_code == 200:

            # A successful registration clears any prior
            # reactivation-required state.
            set_reactivation_required(False)

            # Tunnel E2E: the backend mints the traffic key for this
            # laptop and returns it here, on the laptop's own direct
            # connection. It is never fetched through the tunnel.
            try:
                registration = res.json()
            except ValueError:
                registration = {}

            stored = set_tunnel_e2e_key(
                registration.get("tunnel_e2e_key"),
                registration.get("tunnel_e2e_epoch") or 0,
            )

            if not stored:
                logger.warning(
                    "Online backend returned no tunnel E2E key; "
                    "encrypted tunnel requests will answer 503 until "
                    "the backend is updated."
                )

            logger.info(
                "Successfully registered device "
                "'%s' (%s) at %s with Online "
                "Control Backend.",
                device_name,
                device_id,
                local_ip,
            )

            return True

        # -------------------------------------------------
        # Online JWT expired
        # -------------------------------------------------

        if res.status_code == 401:

            logger.warning("Online registration token expired. " "Trying refresh...")

            refreshed = refresh_online_access_token()

            if refreshed:

                logger.info(
                    "Online access token refreshed. " "Retrying registration..."
                )

                # D54: refresh returns True/False, not a token. Use the
                # token it stored (this used to send "Bearer True").
                res = send_registration(_online_user_token)

                if res.status_code == 200:

                    set_reactivation_required(False)

                    logger.info(
                        "Successfully registered device "
                        "'%s' (%s) at %s after token refresh.",
                        device_name,
                        device_id,
                        local_ip,
                    )

                    return True

                logger.warning(
                    "Registration retry failed: " "%s - %s", res.status_code, res.text
                )

                _record_registration_failure(res)

                return False

            logger.warning("Could not refresh online access token.")

            limited = _refresh_rate_limited_message()
            if limited:
                _last_registration_failure = ("rate_limited", limited)
            else:
                _last_registration_failure = ("auth", "online sign-in expired")

            return False

        # -------------------------------------------------
        # Device already active on another account.
        #
        # Package A / E-5 Option A: this is a conflict, not removal.
        # There is no registration response that means "this laptop
        # was removed", so reactivation-required is never set here.
        # -------------------------------------------------

        if res.status_code == 409:

            logger.warning(
                "Device registration refused (409, code=%s): this laptop "
                "is already active on another account.",
                _registration_code(res) or "uncoded",
            )

            _record_registration_failure(res)

            return False

        # -------------------------------------------------
        # Other registration failure
        # -------------------------------------------------

        logger.warning(
            "Failed to register device: " "%s - %s", res.status_code, res.text
        )

        _record_registration_failure(res)

        return False

    except Exception as e:

        logger.warning(
            "Could not reach Online Control " "Backend at %s: %s", ONLINE_BACKEND_URL, e
        )

        _last_registration_failure = ("unreachable", str(e))

        return False


# =========================================================
# Get Online User
# =========================================================


# D54: the online backend rotates the laptop's refresh token on every
# refresh and treats a second use of a spent token as theft (it revokes
# the whole family). Refreshes are therefore serialised, and a caller
# that waited while another thread refreshed reuses that result instead
# of presenting the now-spent token.
_online_refresh_lock = threading.Lock()


def refresh_online_access_token(timeout=None) -> bool:
    """Refresh the access token, optionally within a bounded budget.

    ``timeout`` bounds both the wait for another refresh and the HTTP
    request, so a download's preflight deadline is not spent queued behind
    a slow refresh. ``None`` preserves the original unbounded wait and the
    10 s request timeout for every existing caller.
    """

    presented = _online_refresh_token
    deadline = None if timeout is None else time.monotonic() + timeout

    if timeout is None:
        acquired = _online_refresh_lock.acquire()
    else:
        acquired = _online_refresh_lock.acquire(timeout=max(0.1, timeout))

    if not acquired:
        logger.warning("Timed out waiting for another online token refresh.")
        return False

    try:
        if (
            presented is not None
            and _online_refresh_token is not None
            and _online_refresh_token != presented
        ):
            logger.info("Online access token was already refreshed by another request.")
            return True

        if deadline is not None and time.monotonic() >= deadline:
            logger.warning(
                "Download preflight budget exhausted before the token refresh."
            )
            return False

        request_timeout = (
            10
            if deadline is None
            else max(0.1, deadline - time.monotonic())
        )

        return _refresh_online_access_token_locked(timeout=request_timeout)

    finally:
        _online_refresh_lock.release()


def _refresh_online_access_token_locked(timeout=10) -> bool:
    global _online_user_token, _online_refresh_token, _last_refresh_failure

    _last_refresh_failure = None

    if not _online_refresh_token:
        logger.warning("No online refresh token available.")
        return False

    try:
        response = requests.post(
            f"{ONLINE_BACKEND_URL}/api/v1/auth/refresh",
            json={"refresh_token": _online_refresh_token},
            timeout=timeout,
        )

        if response.status_code != 200:
            logger.warning(
                "Online token refresh failed: %s - %s",
                response.status_code,
                response.text,
            )

            retry_after = 0
            if response.status_code == 429:
                try:
                    retry_after = int(response.json()["detail"]["retry_after"])
                except Exception:
                    try:
                        retry_after = int(response.headers.get("Retry-After", "0"))
                    except ValueError:
                        retry_after = 0

            _last_refresh_failure = (response.status_code, retry_after)

            # P2: 401 (revoked, invalid, expired) and 403 (device
            # revoked) mean this refresh token can never work again.
            # Delete it so it is not retried at every start, which only
            # builds up the online backend's lockout. The next
            # successful pairing creates a new refresh session.
            if response.status_code in (401, 403):
                _online_refresh_token = None
                try:
                    if os.path.exists(REFRESH_TOKEN_FILE):
                        os.remove(REFRESH_TOKEN_FILE)
                except OSError as e:
                    logger.error("Failed to delete online refresh token: %s", e)
                logger.warning(
                    "Online refresh token is no longer valid and was deleted. "
                    "Pair the phone again to create a new one."
                )

            return False

        data = response.json()

        new_token = data.get("token")

        if not new_token:
            logger.warning("Online backend did not return " "a new access token.")
            # S6-1: a 200 whose body carries no token is a backend or
            # proxy contract failure, not a refusal that can never
            # succeed. Record it as a distinct sentinel so the
            # revocation branch in check_revocation_events() does not
            # read "no failure recorded" as "this grant is gone" and
            # sign the laptop out on a deployment bug or a truncated
            # proxy response. -1 cannot be confused with a real HTTP
            # status or with (0, 0) (transport failure), so the laptop
            # keeps its entitlement and retries on the next tick.
            _last_refresh_failure = (-1, 0)
            return False

        # D54: the old refresh token is now spent online. Keep the
        # replacement, or the next refresh is refused as reuse and the
        # laptop loses its sign-in until it is paired again.
        new_refresh_token = data.get("refresh_token")

        if new_refresh_token:
            _online_refresh_token = new_refresh_token
            save_online_refresh_token(new_refresh_token)
        else:
            logger.warning("Online backend did not return a rotated refresh token.")

        _online_user_token = new_token

        save_online_user_token(new_token)

        logger.info("Online access token refreshed successfully.")

        return True

    except requests.RequestException as e:
        logger.warning(
            "Could not reach Online Backend " "for token refresh: %s",
            e,
        )
        _last_refresh_failure = (0, 0)
        return False


def get_online_user(user_token):
    """
    Gets the online account associated
    with the JWT.

    If the access token has expired,
    automatically refresh it and retry.
    """

    global _online_user_token

    try:

        response = requests.get(
            f"{ONLINE_BACKEND_URL}" "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=10,
        )

        # -------------------------------------------------
        # Access token expired/invalid
        # -------------------------------------------------

        if response.status_code == 401:

            logger.info("Online access token expired. " "Attempting automatic refresh.")

            if refresh_online_access_token():

                response = requests.get(
                    f"{ONLINE_BACKEND_URL}" "/api/v1/auth/me",
                    headers={"Authorization": f"Bearer {_online_user_token}"},
                    timeout=10,
                )

            else:

                limited = _refresh_rate_limited_message()
                if limited:
                    raise HTTPException(status_code=429, detail=limited)
                raise HTTPException(
                    status_code=401,
                    detail=("Online account session " "has expired."),
                )

        # -------------------------------------------------
        # Final authentication check
        # -------------------------------------------------

        if response.status_code != 200:

            raise HTTPException(
                status_code=401,
                detail=("Invalid online " "account token"),
            )

        data = response.json()

        if "user" in data:
            return data["user"]

        return data

    except requests.RequestException:

        raise CodedHTTPException(
            status_code=503,
            code="online_unreachable",
            detail=(
                "The laptop couldn't reach j-Cloud online. Check its "
                "internet connection and try again."
            ),
        )


def validate_phone_user_token(user_token: str) -> dict | None:
    """
    Validate a phone's online access token with the online backend.
    
    Does NOT attempt to refresh - this is the PHONE's token, not the laptop's.
    Returns the user payload dict on success, None on 401/403, raises on network error.
    """
    try:
        response = requests.get(
            f"{ONLINE_BACKEND_URL}/api/v1/auth/me",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=5,
        )
        
        if response.status_code == 200:
            data = response.json()
            if "user" in data:
                return data["user"]
            return data
        
        # 401 = invalid/expired token, 403 = forbidden
        return None
        
    except requests.RequestException as e:
        logger.warning("Could not validate phone user token: %s", e)
        raise
# =========================================================
@app.post("/api/v1/users/register")
def register_user():
    raise HTTPException(
        status_code=410,
        detail="Legacy local registration is disabled. Use online account registration and laptop pairing.",
    )


# =========================================================
# Device Registration
# =========================================================


@app.post("/api/v1/devices/register")
def register_device(
    device: DeviceRegister,
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """
    Manual re-registration/rename for an
    already-authenticated user.
    """

    paired = try_pair_device(db, current_user, device.device_name, device.device_token)

    return {
        "message": "Device registered successfully.",
        "device_id": paired.id if paired else None,
    }


# =========================================================
# Startup Online Registration
# =========================================================


# ---------------------------------------------------------
# Firewall permission state.
#
# Tracks whether the user has granted permission to create
# Windows Firewall rules. Persisted across restarts.
# ---------------------------------------------------------

FIREWALL_PERMISSION_FILE = os.path.join(
    USER_DATA_DIR,
    ".firewall_permission",
)


def _load_firewall_permission() -> bool:
    """Load the user's firewall permission preference.

    Returns True if permission was granted, False otherwise.
    Defaults to False (permission not granted).
    """
    try:
        if os.path.exists(FIREWALL_PERMISSION_FILE):
            with open(FIREWALL_PERMISSION_FILE, "r", encoding="utf-8") as f:
                value = f.read().strip().lower()
                return value == "granted"
    except Exception as e:
        logger.warning("Failed to load firewall permission: %s", e)
    return False


def _save_firewall_permission(granted: bool) -> bool:
    """Save the user's firewall permission preference.

    Returns True on success, False on failure.
    """
    try:
        with open(FIREWALL_PERMISSION_FILE, "w", encoding="utf-8") as f:
            f.write("granted" if granted else "denied")
        logger.info("Firewall permission saved: %s", "granted" if granted else "denied")
        return True
    except Exception as e:
        logger.error("Failed to save firewall permission: %s", e)
        return False


# ---------------------------------------------------------
# Verified firewall state.
#
# The preference file records what the USER decided. It does not
# prove that Windows still has matching rules: after an upgrade a
# rule can point at an executable that no longer exists, which is
# exactly how LAN pairing broke before. The tray menu therefore
# reports the outcome of the latest verification, never the
# preference on its own.
# ---------------------------------------------------------

FIREWALL_STATE_ENABLED = "enabled"        # rules read back and matched
FIREWALL_STATE_REPAIR = "repair"          # permission given, rules wrong
FIREWALL_STATE_PERMISSION = "permission"  # user has not granted access
FIREWALL_STATE_UNKNOWN = "unknown"        # not verified, or unreadable

_firewall_state = FIREWALL_STATE_UNKNOWN
_firewall_state_lock = threading.Lock()


def _set_firewall_state(state: str, detail: str = "") -> None:
    """Record the latest verified firewall state for the tray menu."""
    global _firewall_state

    with _firewall_state_lock:
        changed = state != _firewall_state
        _firewall_state = state

    if changed:
        logger.info(
            "Firewall status: %s%s",
            state,
            f" ({detail})" if detail else "",
        )


def _firewall_menu_status():
    """Return (state, label) describing what the tray menu should say.

    "LAN access enabled" is only returned when this process verified the
    rules. A missing or stale verification degrades to "unknown" instead
    of reusing an old success.
    """
    with _firewall_state_lock:
        state = _firewall_state

    if not _load_firewall_permission():
        return FIREWALL_STATE_PERMISSION, "Firewall: Permission required"

    if state == FIREWALL_STATE_ENABLED:
        return state, "Firewall: LAN access enabled"

    if state == FIREWALL_STATE_REPAIR:
        return state, "Firewall: Repair required"

    return FIREWALL_STATE_UNKNOWN, "Firewall: Status unknown"


def _firewall_menu_items() -> list:
    """Tray entries for the firewall: a truthful label plus one action."""
    state, label = _firewall_menu_status()

    items = [pystray.MenuItem(label, None, enabled=False)]

    if state == FIREWALL_STATE_ENABLED:
        items.append(
            pystray.MenuItem(
                "Revoke firewall permission",
                _on_tray_deny_firewall_permission,
            )
        )
    elif state == FIREWALL_STATE_PERMISSION:
        items.append(
            pystray.MenuItem(
                "Grant firewall permission (enables LAN pairing)",
                _on_tray_grant_firewall_permission,
            )
        )
    else:
        # Repair-needed and unknown both recover through the same
        # elevated flow, so the user never has to revoke first.
        items.append(
            pystray.MenuItem(
                "Repair firewall rules",
                _on_tray_repair_firewall_rules,
            )
        )

    return items


# ---------------------------------------------------------
# Windows Firewall rule management
#
# Phones on the same Wi-Fi reach this laptop on LAN_HTTPS_PORT
# (8443). Windows blocks inbound connections unless a firewall rule
# allows them, and a rule that names a program applies ONLY to that
# exact executable path.
#
# Earlier builds trusted a rule because its NAME existed. When the
# installer moved the app from %PROGRAMFILES% to
# %LOCALAPPDATA%\Programs, the old rule kept its name but still
# pointed at the deleted executable. The installed server was then
# silently unreachable from the phone, while the same code run from
# a script kept working because python.exe has its own rules.
#
# Every rule this app owns is now validated in full before it is
# trusted: enabled, inbound, allow, TCP, the right local port, this
# executable's path, the active network profiles and a LocalSubnet
# remote scope. Anything else is repaired. Success is only reported
# after the resulting rule has been read back and verified.
# ---------------------------------------------------------

FIREWALL_RULE_PREFIX = "J-Cloud Server "

FIREWALL_RULE_SPECS = (
    {"label": "HTTPS", "port": LAN_HTTPS_PORT, "protocol": "TCP"},
    {"label": "HTTP", "port": 8000, "protocol": "TCP"},
)

# Names written by earlier builds. They are removed when present,
# because they point at an installation directory that may no longer
# exist. Only these exact J-Cloud-owned names are ever touched, so no
# unrelated firewall rule is deleted.
FIREWALL_LEGACY_RULE_NAMES = (
    "J-Cloud Server J-Cloud HTTPS (8443)",
    "J-Cloud Server J-Cloud HTTP (8000)",
)

# Restrict inbound connections to the local subnet instead of Any.
FIREWALL_REMOTE_SCOPE = "LocalSubnet"

# Used only when the active profile cannot be read. "public" is never
# assumed: widening exposure on an unknown network is worse than
# leaving LAN pairing unavailable until the tray action is used.
FIREWALL_FALLBACK_PROFILES = ("domain", "private")


def _firewall_rule_name(spec: dict) -> str:
    return f"{FIREWALL_RULE_PREFIX}{spec['label']} ({spec['port']})"


def _run_netsh(args: list, timeout: int = 20):
    """Run netsh. Returns (returncode, stdout, stderr). Never raises."""

    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    try:
        result = subprocess.run(
            ["netsh", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=creationflags,
        )
        return result.returncode, result.stdout or "", result.stderr or ""

    except FileNotFoundError as exc:
        return 127, "", f"netsh not found: {exc}"

    except subprocess.TimeoutExpired:
        return 124, "", f"netsh did not finish within {timeout}s"

    except OSError as exc:
        return 1, "", str(exc)


def _parse_netsh_rules(output: str) -> list:
    """Parse netsh "show rule ... verbose" output into rule dicts."""

    rules = []
    current = None

    for raw in output.splitlines():
        line = raw.strip()

        if not line or line.startswith("---") or ":" not in line:
            continue

        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()

        if key == "rule name":
            current = {"name": value}
            rules.append(current)

        elif current is not None:
            current[key] = value

    return rules


def _read_firewall_rule(name: str):
    """The named rule as parsed by netsh, or None when it does not exist.

    None is also returned when netsh cannot be read: the caller then
    treats the rule as missing, which is safe because it never reports
    success for a rule it could not verify.
    """

    rc, out, err = _run_netsh(
        ["advfirewall", "firewall", "show", "rule", f"name={name}", "verbose"]
    )

    if rc != 0 or "no rules match" in out.lower():
        return None

    matches = [rule for rule in _parse_netsh_rules(out) if rule.get("name") == name]

    if not matches:
        return None

    if len(matches) > 1:
        # Duplicate names: never pick one and hope. Report it so the planner
        # rebuilds this rule from scratch.
        merged = dict(matches[0])
        merged["duplicates"] = str(len(matches))
        return merged

    return matches[0]


def _active_firewall_profiles():
    """Active Windows Firewall profiles, e.g. ["private", "public"].

    `netsh advfirewall show currentprofile` prints one block per profile
    that currently has a connected network, so this needs no PowerShell
    or COM call. Returns (profiles, detail) with detail kept for logs.
    """

    rc, out, err = _run_netsh(["advfirewall", "show", "currentprofile"])

    if rc != 0:
        return [], (err or out).strip()

    found = []

    for line in out.splitlines():
        text = line.strip().lower()

        if text.endswith("profile settings:"):
            name = text.split()[0]

            if name in ("domain", "private", "public"):
                found.append(name)

    if not found:
        return [], out.strip()[:400]

    return sorted(set(found)), ""


def _normalise_firewall_path(value: str) -> str:
    text = (value or "").strip().strip('"')

    if not text:
        return ""

    return os.path.normcase(os.path.normpath(text))


def _firewall_expected_rule(spec: dict, exe_path: str, profiles: list) -> dict:
    return {
        "name": _firewall_rule_name(spec),
        "enabled": "yes",
        "direction": "in",
        "action": "allow",
        "protocol": spec["protocol"],
        "localport": str(spec["port"]),
        "program": _normalise_firewall_path(exe_path),
        "profiles": set(profiles),
        "remoteip": FIREWALL_REMOTE_SCOPE,
    }


def _firewall_rule_mismatches(actual, expected: dict) -> list:
    """Every reason `actual` is not the rule we need. Empty means good."""

    if actual is None:
        return ["rule is missing"]

    def value(key: str) -> str:
        return (actual.get(key) or "").strip()

    problems = []

    if actual.get("duplicates"):
        problems.append("duplicate rules share this name")

    if value("enabled").lower() != "yes":
        problems.append("rule is disabled")

    if value("direction").lower() != "in":
        problems.append("direction is not inbound")

    if value("action").lower() != "allow":
        problems.append("action is not allow")

    if value("protocol").lower() != expected["protocol"].lower():
        problems.append(f"protocol is {value('protocol') or 'unset'}")

    if value("localport") != expected["localport"]:
        problems.append(f"local port is {value('localport') or 'unset'}")

    if _normalise_firewall_path(value("program")) != expected["program"]:
        problems.append(f"program is {value('program') or 'unset'}")

    if value("remoteip").lower() != expected["remoteip"].lower():
        problems.append(f"remote scope is {value('remoteip') or 'unset'}")

    actual_profiles = {
        part.strip().lower() for part in value("profiles").split(",") if part.strip()
    }

    missing = expected["profiles"] - actual_profiles

    if missing:
        problems.append("profiles missing " + ",".join(sorted(missing)))

    return problems


def _is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _netsh_for_cmd(args: list) -> str:
    """Render one netsh command for `cmd.exe /c`, quoting values."""

    rendered = []

    for arg in args:
        key, sep, val = arg.partition("=")

        if sep and (" " in val or "\t" in val):
            rendered.append(key + '="' + val.replace('"', "") + '"')
        else:
            rendered.append(arg)

    return "netsh " + " ".join(rendered)


def _run_netsh_elevated(commands: list, timeout: int = 180):
    """Run netsh commands through ONE elevated cmd.exe (one UAC prompt).

    Returns (granted, exit_code, detail). `granted` is False when the
    user declines UAC (Windows error 1223) or elevation is unavailable,
    so a refusal can never be mistaken for success.
    """

    if os.name != "nt":
        return False, -1, "not Windows"

    try:
        from ctypes import wintypes

        SEE_MASK_NOCLOSEPROCESS = 0x00000040
        SW_HIDE = 0

        class _ShellExecuteInfoW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", ctypes.c_ulong),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIcon", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        chain = " & ".join(_netsh_for_cmd(command) for command in commands)

        info = _ShellExecuteInfoW()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = SEE_MASK_NOCLOSEPROCESS
        info.lpVerb = "runas"
        info.lpFile = "cmd.exe"
        info.lpParameters = "/c " + chain
        info.nShow = SW_HIDE

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            code = ctypes.get_last_error()

            if code == 1223:
                return False, code, "elevation was declined by the user"

            return False, code, f"elevation failed (Windows error {code})"

        try:
            waited = kernel32.WaitForSingleObject(info.hProcess, timeout * 1000)

            if waited != 0:
                return True, -1, f"elevated command did not finish within {timeout}s"

            code = wintypes.DWORD()

            if not kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code)):
                return True, -1, "could not read the elevated exit code"

            return True, int(code.value), ""

        finally:
            kernel32.CloseHandle(info.hProcess)

    except Exception as exc:
        return False, -1, f"elevation unavailable: {exc}"


def _firewall_commands(exe_path: str, profiles: list):
    """Decide what must change.

    Returns (commands, actions, expected_rules). Only J-Cloud-owned rule
    names appear in `commands`; unrelated firewall rules are never
    deleted.
    """

    expected_rules = [
        _firewall_expected_rule(spec, exe_path, profiles)
        for spec in FIREWALL_RULE_SPECS
    ]

    commands = []
    actions = []

    for name in FIREWALL_LEGACY_RULE_NAMES:
        if _read_firewall_rule(name) is not None:
            commands.append(
                ["advfirewall", "firewall", "delete", "rule", f"name={name}"]
            )
            actions.append(f"remove stale rule from an earlier install: {name}")

    for expected in expected_rules:
        actual = _read_firewall_rule(expected["name"])
        problems = _firewall_rule_mismatches(actual, expected)

        if not problems:
            continue

        if actual is not None:
            commands.append(
                [
                    "advfirewall",
                    "firewall",
                    "delete",
                    "rule",
                    f"name={expected['name']}",
                ]
            )
            actions.append(
                f"replace rule {expected['name']}: " + "; ".join(problems)
            )
        else:
            actions.append(f"create rule {expected['name']}")

        commands.append(
            [
                "advfirewall",
                "firewall",
                "add",
                "rule",
                f"name={expected['name']}",
                "dir=in",
                "action=allow",
                "protocol=" + expected["protocol"],
                "localport=" + expected["localport"],
                f"program={exe_path}",
                "profile=" + ",".join(sorted(profiles)),
                "remoteip=" + FIREWALL_REMOTE_SCOPE,
                "enable=yes",
            ]
        )

    return commands, actions, expected_rules


def _ensure_windows_firewall_rules(allow_elevation: bool = False) -> bool:
    """Make this app's inbound LAN rules correct and verified.

    Returns True only when every required rule was read back and matched
    after any repair. A rule is never trusted because its name matches.

    `allow_elevation` stays False at startup so logging in never raises a
    UAC prompt; only the explicit tray action asks for administrator
    approval.
    """

    if os.name != "nt":
        logger.info("Windows Firewall rules are only managed on Windows.")
        return False

    if not _load_firewall_permission():
        logger.info(
            "Firewall permission not granted. LAN pairing will be unavailable. "
            "To enable LAN access, grant firewall permission in the tray menu."
        )
        return False

    exe_path = os.path.abspath(sys.executable)
    frozen = bool(getattr(sys, "frozen", False))

    profiles, detail = _active_firewall_profiles()

    if not profiles:
        profiles = list(FIREWALL_FALLBACK_PROFILES)
        logger.warning(
            "Could not read the active network profile (%s); assuming %s. "
            "LAN pairing may stay blocked on a public network.",
            detail or "no detail",
            ",".join(profiles),
        )

    logger.info(
        "Firewall check: exe=%s frozen=%s profiles=%s",
        exe_path,
        frozen,
        ",".join(profiles),
    )

    commands, actions, expected_rules = _firewall_commands(exe_path, profiles)

    if not commands:
        logger.info(
            "Windows Firewall rules already match this executable; nothing to change."
        )
        return True

    for action in actions:
        logger.info("Windows Firewall: %s", action)

    if _is_elevated():
        for command in commands:
            rc, out, err = _run_netsh(command)

            if rc != 0:
                logger.error(
                    "Windows Firewall command failed (exit %s): %s",
                    rc,
                    (err or out).strip()[:300],
                )

    elif not allow_elevation:
        logger.warning(
            "Windows Firewall rules need administrator approval. LAN pairing "
            'stays unavailable until "Repair firewall rules" is chosen in '
            "the tray menu."
        )
        return False

    else:
        granted, code, detail_text = _run_netsh_elevated(commands)

        if not granted:
            logger.error("Windows Firewall rules were not applied: %s", detail_text)
            return False

        logger.info("Elevated firewall helper finished (exit %s).", code)

    verified = True

    for expected in expected_rules:
        actual = _read_firewall_rule(expected["name"])
        problems = _firewall_rule_mismatches(actual, expected)

        if problems:
            verified = False
            logger.error(
                "Windows Firewall rule %s is still not usable: %s",
                expected["name"],
                "; ".join(problems),
            )
        else:
            logger.info(
                "Windows Firewall rule verified: %s (TCP %s, profiles %s, %s)",
                expected["name"],
                expected["localport"],
                ",".join(sorted(expected["profiles"])),
                expected["remoteip"],
            )

    if verified:
        logger.info("Windows Firewall is ready for LAN pairing.")
    else:
        logger.warning(
            "LAN pairing may not work until the firewall rules are fixed. "
            'Use "Repair firewall rules" in the tray menu to retry.'
        )

    return verified


def _startup_firewall_check() -> None:
    """Verify the firewall rules at startup, without UAC.

    The result is recorded for the tray menu, so a broken rule set shows
    up as "Repair required" with a direct repair action instead of an
    "enabled" label that would be untrue.
    """

    if not _load_firewall_permission():
        logger.info(
            "Firewall permission not granted. LAN pairing will be unavailable. "
            "To enable LAN access, grant firewall permission in the tray menu."
        )
        _set_firewall_state(FIREWALL_STATE_PERMISSION, "permission not granted")
        _refresh_tray_menu()
        return

    if _ensure_windows_firewall_rules(allow_elevation=False):
        _set_firewall_state(FIREWALL_STATE_ENABLED, "verified at startup")
        _refresh_tray_menu()
        return

    logger.warning(
        "LAN pairing is unavailable: the Windows Firewall rules need repair. "
        'Choose "Repair firewall rules" in the tray menu.'
    )

    _set_firewall_state(FIREWALL_STATE_REPAIR, "rules need repair")

    _notify_tray(
        "LAN pairing is unavailable: Windows Firewall rules need repair. "
        'Choose "Repair firewall rules" in the tray menu.',
        "J-Cloud",
    )

    _refresh_tray_menu()


@app.on_event("startup")
def on_startup():

    logger.info("j-Cloud Local File Server " "is starting...")

    _startup_firewall_check()

    # Recover a lost .device_id / .pairing_state from the local DB before
    # anything (relay, registration, presence) reads the identity.
    reconcile_pairing_identity()

    load_online_user_token()
    load_online_refresh_token()
    _load_persisted_subscription_cache()

    if _online_user_token:

        logger.info(
            "Online user token restored. "
            "Waiting for Cloudflare tunnel URL "
            "before registering device."
        )

    else:

        logger.info(
            "Online user token not available. "
            "Skipping automatic online "
            "registration on boot."
        )


# =========================================================
# Pairing
# =========================================================


class PairRequest(BaseModel):

    pairing_code: str

    user_token: str

    # D60: set by the phone only after the user confirmed they want
    # this removed laptop reactivated. Defaults to False, so older
    # app versions behave exactly as before.
    reactivate: bool = False

    # S9: the check-code session; pairing_code is its check code.
    # Required since Stage 3 (left Optional so an older app gets the
    # "update the app" message instead of a validation error).
    session_id: Optional[str] = None

    # Recovery Step 5: optional recovery object. Missing means today's
    # pairing behavior, unchanged. Present but malformed is refused before
    # any state-changing work.
    recovery: Optional[dict] = None


def get_or_create_local_user(db: Session, online_user):
    """
    Find or create the local user for an online account.

    Identity is resolved by the STABLE online account id, never by
    username: online usernames are not unique, so matching on them could
    collapse two different accounts onto one local user (and thus one
    set of files, sessions and quota).

    The online id -> local user link is remembered in the pairing record
    (a small on-disk file), so no change to the database schema and no
    data migration are needed.

    Rules, in order:

      1. If the pairing record already links THIS online id to a local
         user that still exists, reuse it.
      2. Otherwise create a NEW local user for this online id — never
         adopt a different account's local user.
      3. Only if there is no usable online id (a legacy/defensive path)
         do we fall back to the previous username match, so existing
         installs keep working.
    """

    import secrets as _secrets

    online_id = None

    try:
        raw_id = online_user.get("id") if isinstance(online_user, dict) else None

        if raw_id is not None:
            online_id = int(raw_id)

    except (TypeError, ValueError):
        online_id = None

    # ---- 1. Reuse the local user this online id is already linked to ----

    if online_id is not None:

        record = load_pairing_record()

        if record and record.get("online_user_id") == online_id:

            linked_local_id = record.get("local_user_id")

            if linked_local_id is not None:

                linked_user = (
                    db.query(UserModel).filter(UserModel.id == linked_local_id).first()
                )

                if linked_user:
                    return linked_user

    # ---- 2/3. Create a new local user, or fall back to username ----

    username = None

    if isinstance(online_user, dict):
        username = online_user.get("username")

    if online_id is None:

        # Legacy/defensive path: no stable id available, keep the old
        # username-based behaviour so we never lock an existing user out.
        if username:
            user = db.query(UserModel).filter(UserModel.username == username).first()

            if user:
                return user

    if not username:
        # Build a deterministic, collision-resistant local username so we
        # always have a value for the NOT NULL column. Stored locally only;
        # never shown as the account identity.
        username = (
            f"account-{online_id}"
            if online_id is not None
            else ("account-" + _secrets.token_hex(8))
        )

    # If a local row already holds this exact username (e.g. a re-pair
    # before the pairing record was written), reuse it only when the
    # online id genuinely matches — otherwise make the name unique.
    existing_by_name = (
        db.query(UserModel).filter(UserModel.username == username).first()
    )

    if existing_by_name:
        username = f"{username}-{_secrets.token_hex(4)}"

    random_password = _secrets.token_urlsafe(32)

    salt = _make_salt()

    user = UserModel(
        username=username,
        password_hash=_hash_password(random_password, salt),
        password_salt=salt,
    )

    db.add(user)

    db.commit()

    db.refresh(user)

    return user


# =========================================================
# Pair Device Endpoint
# =========================================================


class PairRevealRequest(BaseModel):

    session_id: str

    phone_nonce: str  # 32 random bytes as 64 hex characters


@app.post("/api/v1/system/pair/start")
def pair_start(request: Request):
    """S9 step 1: begin check-code pairing."""

    global _pair_session

    if _lan_cert_sha256 is None:
        raise CodedHTTPException(
            status_code=503,
            code="secure_pairing_unavailable",
            detail=(
                "Secure pairing is off on this laptop. Check the laptop's "
                "log, then restart j-Cloud Server."
            ),
        )

    source = pairing_source(request)

    _raise_if_source_locked(source)

    laptop_nonce = secrets.token_bytes(32)

    session = {
        "id": secrets.token_hex(16),
        "source": source,
        "nonce": laptop_nonce,
        "code": None,
        "expires": _utcnow() + PAIR_SESSION_TTL,
        "wrong": 0,
        "in_progress": False,
    }

    with _pairing_transaction():
        with _pair_session_lock:
            live = _pair_session

            if live is not None and _utcnow() >= live["expires"]:
                _pair_session = None
                live = None

            # Scope B: a live session is itself permission to hold the
            # pairing, so another phone cannot start its own session while
            # it exists. The same phone may still restart its own session,
            # so a retry from the screen that owns it never has to wait for
            # the TTL to run out.
            if live is not None and live["source"] != source:
                raise _busy_pairing_error()

            if live is not None:
                logger.info("Check-code pairing: an older request was replaced.")

            _pair_session = session

    logger.info("Check-code pairing started from %s.", source)

    return {
        "session_id": session["id"],
        "cert_sha256": _lan_cert_sha256,
        "commitment": _pair_commitment(_lan_cert_sha256, laptop_nonce),
        "expires_in": int(PAIR_SESSION_TTL.total_seconds()),
        "lan_https_port": LAN_HTTPS_PORT,
    }


@app.post("/api/v1/system/pair/reveal")
def pair_reveal(reveal_req: PairRevealRequest, request: Request):
    """S9 step 2: take the phone's value, reveal ours, show the code."""

    source = pairing_source(request)

    try:
        phone_nonce = bytes.fromhex(reveal_req.phone_nonce)
    except ValueError:
        phone_nonce = b""

    if len(phone_nonce) != 32:
        raise HTTPException(status_code=400, detail="Invalid pairing request")

    # Package C: setting the check code is state-changing, so reveal is a
    # competing pairing caller like the others.
    with _pairing_transaction():
        with _pair_session_lock:

            session = _get_live_pair_session(reveal_req.session_id, source)

            # Only once: a second phone value chosen after seeing ours
            # would let a fake phone or laptop pick the code.
            if session["code"] is not None:
                raise _pair_session_ended_error()

            code = _pair_check_code(
                _lan_cert_sha256, session["nonce"], phone_nonce
            )

            session["code"] = code

            laptop_nonce = session["nonce"]

    _show_check_code_popup(code, source)

    return {"laptop_nonce": laptop_nonce.hex()}


@app.post("/api/v1/system/pair")
@_serialized_pairing
@_pairing_session_transaction
def pair_device(
    pair_req: PairRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Pairs this laptop with the user's
    online account.

    Pairing requires:

    1. A valid, non-expired 6-digit
       pairing code.

    2. A valid online account JWT.

    Failed pairing-code attempts are
    rate-limited to prevent brute-force
    guessing.

    If the supplied online access token
    has expired, get_online_user() refreshes
    it automatically. The refreshed token is
    then used for the remainder of pairing.
    """

    # -----------------------------------------------------
    # 1. Validate pairing code
    # -----------------------------------------------------

    # S9 Stage 3: only check-code pairing. The old tray-code pairing
    # sent the account sign-in without proof of which laptop it
    # reached, so it is refused before anything is checked.
    if not pair_req.session_id:
        raise CodedHTTPException(
            status_code=400,
            code="app_update_required",
            detail=(
                "This version of the J-Cloud app can no longer pair. "
                "Update the app on your phone, then pair again."
            ),
        )

    # The decorator atomically claimed this session before entering here.

    recovery_request = None
    if pair_req.recovery is not None:
        try:
            recovery_request = pairing_recovery.parse_pairing_recovery(
                pair_req.recovery
            )
        except ValueError:
            raise CodedHTTPException(
                status_code=400,
                code="recovery_request_invalid",
                detail=(
                    "Pairing recovery information was invalid, so nothing "
                    "was changed. Generate a new pairing on the phone."
                ),
            )

    # -----------------------------------------------------
    # 2. Identify online account
    # -----------------------------------------------------

    global _online_user_token

    # P1: remember the laptop's saved token before checking the
    # phone's. get_online_user() only changes it when the phone's
    # token was rejected and a refresh succeeded.
    token_before_check = _online_user_token

    online_user = get_online_user(pair_req.user_token)

    # P1: the phone's token proves who is pairing right now, so use it
    # whenever it was accepted. Before this fix, a stale token loaded
    # at startup also "differed" from the phone's and was wrongly kept,
    # so registration ran with an expired token and pairing failed.
    if _online_user_token is not None and _online_user_token != token_before_check:
        active_online_token = _online_user_token  # refreshed just now
    else:
        active_online_token = pair_req.user_token

    # Deliberately NOT published yet. Every step below takes the token as
    # an explicit argument, so the laptop's saved identity does not need it
    # until the pairing is actually committed (see the commit point after
    # the pairing record is written). Saving it here meant a REFUSED
    # pairing still left the refused account's token on disk.

    local_device_id = get_or_create_device_id()
    if not local_device_id:
        raise CodedHTTPException(
            status_code=503,
            code="laptop_identity_missing",
            detail=(
                "This laptop's device identity could not be verified. "
                "Check the laptop's log, then try pairing again."
            ),
        )

    recovery = None
    if recovery_request is not None:
        recovery = PairingRecovery.begin(
            active_online_token,
            local_device_id,
            pair_req.session_id,
            recovery_request,
        )

    # -----------------------------------------------------
    # 3. Register laptop online
    # -----------------------------------------------------

    # D54: pairing cannot work if the laptop is not registered to
    # this account, so stop here and tell the phone why.
    step_key = (
        recovery.intent(pairing_recovery.STEP_DEVICE) if recovery else None
    )
    registered = register_with_online_backend(
        active_online_token,
        get_tunnel_url(),
    )

    # Package A / E-5 Option A: registration has no removal outcome, so
    # pairing never reactivates the laptop from a registration refusal.
    # A revoked laptop is enforced by require_auth's 401 and is only
    # brought back through the explicit /api/v1/system/reactivate path.
    if not registered:
        raise_registration_error()

    if recovery:
        recovery.complete(pairing_recovery.STEP_DEVICE, step_key)

    # -----------------------------------------------------
    # 4. Create/find local user
    # -----------------------------------------------------

    step_key = (
        recovery.intent(pairing_recovery.STEP_LOCAL_USER) if recovery else None
    )
    local_user = get_or_create_local_user(
        db,
        online_user,
    )
    if recovery:
        recovery.complete(
            pairing_recovery.STEP_LOCAL_USER,
            step_key,
            {"local_user_id": str(local_user.id)},
        )

    # -----------------------------------------------------
    # Single-account enforcement.
    #
    # This laptop serves ONE online account at a time. If this
    # pairing is for a DIFFERENT account than the one currently
    # recorded, the previous account has been superseded: drop its
    # local sessions so no stale session can run under this
    # account's online token, and reset the shared subscription
    # cache so the previous account's plan cannot bleed through.
    #
    # A same-account re-pair is a no-op here (idempotent), so the
    # existing device/session refresh flow is unchanged.
    # -----------------------------------------------------

    # The stable ONLINE account id for this pairing. Used both to detect a
    # genuine account change and to remember the online-id -> local-user
    # link so the same account always resolves to the same local user.
    try:
        online_account_id = int(online_user.get("id"))
    except (TypeError, ValueError, AttributeError):
        online_account_id = None

    previous_record = load_pairing_record()

    previous_paired_user_id = (
        previous_record.get("local_user_id") if previous_record else None
    )

    previous_online_id = (
        previous_record.get("online_user_id") if previous_record else None
    )

    # A change of ACCOUNT is judged on the stable online id when both are
    # known: two online accounts may share a username, so username must
    # never be the basis for "same account". If either side lacks an
    # online id, fall back to the local-user comparison.
    account_changed = False

    if previous_record is not None:

        if previous_online_id is not None and online_account_id is not None:
            account_changed = previous_online_id != online_account_id

        elif previous_paired_user_id is not None:
            account_changed = previous_paired_user_id != local_user.id

    # Resolve the established identity before changing sessions so revocation
    # is scoped to this device, never to every session of the previous account.
    local_device_name = socket.gethostname()
    target_device = (
        db.query(DeviceModel)
        .filter(DeviceModel.device_token == local_device_id)
        .first()
    )

    if target_device is not None and target_device.user_id != local_user.id:
        # Snapshot the exact ids before deleting; a later session is never
        # removed by a device-wide predicate.
        exact_session_ids = [
            str(row[0])
            for row in db.query(SessionModel.id)
            .filter(SessionModel.device_id == target_device.id)
            .all()
        ]
        step_key = (
            recovery.intent(
                pairing_recovery.STEP_OLD_SESSIONS,
                {"local_session_ids": exact_session_ids},
            )
            if recovery
            else None
        )
        removed = 0
        if exact_session_ids:
            removed = (
                db.query(SessionModel)
                .filter(SessionModel.id.in_([int(v) for v in exact_session_ids]))
                .delete(synchronize_session=False)
            )
        db.commit()
        if recovery:
            recovery.complete(pairing_recovery.STEP_OLD_SESSIONS, step_key)
        logger.warning(
            "Revoked %s device-scoped session(s) before laptop ownership transfer.",
            removed,
        )
    elif recovery:
        # Nothing to delete: record the verified no-op so completion can
        # require every catalogue step, not just the conditional ones.
        step_key = recovery.intent(
            pairing_recovery.STEP_OLD_SESSIONS,
            {"local_session_ids": []},
        )
        recovery.complete(pairing_recovery.STEP_OLD_SESSIONS, step_key)

    if account_changed:
        reset_subscription_cache()
        logger.warning(
            "Laptop re-paired to a different account: previous user_id=%s superseded.",
            previous_paired_user_id,
        )

    step_key = (
        recovery.intent(pairing_recovery.STEP_PAIRING_RECORD) if recovery else None
    )
    if not save_active_pairing(local_user.id, online_account_id):
        raise CodedHTTPException(
            status_code=503,
            code="pairing_state_unavailable",
            detail=(
                "Pairing couldn't finish because the laptop couldn't save its "
                "pairing state. No new laptop session was created. Try again."
            ),
        )
    if recovery:
        saved_record = load_pairing_record()
        if (
            not saved_record
            or saved_record.get("local_user_id") != local_user.id
            or saved_record.get("online_user_id") != online_account_id
        ):
            raise CodedHTTPException(
                status_code=503,
                code="pairing_state_unavailable",
                detail=(
                    "Pairing couldn't verify its saved pairing state. Stop "
                    "and tap Resume pairing in the app."
                ),
            )
        recovery.complete(pairing_recovery.STEP_PAIRING_RECORD, step_key)

    # -----------------------------------------------------
    # Commit the online access token.
    #
    # This is the first point where the laptop is definitely paired to
    # THIS account: registration has succeeded and the pairing record has
    # been written (and, under recovery, verified). Committing here means
    # a refused or abandoned pairing changes no credential at all.
    #
    # Before 2026-11-28 this ran before registration. A measured run left
    # account B's access token on disk after B's pairing was refused with
    # 409 device_registered_to_other_account, while the pairing record
    # still named account A: the laptop was paired to A but authenticated
    # to the online backend as B, and the mismatch survived a restart.
    # -----------------------------------------------------

    _online_user_token = active_online_token

    save_online_user_token(active_online_token)

    # -----------------------------------------------------
    # 5. Create/find local DeviceModel
    #
    # The same stable laptop device ID used by the online backend is used
    # locally, allowing the new session to be linked and later revoked.
    # -----------------------------------------------------

    # -----------------------------------------------------
    # Create long-lived online refresh session
    # -----------------------------------------------------

    if recovery:
        refresh_step_key = recovery.intent(pairing_recovery.STEP_REFRESH_SESSION)
        performed = recovery.perform(
            pairing_recovery.STEP_REFRESH_SESSION, refresh_step_key
        )
        refresh_token = performed.get("refresh_token")
        if not refresh_token:
            raise CodedHTTPException(
                status_code=503,
                code="recovery_unknown",
                detail=(
                    "The laptop could not confirm its online sign-in. Stop "
                    "and tap Resume pairing in the app."
                ),
            )
        recovery.complete(
            pairing_recovery.STEP_REFRESH_SESSION,
            refresh_step_key,
            {"new_token_id": str(performed.get("new_token_id"))},
        )
    else:
        refresh_token = request_online_refresh_token(
            active_online_token,
            local_device_id,
        )

    if not refresh_token:

        raise CodedHTTPException(
            status_code=503,
            code="refresh_session_failed",
            detail=(
                "Pairing couldn't finish: the laptop couldn't set up its "
                "sign-in with J-Cloud online. Try pairing again."
            ),
        )

    commitment = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
    if recovery:
        store_step_key = recovery.intent(
            pairing_recovery.STEP_REFRESH_STORED,
            {"token_sha256": commitment},
        )
        stored = (
            save_online_refresh_token(refresh_token)
            and _read_secret(REFRESH_TOKEN_FILE) is not None
            and secrets.compare_digest(_read_secret(REFRESH_TOKEN_FILE), refresh_token)
        )
        if not stored:
            raise CodedHTTPException(
                status_code=503,
                code="refresh_token_not_saved",
                detail=(
                    "Pairing couldn't confirm that the laptop saved its "
                    "sign-in. Stop and tap Resume pairing in the app."
                ),
            )
        recovery.complete(
            pairing_recovery.STEP_REFRESH_STORED,
            store_step_key,
            {"token_sha256": commitment},
        )
    else:
        save_online_refresh_token(refresh_token)

    step_key = (
        recovery.intent(
            pairing_recovery.STEP_OWNERSHIP,
            {"local_device_id": local_device_id},
        )
        if recovery
        else None
    )
    device = try_pair_device(
        db,
        local_user,
        local_device_name,
        local_device_id,
        allow_account_transfer=True,
    )
    if device is None:
        raise CodedHTTPException(
            status_code=503,
            code="device_pairing_failed",
            detail=(
                "Pairing couldn't transfer this laptop to the account. "
                "Stop and tap Resume pairing in the app."
            ),
        )
    if recovery:
        verified_device = (
            db.query(DeviceModel).filter(DeviceModel.id == device.id).first()
        )
        if (
            verified_device is None
            or verified_device.user_id != local_user.id
            or not verified_device.is_active
            or verified_device.device_token != local_device_id
        ):
            raise CodedHTTPException(
                status_code=503,
                code="recovery_step_not_verified",
                detail=(
                    "Pairing couldn't verify the laptop's local device record. "
                    "Stop and tap Resume pairing in the app."
                ),
            )
        recovery.complete(pairing_recovery.STEP_OWNERSHIP, step_key)

    # -----------------------------------------------------
    # 6. Create local session linked to device
    # -----------------------------------------------------

    step_key = (
        recovery.intent(pairing_recovery.STEP_PHONE_SESSION) if recovery else None
    )
    local_token = issue_session(
        db,
        local_user.id,
        device_id=device.id,
    )
    local_session_id = None
    if recovery:
        session_row = (
            db.query(SessionModel)
            .filter(SessionModel.token == local_token)
            .first()
        )
        local_session_id = str(session_row.id) if session_row is not None else None
        _save_recovery_local(
            recovery.attempt_id,
            local_device_id,
            local_session_id=local_session_id,
        )
        recovery.complete(
            pairing_recovery.STEP_PHONE_SESSION,
            step_key,
            {"local_session_id": local_session_id},
        )
        recovery.finish()

    if pair_req.session_id:
        # S9: one session, one pairing.
        _end_pair_session(pair_req.session_id)

        return {
            "local_token": local_token,
            "device_id": local_device_id,
            "cert_sha256": _lan_cert_sha256,
            "lan_https_port": LAN_HTTPS_PORT,
        }

    return {
        "local_token": local_token,
    }


class PairResumeRequest(BaseModel):
    attempt_id: str
    ticket: str
    user_token: str


@app.post("/api/v1/system/pair/resume")
def pair_resume(
    resume_req: PairResumeRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Package C: Resume is a competing pairing caller like the others."""

    with _pairing_transaction():
        return _pair_resume_locked(resume_req, request, db)


def _pair_resume_locked(
    resume_req: PairResumeRequest,
    request: Request,
    db: Session,
):
    """Finish an interrupted pairing over the LAN with a phone-issued ticket.

    This route is never reachable through Cloudflare or the relay. It
    accepts no pairing code and cannot create a new attempt or ticket.
    """
    if is_remote_cloudflare_request(request) or request.headers.get("X-JCloud-Relay"):
        raise CodedHTTPException(
            status_code=403,
            code="resume_lan_only",
            detail="Pairing resume is available only on the laptop's local network.",
        )

    source = pairing_source(request)
    _raise_if_source_locked(source)

    persisted_device_id = get_persisted_device_id()
    if not persisted_device_id:
        raise CodedHTTPException(
            status_code=403,
            code="recovery_device_mismatch",
            detail="This laptop does not match the interrupted pairing.",
        )

    client = pairing_recovery.AccountRecoveryClient(
        ONLINE_BACKEND_URL, resume_req.user_token
    )
    try:
        claim = client.claim(
            resume_req.attempt_id, persisted_device_id, resume_req.ticket
        )
    except pairing_recovery.RecoveryError as exc:
        raise _recovery_stopped(exc, "resume claim")

    account_work = claim.get("work_token")
    if not account_work:
        raise CodedHTTPException(
            status_code=503,
            code="recovery_unknown",
            detail="The account did not confirm this Resume. Try again from the app.",
        )

    recovery = PairingRecovery(
        client,
        {
            "attempt_id": claim["attempt_id"],
            "device_id": persisted_device_id,
            "expires_at": claim.get("expires_at"),
        },
        account_work,
        "resume",
    )
    _save_recovery_local(claim["attempt_id"], persisted_device_id)
    _save_recovery_display(
        claim["attempt_id"], claim.get("expires_at"), "resuming", _utcnow()
    )

    states = {
        row.get("step"): row for row in (claim.get("steps") or [])
    }

    def state_of(step: str) -> str:
        row = states.get(step) or {}
        return row.get("state") or "not_started"

    local_user = None

    try:
        # Step 1: the account-side device registration (idempotent upsert).
        if state_of(pairing_recovery.STEP_DEVICE) != "completed":
            key = recovery.intent(pairing_recovery.STEP_DEVICE)
            if not register_with_online_backend(
                resume_req.user_token, get_tunnel_url()
            ):
                raise_registration_error()
            recovery.complete(pairing_recovery.STEP_DEVICE, key)

        online_user = get_online_user(resume_req.user_token)
        online_account_id = None
        try:
            online_account_id = int(online_user.get("id"))
        except (TypeError, ValueError, AttributeError):
            online_account_id = None

        # Step 2: resolve the local account row.
        if state_of(pairing_recovery.STEP_LOCAL_USER) != "completed":
            key = recovery.intent(pairing_recovery.STEP_LOCAL_USER)
            local_user = get_or_create_local_user(db, online_user)
            recovery.complete(
                pairing_recovery.STEP_LOCAL_USER,
                key,
                {"local_user_id": str(local_user.id)},
            )
        else:
            local_user = get_or_create_local_user(db, online_user)

        # Step 3: delete only the exact local session ids recorded at intent.
        if state_of(pairing_recovery.STEP_OLD_SESSIONS) != "completed":
            exact_ids = (states.get(pairing_recovery.STEP_OLD_SESSIONS) or {}).get(
                "evidence", {}
            ).get("local_session_ids") or []
            key = recovery.intent(
                pairing_recovery.STEP_OLD_SESSIONS,
                {"local_session_ids": exact_ids},
            )
            if exact_ids:
                db.query(SessionModel).filter(
                    SessionModel.id.in_([int(value) for value in exact_ids])
                ).delete(synchronize_session=False)
                db.commit()
            remaining = (
                db.query(SessionModel)
                .filter(SessionModel.id.in_([int(value) for value in exact_ids]))
                .count()
                if exact_ids
                else 0
            )
            if remaining:
                raise CodedHTTPException(
                    status_code=503,
                    code="recovery_step_not_verified",
                    detail="Pairing recovery could not verify its local cleanup.",
                )
            recovery.complete(pairing_recovery.STEP_OLD_SESSIONS, key)

        # Step 4: save and read back the pairing record.
        if state_of(pairing_recovery.STEP_PAIRING_RECORD) != "completed":
            key = recovery.intent(pairing_recovery.STEP_PAIRING_RECORD)
            if not save_active_pairing(local_user.id, online_account_id):
                raise CodedHTTPException(
                    status_code=503,
                    code="pairing_state_unavailable",
                    detail="The laptop could not save its pairing state.",
                )
            saved = load_pairing_record()
            if (
                not saved
                or saved.get("local_user_id") != local_user.id
                or saved.get("online_user_id") != online_account_id
            ):
                raise CodedHTTPException(
                    status_code=503,
                    code="pairing_state_unavailable",
                    detail="The laptop could not verify its pairing state.",
                )
            recovery.complete(pairing_recovery.STEP_PAIRING_RECORD, key)

        # Steps 5 and 6: obtain and durably store the online refresh session.
        refresh_token = None
        refresh_verification = recovery.verify(pairing_recovery.STEP_REFRESH_STORED)
        if refresh_verification.get("state") == "completed":
            stored = _read_secret(REFRESH_TOKEN_FILE)
            if stored:
                refresh_token = stored
        if refresh_token is None:
            key = recovery.intent(pairing_recovery.STEP_REFRESH_SESSION)
            performed = recovery.perform(
                pairing_recovery.STEP_REFRESH_SESSION, key
            )
            refresh_token = performed.get("refresh_token")
            if not refresh_token:
                raise CodedHTTPException(
                    status_code=503,
                    code="recovery_unknown",
                    detail="The laptop could not obtain a confirmed online session.",
                )
            recovery.complete(
                pairing_recovery.STEP_REFRESH_SESSION,
                key,
                {"new_token_id": str(performed.get("new_token_id"))},
            )

            commitment = hashlib.sha256(
                refresh_token.encode("utf-8")
            ).hexdigest()
            store_key = recovery.intent(
                pairing_recovery.STEP_REFRESH_STORED,
                {"token_sha256": commitment},
            )
            if not save_online_refresh_token(refresh_token):
                raise CodedHTTPException(
                    status_code=503,
                    code="refresh_token_not_saved",
                    detail="The laptop could not save its online sign-in.",
                )
            readback = _read_secret(REFRESH_TOKEN_FILE)
            if not readback or not secrets.compare_digest(readback, refresh_token):
                raise CodedHTTPException(
                    status_code=503,
                    code="refresh_token_not_saved",
                    detail="The laptop could not verify its saved online sign-in.",
                )
            recovery.complete(
                pairing_recovery.STEP_REFRESH_STORED,
                store_key,
                {"token_sha256": commitment},
            )

        # Step 7: transfer the local device row and verify it.
        if state_of(pairing_recovery.STEP_OWNERSHIP) != "completed":
            key = recovery.intent(
                pairing_recovery.STEP_OWNERSHIP,
                {"local_device_id": persisted_device_id},
            )
            device = try_pair_device(
                db,
                local_user,
                socket.gethostname(),
                persisted_device_id,
                allow_account_transfer=True,
            )
            if device is None:
                raise CodedHTTPException(
                    status_code=503,
                    code="device_pairing_failed",
                    detail="The laptop could not transfer its local device record.",
                )
            recovery.complete(pairing_recovery.STEP_OWNERSHIP, key)
        else:
            device = (
                db.query(DeviceModel)
                .filter(DeviceModel.device_token == persisted_device_id)
                .first()
            )

        if device is None:
            raise CodedHTTPException(
                status_code=503,
                code="recovery_step_not_verified",
                detail="The laptop could not find its local device record.",
            )

        # Step 8: deliver the exact recorded local session or create one.
        record = load_recovery_local() or {}
        phone_state = state_of(pairing_recovery.STEP_PHONE_SESSION)
        evidence = (states.get(pairing_recovery.STEP_PHONE_SESSION) or {}).get(
            "evidence", {}
        ) or {}
        local_session_id = evidence.get("local_session_id") or record.get(
            "local_session_id"
        )
        local_token = None
        if local_session_id:
            row = (
                db.query(SessionModel)
                .filter(SessionModel.id == int(local_session_id))
                .first()
            )
            if row is not None:
                local_token = row.token
        if phone_state == "completed" and local_token is None:
            raise CodedHTTPException(
                status_code=503,
                code="recovery_step_not_verified",
                detail=(
                    "The previous local session cannot be recovered safely. "
                    "Start a fresh pairing on the phone."
                ),
            )
        if local_token is None:
            key = recovery.intent(pairing_recovery.STEP_PHONE_SESSION)
            local_token = issue_session(
                db, local_user.id, device_id=device.id
            )
            row = (
                db.query(SessionModel)
                .filter(SessionModel.token == local_token)
                .first()
            )
            local_session_id = str(row.id) if row is not None else None
            _save_recovery_local(
                recovery.attempt_id,
                persisted_device_id,
                local_session_id=local_session_id,
            )
            recovery.complete(
                pairing_recovery.STEP_PHONE_SESSION,
                key,
                {"local_session_id": local_session_id},
            )
        elif phone_state != "completed":
            key = recovery.intent(
                pairing_recovery.STEP_PHONE_SESSION,
                {"local_session_id": local_session_id},
            )
            recovery.complete(
                pairing_recovery.STEP_PHONE_SESSION,
                key,
                {"local_session_id": local_session_id},
            )

        recovery.finish()
    except HTTPException:
        db.rollback()
        raise

    _save_recovery_display(None, None, "completed", _utcnow())
    return {
        "local_token": local_token,
        "device_id": persisted_device_id,
        "cert_sha256": _lan_cert_sha256,
        "lan_https_port": LAN_HTTPS_PORT,
    }


# =========================================================
# Devices
# =========================================================


@app.get("/api/v1/devices")
def list_devices(
    current_user: UserModel = Depends(require_auth), db: Session = Depends(get_db)
):

    devices = db.query(DeviceModel).filter(DeviceModel.user_id == current_user.id).all()

    return [
        {
            "id": d.id,
            "device_name": d.device_name,
            "is_active": d.is_active,
            "paired_at": (d.created_at.isoformat() if d.created_at else None),
        }
        for d in devices
    ]


# =========================================================
# Revoke Device
# =========================================================


@app.delete("/api/v1/devices/{device_id}")
def revoke_device(
    device_id: int,
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):

    device = (
        db.query(DeviceModel)
        .filter(DeviceModel.id == device_id, DeviceModel.user_id == current_user.id)
        .first()
    )

    if not device:

        raise HTTPException(status_code=404, detail="Device not found.")

    # -----------------------------------------------------
    # Disable device
    # -----------------------------------------------------

    device.is_active = False

    # -----------------------------------------------------
    # Delete all sessions associated
    # with this device.
    # -----------------------------------------------------

    (
        db.query(SessionModel)
        .filter(SessionModel.device_id == device.id)
        .delete(synchronize_session=False)
    )

    db.commit()

    logger.info(
        "Device revoked: '%s' (id=%s) " "for user '%s'",
        device.device_name,
        device.id,
        current_user.username,
    )

    return {
        "status": "success",
        "message": (
            f"Device '{device.device_name}' " "has been signed out and blocked."
        ),
    }


# =========================================================
# Canonical Path Security
# =========================================================


def _canonical_path(path: str) -> str:
    """
    Converts a path into its canonical form.

    realpath() resolves symbolic links,
    junctions and similar filesystem
    redirections.

    normcase() makes comparisons
    case-insensitive on Windows.
    """

    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


# =========================================================
# Allowed Folders
# =========================================================


@app.post("/api/v1/folders/allow")
def allow_folder(
    folder: FolderAdd,
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Validate alias
    # -----------------------------------------------------

    alias = (folder.folder_alias or "").strip()

    if not alias:

        raise HTTPException(
            status_code=400,
            detail="Give this folder a name.",
        )

    if len(alias) > 64:

        raise HTTPException(
            status_code=400,
            detail="That folder name is too long.",
        )

    # -----------------------------------------------------
    # Validate path exists
    # -----------------------------------------------------

    if not os.path.exists(folder.absolute_path) or not os.path.isdir(
        folder.absolute_path
    ):

        raise HTTPException(
            status_code=400, detail=("Invalid absolute path " "on server.")
        )

    # -----------------------------------------------------
    # Store canonical path
    # -----------------------------------------------------

    canonical_path = _canonical_path(folder.absolute_path)

    # -----------------------------------------------------
    # The folder must live inside the J-Cloud root.
    #
    # This is what stops a paired phone from adding
    # C:\\ or any other arbitrary Windows directory.
    # -----------------------------------------------------

    if not is_inside_sandbox(canonical_path):

        logger.warning(
            "Rejected allowed-folder request outside the " "J-Cloud root: %s",
            canonical_path,
        )

        raise HTTPException(
            status_code=403,
            detail=("That folder is outside the J-Cloud folder on " "your laptop."),
        )

    canonical_path = os.path.normpath(canonical_path)

    existing = (
        db.query(AllowedFolderModel)
        .filter(AllowedFolderModel.absolute_path == canonical_path)
        .first()
    )

    if existing:

        return {"message": "Folder is already allowed.", "folder_id": existing.id}

    new_folder = AllowedFolderModel(
        folder_alias=folder.folder_alias, absolute_path=canonical_path
    )

    db.add(new_folder)

    db.commit()

    db.refresh(new_folder)

    logger.info(
        "Folder allowed: '%s' -> %s", folder.folder_alias, new_folder.absolute_path
    )

    return {"message": "Folder added to allowed list.", "folder_id": new_folder.id}


# =========================================================
# List Allowed Folders
# =========================================================


@app.get("/api/v1/folders/allowed")
def list_allowed_folders(
    current_user: UserModel = Depends(require_auth), db: Session = Depends(get_db)
):

    folders = (
        db.query(AllowedFolderModel).filter(AllowedFolderModel.is_active == True).all()
    )

    return [
        {"id": f.id, "alias": f.folder_alias, "path": f.absolute_path} for f in folders
    ]
# =========================================================
# Remove Allowed Folder
# =========================================================
#
# Soft-deletes a sub-scope. The folder on disk is never
# touched - J-Cloud simply stops serving it.


@app.delete("/api/v1/folders/allowed/{folder_id}")
def remove_allowed_folder(
    folder_id: int,
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):

    root = require_sandbox_root()

    folder = (
        db.query(AllowedFolderModel)
        .filter(
            AllowedFolderModel.id == folder_id,
            AllowedFolderModel.is_active == True,
        )
        .first()
    )

    if not folder:

        raise HTTPException(status_code=404, detail="Folder not found.")

    # -----------------------------------------------------
    # The J-Cloud root is permanent.
    #
    # Removing it would leave the account with no scope at
    # all, which is indistinguishable from a broken server.
    # -----------------------------------------------------

    if _canonical_path(folder.absolute_path) == root:

        raise HTTPException(
            status_code=400,
            detail=(
                "Your J-Cloud folder is permanent. Remove the "
                "folders inside it instead."
            ),
        )

    folder.is_active = False

    db.commit()

    logger.info(
        "Folder removed from allowed list: '%s' (%s)",
        folder.folder_alias,
        folder.absolute_path,
    )

    return {"status": "success", "folder_id": folder_id}


# =========================================================
# Restricted File System Access
# =========================================================


def is_path_allowed(requested_path: str, db: Session) -> bool:

    # -----------------------------------------------------
    # The J-Cloud root is the hard boundary.
    #
    # This runs before the database lookup, so no row in
    # allowed_folders can ever authorise a path outside it.
    #
    # Fail closed: if no root is configured, nothing is
    # served. An empty allowed-folder list also serves
    # nothing - access always requires an explicitly
    # configured folder that passed validation.
    # -----------------------------------------------------

    if not SANDBOX_ROOT:

        logger.warning(
            "Denied request: no J-Cloud root is configured (%s)",
            requested_path,
        )

        return False

    if not is_inside_sandbox(requested_path):

        logger.warning("Blocked path outside the J-Cloud root: %s", requested_path)

        return False

    allowed_folders = (
        db.query(AllowedFolderModel).filter(AllowedFolderModel.is_active == True).all()
    )

    # -----------------------------------------------------
    # Strict: no explicitly allowed folder means no access.
    # -----------------------------------------------------

    if not allowed_folders:

        logger.warning(
            "Denied request: no allowed folder is configured (%s)",
            requested_path,
        )

        return False

    # -----------------------------------------------------
    # Resolve requested path canonically.
    # -----------------------------------------------------

    req_path_abs = _canonical_path(requested_path)

    # -----------------------------------------------------
    # Compare against every allowed root.
    # -----------------------------------------------------

    for folder in allowed_folders:

        allowed_abs = _canonical_path(folder.absolute_path)

        if req_path_abs == allowed_abs or req_path_abs.startswith(allowed_abs + os.sep):

            return True

    return False


def get_default_allowed_path(db: Session) -> str:

    # Refuse cleanly when the server has no root configured.
    require_sandbox_root()

    allowed_folders = (
        db.query(AllowedFolderModel).filter(AllowedFolderModel.is_active == True).all()
    )

    if not allowed_folders:

        raise HTTPException(
            status_code=403,
            detail=("No folders have been allowed " "by the server owner yet."),
        )

    return allowed_folders[0].absolute_path


# =========================================================
# Browse Files
# =========================================================


@app.get("/api/v1/files/browse", response_model=DirectoryContents)
def browse_files(
    directory_path: Optional[str] = Query(None),
    limit: Optional[int] = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    target_path = directory_path or get_default_allowed_path(db)

    # -----------------------------------------------------
    # Security check
    # -----------------------------------------------------

    if not is_path_allowed(target_path, db):

        logger.warning(
            "Blocked browse attempt outside " "allowed folders: %s", target_path
        )

        raise HTTPException(
            status_code=403,
            detail=("Access denied: Directory is " "outside allowed folders."),
        )

    # -----------------------------------------------------
    # Validate directory
    # -----------------------------------------------------

    if not os.path.exists(target_path) or not os.path.isdir(target_path):

        raise HTTPException(status_code=404, detail=("Directory path does not exist."))

    items = []

    try:

        with os.scandir(target_path) as entries:

            for entry in entries:

                try:

                    stat_info = entry.stat(follow_symlinks=False)

                    modified_iso = datetime.fromtimestamp(
                        stat_info.st_mtime
                    ).isoformat()

                    items.append(
                        FileItem(
                            name=entry.name,
                            path=entry.path,
                            is_directory=entry.is_dir(follow_symlinks=False),
                            size_bytes=(
                                stat_info.st_size
                                if not entry.is_dir(follow_symlinks=False)
                                else 0
                            ),
                            modified_time=modified_iso,
                        )
                    )

                except PermissionError:

                    continue

    except PermissionError:

        raise HTTPException(
            status_code=403, detail=("Permission denied accessing " "this directory.")
        )

    # -----------------------------------------------------
    # Directories first, then files alphabetically.
    # -----------------------------------------------------

    items.sort(key=lambda x: (not x.is_directory, x.name.lower()))

    # -----------------------------------------------------
    # F3 / D02: paging. The full, sorted listing is built
    # exactly as before, so the order and the total are the
    # same on every page; only the slice sent back changes.
    # Without a limit the whole folder is returned, so older
    # app versions behave as they always have.
    # -----------------------------------------------------

    total = len(items)

    if limit is not None:

        items = items[offset : offset + limit]

    elif offset:

        items = items[offset:]

    return DirectoryContents(
        current_path=target_path,
        items=items,
        total=total,
        offset=offset,
        limit=limit,
    )


# =========================================================
# Recent Files (D14 / F2)
# =========================================================
#
# The newest files across EVERY active allowed folder, sorted by
# modified time on the laptop. Feeds the Home tab "Recent files"
# card.
#
# Same access rule as browse (require_subscription_access): LAN
# works on Basic and Premium, the tunnel needs Premium checked
# fresh. Does not count toward the daily download limit.
#
# Safety:
#   - every allowed folder must pass is_path_allowed() (so the My
#     Cloud root is still the hard boundary) and nested allowed
#     folders are walked once;
#   - symlinks and junctions are never followed, and every folder
#     opened must still resolve inside its allowed root;
#   - depth, entry-count and time limits stop a huge tree from
#     stalling the laptop; "truncated" says a limit was hit.
#
# Items use the browse FileItem shape and the same path form, so
# download, preview, rename and the details sheet work unchanged.

RECENT_MAX_DEPTH = 8

RECENT_MAX_ENTRIES = 20000

RECENT_TIME_BUDGET_SECONDS = 2.5

RECENT_SKIP_NAMES = {"desktop.ini", "thumbs.db"}

RECENT_SKIP_SUFFIXES = (".tmp", ".part", ".crdownload")


class RecentFiles(BaseModel):

    items: List[FileItem]

    truncated: bool

    scanned: int


def _recent_skip(name: str) -> bool:
    """Hidden, Office lock, system and unfinished-download files."""

    lower = name.lower()

    if lower.startswith(".") or lower.startswith("~$"):
        return True

    if lower in RECENT_SKIP_NAMES:
        return True

    return lower.endswith(RECENT_SKIP_SUFFIXES)


def _recent_is_link(entry) -> bool:
    """True for symlinks and Windows junctions. Fails closed."""

    try:

        if entry.is_symlink():
            return True

        is_junction = getattr(entry, "is_junction", None)

        if is_junction is not None and is_junction():
            return True

    except OSError:

        return True

    return False


# The Home screen calls /files/recent every time it is shown. Each call
# used to walk up to 20,000 entries - disk the download path is reading
# from - for a list that changes at most once a second. Cache the walk
# briefly; the per-request sandbox and allowed-folder checks still run.
RECENT_CACHE_TTL_SECONDS = 60.0

RECENT_CACHE_MAX_KEYS = 8

_recent_cache_lock = threading.Lock()

_recent_cache: dict = {}

_recent_key_locks: dict = {}


def _scan_recent_files(roots, limit):
    """Walk the roots once and return (newest, truncated, scanned)."""

    newest = []

    scanned = 0

    counter = 0

    truncated = False

    deadline = time.monotonic() + RECENT_TIME_BUDGET_SECONDS

    for root_canon, root_stored in roots:

        stack = [(root_stored, 0)]

        while stack:

            if scanned >= RECENT_MAX_ENTRIES or time.monotonic() > deadline:
                truncated = True
                break

            current, depth = stack.pop()

            current_canon = _canonical_path(current)

            if not (
                current_canon == root_canon
                or current_canon.startswith(root_canon + os.sep)
            ):
                continue

            try:

                with os.scandir(current) as entries:

                    for entry in entries:

                        scanned += 1

                        if scanned > RECENT_MAX_ENTRIES:
                            truncated = True
                            break

                        if _recent_skip(entry.name) or _recent_is_link(entry):
                            continue

                        try:

                            if entry.is_dir(follow_symlinks=False):

                                if depth + 1 <= RECENT_MAX_DEPTH:
                                    stack.append((entry.path, depth + 1))
                                else:
                                    truncated = True

                                continue

                            if not entry.is_file(follow_symlinks=False):
                                continue

                            stat_info = entry.stat(follow_symlinks=False)

                        except OSError:

                            continue

                        counter += 1

                        record = (
                            stat_info.st_mtime,
                            counter,
                            entry.name,
                            entry.path,
                            stat_info.st_size,
                        )

                        if len(newest) < limit:
                            heapq.heappush(newest, record)
                        elif record[0] > newest[0][0]:
                            heapq.heapreplace(newest, record)

            except OSError:

                # PermissionError and vanished folders: skip.
                continue

        if truncated:
            break

    if truncated:

        logger.info(
            "Recent files: a scan limit was reached (%s entries scanned)",
            scanned,
        )

    return newest, truncated, scanned


def _recent_files_cached(roots, limit):
    """Return (newest, truncated, scanned), reusing a scan for 60 s.

    Single-flight: concurrent misses for one key scan once. The key
    includes the canonical root set, so removing an allowed folder can
    never serve that folder's old entries.
    """

    key = (limit, tuple(canon for canon, _ in roots))

    with _recent_cache_lock:

        entry = _recent_cache.get(key)

        if entry is not None and (
            time.monotonic() - entry[0] < RECENT_CACHE_TTL_SECONDS
        ):
            return entry[1]

        key_lock = _recent_key_locks.get(key)

        if key_lock is None:
            key_lock = _recent_key_locks[key] = threading.Lock()

    with key_lock:

        with _recent_cache_lock:

            entry = _recent_cache.get(key)

            if entry is not None and (
                time.monotonic() - entry[0] < RECENT_CACHE_TTL_SECONDS
            ):
                return entry[1]

        value = _scan_recent_files(roots, limit)

        with _recent_cache_lock:

            _recent_cache[key] = (time.monotonic(), value)

            overflow = len(_recent_cache) - RECENT_CACHE_MAX_KEYS

            if overflow > 0:

                oldest = sorted(
                    _recent_cache.items(), key=lambda item: item[1][0]
                )

                for stale_key, _ in oldest[:overflow]:
                    _recent_cache.pop(stale_key, None)
                    _recent_key_locks.pop(stale_key, None)

        return value


@app.get("/api/v1/files/recent", response_model=RecentFiles)
def recent_files(
    limit: int = Query(20, ge=1, le=50),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    # Refuse cleanly when the server has no root configured.
    require_sandbox_root()

    allowed_folders = (
        db.query(AllowedFolderModel).filter(AllowedFolderModel.is_active == True).all()
    )

    # -----------------------------------------------------
    # Roots: allowed, existing, and not inside another root.
    # Walk from the stored path (same form browse returns);
    # compare using the canonical form.
    # -----------------------------------------------------

    candidates = []

    for folder in allowed_folders:

        stored = folder.absolute_path

        if not stored or not is_path_allowed(stored, db):
            continue

        if not os.path.isdir(stored):
            continue

        candidates.append((_canonical_path(stored), stored))

    candidates.sort(key=lambda pair: len(pair[0]))

    roots = []

    for canon, stored in candidates:

        if any(canon == c or canon.startswith(c + os.sep) for c, _ in roots):
            continue

        roots.append((canon, stored))

    # -----------------------------------------------------
    # Walk, keeping only the newest `limit` files.
    # -----------------------------------------------------

    newest, truncated, scanned = _recent_files_cached(roots, limit)

    newest.sort(key=lambda r: (r[0], r[1]), reverse=True)

    items = [
        FileItem(
            name=name,
            path=path,
            is_directory=False,
            size_bytes=size,
            modified_time=datetime.fromtimestamp(mtime).isoformat(),
        )
        for mtime, _, name, path, size in newest
    ]

    return RecentFiles(items=items, truncated=truncated, scanned=scanned)


# =========================================================
# Download File
# =========================================================


# -----------------------------------------------------
# Resumable download tokens (Part 2 / B2)
#
# A transfer that dies mid-body — a relay session close, a dropped
# phone connection, a hotspot re-map — used to start again from zero,
# which for a large file on Basic also spends a second daily
# allowance. The endpoint already serves Range requests correctly,
# so the phone could continue from the byte it already holds; what
# it lacked was proof that a continuation belongs to the transfer
# that already paid. That proof is this token.
#
# The token is an HMAC over the transfer's identity — user, canonical
# path, size, mtime_ns, expiry and a nonce — under a secret generated
# at process start and never persisted, so a restart invalidates every
# token (acceptable: the client restarts the transfer).
#
# It grants nothing on its own. Every request still runs
# is_path_allowed() first, and a token can only turn one paid
# transfer into a continuation of itself: same user, same bytes,
# same file, before its expiry. The daily allowance is charged
# once, on the request that starts the transfer. A missing, forged,
# expired or spent token on a continuation is refused with 403
# download_session_invalid, and the client restarts from zero and
# pays one new allowance.
# -----------------------------------------------------

DOWNLOAD_RESUME_TTL_SECONDS = 900

DOWNLOAD_RESUME_MAX_ENTRIES = 256

_download_resume_secret = secrets.token_bytes(32)

_download_resume_lock = threading.Lock()

# nonce -> {
#     "user", "path", "size", "mtime_ns", "expires_at", "revoked"
# }
_download_resume_tokens = {}

def _prune_download_resume_tokens_locked():

    """Drop revoked and expired entries, then keep the store bounded.

    Caller must hold ``_download_resume_lock``.
    """

    now = time.time()

    for nonce in [
        nonce
        for nonce, record in _download_resume_tokens.items()
        if record["revoked"] or record["expires_at"] <= now
    ]:
        del _download_resume_tokens[nonce]

    overflow = len(_download_resume_tokens) - DOWNLOAD_RESUME_MAX_ENTRIES

    if overflow > 0:
        oldest = sorted(
            _download_resume_tokens,
            key=lambda nonce: _download_resume_tokens[nonce]["expires_at"],
        )[:overflow]

        for nonce in oldest:
            del _download_resume_tokens[nonce]

def _download_resume_fingerprint(username, canonical_path, size, mtime_ns, expiry_text, nonce):

    """HMAC over the transfer identity. The expiry is the token's own
    text, so the signature covers it exactly as it was issued."""

    message = "|".join(
        [
            str(username),
            str(canonical_path),
            str(size),
            str(mtime_ns),
            str(expiry_text),
            str(nonce),
        ]
    )

    return hmac.new(
        _download_resume_secret, message.encode("utf-8"), hashlib.sha256
    ).hexdigest()

def _issue_download_resume_token(username, canonical_path, size, mtime_ns):

    """Mint a token bound to this user, this file and this size."""

    expires_at = time.time() + DOWNLOAD_RESUME_TTL_SECONDS
    expiry_text = "%.0f" % expires_at
    nonce = secrets.token_hex(8)

    fingerprint = _download_resume_fingerprint(
        username, canonical_path, size, mtime_ns, expiry_text, nonce
    )

    with _download_resume_lock:
        _download_resume_tokens[nonce] = {
            "user": username,
            "path": canonical_path,
            "size": size,
            "mtime_ns": mtime_ns,
            "expires_at": expires_at,
            "revoked": False,
        }

        # Prune after the insert, so the newest token is never the one
        # dropped by the cap.
        _prune_download_resume_tokens_locked()

    return ".".join([expiry_text, nonce, fingerprint])

def _lookup_download_resume_token(token, username, canonical_path, size, mtime_ns):

    """Return the nonce of a valid continuation token, else None.

    Every mismatch — bad shape, wrong HMAC, expiry, revoked, or a
    record bound to another user, path, size or mtime — fails closed.
    """

    if not token:
        return None

    parts = token.split(".")

    if len(parts) != 3:
        return None

    expiry_text, nonce, fingerprint = parts

    expected = _download_resume_fingerprint(
        username, canonical_path, size, mtime_ns, expiry_text, nonce
    )

    if not hmac.compare_digest(expected, fingerprint):
        return None

    try:
        expires_at = float(expiry_text)
    except ValueError:
        return None

    if expires_at <= time.time():
        return None

    with _download_resume_lock:
        record = _download_resume_tokens.get(nonce)

        if record is None or record["revoked"]:
            return None

        if (
            record["user"] != username
            or record["path"] != canonical_path
            or record["size"] != size
            or record["mtime_ns"] != mtime_ns
        ):
            return None

        return nonce

def _rotate_download_resume_token(nonce, username, canonical_path, size, mtime_ns):

    """Spend one token and mint the next for the same transfer.

    Rotating keeps a long transfer from reusing a single nonce, while
    the binding stays identical, so the new token proves exactly what
    the old one did.
    """

    _revoke_download_resume_token(nonce)

    return _issue_download_resume_token(username, canonical_path, size, mtime_ns)

def _revoke_download_resume_token(nonce):

    """Mark a token spent; a replay after this gets 403."""

    with _download_resume_lock:
        record = _download_resume_tokens.get(nonce)

        if record is not None:
            record["revoked"] = True


def _download_continuation_start(range_header):

    """Bytes this request wants to continue from, or None.

    Only an open-ended "bytes=<n>-" with n > 0 counts: that is what a
    resumption sends. A bounded range (a seek) keeps the ordinary
    request path, so nothing that uses Range today changes behaviour.
    """

    if not range_header:
        return None

    header = range_header.strip()

    if not header.lower().startswith("bytes="):
        return None

    spec = header[6:].strip()

    if "," in spec or not spec.endswith("-"):
        return None

    start_text = spec[:-1].strip()

    if not start_text.isdigit():
        return None

    start = int(start_text)

    return start if start > 0 else None


@app.get("/api/v1/files/download")
def download_file(
    request: Request,
    file_path: str = Query(...),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Security check
    # -----------------------------------------------------

    if not is_path_allowed(file_path, db):

        logger.warning(
            "Blocked download attempt outside " "allowed folders: %s", file_path
        )

        raise HTTPException(
            status_code=403,
            detail=("Access denied: File is " "outside allowed folders."),
        )

    # -----------------------------------------------------
    # Canonicalise.
    #
    # is_path_allowed() resolved the path internally; the
    # operation must use that SAME resolved value, or a
    # symlink/junction swapped in after the check would be
    # followed by the filesystem call.
    # -----------------------------------------------------

    file_path = _canonical_path(file_path)

    # -----------------------------------------------------
    # Validate file
    # -----------------------------------------------------

    if not os.path.exists(file_path) or os.path.isdir(file_path):

        raise HTTPException(status_code=404, detail="File not found.")

    file_stat = os.stat(file_path)

    # -----------------------------------------------------
    # Check download usage
    #
    # A continuation proves the allowance was already charged for
    # this transfer, so it skips the usage call; starting a new
    # transfer still pays exactly once.
    # -----------------------------------------------------

    continuation_start = _download_continuation_start(
        request.headers.get("range")
    )

    resume_user = getattr(current_user, "username", "") or ""

    if continuation_start:

        resume_nonce = _lookup_download_resume_token(
            request.headers.get("x-jcloud-download-token"),
            resume_user,
            file_path,
            file_stat.st_size,
            file_stat.st_mtime_ns,
        )

        if resume_nonce is None:

            logger.warning(
                "Refused download continuation at byte %d for %s: "
                "no valid resume token",
                continuation_start,
                file_path,
            )

            raise CodedHTTPException(
                status_code=403,
                code="download_session_invalid",
                detail=(
                    "This download cannot be resumed. "
                    "Start it again."
                ),
            )

        logger.info(
            "Download resumed at byte %d for %s (usage already charged)",
            continuation_start,
            file_path,
        )

        # Nothing left to send: the transfer already finished, so the
        # token is spent and a replay must not be honoured again.
        if continuation_start >= file_stat.st_size:

            _revoke_download_resume_token(resume_nonce)

            raise HTTPException(
                status_code=416,
                detail="Range beyond end of file.",
            )

        resume_token = _rotate_download_resume_token(
            resume_nonce,
            resume_user,
            file_path,
            file_stat.st_size,
            file_stat.st_mtime_ns,
        )

    else:

        usage_started = time.monotonic()

        usage = consume_online_usage(
            "download",
            deadline=getattr(request.state, "download_deadline", None),
        )

        logger.info(
            "Download usage check [%s] for %s took %.1f ms (plan=%s)",
            getattr(request.state, "download_timing_id", "-"),
            os.path.basename(file_path),
            (time.monotonic() - usage_started) * 1000.0,
            (usage or {}).get("plan", "?"),
        )

        logger.info("File downloaded: %s", file_path)

        resume_token = _issue_download_resume_token(
            resume_user,
            file_path,
            file_stat.st_size,
            file_stat.st_mtime_ns,
        )

    response = FileResponse(
        path=file_path,
        filename=os.path.basename(file_path),
        media_type="application/octet-stream",
    )

    response.headers["X-JCloud-Download-Token"] = resume_token

    return response


# =========================================================
# File Preview (F1 + S8)
# =========================================================
#
# Streams a file inline so the phone can show it without saving
# it. Uses the same allowed-folders check and the same canonical
# path as download_file(). Previews do NOT count toward the daily
# download limit.
#
# Plans: images, PDFs and text on Basic and Premium; video on
# Premium only (402 on Basic, which the app turns into the upgrade
# dialog). Locked accounts are refused by require_subscription_access
# exactly as downloads are. Other file types answer 415 so the app
# offers Download instead.
#
# Supports HEAD (the app's "may I preview this?" check, which sends
# no file data) and a single byte range (video seeking, and the
# capped read for text files).

_PREVIEW_IMAGE_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "heic": "image/heic",
    "heif": "image/heif",
}

_PREVIEW_VIDEO_TYPES = {
    "mp4": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "m4v": "video/x-m4v",
    "mkv": "video/x-matroska",
    "avi": "video/x-msvideo",
}

# Text files are ALWAYS served as text/plain, whatever the
# extension, so an .html or .js file is shown, never executed.
_PREVIEW_TEXT_EXTS = {
    "txt",
    "md",
    "csv",
    "log",
    "json",
    "xml",
    "yaml",
    "yml",
    "ini",
    "cfg",
    "conf",
    "py",
    "dart",
    "js",
    "ts",
    "html",
    "css",
}

_PREVIEW_CHUNK = 64 * 1024


def _preview_kind(path: str):
    ext = os.path.splitext(path)[1].lower().lstrip(".")

    if ext in _PREVIEW_IMAGE_TYPES:
        return "image", _PREVIEW_IMAGE_TYPES[ext]

    if ext in _PREVIEW_VIDEO_TYPES:
        return "video", _PREVIEW_VIDEO_TYPES[ext]

    if ext == "pdf":
        return "pdf", "application/pdf"

    if ext in _PREVIEW_TEXT_EXTS:
        return "text", "text/plain; charset=utf-8"

    return None, None


def _parse_byte_range(header: Optional[str], size: int):
    """
    Parse a single "bytes=start-end" Range header.

    Returns (start, end) inclusive, or None to send the whole file
    (no header, multiple ranges, or a header we do not understand).
    Raises 416 for a well-formed range that lies outside the file.
    """
    if not header or size <= 0:
        return None

    header = header.strip()

    if not header.lower().startswith("bytes="):
        return None

    spec = header[6:].strip()

    if "," in spec:
        return None

    start_s, sep, end_s = spec.partition("-")

    if not sep:
        return None

    try:
        if start_s.strip() == "":
            # Suffix range: the last N bytes.
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(size - suffix, 0)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s.strip() else size - 1
    except ValueError:
        return None

    if start < 0 or start >= size or end < start:
        raise HTTPException(
            status_code=416,
            detail="Requested range not satisfiable.",
            headers={"Content-Range": f"bytes */{size}"},
        )

    return start, min(end, size - 1)


def _iter_file_range(path: str, start: int, length: int):
    with open(path, "rb") as fh:
        fh.seek(start)
        remaining = length

        while remaining > 0:
            chunk = fh.read(min(_PREVIEW_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


@app.api_route("/api/v1/files/preview", methods=["GET", "HEAD"])
def preview_file(
    request: Request,
    file_path: str = Query(...),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Security check (same as download_file)
    # -----------------------------------------------------

    if not is_path_allowed(file_path, db):

        logger.warning("Blocked preview attempt outside allowed folders: %s", file_path)

        raise HTTPException(
            status_code=403,
            detail=("Access denied: File is " "outside allowed folders."),
        )

    # Use the SAME resolved path the check used (see download_file).
    file_path = _canonical_path(file_path)

    if not os.path.exists(file_path) or os.path.isdir(file_path):
        raise HTTPException(status_code=404, detail="File not found.")

    # -----------------------------------------------------
    # Type and plan
    # -----------------------------------------------------

    kind, media_type = _preview_kind(file_path)

    if kind is None:
        raise HTTPException(
            status_code=415,
            detail="No preview for this file type. Download it instead.",
        )

    if kind == "video":
        subscription = get_online_subscription_status()

        if subscription["plan"] != "PREMIUM" or subscription["status"] != "active":
            raise HTTPException(
                status_code=402,
                detail="Video preview is part of Premium.",
            )

    # -----------------------------------------------------
    # Range and headers
    # -----------------------------------------------------

    size = os.path.getsize(file_path)

    byte_range = _parse_byte_range(request.headers.get("range"), size)

    from urllib.parse import quote

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": "inline; filename*=UTF-8''"
        + quote(os.path.basename(file_path)),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }

    if byte_range is None:
        start, end, status_code = 0, size - 1, 200
    else:
        start, end = byte_range
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    length = max(end - start + 1, 0)
    headers["Content-Length"] = str(length)

    if request.method == "HEAD":
        return Response(
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )

    # A video sends many range requests; log only the first.
    if start == 0:
        logger.info("File preview: %s (%s)", file_path, kind)

    return StreamingResponse(
        _iter_file_range(file_path, start, length),
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


# =========================================================
# Resumable upload sessions (U1-plain, RELAY_UPLOAD_RESUME_REPORT.md)
#
# A relay session that dies mid-body truncates an upload. Instead of
# restarting from zero, the client opens a session (filename + size),
# streams raw bytes with the token, and after a drop asks the server
# how many bytes it durably holds, then continues from that offset.
# The server — never the client — decides the resume offset, so bytes
# lost in flight can never be skipped. Usage is still charged exactly
# once, only after the atomic commit.
# =========================================================

UPLOAD_RESUME_TTL_SECONDS = 900

UPLOAD_RESUME_MAX_ENTRIES = 256

UPLOAD_RESUME_TOKEN_HEADER = "X-JCloud-Upload-Token"

_upload_resume_secret = secrets.token_bytes(32)

_upload_resume_lock = threading.Lock()

# nonce -> {"user", "path", "size", "temp_path", "expires_at", "revoked"}
_upload_resume_sessions = {}


def _upload_resume_fingerprint(username, canonical_path, size, expiry_text, nonce):

    message = "|".join(
        [str(username), str(canonical_path), str(size), str(expiry_text), str(nonce)]
    )

    return hmac.new(
        _upload_resume_secret, message.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _remove_upload_temp_locked(temp_path):

    try:
        os.remove(temp_path)
    except OSError:
        pass


def _prune_upload_resume_sessions_locked():

    """Drop expired sessions (deleting their temp files) and cap the store.

    Caller must hold ``_upload_resume_lock``. Rotation never leaves a
    revoked orphan behind, so every record here owns its temp file.
    """

    now = time.time()

    for nonce in [
        nonce
        for nonce, record in _upload_resume_sessions.items()
        if record["expires_at"] <= now
    ]:
        _remove_upload_temp_locked(_upload_resume_sessions.pop(nonce)["temp_path"])

    overflow = len(_upload_resume_sessions) - UPLOAD_RESUME_MAX_ENTRIES

    if overflow > 0:
        oldest = sorted(
            _upload_resume_sessions,
            key=lambda nonce: _upload_resume_sessions[nonce]["expires_at"],
        )[:overflow]

        for nonce in oldest:
            _remove_upload_temp_locked(_upload_resume_sessions.pop(nonce)["temp_path"])


def _issue_upload_resume_token(username, canonical_path, size, temp_path):

    expires_at = time.time() + UPLOAD_RESUME_TTL_SECONDS
    expiry_text = "%.0f" % expires_at
    nonce = secrets.token_hex(8)

    fingerprint = _upload_resume_fingerprint(
        username, canonical_path, size, expiry_text, nonce
    )

    with _upload_resume_lock:
        _upload_resume_sessions[nonce] = {
            "user": username,
            "path": canonical_path,
            "size": size,
            "temp_path": temp_path,
            "expires_at": expires_at,
            "revoked": False,
        }

        _prune_upload_resume_sessions_locked()

    return ".".join([expiry_text, nonce, fingerprint])


def _lookup_upload_resume_token(token, username):

    """Return the nonce of a valid session token, else None (fail closed)."""

    if not token:
        return None

    parts = token.split(".")

    if len(parts) != 3:
        return None

    expiry_text, nonce, fingerprint = parts

    try:
        expires_at = float(expiry_text)
    except ValueError:
        return None

    if expires_at <= time.time():
        return None

    with _upload_resume_lock:
        record = _upload_resume_sessions.get(nonce)

        if record is None or record["revoked"] or record["expires_at"] <= time.time():
            return None

        expected = _upload_resume_fingerprint(
            username, record["path"], record["size"], expiry_text, nonce
        )

        if not hmac.compare_digest(expected, fingerprint):
            return None

        if record["user"] != username:
            return None

        return nonce


def _rotate_upload_resume_token(nonce, username):

    """Spend one token and mint the next for the same temp file."""

    with _upload_resume_lock:
        record = _upload_resume_sessions.get(nonce)

        if record is None:
            return None

        path, size, temp_path = record["path"], record["size"], record["temp_path"]

        # Drop the old record without touching the temp file: the new
        # token continues the same transfer.
        del _upload_resume_sessions[nonce]

    return _issue_upload_resume_token(username, path, size, temp_path)


def _drop_upload_resume_session(nonce, delete_temp):

    """Terminally remove a session; optionally delete its temp file."""

    with _upload_resume_lock:
        record = _upload_resume_sessions.pop(nonce, None)

    if record is not None and delete_temp:
        _remove_upload_temp_locked(record["temp_path"])


def _upload_session_record(nonce):

    with _upload_resume_lock:
        return dict(_upload_resume_sessions.get(nonce) or {})


class UploadSessionCreate(BaseModel):

    filename: str
    destination_directory: Optional[str] = None
    size: int


def _upload_session_invalid():

    return CodedHTTPException(
        status_code=403,
        code="upload_session_invalid",
        detail="This upload cannot be resumed. Start it again.",
    )


@app.post("/api/v1/files/upload/session")
def create_upload_session(
    payload: UploadSessionCreate,
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    target_directory = payload.destination_directory or get_default_allowed_path(db)

    if not is_path_allowed(target_directory, db):
        logger.warning(
            "Blocked upload session outside allowed folders: %s", target_directory
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied: Target directory is not allowed.",
        )

    if not os.path.exists(target_directory) or not os.path.isdir(target_directory):
        raise HTTPException(
            status_code=400, detail="Invalid destination directory path."
        )

    filename = os.path.basename(payload.filename or "")

    if not filename or filename in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid file name.")

    if _is_reserved_windows_name(filename):
        logger.warning("Rejected reserved/invalid upload name: %r", filename)
        raise HTTPException(
            status_code=400, detail="That file name is not allowed."
        )

    target_file_path = _canonical_path(os.path.join(target_directory, filename))

    if not is_path_allowed(target_file_path, db):
        logger.warning(
            "Blocked upload session outside allowed folders: %s", target_file_path
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied: File path is outside allowed folders.",
        )

    if os.path.exists(target_file_path):
        raise HTTPException(
            status_code=409, detail="An item with that name already exists."
        )

    if payload.size < 0 or payload.size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                "File is too large. The maximum upload size is "
                f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
            ),
        )

    check_online_usage_allowance("upload")

    username = getattr(current_user, "username", "") or ""

    temp_path = os.path.join(
        os.path.dirname(target_file_path),
        f".part-{uuid.uuid4().hex}-{filename}",
    )

    with open(temp_path, "wb"):
        pass

    token = _issue_upload_resume_token(username, target_file_path, payload.size, temp_path)

    logger.info(
        "Upload session opened for %s (%d bytes) by %s", target_file_path, payload.size, username
    )

    return JSONResponse(
        {
            "token": token,
            "offset": 0,
            "size": payload.size,
            "path": target_file_path,
        },
        headers={UPLOAD_RESUME_TOKEN_HEADER: token},
    )


@app.get("/api/v1/files/upload/session")
def probe_upload_session(
    request: Request,
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    username = getattr(current_user, "username", "") or ""

    nonce = _lookup_upload_resume_token(
        request.headers.get(UPLOAD_RESUME_TOKEN_HEADER.lower()), username
    )

    if nonce is None:
        logger.warning("Refused upload session probe for %s: no valid token", username)
        raise _upload_session_invalid()

    record = _upload_session_record(nonce)

    if not is_path_allowed(record["path"], db):
        logger.warning("Blocked upload session probe outside allowed folders: %s", record["path"])
        raise HTTPException(
            status_code=403,
            detail="Access denied: File path is outside allowed folders.",
        )

    temp_path = record["temp_path"]
    offset = os.path.getsize(temp_path) if os.path.exists(temp_path) else 0

    if offset > record["size"]:
        logger.error("Upload session temp larger than declared size: %s", temp_path)
        _drop_upload_resume_session(nonce, delete_temp=True)
        raise _upload_session_invalid()

    token = _rotate_upload_resume_token(nonce, username)

    return JSONResponse(
        {"token": token, "offset": offset, "size": record["size"]},
        headers={UPLOAD_RESUME_TOKEN_HEADER: token},
    )


@app.put("/api/v1/files/upload/session")
async def put_upload_session_bytes(
    request: Request,
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    username = getattr(current_user, "username", "") or ""

    nonce = _lookup_upload_resume_token(
        request.headers.get(UPLOAD_RESUME_TOKEN_HEADER.lower()), username
    )

    if nonce is None:
        logger.warning("Refused upload append for %s: no valid token", username)
        raise _upload_session_invalid()

    record = _upload_session_record(nonce)
    target_file_path = record["path"]
    temp_path = record["temp_path"]
    size = record["size"]

    if not is_path_allowed(target_file_path, db):
        logger.warning("Blocked upload append outside allowed folders: %s", target_file_path)
        raise HTTPException(
            status_code=403,
            detail="Access denied: File path is outside allowed folders.",
        )

    if os.path.exists(target_file_path):
        _drop_upload_resume_session(nonce, delete_temp=True)
        raise HTTPException(
            status_code=409, detail="An item with that name already exists."
        )

    # The server's durable temp size is the only trusted resume offset.
    offset = os.path.getsize(temp_path) if os.path.exists(temp_path) else 0

    if offset > size:
        _drop_upload_resume_session(nonce, delete_temp=True)
        raise _upload_session_invalid()

    content_length = request.headers.get("content-length")

    if content_length is not None:
        try:
            if offset + int(content_length) > size:
                _drop_upload_resume_session(nonce, delete_temp=True)
                raise HTTPException(
                    status_code=413,
                    detail="Upload body exceeds the declared file size.",
                )
        except ValueError:
            pass

    written = offset
    interrupted = False

    try:
        with open(temp_path, "ab") as buffer:
            async for chunk in request.stream():
                if not chunk:
                    continue
                written += len(chunk)
                if written > size:
                    raise HTTPException(
                        status_code=413,
                        detail="Upload body exceeds the declared file size.",
                    )
                buffer.write(chunk)
    except HTTPException:
        _drop_upload_resume_session(nonce, delete_temp=True)
        raise
    except OSError as exc:
        if getattr(exc, "errno", None) == 28:
            _drop_upload_resume_session(nonce, delete_temp=True)
            raise HTTPException(
                status_code=507,
                detail="Not enough free space on the laptop for this file.",
            )
        interrupted = True
    except Exception:
        # Client vanished mid-append: keep the temp so the next probe
        # can resume from the durable offset.
        interrupted = True

    if interrupted:
        logger.warning("Upload interrupted at byte %d for %s; resumable", written, target_file_path)
        token = _rotate_upload_resume_token(nonce, username)
        return JSONResponse(
            {"token": token, "offset": written, "size": size, "complete": False},
            headers={UPLOAD_RESUME_TOKEN_HEADER: token},
        )

    if written < size:
        token = _rotate_upload_resume_token(nonce, username)
        return JSONResponse(
            {"token": token, "offset": written, "size": size, "complete": False},
            headers={UPLOAD_RESUME_TOKEN_HEADER: token},
        )

    # Complete: commit atomically, then charge usage exactly once.
    free_bytes = shutil.disk_usage(os.path.dirname(target_file_path)).free

    if free_bytes < written:
        _drop_upload_resume_session(nonce, delete_temp=True)
        raise HTTPException(
            status_code=507,
            detail="Not enough free space on the laptop for this file.",
        )

    if os.path.exists(target_file_path):
        _drop_upload_resume_session(nonce, delete_temp=True)
        raise HTTPException(
            status_code=409, detail="An item with that name already exists."
        )

    os.replace(temp_path, target_file_path)
    _drop_upload_resume_session(nonce, delete_temp=False)

    logger.info("Upload resumed/committed: %s (%d bytes)", target_file_path, written)

    message = "File uploaded successfully."
    limit_reached = False
    usage_recorded = True

    try:
        consume_online_usage("upload")
    except HTTPException as e:
        usage_recorded = False
        if e.status_code == 429:
            limit_reached = True
            message = "File uploaded. You've now reached today's upload limit."
            logger.warning(
                "UPLOAD NOT COUNTED (limit reached after pre-check): %s",
                target_file_path,
            )
        else:
            logger.warning(
                "UPLOAD NOT COUNTED (usage could not be recorded, HTTP %s: %s): %s",
                e.status_code,
                e.detail,
                target_file_path,
            )

    logger.info("File uploaded: %s", target_file_path)

    return {
        "status": "success",
        "message": message,
        "path": target_file_path,
        "limit_reached": limit_reached,
        "usage_recorded": usage_recorded,
    }


# =========================================================
# Upload File
# =========================================================


@app.post("/api/v1/files/upload")
def upload_file(
    destination_directory: Optional[str] = Query(None),
    file: UploadFile = File(...),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    target_directory = destination_directory or get_default_allowed_path(db)

    # -----------------------------------------------------
    # Check destination directory
    # -----------------------------------------------------

    if not is_path_allowed(target_directory, db):

        logger.warning(
            "Blocked upload attempt outside " "allowed folders: %s", target_directory
        )

        raise HTTPException(
            status_code=403,
            detail=("Access denied: Target directory " "is not allowed."),
        )

    # -----------------------------------------------------
    # Validate destination directory exists
    # -----------------------------------------------------

    if not os.path.exists(target_directory) or not os.path.isdir(target_directory):

        raise HTTPException(
            status_code=400, detail=("Invalid destination " "directory path.")
        )

    # -----------------------------------------------------
    # SECURITY:
    # Strip directory information from
    # uploaded filename.
    # -----------------------------------------------------

    filename = os.path.basename(file.filename or "")

    if not filename or filename in (".", ".."):

        raise HTTPException(status_code=400, detail="Invalid file name.")

    # -----------------------------------------------------
    # Validate the name the same way Windows will.
    # -----------------------------------------------------

    if _is_reserved_windows_name(filename):

        logger.warning("Rejected reserved/invalid upload name: %r", filename)

        raise HTTPException(
            status_code=400,
            detail="That file name is not allowed.",
        )

    # -----------------------------------------------------
    # Build final destination, then CANONICALISE it.
    #
    # The canonical value is what actually gets written, so the
    # path that passed validation is the path used by the
    # filesystem call.
    # -----------------------------------------------------

    target_file_path = _canonical_path(os.path.join(target_directory, filename))

    # -----------------------------------------------------
    # SECURITY:
    # Re-check final destination using
    # canonical path resolution.
    # -----------------------------------------------------

    if not is_path_allowed(target_file_path, db):

        logger.warning(
            "Blocked upload attempt outside " "allowed folders: %s", target_file_path
        )

        raise HTTPException(
            status_code=403,
            detail=("Access denied: File path is " "outside allowed folders."),
        )

    # -----------------------------------------------------
    # Prevent overwrite.
    #
    # os.replace() would silently clobber an existing file, so
    # an upload named the same as an existing item would destroy
    # it with no warning. Refuse instead, matching the rename
    # handler's behaviour (409 Conflict).
    # -----------------------------------------------------

    if os.path.exists(target_file_path):

        logger.warning(
            "Refused upload that would overwrite an existing item: %s",
            target_file_path,
        )

        raise HTTPException(
            status_code=409,
            detail="An item with that name already exists.",
        )

    # -----------------------------------------------------
    # S6. Check the daily allowance BEFORE saving anything.
    #
    # A Basic user at the limit is refused here and nothing
    # is written. Premium makes no network call. Counting
    # still happens only after the file is saved (below).
    # -----------------------------------------------------

    check_online_usage_allowance("upload")

    # -----------------------------------------------------
    # Write to a temporary file in the SAME directory, then
    # commit atomically with os.replace.
    #
    # The destination is therefore never visible in a partial
    # state, and a failure never leaves a truncated file.
    # -----------------------------------------------------

    temp_path = os.path.join(
        os.path.dirname(target_file_path),
        f".part-{uuid.uuid4().hex}-{filename}",
    )

    limit = MAX_UPLOAD_BYTES

    written = 0

    committed = False

    try:

        with open(temp_path, "wb") as buffer:

            while True:

                chunk = file.file.read(UPLOAD_CHUNK_BYTES)

                if not chunk:

                    break

                written += len(chunk)

                if written > limit:

                    raise HTTPException(
                        status_code=413,
                        detail=(
                            "File is too large. The maximum upload size is "
                            f"{limit // (1024 * 1024)} MB."
                        ),
                    )

                buffer.write(chunk)

        # -------------------------------------------------
        # Free-space check before committing.
        #
        # If the disk cannot hold the file, fail without
        # touching the destination.
        # -------------------------------------------------

        free_bytes = shutil.disk_usage(os.path.dirname(target_file_path)).free

        if free_bytes < written:

            logger.error(
                "Insufficient disk space for upload: need %s, free %s",
                written,
                free_bytes,
            )

            raise HTTPException(
                status_code=507,
                detail="Not enough free space on the laptop for this file.",
            )

        os.replace(temp_path, target_file_path)

        committed = True

    except HTTPException:

        raise

    except OSError as e:

        logger.error("Upload failed for '%s': %s", target_file_path, e)

        if getattr(e, "errno", None) == 28:

            raise HTTPException(
                status_code=507,
                detail="Not enough free space on the laptop for this file.",
            )

        raise HTTPException(
            status_code=500,
            detail="Upload failed. Please try again.",
        )

    except Exception as e:

        logger.error("Upload failed for '%s': %s", target_file_path, e)

        raise HTTPException(
            status_code=500,
            detail="Upload failed. Please try again.",
        )

    finally:

        # -------------------------------------------------
        # Never leave the temporary file behind.
        # -------------------------------------------------

        if not committed and os.path.exists(temp_path):

            try:
                os.remove(temp_path)

            except OSError as cleanup_error:

                logger.error(
                    "Could not remove temporary upload '%s': %s",
                    temp_path,
                    cleanup_error,
                )

    # -----------------------------------------------------
    # Consume quota ONLY after the file is durably in place.
    #
    # A failed or abandoned upload therefore costs the user
    # nothing.
    # -----------------------------------------------------

    #
    # S6. The file is saved at this point, so the reply is
    # always success. Two edge cases (owner decision, 30 Sep):
    #
    #   429  - the limit was reached by another transfer in the
    #          seconds since the pre-check. Keep the file, tell
    #          the user the limit is now reached.
    #   else - counting could not be recorded (backend down,
    #          token refresh failed, plan changed). Keep the
    #          file, report success, log it as NOT COUNTED.
    # -----------------------------------------------------

    message = "File uploaded successfully."
    limit_reached = False
    usage_recorded = True

    try:
        consume_online_usage("upload")

    except HTTPException as e:

        usage_recorded = False

        if e.status_code == 429:

            limit_reached = True
            message = "File uploaded. You've now reached today's upload limit."

            logger.warning(
                "UPLOAD NOT COUNTED (limit reached after pre-check): %s",
                target_file_path,
            )

        else:

            logger.warning(
                "UPLOAD NOT COUNTED (usage could not be recorded, " "HTTP %s: %s): %s",
                e.status_code,
                e.detail,
                target_file_path,
            )

    logger.info("File uploaded: %s", target_file_path)

    return {
        "status": "success",
        "message": message,
        "path": target_file_path,
        "limit_reached": limit_reached,
        "usage_recorded": usage_recorded,
    }


# =========================================================
# Streaming E2E File Transfer (STREAMING_E2E_DESIGN.md §2)
# =========================================================
#
# Versioned twins of upload / download / preview that carry file bytes as
# chunked AEAD frames instead of whole bodies. The v1 tunnel layer encrypts
# an entire JSON message, which is right for the control endpoints and wrong
# here: GCM needs the whole plaintext at once, so a 2 GB upload would have to
# be buffered before the first byte could be sealed (the exhaustion path
# UploadSizeLimitMiddleware exists to close).
#
# The frame format, the AAD and the receiver rules live in stream_e2e.py;
# these routes only wire that to the HTTP surface:
#
#   * same dependency as their plaintext twins (require_subscription_access),
#     so no entitlement check is duplicated or dropped;
#   * the same allowed-folder, canonical-path, reserved-name and
#     no-overwrite checks as the plaintext upload, run BEFORE any plaintext
#     byte is written (the filename arrives in encrypted frame 0);
#   * the same running MAX_UPLOAD_BYTES counter, because a framed body has no
#     trustworthy Content-Length;
#   * fail closed (503) when the session key is absent, exactly as the v1
#     layer does.
#
# These paths are deliberately NOT in _TUNNEL_E2E_PREFIXES: their bodies are
# frames, not JSON, so the whole-body v1 layer must never touch them. They
# are not in _TUNNEL_E2E_REQUIRED either, until the phone build that sends
# frames has rolled out.

_STREAM_E2E_MEDIA_TYPE = "application/x-jcloud-e2e-stream"


def _stream_e2e_session_key() -> bytes:
    """
    32-byte stream-E2E key, or 503.

    Fail closed. A missing key is the one state in which a frame body would
    otherwise be answered as if it were malformed plaintext, so 503 is what
    the v1 layer already returns and is what these routes return too. A
    caller never receives a shorter or partial key.
    """

    with _tunnel_e2e_lock:
        key = _tunnel_e2e_key

    if key is None or len(key) != 32:
        raise HTTPException(
            status_code=503,
            detail="End-to-end encryption is not available for this session.",
        )

    return key


def _stream_e2e_upload_target(
    metadata: dict, target_directory: str, db: Session
) -> str:
    """
    Validate the metadata filename and return the canonical target path.

    The filename stays encrypted in the transfer (it is as sensitive as the
    file listing) and can only be read once frame 0 has verified, so the
    checks the plaintext upload runs before reading the body run here
    instead -- before a single plaintext byte is written.
    """

    filename = metadata.get("filename")
    if isinstance(filename, str):
        filename = os.path.basename(filename)

    if not filename or filename in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid file name.")

    if _is_reserved_windows_name(filename):
        logger.warning("Rejected reserved/invalid streaming upload name: %r", filename)
        raise HTTPException(
            status_code=400,
            detail="That file name is not allowed.",
        )

    target_file_path = _canonical_path(os.path.join(target_directory, filename))

    if not is_path_allowed(target_file_path, db):
        logger.warning(
            "Blocked streaming upload attempt outside allowed folders: %s",
            target_file_path,
        )
        raise HTTPException(
            status_code=403,
            detail=("Access denied: File path is " "outside allowed folders."),
        )

    if os.path.exists(target_file_path):
        logger.warning(
            "Refused streaming upload that would overwrite an existing item: %s",
            target_file_path,
        )
        raise HTTPException(
            status_code=409,
            detail="An item with that name already exists.",
        )

    return target_file_path


@app.post(stream_e2e.UPLOAD_PATH)
async def upload_file_e2e(
    request: Request,
    destination_directory: Optional[str] = Query(None),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    key = _stream_e2e_session_key()

    reader = stream_e2e.FrameReader(
        key,
        direction=stream_e2e.DIRECTION_UPLOAD,
        path=stream_e2e.UPLOAD_PATH,
    )

    # ------------------------------------------------ destination
    target_directory = destination_directory or get_default_allowed_path(db)

    if not is_path_allowed(target_directory, db):
        logger.warning(
            "Blocked streaming upload attempt outside allowed folders: %s",
            target_directory,
        )
        raise HTTPException(
            status_code=403,
            detail=("Access denied: Target directory " "is not allowed."),
        )

    if not os.path.exists(target_directory) or not os.path.isdir(target_directory):
        raise HTTPException(
            status_code=400,
            detail=("Invalid destination " "directory path."),
        )

    limit = MAX_UPLOAD_BYTES

    # S6: check the daily allowance BEFORE saving anything, mirroring the
    # plaintext upload. Nothing has been written at this point.
    check_online_usage_allowance("upload")

    target_file_path = None
    temp_path = None
    buffer = None
    committed = False
    written = 0
    validated = False

    try:

        async for piece in request.stream():

            blocks = reader.feed(piece)

            if not validated:
                # Frame 0 is the metadata frame. Data that arrives before it
                # is a body that never carried a name to validate against.
                if reader.metadata is None:
                    if blocks:
                        raise HTTPException(
                            status_code=400,
                            detail="The encrypted upload did not verify.",
                        )
                    continue

                metadata = reader.metadata

                if metadata["size"] > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            "File is too large. The maximum upload size is "
                            f"{limit // (1024 * 1024)} MB."
                        ),
                    )

                target_file_path = _stream_e2e_upload_target(
                    metadata, target_directory, db
                )

                temp_path = os.path.join(
                    os.path.dirname(target_file_path),
                    f".part-{uuid.uuid4().hex}-{os.path.basename(target_file_path)}",
                )
                buffer = open(temp_path, "wb")
                validated = True

            for block in blocks:
                written += len(block)
                if written > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            "File is too large. The maximum upload size is "
                            f"{limit // (1024 * 1024)} MB."
                        ),
                    )
                buffer.write(block)

        # Raises when the final frame never arrived, so a truncated upload is
        # refused here rather than committed.
        reader.close()

        if not validated or buffer is None:
            raise HTTPException(
                status_code=400,
                detail="The encrypted upload did not verify.",
            )

        if buffer is not None:
            buffer.close()
            buffer = None

        free_bytes = shutil.disk_usage(os.path.dirname(target_file_path)).free

        if free_bytes < written:
            logger.error(
                "Insufficient disk space for streaming upload: need %s, free %s",
                written,
                free_bytes,
            )
            raise HTTPException(
                status_code=507,
                detail="Not enough free space on the laptop for this file.",
            )

        os.replace(temp_path, target_file_path)
        committed = True

    except stream_e2e.FramingError as exc:
        logger.warning("Refused a malformed streaming E2E upload: %s", exc)
        raise HTTPException(
            status_code=400,
            detail="The encrypted upload did not verify.",
        )

    except HTTPException:
        raise

    except Exception as exc:
        logger.error("Streaming E2E upload failed for '%s': %s", target_file_path, exc)
        raise HTTPException(
            status_code=500,
            detail="Upload failed. Please try again.",
        )

    finally:
        # Never leave the partial file behind on any failure path.
        if buffer is not None:
            try:
                buffer.close()
            except OSError:
                pass
        if not committed and temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError as cleanup_error:
                logger.error(
                    "Could not remove temporary upload '%s': %s",
                    temp_path,
                    cleanup_error,
                )

    # -----------------------------------------------------
    # Consume quota ONLY after the file is durably in place.
    # Same lenient behaviour as the plaintext upload: a failure
    # here keeps the file and reports it as NOT COUNTED.
    # -----------------------------------------------------

    message = "File uploaded successfully."
    limit_reached = False
    usage_recorded = True

    try:
        consume_online_usage("upload")

    except HTTPException as e:
        usage_recorded = False
        if e.status_code == 429:
            limit_reached = True
            message = "File uploaded. You've now reached today's upload limit."
            logger.warning(
                "UPLOAD NOT COUNTED (limit reached after pre-check): %s",
                target_file_path,
            )
        else:
            logger.warning(
                "UPLOAD NOT COUNTED (usage could not be recorded, HTTP %s: %s): %s",
                e.status_code,
                e.detail,
                target_file_path,
            )

    logger.info("File uploaded (e2e): %s", target_file_path)

    return {
        "status": "success",
        "message": message,
        "path": target_file_path,
        "limit_reached": limit_reached,
        "usage_recorded": usage_recorded,
    }


@app.get(stream_e2e.DOWNLOAD_PATH)
def download_file_e2e(
    file_path: str = Query(...),
    start_chunk: int = Query(0, ge=0),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    key = _stream_e2e_session_key()

    if not is_path_allowed(file_path, db):
        logger.warning(
            "Blocked e2e download attempt outside allowed folders: %s", file_path
        )
        raise HTTPException(
            status_code=403,
            detail=("Access denied: File is " "outside allowed folders."),
        )

    file_path = _canonical_path(file_path)

    if not os.path.exists(file_path) or os.path.isdir(file_path):
        raise HTTPException(status_code=404, detail="File not found.")

    consume_online_usage("download")

    size = os.path.getsize(file_path)
    start = start_chunk * stream_e2e.CHUNK_BYTES

    if start > size:
        raise HTTPException(
            status_code=416,
            detail="Requested range not satisfiable.",
            headers={"Content-Range": f"bytes */{size}"},
        )

    logger.info("File downloaded (e2e): %s", file_path)

    def _frames():
        writer = stream_e2e.FrameWriter(
            key,
            direction=stream_e2e.DIRECTION_DOWNLOAD,
            path=stream_e2e.DOWNLOAD_PATH,
        )
        with open(file_path, "rb") as source:
            source.seek(start)
            while True:
                chunk = source.read(stream_e2e.CHUNK_BYTES)
                if not chunk:
                    break
                yield writer.data_bytes(chunk)
        # Always sent, so the receiver can prove the transfer was not cut short.
        yield writer.finish_bytes()

    return StreamingResponse(
        _frames(),
        media_type=_STREAM_E2E_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-store"},
    )


@app.api_route(stream_e2e.PREVIEW_PATH, methods=["GET", "HEAD"])
def preview_file_e2e(
    request: Request,
    file_path: str = Query(...),
    start_chunk: Optional[int] = Query(None, ge=0),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    key = _stream_e2e_session_key()

    if not is_path_allowed(file_path, db):
        logger.warning(
            "Blocked e2e preview attempt outside allowed folders: %s", file_path
        )
        raise HTTPException(
            status_code=403,
            detail=("Access denied: File is " "outside allowed folders."),
        )

    file_path = _canonical_path(file_path)

    if not os.path.exists(file_path) or os.path.isdir(file_path):
        raise HTTPException(status_code=404, detail="File not found.")

    kind, media_type = _preview_kind(file_path)

    if kind is None:
        raise HTTPException(
            status_code=415,
            detail="No preview for this file type. Download it instead.",
        )

    if kind == "video":
        subscription = get_online_subscription_status()
        if subscription["plan"] != "PREMIUM" or subscription["status"] != "active":
            raise HTTPException(
                status_code=402,
                detail="Video preview is part of Premium.",
            )

    size = os.path.getsize(file_path)

    # ------------------------------------------------ range
    # ?start_chunk=N is the canonical form (video seeking is chunk-aligned).
    # A standard Range header is accepted too, mapped down to its chunk and
    # sliced, matching design §2.5: exact for chunk-aligned reads, and off by
    # at most one chunk otherwise. Type sniffing happens on the decrypted head
    # bytes on the client, never on this ciphertext.
    if start_chunk is not None:
        start = start_chunk * stream_e2e.CHUNK_BYTES
        end = size - 1
    else:
        byte_range = _parse_byte_range(request.headers.get("range"), size)
        if byte_range is None:
            start, end = 0, size - 1
        else:
            start, end = byte_range

    if start > size:
        raise HTTPException(
            status_code=416,
            detail="Requested range not satisfiable.",
            headers={"Content-Range": f"bytes */{size}"},
        )

    # No Content-Disposition / media type for the plaintext file: the response
    # is frames, and the client derives the name and type from the path it
    # asked for and the decrypted head bytes.
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }

    length = max(end - start + 1, 0)

    status_code = 206 if (start > 0 or end < size - 1) else 200

    # No Content-Length: the body is frames, whose size is not the plaintext
    # length, and a wrong Content-Length truncates the stream. Content-Range
    # describes the *plaintext* range the frames carry, which is what the
    # client seeks on.
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    if request.method == "HEAD":
        return Response(
            status_code=status_code,
            headers=headers,
            media_type=_STREAM_E2E_MEDIA_TYPE,
        )

    if start == 0:
        logger.info("File preview (e2e): %s (%s)", file_path, kind)

    def _frames():
        writer = stream_e2e.FrameWriter(
            key,
            direction=stream_e2e.DIRECTION_DOWNLOAD,
            path=stream_e2e.PREVIEW_PATH,
        )
        skip = start % stream_e2e.CHUNK_BYTES
        remaining = length
        first = True

        with open(file_path, "rb") as source:
            source.seek(start - skip)
            while remaining > 0:
                want = min(
                    stream_e2e.CHUNK_BYTES,
                    remaining + (skip if first else 0),
                )
                chunk = source.read(want)
                if not chunk:
                    break
                if first:
                    chunk = chunk[skip : skip + remaining]
                    first = False
                if not chunk:
                    break
                yield writer.data_bytes(chunk)
                remaining -= len(chunk)

        yield writer.finish_bytes()

    return StreamingResponse(
        _frames(),
        status_code=status_code,
        media_type=_STREAM_E2E_MEDIA_TYPE,
        headers=headers,
    )


# =========================================================
# Rename File
# =========================================================


@app.post("/api/v1/files/rename")
def rename_file(
    req: RenameRequest,
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Check old path
    # -----------------------------------------------------

    if not is_path_allowed(req.old_path, db):

        raise HTTPException(
            status_code=403,
            detail=("Access denied: path is " "outside allowed folders."),
        )

    # -----------------------------------------------------
    # Canonicalise the source before touching it.
    # -----------------------------------------------------

    old_path = _canonical_path(req.old_path)

    if not os.path.exists(old_path):

        raise HTTPException(status_code=404, detail="Item not found.")

    # -----------------------------------------------------
    # Validate new name
    # -----------------------------------------------------

    if (
        os.sep in req.new_name
        or (os.altsep and os.altsep in req.new_name)
        or req.new_name in ("..", ".")
    ):

        raise HTTPException(status_code=400, detail="Invalid new name.")

    # -----------------------------------------------------
    # Build destination
    # -----------------------------------------------------

    parent_dir = os.path.dirname(old_path)

    new_path = os.path.join(parent_dir, req.new_name)

    # -----------------------------------------------------
    # SECURITY:
    # Check final rename destination.
    # -----------------------------------------------------

    if not is_path_allowed(new_path, db):

        raise HTTPException(
            status_code=403,
            detail=("Access denied: destination " "is outside allowed folders."),
        )

    # -----------------------------------------------------
    # Canonicalise the destination too: it passed
    # is_path_allowed() on the joined value, so the rename
    # must act on that resolved value.
    # -----------------------------------------------------

    new_path = _canonical_path(new_path)

    # -----------------------------------------------------
    # Prevent overwrite
    # -----------------------------------------------------

    if os.path.exists(new_path):

        raise HTTPException(
            status_code=409, detail=("An item with that name " "already exists.")
        )

    # -----------------------------------------------------
    # Rename  (canonical source and destination)
    # -----------------------------------------------------

    try:

        os.rename(old_path, new_path)

    except OSError as e:

        logger.error("Rename failed '%s' -> '%s': %s", old_path, new_path, e)

        raise HTTPException(
            status_code=500,
            detail="Rename failed. Please try again.",
        )

    logger.info("Renamed '%s' -> '%s'", old_path, new_path)

    return {"status": "success", "new_path": new_path}


# =========================================================
# Delete File/Folder
# =========================================================


@app.delete("/api/v1/files/delete")
def delete_file(
    req: DeleteRequest,
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Security check
    # -----------------------------------------------------

    if not is_path_allowed(req.target_path, db):

        raise HTTPException(
            status_code=403,
            detail=("Access denied: path is " "outside allowed folders."),
        )

    # -----------------------------------------------------
    # Check target exists
    # -----------------------------------------------------

    # -----------------------------------------------------
    # Canonicalise once, and use this value everywhere below.
    # -----------------------------------------------------

    target_path = _canonical_path(req.target_path)

    if not os.path.exists(target_path):

        raise HTTPException(status_code=404, detail="Item not found.")

    # -----------------------------------------------------
    # Get allowed folders
    # -----------------------------------------------------

    allowed_folders = (
        db.query(AllowedFolderModel).filter(AllowedFolderModel.is_active == True).all()
    )

    # -----------------------------------------------------
    # SECURITY:
    # Compare canonical paths so a symlink
    # or junction cannot bypass root protection.
    # -----------------------------------------------------

    if any(_canonical_path(f.absolute_path) == target_path for f in allowed_folders):

        raise HTTPException(
            status_code=400, detail=("Cannot delete a root " "allowed folder.")
        )

    # -----------------------------------------------------
    # Delete
    # -----------------------------------------------------

    try:

        if os.path.isdir(target_path):

            shutil.rmtree(target_path)

        else:

            os.remove(target_path)

    except OSError as e:

        logger.error("Delete failed for '%s': %s", target_path, e)

        raise HTTPException(
            status_code=500,
            detail="Delete failed. Please try again.",
        )

    logger.info("Deleted: %s", target_path)

    return {"status": "success", "message": (f"Deleted '{target_path}'.")}


# =========================================================
# Create Folder
# =========================================================


@app.post("/api/v1/files/create-folder")
def create_folder(
    req: CreateFolderRequest,
    current_user: UserModel = Depends(require_premium_access),
    db: Session = Depends(get_db),
):

    parent_directory = req.parent_directory or get_default_allowed_path(db)

    # -----------------------------------------------------
    # Check parent directory
    # -----------------------------------------------------

    if not is_path_allowed(parent_directory, db):

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: parent " "directory is outside " "allowed folders."
            ),
        )

    # -----------------------------------------------------
    # Validate parent exists
    # -----------------------------------------------------

    if not os.path.exists(parent_directory) or not os.path.isdir(parent_directory):

        raise HTTPException(status_code=400, detail="Invalid parent directory.")

    # -----------------------------------------------------
    # Validate folder name
    # -----------------------------------------------------

    if (
        os.sep in req.folder_name
        or (os.altsep and os.altsep in req.folder_name)
        or req.folder_name in ("..", ".")
    ):

        raise HTTPException(status_code=400, detail="Invalid folder name.")

    # -----------------------------------------------------
    # Build final folder path
    # -----------------------------------------------------

    new_folder_path = os.path.join(parent_directory, req.folder_name)

    # -----------------------------------------------------
    # SECURITY:
    # Verify final destination is still
    # inside an allowed folder.
    # -----------------------------------------------------

    if not is_path_allowed(new_folder_path, db):

        raise HTTPException(
            status_code=403,
            detail=("Access denied: destination " "is outside allowed folders."),
        )

    # -----------------------------------------------------
    # Canonicalise the destination: it passed
    # is_path_allowed() on the joined value, so creation
    # must act on that resolved path.
    # -----------------------------------------------------

    new_folder_path = _canonical_path(new_folder_path)

    # -----------------------------------------------------
    # Prevent duplicate
    # -----------------------------------------------------

    if os.path.exists(new_folder_path):

        raise HTTPException(
            status_code=409,
            detail=("A file or folder with that " "name already exists."),
        )

    # -----------------------------------------------------
    # Create folder
    # -----------------------------------------------------

    try:

        os.makedirs(new_folder_path)

    except OSError as e:

        logger.error("Create folder failed for '%s': %s", new_folder_path, e)

        raise HTTPException(
            status_code=500,
            detail="Could not create the folder. Please try again.",
        )

    logger.info("Folder created: %s", new_folder_path)

    return {"status": "success", "path": new_folder_path}


# =========================================================
# Copy Files/Folders
# =========================================================


def _resolve_conflict(dest_path: str, resolution: str) -> str:
    """Resolve filename conflicts based on the chosen strategy."""
    if resolution == "replace":
        return dest_path
    
    if resolution == "skip":
        return None  # Caller should skip this file
    
    # Default: rename with (1), (2), etc.
    base_name = os.path.basename(dest_path)
    parent = os.path.dirname(dest_path)
    name, ext = os.path.splitext(base_name)
    counter = 1
    
    while True:
        new_name = f"{name} ({counter}){ext}"
        new_path = os.path.join(parent, new_name)
        if not os.path.exists(new_path):
            return new_path
        counter += 1


def _copy_item(src: str, dst: str, conflict_resolution: str) -> dict:
    """Copy a single file or folder. Returns result dict."""
    try:
        # Handle conflicts
        if os.path.exists(dst):
            resolved = _resolve_conflict(dst, conflict_resolution)
            if resolved is None:
                return {"source": src, "status": "skipped", "message": "File exists, skipped"}
            dst = resolved
        
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            # Copy file in chunks to avoid loading large files into memory
            with open(src, 'rb') as fsrc:
                with open(dst, 'wb') as fdst:
                    shutil.copyfileobj(fsrc, fdst, length=1024*1024)  # 1MB chunks
        
        return {"source": src, "destination": dst, "status": "success"}
    except OSError as e:
        logger.error("Copy failed '%s' -> '%s': %s", src, dst, e)
        return {"source": src, "status": "error", "message": str(e)}


def _move_item(src: str, dst: str, conflict_resolution: str) -> dict:
    """Move a single file or folder. Returns result dict."""
    try:
        # Handle conflicts
        if os.path.exists(dst):
            resolved = _resolve_conflict(dst, conflict_resolution)
            if resolved is None:
                return {"source": src, "status": "skipped", "message": "File exists, skipped"}
            dst = resolved
        
        # Use shutil.move which handles cross-device moves
        shutil.move(src, dst)
        
        return {"source": src, "destination": dst, "status": "success"}
    except OSError as e:
        logger.error("Move failed '%s' -> '%s': %s", src, dst, e)
        return {"source": src, "status": "error", "message": str(e)}


@app.post("/api/v1/files/copy")
def copy_files(
    req: CopyRequest,
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Validate destination directory
    # -----------------------------------------------------

    if not is_path_allowed(req.destination_directory, db):

        raise HTTPException(
            status_code=403,
            detail=("Access denied: destination " "is outside allowed folders."),
        )

    dest_dir = _canonical_path(req.destination_directory)

    if not os.path.exists(dest_dir) or not os.path.isdir(dest_dir):

        raise HTTPException(status_code=400, detail="Invalid destination directory.")

    # -----------------------------------------------------
    # Validate conflict resolution
    # -----------------------------------------------------

    valid_resolutions = ["rename", "replace", "skip"]
    conflict_resolution = req.conflict_resolution or "rename"
    if conflict_resolution not in valid_resolutions:
        conflict_resolution = "rename"

    # -----------------------------------------------------
    # Process each source path
    # -----------------------------------------------------

    results = []
    for source_path in req.source_paths:
        # Security check
        if not is_path_allowed(source_path, db):
            results.append({
                "source": source_path,
                "status": "error",
                "message": "Access denied: source is outside allowed folders."
            })
            continue
        
        source_path = _canonical_path(source_path)
        
        if not os.path.exists(source_path):
            results.append({
                "source": source_path,
                "status": "error",
                "message": "Source not found."
            })
            continue
        
        # Prevent copying a folder into itself or its subdirectory
        if os.path.isdir(source_path):
            src_canonical = _canonical_path(source_path)
            dst_canonical = _canonical_path(dest_dir)
            # Check if destination is inside source
            try:
                common = os.path.commonpath([src_canonical, dst_canonical])
                if common == src_canonical:
                    results.append({
                        "source": source_path,
                        "status": "error",
                        "message": "Cannot copy a folder into itself."
                    })
                    continue
            except ValueError:
                pass  # Different drives on Windows
        
        # Build destination path
        dest_path = os.path.join(dest_dir, os.path.basename(source_path))
        
        result = _copy_item(source_path, dest_path, conflict_resolution)
        results.append(result)

    # Count successes and failures
    success_count = sum(1 for r in results if r["status"] == "success")
    error_count = sum(1 for r in results if r["status"] == "error")
    skipped_count = sum(1 for r in results if r["status"] == "skipped")

    logger.info("Copy operation: %d success, %d errors, %d skipped", success_count, error_count, skipped_count)

    return {
        "status": "completed",
        "results": results,
        "summary": {
            "success": success_count,
            "errors": error_count,
            "skipped": skipped_count,
        }
    }


@app.post("/api/v1/files/move")
def move_files(
    req: MoveRequest,
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Validate destination directory
    # -----------------------------------------------------

    if not is_path_allowed(req.destination_directory, db):

        raise HTTPException(
            status_code=403,
            detail=("Access denied: destination " "is outside allowed folders."),
        )

    dest_dir = _canonical_path(req.destination_directory)

    if not os.path.exists(dest_dir) or not os.path.isdir(dest_dir):

        raise HTTPException(status_code=400, detail="Invalid destination directory.")

    # -----------------------------------------------------
    # Validate conflict resolution
    # -----------------------------------------------------

    valid_resolutions = ["rename", "replace", "skip"]
    conflict_resolution = req.conflict_resolution or "rename"
    if conflict_resolution not in valid_resolutions:
        conflict_resolution = "rename"

    # -----------------------------------------------------
    # Process each source path
    # -----------------------------------------------------

    results = []
    for source_path in req.source_paths:
        # Security check
        if not is_path_allowed(source_path, db):
            results.append({
                "source": source_path,
                "status": "error",
                "message": "Access denied: source is outside allowed folders."
            })
            continue
        
        source_path = _canonical_path(source_path)
        
        if not os.path.exists(source_path):
            results.append({
                "source": source_path,
                "status": "error",
                "message": "Source not found."
            })
            continue
        
        # Prevent moving a folder into itself or its subdirectory
        if os.path.isdir(source_path):
            src_canonical = _canonical_path(source_path)
            dst_canonical = _canonical_path(dest_dir)
            # Check if destination is inside source
            try:
                common = os.path.commonpath([src_canonical, dst_canonical])
                if common == src_canonical:
                    results.append({
                        "source": source_path,
                        "status": "error",
                        "message": "Cannot move a folder into itself."
                    })
                    continue
            except ValueError:
                pass  # Different drives on Windows
        
        # Build destination path
        dest_path = os.path.join(dest_dir, os.path.basename(source_path))
        
        result = _move_item(source_path, dest_path, conflict_resolution)
        results.append(result)

    # Count successes and failures
    success_count = sum(1 for r in results if r["status"] == "success")
    error_count = sum(1 for r in results if r["status"] == "error")
    skipped_count = sum(1 for r in results if r["status"] == "skipped")

    logger.info("Move operation: %d success, %d errors, %d skipped", success_count, error_count, skipped_count)

    return {
        "status": "completed",
        "results": results,
        "summary": {
            "success": success_count,
            "errors": error_count,
            "skipped": skipped_count,
        }
    }


# =========================================================
# F10: Save a laptop file to the user's own cloud (phase 1a)
# =========================================================
#
# The phone signs in to Google Drive / OneDrive and opens a one-file
# upload session. It gives the laptop only that session address
# ("session_url"). The laptop streams the file straight to it, with no
# cloud token. See audit section 35.
#
# Rules (owner decisions, 4 Oct):
#   - Premium only: Basic gets 402 export_premium_required.
#   - POST /exports must arrive through the HTTPS tunnel, because the
#     session address works like a password for that one file.
#   - Counts as one download, charged only when the cloud confirms.
#   - Same file checks as downloads (is_path_allowed + _canonical_path).
#
# Session addresses are never logged, and are saved to disk only with
# the S10 protection. If protection fails, the job is kept in memory
# for this run only.
#
# Nothing above this section is changed by it, except the health
# reply, which gains "features": ["exports"].

EXPORT_PROVIDERS = ("google_drive", "onedrive")

EXPORT_GOOGLE_HOST = "www.googleapis.com"
EXPORT_GOOGLE_PATH_PREFIX = "/upload/drive/"

EXPORT_MICROSOFT_EXACT_HOSTS = {"graph.microsoft.com"}
EXPORT_MICROSOFT_HOST_SUFFIXES = (
    ".1drv.com",
    ".sharepoint.com",
    ".microsoftpersonalcontent.com",
)

# Piece sizes. Each is a multiple of 320 KiB (OneDrive) and of
# 256 KiB (Google). The engine starts at 10 MiB and steps down after
# a timeout, because phase 0 showed 0.05-0.13 MiB/s on this link.
EXPORT_CHUNK_SIZES = (
    10 * 1024 * 1024,
    5 * 1024 * 1024,
    5 * 512 * 1024,  # 2.5 MiB
)

# (connect, read/write) seconds. The second value is per socket
# operation, not for the whole piece.
EXPORT_TIMEOUT = (20, 180)
EXPORT_STATUS_TIMEOUT = (20, 60)

EXPORT_BACKOFF_SECONDS = (2, 4, 8, 16, 32)
EXPORT_MAX_RETRY_AFTER = 120
EXPORT_MAX_PARALLEL = 2
EXPORT_MAX_PENDING_PER_USER = 20
EXPORT_LIST_LIMIT = 50

EXPORT_ACTIVE_STATES = ("queued", "running")

EXPORT_SESSION_DIR = os.path.join(APP_DIR, "export_sessions")


class ExportJobModel(Base):
    __tablename__ = "export_jobs"

    id = Column(String, primary_key=True, index=True)

    user_id = Column(Integer, ForeignKey("users.id"), index=True)

    provider = Column(String, nullable=False)

    file_path = Column(String, nullable=False)

    file_name = Column(String, nullable=False)

    total_bytes = Column(Integer, nullable=False)

    file_mtime = Column(String, nullable=False)

    sent_bytes = Column(Integer, default=0)

    status = Column(String, default="queued", index=True)

    error_code = Column(String, nullable=True)

    message = Column(String, nullable=True)

    cloud_file_id = Column(String, nullable=True)

    session_saved = Column(Boolean, default=False)

    created_at = Column(DateTime, default=_utcnow)

    updated_at = Column(DateTime, default=_utcnow)


# Additive: creates only the new table, leaves every other table as it is.
ExportJobModel.__table__.create(bind=engine, checkfirst=True)


class ExportRequest(BaseModel):
    path: str
    provider: str
    session_url: str
    total_bytes: int
    file_name: Optional[str] = None


class ExportFailure(Exception):
    """Ends a job as failed with a stable code and a user message."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ExportCancelled(Exception):
    """The user cancelled the job."""


class _ExportTransient(Exception):
    """A network error, 5xx, 408 or 429: back off, then resume."""

    def __init__(self, reason: str, retry_after=None, timed_out: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after
        self.timed_out = timed_out


_export_lock = threading.Lock()
_export_slots = threading.Semaphore(EXPORT_MAX_PARALLEL)

# job id -> {"url", "cancel": Event, "inflight": int}
# The session address lives here for the life of the job.
_export_runtime: dict = {}


def _export_redact(url) -> str:
    """Only scheme and host. The rest of the address is the secret."""
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(str(url))
        return f"{parts.scheme}://{parts.hostname}/..."
    except Exception:
        return "<redacted>"


def _export_validate_destination(provider: str, session_url: str) -> None:
    """Allowlist: stops the laptop being used to send files anywhere else."""
    from urllib.parse import urlsplit

    def refuse():
        raise CodedHTTPException(
            status_code=400,
            code="export_bad_destination",
            detail="This cloud upload address isn't allowed.",
        )

    if not isinstance(session_url, str) or len(session_url) > 8192:
        refuse()

    try:
        parts = urlsplit(session_url)
        port = parts.port
    except ValueError:
        refuse()

    host = (parts.hostname or "").lower().rstrip(".")

    if (
        parts.scheme != "https"
        or not host
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
        or any(c in session_url for c in ("\r", "\n", " ", "\\"))
    ):
        refuse()

    if provider == "google_drive":
        if host != EXPORT_GOOGLE_HOST or not parts.path.startswith(
            EXPORT_GOOGLE_PATH_PREFIX
        ):
            refuse()
        if "upload_id=" not in (parts.query or ""):
            refuse()
        return

    if provider == "onedrive":
        if host in EXPORT_MICROSOFT_EXACT_HOSTS:
            return
        if any(host.endswith(suffix) for suffix in EXPORT_MICROSOFT_HOST_SUFFIXES):
            return
        refuse()

    refuse()


def _export_session_file(job_id: str) -> str:
    return os.path.join(EXPORT_SESSION_DIR, f"{job_id}.session")


def _export_save_session(job_id: str, session_url: str) -> bool:
    """Save the address with S10 protection. False: memory only."""
    try:
        os.makedirs(EXPORT_SESSION_DIR, exist_ok=True)
        return _store_protected(_export_session_file(job_id), session_url)
    except Exception as e:
        logger.warning(
            "Export %s: session address not saved (%s)", job_id, type(e).__name__
        )
        return False


def _export_load_session(job_id: str):
    path = _export_session_file(job_id)

    if not os.path.exists(path):
        return None

    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None

    if raw.startswith(DPAPI_MAGIC):
        return _dpapi_decrypt(raw[len(DPAPI_MAGIC) :])

    # Saved without DPAPI (owner-only file). Only trust it if it is
    # still owner-only.
    if _secret_protection() == "dpapi":
        return None

    try:
        if os.stat(path).st_mode & 0o077:
            return None
        return raw.decode("utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _export_forget_session(job_id: str) -> None:
    try:
        path = _export_session_file(job_id)
        if os.path.exists(path):
            os.remove(path)
    except OSError as e:
        logger.warning("Export %s: could not remove saved session (%s)", job_id, e)


def _export_file_mtime(path: str) -> str:
    return repr(os.stat(path).st_mtime_ns)


def _export_update(job_id: str, **fields) -> None:
    db = SessionLocal()
    try:
        job = db.query(ExportJobModel).filter(ExportJobModel.id == job_id).first()
        if job is None:
            return
        for key, value in fields.items():
            setattr(job, key, value)
        job.updated_at = _utcnow()
        db.commit()
    finally:
        db.close()


def _export_job_dict(job: ExportJobModel) -> dict:
    sent = job.sent_bytes or 0

    if job.status == "running":
        runtime = _export_runtime.get(job.id)
        if runtime:
            sent = min(job.total_bytes, sent + runtime.get("inflight", 0))

    return {
        "job_id": job.id,
        "provider": job.provider,
        "path": job.file_path,
        "file_name": job.file_name,
        "status": job.status,
        "sent_bytes": sent,
        "total_bytes": job.total_bytes,
        "error_code": job.error_code,
        "message": job.message,
        "cloud_file_id": job.cloud_file_id,
        "created_at": job.created_at.isoformat() + "Z" if job.created_at else None,
        "updated_at": job.updated_at.isoformat() + "Z" if job.updated_at else None,
    }


class _ExportPieceReader:
    """Reads one piece from disk in small blocks and counts what was sent,
    so the phone sees progress inside a slow piece."""

    BLOCK = 64 * 1024

    def __init__(self, f, length: int, runtime: dict, cancel_event):
        self._f = f
        self._left = length
        self._length = length
        self._runtime = runtime
        self._cancel = cancel_event

    def __len__(self):
        return self._length

    def read(self, size: int = -1) -> bytes:
        if self._cancel.is_set():
            raise ExportCancelled()
        if self._left <= 0:
            return b""
        if size is None or size < 0 or size > self.BLOCK:
            size = self.BLOCK
        data = self._f.read(min(size, self._left))
        if not data:
            raise ExportFailure(
                "export_file_changed",
                "The file changed on the laptop while it was being saved.",
            )
        self._left -= len(data)
        self._runtime["inflight"] = self._length - self._left
        return data

    def __iter__(self):
        while True:
            block = self.read(self.BLOCK)
            if not block:
                return
            yield block


def _export_retry_after(response):
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0, min(EXPORT_MAX_RETRY_AFTER, int(float(value))))
    except ValueError:
        return None


def _export_provider_reason(response) -> str:
    """Short provider reason for the user. Never includes the address."""
    try:
        data = response.json()
    except Exception:
        return f"HTTP {response.status_code}"

    error = data.get("error") if isinstance(data, dict) else None

    if isinstance(error, dict):
        message = error.get("message") or error.get("code")
        if message:
            return str(message)[:200]
    if isinstance(error, str):
        return error[:200]

    return f"HTTP {response.status_code}"


def _export_google_reasons(response) -> set:
    try:
        errors = response.json().get("error", {}).get("errors", [])
        return {str(e.get("reason")) for e in errors if isinstance(e, dict)}
    except Exception:
        return set()


def _export_classify_error(provider: str, response):
    """Raise the right exception for a non-success provider reply."""
    status = response.status_code

    if status in (408, 429) or status >= 500:
        if provider == "onedrive" and status == 507:
            raise ExportFailure("export_cloud_full", "Your OneDrive is full.")
        raise _ExportTransient(f"HTTP {status}", _export_retry_after(response))

    if status in (404, 410):
        raise ExportFailure(
            "export_session_expired",
            "The cloud upload expired. Start the save again.",
        )

    if provider == "google_drive" and status == 403:
        reasons = _export_google_reasons(response)
        if "storageQuotaExceeded" in reasons:
            raise ExportFailure("export_cloud_full", "Your Google Drive is full.")
        if reasons & {"rateLimitExceeded", "userRateLimitExceeded"}:
            raise _ExportTransient("rate limited", _export_retry_after(response))

    raise ExportFailure(
        "export_cloud_refused",
        f"The cloud refused the file: {_export_provider_reason(response)}",
    )


def _export_finish_reply(provider: str, response, total: int) -> str:
    """Check the final reply and return the cloud file id."""
    try:
        data = response.json()
    except Exception:
        data = {}

    if not isinstance(data, dict):
        data = {}

    size = data.get("size")

    if size is not None:
        try:
            if int(size) != total:
                raise ExportFailure(
                    "export_cloud_refused",
                    "The cloud saved a different size than the laptop sent.",
                )
        except (TypeError, ValueError):
            pass

    return str(data.get("id") or "")


def _export_query_offset(provider: str, url: str, total: int):
    """Ask the provider how many bytes it has.

    Returns (next_offset, finished_response_or_None).
    """
    try:
        if provider == "google_drive":
            response = requests.put(
                url,
                headers={"Content-Range": f"bytes */{total}", "Content-Length": "0"},
                data=b"",
                timeout=EXPORT_STATUS_TIMEOUT,
                allow_redirects=False,
            )
        else:
            response = requests.get(
                url, timeout=EXPORT_STATUS_TIMEOUT, allow_redirects=False
            )
    except requests.RequestException as e:
        raise _ExportTransient(type(e).__name__)

    if provider == "google_drive":
        if response.status_code in (200, 201):
            return total, response
        if response.status_code == 308:
            return _export_parse_google_range(response), None
        _export_classify_error(provider, response)

    if response.status_code in (200, 201):
        try:
            data = response.json()
        except Exception:
            data = {}
        ranges = data.get("nextExpectedRanges") if isinstance(data, dict) else None
        if ranges:
            return _export_parse_onedrive_ranges(ranges), None
        # No ranges left and the reply is an item: the file is complete.
        if isinstance(data, dict) and data.get("id"):
            return total, response
        return 0, None

    _export_classify_error(provider, response)


def _export_parse_google_range(response) -> int:
    value = response.headers.get("Range", "")
    match = re.match(r"^bytes=0-(\d+)$", value.strip())
    return int(match.group(1)) + 1 if match else 0


def _export_parse_onedrive_ranges(ranges) -> int:
    try:
        first = str(ranges[0])
        return int(first.split("-", 1)[0])
    except (IndexError, ValueError, TypeError):
        return 0


def _export_cancel_at_provider(provider: str, url: str) -> None:
    """Best effort: Drive answers 499, OneDrive 204."""
    try:
        requests.delete(url, timeout=EXPORT_STATUS_TIMEOUT, allow_redirects=False)
    except requests.RequestException as e:
        logger.info("Cloud session cancel not confirmed (%s)", type(e).__name__)


def _export_check_file(path: str, total: int, mtime: str) -> None:
    if not os.path.isfile(path):
        raise ExportFailure(
            "export_file_missing", "The file is no longer on the laptop."
        )
    if os.path.getsize(path) != total or _export_file_mtime(path) != mtime:
        raise ExportFailure(
            "export_file_changed",
            "The file changed on the laptop while it was being saved.",
        )


def _export_upload(job: dict, runtime: dict, resume: bool) -> str:
    """Send the file. Returns the cloud file id. Raises on failure."""
    provider = job["provider"]
    url = runtime["url"]
    path = job["file_path"]
    total = job["total_bytes"]
    cancel = runtime["cancel"]
    job_id = job["id"]

    chunk_index = 0
    attempt = 0
    offset = job.get("sent_bytes") or 0
    need_query = resume or offset > 0

    _export_check_file(path, total, job["file_mtime"])

    with open(path, "rb") as f:
        while True:
            if cancel.is_set():
                raise ExportCancelled()

            try:
                if need_query:
                    offset, done = _export_query_offset(provider, url, total)
                    need_query = False
                    _export_update(job_id, sent_bytes=offset)
                    if done is not None:
                        _export_check_file(path, total, job["file_mtime"])
                        return _export_finish_reply(provider, done, total)

                if offset >= total and total > 0:
                    # The provider has everything but hasn't answered with
                    # the file yet; ask again.
                    need_query = True
                    raise _ExportTransient("waiting for final reply")

                _export_check_file(path, total, job["file_mtime"])

                size = EXPORT_CHUNK_SIZES[chunk_index]
                length = min(size, total - offset)
                f.seek(offset)

                reader = _ExportPieceReader(f, length, runtime, cancel)
                headers = {
                    "Content-Length": str(length),
                    "Content-Range": (
                        f"bytes {offset}-{offset + length - 1}/{total}"
                        if length
                        else f"bytes */{total}"
                    ),
                }
                # No Authorization header, ever: the address is the
                # permission (phase 0, both providers).
                runtime["inflight"] = 0

                try:
                    response = requests.put(
                        url,
                        headers=headers,
                        data=reader,
                        timeout=EXPORT_TIMEOUT,
                        allow_redirects=False,
                    )
                except (requests.Timeout, socket.timeout) as e:
                    raise _ExportTransient(type(e).__name__, timed_out=True)
                except requests.RequestException as e:
                    inner = e
                    while inner is not None:
                        if isinstance(inner, ExportCancelled):
                            raise ExportCancelled()
                        if isinstance(inner, ExportFailure):
                            raise inner
                        inner = inner.__context__ or inner.__cause__
                    timed_out = "timed out" in str(e).lower()
                    raise _ExportTransient(type(e).__name__, timed_out=timed_out)
                finally:
                    runtime["inflight"] = 0

                status = response.status_code

                if status in (200, 201):
                    _export_update(job_id, sent_bytes=total)
                    _export_check_file(path, total, job["file_mtime"])
                    return _export_finish_reply(provider, response, total)

                if provider == "google_drive" and status == 308:
                    offset = _export_parse_google_range(response)
                elif provider == "onedrive" and status == 202:
                    try:
                        ranges = response.json().get("nextExpectedRanges")
                    except Exception:
                        ranges = None
                    offset = (
                        _export_parse_onedrive_ranges(ranges)
                        if ranges
                        else offset + length
                    )
                else:
                    _export_classify_error(provider, response)

                attempt = 0
                _export_update(job_id, sent_bytes=offset)

            except _ExportTransient as e:
                if attempt >= len(EXPORT_BACKOFF_SECONDS):
                    raise ExportFailure(
                        "export_network",
                        "The laptop lost its connection to the cloud. Try again.",
                    )

                if e.timed_out and chunk_index < len(EXPORT_CHUNK_SIZES) - 1:
                    chunk_index += 1
                    logger.info(
                        "Export %s: slow link, piece size now %d bytes",
                        job_id,
                        EXPORT_CHUNK_SIZES[chunk_index],
                    )

                wait = EXPORT_BACKOFF_SECONDS[attempt]
                if e.retry_after is not None:
                    wait = max(wait, e.retry_after)
                attempt += 1

                logger.info(
                    "Export %s: %s, retry %d in %ds (%s)",
                    job_id,
                    e.reason,
                    attempt,
                    wait,
                    _export_redact(url),
                )

                if cancel.wait(wait):
                    raise ExportCancelled()

                need_query = True


def _report_cloud_save_outcome(job_id: str, outcome: str) -> None:
    """B2c: tell the online backend that a cloud save ended, so the phone can
    get a generic push while the app is closed. Best-effort, in its own thread:
    it never changes the job, its status or the download count. Sends only the
    laptop id, job id and outcome - no file name, path, provider or URL."""

    def send():
        try:
            if not _online_user_token:
                return
            device_id = get_or_create_device_id()

            if not device_id:
                return

            url = f"{ONLINE_BACKEND_URL}/api/v1/notifications/b2/laptop-event"
            body = {
                "device_id": device_id,
                "job_id": job_id,
                "outcome": outcome,
            }

            def post():
                return requests.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {_online_user_token}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                    timeout=10,
                )

            response = post()
            if response.status_code == 401 and refresh_online_access_token():
                response = post()
            if response.status_code not in (200, 202):
                logger.info(
                    "Export %s: phone notice not queued (HTTP %s)",
                    job_id,
                    response.status_code,
                )
        except Exception as e:
            logger.info(
                "Export %s: phone notice not sent (%s)", job_id, type(e).__name__
            )

    try:
        threading.Thread(
            target=send, name=f"export-notice-{job_id[:8]}", daemon=True
        ).start()
    except Exception as e:
        logger.info(
            "Export %s: phone notice not started (%s)", job_id, type(e).__name__
        )


# B2d: laptop presence check-in. Every 60 seconds while signed in, the laptop
# tells the online backend it is up, so the phone can be told when it goes
# quiet for 15 minutes. Sends only the laptop id and "online"/"stopping".
# Best-effort, in its own thread: it never touches files, jobs or pairing.
PRESENCE_INTERVAL_SECONDS = 60
_presence_stop = threading.Event()


def _send_presence(state: str, timeout: float, allow_refresh: bool = True):
    if not _online_user_token:
        return None
    url = f"{ONLINE_BACKEND_URL}/api/v1/notifications/b2/laptop-presence"
    device_id = get_or_create_device_id()

    if not device_id:
        return None

    body = {"device_id": device_id, "state": state}

    def post():
        return requests.post(
            url,
            headers={
                "Authorization": f"Bearer {_online_user_token}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=timeout,
        )

    response = post()
    if response.status_code == 401 and allow_refresh and refresh_online_access_token():
        response = post()
    return response.status_code


def _check_revocation_events(timeout: float = 10) -> bool:
    """
    Check for account deletion or device revocation events.
    Returns True if a revocation was detected and handled.
    """
    if not _online_user_token:
        return False

    device_id = get_or_create_device_id()

    if not device_id:
        # Without a verified identity the backend would answer 404 and we
        # would treat that as revocation. Refuse to ask instead.
        return False

    url = f"{ONLINE_BACKEND_URL}/api/v1/devices/{device_id}/revocation-check"

    def get():
        return requests.get(
            url,
            headers={"Authorization": f"Bearer {_online_user_token}"},
            timeout=timeout,
        )

    response = get()
    if response.status_code == 401:
        if not _online_refresh_token:
            # Startup restores only the access token
            # (load_online_user_token), so a refresh token that is on
            # disk can be absent from memory when this check runs - the
            # exact state that revoked a valid pairing on 2026-12-11.
            # Load it before deciding the laptop holds no credential:
            # the difference is signing the user out and stranding the
            # relay client.
            load_online_refresh_token()

        if refresh_online_access_token():
            response = get()
        else:
            # S4-2: a 401 here means this laptop's access token is
            # dead. The refresh that would replace it was refused, so
            # the only remaining question is WHY - and only two of the
            # answers mean the laptop is no longer entitled.
            #
            # A 401/403 from the refresh endpoint is a refusal that can
            # never succeed: that laptop's grant is gone and waiting 5
            # more minutes to re-learn it only leaves it online
            # meanwhile. Holding no refresh token at all is a different
            # state and is NOT treated as a refusal - see the S6-1 note
            # below.
            #
            # Anything else - 429 lockout, or a transport failure with
            # the backend unreachable (_last_refresh_failure[0] == 0) -
            # is NOT revocation, so it is still left alone: the laptop
            # keeps its entitlement and retries on the next tick.
            # S6-1: `refresh_status is None` alone must NOT revoke. Two
            # different situations used to look identical here: "we never
            # presented a refresh token, so this can never succeed" and
            # "the refresh ran and the backend answered something that
            # was not a refusal" (a malformed 200 - sentinel (-1, 0)).
            # A backend contract failure, a 429 lockout or an unreachable
            # backend leaves the laptop paired and retries on the next
            # tick, which is what S4-2 intended.
            refresh_status = None
            if _last_refresh_failure is not None:
                refresh_status = _last_refresh_failure[0]

            if refresh_status in (401, 403):
                logger.warning(
                    "Revocation check: access token refused and the refresh "
                    "cannot succeed (status=%s) for device_id=%s",
                    refresh_status,
                    device_id,
                )
                _handle_revocation(
                    device_id,
                    kind="token_refresh_refused",
                    reason=(
                        "the online account refused to refresh this laptop's "
                        "access token"
                    ),
                )
                return True

            if refresh_status is None and not _online_refresh_token:
                # S6-1 is revised here (2026-12-11). The old rule read
                # "no refresh token" as "the grant is gone" and revoked.
                # Runtime evidence shows that state is not permanent and
                # not even reliably the laptop's real state: at 09:42:37
                # the startup check ran with the access token restored
                # but no refresh token, revoked, wiped both tokens,
                # disabled the device, deleted every phone session and
                # stopped the relay client; a concurrent path saved a
                # refresh token 10 ms later and the user had to pair by
                # code before the relay worked again.
                #
                # A laptop in this state is already inert - every backend
                # call needs a valid access token - so revoking it grants
                # nothing while destroying a pairing that is still valid.
                # Genuine refusals still revoke: an actual 401/403 from
                # the refresh endpoint, a 404 device-not-found and an
                # explicit revoked:true answer.
                logger.warning(
                    "Revocation check: no refresh token to present for "
                    "device_id=%s; not treating it as revocation.",
                    device_id,
                )
                return False

            logger.warning(
                "Unable to refresh online access token while checking "
                "revocation events (status=%s); not treating it as "
                "revocation.",
                refresh_status,
            )
            return False

    if response.status_code == 404:
        # Device not found - account deleted or device revoked
        logger.warning(
            "Revocation check: device not found (404) for device_id=%s",
            device_id,
        )
        _handle_revocation(
            device_id,
            kind="account_deleted",
            reason="the online account no longer has this device",
        )
        return True

    if response.status_code != 200:
        logger.warning(
            "Revocation check failed: %s - %s",
            response.status_code,
            response.text,
        )
        return False

    try:
        data = response.json()
        if data.get("revoked"):
            events = data.get("events", [])
            reason = ""
            kind = "device_revoked"
            for event in events:
                logger.warning(
                    "REVOCATION EVENT DETECTED: device_id=%s kind=%s reason=%s revoked_at=%s",
                    device_id,
                    event.get("kind"),
                    event.get("reason"),
                    event.get("revoked_at"),
                )
                # The first event is the one that ends the laptop right
                # now; keep its kind and reason for the tray toast.
                if not reason and event.get("reason"):
                    reason = event.get("reason")
                if event.get("kind"):
                    kind = event.get("kind")
            _handle_revocation(device_id, kind=kind, reason=reason)
            return True
    except Exception as e:
        logger.warning("Failed to parse revocation check response: %s", e)
        return False

    return False


def _revocation_tray_message(kind: str, reason: str) -> str:
    """One plain sentence for the tray: what happened, what the laptop did."""
    if kind == "account_deleted":
        message = (
            "This J-Cloud account was closed, so the laptop has been "
            "signed out and its remote connections dropped."
        )
    elif kind == "token_refresh_refused":
        message = (
            "The online account refused to refresh this laptop's access, "
            "so it has been signed out and its remote connections dropped."
        )
    else:
        message = (
            "This laptop was revoked, so it has been signed out and its "
            "remote connections dropped."
        )
    if reason:
        message = f"{message} Reason: {reason}"
    return message


def _handle_revocation(device_id: str, kind: str = "device_revoked", reason: str = "") -> None:
    """Handle detected revocation - invalidate local state."""
    # Clear cached/persisted device status so it can't be resurrected
    _clear_device_status(device_id)

    # Drop the cached/persisted subscription verdict as well.
    reset_subscription_cache()

    # Invalidate online tokens
    global _online_user_token, _online_refresh_token
    _online_user_token = None
    _online_refresh_token = None
    save_online_user_token("")
    save_online_refresh_token("")

    # Disable the local device in the database
    db = SessionLocal()
    try:
        device = db.query(DeviceModel).filter(DeviceModel.device_token == device_id).first()
        if device:
            device.is_active = False
            # Delete all local sessions for this device
            db.query(SessionModel).filter(
                SessionModel.device_id == device.id
            ).delete(synchronize_session=False)
            db.commit()
            logger.warning("Disabled local device and cleared sessions for device_id=%s", device_id)
    except Exception as e:
        logger.error("Failed to disable local device: %s", e)
        db.rollback()
    finally:
        db.close()

    # S4-1: the relay client polls for phone sessions on this laptop's
    # own grant. It must not outlive the grant, so stop it here: its
    # poll loop ends and every live relay socket is cancelled, whose
    # finally block closes the socket. Without this the phone's
    # already-paired session would keep bridging until the relay's own
    # entitlement re-check noticed - after more traffic had flowed.
    try:
        from relay_client import stop_relay_client

        stop_relay_client()
    except Exception as e:
        logger.warning("Could not stop the relay client on revocation: %s", e)

    # The user sees the WHY, not just that sync stopped.
    try:
        _notify_tray(_revocation_tray_message(kind, reason), "J-Cloud")
    except Exception as e:
        logger.warning("Could not show the revocation notification: %s", e)


def _presence_loop() -> None:
    last = None
    revocation_check_counter = 0
    while True:
        try:
            code = _send_presence("online", 10)
            now = (
                "skipped"
                if code is None
                else ("ok" if code in (200, 202) else f"HTTP {code}")
            )
        except Exception as e:
            now = type(e).__name__
        if now != last:
            # Logged only when the result changes, never every minute.
            logger.info("Laptop check-in: %s", now)
            last = now

        # Check for revocation events every 5 minutes (5 iterations of 60-second loop)
        revocation_check_counter += 1
        if revocation_check_counter >= 5:
            revocation_check_counter = 0
            if _check_revocation_events():
                logger.warning("Revocation detected during presence check-in, stopping presence loop")
                break

        if _presence_stop.wait(PRESENCE_INTERVAL_SECONDS):
            return


def _report_presence_stopping() -> None:
    """Normal quit: tell the backend so the phone gets no offline alert.
    Waits at most about 3 seconds and never blocks quitting on an error."""
    _presence_stop.set()
    try:
        _send_presence("stopping", 3, allow_refresh=False)
    except Exception:
        pass


@app.on_event("startup")
def startup_presence_heartbeat():
    # Check for revocation events on startup
    if _online_user_token:
        try:
            if _check_revocation_events():
                logger.warning("Revocation detected on startup, presence heartbeat not started")
                return
        except Exception as e:
            logger.info("Revocation check on startup failed (%s)", type(e).__name__)
    
    try:
        threading.Thread(
            target=_presence_loop, name="presence-heartbeat", daemon=True
        ).start()
    except Exception as e:
        logger.info("Laptop check-in not started (%s)", type(e).__name__)


def _export_run(job_id: str, resume: bool = False) -> None:
    """Worker thread: waits for a free slot, then uploads."""
    runtime = _export_runtime.get(job_id)
    if runtime is None:
        return

    with _export_slots:
        db = SessionLocal()
        try:
            row = db.query(ExportJobModel).filter(ExportJobModel.id == job_id).first()
            if row is None or row.status not in EXPORT_ACTIVE_STATES:
                return
            job = {
                "id": row.id,
                "provider": row.provider,
                "file_path": row.file_path,
                "total_bytes": row.total_bytes,
                "file_mtime": row.file_mtime,
                "sent_bytes": row.sent_bytes or 0,
            }
            row.status = "running"
            row.updated_at = _utcnow()
            db.commit()
        finally:
            db.close()

        logger.info(
            "Export %s started: %s -> %s (%d bytes)",
            job_id,
            job["file_path"],
            job["provider"],
            job["total_bytes"],
        )

        try:
            cloud_file_id = _export_upload(job, runtime, resume)

        except ExportCancelled:
            _export_cancel_at_provider(job["provider"], runtime["url"])
            _export_update(job_id, status="cancelled", message="Cancelled.")
            logger.info("Export %s cancelled", job_id)

        except ExportFailure as e:
            if e.code in ("export_file_changed", "export_file_missing"):
                _export_cancel_at_provider(job["provider"], runtime["url"])
            _export_update(
                job_id, status="failed", error_code=e.code, message=e.message
            )
            logger.warning("Export %s failed: %s", job_id, e.code)
            _report_cloud_save_outcome(job_id, "failed")

        except Exception as e:
            _export_update(
                job_id,
                status="failed",
                error_code="export_network",
                message="Saving to the cloud stopped unexpectedly. Try again.",
            )
            logger.error("Export %s crashed: %s", job_id, type(e).__name__)
            _report_cloud_save_outcome(job_id, "failed")

        else:
            _export_update(
                job_id,
                status="done",
                sent_bytes=job["total_bytes"],
                cloud_file_id=cloud_file_id or None,
                error_code=None,
                message="Saved.",
            )
            logger.info("Export %s done", job_id)
            _report_cloud_save_outcome(job_id, "done")

            # Owner decision 1: counts as one download, charged only now.
            # Premium is unlimited, so this normally returns at once. The
            # file is already saved, so a failure here is only logged.
            try:
                consume_online_usage("download")
            except Exception as e:
                logger.warning(
                    "Export %s: download count not recorded (%s)",
                    job_id,
                    getattr(e, "detail", type(e).__name__),
                )

        finally:
            with _export_lock:
                _export_runtime.pop(job_id, None)
            _export_forget_session(job_id)


def _export_start_thread(job_id: str, resume: bool = False) -> None:
    threading.Thread(
        target=_export_run,
        args=(job_id, resume),
        name=f"export-{job_id[:8]}",
        daemon=True,
    ).start()


@app.post("/api/v1/exports")
def create_export(
    body: ExportRequest,
    request: Request,
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):

    # -----------------------------------------------------
    # Owner decision 5: tunnel only. The session address must
    # never cross plain-HTTP Wi-Fi.
    # -----------------------------------------------------

    if not is_remote_cloudflare_request(request):
        raise CodedHTTPException(
            status_code=403,
            code="export_needs_tunnel",
            detail="Saving to the cloud needs the laptop's secure connection.",
        )

    # -----------------------------------------------------
    # Owner decision 2: Premium only. Fresh check, fail closed,
    # as for every tunnel request.
    # -----------------------------------------------------

    subscription = get_online_subscription_status(force=True, fail_closed=True)

    if subscription["plan"] == "LOCKED" or subscription["status"] != "active":
        raise HTTPException(
            status_code=403,
            detail="An active subscription is required.",
        )

    if subscription["plan"] != "PREMIUM":
        raise CodedHTTPException(
            status_code=402,
            code="export_premium_required",
            detail="Saving to Google Drive or OneDrive is part of Premium.",
        )

    provider = (body.provider or "").strip().lower()

    if provider not in EXPORT_PROVIDERS:
        raise CodedHTTPException(
            status_code=400,
            code="export_bad_destination",
            detail="Unknown cloud provider.",
        )

    _export_validate_destination(provider, body.session_url)

    # -----------------------------------------------------
    # Same file checks as download_file() (S8).
    # -----------------------------------------------------

    if not is_path_allowed(body.path, db):
        logger.warning("Blocked export outside allowed folders: %s", body.path)
        raise HTTPException(
            status_code=403,
            detail="Access denied: File is outside allowed folders.",
        )

    file_path = _canonical_path(body.path)

    if not os.path.isfile(file_path):
        raise CodedHTTPException(
            status_code=404,
            code="export_file_missing",
            detail="File not found.",
        )

    total = os.path.getsize(file_path)

    if body.total_bytes != total:
        raise CodedHTTPException(
            status_code=409,
            code="export_file_changed",
            detail="The file size changed. Refresh and try again.",
        )

    # Same daily-limit rule as a phone download; nothing is charged
    # until the cloud confirms (owner decision 1).
    check_online_usage_allowance("download")

    pending = (
        db.query(ExportJobModel)
        .filter(
            ExportJobModel.user_id == current_user.id,
            ExportJobModel.status.in_(EXPORT_ACTIVE_STATES),
        )
        .count()
    )

    if pending >= EXPORT_MAX_PENDING_PER_USER:
        raise CodedHTTPException(
            status_code=429,
            code="export_queue_full",
            detail="Too many cloud saves are waiting. Try again when some finish.",
        )

    job_id = uuid.uuid4().hex

    file_name = (body.file_name or "").strip() or os.path.basename(file_path)

    job = ExportJobModel(
        id=job_id,
        user_id=current_user.id,
        provider=provider,
        file_path=file_path,
        file_name=file_name[:255],
        total_bytes=total,
        file_mtime=_export_file_mtime(file_path),
        sent_bytes=0,
        status="queued",
        session_saved=False,
    )

    db.add(job)
    db.commit()

    saved = _export_save_session(job_id, body.session_url)

    if saved != bool(job.session_saved):
        job.session_saved = saved
        db.commit()

    with _export_lock:
        _export_runtime[job_id] = {
            "url": body.session_url,
            "cancel": threading.Event(),
            "inflight": 0,
        }

    _export_start_thread(job_id)

    logger.info(
        "Export %s queued by '%s': %s -> %s (%s)",
        job_id,
        current_user.username,
        file_path,
        provider,
        _export_redact(body.session_url),
    )

    return {"job_id": job_id, "status": "queued"}


def _export_get_owned(db: Session, job_id: str, user: UserModel) -> ExportJobModel:
    job = (
        db.query(ExportJobModel)
        .filter(ExportJobModel.id == job_id, ExportJobModel.user_id == user.id)
        .first()
    )
    if job is None:
        raise CodedHTTPException(
            status_code=404, code="export_not_found", detail="Cloud save not found."
        )
    return job


# Status replies carry no secret, so they may use Wi-Fi.
@app.get("/api/v1/exports")
def list_exports(
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):
    jobs = (
        db.query(ExportJobModel)
        .filter(ExportJobModel.user_id == current_user.id)
        .order_by(ExportJobModel.created_at.desc())
        .limit(EXPORT_LIST_LIMIT)
        .all()
    )
    return {"exports": [_export_job_dict(job) for job in jobs]}


@app.get("/api/v1/exports/{job_id}")
def get_export(
    job_id: str,
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):
    return _export_job_dict(_export_get_owned(db, job_id, current_user))


@app.post("/api/v1/exports/{job_id}/cancel")
def cancel_export(
    job_id: str,
    current_user: UserModel = Depends(require_auth),
    db: Session = Depends(get_db),
):
    job = _export_get_owned(db, job_id, current_user)

    if job.status not in EXPORT_ACTIVE_STATES:
        return _export_job_dict(job)

    with _export_lock:
        runtime = _export_runtime.get(job_id)

    if runtime is not None:
        # The worker stops between blocks, cancels the cloud session
        # and records "cancelled".
        runtime["cancel"].set()
        logger.info("Export %s: cancel requested", job_id)
        return {**_export_job_dict(job), "status": "cancelling"}

    job.status = "cancelled"
    job.message = "Cancelled."
    job.updated_at = _utcnow()
    db.commit()
    _export_forget_session(job_id)

    return _export_job_dict(job)


@app.on_event("startup")
def startup_resume_exports():
    """After a laptop restart, carry on with unfinished cloud saves."""
    db = SessionLocal()
    resumed = []

    try:
        jobs = (
            db.query(ExportJobModel)
            .filter(ExportJobModel.status.in_(EXPORT_ACTIVE_STATES))
            .all()
        )

        for job in jobs:
            url = _export_load_session(job.id) if job.session_saved else None

            valid = False
            if url:
                try:
                    _export_validate_destination(job.provider, url)
                    valid = True
                except HTTPException:
                    valid = False

            if not valid:
                job.status = "failed"
                job.error_code = "export_session_expired"
                job.message = (
                    "The laptop restarted before the save finished. Start it again."
                )
                job.updated_at = _utcnow()
                _export_forget_session(job.id)
                continue

            job.status = "queued"
            job.updated_at = _utcnow()
            _export_runtime[job.id] = {
                "url": url,
                "cancel": threading.Event(),
                "inflight": 0,
            }
            resumed.append(job.id)

        db.commit()

    except Exception as e:
        logger.error("Could not check unfinished cloud saves: %s", type(e).__name__)

    finally:
        db.close()

    for job_id in resumed:
        logger.info("Export %s: resuming after restart", job_id)
        _export_start_thread(job_id, resume=True)


# =========================================================
# System Information
# =========================================================


@app.get("/api/v1/system/info")
def get_system_info(
    request: Request, current_user: UserModel = Depends(require_auth)
):
    """Return comprehensive system information for the laptop."""
    
    # CPU information
    cpu_info = {}
    try:
        cpu_info = {
            "model": psutil.cpu_info().brand_raw if hasattr(psutil, 'cpu_info') else "Unknown",
            "usage_percent": psutil.cpu_percent(interval=None),
            "cores_physical": psutil.cpu_count(logical=False),
            "cores_logical": psutil.cpu_count(logical=True),
        }
    except Exception as e:
        logger.warning("Could not get CPU info: %s", e)
        cpu_info = {
            "model": "Unknown",
            "usage_percent": 0.0,
            "cores_physical": None,
            "cores_logical": None,
        }

    # RAM information
    ram_info = {}
    try:
        mem = psutil.virtual_memory()
        ram_info = {
            "total_bytes": mem.total,
            "used_bytes": mem.used,
            "available_bytes": mem.available,
            "usage_percent": mem.percent,
        }
    except Exception as e:
        logger.warning("Could not get RAM info: %s", e)
        ram_info = {
            "total_bytes": 0,
            "used_bytes": 0,
            "available_bytes": 0,
            "usage_percent": 0.0,
        }

    # Windows information
    windows_info = {}
    try:
        if os.name == "nt":
            import platform
            windows_info = {
                "version": platform.version(),
                "build": platform.win32_ver()[1],  # build number
                "edition": platform.win32_edition() if hasattr(platform, 'win32_edition') else "Unknown",
                "computer_name": socket.gethostname(),
            }
        else:
            windows_info = {
                "version": "N/A",
                "build": "N/A",
                "edition": "N/A",
                "computer_name": socket.gethostname(),
            }
    except Exception as e:
        logger.warning("Could not get Windows info: %s", e)
        windows_info = {
            "version": "Unknown",
            "build": "Unknown",
            "edition": "Unknown",
            "computer_name": socket.gethostname(),
        }

    return {
        "username": current_user.username,
        "laptop_name": socket.gethostname(),
        "os": os.name,
        "reactivation_required": is_reactivation_required(),
        "online_signin": getattr(request.state, "online_signin", "ok"),
        "device_id": get_persisted_device_id(),
        "cpu": cpu_info,
        "ram": ram_info,
        "windows": windows_info,
    }


# =========================================================
# F6: Laptop power (lid close action and Wake-on-LAN)
# =========================================================
#
# Lid: the app picks one of three modes. The laptop changes the
# Windows "Lid close action" of the active power plan with
# powercfg, which works without admin (tested 13 Oct). The values
# Windows had are saved before the first change and put back for
# "windows_default". If someone changes the lid setting in Windows
# afterwards, their choice wins and the saved values are dropped.
#
# Wake-on-LAN: the laptop reports whether the network card it is
# using now can wake it, with that card's MAC and broadcast
# address. The phone saves this and sends the wake signal itself.
# Every check here works without admin (tested 13 Oct).

POWER_STATE_FILE = os.path.join(APP_DIR, "power_settings.json")

_LID_SUBGROUP = "4f971e89-eebd-4455-a8de-9e59040e7347"
_LID_SETTING = "5ca83367-6e45-459f-a27b-476b1d01c936"
_LID_DO_NOTHING = 0

LID_MODES = ("windows_default", "plugged_in", "always")

_GUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

_power_lock = threading.Lock()
_lid_state_lock = threading.Lock()
_lid_io_lock = threading.Lock()
_lid_write_active = False
_lid_cache = {"at": 0.0, "info": None, "last_failure_at": None}
_lid_refresh_attempt = None
_wake_state_lock = threading.Lock()
_wake_cache = {"at": 0.0, "info": None}
_wake_last_failure_at = None
_wake_refresh_attempt = None

_POWERCFG_READ_TIMEOUT = 4
_POWERCFG_WRITE_TIMEOUT = 4
_POWERCFG_DEVICEQUERY_TIMEOUT = 3
_WAKE_PS_TIMEOUT = 10
_POWER_FAILURE_RETRY_SECONDS = 15
_LID_CACHE_SECONDS = 30
_WAKE_CACHE_SECONDS = 60
# A request never waits longer than the command budget it is sharing.
_LID_READ_WAIT_SECONDS = float(_POWERCFG_READ_TIMEOUT + _POWERCFG_READ_TIMEOUT)
_WAKE_REFRESH_WAIT_SECONDS = float(
    _WAKE_PS_TIMEOUT + 2 * _POWERCFG_DEVICEQUERY_TIMEOUT
)


class LidModeRequest(BaseModel):
    mode: str


def _run_hidden(args, timeout: int = 20) -> subprocess.CompletedProcess:
    """Run a command without a console window and capture its output.

    ``timeout`` is required by every power caller. Do not rely on the
    default: each power command has its own bounded budget.
    """

    kwargs = {}

    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        **kwargs,
    )


def _active_power_scheme() -> str | None:
    res = _run_hidden(["powercfg", "/getactivescheme"],
                      timeout=_POWERCFG_READ_TIMEOUT)

    if res.returncode != 0:
        return None

    match = _GUID_RE.search(res.stdout or "")

    return match.group(0).lower() if match else None


def _read_lid_values():
    """(scheme, plugged_in, battery) for the active plan, or None.

    Uses /qh because the lid setting is hidden on some laptops and
    /query skips hidden settings. The two current values are the
    only 0x numbers in the reply (AC first, then DC), so this does
    not depend on the Windows display language.
    """

    scheme = _active_power_scheme()

    if not scheme:
        return None

    res = _run_hidden(["powercfg", "/qh", scheme, _LID_SUBGROUP, _LID_SETTING],
                      timeout=_POWERCFG_READ_TIMEOUT)

    if res.returncode != 0:
        return None

    values = re.findall(r"0x([0-9a-fA-F]{8})", res.stdout or "")

    if len(values) < 2:
        return None

    return scheme, int(values[0], 16), int(values[1], 16)


def _write_lid_values(scheme: str, plugged_in: int, battery: int) -> bool:
    steps = [
        [
            "powercfg",
            "/setacvalueindex",
            scheme,
            _LID_SUBGROUP,
            _LID_SETTING,
            str(plugged_in),
        ],
        [
            "powercfg",
            "/setdcvalueindex",
            scheme,
            _LID_SUBGROUP,
            _LID_SETTING,
            str(battery),
        ],
        # The new values apply only once the plan is re-applied.
        ["powercfg", "/setactive", scheme],
    ]

    for step in steps:
        try:
            res = _run_hidden(step, timeout=_POWERCFG_WRITE_TIMEOUT)
        except Exception as exc:
            # A timeout or launch error must take the same rollback path as
            # a non-zero exit: a partially applied lid change is never left
            # reported as a clean 409.
            logger.warning("F6: powercfg failed (%s): %s", step[1], exc)
            return False

        if res.returncode != 0:
            logger.warning(
                "F6: powercfg failed (%s): %s",
                step[1],
                (res.stderr or res.stdout or "").strip()[:200],
            )
            return False

    return True


def _load_power_state() -> dict | None:
    try:
        with open(POWER_STATE_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except Exception:
        logger.warning("F6: power_settings.json unreadable; ignoring it")
        return None

    if (
        isinstance(data, dict)
        and data.get("mode") in LID_MODES
        and isinstance(data.get("scheme"), str)
        and isinstance(data.get("original_plugged_in"), int)
        and isinstance(data.get("original_battery"), int)
    ):
        return data

    return None


def _save_power_state(data: dict) -> None:
    tmp = POWER_STATE_FILE + ".tmp"

    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)

    os.replace(tmp, POWER_STATE_FILE)


def _forget_power_state() -> None:
    try:
        os.remove(POWER_STATE_FILE)
    except FileNotFoundError:
        pass


def _lid_target(mode: str, original_plugged_in: int, original_battery: int):
    if mode == "always":
        return _LID_DO_NOTHING, _LID_DO_NOTHING

    if mode == "plugged_in":
        return _LID_DO_NOTHING, original_battery

    return original_plugged_in, original_battery


def _lid_status_from_values(current) -> tuple[dict, dict | None]:
    """Build lid status and effective stored state from one Windows read."""
    scheme, plugged_in, battery = current
    state = _load_power_state()
    mode = "windows_default"

    if state is not None:
        expected = _lid_target(
            state["mode"],
            state["original_plugged_in"],
            state["original_battery"],
        )

        if state["scheme"] == scheme and expected == (plugged_in, battery):
            mode = state["mode"]
        else:
            # Changed in Windows, or another power plan is active.
            # The owner's newer choice wins.
            logger.info("F6: lid setting changed outside J-Cloud")
            _forget_power_state()
            state = None

    return {
        "supported": True,
        "mode": mode,
        "plugged_in_action": plugged_in,
        "battery_action": battery,
    }, state


def _lid_status_locked() -> dict | None:
    """Read current lid state from Windows (called under _lid_io_lock).

    ``None`` is the Windows failure sentinel. Non-Windows genuinely does not
    support lid control and keeps the bare unsupported result.
    """
    if os.name != "nt":
        return {"supported": False}

    current = _read_lid_values()

    if current is None:
        return None

    status, _ = _lid_status_from_values(current)
    return status


def _lid_unsupported_error() -> CodedHTTPException:
    return CodedHTTPException(
        status_code=409,
        code="lid_unsupported",
        detail="This laptop does not let J-Cloud change what closing the lid does.",
    )


def _lid_change_failed_error() -> CodedHTTPException:
    return CodedHTTPException(
        status_code=500,
        code="lid_change_failed",
        detail="The laptop could not change what closing the lid does. Try again.",
    )


def _lid_read_locked() -> dict | None:
    """Run one lid read under _lid_io_lock. Returns None on failure."""
    try:
        status = _lid_status_locked()
    except Exception:
        logger.exception("F6: lid check failed")
        return None
    return status


def _lid_read() -> dict | None:
    """One lid read under _lid_io_lock; updates the lid cache."""
    # Hold the I/O lock until the cache is updated. Otherwise a write could
    # complete between the read and its cache update and be overwritten by
    # the older reading.
    with _lid_io_lock:
        status = _lid_read_locked()
        now = time.monotonic()
        with _lid_state_lock:
            if status is not None:
                _lid_cache["info"] = status
                _lid_cache["at"] = now
                _lid_cache["last_failure_at"] = None
            else:
                _lid_cache["last_failure_at"] = now
        return status


def _rollback_lid_write(
    scheme: str,
    plugged_in: int,
    battery: int,
    previous_state: dict | None,
) -> None:
    """Best-effort restore after a failed or unverifiable lid write."""
    try:
        if previous_state is None:
            target = (plugged_in, battery)
        else:
            target = _lid_target(
                previous_state["mode"],
                previous_state["original_plugged_in"],
                previous_state["original_battery"],
            )

        if not _write_lid_values(scheme, target[0], target[1]):
            logger.warning("F6: lid rollback write did not complete")

        if previous_state is None:
            _forget_power_state()
        else:
            _save_power_state(previous_state)
    except Exception:
        logger.exception("F6: lid rollback failed")


def _set_lid_mode_locked(mode: str) -> dict:
    """Change lid mode. Caller must hold _power_lock.

    Serialises lid Windows I/O under _lid_io_lock via _lid_write_active
    so no GET read runs while a write is pending/active.
    """
    global _lid_write_active

    # Block new reads while we prepare.
    with _lid_state_lock:
        _lid_write_active = True

    try:
        with _lid_io_lock:
            # Non-Windows has no powercfg to read or write.
            if os.name != "nt":
                raise _lid_unsupported_error()

            current = _read_lid_values()

            if current is None:
                raise _lid_unsupported_error()

            scheme, plugged_in, battery = current
            _status, state = _lid_status_from_values(current)
            # This is the effective saved state before the requested change.
            # It is used to undo a failed write, including a failed restore
            # to Windows defaults or a failed final verification read.
            previous_state = state

            if mode == "windows_default":
                if state is not None:
                    if not _write_lid_values(
                        scheme,
                        state["original_plugged_in"],
                        state["original_battery"],
                    ):
                        raise _lid_change_failed_error()

                    _forget_power_state()
            else:
                if state is None:
                    # First change: remember what Windows had.
                    state = {
                        "scheme": scheme,
                        "original_plugged_in": plugged_in,
                        "original_battery": battery,
                    }

                target = _lid_target(
                    mode, state["original_plugged_in"], state["original_battery"]
                )

                # Save first, so the originals survive a crash mid-change.
                new_state = dict(state)
                new_state["mode"] = mode
                _save_power_state(new_state)

                if not _write_lid_values(scheme, target[0], target[1]):
                    _rollback_lid_write(
                        scheme, plugged_in, battery, previous_state
                    )
                    raise _lid_change_failed_error()

                logger.info("F6: lid mode set to %s", mode)

            try:
                final_status = _lid_status_locked()
            except Exception:
                logger.exception("F6: lid verification failed")
                final_status = None

            if final_status is None:
                _rollback_lid_write(
                    scheme, plugged_in, battery, previous_state
                )
                raise _lid_change_failed_error()

            now = time.monotonic()
            with _lid_state_lock:
                _lid_cache["info"] = final_status
                _lid_cache["at"] = now
                _lid_cache["last_failure_at"] = None

            return final_status
    finally:
        with _lid_state_lock:
            _lid_write_active = False


_LID_CHECK_FAILED = {
    "supported": False,
    "status": "unknown",
    "reason": "check_failed",
}


def _run_lid_refresh_attempt(attempt: dict) -> None:
    """Run one single-flight lid read and publish its own result."""
    global _lid_refresh_attempt

    status = None
    try:
        status = _lid_read()
    except Exception:
        logger.exception("F6: lid check failed")
        with _lid_state_lock:
            _lid_cache["last_failure_at"] = time.monotonic()

    with _lid_state_lock:
        if _lid_refresh_attempt is attempt:
            _lid_refresh_attempt = None
        attempt["result"] = status if status is not None else dict(_LID_CHECK_FAILED)
        attempt["event"].set()


def _lid_result_for_get(refresh: bool) -> dict:
    """Compute the lid dict for GET /api/v1/system/power.

    Single-flight: concurrent GETs share one lid read. A write in
    progress blocks new reads; returns last confirmed lid or check_failed.
    refresh=True bypasses freshness and the failure cooldown.
    """
    global _lid_refresh_attempt
    now = time.monotonic()
    start_worker = False
    attempt = None
    result = None

    with _lid_state_lock:
        if _lid_write_active:
            cached = _lid_cache["info"]
            if cached is not None:
                return cached
            return dict(_LID_CHECK_FAILED)

        attempt = _lid_refresh_attempt
        cached = _lid_cache["info"]
        last_failure = _lid_cache["last_failure_at"]
        cache_at = _lid_cache["at"]

        if attempt is None:
            # Freshness and cooldown decide whether to start a new attempt.
            # An attempt already running is always joined; no new command
            # is launched in that case.
            if (
                not refresh
                and last_failure is not None
                and now - last_failure < _POWER_FAILURE_RETRY_SECONDS
            ):
                return dict(_LID_CHECK_FAILED)

            if (
                not refresh
                and cached is not None
                and now - cache_at < _LID_CACHE_SECONDS
            ):
                return cached

            attempt = {
                "event": threading.Event(),
                "started_at": now,
                "result": None,
            }
            _lid_refresh_attempt = attempt
            start_worker = True

    if start_worker:
        try:
            threading.Thread(
                target=_run_lid_refresh_attempt,
                args=(attempt,),
                name="lid-refresh",
                daemon=True,
            ).start()
        except Exception:
            logger.exception("F6: could not start lid refresh")
            with _lid_state_lock:
                if _lid_refresh_attempt is attempt:
                    _lid_refresh_attempt = None
                _lid_cache["last_failure_at"] = time.monotonic()
                attempt["result"] = dict(_LID_CHECK_FAILED)
                attempt["event"].set()

    remaining = attempt["started_at"] + _LID_READ_WAIT_SECONDS - time.monotonic()
    if remaining > 0:
        attempt["event"].wait(remaining)

    with _lid_state_lock:
        result = attempt["result"]

    return result if result is not None else dict(_LID_CHECK_FAILED)


_WAKE_PS_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$a=@(Get-NetAdapter -Physical | Select-Object Name,InterfaceDescription,"
    "Status,MacAddress,ifIndex);"
    "$i=@(Get-NetIPAddress -AddressFamily IPv4 | Select-Object InterfaceIndex,"
    "IPAddress,PrefixLength);"
    "$m=@(Get-NetAdapterAdvancedProperty -Name * | Where-Object "
    "{ $_.RegistryKeyword -eq '*WakeOnMagicPacket' } | Select-Object Name,"
    "@{n='Value';e={[string]($_.RegistryValue | Select-Object -First 1)}});"
    "@{adapters=$a;ips=$i;magic=$m} | ConvertTo-Json -Depth 4 -Compress"
)


def _device_list(kind: str) -> set:
    res = _run_hidden(["powercfg", "/devicequery", kind],
                      timeout=_POWERCFG_DEVICEQUERY_TIMEOUT)

    if res.returncode != 0:
        return set()

    return {
        line.strip().lower() for line in (res.stdout or "").splitlines() if line.strip()
    }


def _wake_info_uncached() -> dict:
    if os.name != "nt":
        return {"status": "not_supported", "reason": "not_windows"}

    res = _run_hidden(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _WAKE_PS_SCRIPT],
        timeout=_WAKE_PS_TIMEOUT,
    )

    try:
        data = json.loads(res.stdout or "{}")
    except Exception:
        data = {}

    def as_list(value):
        if isinstance(value, list):
            return [v for v in value if isinstance(v, dict)]
        if isinstance(value, dict):
            return [value]
        return []

    adapters = as_list(data.get("adapters"))
    ips = as_list(data.get("ips"))
    magic = {
        str(m.get("Name")): str(m.get("Value")) for m in as_list(data.get("magic"))
    }

    local_ip = get_local_ip()
    ip_entry = next((e for e in ips if str(e.get("IPAddress")) == local_ip), None)

    adapter = None

    if ip_entry is not None:
        adapter = next(
            (a for a in adapters if a.get("ifIndex") == ip_entry.get("InterfaceIndex")),
            None,
        )

    if adapter is None:
        # Not on a physical network card (e.g. only a VPN), or the
        # check failed. Nothing to wake through.
        return {"status": "not_supported", "reason": "no_network_card"}

    try:
        network = ipaddress.IPv4Network(
            f"{local_ip}/{int(ip_entry.get('PrefixLength'))}", strict=False
        )
        broadcast = str(network.broadcast_address)
    except Exception:
        broadcast = "255.255.255.255"

    mac = str(adapter.get("MacAddress") or "").replace("-", ":").upper()
    description = str(adapter.get("InterfaceDescription") or "")
    name = str(adapter.get("Name") or "")

    info = {
        "adapter": name,
        "device": description,
        "mac": mac,
        "broadcast": broadcast,
    }

    if not re.fullmatch(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", mac):
        info.update(status="not_supported", reason="no_mac")
        return info

    if description.lower() not in _device_list("wake_programmable"):
        info.update(status="not_supported", reason="card_cannot_wake")
        return info

    if magic.get(name) == "0":
        info.update(status="not_allowed", reason="magic_packet_off")
        return info

    if description.lower() not in _device_list("wake_armed"):
        info.update(status="not_allowed", reason="not_armed")
        return info

    info.update(status="ready", reason="ok")
    return info


def _wake_info(force: bool = False) -> dict:
    """Single-flight wake info with bounded refresh.

    Concurrent callers share one PowerShell + devicequery run.
    Cache time is captured after the check completes.
    """
    global _wake_refresh_attempt, _wake_last_failure_at

    now = time.monotonic()
    start_worker = False
    attempt = None

    with _wake_state_lock:
        attempt = _wake_refresh_attempt
        cached = _wake_cache["info"]
        cache_at = _wake_cache["at"]
        last_failure = _wake_last_failure_at

        if attempt is None:
            # A failed check must not be hidden by an old cache entry, even
            # one that is still younger than the normal 60 s cache window.
            if (
                not force
                and last_failure is not None
                and now - last_failure < _POWER_FAILURE_RETRY_SECONDS
            ):
                return {"status": "unknown", "reason": "check_failed"}

            if (
                not force
                and cached is not None
                and now - cache_at < _WAKE_CACHE_SECONDS
            ):
                return cached

            attempt = {
                "event": threading.Event(),
                "started_at": now,
                "result": None,
            }
            _wake_refresh_attempt = attempt
            start_worker = True

    if start_worker:
        try:
            threading.Thread(
                target=_run_wake_refresh_attempt,
                args=(attempt,),
                name="wake-refresh",
                daemon=True,
            ).start()
        except Exception:
            logger.exception("F6: could not start wake refresh")
            with _wake_state_lock:
                if _wake_refresh_attempt is attempt:
                    _wake_refresh_attempt = None
                _wake_last_failure_at = time.monotonic()
                attempt["result"] = {
                    "status": "unknown",
                    "reason": "check_failed",
                }
                attempt["event"].set()

    remaining = (
        attempt["started_at"] + _WAKE_REFRESH_WAIT_SECONDS - time.monotonic()
    )
    if remaining > 0:
        attempt["event"].wait(remaining)

    with _wake_state_lock:
        result = attempt["result"]

    return result if result is not None else {
        "status": "unknown",
        "reason": "check_failed",
    }


def _run_wake_refresh_attempt(attempt: dict) -> None:
    """Run one single-flight wake check and publish its own result."""
    global _wake_last_failure_at, _wake_refresh_attempt

    failed = False
    try:
        info = _wake_info_uncached()
    except Exception:
        logger.exception("F6: wake check failed")
        info = {"status": "unknown", "reason": "check_failed"}
        failed = True

    now = time.monotonic()
    with _wake_state_lock:
        if failed:
            # Never overwrite the last good cache with a failure. The
            # cooldown makes non-force callers see check_failed instead.
            _wake_last_failure_at = now
        else:
            _wake_cache["at"] = now
            _wake_cache["info"] = info
            _wake_last_failure_at = None
        if _wake_refresh_attempt is attempt:
            _wake_refresh_attempt = None
        attempt["result"] = info
        attempt["event"].set()


@app.get("/api/v1/system/power")
def get_power_settings(
    refresh: bool = False,
    current_user: UserModel = Depends(require_auth),
):
    # Lid and wake resolve concurrently; neither holds _power_lock. Their
    # individual wait bounds are 8 s and 16 s, so a cold read stays inside
    # the client's 25 s GET budget.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="power-read") as pool:
        lid_future = pool.submit(_lid_result_for_get, refresh=refresh)
        wake_future = pool.submit(_wake_info, force=refresh)
        lid = lid_future.result()
        wake = wake_future.result()

    return {"lid": lid, "wake": wake}


@app.post("/api/v1/system/power/lid")
def set_power_lid_mode(
    body: LidModeRequest,
    current_user: UserModel = Depends(require_auth),
):

    if body.mode not in LID_MODES:
        raise CodedHTTPException(
            status_code=400,
            code="lid_mode_invalid",
            detail="Unknown lid choice. Update the app and try again.",
        )

    # Writes serialise on _power_lock; the write path serialises its
    # Windows lid I/O against reads via _lid_write_active + _lid_io_lock.
    with _power_lock:
        try:
            lid = _set_lid_mode_locked(body.mode)
        except CodedHTTPException:
            raise
        except Exception:
            logger.exception("F6: lid change failed")
            raise _lid_change_failed_error()


    return {"lid": lid}


@app.post("/api/v1/system/restart", status_code=202)
async def restart_laptop_server(current_user: UserModel = Depends(require_auth)):
    """Restart the laptop server from the paired phone.

    The reply leaves before the graceful shutdown starts: uvicorn waits
    for in-flight requests, so the phone receives the 202. The tray
    health-checks the replacement and notifies on the laptop. A second
    request while the restart runs is refused with 409.
    """

    accepted, reason = _begin_server_restart("the J-Cloud app")

    if not accepted:
        raise CodedHTTPException(
            status_code=409,
            code="restart_in_progress",
            detail=reason,
        )

    return {"status": "restarting"}


@app.post("/api/v1/system/reactivate")
def reactivate_laptop(current_user: UserModel = Depends(require_auth)):

    # -----------------------------------------------------
    # Ask the Online Backend (the authorization source) to
    # reactivate THIS laptop's device, then re-register so the
    # backend has our current tunnel/IP.
    #
    # The backend route is POST /api/v1/devices/{device_id}/reactivate.
    # The app talks only to the laptop; the laptop is the adapter.
    #
    # Error mapping (mirrors the backend contract):
    #   200 -> success
    #   401 -> refresh online token, retry once
    #   403 -> Basic one-laptop limit is full
    #   404 -> device not found for this account
    #   409 -> could not be reactivated
    # -----------------------------------------------------

    device_id = get_or_create_device_id()

    if not device_id:

        raise CodedHTTPException(
            status_code=503,
            code="laptop_identity_missing",
            detail=(
                "The laptop cannot confirm its own device identity. Restart "
                "J-Cloud Server and try again."
            ),
        )

    if not _online_user_token:

        raise CodedHTTPException(
            status_code=503,
            code="laptop_signin_unavailable",
            detail=(
                "This laptop couldn't confirm its J-Cloud sign-in right "
                "now. Your phone pairing is intact; please try again in a "
                "moment."
            ),
        )

    url = f"{ONLINE_BACKEND_URL}" f"/api/v1/devices/{device_id}/reactivate"

    def call_reactivate(token: str):
        return requests.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )

    try:

        res = call_reactivate(_online_user_token)

        # Access token expired -> refresh and retry once.
        if res.status_code == 401:

            logger.info("Online access token expired while reactivating. Refreshing...")

            if not refresh_online_access_token():

                raise CodedHTTPException(
                    status_code=503,
                    code="laptop_signin_unavailable",
                    detail=(
                        "This laptop couldn't renew its J-Cloud sign-in "
                        "right now. Your phone pairing is intact; check the "
                        "laptop's internet connection and try again."
                    ),
                )

            res = call_reactivate(_online_user_token)

    except requests.RequestException as e:

        logger.warning("Could not reach Online Backend to reactivate: %s", e)

        raise CodedHTTPException(
            status_code=503,
            code="online_unreachable",
            detail=(
                "The laptop couldn't reach J-Cloud online. Check its "
                "internet connection and try again."
            ),
        )

    if res.status_code == 200:

        # Reactivated. Re-register so the backend has current
        # tunnel/IP data, and clear the reactivation flag.
        set_reactivation_required(False)

        register_with_online_backend(_online_user_token, get_tunnel_url())

        logger.info("Laptop reactivated successfully: device_id=%s", device_id)

        return {
            "status": "success",
            "message": "This laptop has been reactivated.",
            "device_id": device_id,
        }

    if res.status_code == 403:

        # Basic's one-laptop limit counts LAPTOP rows only (0016), so the
        # refusal is always about another laptop and never about the
        # account's own phone. The backend's detail already names it, so
        # it is surfaced verbatim; the hard-coded fallback names what the
        # count can block on, never a phone row as "the other laptop".
        raise HTTPException(
            status_code=403,
            detail=(
                _registration_detail(res).strip()
                or (
                    "Your Basic plan already has an active laptop. "
                    "Revoke your other laptop in your device list, "
                    "then reactivate this laptop."
                )
            ),
        )

    if res.status_code == 404:

        raise HTTPException(
            status_code=404,
            detail="This laptop is not registered to your account.",
        )

    if res.status_code == 409:

        raise HTTPException(
            status_code=409,
            detail="This laptop could not be reactivated. Please try again.",
        )

    logger.warning("Reactivate failed: %s - %s", res.status_code, res.text)

    raise CodedHTTPException(
        status_code=503,
        code="reactivate_failed",
        detail=(
            "J-Cloud online couldn't reactivate this laptop right now. "
            "Try again in a moment."
        ),
    )


# ==============================
# J-CLOUD LAN DISCOVERY
# ==============================

DISCOVERY_PORT = 8765


def discovery_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(("0.0.0.0", DISCOVERY_PORT))

    logger.info("J-Cloud discovery listener started on UDP port %s", DISCOVERY_PORT)

    while True:
        try:
            data, address = sock.recvfrom(1024)

            message = data.decode("utf-8").strip()

            if message == "MY_CLOUD_DISCOVER":
                local_ip = get_local_ip()

                # S9 Stage 3: phones reach the laptop on HTTPS only.
                response = f"MY_CLOUD_SERVER|{local_ip}|{LAN_HTTPS_PORT}"

                sock.sendto(response.encode("utf-8"), address)

                logger.info("Discovery request from %s -> %s", address[0], response)

        except Exception as e:
            logger.error("Discovery error: %s", e)


def start_discovery_listener():
    thread = threading.Thread(target=discovery_listener, daemon=True)

    thread.start()


start_discovery_listener()

# =========================================================
# S9: run HTTP and HTTPS together
# =========================================================

# S9 Stage 3: plain HTTP on port 8000 answers this laptop and LAN clients
# (cloudflared, local tools, and phones on Wi-Fi). HTTPS on LAN_HTTPS_PORT
# is also available on all interfaces. This lets the J-Cloud app reach the
# pairing endpoints even if the Cloudflare tunnel is down.
HTTP_BIND_HOST = "0.0.0.0"


async def _serve_one(server, label: str) -> None:

    try:
        await server.serve()

    except SystemExit:
        # uvicorn exits like this when it cannot open its port.
        logger.error("S9: %s could not start (is the port already in use?).", label)


async def _serve_all(servers) -> None:
    """servers: list of (uvicorn.Server, label); the first is the main one.

    If the main server stops, or a server that was running stops
    (Ctrl+C), everything stops. If HTTPS fails to start, HTTP keeps
    running and the log says why.
    """

    import asyncio

    main_server = servers[0][0]

    pending = {
        asyncio.ensure_future(_serve_one(server, label)): server
        for server, label in servers
    }

    # R-15: laptop-side relay client — lets the phone reach this
    # laptop over the J-Cloud relay when there is no tunnel URL.
    # Its task intentionally lives outside `pending`: server exits
    # must stay driven by the uvicorn servers only.
    try:
        from relay_client import start_relay_client

        relay_device_id = get_or_create_device_id()

        if not relay_device_id:
            logger.error(
                "Relay client not started: no verifiable laptop device identity."
            )
        else:
            start_relay_client(
                backend_url=ONLINE_BACKEND_URL,
                get_access_token=lambda: _online_user_token,
                refresh_access_token=refresh_online_access_token,
                get_device_id=lambda: relay_device_id,
                local_port=8000,
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("Relay client failed to start: %s", exc)

    while pending:
        done, _ = await asyncio.wait(list(pending), return_when=asyncio.FIRST_COMPLETED)

        stop_all = False

        for task in done:
            server = pending.pop(task)

            if server is main_server or server.started:
                stop_all = True

        if stop_all:
            for server in pending.values():
                server.should_exit = True

            if pending:
                await asyncio.wait(list(pending))

            return


# =========================================================
# Start Server
# =========================================================


def _build_uvicorn_servers(run_startup: bool):
    """The HTTP (and optional HTTPS) servers with the usual settings.

    Only the first build runs the FastAPI startup events. A tray restart
    keeps the tunnel, tray icon and background workers running, so those
    one-time steps must not run twice.
    """

    import uvicorn

    lifespan = "on" if run_startup else "off"

    servers = [
        (
            uvicorn.Server(
                uvicorn.Config(
                    app,
                    host=HTTP_BIND_HOST,
                    port=8000,
                    lifespan=lifespan,
                    reload=False,
                    # D56: keep idle keep-alive connections open longer
                    # than the phone's connection pool reuses them for,
                    # so the app stops hitting "Connection closed before
                    # full header was received" when the 5s default
                    # keep-alive window races a re-used connection.
                    timeout_keep_alive=90,
                )
            ),
            "HTTP on port 8000",
        )
    ]

    if _lan_cert_sha256:
        servers.append(
            (
                uvicorn.Server(
                    uvicorn.Config(
                        app,
                        host="0.0.0.0",
                        port=LAN_HTTPS_PORT,
                        ssl_certfile=LAN_CERT_FILE,
                        ssl_keyfile=LAN_KEY_FILE,
                        # Startup steps (tunnel, tray, banner) run once,
                        # in the HTTP server.
                        lifespan="off",
                        reload=False,
                        # D56: same rationale as the HTTP server above -
                        # a re-used pooled connection must not be closed
                        # by the server mid-request.
                        timeout_keep_alive=90,
                    )
                ),
                f"HTTPS on port {LAN_HTTPS_PORT}",
            )
        )

    return servers


def _serve_forever() -> None:
    """Serve, then serve again after a tray restart, in this process.

    A restart stops the old uvicorn servers gracefully, stops the tunnel,
    starts a fresh tunnel, and serves again with the same configuration.
    The process, the tray icon and the Windows runner are untouched, so
    no second server can ever be started.
    """

    import asyncio

    def _publish(servers) -> None:

        with _SERVERS_LOCK:
            _active_servers[:] = [server for server, _label in servers]

    def _clear() -> None:

        with _SERVERS_LOCK:
            _active_servers.clear()

    def _start_tunnel() -> None:

        _start_tunnel_after_restart()

    def _log_restart(message: str) -> None:

        logger.info(message)
        _write_restart_log(message)

    run_server_loop(
        build_servers=_build_uvicorn_servers,
        serve=lambda servers: asyncio.run(_serve_all(servers)),
        publish_servers=_publish,
        clear_servers=_clear,
        restart_pending=_restart_pending,
        start_tunnel=_start_tunnel,
        stop_tunnel=stop_cloudflare_tunnel,
        verify_restart=_verify_restart,
        run_in_background=lambda target: threading.Thread(
            target=target, daemon=True
        ).start(),
        log=_log_restart,
    )


if __name__ == "__main__":

    # One server per Windows session: the sign-in task and a manual
    # launch (or the installer's Finish page) must not run two copies.
    if not _acquire_single_instance_lock():

        logger.info("Another J-Cloud server is already running; exiting.")

        sys.exit(0)

    print()

    print("================================")

    # S9 Stage 3: pairing uses a check code made per request.
    print("To pair a phone: in the J-Cloud app tap Start pairing.")

    print("The check code appears in a pop-up and in the tray.")

    print("================================")

    print()

    # S9: the laptop's own key and certificate for same-Wi-Fi HTTPS.
    init_lan_certificate()

    # Keep the subscription cache and access token warm off the request
    # path, so a download does not spend the phone's head-timeout budget
    # discovering a cold cache. Daemon: process exit does not wait for it.
    OnlineCacheWarmer().start()

    _serve_forever()
