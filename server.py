import os
import shutil
import socket
import hashlib
import secrets
import subprocess
import threading
import re
import uuid
import atexit
import logging
import logging.handlers
import sys
import threading

from datetime import datetime, timedelta
from typing import List, Optional

import requests

from fastapi import (
    FastAPI,
    HTTPException,
    UploadFile,
    File,
    Query,
    Depends,
    Header,
    Request,
)

from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware

from pydantic import BaseModel

from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Boolean,
    DateTime,
    ForeignKey,
)

from sqlalchemy.orm import (
    declarative_base,
    sessionmaker,
    Session,
    relationship,
)

from PIL import Image, ImageDraw

import pystray


# =========================================================
# App Directory Resolution
# =========================================================

# Works both as a script and a packaged executable.
def _get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)

    return os.path.dirname(
        os.path.abspath(__file__)
    )


APP_DIR = _get_app_dir()


# =========================================================
# Logging Setup
# =========================================================

LOG_DIR = os.path.join(
    APP_DIR,
    "logs"
)

os.makedirs(
    LOG_DIR,
    exist_ok=True
)

LOG_FILE = os.path.join(
    LOG_DIR,
    "j_cloud_server.log"
)

logger = logging.getLogger("j_cloud")

logger.setLevel(
    logging.INFO
)

_console_handler = logging.StreamHandler()

_console_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        "%H:%M:%S"
    )
)

_file_handler = logging.handlers.RotatingFileHandler(
    LOG_FILE,
    maxBytes=5 * 1024 * 1024,
    backupCount=3,
    encoding="utf-8"
)

_file_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s"
    )
)

logger.addHandler(
    _console_handler
)

logger.addHandler(
    _file_handler
)

logger.propagate = False


# =========================================================
# Pairing Code
# =========================================================

PAIRING_CODE_TTL = timedelta(
    minutes=5
)

_pairing_code = (
    f"{secrets.randbelow(1_000_000):06d}"
)

_pairing_code_expires_at = (
    datetime.utcnow()
    + PAIRING_CODE_TTL
)


# =========================================================
# Database Setup
# =========================================================

DATABASE_URL = (
    f"sqlite:///{os.path.join(APP_DIR, 'j_cloud.db')}"
)

engine = create_engine(
    DATABASE_URL,
    connect_args={
        "check_same_thread": False
    }
)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)

Base = declarative_base()


# =========================================================
# Database Models
# =========================================================

class UserModel(Base):
    __tablename__ = "users"

    id = Column(
        Integer,
        primary_key=True,
        index=True
    )

    username = Column(
        String,
        unique=True,
        index=True,
        nullable=False
    )

    password_hash = Column(
        String,
        nullable=False
    )

    password_salt = Column(
        String,
        nullable=False
    )

    created_at = Column(
        DateTime,
        default=datetime.utcnow
    )

    devices = relationship(
        "DeviceModel",
        back_populates="owner"
    )

    sessions = relationship(
        "SessionModel",
        back_populates="user"
    )


class DeviceModel(Base):
    __tablename__ = "devices"

    id = Column(
        Integer,
        primary_key=True,
        index=True
    )

    device_name = Column(
        String,
        nullable=False
    )

    device_token = Column(
        String,
        unique=True,
        index=True,
        nullable=False
    )

    is_active = Column(
        Boolean,
        default=True
    )

    created_at = Column(
        DateTime,
        default=datetime.utcnow
    )

    user_id = Column(
        Integer,
        ForeignKey("users.id")
    )

    owner = relationship(
        "UserModel",
        back_populates="devices"
    )


class SessionModel(Base):
    __tablename__ = "sessions"

    id = Column(
        Integer,
        primary_key=True,
        index=True
    )

    token = Column(
        String,
        unique=True,
        index=True,
        nullable=False
    )

    user_id = Column(
        Integer,
        ForeignKey("users.id")
    )

    device_id = Column(
        Integer,
        ForeignKey("devices.id"),
        nullable=True
    )

    created_at = Column(
        DateTime,
        default=datetime.utcnow
    )

    expires_at = Column(
        DateTime,
        nullable=False
    )

    user = relationship(
        "UserModel",
        back_populates="sessions"
    )


class AllowedFolderModel(Base):
    __tablename__ = "allowed_folders"

    id = Column(
        Integer,
        primary_key=True,
        index=True
    )

    folder_alias = Column(
        String,
        nullable=False
    )

    absolute_path = Column(
        String,
        unique=True,
        nullable=False
    )

    is_active = Column(
        Boolean,
        default=True
    )


Base.metadata.create_all(
    bind=engine
)


def get_db():
    db = SessionLocal()

    try:
        yield db

    finally:
        db.close()


# =========================================================
# FastAPI App Configuration
# =========================================================

app = FastAPI(
    title="J-Cloud Server",
    description=(
        "Local self-hosted server with database "
        "management for personal cloud storage"
    ),
    version="0.7.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)


# =========================================================
# Local IP
# =========================================================

def get_local_ip() -> str:
    try:
        s = socket.socket(
            socket.AF_INET,
            socket.SOCK_DGRAM
        )

        s.connect(
            ("8.8.8.8", 80)
        )

        ip = s.getsockname()[0]

        s.close()

        return ip

    except Exception:
        return "127.0.0.1"


# =========================================================
# Password Hashing
# =========================================================

def _hash_password(
    password: str,
    salt: str
) -> str:

    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        200_000
    ).hex()


def _make_salt() -> str:
    return secrets.token_hex(16)


def verify_password(
    password: str,
    salt: str,
    expected_hash: str
) -> bool:

    return secrets.compare_digest(
        _hash_password(
            password,
            salt
        ),
        expected_hash
    )


# =========================================================
# Pairing Code Management
# =========================================================

PAIRING_MAX_ATTEMPTS = 5

PAIRING_LOCKOUT_DURATION = timedelta(
    minutes=2
)

_pairing_failed_attempts = 0

_pairing_locked_until = None

_pairing_security_lock = threading.Lock()


def get_pairing_code():
    global _pairing_code
    global _pairing_code_expires_at

    now = datetime.utcnow()

    if now >= _pairing_code_expires_at:

        _pairing_code = (
            f"{secrets.randbelow(1_000_000):06d}"
        )

        _pairing_code_expires_at = (
            now + PAIRING_CODE_TTL
        )

    return _pairing_code


