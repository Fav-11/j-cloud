# online_backend.py

import datetime
import hashlib
import hmac
import logging
import os
import secrets
import token
from typing import Optional

import jwt
import psycopg
import requests
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Request,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row
from pydantic import BaseModel, EmailStr

# =========================================================
# Configuration
# =========================================================
logger = logging.getLogger(__name__)
SECRET_KEY = os.getenv("JWT_SECRET")

if not SECRET_KEY:
    raise RuntimeError("JWT_SECRET environment variable is required")

ALGORITHM = "HS256"

PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY")

if not PAYSTACK_SECRET_KEY:
    raise RuntimeError("PAYSTACK_SECRET_KEY environment variable is required")

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is required")


# =========================================================
# Subscription Plans
# =========================================================

BASIC_PRICE_NGN = 499
PREMIUM_PRICE_NGN = 999

BASIC_UPLOAD_LIMIT = 10
BASIC_DOWNLOAD_LIMIT = 10

BASIC_LAPTOP_LIMIT = 1


# =========================================================
# FastAPI Application
# =========================================================

app = FastAPI(
    title="My Cloud Online Control Backend",
    description=(
        "Centralized authentication, device pairing, "
        "subscription and Paystack service."
    ),
    version="1.0.0",
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# =========================================================
# Database
# =========================================================


def get_db():
    """
    Connect to the Supabase PostgreSQL database.
    """

    return psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    )


def init_db():
    """
    Create the required PostgreSQL tables if they do not exist.
    """

    with get_db() as conn:
        with conn.cursor() as cursor:

            # -------------------------------------------------
            # Users
            # -------------------------------------------------

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id BIGSERIAL PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    username TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """)

            # -------------------------------------------------
            # Devices
            # -------------------------------------------------

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS devices (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    device_id TEXT UNIQUE NOT NULL,
                    device_name TEXT NOT NULL,
                    local_ip TEXT,
                    tunnel_url TEXT,
                    status TEXT DEFAULT 'active',
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                    FOREIGN KEY (user_id)
                        REFERENCES users(id)
                        ON DELETE CASCADE
                )
                """)

            cursor.execute("""
    CREATE TABLE IF NOT EXISTS refresh_tokens (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL
            REFERENCES users(id)
            ON DELETE CASCADE,
        device_id TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        expires_at TIMESTAMP NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        revoked BOOLEAN NOT NULL DEFAULT FALSE
    )
    """)

            # -------------------------------------------------
            # Phone Sessions
            # -------------------------------------------------

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS phone_sessions (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL
                        REFERENCES users(id)
                        ON DELETE CASCADE,
                    token_hash TEXT NOT NULL UNIQUE,
                    expires_at TIMESTAMP NOT NULL,
                    created_at TIMESTAMP NOT NULL
                        DEFAULT CURRENT_TIMESTAMP,
                    revoked BOOLEAN NOT NULL DEFAULT FALSE
                )
                """)

            # -------------------------------------------------
            # Subscriptions
            # -------------------------------------------------

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT UNIQUE NOT NULL,

                    plan_name TEXT DEFAULT 'Locked',
                    status TEXT DEFAULT 'inactive',

                    basic_owned INTEGER DEFAULT 0,
                    basic_purchase_reference TEXT,
                    basic_purchased_at TIMESTAMP,

                    premium_active INTEGER DEFAULT 0,
                    premium_reference TEXT,
                    premium_started_at TIMESTAMP,
                    premium_expires_at TIMESTAMP,

                    upload_count INTEGER DEFAULT 0,
                    download_count INTEGER DEFAULT 0,
                    usage_date TEXT,

                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                    FOREIGN KEY (user_id)
                        REFERENCES users(id)
                        ON DELETE CASCADE
                )
                """)

            # -------------------------------------------------
            # Paystack Transactions
            # -------------------------------------------------

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS paystack_transactions (
                    id BIGSERIAL PRIMARY KEY,
                    reference TEXT UNIQUE NOT NULL,
                    user_id BIGINT NOT NULL,
                    plan_name TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    processed_at TIMESTAMP NOT NULL
                        DEFAULT CURRENT_TIMESTAMP,

                    FOREIGN KEY (user_id)
                        REFERENCES users(id)
                        ON DELETE CASCADE
                )
                """)

        conn.commit()


# Initialize database when application starts/imports.
init_db()


# =========================================================
# Pydantic Models
# =========================================================


class UserRegister(BaseModel):
    email: EmailStr
    username: str
    password: str


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class DeviceRegister(BaseModel):
    device_id: str
    device_name: str
    local_ip: Optional[str] = None
    tunnel_url: Optional[str] = None


class PaymentInit(BaseModel):
    plan_name: str


class UsageConsume(BaseModel):
    operation: str


# =========================================================
# Authentication
# =========================================================

security_scheme = HTTPBearer()
password_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """
    Existing password hashing method.

    SHA-256 is retained for compatibility with existing users.
    Password security can be upgraded later without breaking
    the current migration.
    """

    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def hash_password_argon2(password: str) -> str:
    return password_hasher.hash(password)


def verify_password_argon2(
    password: str,
    password_hash: str,
) -> bool:
    try:
        return password_hasher.verify(
            password_hash,
            password,
        )
    except (
        VerifyMismatchError,
        VerificationError,
    ):
        return False


def verify_password(
    password: str,
    stored_hash: str,
) -> bool:
    if stored_hash.startswith("$argon2"):
        return verify_password_argon2(
            password,
            stored_hash,
        )

    legacy_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()

    return hmac.compare_digest(
        stored_hash,
        legacy_hash,
    )


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_refresh_token(
    user_id: int,
    device_id: str,
) -> str:

    token = secrets.token_urlsafe(64)

    token_hash = hash_refresh_token(token)

    expires_at = datetime.datetime.utcnow() + datetime.timedelta(days=90)

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                INSERT INTO refresh_tokens (
                    user_id,
                    device_id,
                    token_hash,
                    expires_at
                )
                VALUES (%s, %s, %s, %s)
                """,
                (
                    user_id,
                    device_id,
                    token_hash,
                    expires_at,
                ),
            )

        conn.commit()

    return token