def check_pairing_attempt(
    pairing_code: str
):
    global _pairing_failed_attempts
    global _pairing_locked_until

    with _pairing_security_lock:

        now = datetime.utcnow()

        # -------------------------------------------------
        # Check active lockout
        # -------------------------------------------------

        if (
            _pairing_locked_until is not None
            and now < _pairing_locked_until
        ):

            remaining_seconds = max(
                1,
                int(
                    (
                        _pairing_locked_until
                        - now
                    ).total_seconds()
                )
            )

            raise HTTPException(
                status_code=429,
                detail=(
                    "Too many failed pairing attempts. "
                    f"Try again in about "
                    f"{remaining_seconds} seconds."
                )
            )

        # -------------------------------------------------
        # Reset expired lockout
        # -------------------------------------------------

        if (
            _pairing_locked_until is not None
            and now >= _pairing_locked_until
        ):

            _pairing_failed_attempts = 0

            _pairing_locked_until = None

        # -------------------------------------------------
        # Get current pairing code
        # -------------------------------------------------

        current_code = get_pairing_code()

        # -------------------------------------------------
        # Correct code
        # -------------------------------------------------

        if secrets.compare_digest(
            pairing_code,
            current_code
        ):

            _pairing_failed_attempts = 0

            logger.info(
                "Valid pairing code submitted."
            )

            return

        # -------------------------------------------------
        # Wrong code
        # -------------------------------------------------

        _pairing_failed_attempts += 1

        logger.warning(
            "Failed pairing-code attempt (%s/%s).",
            _pairing_failed_attempts,
            PAIRING_MAX_ATTEMPTS
        )

        # -------------------------------------------------
        # Lock after too many failures
        # -------------------------------------------------

        if (
            _pairing_failed_attempts
            >= PAIRING_MAX_ATTEMPTS
        ):

            _pairing_locked_until = (
                now
                + PAIRING_LOCKOUT_DURATION
            )

            _pairing_failed_attempts = 0

            logger.warning(
                "Pairing temporarily locked after "
                "too many failed attempts."
            )

            raise HTTPException(
                status_code=429,
                detail=(
                    "Too many failed pairing attempts. "
                    "Pairing is temporarily locked "
                    "for 2 minutes."
                )
            )

        raise HTTPException(
            status_code=400,
            detail="Invalid pairing code"
        )


# =========================================================
# Device Pairing
# =========================================================

def try_pair_device(
    db: Session,
    user: UserModel,
    device_name: Optional[str],
    device_token: Optional[str]
) -> Optional[DeviceModel]:

    """
    Binds a device token to a user.

    Returns the DeviceModel so that the session
    can be linked to the device and later revoked.
    """

    if not device_token:
        return None

    existing = (
        db.query(DeviceModel)
        .filter(
            DeviceModel.device_token
            == device_token
        )
        .first()
    )

    # -----------------------------------------------------
    # New device
    # -----------------------------------------------------

    if existing is None:

        new_device = DeviceModel(
            device_name=(
                device_name
                or "Unnamed device"
            ),
            device_token=device_token,
            user_id=user.id,
        )

        db.add(
            new_device
        )

        db.commit()

        db.refresh(
            new_device
        )

        logger.info(
            "New device paired: '%s' for user '%s'",
            new_device.device_name,
            user.username
        )

        return new_device

    # -----------------------------------------------------
    # Device belongs to another account
    # -----------------------------------------------------

    if existing.user_id != user.id:

        logger.warning(
            "Device token reuse across accounts blocked "
            "(device_id=%s).",
            existing.id
        )

        raise HTTPException(
            status_code=403,
            detail=(
                "This device is already paired "
                "to a different account."
            )
        )

    # -----------------------------------------------------
    # Device was revoked
    # -----------------------------------------------------

    if not existing.is_active:

        logger.warning(
            "Login blocked for revoked device_id=%s, "
            "user='%s'",
            existing.id,
            user.username
        )

        raise HTTPException(
            status_code=403,
            detail=(
                "This device has been removed "
                "and can no longer sign in."
            )
        )

    # -----------------------------------------------------
    # Update device name if necessary
    # -----------------------------------------------------

    if (
        device_name
        and existing.device_name != device_name
    ):

        existing.device_name = device_name

        db.commit()

    return existing


# =========================================================
# Session Tokens
# =========================================================

SESSION_LIFETIME = timedelta(
    days=30
)


def issue_session(
    db: Session,
    user_id: int,
    device_id: Optional[int] = None
) -> str:

    token = secrets.token_urlsafe(32)

    session = SessionModel(
        token=token,
        user_id=user_id,
        device_id=device_id,
        expires_at=(
            datetime.utcnow()
            + SESSION_LIFETIME
        ),
    )

    db.add(
        session
    )

    db.commit()

    return token


def require_auth(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
) -> UserModel:

    if (
        not authorization
        or not authorization.startswith("Bearer ")
    ):

        raise HTTPException(
            status_code=401,
            detail=(
                "Missing or malformed "
                "Authorization header."
            )
        )

    token = (
        authorization
        .removeprefix("Bearer ")
        .strip()
    )

    session = (
        db.query(SessionModel)
        .filter(
            SessionModel.token == token
        )
        .first()
    )

    if not session:

        logger.warning(
            "Rejected request with "
            "invalid/unknown token."
        )

        raise HTTPException(
            status_code=401,
            detail=(
                "Invalid or expired "
                "session token."
            )
        )

    # -----------------------------------------------------
    # Session expiration
    # -----------------------------------------------------

    if (
        session.expires_at
        < datetime.utcnow()
    ):

        db.delete(
            session
        )

        db.commit()

        logger.info(
            "Session expired for user_id=%s",
            session.user_id
        )

        raise HTTPException(
            status_code=401,
            detail=(
                "Session expired. "
                "Please log in again."
            )
        )

    # -----------------------------------------------------
    # Device revocation check
    # -----------------------------------------------------

    if session.device_id is not None:

        device = (
            db.query(DeviceModel)
            .filter(
                DeviceModel.id
                == session.device_id
            )
            .first()
        )

        if (
            device is None
            or not device.is_active
        ):

            logger.warning(
                "Rejected session for revoked "
                "or missing device_id=%s",
                session.device_id
            )

            db.delete(
                session
            )

            db.commit()

            raise HTTPException(
                status_code=401,
                detail=(
                    "This device has been revoked. "
                    "Please pair the laptop again."
                )
            )

    # -----------------------------------------------------
    # Find session user
    # -----------------------------------------------------

    user = (
        db.query(UserModel)
        .filter(
            UserModel.id
            == session.user_id
        )
        .first()
    )

    if not user:

        raise HTTPException(
            status_code=401,
            detail=(
                "Session user no longer exists."
            )
        )

    return user

def is_remote_cloudflare_request(request: Request) -> bool:
    """
    Returns True when the request appears to have come
    through the Cloudflare Quick Tunnel.
    """

    return bool(
        request.headers.get("CF-Ray")
        or request.headers.get("CF-Connecting-IP")
    )

# =========================================================
# Cloudflare Quick Tunnel Manager
# =========================================================

CLOUDFLARED_BINARY = "cloudflared"

_tunnel_process: subprocess.Popen | None = None

_tunnel_url: str | None = None
_online_user_token: str | None = None

ONLINE_TOKEN_FILE = os.path.join(
    os.path.dirname(__file__),
    ".online_user_token"
)

def save_online_user_token(token: str):
    try:
        with open(ONLINE_TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(token)

        logger.info("Online user token saved successfully.")

    except Exception as e:
        logger.error(
            "Failed to save online user token: %s",
            e
        )


def load_online_user_token():
    global _online_user_token

    try:
        if os.path.exists(ONLINE_TOKEN_FILE):

            with open(
                ONLINE_TOKEN_FILE,
                "r",
                encoding="utf-8"
            ) as f:
                token = f.read().strip()

            if token:
                _online_user_token = token

                logger.info(
                    "Online user token restored successfully."
                )

                return True

    except Exception as e:
        logger.error(
            "Failed to load online user token: %s",
            e
        )

    return False

_tunnel_url_lock = threading.Lock()

# Correct Cloudflare Quick Tunnel URL pattern.
TUNNEL_URL_PATTERN = re.compile(
    r"https://[a-zA-Z0-9-]+\.trycloudflare\.com"
)


def get_tunnel_url() -> str | None:

    with _tunnel_url_lock:
        return _tunnel_url

def _set_tunnel_url(
    url: str
):

    global _tunnel_url

    with _tunnel_url_lock:
        _tunnel_url = url

    logger.info(
        "Cloudflare Quick Tunnel active: %s",
        url
    )

    # -----------------------------------------------------
    # Automatically register the new tunnel URL online
    # -----------------------------------------------------

    if _online_user_token:

        threading.Thread(
            target=register_with_online_backend,
            args=(_online_user_token, url),
            daemon=True
        ).start()

        logger.info(
            "Tunnel URL sent to Online Control Backend."
        )

    else:

        logger.info(
            "No online user token available yet. "
            "Tunnel URL will be registered after pairing."
        )


def _read_cloudflared_output(
    process: subprocess.Popen
):

    if process.stderr is None:
        return

    for line in iter(
        process.stderr.readline,
        ""
    ):

        if not line:
            break

        line = line.strip()

        if line:

            logger.debug(
                "[cloudflared] %s",
                line
            )

        if get_tunnel_url() is None:

            match = (
                TUNNEL_URL_PATTERN.search(
                    line
                )
            )

            if match:

                _set_tunnel_url(
                    match.group(0)
                )


def start_cloudflare_tunnel(
    local_port: int,
    binary_path: str = CLOUDFLARED_BINARY
):

    global _tunnel_process

    if _tunnel_process is not None:
        return

    try:

        _tunnel_process = subprocess.Popen(
            [
                binary_path,
                "tunnel",
                "--url",
                f"http://localhost:{local_port}"
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    except FileNotFoundError:

        logger.warning(
            "cloudflared binary not found on PATH. "
            "Remote access via Quick Tunnel is "
            "disabled for this session."
        )

        return

    threading.Thread(
        target=_read_cloudflared_output,
        args=(_tunnel_process,),
        daemon=True
    ).start()

    atexit.register(
        stop_cloudflare_tunnel
    )

    logger.info(
        "cloudflared tunnel process started "
        "(pid=%s)",
        _tunnel_process.pid
    )


def stop_cloudflare_tunnel():

    global _tunnel_process

    if (
        _tunnel_process is not None
        and _tunnel_process.poll() is None
    ):

        _tunnel_process.terminate()

        logger.info(
            "cloudflared tunnel process terminated."
        )

    _tunnel_process = None


# =========================================================
# System Tray
# =========================================================

_tray_icon: pystray.Icon | None = None


def _make_tray_image() -> Image.Image:

    size = 64

    image = Image.new(
        "RGBA",
        (size, size),
        (0, 0, 0, 0)
    )

    draw = ImageDraw.Draw(
        image
    )

    draw.ellipse(
        (
            4,
            4,
            size - 4,
            size - 4
        ),
        fill=(
            255,
            214,
            10,
            255
        )
    )

    return image


def _tray_status_text() -> str:

    tunnel = get_tunnel_url()

    lines = [
        f"Local: http://{get_local_ip()}:8000"
    ]

    lines.append(
        (
            f"Remote: {tunnel}"
            if tunnel
            else "Remote: not ready yet"
        )
    )

    return "\n".join(
        lines
    )


def _on_tray_open_logs(
    icon,
    item
):

    try:

        os.startfile(
            LOG_DIR
        )

    except Exception as e:

        logger.error(
            "Could not open log folder: %s",
            e
        )


def _on_tray_copy_tunnel_url(
    icon,
    item
):

    tunnel = get_tunnel_url()

    if tunnel:

        try:

            import subprocess as sp

            sp.run(
                ["clip"],
                input=tunnel.encode(
                    "utf-8"
                ),
                check=True
            )

            logger.info(
                "Tunnel URL copied to clipboard."
            )

        except Exception as e:

            logger.error(
                "Could not copy tunnel URL "
                "to clipboard: %s",
                e
            )


def _on_tray_quit(
    icon,
    item
):

    logger.info(
        "Quit requested from system tray."
    )

    stop_cloudflare_tunnel()

    icon.stop()

    os._exit(0)


def start_tray_icon():

    global _tray_icon

    menu = pystray.Menu(

        pystray.MenuItem(
            lambda item:
                _tray_status_text(),
            None,
            enabled=False
        ),

        pystray.Menu.SEPARATOR,

        pystray.MenuItem(
            "Copy remote URL",
            _on_tray_copy_tunnel_url
        ),

        pystray.MenuItem(
            "Open logs folder",
            _on_tray_open_logs
        ),

        pystray.Menu.SEPARATOR,

        pystray.MenuItem(
            "Quit J-Cloud Server",
            _on_tray_quit
        ),
    )

    _tray_icon = pystray.Icon(
        "j_cloud",
        _make_tray_image(),
        "J-Cloud Server",
        menu
    )

    threading.Thread(
        target=_tray_icon.run,
        daemon=True
    ).start()

    logger.info(
        "System tray icon started."
    )


# =========================================================
# Startup
# =========================================================

@app.on_event("startup")
def startup_db_seed():

    db = SessionLocal()

    try:

        existing_folders = (
            db.query(
                AllowedFolderModel
            ).count()
        )

        if existing_folders == 0:

            user_home = (
                os.path.expanduser("~")
            )

            if os.path.exists(
                user_home
            ):

                default_folder = (
                    AllowedFolderModel(
                        folder_alias="Home Directory",
                        absolute_path=os.path.realpath(
                            user_home
                        )
                    )
                )

                db.add(
                    default_folder
                )

                db.commit()

                logger.info(
                    "Seeded default allowed folder: %s",
                    default_folder.absolute_path
                )

    finally:

        db.close()


@app.on_event("startup")
def startup_cloudflare_tunnel():

    start_cloudflare_tunnel(
        local_port=8000
    )


@app.on_event("startup")
def startup_log_banner():

    logger.info(
        "=" * 50
    )

    logger.info(
        "J-Cloud Server starting — version 0.7.0"
    )

    logger.info(
        "Local network address: http://%s:8000",
        get_local_ip()
    )

    logger.info(
        "Log file: %s",
        LOG_FILE
    )

    logger.info(
        "=" * 50
    )

    start_tray_icon()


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


class RenameRequest(BaseModel):

    old_path: str

    new_name: str


class DeleteRequest(BaseModel):

    target_path: str


class CreateFolderRequest(BaseModel):

    parent_directory: Optional[str] = None

    folder_name: str


# =========================================================
# System & Setup Endpoints
# =========================================================
@app.get("/")
def root(
    current_user: dict = Depends(require_auth)
):

    return {
        "status": "online"
    }
@app.get("/api/v1/system/tunnel-url")
def get_tunnel_url_endpoint(
    current_user: dict = Depends(require_auth)
):

    return {
        "tunnel_url": get_tunnel_url()
    }

@app.get("/api/v1/storage")
def get_storage_info(
    current_user: UserModel = Depends(
        require_auth
    )
):

    root_drive = (
        "C:\\"
        if os.name == "nt"
        else "/"
    )

    total, used, free = shutil.disk_usage(
        root_drive
    )

    return {
        "used_bytes": used,
        "total_bytes": total,
        "free_bytes": free,
        "used_gb": round(
            used / (1024 ** 3),
            2
        ),
        "total_gb": round(
            total / (1024 ** 3),
            2
        )
    }


# =========================================================
# Online Backend Registration & Pairing Config
# =========================================================

ONLINE_BACKEND_URL = os.getenv(
    "ONLINE_BACKEND_URL",
    "http://localhost:9000"
)

_subscription_cache = {
    "plan": "LOCKED",
    "status": "inactive",
    "checked_at": 0,
}

        


def get_online_subscription_status(force=False, fail_closed=False):
    global _subscription_cache

    # No online account yet
    if not _online_user_token:
        return {
            "plan": "LOCKED",
            "status": "inactive",
        }

    # Use cached result for 5 minutes unless forced
    import time

    now = time.time()

    if (
        not force
        and now - _subscription_cache["checked_at"] < 300
    ):
        if fail_closed:
           return {
        "plan": "LOCKED",
        "status": "inactive",
    }    
        return {
            "plan": _subscription_cache["plan"],
            "status": _subscription_cache["status"],
        }

    try:
        response = requests.get(
            f"{ONLINE_BACKEND_URL}/api/v1/subscriptions/status",
            headers={
                "Authorization": f"Bearer {_online_user_token}"
            },
            timeout=5,
        )

        if response.status_code != 200:
            logger.warning(
                "Subscription check failed: HTTP %s",
                response.status_code,
            )

            # Keep the last known subscription
            return {
                "plan": _subscription_cache["plan"],
                "status": _subscription_cache["status"],
            }

        data = response.json()

        plan = str(
            data.get("plan", "LOCKED")
        ).upper()

        status = str(
            data.get("status", "inactive")
        ).lower()

        _subscription_cache = {
            "plan": plan,
            "status": status,
            "checked_at": now,
        }

        logger.info(
            "MY CLOUD SUBSCRIPTION: %s / %s",
            plan,
            status,
        )

        return {
            "plan": plan,
            "status": status,
        }

    except requests.RequestException as e:
        logger.warning(
            "Subscription check unavailable: %s",
            e,
        )
        
        if fail_closed:
          return {
        "plan": "LOCKED",
        "status": "inactive",
    }

        # Keep last known entitlement so Basic local
        # access doesn't suddenly stop because of internet issues.
        return {
            "plan": _subscription_cache["plan"],
            "status": _subscription_cache["status"],
        }

def require_subscription_access(
    request: Request,
    current_user: UserModel = Depends(require_auth)
) -> UserModel:

    # Normal check:
    # Local access can use the existing subscription-cache behavior.
    subscription = get_online_subscription_status()

    # Remote Cloudflare access:
    # Always perform a fresh check and fail closed if the
    # Online Backend cannot verify the subscription.
    if is_remote_cloudflare_request(request):

        subscription = get_online_subscription_status(
            force=True,
            fail_closed=True,
        )

        if (
            subscription["plan"] != "PREMIUM"
            or subscription["status"] != "active"
        ):
            logger.warning(
                "Blocked remote access for user '%s': subscription=%s/%s",
                current_user.username,
                subscription["plan"],
                subscription["status"],
            )

            raise HTTPException(
                status_code=403,
                detail=(
                    "Premium subscription is required "
                    "for remote access."
                ),
            )

    plan = subscription["plan"]
    status = subscription["status"]

    if (
        plan not in ("BASIC", "PREMIUM")
        or status != "active"
    ):
        logger.warning(
            "Blocked file access for user '%s': "
            "subscription=%s/%s",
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

def require_premium_access(current_user: UserModel = Depends(require_auth)) -> UserModel:
    subscription = get_online_subscription_status()

    if (
        subscription["plan"] != "PREMIUM"
        or subscription["status"] != "active"
    ):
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

@app.get("/api/v1/test/usage")
def test_usage(
    current_user: UserModel = Depends(require_auth)
):
    return consume_online_usage("upload")

def consume_online_usage(operation: str):
    """
    Ask the Online Backend for permission to perform
    an upload or download.

    Premium:
        Unlimited — allowed immediately.

    Basic:
        Online Backend checks and consumes one daily allowance.

    Locked:
        Blocked.
    """

    operation = operation.strip().lower()

    if operation not in ("upload", "download"):
        raise HTTPException(
            status_code=400,
            detail="Invalid usage operation."
        )

    # No online account/token
    if not _online_user_token:
        raise HTTPException(
            status_code=403,
            detail="Online account authentication required."
        )

    # Check current subscription
    subscription = get_online_subscription_status()

    plan = subscription["plan"]
    status = subscription["status"]

    # Locked users cannot perform file operations
    if plan == "LOCKED" or status != "active":
        raise HTTPException(
            status_code=403,
            detail="An active subscription is required."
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
                timeout=5,
            )

        except requests.RequestException as e:
            logger.error(
                "Usage check unavailable: %s",
                e,
            )

            # Fail closed so Basic users cannot bypass
            # the daily limit if the Online Backend is down.
            raise HTTPException(
                status_code=503,
                detail=(
                    "Unable to verify usage limit. "
                    "Please try again later."
                ),
            )

        if response.status_code == 200:
            data = response.json()

            logger.info(
                "MY CLOUD USAGE ALLOWED: %s / %s",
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

            logger.warning(
                "MY CLOUD USAGE LIMIT REACHED: %s",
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

        raise HTTPException(
            status_code=503,
            detail="Unable to verify usage limit.",
        )

    raise HTTPException(
        status_code=403,
        detail="Invalid subscription plan."
    )
# =========================================================
# Unique Device Identifier
# =========================================================

DEVICE_ID_FILE = os.path.join(
    APP_DIR,
    "device_id.txt"
)


def get_or_create_device_id() -> str:

    if os.path.exists(
        DEVICE_ID_FILE
    ):

        with open(
            DEVICE_ID_FILE,
            "r",
            encoding="utf-8"
        ) as f:

            return f.read().strip()

    new_id = (
        f"laptop-{uuid.uuid4().hex[:8]}"
    )

    with open(
        DEVICE_ID_FILE,
        "w",
        encoding="utf-8"
    ) as f:

        f.write(
            new_id
        )

    return new_id


# =========================================================
# Online Backend Registration
# =========================================================

def register_with_online_backend(
    user_token: str,
    tunnel_url: str | None = None
):

    """
    Registers this local server instance
    with the central online backend.
    """

    device_id = (
        get_or_create_device_id()
    )

    device_name = (
        socket.gethostname()
    )

    local_ip = (
        get_local_ip()
    )

    url = (
        f"{ONLINE_BACKEND_URL}"
        "/api/v1/devices/register"
    )

    headers = {
        "Authorization":
            f"Bearer {user_token}"
    }

    payload = {
        "device_id": device_id,
        "device_name": device_name,
        "local_ip": local_ip,
        "tunnel_url": tunnel_url
    }

    try:

        res = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=5
        )

        if res.status_code == 200:

            logger.info(
                "Successfully registered device "
                "'%s' (%s) at %s with Online "
                "Control Backend.",
                device_name,
                device_id,
                local_ip
            )

        else:

            logger.warning(
                "Failed to register device: "
                "%s - %s",
                res.status_code,
                res.text
            )

    except Exception as e:

        logger.warning(
            "Could not reach Online Control "
            "Backend at %s: %s",
            ONLINE_BACKEND_URL,
            e
        )


# =========================================================
# Get Online User
# =========================================================

def get_online_user(
    user_token
):

    """
    Gets the online account associated
    with the JWT.
    """

    try:

        response = requests.get(
            f"{ONLINE_BACKEND_URL}"
            "/api/v1/auth/me",

            headers={
                "Authorization":
                    f"Bearer {user_token}"
            },

            timeout=10,
        )

        if response.status_code != 200:

            raise HTTPException(
                status_code=401,
                detail=(
                    "Invalid online "
                    "account token"
                ),
            )

        return response.json()

    except requests.RequestException:

        raise HTTPException(
            status_code=503,
            detail=(
                "Could not reach "
                "Online Backend"
            ),
        )


# =========================================================
# Local User Registration/Login
# =========================================================
@app.post("/api/v1/users/register")
def register_user():
    raise HTTPException(
        status_code=410,
        detail="Legacy local registration is disabled. Use online account registration and laptop pairing."
    )
# =========================================================
# Device Registration
# =========================================================

@app.post("/api/v1/devices/register")
def register_device(

    device: DeviceRegister,

    current_user: UserModel = Depends(
        require_auth
    ),

    db: Session = Depends(
        get_db
    ),

):

    """
    Manual re-registration/rename for an
    already-authenticated user.
    """

    paired = try_pair_device(
        db,
        current_user,
        device.device_name,
        device.device_token
    )

    return {
        "message":
            "Device registered successfully.",

        "device_id":
            paired.id
            if paired
            else None
    }


# =========================================================
# Startup Online Registration
# =========================================================

@app.on_event("startup")
def on_startup():

    logger.info(
        "My Cloud Local File Server "
        "is starting..."
    )
    
    load_online_user_token()

    online_token = os.getenv(
        "ONLINE_USER_TOKEN"
    )
    
    

    if online_token:

        register_with_online_backend(
            online_token
        )

    else:

        logger.info(
            "ONLINE_USER_TOKEN not set. "
            "Skipping automatic online "
            "registration on boot."
        )


# =========================================================
# Pairing
# =========================================================

class PairRequest(BaseModel):

    pairing_code: str

    user_token: str


def get_or_create_local_user(
    db: Session,
    online_user
):

    """
    Find or create the local user
    for an online account.
    """

    user = (
        db.query(UserModel)
        .filter(
            UserModel.username
            == online_user["username"]
        )
        .first()
    )

    if user:

        return user

    random_password = (
        secrets.token_urlsafe(32)
    )

    salt = _make_salt()

    user = UserModel(
        username=online_user["username"],

        password_hash=_hash_password(
            random_password,
            salt
        ),

        password_salt=salt,
    )

    db.add(
        user
    )

    db.commit()

    db.refresh(
        user
    )

    return user


# =========================================================
# Pair Device Endpoint
# =========================================================

@app.post("/api/v1/system/pair")
def pair_device(

    pair_req: PairRequest,

    db: Session = Depends(
        get_db
    ),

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
    """

    # -----------------------------------------------------
    # 1. Validate pairing code
    # -----------------------------------------------------

    check_pairing_attempt(
        pair_req.pairing_code
    )

    # -----------------------------------------------------
    # 2. Identify online account
    # -----------------------------------------------------

    online_user = get_online_user(
        pair_req.user_token
    )

    global _online_user_token
    _online_user_token = pair_req.user_token
    
    save_online_user_token(
    pair_req.user_token
)

    # -----------------------------------------------------
    # 3. Register laptop online
    # -----------------------------------------------------

    register_with_online_backend(
      pair_req.user_token,
      get_tunnel_url()
)
    # -----------------------------------------------------
    # 4. Create/find local user
    # -----------------------------------------------------

    local_user = (
        get_or_create_local_user(
            db,
            online_user
        )
    )

    # -----------------------------------------------------
    # 5. Create/find local DeviceModel
    #
    # IMPORTANT:
    #
    # The same stable laptop device ID used
    # by the online backend is used locally.
    #
    # This allows the session to be linked
    # to the device and therefore revoked.
    # -----------------------------------------------------

    local_device_id = (
        get_or_create_device_id()
    )

    local_device_name = (
        socket.gethostname()
    )

    device = try_pair_device(
        db,
        local_user,
        local_device_name,
        local_device_id
    )

    # -----------------------------------------------------
    # 6. Create local session linked to device
    # -----------------------------------------------------

    local_token = issue_session(
        db,
        local_user.id,
        device_id=device.id
    )

    logger.info(
        "Laptop successfully paired with "
        "online user '%s'.",
        online_user["username"]
    )

    # -----------------------------------------------------
    # 7. Return local session token
    # -----------------------------------------------------

    return {

        "status":
            "success",

        "message":
            "Laptop paired successfully",

        "local_token":
            local_token,

        "user":
            online_user,
    }


# =========================================================
# Devices
# =========================================================

@app.get("/api/v1/devices")
def list_devices(

    current_user: UserModel = Depends(
        require_auth
    ),

    db: Session = Depends(
        get_db
    )

):

    devices = (
        db.query(DeviceModel)
        .filter(
            DeviceModel.user_id
            == current_user.id
        )
        .all()
    )

    return [

        {
            "id": d.id,

            "device_name":
                d.device_name,

            "is_active":
                d.is_active,

            "paired_at": (
                d.created_at.isoformat()
                if d.created_at
                else None
            ),
        }

        for d in devices
    ]


# =========================================================
# Revoke Device
# =========================================================

@app.delete(
    "/api/v1/devices/{device_id}"
)
def revoke_device(

    device_id: int,

    current_user: UserModel = Depends(
        require_auth
    ),

    db: Session = Depends(
        get_db
    )

):

    device = (
        db.query(DeviceModel)
        .filter(
            DeviceModel.id
            == device_id,

            DeviceModel.user_id
            == current_user.id
        )
        .first()
    )

    if not device:

        raise HTTPException(
            status_code=404,
            detail="Device not found."
        )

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
        .filter(
            SessionModel.device_id
            == device.id
        )
        .delete(
            synchronize_session=False
        )
    )

    db.commit()

    logger.info(
        "Device revoked: '%s' (id=%s) "
        "for user '%s'",
        device.device_name,
        device.id,
        current_user.username
    )

    return {

        "status":
            "success",

        "message": (
            f"Device '{device.device_name}' "
            "has been signed out and blocked."
        )
    }


# =========================================================
# Canonical Path Security
# =========================================================

def _canonical_path(
    path: str
) -> str:

    """
    Converts a path into its canonical form.

    realpath() resolves symbolic links,
    junctions and similar filesystem
    redirections.

    normcase() makes comparisons
    case-insensitive on Windows.
    """

    return os.path.normcase(
        os.path.realpath(
            os.path.abspath(
                path
            )
        )
    )


# =========================================================
# Allowed Folders
# =========================================================

@app.post("/api/v1/folders/allow")
def allow_folder(

    folder: FolderAdd,

    current_user: UserModel = Depends(
        require_auth
    ),

    db: Session = Depends(
        get_db
    )

):

    # -----------------------------------------------------
    # Validate path exists
    # -----------------------------------------------------

    if (
        not os.path.exists(
            folder.absolute_path
        )
        or not os.path.isdir(
            folder.absolute_path
        )
    ):

        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid absolute path "
                "on server."
            )
        )

    # -----------------------------------------------------
    # Store canonical path
    # -----------------------------------------------------

    canonical_path = _canonical_path(
        folder.absolute_path
    )

    existing = (
        db.query(AllowedFolderModel)
        .filter(
            AllowedFolderModel.absolute_path
            == canonical_path
        )
        .first()
    )

    if existing:

        return {
            "message":
                "Folder is already allowed.",

            "folder_id":
                existing.id
        }

    new_folder = AllowedFolderModel(

        folder_alias=
            folder.folder_alias,

        absolute_path=
            canonical_path
    )

    db.add(
        new_folder
    )

    db.commit()

    db.refresh(
        new_folder
    )

    logger.info(
        "Folder allowed: '%s' -> %s",
        folder.folder_alias,
        new_folder.absolute_path
    )

    return {

        "message":
            "Folder added to allowed list.",

        "folder_id":
            new_folder.id
    }


# =========================================================
# List Allowed Folders
# =========================================================

@app.get("/api/v1/folders/allowed")
def list_allowed_folders(

    current_user: UserModel = Depends(
        require_auth
    ),

    db: Session = Depends(
        get_db
    )

):

    folders = (
        db.query(AllowedFolderModel)
        .filter(
            AllowedFolderModel.is_active
            == True
        )
        .all()
    )

    return [

        {
            "id":
                f.id,

            "alias":
                f.folder_alias,

            "path":
                f.absolute_path
        }

        for f in folders
    ]


# =========================================================
# Restricted File System Access
# =========================================================

def is_path_allowed(
    requested_path: str,
    db: Session
) -> bool:

    allowed_folders = (
        db.query(
            AllowedFolderModel
        )
        .filter(
            AllowedFolderModel.is_active
            == True
        )
        .all()
    )

    # -----------------------------------------------------
    # Resolve requested path canonically.
    # -----------------------------------------------------

    req_path_abs = _canonical_path(
        requested_path
    )

    # -----------------------------------------------------
    # Compare against every allowed root.
    # -----------------------------------------------------

    for folder in allowed_folders:

        allowed_abs = _canonical_path(
            folder.absolute_path
        )

        if (
            req_path_abs
            == allowed_abs
            or req_path_abs.startswith(
                allowed_abs + os.sep
            )
        ):

            return True

    return False


def get_default_allowed_path(
    db: Session
) -> str:

    allowed_folders = (
        db.query(
            AllowedFolderModel
        )
        .filter(
            AllowedFolderModel.is_active
            == True
        )
        .all()
    )

    if not allowed_folders:

        raise HTTPException(
            status_code=403,
            detail=(
                "No folders have been allowed "
                "by the server owner yet."
            )
        )

    return allowed_folders[0].absolute_path


# =========================================================
# Browse Files
# =========================================================

@app.get(
    "/api/v1/files/browse",
    response_model=DirectoryContents
)
def browse_files(

    directory_path: Optional[str] = Query(
        None
    ),

    current_user: UserModel = Depends(
        require_subscription_access
    ),
    
    db: Session = Depends(
        get_db
    )

):

    target_path = (
        directory_path
        or get_default_allowed_path(
            db
        )
    )

    # -----------------------------------------------------
    # Security check
    # -----------------------------------------------------

    if not is_path_allowed(
        target_path,
        db
    ):

        logger.warning(
            "Blocked browse attempt outside "
            "allowed folders: %s",
            target_path
        )

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: Directory is "
                "outside allowed folders."
            )
        )

    # -----------------------------------------------------
    # Validate directory
    # -----------------------------------------------------

    if (
        not os.path.exists(
            target_path
        )
        or not os.path.isdir(
            target_path
        )
    ):

        raise HTTPException(
            status_code=404,
            detail=(
                "Directory path does not exist."
            )
        )

    items = []

    try:

        with os.scandir(
            target_path
        ) as entries:

            for entry in entries:

                try:

                    stat_info = entry.stat(
                        follow_symlinks=False
                    )

                    modified_iso = (
                        datetime
                        .fromtimestamp(
                            stat_info.st_mtime
                        )
                        .isoformat()
                    )

                    items.append(
                        FileItem(

                            name=entry.name,

                            path=entry.path,

                            is_directory=
                                entry.is_dir(
                                    follow_symlinks=False
                                ),

                            size_bytes=(
                                stat_info.st_size
                                if not entry.is_dir(
                                    follow_symlinks=False
                                )
                                else 0
                            ),

                            modified_time=
                                modified_iso,
                        )
                    )

                except PermissionError:

                    continue

    except PermissionError:

        raise HTTPException(
            status_code=403,
            detail=(
                "Permission denied accessing "
                "this directory."
            )
        )

    # -----------------------------------------------------
    # Directories first, then files alphabetically.
    # -----------------------------------------------------

    items.sort(
        key=lambda x: (
            not x.is_directory,
            x.name.lower()
        )
    )

    return DirectoryContents(

        current_path=target_path,

        items=items
    )


# =========================================================
# Download File
# =========================================================

@app.get(
    "/api/v1/files/download"
)
def download_file(

    file_path: str = Query(...),

    current_user: UserModel = Depends(
        require_subscription_access
    ),
   

    db: Session = Depends(
        get_db
    )

):

    # -----------------------------------------------------
    # Security check
    # -----------------------------------------------------

    if not is_path_allowed(
        file_path,
        db
    ):

        logger.warning(
            "Blocked download attempt outside "
            "allowed folders: %s",
            file_path
        )

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: File is "
                "outside allowed folders."
            )
        )

    # -----------------------------------------------------
    # Validate file
    # -----------------------------------------------------

    if (
        not os.path.exists(
            file_path
        )
        or os.path.isdir(
            file_path
        )
    ):

        raise HTTPException(
            status_code=404,
            detail="File not found."
        )
        
            # -----------------------------------------------------
    # Check download usage
    # -----------------------------------------------------

    consume_online_usage("download")

    logger.info(
        "File downloaded: %s",
        file_path
    )

    return FileResponse(

        path=file_path,

        filename=os.path.basename(
            file_path
        ),

        media_type=
            "application/octet-stream"
    )


# =========================================================
# Upload File
# =========================================================

@app.post(
    "/api/v1/files/upload"
)
async def upload_file(

    destination_directory:
        Optional[str] = Query(None),

    file: UploadFile = File(...),

    current_user: UserModel = Depends(
        require_subscription_access
    ),

    db: Session = Depends(
        get_db
    )

):

    target_directory = (
        destination_directory
        or get_default_allowed_path(
            db
        )
    )

    # -----------------------------------------------------
    # Check destination directory
    # -----------------------------------------------------

    if not is_path_allowed(
        target_directory,
        db
    ):

        logger.warning(
            "Blocked upload attempt outside "
            "allowed folders: %s",
            target_directory
        )

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: Target directory "
                "is not allowed."
            )
        )

    # -----------------------------------------------------
    # Validate destination directory exists
    # -----------------------------------------------------

    if (
        not os.path.exists(
            target_directory
        )
        or not os.path.isdir(
            target_directory
        )
    ):

        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid destination "
                "directory path."
            )
        )

    # -----------------------------------------------------
    # SECURITY:
    # Strip directory information from
    # uploaded filename.
    # -----------------------------------------------------

    filename = os.path.basename(
        file.filename or ""
    )

    if (
        not filename
        or filename in (".", "..")
    ):

        raise HTTPException(
            status_code=400,
            detail="Invalid file name."
        )

    # -----------------------------------------------------
    # Build final destination
    # -----------------------------------------------------

    target_file_path = os.path.join(
        target_directory,
        filename
    )

    # -----------------------------------------------------
    # SECURITY:
    # Re-check final destination using
    # canonical path resolution.
    # -----------------------------------------------------

    if not is_path_allowed(
        target_file_path,
        db
    ):

        logger.warning(
            "Blocked upload attempt outside "
            "allowed folders: %s",
            target_file_path
        )

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: File path is "
                "outside allowed folders."
            )
        )
        
    consume_online_usage("upload")

    # -----------------------------------------------------
    # Save uploaded file
    # -----------------------------------------------------

    try:

        with open(
            target_file_path,
            "wb"
        ) as buffer:

            shutil.copyfileobj(
                file.file,
                buffer
            )

    except Exception as e:

        logger.error(
            "Upload failed for '%s': %s",
            target_file_path,
            e
        )

        raise HTTPException(
            status_code=500,
            detail=(
                f"Upload failed: {str(e)}"
            )
        )

    logger.info(
        "File uploaded: %s",
        target_file_path
    )

    return {

        "status":
            "success",

        "message":
            "File uploaded successfully.",

        "path":
            target_file_path
    }


# =========================================================
# Rename File
# =========================================================

@app.post(
    "/api/v1/files/rename"
)
def rename_file(

    req: RenameRequest,

    current_user: UserModel = Depends(
        require_subscription_access
    ),

    db: Session = Depends(
        get_db
    )

):

    # -----------------------------------------------------
    # Check old path
    # -----------------------------------------------------

    if not is_path_allowed(
        req.old_path,
        db
    ):

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: path is "
                "outside allowed folders."
            )
        )

    if not os.path.exists(
        req.old_path
    ):

        raise HTTPException(
            status_code=404,
            detail="Item not found."
        )

    # -----------------------------------------------------
    # Validate new name
    # -----------------------------------------------------

    if (
        os.sep in req.new_name
        or (
            os.altsep
            and os.altsep in req.new_name
        )
        or req.new_name in (
            "..",
            "."
        )
    ):

        raise HTTPException(
            status_code=400,
            detail="Invalid new name."
        )

    # -----------------------------------------------------
    # Build destination
    # -----------------------------------------------------

    parent_dir = os.path.dirname(
        req.old_path
    )

    new_path = os.path.join(
        parent_dir,
        req.new_name
    )

    # -----------------------------------------------------
    # SECURITY:
    # Check final rename destination.
    # -----------------------------------------------------

    if not is_path_allowed(
        new_path,
        db
    ):

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: destination "
                "is outside allowed folders."
            )
        )

    # -----------------------------------------------------
    # Prevent overwrite
    # -----------------------------------------------------

    if os.path.exists(
        new_path
    ):

        raise HTTPException(
            status_code=409,
            detail=(
                "An item with that name "
                "already exists."
            )
        )

    # -----------------------------------------------------
    # Rename
    # -----------------------------------------------------

    try:

        os.rename(
            req.old_path,
            new_path
        )

    except Exception as e:

        logger.error(
            "Rename failed '%s' -> '%s': %s",
            req.old_path,
            new_path,
            e
        )

        raise HTTPException(
            status_code=500,
            detail=(
                f"Rename failed: {str(e)}"
            )
        )

    logger.info(
        "Renamed '%s' -> '%s'",
        req.old_path,
        new_path
    )

    return {

        "status":
            "success",

        "new_path":
            new_path
    }


# =========================================================
# Delete File/Folder
# =========================================================

@app.delete(
    "/api/v1/files/delete"
)
def delete_file(

    req: DeleteRequest,

    current_user: UserModel = Depends(
        require_subscription_access
    ),

    db: Session = Depends(
        get_db
    )

):

    # -----------------------------------------------------
    # Security check
    # -----------------------------------------------------

    if not is_path_allowed(
        req.target_path,
        db
    ):

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: path is "
                "outside allowed folders."
            )
        )

    # -----------------------------------------------------
    # Check target exists
    # -----------------------------------------------------

    if not os.path.exists(
        req.target_path
    ):

        raise HTTPException(
            status_code=404,
            detail="Item not found."
        )

    # -----------------------------------------------------
    # Get allowed folders
    # -----------------------------------------------------

    allowed_folders = (
        db.query(
            AllowedFolderModel
        )
        .filter(
            AllowedFolderModel.is_active
            == True
        )
        .all()
    )

    # -----------------------------------------------------
    # SECURITY:
    # Compare canonical paths so a symlink
    # or junction cannot bypass root protection.
    # -----------------------------------------------------

    target_abs = _canonical_path(
        req.target_path
    )

    if any(
        _canonical_path(
            f.absolute_path
        )
        == target_abs

        for f in allowed_folders
    ):

        raise HTTPException(
            status_code=400,
            detail=(
                "Cannot delete a root "
                "allowed folder."
            )
        )

    # -----------------------------------------------------
    # Delete
    # -----------------------------------------------------

    try:

        if os.path.isdir(
            req.target_path
        ):

            shutil.rmtree(
                req.target_path
            )

        else:

            os.remove(
                req.target_path
            )

    except Exception as e:

        logger.error(
            "Delete failed for '%s': %s",
            req.target_path,
            e
        )

        raise HTTPException(
            status_code=500,
            detail=(
                f"Delete failed: {str(e)}"
            )
        )

    logger.info(
        "Deleted: %s",
        req.target_path
    )

    return {

        "status":
            "success",

        "message": (
            f"Deleted '{req.target_path}'."
        )
    }


# =========================================================
# Create Folder
# =========================================================

@app.post(
    "/api/v1/files/create-folder"
)
def create_folder(

    req: CreateFolderRequest,

    current_user: UserModel = Depends(
        require_premium_access
    ),

    db: Session = Depends(
        get_db
    )

):

    parent_directory = (
        req.parent_directory
        or get_default_allowed_path(
            db
        )
    )

    # -----------------------------------------------------
    # Check parent directory
    # -----------------------------------------------------

    if not is_path_allowed(
        parent_directory,
        db
    ):

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: parent "
                "directory is outside "
                "allowed folders."
            )
        )

    # -----------------------------------------------------
    # Validate parent exists
    # -----------------------------------------------------

    if (
        not os.path.exists(
            parent_directory
        )
        or not os.path.isdir(
            parent_directory
        )
    ):

        raise HTTPException(
            status_code=400,
            detail="Invalid parent directory."
        )

    # -----------------------------------------------------
    # Validate folder name
    # -----------------------------------------------------

    if (
        os.sep in req.folder_name
        or (
            os.altsep
            and os.altsep in req.folder_name
        )
        or req.folder_name in (
            "..",
            "."
        )
    ):

        raise HTTPException(
            status_code=400,
            detail="Invalid folder name."
        )

    # -----------------------------------------------------
    # Build final folder path
    # -----------------------------------------------------

    new_folder_path = os.path.join(
        parent_directory,
        req.folder_name
    )

    # -----------------------------------------------------
    # SECURITY:
    # Verify final destination is still
    # inside an allowed folder.
    # -----------------------------------------------------

    if not is_path_allowed(
        new_folder_path,
        db
    ):

        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: destination "
                "is outside allowed folders."
            )
        )

    # -----------------------------------------------------
    # Prevent duplicate
    # -----------------------------------------------------

    if os.path.exists(
        new_folder_path
    ):

        raise HTTPException(
            status_code=409,
            detail=(
                "A file or folder with that "
                "name already exists."
            )
        )

    # -----------------------------------------------------
    # Create folder
    # -----------------------------------------------------

    try:

        os.makedirs(
            new_folder_path
        )

    except Exception as e:

        logger.error(
            "Create folder failed for '%s': %s",
            new_folder_path,
            e
        )

        raise HTTPException(
            status_code=500,
            detail=(
                f"Could not create folder: {str(e)}"
            )
        )

    logger.info(
        "Folder created: %s",
        new_folder_path
    )

    return {

        "status":
            "success",

        "path":
            new_folder_path
    }


# =========================================================
# System Information
# =========================================================

@app.get(
    "/api/v1/system/info"
)
def get_system_info(

    current_user: UserModel = Depends(
        require_auth
    )

):

    return {

        "username":
            current_user.username,

        "laptop_name":
            socket.gethostname(),

        "os":
            os.name
    }

# ==============================
# MY CLOUD LAN DISCOVERY
# ==============================

DISCOVERY_PORT = 8765


def discovery_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(("0.0.0.0", DISCOVERY_PORT))

    logger.info(
        "My Cloud discovery listener started on UDP port %s",
        DISCOVERY_PORT
    )

    while True:
        try:
            data, address = sock.recvfrom(1024)

            message = data.decode("utf-8").strip()

            if message == "MY_CLOUD_DISCOVER":
                local_ip = get_local_ip()

                response = (
                    f"MY_CLOUD_SERVER|"
                    f"{local_ip}|"
                    f"8000"
                )

                sock.sendto(
                    response.encode("utf-8"),
                    address
                )

                logger.info(
                    "Discovery request from %s -> %s",
                    address[0],
                    response
                )

        except Exception as e:
            logger.error(
                "Discovery error: %s",
                e
            )


def start_discovery_listener():
    thread = threading.Thread(
        target=discovery_listener,
        daemon=True
    )

    thread.start()

start_discovery_listener()

# =========================================================
# Start Server
# =========================================================

if __name__ == "__main__":

    print()

    print(
        "================================"
    )

    print(
        f"MY CLOUD PAIRING CODE: "
        f"{get_pairing_code()}"
    )

    print(
        "Expires in 5 minutes"
    )

    print(
        "================================"
    )

    print()

    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        reload=False,
    )