def create_phone_refresh_token(user_id: int) -> str:
    token = secrets.token_urlsafe(64)
    token_hash = hash_refresh_token(token)
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(days=90)

    with get_db() as db:
        with db.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO phone_sessions (
                    user_id, token_hash, expires_at
                )
                VALUES (%s, %s, %s)
                """,
                (user_id, token_hash, expires_at),
            )
        db.commit()

    return token


def create_jwt(data: dict) -> str:
    """
    Create a 30-day JWT.
    """

    payload = data.copy()

    payload["exp"] = datetime.datetime.utcnow() + datetime.timedelta(days=30)

    return jwt.encode(
        payload,
        SECRET_KEY,
        algorithm=ALGORITHM,
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
):
    """
    Validate the user's online JWT.
    """

    token = credentials.credentials

    try:
        payload = jwt.decode(
            token,
            SECRET_KEY,
            algorithms=[ALGORITHM],
        )

        return payload

    except jwt.PyJWTError:

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired or is invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )


# =========================================================
# Subscription Helpers
# =========================================================


def get_subscription_status(user_id: int):
    """
    Determine the user's current subscription.

    Priority:

        Premium
        ↓
        Basic
        ↓
        Locked

    If Premium expires and Basic was previously purchased,
    the account automatically falls back to Basic.
    """

    with get_db() as conn:
        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT
                    plan_name,
                    status,
                    basic_owned,
                    premium_active,
                    premium_expires_at
                FROM subscriptions
                WHERE user_id = %s
                """,
                (user_id,),
            )

            subscription = cursor.fetchone()

            if not subscription:
                return {
                    "plan": "Locked",
                    "status": "inactive",
                }

            premium_active = subscription["premium_active"] == 1

            basic_owned = subscription["basic_owned"] == 1

            # -------------------------------------------------
            # Check Premium expiry
            # -------------------------------------------------

            if premium_active:

                expires_at = subscription["premium_expires_at"]

                if expires_at:

                    if isinstance(
                        expires_at,
                        str,
                    ):
                        expiry = datetime.datetime.fromisoformat(expires_at)
                    else:
                        expiry = expires_at

                    now = datetime.datetime.utcnow()

                    if now >= expiry:

                        premium_active = False

                        new_plan = "Basic" if basic_owned else "Locked"

                        new_status = "active" if basic_owned else "inactive"

                        cursor.execute(
                            """
                            UPDATE subscriptions
                            SET
                                premium_active = 0,
                                plan_name = %s,
                                status = %s,
                                updated_at =
                                    CURRENT_TIMESTAMP
                            WHERE user_id = %s
                            """,
                            (
                                new_plan,
                                new_status,
                                user_id,
                            ),
                        )

                        conn.commit()

            # -------------------------------------------------
            # Determine current plan
            # -------------------------------------------------

            if premium_active:

                return {
                    "plan": "Premium",
                    "status": "active",
                }

            if basic_owned:

                return {
                    "plan": "Basic",
                    "status": "active",
                }

            return {
                "plan": "Locked",
                "status": "inactive",
            }


# =========================================================
# Subscription Status
# =========================================================


@app.get("/api/v1/subscriptions/status")
def subscription_status(
    user: dict = Depends(get_current_user),
):
    return get_subscription_status(user["user_id"])


# =========================================================
# Usage Status
# =========================================================


@app.get("/api/v1/usage/status")
def usage_status(
    user: dict = Depends(get_current_user),
):

    user_id = user["user_id"]

    # Make sure Premium expiry is handled first.
    subscription = get_subscription_status(user_id)

    with get_db() as conn:
        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT
                    upload_count,
                    download_count,
                    usage_date
                FROM subscriptions
                WHERE user_id = %s
                """,
                (user_id,),
            )

            row = cursor.fetchone()

            if not row:

                return {
                    "plan": "Locked",
                    "uploads_used": 0,
                    "uploads_limit": 0,
                    "downloads_used": 0,
                    "downloads_limit": 0,
                }

            today = datetime.datetime.utcnow().date().isoformat()

            if row["usage_date"] != today:

                cursor.execute(
                    """
                    UPDATE subscriptions
                    SET
                        upload_count = 0,
                        download_count = 0,
                        usage_date = %s,
                        updated_at =
                            CURRENT_TIMESTAMP
                    WHERE user_id = %s
                    """,
                    (
                        today,
                        user_id,
                    ),
                )

                conn.commit()

                upload_count = 0
                download_count = 0

            else:

                upload_count = row["upload_count"] or 0

                download_count = row["download_count"] or 0

    plan = subscription["plan"]

    if plan == "Premium":

        return {
            "plan": "Premium",
            "uploads_used": upload_count,
            "uploads_limit": None,
            "downloads_used": download_count,
            "downloads_limit": None,
        }

    if plan == "Basic":

        return {
            "plan": "Basic",
            "uploads_used": upload_count,
            "uploads_limit": BASIC_UPLOAD_LIMIT,
            "downloads_used": download_count,
            "downloads_limit": BASIC_DOWNLOAD_LIMIT,
        }

    return {
        "plan": "Locked",
        "uploads_used": 0,
        "uploads_limit": 0,
        "downloads_used": 0,
        "downloads_limit": 0,
    }


# =========================================================
# Consume Usage
# =========================================================


@app.post("/api/v1/usage/consume")
def consume_usage(
    usage: UsageConsume,
    user: dict = Depends(get_current_user),
):

    user_id = user["user_id"]

    operation = usage.operation.strip().lower()

    if operation not in (
        "upload",
        "download",
    ):

        raise HTTPException(
            status_code=400,
            detail="Invalid usage operation.",
        )

    # -----------------------------------------------------
    # Check subscription
    # -----------------------------------------------------

    subscription = get_subscription_status(user_id)

    plan = subscription["plan"]

    if plan == "Locked":

        raise HTTPException(
            status_code=403,
            detail=("An active subscription is required."),
        )

    # -----------------------------------------------------
    # Premium = unlimited
    # -----------------------------------------------------

    if plan == "Premium":

        return {
            "allowed": True,
            "plan": "Premium",
            "unlimited": True,
        }

    # -----------------------------------------------------
    # Basic = daily limit
    # -----------------------------------------------------

    limit = BASIC_UPLOAD_LIMIT if operation == "upload" else BASIC_DOWNLOAD_LIMIT

    column = "upload_count" if operation == "upload" else "download_count"

    today = datetime.datetime.utcnow().date().isoformat()

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                # PostgreSQL row lock.
                # This replaces SQLite's
                # "BEGIN IMMEDIATE".
                cursor.execute(
                    """
                    SELECT
                        upload_count,
                        download_count,
                        usage_date
                    FROM subscriptions
                    WHERE user_id = %s
                    FOR UPDATE
                    """,
                    (user_id,),
                )

                row = cursor.fetchone()

                if not row:

                    raise HTTPException(
                        status_code=403,
                        detail=("Subscription record " "not found."),
                    )

                # -------------------------------------------------
                # Reset daily counters
                # -------------------------------------------------

                if row["usage_date"] != today:

                    cursor.execute(
                        """
                        UPDATE subscriptions
                        SET
                            upload_count = 0,
                            download_count = 0,
                            usage_date = %s,
                            updated_at =
                                CURRENT_TIMESTAMP
                        WHERE user_id = %s
                        """,
                        (
                            today,
                            user_id,
                        ),
                    )

                    current_count = 0

                else:

                    current_count = row[column] or 0

                # -------------------------------------------------
                # Check limit
                # -------------------------------------------------

                if current_count >= limit:

                    raise HTTPException(
                        status_code=429,
                        detail={
                            "message": (f"Daily {operation} " "limit reached."),
                            "operation": operation,
                            "used": current_count,
                            "limit": limit,
                        },
                    )

                # -------------------------------------------------
                # Consume one operation
                # -------------------------------------------------

                cursor.execute(
                    f"""
                    UPDATE subscriptions
                    SET
                        {column} =
                            {column} + 1,
                        updated_at =
                            CURRENT_TIMESTAMP
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )

            conn.commit()

            return {
                "allowed": True,
                "plan": "Basic",
                "unlimited": False,
                "operation": operation,
                "limit": limit,
            }

        except HTTPException:
            conn.rollback()
            raise

        except Exception:

            conn.rollback()

            raise HTTPException(
                status_code=500,
                detail="Unable to update usage.",
            )


# =========================================================
# Register
# =========================================================


@app.post(
    "/api/v1/auth/register",
    status_code=201,
)
def register_user(
    user: UserRegister,
):
    email = user.email.strip().lower()
    with get_db() as conn:

        with conn.cursor() as cursor:

            # -------------------------------------------------
            # Check existing email
            # -------------------------------------------------

            cursor.execute(
                """
                SELECT id
                FROM users
                WHERE LOWER(email) = LOWER(%s)
                """,
                (email,),
            )

            if cursor.fetchone():

                raise HTTPException(
                    status_code=400,
                    detail=("Email already registered"),
                )

            # -------------------------------------------------
            # Create user
            # -------------------------------------------------

            password_hash = hash_password_argon2(user.password)

            cursor.execute(
                """
                INSERT INTO users (
                    email,
                    username,
                    password_hash
                )
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (
                    email,
                    user.username,
                    password_hash,
                ),
            )

            user_row = cursor.fetchone()

            user_id = user_row["id"]

            # -------------------------------------------------
            # Create Locked subscription
            # -------------------------------------------------

            cursor.execute(
                """
                INSERT INTO subscriptions (
                    user_id,
                    plan_name,
                    status
                )
                VALUES (%s, 'Locked', 'inactive')
                """,
                (user_id,),
            )

        conn.commit()

    token = create_jwt(
        {
            "user_id": user_id,
            "email": email,
            "username": user.username,
        }
    )
    phone_refresh_token = create_phone_refresh_token(user_id)

    return {
        "token": token,
        "phone_refresh_token": phone_refresh_token,
        "user": {
            "id": user_id,
            "email": email,
            "username": user.username,
        },
    }


# =========================================================
# Login
# =========================================================


@app.post("/api/v1/auth/login")
def login_user(
    credentials: UserLogin,
):
    email = credentials.email.strip().lower()

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT
                    id,
                    email,
                    username,
                    password_hash
                FROM users
                WHERE LOWER(email) = LOWER(%s)
                """,
                (email,),
            )

            user = cursor.fetchone()

            if not user:
                raise HTTPException(
                    status_code=401,
                    detail="Invalid email or password",
                )

            stored_hash = user["password_hash"]

            if not verify_password(
                credentials.password,
                stored_hash,
            ):
                raise HTTPException(
                    status_code=401,
                    detail="Invalid email or password",
                )

            if not stored_hash.startswith("$argon2"):
                upgraded_hash = hash_password_argon2(
                    credentials.password,
                )

                cursor.execute(
                    """
                    UPDATE users
                    SET password_hash = %s
                    WHERE id = %s
                    """,
                    (
                        upgraded_hash,
                        user["id"],
                    ),
                )

        conn.commit()

    token = create_jwt(
        {
            "user_id": user["id"],
            "email": user["email"],
            "username": user["username"],
        }
    )

    phone_refresh_token = create_phone_refresh_token(user["id"])

    return {
        "token": token,
        "phone_refresh_token": phone_refresh_token,
        "user": {
            "id": user["id"],
            "email": user["email"],
            "username": user["username"],
        },
    }


class RefreshTokenRequest(BaseModel):
    refresh_token: str


@app.post("/api/v1/auth/refresh")
def refresh_access_token(
    request: RefreshTokenRequest,
):

    token_hash = hash_refresh_token(request.refresh_token)

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
    SELECT
        rt.user_id,
        rt.device_id,
        rt.expires_at,
        d.status AS device_status
    FROM refresh_tokens rt
    JOIN devices d
        ON d.device_id = rt.device_id
        AND d.user_id = rt.user_id
    WHERE
        rt.token_hash = %s
        AND rt.revoked = FALSE
    """,
                (token_hash,),
            )

            session = cursor.fetchone()

            if not session:

                raise HTTPException(
                    status_code=401,
                    detail="Invalid refresh token.",
                )

            if session["device_status"] != "active":
                raise HTTPException(
                    status_code=403,
                    detail="Device has been revoked.",
                )

            expires_at = session["expires_at"]

            if isinstance(
                expires_at,
                str,
            ):
                expires_at = datetime.datetime.fromisoformat(expires_at)

            if expires_at <= datetime.datetime.utcnow():

                cursor.execute(
                    """
                    UPDATE refresh_tokens
                    SET revoked = TRUE
                    WHERE token_hash = %s
                    """,
                    (token_hash,),
                )

                conn.commit()

                raise HTTPException(
                    status_code=401,
                    detail="Refresh token expired.",
                )

            cursor.execute(
                """
                SELECT
                    id,
                    email,
                    username
                FROM users
                WHERE id = %s
                """,
                (session["user_id"],),
            )

            user = cursor.fetchone()

        conn.commit()

    if not user:

        raise HTTPException(
            status_code=401,
            detail="User account no longer exists.",
        )

    new_access_token = create_jwt(
        {
            "user_id": user["id"],
            "email": user["email"],
            "username": user["username"],
        }
    )

    return {
        "token": new_access_token,
        "user": {
            "id": user["id"],
            "email": user["email"],
            "username": user["username"],
        },
        "device_id": session["device_id"],
    }


@app.get("/api/v1/devices/{device_id}/status")
def get_device_status(
    device_id: str,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    with get_db() as conn:
        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT status
                FROM devices
                WHERE device_id = %s
                  AND user_id = %s
                """,
                (
                    device_id,
                    user_id,
                ),
            )

            device = cursor.fetchone()

            if not device:
                raise HTTPException(
                    status_code=404,
                    detail="Device not found.",
                )

            return {
                "device_id": device_id,
                "status": device["status"],
            }


@app.post("/api/v1/auth/phone-refresh")
def phone_refresh(data: dict):
    refresh_token = data.get("refresh_token")

    if not refresh_token:
        raise HTTPException(
            status_code=401,
            detail="Refresh token is required.",
        )

    token_hash = hash_refresh_token(refresh_token)

    with get_db() as db:
        with db.cursor() as cursor:
            cursor.execute(
                """
                SELECT user_id, expires_at, revoked
                FROM phone_sessions
                WHERE token_hash = %s
                """,
                (token_hash,),
            )
            session = cursor.fetchone()

            if not session:
                raise HTTPException(
                    status_code=401,
                    detail="Invalid refresh token.",
                )

            if session["revoked"]:
                raise HTTPException(
                    status_code=401,
                    detail="Refresh token has been revoked.",
                )

            if session["expires_at"] <= datetime.datetime.utcnow():
                raise HTTPException(
                    status_code=401,
                    detail="Refresh token has expired.",
                )

            cursor.execute(
                """
                SELECT id, email, username
                FROM users
                WHERE id = %s
                """,
                (session["user_id"],),
            )
            user = cursor.fetchone()

    if not user:
        raise HTTPException(
            status_code=401,
            detail="User not found.",
        )

    new_access_token = create_jwt(
        {
            "user_id": user["id"],
            "email": user["email"],
            "username": user["username"],
        }
    )

    return {
        "token": new_access_token,
        "user": user,
    }


# =========================================================
# Current User
# =========================================================


@app.get("/api/v1/auth/me")
def get_user_profile(
    user: dict = Depends(get_current_user),
):

    subscription = get_subscription_status(user["user_id"])

    return {
        "user": {
            "id": user["user_id"],
            "email": user["email"],
            "username": user["username"],
        },
        "subscription": subscription,
    }


# =========================================================
# Device Registration
# =========================================================


@app.post("/api/v1/devices/register")
def register_device(
    device: DeviceRegister,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    logger.info(
        "DEVICE REGISTER RECEIVED: device_id=%s tunnel_url=%s local_ip=%s",
        device.device_id,
        device.tunnel_url,
        device.local_ip,
    )

    with get_db() as conn:
        try:
            with conn.cursor() as cursor:

                # -------------------------------------------------
                # Serialize device registration for this user.
                #
                # This prevents two simultaneous Basic-device
                # registrations from both passing the one-laptop
                # limit before either transaction commits.
                # -------------------------------------------------

                cursor.execute(
                    """
                    SELECT pg_advisory_xact_lock(%s)
                    """,
                    (user_id,),
                )

                # -------------------------------------------------
                # Check subscription plan
                # -------------------------------------------------

                subscription = get_subscription_status(user_id)
                plan = subscription["plan"]

                # -------------------------------------------------
                # Basic users may have only one ACTIVE laptop.
                #
                # Revoked devices do not count toward the limit.
                # -------------------------------------------------

                if plan == "Basic":

                    cursor.execute(
                        """
                        SELECT COUNT(*) AS device_count
                        FROM devices
                        WHERE
                            user_id = %s
                            AND device_id != %s
                            AND status = 'active'
                        """,
                        (
                            user_id,
                            device.device_id,
                        ),
                    )

                    result = cursor.fetchone()

                    device_count = result["device_count"] if result else 0

                    if device_count >= BASIC_LAPTOP_LIMIT:

                        raise HTTPException(
                            status_code=403,
                            detail=("Basic plan supports " "one active laptop only."),
                        )

                # -------------------------------------------------
                # Register/update device
                # -------------------------------------------------

                cursor.execute(
                    """
                    INSERT INTO devices (
                        user_id,
                        device_id,
                        device_name,
                        local_ip,
                        tunnel_url,
                        last_seen
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        CURRENT_TIMESTAMP
                    )

                    ON CONFLICT (device_id)
                    DO UPDATE SET
                        user_id = EXCLUDED.user_id,
                        device_name = EXCLUDED.device_name,
                        local_ip = EXCLUDED.local_ip,
                        tunnel_url = EXCLUDED.tunnel_url,
                        last_seen = CURRENT_TIMESTAMP
                    WHERE devices.status = 'active'
                    """,
                    (
                        user_id,
                        device.device_id,
                        device.device_name,
                        device.local_ip,
                        device.tunnel_url,
                    ),
                )

                logger.info(
                    "DEVICE REGISTER SQL ROWCOUNT: %s",
                    cursor.rowcount,
                )

            conn.commit()

        except HTTPException:
            conn.rollback()
            raise

        except Exception:
            conn.rollback()
            logger.exception(
                "DEVICE REGISTER FAILED for user_id=%s device_id=%s",
                user_id,
                device.device_id,
            )
            raise HTTPException(
                status_code=500,
                detail="Unable to register device.",
            )

    return {
        "message": "Device registered successfully",
        "device_id": device.device_id,
    }


class DeviceSessionRequest(BaseModel):
    device_id: str


@app.post("/api/v1/auth/device-session")
def create_device_session(
    request: DeviceSessionRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    with get_db() as conn:

        with conn.cursor() as cursor:

            # ---------------------------------------------
            # Make sure this device belongs to this user
            # ---------------------------------------------

            cursor.execute(
                """
                SELECT device_id, status
                FROM devices
                WHERE
                    device_id = %s
                    AND user_id = %s
                """,
                (
                    request.device_id,
                    user_id,
                ),
            )

            device = cursor.fetchone()

            if not device:
                raise HTTPException(
                    status_code=404,
                    detail="Device is not registered to this account.",
                )

            if device["status"] != "active":
                raise HTTPException(
                    status_code=403,
                    detail="Device has been revoked.",
                )

            # ---------------------------------------------
            # Revoke previous refresh sessions for
            # this laptop
            # ---------------------------------------------

            cursor.execute(
                """
                UPDATE refresh_tokens
                SET revoked = TRUE
                WHERE
                    user_id = %s
                    AND device_id = %s
                    AND revoked = FALSE
                """,
                (
                    user_id,
                    request.device_id,
                ),
            )

        conn.commit()

    # ---------------------------------------------
    # Create a new long-lived refresh token
    # ---------------------------------------------

    refresh_token = create_refresh_token(
        user_id,
        request.device_id,
    )

    logger.info(
        "Refresh session created for user_id=%s device_id=%s",
        user_id,
        request.device_id,
    )

    return {
        "refresh_token": refresh_token,
    }


# =========================================================
# List Devices
# =========================================================


@app.get("/api/v1/devices")
def list_devices(
    user: dict = Depends(get_current_user),
):

    user_id = user["user_id"]

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT
                    id,
                    device_id,
                    device_name,
                    local_ip,
                    tunnel_url,
                    status,
                    last_seen
                FROM devices
                WHERE user_id = %s
                ORDER BY last_seen DESC
                """,
                (user_id,),
            )

            devices = cursor.fetchall()

    return {"devices": devices}


@app.delete("/api/v1/devices/{device_id}")
def revoke_device(
    device_id: str,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    with get_db() as conn:
        with conn.cursor() as cursor:

            # Make sure the device belongs to this user
            cursor.execute(
                """
                SELECT device_id, status
                FROM devices
                WHERE device_id = %s
                  AND user_id = %s
            """,
                (device_id, user_id),
            )

            device = cursor.fetchone()

            if not device:
                raise HTTPException(status_code=404, detail="Device not found.")

            # Mark device as revoked
            cursor.execute(
                """
                UPDATE devices
                SET
                    status = 'revoked'
                WHERE device_id = %s
                  AND user_id = %s
            """,
                (device_id, user_id),
            )

            # Revoke all laptop sessions for this device
            cursor.execute(
                """
                UPDATE refresh_tokens
                SET revoked = TRUE
                WHERE user_id = %s
                  AND device_id = %s
                  AND revoked = FALSE
            """,
                (user_id, device_id),
            )

        conn.commit()

    return {"message": "Device revoked successfully.", "device_id": device_id}


# =========================================================
# Paystack — Initialize Payment
# =========================================================


@app.post("/api/v1/subscriptions/initialize")
def initialize_payment(
    payment: PaymentInit,
    user: dict = Depends(get_current_user),
):

    plan_name = payment.plan_name.strip().lower()

    # -----------------------------------------------------
    # Server-controlled pricing
    # -----------------------------------------------------

    if plan_name == "basic":

        amount_kobo = BASIC_PRICE_NGN * 100

    elif plan_name == "premium":

        amount_kobo = PREMIUM_PRICE_NGN * 100

    else:

        raise HTTPException(
            status_code=400,
            detail="Invalid subscription plan.",
        )

    url = "https://api.paystack.co/" "transaction/initialize"

    headers = {
        "Authorization": (f"Bearer {PAYSTACK_SECRET_KEY}"),
        "Content-Type": "application/json",
    }

    payload = {
        "email": user["email"],
        "amount": amount_kobo,
        "metadata": {
            "user_id": user["user_id"],
            "plan_name": plan_name,
        },
    }

    try:

        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=10,
        )

        res_data = response.json()

        if res_data.get("status"):

            return {
                "authorization_url": (res_data["data"]["authorization_url"]),
                "access_code": (res_data["data"]["access_code"]),
                "reference": (res_data["data"]["reference"]),
                "plan_name": plan_name,
                "amount_kobo": amount_kobo,
            }

        raise HTTPException(
            status_code=400,
            detail=res_data.get(
                "message",
                "Paystack error",
            ),
        )

    except requests.RequestException as error:

        raise HTTPException(
            status_code=500,
            detail=("Failed to connect to Paystack: " f"{error}"),
        )


# =========================================================
# Paystack Webhook
# =========================================================


def verify_paystack_transaction(reference: str):
    url = f"https://api.paystack.co/transaction/verify/{reference}"

    headers = {
        "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
        "Content-Type": "application/json",
    }

    try:
        response = requests.get(
            url,
            headers=headers,
            timeout=10,
        )

        if response.status_code != 200:
            return None

        data = response.json()

        if not data.get("status"):
            return None

        return data.get("data")

    except requests.RequestException:
        return None


@app.post("/api/v1/subscriptions/webhook")
async def paystack_webhook(
    request: Request,
):

    body = await request.body()

    paystack_signature = request.headers.get("x-paystack-signature")

    if not paystack_signature:

        raise HTTPException(
            status_code=400,
            detail="Missing signature header",
        )

    # -----------------------------------------------------
    # Verify Paystack HMAC SHA512 signature
    # -----------------------------------------------------

    expected_signature = hmac.new(
        PAYSTACK_SECRET_KEY.encode("utf-8"),
        body,
        hashlib.sha512,
    ).hexdigest()

    if not hmac.compare_digest(
        paystack_signature,
        expected_signature,
    ):

        raise HTTPException(
            status_code=400,
            detail="Invalid signature",
        )

    data = await request.json()

    event = data.get("event")

    if event != "charge.success":

        return {
            "status": "success",
        }

    tx_data = data.get(
        "data",
        {},
    )

    reference = tx_data.get("reference")

    if not reference:

        return {
            "status": "success",
        }

    # -----------------------------------------------------
    # Verify transaction directly with Paystack
    # -----------------------------------------------------

    verified_transaction = verify_paystack_transaction(reference)

    if not verified_transaction:

        return {
            "status": "success",
        }

    if verified_transaction.get("status") != "success":

        return {
            "status": "success",
        }

    if verified_transaction.get("currency") != "NGN":

        return {
            "status": "success",
        }

    # -----------------------------------------------------
    # Use metadata from the verified Paystack transaction
    # -----------------------------------------------------

    verified_metadata = verified_transaction.get(
        "metadata",
        {},
    )

    user_id = verified_metadata.get("user_id")

    plan_name = (
        verified_metadata.get(
            "plan_name",
            "",
        )
        .strip()
        .lower()
    )

    # -----------------------------------------------------
    # Validate subscription plan
    # -----------------------------------------------------

    if plan_name == "basic":

        expected_amount = BASIC_PRICE_NGN * 100

    elif plan_name == "premium":

        expected_amount = PREMIUM_PRICE_NGN * 100

    else:

        return {
            "status": "success",
        }

    # -----------------------------------------------------
    # Validate exact payment amount
    # -----------------------------------------------------

    if verified_transaction.get("amount") != expected_amount:

        return {
            "status": "success",
        }

    if not user_id:

        return {
            "status": "success",
        }

    # Paystack metadata may return user_id
    # as a string.
    try:

        user_id = int(user_id)

    except (
        TypeError,
        ValueError,
    ):

        return {
            "status": "success",
        }

    # -----------------------------------------------------
    # Verify Paystack customer email
    # -----------------------------------------------------

    paystack_customer = verified_transaction.get("customer", {})

    paystack_email = (
        paystack_customer.get("email", "")
        if isinstance(paystack_customer, dict)
        else ""
    )

    paystack_email = paystack_email.strip().lower()

    if not paystack_email:

        logger.warning(
            "Paystack transaction %s has no customer email.",
            reference,
        )

        return {
            "status": "success",
        }

    with get_db() as email_conn:

        with email_conn.cursor() as email_cursor:

            email_cursor.execute(
                """
                SELECT email
                FROM users
                WHERE id = %s
                """,
                (user_id,),
            )

            user_row = email_cursor.fetchone()

    if not user_row:

        logger.warning(
            "Paystack transaction %s references unknown user_id=%s.",
            reference,
            user_id,
        )

        return {
            "status": "success",
        }

    registered_email = user_row["email"].strip().lower()

    if paystack_email != registered_email:

        logger.warning(
            "Paystack email mismatch for reference %s: " "user_id=%s",
            reference,
            user_id,
        )

        return {
            "status": "success",
        }

    # -----------------------------------------------------
    # Process payment atomically
    # -----------------------------------------------------
    # Process payment atomically
    #
    # The transaction reference is UNIQUE.
    #
    # First webhook:
    #   INSERT succeeds
    #   subscription is updated
    #
    # Duplicate webhook:
    #   INSERT does nothing
    #   subscription is NOT changed
    # -----------------------------------------------------

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                # -------------------------------------------------
                # Check whether this Paystack transaction was already
                # processed.
                # -------------------------------------------------

                cursor.execute(
                    """
                    INSERT INTO paystack_transactions (
                        reference,
                        user_id,
                        plan_name,
                        amount,
                        currency
                    )
                    VALUES (
                        %s,
                        %s,
                        %s,
                        %s,
                        %s
                    )
                    ON CONFLICT (reference)
                    DO NOTHING
                    RETURNING id
                    """,
                    (
                        reference,
                        user_id,
                        plan_name,
                        expected_amount,
                        "NGN",
                    ),
                )

                transaction = cursor.fetchone()

                # -------------------------------------------------
                # Duplicate webhook
                # -------------------------------------------------

                if not transaction:

                    conn.commit()

                    return {
                        "status": "success",
                        "message": ("Transaction already processed."),
                    }

                # -------------------------------------------------
                # BASIC — ₦499 one-time purchase
                # -------------------------------------------------

                if plan_name == "basic":

                    cursor.execute(
                        """
                        UPDATE subscriptions
                        SET
                            plan_name = 'Basic',
                            status = 'active',
                            basic_owned = 1,
                            basic_purchase_reference = %s,
                            basic_purchased_at =
                                CURRENT_TIMESTAMP,
                            updated_at =
                                CURRENT_TIMESTAMP
                        WHERE user_id = %s
                        """,
                        (
                            reference,
                            user_id,
                        ),
                    )
                # -------------------------------------------------
                # PREMIUM — ₦999/month
                # -------------------------------------------------

                elif plan_name == "premium":

                    now = datetime.datetime.utcnow()

                    cursor.execute(
                        """
                        SELECT
                            premium_active,
                            premium_expires_at
                        FROM subscriptions
                        WHERE user_id = %s
                        FOR UPDATE
                        """,
                        (user_id,),
                    )

                    current_subscription = cursor.fetchone()

                    existing_expiry = None

                    if current_subscription:
                        existing_expiry = current_subscription["premium_expires_at"]

                    if existing_expiry and current_subscription["premium_active"] == 1:
                        if isinstance(existing_expiry, str):
                            existing_expiry = datetime.datetime.fromisoformat(
                                existing_expiry
                            )

                    if (
                        existing_expiry
                        and existing_expiry > now
                        and current_subscription["premium_active"] == 1
                    ):
                        expiry = existing_expiry + datetime.timedelta(days=30)
                    else:
                        expiry = now + datetime.timedelta(days=30)

                    cursor.execute(
                        """
                        UPDATE subscriptions
                        SET
                            plan_name = 'Premium',
                            status = 'active',
                            premium_active = 1,
                            premium_reference = %s,
                            premium_started_at =
                                CURRENT_TIMESTAMP,
                            premium_expires_at = %s,
                            updated_at =
                                CURRENT_TIMESTAMP
                        WHERE user_id = %s
                        """,
                        (
                            reference,
                            expiry,
                            user_id,
                        ),
                    )

                # -------------------------------------------------
                # Make sure the subscription record actually exists.
                # -------------------------------------------------

                if cursor.rowcount == 0:

                    raise HTTPException(
                        status_code=500,
                        detail=("Subscription record not found " "for this user."),
                    )

            # -----------------------------------------------------
            # Commit payment record + subscription update together
            # -----------------------------------------------------

            conn.commit()

        except HTTPException:

            conn.rollback()
            raise

        except Exception:

            conn.rollback()

            raise HTTPException(
                status_code=500,
                detail=("Unable to process Paystack transaction."),
            )

    return {
        "status": "success",
    }


# =========================================================
# Local Development
# =========================================================

if __name__ == "__main__":

    import uvicorn

    uvicorn.run(
        "online_backend:app",
        host="0.0.0.0",
        port=9000,
        reload=True,
    )
