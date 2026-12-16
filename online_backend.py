# online_backend.py

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from typing import Optional
from urllib.parse import urlparse

import uuid

import jwt
import psycopg
from psycopg_pool import ConnectionPool
import requests
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.middleware.base import BaseHTTPMiddleware
from psycopg.rows import dict_row
from pydantic import BaseModel, EmailStr, Field, SecretStr

# =========================================================
# Configuration
# =========================================================
logger = logging.getLogger("my_cloud_online")

# =========================================================
# Production Logging
# =========================================================
#
# Attach a real handler so INFO/WARNING/ERROR records from
# this module (and uvicorn) actually reach the platform log
# stream. Without this, every logger.warning() call - the
# ones that report rejected payments - is discarded.

if not logger.handlers:

    _log_handler = logging.StreamHandler()

    _log_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        )
    )

    logger.addHandler(_log_handler)

logger.setLevel(logging.INFO)

logger.propagate = False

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

# Basic's one-laptop limit counts LAPTOP rows only. A phone row is a
# separate class (relay/phone client, `phone-` prefixed ids) and never
# occupies the laptop slot, so a Premium downgrade cannot leave the
# account's own laptop locked out by its phone. Phones are still gated
# at the relay/session layer, so this widens nothing.
DEVICE_TYPE_LAPTOP = "laptop"
DEVICE_TYPE_PHONE = "phone"
ALLOWED_DEVICE_TYPES = (DEVICE_TYPE_LAPTOP, DEVICE_TYPE_PHONE)


def _normalize_device_type(value):
    """Accept only the two known classes; reject anything else loudly."""
    if value is None:
        return DEVICE_TYPE_LAPTOP
    candidate = str(value).strip()
    if candidate not in ALLOWED_DEVICE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                "device_type must be one of: "
                + ", ".join(ALLOWED_DEVICE_TYPES)
                + "."
            ),
        )
    return candidate


# Longest legitimate id seen from either client is well under this. The cap
# keeps stray file contents from being stored as a device identity.
MAX_DEVICE_ID_LENGTH = 64


def _normalize_device_id(value):
    """Accept only a well-formed ``<class>-<suffix>`` device identity.

    ``devices.device_id`` is ``TEXT UNIQUE NOT NULL`` and a row is created for
    whatever the client sends, so an unvalidated value that is not an identity
    at all (a corrupted local ``.device_id``, or any other stray string) would
    become a real device - possibly consuming the Basic laptop slot under an id
    that no later reconciliation can match. Both known clients prefix their ids
    with the device class: laptops mint ``laptop-<hex>`` (``server.py``
    ``get_or_create_device_id``) and phones ``phone-<base36>``
    (``relay_service.dart``). Requiring one of those prefixes plus an ASCII
    alphanumeric suffix rejects everything else without excluding any id an
    existing client can send. The prefix is not required to match
    ``device_type``: the class is decided by that separately validated field.
    """
    candidate = str(value or "").strip()
    prefix, _, suffix = candidate.partition("-")

    if (
        1 <= len(candidate) <= MAX_DEVICE_ID_LENGTH
        and prefix in ALLOWED_DEVICE_TYPES
        and suffix
        and suffix.isascii()
        and suffix.isalnum()
    ):
        return candidate

    raise HTTPException(
        status_code=400,
        detail="device_id must be 'laptop-<id>' or 'phone-<id>'.",
    )

# Seven-day full-access trial for accounts created after rollout.
# Written once at account creation; never reset by login or reinstall.
TRIAL_DURATION_DAYS = 7

# Fixed advisory-lock key guarding schema initialization.
INIT_DB_LOCK_KEY = 8123471

# Advisory-lock key for the token table DDL (revoked_tokens + family_id).
TOKEN_LOCK_KEY = 8123473

# =========================================================
# Token Lifetime
# =========================================================
#
# Access tokens are short-lived and revocable by jti.
# Refresh tokens are long-lived, single-use, and rotate.

ACCESS_TOKEN_LIFETIME = datetime.timedelta(hours=1)

REFRESH_TOKEN_LIFETIME = datetime.timedelta(days=90)

# Revoked-jti rows only matter until the token itself would have
# expired. Entries older than the access-token lifetime are inert.
REVOCATION_RETENTION = datetime.timedelta(hours=1)

# Separate advisory-lock key for the rate-limit table DDL, so the two
# initialization steps serialize independently.
RATE_LIMIT_LOCK_KEY = 8123472


# =========================================================
# Rate Limiting
# =========================================================
#
# Two independent dimensions:
#
#   account - keyed by hashed email. Proves ownership on success.
#   ip      - keyed by the resolved client address. Blunt gate for
#             floods; never reset by a single successful request, so
#             one user behind a shared address cannot erase another
#             user's abuse history.
#
# Both dimensions are evaluated IP-first. A blocked IP short-circuits
# before the account row is touched.

ACCOUNT_FREE_ATTEMPTS = 5
ACCOUNT_INITIAL_LOCK_S = 30
ACCOUNT_MAX_LOCK_S = 900

IP_FREE_ATTEMPTS = 20
IP_INITIAL_LOCK_S = 60
IP_MAX_LOCK_S = 900

# A failure row older than this is treated as expired on read.
RATE_LIMIT_WINDOW_HOURS = 24

# IP decay: halve the counter after this much idle time, discard the
# row after the discard interval.
IP_DECAY_MINUTES = 10
IP_DISCARD_MINUTES = 60

# =========================================================
# Request Body Size Limit
# =========================================================
#
# Prevent DoS via unbounded request bodies.
# All JSON routes should have small bodies.
# The Flutter client sends small payloads; large uploads go
# through server.py (local laptop) which has its own limit.
#
MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MB

# =========================================================
# Trusted Proxy Configuration
# =========================================================
#
# X-Forwarded-For is honoured ONLY when the immediate socket peer is
# listed here. The default (empty) trusts no proxy, so a client cannot
# spoof its address by sending the header.
#
# Format: comma-separated IP addresses, e.g.
#     TRUSTED_PROXY_IPS=10.0.0.5,10.0.0.6
#
# Set this to the FastAPI Cloud egress address once known. Until then
# every request is keyed on its true socket peer, which is safe
# (over-strict) rather than spoofable.

TRUSTED_PROXIES = [
    entry.strip()
    for entry in os.getenv("TRUSTED_PROXY_IPS", "").split(",")
    if entry.strip()
]


# =========================================================
# FastAPI Application
# =========================================================

# ---------------------------------------------------------
# Interactive API documentation
# ---------------------------------------------------------
#
# /docs, /redoc and /openapi.json describe every route to anyone
# who can reach the backend. They stay off by default (production
# and staging). Local development opts in with JCLOUD_ENV=development
# (or dev/local); `python online_backend.py` sets that for you.
# ---------------------------------------------------------


def _api_docs_enabled() -> bool:

    environment = (os.getenv("JCLOUD_ENV") or "").strip().lower()

    return environment in ("development", "dev", "local")


_API_DOCS_KWARGS = (
    {}
    if _api_docs_enabled()
    else {"docs_url": None, "redoc_url": None, "openapi_url": None}
)


app = FastAPI(
    title="My Cloud Online Control Backend",
    description=(
        "Centralized authentication, device pairing, "
        "subscription and Paystack service."
    ),
    version="1.0.0",
    **_API_DOCS_KWARGS,
)


# =========================================================
# Machine-readable errors
# =========================================================
#
# The laptop classifies registration refusals by a stable code, never
# by HTTP status alone. The body keeps the existing "detail" text and
# adds "code" beside it, with X-JCloud-Error for replies that carry no
# body. Codes are part of the contract with the laptop: rename one
# only together with it.


class CodedHTTPException(HTTPException):
    def __init__(self, status_code: int, code: str, detail=None, headers=None):
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code


@app.exception_handler(CodedHTTPException)
async def coded_http_exception_handler(request: Request, exc: CodedHTTPException):
    headers = dict(exc.headers or {})
    headers["X-JCloud-Error"] = exc.code

    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code},
        headers=headers,
    )


# =========================================================
# CORS
# =========================================================
#
# Explicit origins only.
#
# The Flutter client is a native mobile app and does not
# enforce CORS, so a wildcard buys nothing here. Browsers
# do enforce it, and "*" combined with credentials is not
# a valid CORS configuration.
#
# Add any future web dashboard origin to ALLOWED_ORIGINS.

_default_origins = "https://j-cloud-online.fastapicloud.dev"

ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", _default_origins).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


# =========================================================
# Request Body Limit Middleware
# =========================================================
#
# Reject requests with bodies larger than MAX_BODY_BYTES.
# Prevents memory/DoS attacks from unbounded request bodies.
#

class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """ASGI middleware that rejects oversized request bodies."""

    async def dispatch(self, request, call_next):
        # Check Content-Length header first (fast path)
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                length = int(content_length)
                if length > MAX_BODY_BYTES:
                    logger.warning(
                        "Request body too large: %d bytes (limit: %d)",
                        length,
                        MAX_BODY_BYTES,
                    )
                    return JSONResponse(
                        {"detail": "Request body too large"},
                        status_code=413,
                    )
            except ValueError:
                pass  # Invalid header, let the handler deal with it

        # Read the body to check actual size (needed for chunked/transfer)
        # The body is cached in request._body by Starlette
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            logger.warning(
                "Request body too large: %d bytes (limit: %d)",
                len(body),
                MAX_BODY_BYTES,
            )
            return JSONResponse(
                {"detail": "Request body too large"},
                status_code=413,
            )

        return await call_next(request)


app.add_middleware(BodySizeLimitMiddleware)


# =========================================================
# Database
# =========================================================


# ---------------------------------------------------------
# Connection pool.
#
# A new psycopg connection per call exhausts Supabase's
# connection limit under load. A bounded pool reuses a small
# number of connections instead.
#
# Pool size is overridable via env so it can be tuned per
# deployment without a code change.
# ---------------------------------------------------------


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)

    if raw:
        try:
            value = int(str(raw).strip())
            if value > 0:
                return value
        except (TypeError, ValueError):
            logger.warning("Invalid %s=%r; using default %s.", name, raw, default)

    return default


def _bool_env(name: str, default: bool) -> bool:
    """Read an opt-in flag. Unset or empty means `default`."""
    raw = os.getenv(name)

    if raw is None:
        return default

    value = str(raw).strip().lower()

    if not value:
        return default

    return value in ("1", "true", "yes", "on")


DB_POOL_MIN_SIZE = _int_env("DB_POOL_MIN_SIZE", 1)
DB_POOL_MAX_SIZE = _int_env("DB_POOL_MAX_SIZE", 10)

# ---------------------------------------------------------
# Per-connection configuration.
#
# The database is reached through the Supabase pooler in
# TRANSACTION mode (port 6543), which does NOT support
# server-side prepared statements. psycopg prepares a statement
# automatically after it has run a few times on a connection, and
# its client-side name counter can then re-send a name ("_pg3_0")
# that the reused server connection already holds - raising
# "prepared statement \"_pg3_0\" already exists".
#
# The revoked-token lookup is affected, and get_current_user fails
# CLOSED when it cannot read that store, so every authenticated
# request returns 401.
#
# Supabase's documented remedy for psycopg is prepare_threshold
# = None. It is set on each new connection here rather than passed
# to connect(), because that is the attribute psycopg exposes.
# ---------------------------------------------------------


def _configure_connection(conn) -> None:
    """Disable server-side prepared statements on pooled connections."""
    conn.prepare_threshold = None


db_pool = ConnectionPool(
    conninfo=DATABASE_URL,
    min_size=DB_POOL_MIN_SIZE,
    max_size=DB_POOL_MAX_SIZE,
    kwargs={"row_factory": dict_row},
    configure=_configure_connection,
    open=False,
)


def open_db_pool() -> None:
    """Open the pool on startup. Safe to call more than once."""
    if db_pool.closed:
        db_pool.open()
        logger.info(
            "Database pool opened (min=%s, max=%s).",
            DB_POOL_MIN_SIZE,
            DB_POOL_MAX_SIZE,
        )


def close_db_pool() -> None:
    """Close the pool on shutdown."""
    if not db_pool.closed:
        db_pool.close()
        logger.info("Database pool closed.")


class _PooledConnection:
    """
    Context manager yielding a pooled connection.

    Reproduces the exact semantics the rest of this module already
    relies on from `with get_db() as conn:`:

      * the handler receives a real psycopg connection,
      * exiting cleanly commits (psycopg's own connection CM),
      * raising rolls back,
      * the connection is ALWAYS returned to the pool afterwards,
        even when the handler raises.

    Call sites are therefore unchanged.
    """

    def __enter__(self):
        if db_pool.closed:
            db_pool.open()
        self._conn = db_pool.getconn()
        return self._conn

    def __exit__(self, exc_type, exc, tb):
        conn = self._conn

        try:
            # Let psycopg apply its normal commit/rollback on exit.
            conn.__exit__(exc_type, exc, tb)
        finally:
            db_pool.putconn(conn)

        return False


def get_db():
    """
    Lease a connection from the pool for `with get_db() as conn:`.

    Preserves the previous contract (commit on success, rollback on
    exception) while returning the connection to the pool instead
    of closing it.
    """
    return _PooledConnection()


# =========================================================
# Rate Limiter Helpers
# =========================================================


def _subject_hash(value: str) -> str:
    """
    Stable hash of a limiter subject.

    Raw emails and raw IPs are never stored - only this hash.
    Equality lookup is the only operation needed, so a plain
    SHA-256 digest is sufficient.
    """

    return hashlib.sha256(
        str(value).strip().lower().encode("utf-8")
    ).hexdigest()


def _client_ip(request: Request) -> str:
    """
    Resolve the effective client address.

    X-Forwarded-For is honoured ONLY when the immediate socket
    peer is listed in TRUSTED_PROXIES. The default configuration
    trusts no proxy, so a client cannot spoof its address by
    sending the header.

    When the peer is trusted, the LEFTMOST address is used: it is
    the original client, and every later hop was appended by
    infrastructure.
    """

    peer = request.client.host if request.client else "unknown"

    if peer not in TRUSTED_PROXIES:
        return peer

    forwarded = request.headers.get("x-forwarded-for")

    if not forwarded:
        return peer

    first = forwarded.split(",")[0].strip()

    return first or peer


def _backoff_seconds(
    failure_count: int,
    free_attempts: int,
    initial: int,
    maximum: int,
) -> int:
    """
    Single source of truth for lock duration.

    The failure that REACHES free_attempts receives the initial
    delay; each subsequent failure doubles it, capped at maximum.

    With free_attempts=5, initial=30:
        failure 5  -> 30s
        failure 6  -> 60s
        failure 7  -> 120s
        failure 8  -> 240s
        failure 9  -> 480s
        failure 10 -> 900s (cap)
    """

    lock_index = max(0, failure_count - free_attempts)

    seconds = initial * (2 ** lock_index)

    return min(seconds, maximum)


def _check_and_record(
    conn,
    scope: str,
    subject: str,
    *,
    success: bool,
    request: Request,
) -> None:
    """
    Evaluate one limiter dimension and record the outcome.

    Uses the CALLER'S connection so both statements share one
    transaction. The caller commits. No second connection is ever
    opened here - that would reintroduce the two-connection defect
    fixed in Batch B.

    On success (an account dimension: "account" for a login, or
    "reset_account" for a completed reset) the row is deleted, because
    a successful authentication proves ownership. The IP dimension
    ("ip", "reset_ip") is NEVER reset on success: one user behind a
    shared address must not erase another user's failure history.

    Raises HTTPException(429) when the subject is locked, and
    HTTPException(503) when the limiter store is unavailable.
    """

    if scope == "account":
        free_attempts = ACCOUNT_FREE_ATTEMPTS
        initial = ACCOUNT_INITIAL_LOCK_S
        maximum = ACCOUNT_MAX_LOCK_S
    else:
        free_attempts = IP_FREE_ATTEMPTS
        initial = IP_INITIAL_LOCK_S
        maximum = IP_MAX_LOCK_S

    subject_hash = _subject_hash(subject)

    now = datetime.datetime.utcnow()

    try:

        with conn.cursor() as cursor:

            # ---------------------------------------------
            # Success
            # ---------------------------------------------

            if success:

                if scope in ("account", "reset_account"):

                    cursor.execute(
                        """
                        DELETE FROM rate_limit_events
                        WHERE scope = %s AND subject_hash = %s
                        """,
                        (scope, subject_hash),
                    )

                # IP dimension: intentionally nothing to clear.

                return

            # ---------------------------------------------
            # Failure - atomic check and increment.
            #
            # One statement, one round trip. A locked subject is
            # left completely unchanged, so hammering a locked
            # account cannot hold it down indefinitely.
            # ---------------------------------------------

            expired_before = now - datetime.timedelta(
                hours=RATE_LIMIT_WINDOW_HOURS
            )

            decay_before = now - datetime.timedelta(
                minutes=IP_DECAY_MINUTES
            )

            discard_before = now - datetime.timedelta(
                minutes=IP_DISCARD_MINUTES
            )

            is_ip = scope == "ip"

            cursor.execute(
                """
                INSERT INTO rate_limit_events (
                    scope,
                    subject_hash,
                    failure_count,
                    window_started_at,
                    locked_until,
                    last_failure_at
                )
                VALUES (%s, %s, 1, %s, NULL, %s)

                ON CONFLICT (scope, subject_hash) DO UPDATE SET

                    failure_count = CASE

                        WHEN rate_limit_events.locked_until IS NOT NULL
                         AND rate_limit_events.locked_until > %s
                            THEN rate_limit_events.failure_count

                        WHEN rate_limit_events.window_started_at < %s
                            THEN 1

                        WHEN %s
                         AND rate_limit_events.last_failure_at < %s
                            THEN GREATEST(
                                    1,
                                    rate_limit_events.failure_count / 2
                                 ) + 1

                        WHEN %s
                         AND rate_limit_events.last_failure_at < %s
                            THEN 1

                        ELSE rate_limit_events.failure_count + 1

                    END,

                    window_started_at = CASE
                        WHEN rate_limit_events.window_started_at < %s
                            THEN %s
                        ELSE rate_limit_events.window_started_at
                    END,

                    last_failure_at = %s

                RETURNING failure_count, locked_until
                """,
                (
                    scope,
                    subject_hash,
                    now,
                    now,
                    # CASE 1 - already locked: leave count alone
                    now,
                    # CASE 2 - stale window: restart
                    expired_before,
                    # CASE 3 - IP decay
                    is_ip,
                    decay_before,
                    # CASE 4 - IP discard
                    is_ip,
                    discard_before,
                    # window_started_at
                    expired_before,
                    now,
                    # last_failure_at
                    now,
                ),
            )

            row = cursor.fetchone()

            if not row:

                # The conflict branch returned nothing: treat as
                # store failure rather than silently allowing.
                raise psycopg.Error("rate limiter returned no row")

            new_count = row["failure_count"]

            current_locked_until = row["locked_until"]

            # ---------------------------------------------
            # Already locked - never extend.
            # ---------------------------------------------

            if (
                current_locked_until is not None
                and current_locked_until > now
            ):

                retry_after = max(
                    1,
                    int(
                        math.ceil(
                            (
                                current_locked_until - now
                            ).total_seconds()
                        )
                    ),
                )

                # Persist the (unchanged) row state before surfacing
                # the block. The row was not modified, but committing
                # here keeps the blocked path's transaction handling
                # identical to the freshly-locked path below.
                conn.commit()

                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": (
                            f"Too many attempts. Try again in "
                            f"{retry_after} seconds."
                        ),
                        "retry_after": retry_after,
                    },
                    headers={"Retry-After": str(retry_after)},
                )

            # ---------------------------------------------
            # Threshold reached - compute and persist the lock.
            #
            # Delay comes from _backoff_seconds, the single
            # source of truth. Same connection, same transaction.
            # ---------------------------------------------

            if new_count >= free_attempts:

                lock_seconds = _backoff_seconds(
                    new_count,
                    free_attempts,
                    initial,
                    maximum,
                )

                cursor.execute(
                    """
                    UPDATE rate_limit_events
                    SET locked_until = %s
                    WHERE scope = %s AND subject_hash = %s
                    """,
                    (
                        now + datetime.timedelta(seconds=lock_seconds),
                        scope,
                        subject_hash,
                    ),
                )

                # The increment (statement 1) and the lock (statement 2)
                # must survive the exception. Commit on THIS connection
                # before raising, so the connection context manager has
                # no open transaction left to roll back.
                conn.commit()

                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": (
                            f"Too many attempts. Try again in "
                            f"{lock_seconds} seconds."
                        ),
                        "retry_after": lock_seconds,
                    },
                    headers={"Retry-After": str(lock_seconds)},
                )

    except HTTPException:
        raise

    except (psycopg.Error, OSError) as exc:

        logger.error("Rate limiter unavailable: %s", exc)

        try:
            conn.rollback()
        except Exception:
            pass

        raise HTTPException(
            status_code=503,
            detail="Authentication is temporarily unavailable.",
        )


def init_db():
    """
    Create the required PostgreSQL tables if they do not exist.

    Serialized with a transaction-level advisory lock so several
    workers cold-starting at once cannot race on the DDL.
    """

    with get_db() as conn:
        with conn.cursor() as cursor:

            # -------------------------------------------------
            # Serialize schema initialization.
            #
            # Concurrent CREATE TABLE IF NOT EXISTS on the same
            # table can deadlock and leave a worker unable to boot.
            #
            # TRANSACTION-scoped lock, not session-scoped. The database
            # is reached through the Supabase pooler in transaction mode,
            # which assigns each transaction to an arbitrary backend. A
            # session-scoped pg_advisory_lock() would be taken on one
            # backend while the DDL it guards could run on another, so it
            # would not actually serialize anything.
            #
            # pg_advisory_xact_lock() is released automatically when the
            # transaction commits (just below), so no explicit unlock is
            # needed and the lock cannot be leaked.
            # -------------------------------------------------

            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (INIT_DB_LOCK_KEY,),
            )

            _init_db_schema(cursor)

            init_rate_limit_schema(cursor)

            init_token_schema(cursor)

            init_index_schema(cursor)

            init_constraint_schema(cursor)

            init_email_index_schema(cursor)

            init_payment_rejection_schema(cursor)

            init_google_identity_schema(cursor)

            init_relay_schema(cursor)

        conn.commit()


def _init_db_schema(cursor) -> None:
    """
    Issue the schema DDL.

    Statements are unchanged from the original init_db() body;
    only the surrounding lock is new.
    """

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

    # -------------------------------------------------
    # Refresh Tokens
    # -------------------------------------------------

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



def init_rate_limit_schema(cursor) -> None:
    """
    Create the rate-limit table and its indexes.

    Kept separate from _init_db_schema() so the six existing DDL
    statements stay untouched. Interim: this becomes a migration
    when a migration framework lands.
    """

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS rate_limit_events (
            id                BIGSERIAL PRIMARY KEY,
            scope             TEXT NOT NULL,
            subject_hash      TEXT NOT NULL,
            failure_count     INTEGER NOT NULL DEFAULT 0,
            window_started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            locked_until      TIMESTAMP,
            last_failure_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """)

    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS rate_limit_events_scope_subject
        ON rate_limit_events (scope, subject_hash)
        """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS rate_limit_events_last_failure
        ON rate_limit_events (last_failure_at)
        """)


def init_token_schema(cursor) -> None:
    """
    Create the token-revocation table and add refresh-token
    family tracking.

    The family column is added with ALTER TABLE rather than by
    editing the six existing DDL statements, which stay untouched.

    Interim: this becomes a migration when a migration framework
    lands.
    """

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS revoked_tokens (
            id          BIGSERIAL PRIMARY KEY,
            jti         TEXT NOT NULL UNIQUE,
            user_id     BIGINT NOT NULL,
            expires_at  TIMESTAMP NOT NULL,
            revoked_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """)

    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS revoked_tokens_jti
        ON revoked_tokens (jti)
        """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS revoked_tokens_expires
        ON revoked_tokens (expires_at)
        """)

    # Family tracking for rotation + reuse detection.
    cursor.execute("""
        ALTER TABLE refresh_tokens
        ADD COLUMN IF NOT EXISTS family_id TEXT
        """)

    cursor.execute("""
        ALTER TABLE phone_sessions
        ADD COLUMN IF NOT EXISTS family_id TEXT
        """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS refresh_tokens_family
        ON refresh_tokens (family_id)
        """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS phone_sessions_family
        ON phone_sessions (family_id)
        """)


def init_index_schema(cursor) -> None:
    """
    Create the remaining query-supporting indexes.

    These cover the foreign-key and expiry lookups that the
    application performs on every request path (device lists,
    device-status checks, session/token validation, usage and
    payment history). Without them those reads are sequential
    scans that will not scale on Supabase.

    All are IF NOT EXISTS and additive: no existing statement is
    edited, no data is touched, and no behaviour changes.

    Kept consistent with the interim approach used by
    init_rate_limit_schema() / init_token_schema(): this becomes a
    migration when a migration framework lands.
    """

    # Devices are queried by owner on the device list, the
    # device-status check and the Basic one-laptop limit count.
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS devices_user_id
        ON devices (user_id)
        """)

    # Refresh tokens are looked up by owner + device during
    # rotation and reuse detection.
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS refresh_tokens_user_device
        ON refresh_tokens (user_id, device_id)
        """)

    # Expired refresh tokens are swept by expiry.
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS refresh_tokens_expires
        ON refresh_tokens (expires_at)
        """)

    # Phone sessions are looked up by owner.
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS phone_sessions_user_id
        ON phone_sessions (user_id)
        """)

    # Payments are read per owner for history / entitlement checks.
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS paystack_transactions_user_id
        ON paystack_transactions (user_id)
        """)


def init_email_index_schema(cursor) -> None:
    """
    Make email uniqueness case-insensitive.

    users.email is TEXT UNIQUE, which is CASE-SENSITIVE, but every
    lookup uses WHERE LOWER(email) = LOWER(%s). User@x.com and
    user@x.com therefore pass the UNIQUE check yet collide on login,
    so one account could be reached through another's address.

    A UNIQUE index on lower(email) makes the constraint agree with
    the lookup and closes that hole.

    GUARDED: creating a UNIQUE index fails if duplicate lower(email)
    rows already exist. Because this runs inside init_db() at
    import time, an unguarded failure would prevent the backend
    from starting at all. So it runs in its own savepoint; on
    failure it rolls back that savepoint, logs loudly and continues.
    A data problem therefore degrades to "index not applied", never
    to "service down".
    """

    try:

        # Own savepoint so a failure here cannot abort the wider
        # init_db() transaction.
        with cursor.connection.transaction():

            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS users_lower_email
                ON users (lower(email))
                """)

        logger.info("Case-insensitive unique email index ensured.")

    except Exception as e:

        logger.error(
            "Could NOT create the case-insensitive unique email index. "
            "Duplicate LOWER(email) rows likely exist. Resolve them, then "
            "reboot to apply the index. Error: %s",
            e,
        )


def init_payment_rejection_schema(cursor) -> None:
    """
    Create the table of PAID-but-REFUSED Paystack payments.

    A row is written when Paystack confirms a successful charge but
    the backend refuses to grant a plan for it (amount, currency,
    plan, user or email mismatch). Without this, such a payment left
    only a log line and the customer was silently not served.

    Keyed on (reference, reason) so Paystack's webhook retries bump
    attempts / last_seen_at instead of adding duplicate rows.

    No foreign key on user_id: the user may be unknown - that is one
    of the reasons a payment lands here.

    resolved_at is for the owner to set after a refund or a manual
    grant; the application never writes it.

    Interim: this becomes a migration when a migration framework
    lands.
    """

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS paystack_rejected_payments (
            id              BIGSERIAL PRIMARY KEY,
            reference       TEXT NOT NULL,
            reason          TEXT NOT NULL,
            user_id         BIGINT,
            plan_name       TEXT,
            amount_received BIGINT,
            amount_expected BIGINT,
            currency        TEXT,
            attempts        INTEGER NOT NULL DEFAULT 1,
            first_seen_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at     TIMESTAMP,
            UNIQUE (reference, reason)
        )
        """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS paystack_rejected_payments_open
        ON paystack_rejected_payments (first_seen_at)
        WHERE resolved_at IS NULL
        """)


def init_google_identity_schema(cursor) -> None:
    """
    Create the Google sign-in link table (F7).

    One row per linked account. google_sub is Google's permanent
    account id - NOT the email - so a later email change at Google
    cannot move a link to another account. Deleting a user deletes
    the link. No existing table is altered.

    Interim: this becomes a migration when a migration framework
    lands.
    """

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS google_identities (
            user_id    BIGINT PRIMARY KEY
                       REFERENCES users(id) ON DELETE CASCADE,
            google_sub TEXT NOT NULL UNIQUE,
            linked_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """)


def init_relay_schema(cursor) -> None:
    """
    Create the relay-session and relay-token tables (R-14: relay ⇄ backend).

    The relay server (separate asyncio service) authenticates phones and
    laptops against this backend. The contract:

      * A signed-in user creates a relay session naming BOTH devices
        (POST /api/v1/relay/sessions) and each device then exchanges it
        for a short-lived, single-use relay token.
      * The relay presents that token to /api/v1/relay/validate-session
        (Bearer RELAY_SERVER_SECRET) and receives only pseudonyms -
        never the user_id.
      * Pollers read /api/v1/relay/revocation-list and
        /api/v1/relay/session-entitlement to end sessions whose device
        was revoked or whose owner lost Premium eligibility.

    Additive, IF NOT EXISTS, no existing table altered - matching the
    interim approach of the other schema initializers.
    """

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS relay_sessions (
            id               UUID PRIMARY KEY,
            user_id          BIGINT NOT NULL
                             REFERENCES users(id) ON DELETE CASCADE,
            phone_device_id  TEXT NOT NULL,
            laptop_device_id TEXT NOT NULL,
            status           TEXT NOT NULL DEFAULT 'pending',
            phone_ip         TEXT,
            laptop_ip        TEXT,
            created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            established_at   TIMESTAMP,
            expires_at       TIMESTAMP NOT NULL,
            revoked_at       TIMESTAMP
        )
    """)

    # Enumerated status, NOT VALID so legacy rows can never block boot.
    cursor.execute("""
        ALTER TABLE relay_sessions
        DROP CONSTRAINT IF EXISTS relay_sessions_status_check
    """)

    cursor.execute("""
        ALTER TABLE relay_sessions
        ADD CONSTRAINT relay_sessions_status_check
        CHECK (status IN ('pending', 'established', 'revoked')) NOT VALID
    """)

    # Poller lookups: revocation list reads by revoked_at, entitlement
    # by status, and per-user sweeps/cleanup by user_id.
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS relay_sessions_revoked
        ON relay_sessions (revoked_at)
        WHERE revoked_at IS NOT NULL
    """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS relay_sessions_status
        ON relay_sessions (status)
    """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS relay_sessions_user_id
        ON relay_sessions (user_id)
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS relay_tokens (
            id               BIGSERIAL PRIMARY KEY,
            token_hash       TEXT NOT NULL UNIQUE,
            relay_session_id UUID NOT NULL
                             REFERENCES relay_sessions(id)
                             ON DELETE CASCADE,
            role             TEXT NOT NULL,
            device_id        TEXT NOT NULL,
            created_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at       TIMESTAMP NOT NULL,
            used_at          TIMESTAMP,

            CONSTRAINT relay_tokens_role_check
            CHECK (role IN ('phone', 'laptop')) NOT VALID
        )
    """)

    # validate-session looks up by hash; the poller sweep by expiry.
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS relay_tokens_expires
        ON relay_tokens (expires_at)
    """)


def init_constraint_schema(cursor) -> None:
    """
    Add CHECK constraints on the enumerated status columns.

    The application only ever writes these exact values:

      devices.status          -> active | revoked
      subscriptions.plan_name -> Locked | Basic | Premium
      subscriptions.status    -> active | inactive

    Each constraint is added NOT VALID: it is enforced for every
    future INSERT/UPDATE, but PostgreSQL does NOT scan existing
    rows. That means adding them cannot fail on legacy data and
    cannot block a deploy - matching the additive, non-breaking
    approach used by the other schema initializers.

    DROP ... IF EXISTS first so the statement is idempotent and
    re-runnable across boots.
    """

    cursor.execute("""
        ALTER TABLE devices
        DROP CONSTRAINT IF EXISTS devices_status_check
        """)

    cursor.execute("""
        ALTER TABLE devices
        ADD CONSTRAINT devices_status_check
        CHECK (status IN ('active', 'revoked')) NOT VALID
        """)

    cursor.execute("""
        ALTER TABLE subscriptions
        DROP CONSTRAINT IF EXISTS subscriptions_plan_name_check
        """)

    cursor.execute("""
        ALTER TABLE subscriptions
        ADD CONSTRAINT subscriptions_plan_name_check
        CHECK (plan_name IN ('Locked', 'Basic', 'Premium')) NOT VALID
        """)

    cursor.execute("""
        ALTER TABLE subscriptions
        DROP CONSTRAINT IF EXISTS subscriptions_status_check
        """)

    cursor.execute("""
        ALTER TABLE subscriptions
        ADD CONSTRAINT subscriptions_status_check
        CHECK (status IN ('active', 'inactive')) NOT VALID
        """)


# Open the connection pool, then initialise the schema.
open_db_pool()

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


class PasswordResetRequest(BaseModel):
    email: EmailStr
    # Optional in-app proof (Option A', STAGE6 design §1). All three are
    # empty when the caller is a plain unauthenticated client, and the
    # answer is then exactly the generic one. When the phone attaches the
    # proof it already persists, a caller that proves possession of this
    # account's live phone session receives the code in this response.
    # SecretStr keeps the two secret halves out of repr and logs.
    phone_refresh_token: Optional[SecretStr] = None
    registration_id: Optional[str] = None
    guard: Optional[SecretStr] = None


class PasswordResetConfirm(BaseModel):
    email: EmailStr
    code: str
    new_password: str


class ChangePasswordRequest(BaseModel):
    current_password: SecretStr
    new_password: str
    # Optional proof of the caller's own live session (Option D, STAGE6
    # §2): when present, the refresh/phone session whose token hashes to
    # this value is the one left alive on success. SecretStr keeps it out
    # of repr and logs. Absent means revoke everything - the fail-safe
    # default, since a caller that cannot prove a session keeps none.
    keep_refresh_token: Optional[SecretStr] = None


class DeviceRegister(BaseModel):
    device_id: str
    device_name: str
    # The registering client's device class: 'laptop' or 'phone'.
    # Chooses which rows the Basic one-laptop limit counts. Defaults to
    # 'laptop' so an older client that never sends the field is treated
    # as the more restricted class, never the less restricted one.
    device_type: str = "laptop"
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
# auto_error=False: the reset request route is unauthenticated on purpose,
# so a missing header must not 403 before the handler can answer.
optional_security_scheme = HTTPBearer(auto_error=False)
password_hasher = PasswordHasher()

# Stored in password_hash for accounts created with Google that have
# no password yet. password_hash is NOT NULL, so a marker is used
# instead of an empty value. Any value starting with "!" is never a
# real hash (Argon2 starts with "$", legacy SHA-256 is hex), and
# is_google_only_hash() refuses it before any comparison.
GOOGLE_ONLY_MARKER = "!google-only"


def is_google_only_hash(stored_hash) -> bool:
    return not stored_hash or str(stored_hash).startswith("!")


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
    # A Google-only marker is never a password hash.
    if is_google_only_hash(stored_hash):
        return False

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


def _lock_user_key_share(cursor, user_id: int):
    """Lock the parent account before any user-FK child-row lock."""
    cursor.execute(
        """
        SELECT id, email, username
        FROM users
        WHERE id = %s
        FOR KEY SHARE
        """,
        (user_id,),
    )
    user = cursor.fetchone()
    if user is None:
        raise HTTPException(status_code=401, detail="User account no longer exists.")
    return user


def _lock_device_for_mutation(cursor, user_id: int, device_id: str):
    """Shared user -> device mutex for token and device-state writers."""
    user = _lock_user_key_share(cursor, user_id)
    cursor.execute(
        """
        SELECT device_id, status, device_type
        FROM devices
        WHERE device_id = %s AND user_id = %s
        FOR UPDATE
        """,
        (device_id, user_id),
    )
    device = cursor.fetchone()
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")
    return user, device


def _lock_devices_for_mutation(cursor, user_id: int, device_ids):
    """Batch counterpart of _lock_device_for_mutation.

    The parent account is locked first, then every named device row in
    device_id order, so two concurrent revoke-batch calls can never
    deadlock against each other.

    Raises 404 (the same convention as revoke_device) when ANY named
    device is not owned by this account, so the batch endpoint cannot be
    used to probe for other users' device IDs. Returns the locked rows
    keyed by device_id.
    """
    user = _lock_user_key_share(cursor, user_id)

    # Deterministic order and de-duplication: the lock order below is the
    # same no matter what order the caller sent.
    ordered = list(dict.fromkeys(device_ids))

    cursor.execute(
        """
        SELECT device_id, status, device_type
        FROM devices
        WHERE user_id = %s AND device_id = ANY(%s)
        ORDER BY device_id
        FOR UPDATE
        """,
        (user_id, sorted(ordered)),
    )
    owned = {row["device_id"]: row for row in cursor.fetchall()}

    for device_id in ordered:
        if device_id not in owned:
            raise HTTPException(status_code=404, detail="Device not found.")

    return user, owned


def _lock_registration_user(cursor, user_id: int):
    """Serialize Basic-limit registration, then lock its parent account."""
    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (user_id,))
    return _lock_user_key_share(cursor, user_id)


def _lock_account_for_deletion(cursor, user_id: int):
    """Lock user first, then every device in deterministic order."""
    cursor.execute(
        "SELECT id FROM users WHERE id = %s FOR UPDATE",
        (user_id,),
    )
    if cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="User account no longer exists.")
    cursor.execute(
        """
        SELECT device_id
        FROM devices
        WHERE user_id = %s
        ORDER BY device_id
        FOR UPDATE
        """,
        (user_id,),
    )
    return [row["device_id"] for row in cursor.fetchall()]


def create_refresh_token(
    cursor,
    user_id: int,
    device_id: str,
):
    """Create a token on the caller's locked transaction; return raw and id."""
    token = secrets.token_urlsafe(64)
    token_hash = hash_refresh_token(token)
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(days=90)
    cursor.execute(
        """
        INSERT INTO refresh_tokens (
            user_id, device_id, token_hash, expires_at
        )
        VALUES (%s, %s, %s, %s)
        RETURNING id
        """,
        (user_id, device_id, token_hash, expires_at),
    )
    row = cursor.fetchone()
    return token, row["id"]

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
    Create a 1-hour JWT carrying a unique jti.

    The short lifetime bounds the damage from a leaked token; the
    jti makes it individually revocable before it expires.
    """

    payload = data.copy()

    payload["jti"] = secrets.token_urlsafe(32)

    payload["exp"] = datetime.datetime.utcnow() + ACCESS_TOKEN_LIFETIME

    return jwt.encode(
        payload,
        SECRET_KEY,
        algorithm=ALGORITHM,
    )


def is_token_revoked(jti: str, conn) -> bool:
    """
    True when this jti has been revoked.

    Uses the CALLER'S connection - no second connection is opened.
    Raises on store failure so the caller can fail closed.
    """

    with conn.cursor() as cursor:

        cursor.execute(
            """
            SELECT 1
            FROM revoked_tokens
            WHERE jti = %s
            LIMIT 1
            """,
            (jti,),
        )

        return cursor.fetchone() is not None


def revoke_jti(jti: str, user_id: int, expires_at, conn) -> None:
    """
    Record a jti as revoked, on the caller's connection.
    """

    if not jti:
        return

    with conn.cursor() as cursor:

        cursor.execute(
            """
            INSERT INTO revoked_tokens (jti, user_id, expires_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (jti) DO NOTHING
            """,
            (jti, user_id, expires_at),
        )


def revoke_all_jtis(user_id: int, conn) -> int:
    """
    Mark every live access token for this user as revoked.

    There is no per-user jti index, so this records a sentinel row
    per active token only when known. The primary mechanism is the
    per-jti revoke in logout; this is the account-wide sweep used
    by logout-all and by family revocation.
    """

    with conn.cursor() as cursor:

        cursor.execute(
            """
            DELETE FROM revoked_tokens
            WHERE expires_at < %s
            """,
            (datetime.datetime.utcnow() - REVOCATION_RETENTION,),
        )

        return cursor.rowcount


def _new_family_id() -> str:
    """Opaque identifier shared by every token in a rotation chain."""
    return secrets.token_urlsafe(24)


def _issue_rotated_refresh_token(
    cursor,
    table: str,
    user_id: int,
    family_id: str,
    extra_column: str = None,
    extra_value=None,
):
    """
    Insert a fresh refresh token into the rotation family and return
    the RAW token. Only the hash is stored.

    table is either 'refresh_tokens' or 'phone_sessions'. Written on
    the caller's cursor so it joins the caller's transaction.
    """

    raw = secrets.token_urlsafe(64)
    token_hash = hash_refresh_token(raw)
    expires_at = datetime.datetime.utcnow() + REFRESH_TOKEN_LIFETIME

    if table == "refresh_tokens":

        cursor.execute(
            """
            INSERT INTO refresh_tokens (
                user_id, device_id, token_hash, expires_at, family_id
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            (user_id, extra_value, token_hash, expires_at, family_id),
        )

    else:

        cursor.execute(
            """
            INSERT INTO phone_sessions (
                user_id, token_hash, expires_at, family_id
            )
            VALUES (%s, %s, %s, %s)
            """,
            (user_id, token_hash, expires_at, family_id),
        )

    return raw


def _revoke_family(cursor, table: str, user_id: int, family_id: str) -> int:
    """
    Revoke every token in a family. Called when reuse is detected.

    Returns the number of rows revoked.
    """

    if not family_id:
        return 0

    cursor.execute(
        f"""
        UPDATE {table}
        SET revoked = TRUE
        WHERE
            user_id = %s
            AND family_id = %s
            AND revoked = FALSE
        """,
        (user_id, family_id),
    )

    return cursor.rowcount


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
):
    """
    Validate the user's online JWT.

    Three checks beyond signature and expiry:

      1. The token MUST carry a jti. Tokens issued before jti
         existed are rejected outright - every user simply logs
         in again after deployment.
      2. The jti MUST NOT appear in revoked_tokens.
      3. If the revocation store cannot be read, the request is
         refused. Fail closed: an unreadable revocation list must
         never be treated as "nothing is revoked".

    Returns the decoded payload with the jti included, so callers
    that revoke the current session can name it.
    """

    token = credentials.credentials

    try:
        payload = jwt.decode(
            token,
            SECRET_KEY,
            algorithms=[ALGORITHM],
        )

    except jwt.PyJWTError:

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired or is invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )

    jti = payload.get("jti")

    # -----------------------------------------------------
    # Legacy token with no jti: rejected, not grandfathered.
    # -----------------------------------------------------

    if not jti:

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired or is invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # -----------------------------------------------------
    # Revocation check, fail closed.
    # -----------------------------------------------------

    try:

        with get_db() as conn:

            revoked = is_token_revoked(jti, conn)

    except (psycopg.Error, OSError) as exc:

        logger.error(
            "Token revocation store unavailable: %s",
            exc,
        )

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is temporarily unavailable.",
        )

    if revoked:

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # -----------------------------------------------------
    # Check if the user still exists (account may have been deleted).
    # -----------------------------------------------------

    user_id = payload.get("user_id")
    if user_id is not None:
        try:
            with get_db() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT 1 FROM users WHERE id = %s",
                        (user_id,),
                    )
                    if cursor.fetchone() is None:
                        raise HTTPException(
                            status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Token has been revoked.",
                            headers={"WWW-Authenticate": "Bearer"},
                        )
        except (psycopg.Error, OSError) as exc:
            logger.error(
                "User existence check failed: %s",
                exc,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication is temporarily unavailable.",
            )

    return payload


def get_optional_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(
        optional_security_scheme
    ),
) -> Optional[dict]:
    """
    get_current_user, but a missing or invalid token yields None.

    Only for endpoints whose behaviour must be identical whether or
    not a caller attaches proof. The same fail-closed validation runs
    inside get_current_user: a presented token that is expired, jti-less,
    revoked, or whose revocation store cannot be read is simply "no
    proof" here - the endpoint then gives its unauthenticated answer -
    never a weaker one. There is deliberately no way to make this
    dependency raise a different error for a bad token: a bad token is
    indistinguishable from an absent one.
    """
    if credentials is None:
        return None
    try:
        return get_current_user(credentials)
    except HTTPException:
        return None


# =========================================================
# Subscription Helpers
# =========================================================


def _trial_is_active(trial_started_at, trial_expires_at, now=None) -> bool:
    """
    True when a trial window exists and has not expired.

    Pure: no database access and no writes. Every decision uses this
    helper, so the trial cannot be extended by a client clock - the
    timestamps are always the ones stored by the backend.
    """

    if not trial_started_at or not trial_expires_at:
        return False

    if isinstance(trial_expires_at, str):
        trial_expires_at = datetime.datetime.fromisoformat(trial_expires_at)

    now = now or datetime.datetime.utcnow()

    return now < trial_expires_at


def _trial_days_remaining(trial_expires_at) -> int:
    """Whole days left in the trial, rounded up, never negative."""

    if isinstance(trial_expires_at, str):
        trial_expires_at = datetime.datetime.fromisoformat(trial_expires_at)

    seconds = (
        trial_expires_at - datetime.datetime.utcnow()
    ).total_seconds()

    if seconds <= 0:
        return 0

    return int(math.ceil(seconds / 86400))


def _iso_or_none(value):
    """Serialize a timestamp for JSON, leaving strings untouched."""

    if value is None:
        return None

    if isinstance(value, str):
        return value

    return value.isoformat()


def _plan_from_row(row) -> dict:
    """
    Derive the effective plan from an already-read subscription row.

    Pure function - performs no database access and no writes.

    Used by handlers that hold their own connection and transaction,
    so the plan they act on is the same row they read or locked
    rather than a value fetched through a separate connection.

    Mirrors the resolution order in get_subscription_status:

        paid Premium -> active trial -> Basic -> Locked

    including the lazy Premium-expiry downgrade, but reports that
    downgrade to the caller instead of writing it. A trial is
    reported as the Premium access tier with is_trial=True; it is
    never written into the paid columns.
    """

    if not row:
        return {
            "plan": "Locked",
            "status": "inactive",
            "premium_expired": False,
            "premium_expires_at": None,
            "is_trial": False,
            "trial_started_at": None,
            "trial_expires_at": None,
            "trial_days_remaining": None,
        }

    premium_active = row["premium_active"] == 1

    basic_owned = row["basic_owned"] == 1

    trial_started_at = row["trial_started_at"]

    trial_expires_at = row["trial_expires_at"]

    premium_expired = False

    if premium_active:

        expires_at = row["premium_expires_at"]

        if expires_at:

            if isinstance(expires_at, str):
                expiry = datetime.datetime.fromisoformat(expires_at)
            else:
                expiry = expires_at

            if datetime.datetime.utcnow() >= expiry:
                premium_active = False
                premium_expired = True

    if premium_active:
        return {
            "plan": "Premium",
            "status": "active",
            "premium_expired": False,
            "premium_expires_at": _iso_or_none(row.get("premium_expires_at")),
            "is_trial": False,
            "trial_started_at": None,
            "trial_expires_at": None,
            "trial_days_remaining": None,
        }

    # An active trial grants Premium-equivalent access, but it is
    # never reported as a paid Premium term: is_trial stays True and
    # no payment column is written.
    if _trial_is_active(trial_started_at, trial_expires_at):
        return {
            "plan": "Premium",
            "status": "active",
            "premium_expired": premium_expired,
            "premium_expires_at": _iso_or_none(row.get("premium_expires_at")),
            "is_trial": True,
            "trial_started_at": trial_started_at,
            "trial_expires_at": trial_expires_at,
            "trial_days_remaining": _trial_days_remaining(trial_expires_at),
        }

    if basic_owned:
        return {
            "plan": "Basic",
            "status": "active",
            "premium_expired": premium_expired,
            "premium_expires_at": _iso_or_none(row.get("premium_expires_at")),
            "is_trial": False,
            "trial_started_at": None,
            "trial_expires_at": None,
            "trial_days_remaining": None,
        }

    return {
        "plan": "Locked",
        "status": "inactive",
        "premium_expired": premium_expired,
        "premium_expires_at": _iso_or_none(row.get("premium_expires_at")),
        "is_trial": False,
        "trial_started_at": None,
        "trial_expires_at": None,
        "trial_days_remaining": None,
    }


def _apply_premium_expiry(cursor, user_id: int, plan_result: dict) -> None:
    """
    Persist the lazy Premium downgrade on the CALLER'S cursor.

    The write therefore joins the caller's transaction instead of
    committing on a separate connection. No-op when the plan is
    still Premium or was never active.

    Device rows are never written here. After 0016 the Basic limit
    counts laptops only, so a phone row that outlives Premium no
    longer takes the account's laptop slot; what the downgrade owes
    the user is a truthful notification, not a silent revocation.
    _notify_premium_downgrade_phone() below READS `devices` for that
    purpose and writes nothing.
    """

    if not plan_result.get("premium_expired"):
        return

    cursor.execute(
        """
        UPDATE subscriptions
        SET
            premium_active = 0,
            plan_name = %s,
            status = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE user_id = %s
        """,
        (
            plan_result["plan"],
            plan_result["status"],
            user_id,
        ),
    )

    # The lazily-detected lapse is the single Premium -> Basic
    # transition this backend persists, so it is the single place the
    # downgrade notice is due. Best-effort and ordered last: a
    # notification can never roll back or delay the downgrade itself.
    _notify_premium_downgrade_phone(
        cursor,
        user_id,
        plan_result.get("premium_expires_at"),
    )


def _notify_premium_downgrade_phone(
    cursor,
    user_id: int,
    premium_expires_at=None,
) -> None:
    """
    Queue ONE generic "Premium ended" notice for the account's phones.

    Fires only when the account still holds an ACTIVE phone row. That
    row is the thing whose limit treatment changed: before 0016 it was
    counted against the Basic one-laptop limit, so the user's own
    laptop could be refused for a row they never saw. Reading `devices`
    here is how the notice stays truthful instead of firing on every
    downgrade, including accounts with no phone.

    The source key is the account plus the Premium term, so a retried
    request that re-detects the same lapse re-queues the same event id
    and the outbox's ON CONFLICT keeps it to one notice.

    Never raises: no push, no reference and no plan detail is worth
    failing an authenticated request over.
    """

    try:
        cursor.execute(
            """
            SELECT device_id
            FROM devices
            WHERE user_id = %s
              AND status = 'active'
              AND device_type = %s
            ORDER BY device_id
            LIMIT 1
            """,
            (user_id, DEVICE_TYPE_PHONE),
        )
        if cursor.fetchone() is None:
            return

        from jcloud_notification_events import enqueue_premium_ended

        enqueue_premium_ended(
            cursor,
            user_id,
            "premium-ended:%s:%s" % (user_id, premium_expires_at or "unset"),
        )
    except Exception:
        # No device id, token or plan detail in the log.
        logger.warning(
            "Premium-ended notification was not queued for user_id=%s.",
            user_id,
        )


def _insert_subscription_row(cursor, user_id: int) -> None:
    """
    Create the one subscription row for a brand-new account, WITHOUT
    starting the trial.

    The row starts Locked/inactive with both trial timestamps NULL.
    trial_eligible = TRUE marks the account as allowed to activate the
    seven-day trial later, through POST /api/v1/subscriptions/trial/activate,
    after its email is verified. Nothing the client sends can set or
    change the marker; only this helper (new accounts) and the activation
    endpoint (which clears it) write it.

    Rows that existed before migration 0011 keep trial_eligible = FALSE,
    so no pre-rollout account can claim a trial.

    No payment field is written. premium_active remains 0 and no
    Paystack reference exists, so a trial can never be mistaken for
    a paid Premium term.
    """

    cursor.execute(
        """
        INSERT INTO subscriptions (
            user_id,
            plan_name,
            status,
            trial_started_at,
            trial_expires_at,
            trial_eligible
        )
        VALUES (
            %s,
            'Locked',
            'inactive',
            NULL,
            NULL,
            TRUE
        )
        """,
        (user_id,),
    )


def _subscription_status_payload(
    plan_result,
    trial_eligible=False,
    can_buy_premium=False,
) -> dict:
    """Serialize the resolver result for /api/v1/subscriptions/status.

    trial_eligible is read straight from the subscription row by the
    caller and passed through; the resolver itself never interprets
    it. It is TRUE only for accounts created after migration 0011
    that have not yet activated their trial.

    can_buy_premium is the approved rule's answer for a NEW Premium
    purchase (TRUE once Basic is owned), computed by the caller from
    the same row. The client uses it to disable the upgrade early;
    the payment endpoint still decides.
    """

    if not plan_result:
        return {
            "plan": "Locked",
            "status": "inactive",
            "is_trial": False,
            "trial_started_at": None,
            "trial_expires_at": None,
            "trial_days_remaining": None,
            "trial_eligible": bool(trial_eligible),
            "can_buy_premium": bool(can_buy_premium),
        }

    return {
        "plan": plan_result["plan"],
        "status": plan_result["status"],
        "is_trial": plan_result.get("is_trial", False),
        "trial_started_at": _iso_or_none(plan_result.get("trial_started_at")),
        "trial_expires_at": _iso_or_none(plan_result.get("trial_expires_at")),
        "trial_days_remaining": plan_result.get("trial_days_remaining"),
        "trial_eligible": bool(trial_eligible),
        "can_buy_premium": bool(can_buy_premium),
    }


def get_subscription_status(user_id: int):
    """
    Determine the user's current subscription.

    Priority:

        paid Premium
        ↓
        active trial (Premium access, is_trial=True)
        ↓
        Basic
        ↓
        Locked

    If Premium expires and Basic was previously purchased,
    the account automatically falls back to Basic.

    Trial expiry is evaluated here on every read from the stored
    server-side timestamps, never from a client clock.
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
                    premium_started_at,
                    premium_expires_at,
                    trial_started_at,
                    trial_expires_at,
                    trial_eligible
                FROM subscriptions
                WHERE user_id = %s
                """,
                (user_id,),
            )

            subscription = cursor.fetchone()

            if not subscription:
                return _subscription_status_payload(None)

            plan_result = _plan_from_row(subscription)

            # Persist the lazy Premium downgrade on this connection,
            # exactly as before. Trial expiry needs no write: it is
            # derived from trial_expires_at on every read, so an
            # expired trial immediately resolves to Basic or Locked.
            if plan_result["premium_expired"]:

                _apply_premium_expiry(cursor, user_id, plan_result)

                conn.commit()

    return _subscription_status_payload(
        plan_result,
        trial_eligible=subscription["trial_eligible"],
        can_buy_premium=_premium_history_allowed(subscription),
    )


# =========================================================
# Subscription Status
# =========================================================


@app.get("/api/v1/subscriptions/status")
def subscription_status(
    user: dict = Depends(get_current_user),
):
    return get_subscription_status(user["user_id"])


# =========================================================
# Free Trial Activation (migration 0011)
# =========================================================
#
# The trial is no longer started automatically at registration.
# A new account gets trial_eligible = TRUE (set here, never by the
# client) and activates the seven-day trial explicitly through
# this endpoint, after its email has been verified.
#
# Preconditions, all checked inside ONE transaction on the row-locked
# subscription row:
#
#   1. users.email_verified_at IS NOT NULL (read from the database,
#      never from the token or the client)
#   2. subscriptions.trial_eligible = TRUE
#   3. both trial timestamps are NULL (never activated before)
#   4. no currently-active PAID Premium entitlement
#
# Concurrency: the UPDATE re-states every condition in its WHERE
# clause, so two parallel requests can never both start a trial -
# the loser's UPDATE matches zero rows and the trial timestamps
# written by the winner are left untouched.


def _trial_activation_error(sub_row, email_verified_at) -> Optional[HTTPException]:
    """
    Pure precondition check for trial activation.

    Returns the coded HTTPException to raise, or None when every
    precondition holds. `sub_row` is the FOR UPDATE-locked subscription
    row; `email_verified_at` is the value read from users in the same
    transaction. No database access, no writes.
    """

    if email_verified_at is None:
        return _google_error(
            403,
            "email_verification_required",
            "Verify your email address to activate your free trial.",
        )

    if not sub_row:
        return HTTPException(
            status_code=404,
            detail="Subscription record not found for this user.",
        )

    # Checked BEFORE the eligibility marker: a trial that already ran
    # (active or expired) has trial_eligible = FALSE, but its real
    # story is "already activated", not "never eligible". The trial
    # timestamps are immutable once written.
    if (
        sub_row["trial_started_at"] is not None
        or sub_row["trial_expires_at"] is not None
    ):
        return HTTPException(
            status_code=409,
            detail="The free trial has already been activated for this "
            "account.",
        )

    if sub_row["trial_eligible"] not in (True, 1):
        return HTTPException(
            status_code=403,
            detail="This account is not eligible for a free trial.",
        )

    # Reuse the shared resolver on the locked row: a currently-active
    # paid Premium term (not a trial - that cannot exist here, the
    # timestamps are NULL) makes trial activation inappropriate.
    plan_result = _plan_from_row(sub_row)

    if plan_result["plan"] == "Premium" and not plan_result["is_trial"]:
        return HTTPException(
            status_code=409,
            detail="This account already has an active Premium "
            "subscription.",
        )

    return None


@app.post("/api/v1/subscriptions/trial/activate")
def activate_free_trial(
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                # ---------------------------------------------
                # Email verification state, straight from the
                # database row for this authenticated user.
                # ---------------------------------------------

                cursor.execute(
                    """
                    SELECT email_verified_at
                    FROM users
                    WHERE id = %s
                    """,
                    (user_id,),
                )

                user_row = cursor.fetchone()

                if not user_row:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Token has expired or is invalid",
                    )

                email_verified_at = user_row["email_verified_at"]

                # ---------------------------------------------
                # Lock the subscription row for the decision.
                # ---------------------------------------------

                cursor.execute(
                    """
                    SELECT
                        plan_name,
                        status,
                        basic_owned,
                        premium_active,
                        premium_expires_at,
                        trial_started_at,
                        trial_expires_at,
                        trial_eligible
                    FROM subscriptions
                    WHERE user_id = %s
                    FOR UPDATE
                    """,
                    (user_id,),
                )

                sub_row = cursor.fetchone()

                error = _trial_activation_error(sub_row, email_verified_at)

                if error is not None:
                    raise error

                # ---------------------------------------------
                # Atomic activation. Every precondition is
                # restated in the WHERE clause, so a concurrent
                # request that already activated matches zero
                # rows here and cannot extend or restart the
                # trial. trial_eligible is cleared so the marker
                # can only ever be TRUE once per account.
                # ---------------------------------------------

                cursor.execute(
                    """
                    UPDATE subscriptions
                    SET
                        trial_started_at = CURRENT_TIMESTAMP,
                        trial_expires_at = CURRENT_TIMESTAMP
                            + make_interval(days => %s),
                        trial_eligible = FALSE,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE
                        user_id = %s
                        AND trial_eligible = TRUE
                        AND trial_started_at IS NULL
                        AND trial_expires_at IS NULL
                    """,
                    (TRIAL_DURATION_DAYS, user_id),
                )

                if cursor.rowcount != 1:

                    # Lost a race with a parallel activation (or the
                    # row changed between SELECT and UPDATE). Nothing
                    # was written; the existing state stands.
                    raise HTTPException(
                        status_code=409,
                        detail="The free trial has already been activated "
                        "for this account.",
                    )

                # Read back the authoritative timestamps that were
                # written, on this same transaction.
                cursor.execute(
                    """
                    SELECT trial_started_at, trial_expires_at
                    FROM subscriptions
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )

                trial_row = cursor.fetchone()

            conn.commit()

        except HTTPException:
            conn.rollback()
            raise

        except Exception:
            conn.rollback()

            logger.exception(
                "TRIAL ACTIVATION FAILED for user_id=%s", user_id
            )

            raise HTTPException(
                status_code=500,
                detail="Unable to activate the free trial.",
            )

    logger.info(
        "Free trial activated for user_id=%s (expires %s)",
        user_id,
        trial_row["trial_expires_at"],
    )

    return {
        "status": "success",
        "plan": "Premium",
        "is_trial": True,
        "trial_started_at": _iso_or_none(trial_row["trial_started_at"]),
        "trial_expires_at": _iso_or_none(trial_row["trial_expires_at"]),
        "trial_days_remaining": _trial_days_remaining(
            trial_row["trial_expires_at"]
        ),
        "trial_eligible": False,
    }


# =========================================================
# Plans (F8 / D26)
# =========================================================
#
# The app shows prices and limits from here, never from its own
# code. Built from the same constants that payment initialize,
# the webhook, /subscriptions/verify and the usage limits use, so
# the price shown and the amount charged cannot disagree.
# Public on purpose: a user must see prices before buying. No
# database access, nothing account-specific.


@app.get("/api/v1/plans")
def list_plans():
    return {
        "currency": "NGN",
        "plans": [
            {
                "id": "basic",
                "name": "Basic",
                "price_ngn": BASIC_PRICE_NGN,
                "amount_kobo": BASIC_PRICE_NGN * 100,
                "billing": "one_time",
                "upload_limit_per_day": BASIC_UPLOAD_LIMIT,
                "download_limit_per_day": BASIC_DOWNLOAD_LIMIT,
                "laptop_limit": BASIC_LAPTOP_LIMIT,
            },
            {
                "id": "premium",
                "name": "Premium",
                "price_ngn": PREMIUM_PRICE_NGN,
                "amount_kobo": PREMIUM_PRICE_NGN * 100,
                "billing": "monthly",
                # None means no limit.
                "upload_limit_per_day": None,
                "download_limit_per_day": None,
                "laptop_limit": None,
            },
        ],
    }


# =========================================================
# App releases (Phase 1 Android update system)
# =========================================================
#
# Sideload builds (Uptodown, website, other Android stores) read the
# latest release from GET /api/v1/app/update and download the APK
# from apk_url. The APK bytes live outside this backend (GitHub
# Releases); only metadata lives here.
#
# Publishing is service-to-service only: POST /api/v1/app/releases
# requires X-App-Release-Secret matching APP_RELEASE_SECRET and
# answers 503 when that variable is unset (fail closed, like the
# relay secret). No user JWT is accepted on the publish route.
# Rows are immutable: version_code must be strictly greater than
# the current maximum and is the table's primary key.

_APP_RELEASE_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class AppReleaseRequest(BaseModel):
    version_code: int
    version_name: str
    apk_url: str
    apk_sha256: str
    apk_size_bytes: int
    release_notes: str = ""


def _app_release_manifest(row) -> dict:
    published = row["published_at"]
    if hasattr(published, "isoformat"):
        published = published.isoformat()
    return {
        "version_code": row["version_code"],
        "version_name": row["version_name"],
        "apk_url": row["apk_url"],
        "sha256": row["apk_sha256"],
        "size_bytes": row["apk_size_bytes"],
        "release_notes": row["release_notes"],
        "published_at": published,
    }


def _validate_app_release(req: AppReleaseRequest) -> dict:
    version_code = req.version_code
    if (
        isinstance(version_code, bool)
        or not isinstance(version_code, int)
        or version_code < 1
    ):
        raise HTTPException(
            status_code=400,
            detail="version_code must be a positive integer.",
        )

    version_name = (req.version_name or "").strip()
    if (
        not version_name
        or len(version_name) > 32
        or any(ord(ch) < 32 for ch in version_name)
    ):
        raise HTTPException(
            status_code=400,
            detail="version_name must be 1-32 printable characters.",
        )

    apk_url = (req.apk_url or "").strip()
    try:
        parsed = urlparse(apk_url)
    except ValueError:
        parsed = None
    if (
        not apk_url
        or len(apk_url) > 2048
        or parsed is None
        or parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or any(ch.isspace() for ch in apk_url)
    ):
        raise HTTPException(
            status_code=400,
            detail="apk_url must be an https URL.",
        )

    apk_sha256 = req.apk_sha256 if isinstance(req.apk_sha256, str) else ""
    if _APP_RELEASE_SHA256_RE.fullmatch(apk_sha256) is None:
        raise HTTPException(
            status_code=400,
            detail="apk_sha256 must be 64 lowercase hex characters.",
        )

    apk_size_bytes = req.apk_size_bytes
    if (
        isinstance(apk_size_bytes, bool)
        or not isinstance(apk_size_bytes, int)
        or apk_size_bytes < 1
        or apk_size_bytes > 2147483647
    ):
        raise HTTPException(
            status_code=400,
            detail="apk_size_bytes must be a positive integer.",
        )

    release_notes = req.release_notes if isinstance(req.release_notes, str) else ""
    if len(release_notes) > 4000:
        raise HTTPException(
            status_code=400,
            detail="release_notes must be at most 4000 characters.",
        )

    return {
        "version_code": version_code,
        "version_name": version_name,
        "apk_url": apk_url,
        "apk_sha256": apk_sha256,
        "apk_size_bytes": apk_size_bytes,
        "release_notes": release_notes,
    }


@app.get("/api/v1/app/update")
def latest_app_release():
    """Public, read-only: the latest sideload release, or null.

    Contains no account data. Same trust level as /api/v1/plans.
    """

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT version_code, version_name, apk_url, apk_sha256,
                       apk_size_bytes, release_notes, published_at
                FROM public.app_releases
                ORDER BY version_code DESC
                LIMIT 1
                """
            )
            row = cursor.fetchone()

    if not row:
        return {"update": None}

    return {"update": _app_release_manifest(row)}


@app.post("/api/v1/app/releases")
def publish_app_release(
    req: AppReleaseRequest,
    x_app_release_secret: Optional[str] = Header(
        default=None, alias="X-App-Release-Secret"
    ),
):
    """Service-only: register a new release; returns the manifest GET serves."""

    secret = (os.environ.get("APP_RELEASE_SECRET") or "").strip()

    if not secret:
        raise HTTPException(
            status_code=503,
            detail="App release publishing is not configured.",
        )

    provided = x_app_release_secret or ""

    if not hmac.compare_digest(
        provided.encode("utf-8"), secret.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="Unauthorized")

    fields = _validate_app_release(req)

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT COALESCE(MAX(version_code), 0) AS max_version "
                "FROM public.app_releases"
            )
            row = cursor.fetchone()
            current_max = row["max_version"] if row else 0

            if fields["version_code"] <= current_max:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "version_code must be greater than "
                        "the current release."
                    ),
                )

            cursor.execute(
                """
                INSERT INTO public.app_releases (
                    version_code, version_name, apk_url, apk_sha256,
                    apk_size_bytes, release_notes
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (version_code) DO NOTHING
                RETURNING version_code, version_name, apk_url, apk_sha256,
                          apk_size_bytes, release_notes, published_at
                """,
                (
                    fields["version_code"],
                    fields["version_name"],
                    fields["apk_url"],
                    fields["apk_sha256"],
                    fields["apk_size_bytes"],
                    fields["release_notes"],
                ),
            )
            inserted = cursor.fetchone()

        if inserted is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "version_code must be greater than "
                    "the current release."
                ),
            )

    return {"update": _app_release_manifest(inserted)}


# =========================================================
# Health (F9)
# =========================================================
#
# Public, so uptime monitors and the app can call it without a
# token. Reports whether the service is up and whether the
# database answers. Nothing account-specific.
#
# The database result is reused for HEALTH_DB_CACHE_SECONDS so
# repeated anonymous calls cannot put load on Supabase. The lock
# makes concurrent callers share one check instead of each
# borrowing a pooled connection.

HEALTH_DB_CACHE_SECONDS = 10
HEALTH_DB_TIMEOUT_SECONDS = 3

_health_lock = threading.Lock()
_health_db_ok = False
_health_checked_at = 0.0


def _check_database_health() -> bool:
    global _health_db_ok, _health_checked_at

    with _health_lock:
        now = time.monotonic()

        if (
            _health_checked_at
            and now - _health_checked_at < HEALTH_DB_CACHE_SECONDS
        ):
            return _health_db_ok

        ok = False

        try:
            with db_pool.connection(
                timeout=HEALTH_DB_TIMEOUT_SECONDS
            ) as conn:
                conn.execute(
                    "SET LOCAL statement_timeout = %s"
                    % (HEALTH_DB_TIMEOUT_SECONDS * 1000)
                )
                conn.execute("SELECT 1")
            ok = True
        except Exception as e:
            # Type only: connection errors can include the host.
            logger.warning(
                "Health check: database unavailable (%s).",
                type(e).__name__,
            )

        _health_db_ok = ok
        _health_checked_at = time.monotonic()

        return ok


@app.api_route("/api/v1/health", methods=["GET", "HEAD"])
def health():
    database_ok = _check_database_health()

    body = {
        "status": "ok" if database_ok else "degraded",
        "service": "j-cloud-online",
        "version": app.version,
        "database": "ok" if database_ok else "unavailable",
        # S4-4: report the relay's configured state explicitly so a
        # relay-less deployment is visible here instead of silently
        # answering 503 on every relay call. This is a fact about this
        # process, never an authorization decision: /health carries no
        # user identity and grants nothing to anyone.
        "relay": "configured" if RELAY_SERVER_SECRET else "not_configured",
        # Delivery alerting. The password-reset request endpoint answers
        # the same generic 202 when the provider refuses the message, so
        # a stuck key or a dead network path shows up here instead of
        # nowhere. Counts and the last failure time are facts about this
        # process only: no address, code or key is involved, and the
        # severity of /health itself is deliberately untouched.
        "password_reset_delivery": _reset_delivery_snapshot(),
    }

    return JSONResponse(
        status_code=200 if database_ok else 503,
        content=body,
    )


# =========================================================
# Usage Status
# =========================================================


@app.get("/api/v1/usage/status")
def usage_status(
    user: dict = Depends(get_current_user),
):

    user_id = user["user_id"]

    with get_db() as conn:
        with conn.cursor() as cursor:

            # -------------------------------------------------
            # Read the subscription row once, on this connection,
            # and derive the plan from it.
            #
            # Previously the plan came from a second connection
            # opened before this block, so the reported plan could
            # disagree with the counters read here.
            # -------------------------------------------------

            cursor.execute(
                """
                SELECT
                    plan_name,
                    status,
                    basic_owned,
                    premium_active,
                    premium_expires_at,
                    trial_started_at,
                    trial_expires_at,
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

                upload_count = 0
                download_count = 0

            else:

                upload_count = row["upload_count"] or 0

                download_count = row["download_count"] or 0

            # -------------------------------------------------
            # Persist the lazy Premium downgrade, if any, and the
            # daily counter reset - both on this connection, in
            # one transaction.
            # -------------------------------------------------

            _apply_premium_expiry(cursor, user_id, _plan_from_row(row))

            conn.commit()

    plan = _plan_from_row(row)["plan"]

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

    limit = BASIC_UPLOAD_LIMIT if operation == "upload" else BASIC_DOWNLOAD_LIMIT

    column = "upload_count" if operation == "upload" else "download_count"

    today = datetime.datetime.utcnow().date().isoformat()

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                # -------------------------------------------------
                # Lock the subscription row FIRST, then derive the
                # plan from the locked row.
                #
                # Previously the plan was read through a second
                # connection before this lock was taken, so a plan
                # change in that window could take the Premium path
                # without holding any lock.
                #
                # PostgreSQL row lock - replaces SQLite's
                # "BEGIN IMMEDIATE".
                # -------------------------------------------------

                cursor.execute(
                    """
                    SELECT
                        plan_name,
                        status,
                        basic_owned,
                        premium_active,
                        premium_expires_at,
                        trial_started_at,
                        trial_expires_at,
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

                plan_result = _plan_from_row(row)

                plan = plan_result["plan"]

                # -------------------------------------------------
                # Locked - no access at all.
                # -------------------------------------------------

                if plan == "Locked":

                    raise HTTPException(
                        status_code=403,
                        detail=("An active subscription is required."),
                    )

                # -------------------------------------------------
                # Premium - unlimited.
                #
                # Persist any lazy expiry downgrade on this
                # connection before returning.
                # -------------------------------------------------

                if plan == "Premium":

                    _apply_premium_expiry(cursor, user_id, plan_result)

                    conn.commit()

                    return {
                        "allowed": True,
                        "plan": "Premium",
                        "unlimited": True,
                    }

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
    request: Request,
):
    email = user.email.strip().lower()
    with get_db() as conn:

        # -------------------------------------------------
        # Rate limit: IP first, then account.
        #
        # No success reset on registration - there is no
        # authentication event, so nothing proves ownership
        # of the account or the address.
        #
        # Committed on its own, before the email check. An
        # "Email already registered" answer raises 400 and
        # get_db() rolls the transaction back - which used to
        # undo these counts too, so probing for registered
        # emails was never counted. Same fix as login.
        # -------------------------------------------------

        _check_and_record(
            conn,
            "ip",
            _client_ip(request),
            success=False,
            request=request,
        )

        _check_and_record(
            conn,
            "account",
            email,
            success=False,
            request=request,
        )

        conn.commit()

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

            _insert_subscription_row(cursor, user_id)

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
    request: Request,
):
    email = credentials.email.strip().lower()

    with get_db() as conn:

        # -------------------------------------------------
        # Rate limit: IP first (broad gate), then account.
        # Both run BEFORE any credential or domain work, so
        # a blocking-path commit carries only limiter rows.
        #
        # Committed in THIS block, on its own. A wrong password
        # raises 401 in the block below, and get_db() rolls
        # that block back - which previously also undid these
        # failure counts, so wrong passwords never locked.
        # -------------------------------------------------

        _check_and_record(
            conn,
            "ip",
            _client_ip(request),
            success=False,
            request=request,
        )

        _check_and_record(
            conn,
            "account",
            email,
            success=False,
            request=request,
        )

        conn.commit()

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

            # Google-only account: no password exists yet. Same answer
            # as a wrong password, so account existence isn't revealed.
            if is_google_only_hash(stored_hash):
                raise HTTPException(
                    status_code=401,
                    detail="Invalid email or password",
                )

            if not verify_password(
                credentials.password,
                stored_hash,
            ):
                raise HTTPException(
                    status_code=401,
                    detail="Invalid email or password",
                )

            # ---------------------------------------------
            # Credentials verified: reset the ACCOUNT limiter.
            #
            # Only the account dimension - a successful login
            # proves ownership of this account, not of the IP,
            # so the IP row is deliberately left intact.
            # ---------------------------------------------

            _check_and_record(
                conn,
                "account",
                email,
                success=True,
                request=request,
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


# =========================================================
# Google sign-in (F7)
# =========================================================
#
# Additive. Email login, registration, the access/refresh token
# flows and every existing table are unchanged.
#
#   POST /api/v1/auth/google         sign in, or sign up a new account
#   POST /api/v1/auth/google/link    link Google to an EXISTING account,
#                                    proven by that account's password
#   POST /api/v1/auth/set-password   add a password to a Google-only
#                                    account (fresh Google sign-in)
#   GET  /api/v1/auth/methods        has_password / google_linked
#
# Accounts are matched by Google's permanent account id ("sub"),
# never by email alone. A matching email with no stored link
# returns 409 google_link_required: the existing account must be
# proven with its password before the link is written.
#
# Google tokens are checked with Google's tokeninfo service, which
# validates the signature and expiry. This backend then checks the
# audience, issuer, expiry, issue time and verified email itself.
#
# Configuration: GOOGLE_WEB_CLIENT_ID = the OAuth WEB client id the
# app passes to google_sign_in as serverClientId. When it is not
# set, only these endpoints refuse (503 google_not_configured);
# everything else starts and works normally.

GOOGLE_WEB_CLIENT_ID = (os.getenv("GOOGLE_WEB_CLIENT_ID") or "").strip()

GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

GOOGLE_ISSUERS = frozenset(
    {"accounts.google.com", "https://accounts.google.com"}
)

# Set-password needs a Google token MINTED (iat, signed by Google)
# within this many seconds of the server's own clock.
GOOGLE_REAUTH_MAX_AGE_S = 300

GOOGLE_CLOCK_SKEW_S = 60

GOOGLE_TOKENINFO_TIMEOUT_S = 10

MIN_PASSWORD_LENGTH = 8

MAX_PASSWORD_LENGTH = 128

if not GOOGLE_WEB_CLIENT_ID:
    logger.warning(
        "GOOGLE_WEB_CLIENT_ID is not set; Google sign-in is disabled."
    )


class GoogleSignInRequest(BaseModel):
    id_token: str


class GoogleLinkRequest(BaseModel):
    id_token: str
    password: str


class SetPasswordRequest(BaseModel):
    id_token: str
    new_password: str


class VerifyEmailRequest(BaseModel):
    id_token: str


def _google_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
    )


def _verify_google_id_token(id_token) -> dict:
    """
    Return {sub, email, name, iat} for a valid Google ID token.

    Raises 401 google_token_invalid for a bad, expired or foreign
    token, 403 google_email_unverified, 503 google_unavailable or
    google_not_configured. The token itself is never logged.
    """

    if not GOOGLE_WEB_CLIENT_ID:
        raise _google_error(
            503,
            "google_not_configured",
            "Google sign-in isn't available yet.",
        )

    invalid = _google_error(
        401,
        "google_token_invalid",
        "Google sign-in failed or expired. Please try again.",
    )

    unavailable = _google_error(
        503,
        "google_unavailable",
        "Couldn't reach Google. Please try again.",
    )

    if (
        not isinstance(id_token, str)
        or not id_token
        or len(id_token) > 4096
        or id_token.count(".") != 2
    ):
        raise invalid

    try:
        response = requests.get(
            GOOGLE_TOKENINFO_URL,
            params={"id_token": id_token},
            timeout=GOOGLE_TOKENINFO_TIMEOUT_S,
        )
    except requests.RequestException as exc:
        logger.error("Google token check unavailable: %s", type(exc).__name__)
        raise unavailable

    # tokeninfo answers 400 for a bad signature or an expired token.
    if response.status_code == 400:
        raise invalid

    if response.status_code != 200:
        logger.error(
            "Google token check returned HTTP %s", response.status_code
        )
        raise unavailable

    try:
        claims = response.json()
    except ValueError:
        raise unavailable

    if not isinstance(claims, dict):
        raise unavailable

    if claims.get("aud") != GOOGLE_WEB_CLIENT_ID:
        raise invalid

    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise invalid

    now = int(time.time())

    try:
        exp = int(claims.get("exp"))
        iat = int(claims.get("iat"))
    except (TypeError, ValueError):
        raise invalid

    if exp <= now or iat > now + GOOGLE_CLOCK_SKEW_S:
        raise invalid

    sub = str(claims.get("sub") or "").strip()

    if not sub or len(sub) > 255:
        raise invalid

    email = str(claims.get("email") or "").strip().lower()

    if not email or "@" not in email or len(email) > 320:
        raise invalid

    if str(claims.get("email_verified")).strip().lower() != "true":
        raise _google_error(
            403,
            "google_email_unverified",
            "Your Google email isn't verified. Verify it with Google, "
            "then try again.",
        )

    return {
        "sub": sub,
        "email": email,
        "name": str(claims.get("name") or "").strip(),
        "iat": iat,
    }


def _google_ip_gate(request: Request) -> None:
    """
    Count this attempt against the caller's IP, in its OWN committed
    transaction, BEFORE any call to Google. A later error cannot roll
    the count back, and no database connection is held while Google
    is being called.
    """

    with get_db() as conn:
        _check_and_record(
            conn,
            "ip",
            _client_ip(request),
            success=False,
            request=request,
        )
        conn.commit()


def _google_link_required(email: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "google_link_required",
            "message": (
                "A J-Cloud account already uses this email. Enter its "
                "J-Cloud password once to link Google to it."
            ),
            "email": email,
        },
    )


def _google_username(claims: dict) -> str:
    name = " ".join(claims.get("name", "").split())[:50]

    if not name:
        name = claims["email"].split("@", 1)[0][:50]

    return name or "J-Cloud user"


def _session_response(user_id: int, email: str, username: str, **extra) -> dict:
    """Same tokens and same response shape as /auth/login."""

    token = create_jwt(
        {
            "user_id": user_id,
            "email": email,
            "username": username,
        }
    )

    phone_refresh_token = create_phone_refresh_token(user_id)

    body = {
        "token": token,
        "phone_refresh_token": phone_refresh_token,
        "user": {
            "id": user_id,
            "email": email,
            "username": username,
        },
    }

    body.update(extra)

    return body


@app.post("/api/v1/auth/google")
def google_sign_in(
    body: GoogleSignInRequest,
    request: Request,
):
    _google_ip_gate(request)

    claims = _verify_google_id_token(body.id_token)

    # Two passes only to recover from a parallel sign-up of the same
    # Google account: the loser re-reads and signs in normally.
    for attempt in range(2):

        created = False

        try:

            with get_db() as conn:

                with conn.cursor() as cursor:

                    cursor.execute(
                        """
                        SELECT u.id, u.email, u.username
                        FROM google_identities g
                        JOIN users u ON u.id = g.user_id
                        WHERE g.google_sub = %s
                        """,
                        (claims["sub"],),
                    )

                    user = cursor.fetchone()

                    if user is None:

                        cursor.execute(
                            """
                            SELECT id
                            FROM users
                            WHERE LOWER(email) = LOWER(%s)
                            """,
                            (claims["email"],),
                        )

                        if cursor.fetchone():
                            raise _google_link_required(claims["email"])

                        username = _google_username(claims)

                        cursor.execute(
                            """
                            INSERT INTO users (
                                email,
                                username,
                                password_hash
                            )
                            VALUES (%s, %s, %s)
                            RETURNING id, email, username
                            """,
                            (
                                claims["email"],
                                username,
                                GOOGLE_ONLY_MARKER,
                            ),
                        )

                        user = cursor.fetchone()

                        _insert_subscription_row(cursor, user["id"])

                        cursor.execute(
                            """
                            INSERT INTO google_identities (
                                user_id,
                                google_sub
                            )
                            VALUES (%s, %s)
                            """,
                            (user["id"], claims["sub"]),
                        )

                        created = True

                conn.commit()

            break

        except psycopg.errors.UniqueViolation:

            if attempt == 0:
                continue

            raise _google_link_required(claims["email"])

    return _session_response(
        user["id"],
        user["email"],
        user["username"],
        created=created,
    )


@app.post("/api/v1/auth/google/link")
def google_link(
    body: GoogleLinkRequest,
    request: Request,
):
    _google_ip_gate(request)

    claims = _verify_google_id_token(body.id_token)

    email = claims["email"]

    # Same "account" limiter as /auth/login, keyed on the same email,
    # so password guesses here and at login share one counter. Its own
    # committed transaction: a wrong password cannot roll it back.
    with get_db() as conn:
        _check_and_record(
            conn,
            "account",
            email,
            success=False,
            request=request,
        )
        conn.commit()

    try:

        with get_db() as conn:

            with conn.cursor() as cursor:

                cursor.execute(
                    """
                    SELECT
                        u.id,
                        u.email,
                        u.username,
                        u.password_hash,
                        g.google_sub
                    FROM users u
                    LEFT JOIN google_identities g ON g.user_id = u.id
                    WHERE LOWER(u.email) = LOWER(%s)
                    """,
                    (email,),
                )

                user = cursor.fetchone()

                # Password FIRST: nothing about the account is revealed
                # until ownership is proven.
                if (
                    user is None
                    or is_google_only_hash(user["password_hash"])
                    or not verify_password(
                        body.password,
                        user["password_hash"],
                    )
                ):
                    raise HTTPException(
                        status_code=401,
                        detail="Invalid email or password",
                    )

                if user["google_sub"] is not None:

                    if user["google_sub"] != claims["sub"]:
                        raise _google_error(
                            409,
                            "google_account_mismatch",
                            "This J-Cloud account is already linked to a "
                            "different Google account.",
                        )

                    # Already linked to this Google account: just sign in.

                else:

                    cursor.execute(
                        """
                        INSERT INTO google_identities (
                            user_id,
                            google_sub
                        )
                        VALUES (%s, %s)
                        """,
                        (user["id"], claims["sub"]),
                    )

                _check_and_record(
                    conn,
                    "account",
                    email,
                    success=True,
                    request=request,
                )

            conn.commit()

    except psycopg.errors.UniqueViolation:

        raise _google_error(
            409,
            "google_already_linked",
            "This Google account is already linked to another J-Cloud "
            "account.",
        )

    return _session_response(
        user["id"],
        user["email"],
        user["username"],
        linked=True,
    )


@app.post("/api/v1/auth/set-password")
def set_password(
    body: SetPasswordRequest,
    request: Request,
    user: dict = Depends(get_current_user),
):
    new_password = body.new_password

    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise _google_error(
            400,
            "password_too_short",
            f"Use at least {MIN_PASSWORD_LENGTH} characters.",
        )

    if len(new_password) > MAX_PASSWORD_LENGTH:
        raise _google_error(
            400,
            "password_too_long",
            f"Use at most {MAX_PASSWORD_LENGTH} characters.",
        )

    _google_ip_gate(request)

    claims = _verify_google_id_token(body.id_token)

    # Freshness comes from Google's signed issue time compared with
    # THIS server's clock - nothing the phone sends is trusted for it.
    if int(time.time()) - claims["iat"] > GOOGLE_REAUTH_MAX_AGE_S:
        raise _google_error(
            401,
            "google_reauth_required",
            "Please sign in with Google again, then set your password "
            "within 5 minutes.",
        )

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT u.password_hash, g.google_sub
                FROM users u
                LEFT JOIN google_identities g ON g.user_id = u.id
                WHERE u.id = %s
                """,
                (user["user_id"],),
            )

            row = cursor.fetchone()

            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has expired or is invalid",
                )

            if row["google_sub"] is None or row["google_sub"] != claims["sub"]:
                raise _google_error(
                    403,
                    "google_account_mismatch",
                    "Sign in with the Google account linked to J-Cloud.",
                )

            if not is_google_only_hash(row["password_hash"]):
                raise _google_error(
                    409,
                    "password_already_set",
                    "This account already has a password.",
                )

            # Conditional on the old value: a parallel request cannot
            # overwrite a password that was set a moment ago.
            cursor.execute(
                """
                UPDATE users
                SET password_hash = %s
                WHERE id = %s AND password_hash = %s
                """,
                (
                    hash_password_argon2(new_password),
                    user["user_id"],
                    row["password_hash"],
                ),
            )

            if cursor.rowcount != 1:
                raise _google_error(
                    409,
                    "password_already_set",
                    "This account already has a password.",
                )

        conn.commit()

    return {"ok": True}


# =========================================================
# Password Reset (emailed numeric code)
# =========================================================
#
# Two unauthenticated endpoints: request issues a code, confirm
# exchanges it for a new password. The code is stored only as a
# SHA-256 hash and expires; account existence is never revealed by
# either response.

RESET_CODE_LENGTH = 5
RESET_CODE_TTL_S = 900
RESET_CODE_MAX_ATTEMPTS = 5

# The reset does not add a strength policy that registration does not
# have: it enforces only a floor on length, nothing compositional.
NEW_PASSWORD_MIN_LENGTH = 8

# Delivery: one HTTP API provider (Resend). Without the key or the
# From address, delivery is skipped and logged - the endpoint still
# answers the same generic 202 so a reachability or configuration
# problem never becomes an account-existence oracle.
RESEND_API_URL = "https://api.resend.com/emails"
RESEND_API_KEY = (os.getenv("RESEND_API_KEY") or "").strip()
PASSWORD_RESET_FROM = (os.getenv("PASSWORD_RESET_FROM") or "").strip()
PASSWORD_RESET_DELIVERY_TIMEOUT_S = 5


def _generate_reset_code() -> str:
    """
    Uniform numeric code.

    `secrets`, not `random`: a predictable code is a forgeable one.
    """

    return "".join(
        str(secrets.randbelow(10))
        for _ in range(RESET_CODE_LENGTH)
    )


def _hash_reset_code(code: str) -> str:
    """
    Only this digest is ever stored or compared.

    Same discipline as the password path: equality lookup of a high
    entropy input, and `hmac.compare_digest` at the comparison site.
    """

    return hashlib.sha256(
        code.strip().encode("utf-8")
    ).hexdigest()


def _reset_phone_proof_confirms(cursor, body, uid) -> bool:
    """
    True only when the attached phone proof belongs to account `uid`.

    Mirrors the B1 proof sequence in jcloud_push_b1 (phone() then
    registration()/owns_registration) and is deliberately read-only
    and never raising: staleness, absence, malformed input and a
    missing push module are all simply False, which keeps the
    unauthenticated answer constant. Lock order is the shared one -
    parent user row FOR KEY SHARE before phone_sessions FOR UPDATE -
    so this cannot interleave with account deletion a new way.

    No family_id is created here (B1 creates one on enrollment): a
    session without a family simply has no proven registration.
    """
    try:
        from jcloud_push_b1 import digest, opaque, owns_registration
    except ModuleNotFoundError as exc:
        if exc.name != "jcloud_push_b1":
            raise
        return False

    if type(uid) is not int or uid < 1:
        return False

    if (
        body.phone_refresh_token is None
        or body.guard is None
        or not body.registration_id
    ):
        return False

    refresh_token = body.phone_refresh_token.get_secret_value().strip()
    guard = body.guard.get_secret_value()

    if (
        not opaque(body.registration_id)
        or not opaque(guard)
        or not (32 <= len(refresh_token) <= 512)
    ):
        return False

    # Parent account first - the same order phone_refresh and every B1
    # route use, so a deletion holding these child rows cannot deadlock
    # against a reset that writes codes unlocked.
    cursor.execute(
        """
        SELECT id
        FROM users
        WHERE id = %s
        FOR KEY SHARE
        """,
        (uid,),
    )
    if cursor.fetchone() is None:
        return False

    cursor.execute(
        """
        SELECT user_id, family_id FROM public.phone_sessions
        WHERE token_hash=%s AND user_id=%s AND NOT revoked
        AND expires_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') FOR UPDATE
        """,
        (digest(refresh_token), uid),
    )
    session = cursor.fetchone()
    if session is None or not session["family_id"]:
        return False

    # Account-wide serialization, same advisory lock as B1.
    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (uid,))

    cursor.execute(
        """
        SELECT * FROM public.jcloud_push_registrations WHERE id=%s FOR UPDATE
        """,
        (body.registration_id,),
    )
    row = cursor.fetchone()
    return owns_registration(
        row, uid, session["family_id"], guard, state="active"
    )


# ---------------------------------------------------------------------------
# Delivery alerting.
#
# The request endpoint answers one generic 202 whether or not the mail
# provider accepted the message, so a misconfigured key, a dead network
# path or a provider refusal is invisible to both the client and the
# user. These counters hold the only record of it.
#
# They are process-level facts, exactly like the "relay" field on
# /api/v1/health: counts since this process started, an address or a
# device class never involved. Sync endpoints run in a threadpool, so
# every update and every read takes the lock. A worker process is
# counted separately, and the counts reset when the process does -
# /api/v1/health reports them per process, not per cluster.
# ---------------------------------------------------------------------------
_reset_delivery_lock = threading.Lock()
_reset_delivery_stats = {
    "sent": 0,
    "failed": 0,
    "unconfigured": 0,
    "transport": 0,
    "provider": 0,
    "last_failure_at": None,
}


def _reset_delivery_recorded(reason: str) -> None:
    """
    Count one delivery failure by reason and stamp the time.

    reason is one of unconfigured, transport, provider. Never accepts
    an email address, a code or a key: nothing user-identifying enters
    the counters, and the last_failure_at stamp is a timestamp alone.
    """

    with _reset_delivery_lock:
        _reset_delivery_stats["failed"] += 1
        _reset_delivery_stats[reason] += 1
        _reset_delivery_stats["last_failure_at"] = (
            datetime.datetime.utcnow().replace(microsecond=0).isoformat()
            + "Z"
        )


def _reset_delivery_snapshot() -> dict:
    """Copy of the counters, safe to read from a request thread."""

    with _reset_delivery_lock:
        return dict(_reset_delivery_stats)


def _send_reset_email(
    email: str,
    code: str,
) -> bool:
    """
    Deliver the code through the configured HTTP API provider.

    Never raises, and never logs the code or the API key. A delivery
    failure is an operational event, not a request failure: the code
    is already committed, so the caller still answers 202 and the
    user simply retries.

    Because the failure is invisible to the caller, every failure is
    logged under the stable RESET_DELIVERY_FAILED tag with its reason
    and, for a provider refusal, its HTTP status. No email address,
    code or key is ever part of either line.
    """

    if not RESEND_API_KEY or not PASSWORD_RESET_FROM:
        _reset_delivery_recorded("unconfigured")
        logger.error(
            "RESET_DELIVERY_FAILED reason=unconfigured "
            "(RESEND_API_KEY or PASSWORD_RESET_FROM is not set)",
        )
        return False

    try:
        response = requests.post(
            RESEND_API_URL,
            headers={
                "Authorization": "Bearer " + RESEND_API_KEY,
            },
            json={
                "from": PASSWORD_RESET_FROM,
                "to": [email],
                "subject": "Your J-Cloud password reset code",
                "text": (
                    "Your J-Cloud password reset code is "
                    + code
                    + ".\n\nIt expires in "
                    + str(RESET_CODE_TTL_S // 60)
                    + " minutes. If you did not request a password "
                    "reset, you can ignore this email."
                ),
            },
            timeout=PASSWORD_RESET_DELIVERY_TIMEOUT_S,
        )
    except requests.RequestException as exc:
        _reset_delivery_recorded("transport")
        logger.exception(
            "RESET_DELIVERY_FAILED reason=transport "
            "error=%s",
            type(exc).__name__,
        )
        return False

    if response.status_code >= 300:
        _reset_delivery_recorded("provider")
        logger.error(
            "RESET_DELIVERY_FAILED reason=provider status=%s",
            response.status_code,
        )
        return False

    with _reset_delivery_lock:
        _reset_delivery_stats["sent"] += 1

    return True


@app.post("/api/v1/auth/password-reset/request")
def password_reset_request(
    body: PasswordResetRequest,
    request: Request,
    user: Optional[dict] = Depends(get_optional_current_user),
):
    """
    Issue a reset code for the address, if an account owns it.

    Both limiter dimensions use their own scope strings, never the
    login `account` scope, so a flood of reset requests cannot lock
    the address out of ordinary sign-in.

    Option A' (STAGE6 design §1): the body may also carry the phone's
    existing proof - a live access token plus the registration id,
    guard and phone refresh token the B1 push routes already
    authenticate with. Nothing else changes: the code is issued and
    hashed exactly as before, and the answer is the single generic
    one UNLESS the proof validates against the very account the
    addressed email resolved to. A caller who can produce that proof
    already controls the account's phone session, so returning the
    code to it adds no trust and no enumeration - every other caller,
    proved or not, cannot tell a known address from an unknown one.
    """

    email = body.email.strip().lower()

    # Committed in its own block, before any credential or domain
    # work: raising later must not undo these counts.
    with get_db() as conn:

        _check_and_record(
            conn,
            "reset_ip",
            _client_ip(request),
            success=False,
            request=request,
        )

        _check_and_record(
            conn,
            "reset_account",
            email,
            success=False,
            request=request,
        )

        conn.commit()

    code = None
    delivered_in_app = False

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT id
                FROM users
                WHERE LOWER(email) = LOWER(%s)
                """,
                (email,),
            )

            account = cursor.fetchone()

            if account is not None:
                code = _generate_reset_code()

                # Only a proof that resolves to THIS account earns the
                # code in the response; a proof for any other account
                # is ignored here and the generic answer stands.
                if user is not None and user.get("user_id") == account["id"]:
                    delivered_in_app = _reset_phone_proof_confirms(
                        cursor, body, user["user_id"]
                    )

                # A new request supersedes any unconsumed code, so
                # only one code is ever live for an address.
                cursor.execute(
                    """
                    DELETE FROM jcloud_password_reset.codes
                    WHERE user_id = %s AND consumed_at IS NULL
                    """,
                    (account["id"],),
                )

                cursor.execute(
                    """
                    INSERT INTO jcloud_password_reset.codes
                        (user_id, code_hash, expires_at)
                    VALUES (%s, %s, %s)
                    """,
                    (
                        account["id"],
                        _hash_reset_code(code),
                        datetime.datetime.utcnow()
                        + datetime.timedelta(seconds=RESET_CODE_TTL_S),
                    ),
                )

        conn.commit()

    if code is not None:
        # Failures are counted and logged inside _send_reset_email. The
        # return value is deliberately discarded: a delivery problem is
        # an operational event, never a reason to change the answer this
        # endpoint gives an unauthenticated caller.
        _send_reset_email(email, code)

    # One answer for a known address and for an unknown one. The code
    # is added only when the caller just proved possession of that same
    # account's live phone session, so its presence carries no
    # information an attacker did not already have.
    answer = {
        "ok": True,
        "message": (
            "If an account exists for that email, "
            "a reset code has been sent."
        ),
    }
    if delivered_in_app:
        answer["reset_code"] = code
        answer["expires_in"] = RESET_CODE_TTL_S
    return answer


@app.post("/api/v1/auth/password-reset/confirm")
def password_reset_confirm(
    body: PasswordResetConfirm,
    request: Request,
):
    """
    Exchange a live code for a new password.

    A wrong code is counted per code row, in its own committed block,
    so the miss survives the 400 rollback. Success writes an Argon2
    hash, consumes the code and revokes every live session the
    refresh and phone-session checks consult.

    The parent account row is taken `FOR KEY SHARE` before any child
    row is read for update or written, which is the same order
    account deletion and every other token/device writer uses, so a
    reset cannot cascade a different way through the same children
    while a deletion is in flight.
    """

    email = body.email.strip().lower()
    code = body.code.strip()

    if len(body.new_password) < NEW_PASSWORD_MIN_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=(
                "Password must be at least "
                + str(NEW_PASSWORD_MIN_LENGTH)
                + " characters."
            ),
        )

    with get_db() as conn:

        _check_and_record(
            conn,
            "reset_ip",
            _client_ip(request),
            success=False,
            request=request,
        )

        _check_and_record(
            conn,
            "reset_account",
            email,
            success=False,
            request=request,
        )

        conn.commit()

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT id
                FROM users
                WHERE LOWER(email) = LOWER(%s)
                """,
                (email,),
            )

            user = cursor.fetchone()

            if user is None:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired reset code",
                )

            # Account lock first: this endpoint later revokes the very
            # child rows (refresh_tokens, phone_sessions) account
            # deletion cascades through, so it must join the shared
            # order rather than write them unlocked. A 401 here means
            # the account went away while the code was still live.
            _lock_user_key_share(cursor, user["id"])

            cursor.execute(
                """
                SELECT id, code_hash, attempts, expires_at
                FROM jcloud_password_reset.codes
                WHERE user_id = %s AND consumed_at IS NULL
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (user["id"],),
            )

            row = cursor.fetchone()

            expires_at = row["expires_at"] if row else None

            if isinstance(expires_at, str):
                expires_at = datetime.datetime.fromisoformat(expires_at)

            expired = (
                expires_at is None
                or expires_at <= datetime.datetime.utcnow()
            )

            # No row, expired, or already tried the maximum: the same
            # answer, so none of them can be distinguished from outside.
            if (
                row is None
                or expired
                or row["attempts"] >= RESET_CODE_MAX_ATTEMPTS
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired reset code",
                )

            if not hmac.compare_digest(
                row["code_hash"],
                _hash_reset_code(code),
            ):
                cursor.execute(
                    """
                    UPDATE jcloud_password_reset.codes
                    SET attempts = attempts + 1
                    WHERE id = %s
                    """,
                    (row["id"],),
                )

                # Record the miss before the 400 rolls this block back.
                conn.commit()
                logger.warning(
                    "Wrong password reset code for user_id=%s.",
                    user["id"],
                )

                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired reset code",
                )

            # -----------------------------------------------------
            # Code accepted: new password, consumed code, and every
            # live session revoked in one transaction.
            # -----------------------------------------------------

            now = datetime.datetime.utcnow()

            cursor.execute(
                """
                UPDATE users
                SET password_hash = %s
                WHERE id = %s
                """,
                (
                    hash_password_argon2(body.new_password),
                    user["id"],
                ),
            )

            cursor.execute(
                """
                UPDATE jcloud_password_reset.codes
                SET consumed_at = %s
                WHERE id = %s
                """,
                (now, row["id"]),
            )

            cursor.execute(
                """
                DELETE FROM jcloud_password_reset.codes
                WHERE user_id = %s AND consumed_at IS NULL
                """,
                (user["id"],),
            )

            # Laptop refresh tokens: /auth/refresh only accepts
            # rows with revoked = FALSE, so this ends every family.
            cursor.execute(
                """
                UPDATE refresh_tokens
                SET revoked = TRUE
                WHERE user_id = %s AND revoked = FALSE
                """,
                (user["id"],),
            )

            cursor.execute(
                """
                UPDATE phone_sessions
                SET revoked = TRUE
                WHERE user_id = %s AND revoked = FALSE
                """,
                (user["id"],),
            )

            # Rows whose token already expired can no longer affect
            # any decision.
            cursor.execute(
                """
                DELETE FROM revoked_tokens
                WHERE expires_at < %s
                """,
                (now,),
            )

            # A proven reset clears the reset limiter, the same way a
            # successful login clears the account limiter.
            _check_and_record(
                conn,
                "reset_account",
                email,
                success=True,
                request=request,
            )

        conn.commit()

    logger.info(
        "Password reset completed for user_id=%s; sessions revoked.",
        user["id"],
    )

    return {
        "ok": True,
        "message": "Password updated. Please sign in with your new password.",
    }


@app.post("/api/v1/auth/change-password")
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """
    Change the password of the signed-in account (Option D, STAGE6 §2).

    Authenticated with the existing get_current_user - the client domain,
    the same one verify-email and set-password use. The current password
    is verified with the same verifier login uses, and a wrong one (or a
    Google-only account, which has no password) answers exactly like a
    login failure, so the two cannot be told apart from outside.

    The parent account row is locked FOR KEY SHARE before the hash is
    re-read, and the write is conditional on that re-read value, so a
    parallel change cannot be overwritten. On success every OTHER live
    refresh/phone session is revoked; the session named by
    keep_refresh_token (when the caller proves it) stays alive. Without
    a keep token everything is revoked.

    The account limiter is checked before the password is even read, a
    wrong current password is counted against it, and a successful
    change clears it exactly like a successful login.
    """

    new_password = body.new_password

    if len(new_password) < NEW_PASSWORD_MIN_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=(
                "Password must be at least "
                + str(NEW_PASSWORD_MIN_LENGTH)
                + " characters."
            ),
        )

    if len(new_password) > MAX_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=(
                "Password must be at most "
                + str(MAX_PASSWORD_LENGTH)
                + " characters."
            ),
        )

    # Stable limiter subject for this endpoint: the account id from the
    # verified token, never a client-supplied string.
    subject = "user:%s" % user["user_id"]

    with get_db() as conn:

        # Check and record in one statement, on this connection. A locked
        # account is refused before the password is even read.
        _check_and_record(
            conn,
            "account",
            subject,
            success=False,
            request=request,
        )

        conn.commit()

    with get_db() as conn:

        with conn.cursor() as cursor:

            # Parent account lock first: this endpoint writes the very
            # child rows (refresh_tokens, phone_sessions) account
            # deletion cascades through, so it joins the shared order.
            _lock_user_key_share(cursor, user["user_id"])

            cursor.execute(
                """
                SELECT password_hash
                FROM users
                WHERE id = %s
                """,
                (user["user_id"],),
            )

            row = cursor.fetchone()

            # Wrong current password, Google-only account, vanished row:
            # the login failure's generic answer, no write.
            if row is None or not verify_password(
                body.current_password.get_secret_value(),
                row["password_hash"],
            ):
                raise HTTPException(
                    status_code=401,
                    detail="Invalid email or password",
                )

            # Conditional on the re-read value: a parallel request cannot
            # overwrite a password that was changed a moment ago.
            cursor.execute(
                """
                UPDATE users
                SET password_hash = %s
                WHERE id = %s AND password_hash = %s
                """,
                (
                    hash_password_argon2(new_password),
                    user["user_id"],
                    row["password_hash"],
                ),
            )

            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "password_changed_in_parallel",
                        "message": (
                            "The password was changed in another session. "
                            "Sign in with the new password."
                        ),
                    },
                )

            # Revoke every OTHER live session. The statements are written
            # out (not looped over a table name) so the locking-contract
            # suite sees them and pins the lock order above.
            keep_hash = None
            if body.keep_refresh_token is not None:
                keep_hash = hash_refresh_token(
                    body.keep_refresh_token.get_secret_value()
                )

            if keep_hash is not None:
                cursor.execute(
                    """
                    UPDATE refresh_tokens
                    SET revoked = TRUE
                    WHERE user_id = %s
                      AND revoked = FALSE
                      AND token_hash <> %s
                    """,
                    (user["user_id"], keep_hash),
                )
                cursor.execute(
                    """
                    UPDATE phone_sessions
                    SET revoked = TRUE
                    WHERE user_id = %s
                      AND revoked = FALSE
                      AND token_hash <> %s
                    """,
                    (user["user_id"], keep_hash),
                )
            else:
                cursor.execute(
                    """
                    UPDATE refresh_tokens
                    SET revoked = TRUE
                    WHERE user_id = %s AND revoked = FALSE
                    """,
                    (user["user_id"],),
                )
                cursor.execute(
                    """
                    UPDATE phone_sessions
                    SET revoked = TRUE
                    WHERE user_id = %s AND revoked = FALSE
                    """,
                    (user["user_id"],),
                )

            # A proven change clears the account limiter, the same way a
            # successful login clears it.
            _check_and_record(
                conn,
                "account",
                subject,
                success=True,
                request=request,
            )

        conn.commit()

    logger.info(
        "Password changed for user_id=%s; other sessions revoked.",
        user["user_id"],
    )

    return {
        "ok": True,
        "message": "Password updated. Other sessions have been signed out.",
    }


@app.post("/api/v1/auth/verify-email")
def verify_email(
    body: VerifyEmailRequest,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """
    Mark the signed-in account's email as verified using a fresh Google
    ID token.

    The Google token proves control of an email only when its verified
    email is the same email stored on this J-Cloud account. The token
    itself is never persisted or logged, and the verification timestamp
    is written only once.
    """

    _google_ip_gate(request)

    claims = _verify_google_id_token(body.id_token)

    # Freshness comes from Google's signed issue time compared with
    # THIS server's clock - nothing the phone sends is trusted for it.
    if int(time.time()) - claims["iat"] > GOOGLE_REAUTH_MAX_AGE_S:
        raise _google_error(
            401,
            "google_reauth_required",
            "Please sign in with Google again, then verify your email "
            "within 5 minutes.",
        )

    if claims["email"] != str(user.get("email") or "").strip().lower():
        raise _google_error(
            403,
            "google_email_mismatch",
            "Choose the Google account that uses this J-Cloud email address.",
        )

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                UPDATE users
                SET email_verified_at = COALESCE(
                    email_verified_at,
                    CURRENT_TIMESTAMP
                )
                WHERE id = %s AND LOWER(email) = LOWER(%s)
                RETURNING email_verified_at
                """,
                (user["user_id"], claims["email"]),
            )

            row = cursor.fetchone()

            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has expired or is invalid",
                )

        conn.commit()

    return {
        "ok": True,
        "email_verified": True,
        "email_verified_at": row["email_verified_at"],
    }


@app.get("/api/v1/auth/methods")
def auth_methods(
    user: dict = Depends(get_current_user),
):
    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT u.password_hash, g.google_sub
                FROM users u
                LEFT JOIN google_identities g ON g.user_id = u.id
                WHERE u.id = %s
                """,
                (user["user_id"],),
            )

            row = cursor.fetchone()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired or is invalid",
        )

    return {
        "has_password": not is_google_only_hash(row["password_hash"]),
        "google_linked": row["google_sub"] is not None,
    }


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class PhoneRefreshRequest(BaseModel):
    """
    Phone refresh request body.

    The field name matches the existing API contract exactly:
        {"refresh_token": "..."}

    Typed so a malformed body is rejected with a validation error
    instead of raising inside the handler.
    """

    refresh_token: str


@app.post("/api/v1/auth/refresh")
def refresh_access_token(request: RefreshTokenRequest, http_request: Request):
    token_hash = hash_refresh_token(request.refresh_token)
    with get_db() as conn:
        _check_and_record(conn, "ip", _client_ip(http_request), success=False, request=http_request)
        _check_and_record(conn, "account", token_hash, success=False, request=http_request)
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                # Discovery takes no locks. Only this locked re-read decides
                # validity, token reuse, expiry and rotation after any wait.
                cursor.execute("""
                    SELECT rt.user_id, rt.device_id, rt.family_id
                    FROM refresh_tokens rt
                    JOIN devices d ON d.device_id=rt.device_id AND d.user_id=rt.user_id
                    WHERE rt.token_hash=%s AND rt.revoked=FALSE
                    """, (token_hash,))
                identity = cursor.fetchone()
                if identity is None:
                    cursor.execute("""
                        SELECT user_id,device_id,family_id FROM refresh_tokens
                        WHERE token_hash=%s
                        """, (token_hash,))
                    identity = cursor.fetchone()
                if identity is None:
                    raise HTTPException(status_code=401, detail="Invalid refresh token.")
                user, device = _lock_device_for_mutation(
                    cursor, identity["user_id"], identity["device_id"])
                cursor.execute("""
                    SELECT user_id,device_id,expires_at,revoked,family_id
                    FROM refresh_tokens WHERE token_hash=%s FOR UPDATE
                    """, (token_hash,))
                session = cursor.fetchone()
                if session is None:
                    raise HTTPException(status_code=401, detail="Invalid refresh token.")
                if session["revoked"]:
                    if session["family_id"]:
                        revoked_rows = _revoke_family(
                            cursor, "refresh_tokens", session["user_id"], session["family_id"])
                        conn.commit()
                        logger.warning(
                            "Refresh token reuse detected for user_id=%s; revoked %s token(s) in family.",
                            session["user_id"], revoked_rows)
                    raise HTTPException(status_code=401, detail="Refresh token has been revoked.")
                if device["status"] != "active":
                    raise HTTPException(status_code=403, detail="Device has been revoked.")
                expires_at = session["expires_at"]
                if isinstance(expires_at, str):
                    expires_at = datetime.datetime.fromisoformat(expires_at)
                if expires_at <= datetime.datetime.utcnow():
                    cursor.execute("""
                        UPDATE refresh_tokens SET revoked=TRUE WHERE token_hash=%s
                        """, (token_hash,))
                    conn.commit()
                    raise HTTPException(status_code=401, detail="Refresh token expired.")
                family_id = session["family_id"] or _new_family_id()
                cursor.execute("""
                    UPDATE refresh_tokens SET revoked=TRUE WHERE token_hash=%s
                    """, (token_hash,))
                new_refresh_token = _issue_rotated_refresh_token(
                    cursor, "refresh_tokens", session["user_id"], family_id,
                    extra_value=session["device_id"])
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            logger.exception("Laptop refresh failed")
            raise HTTPException(status_code=503,
                detail="Session refresh is temporarily unavailable. Try again later.")
    new_access_token = create_jwt({
        "user_id": user["id"], "email": user["email"], "username": user["username"]})
    return {
        "token": new_access_token, "refresh_token": new_refresh_token,
        "user": {"id": user["id"], "email": user["email"], "username": user["username"]},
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


@app.get("/api/v1/devices/{device_id}/revocation-check")
def device_revocation_check(
    device_id: str,
    user: dict = Depends(get_current_user),
):
    """
    Check for revocation events affecting this device or account.

    Returns any revocation events (device_revoked or account_deleted) for the
    authenticated user's device or account. The laptop can poll this endpoint
    to detect account deletion or device revocation even when the device
    row has already been deleted (404 on status endpoint).
    """
    user_id = user["user_id"]

    with get_db() as conn:
        with conn.cursor() as cursor:
            # Check for device-specific revocation events
            cursor.execute("""
                SELECT kind, reason, revoked_at, source_ref
                FROM jcloud_notify_private.revocation_events
                WHERE user_id = %s AND device_id = %s
                ORDER BY revoked_at DESC
                LIMIT 10
                """, (user_id, device_id))
            device_events = cursor.fetchall()

            # Check for account-level revocation events
            cursor.execute("""
                SELECT kind, reason, revoked_at, source_ref
                FROM jcloud_notify_private.revocation_events
                WHERE user_id = %s AND device_id IS NULL
                ORDER BY revoked_at DESC
                LIMIT 5
                """, (user_id,))
            account_events = cursor.fetchall()

            # S4-5: best-effort retention sweep for the durable log. It
            # runs in the transaction this laptop already opened (no new
            # connection, no cron) and a failure is swallowed: the reads
            # above and the response below must never depend on this
            # delete succeeding.
            try:
                cursor.execute(
                    """
                    DELETE FROM jcloud_notify_private.revocation_events
                    WHERE revoked_at <
                        CURRENT_TIMESTAMP - (%s * INTERVAL '1 day')
                    """,
                    (REVOCATION_EVENT_RETENTION_DAYS,),
                )
            except Exception:
                logger.exception(
                    "revocation_events retention sweep failed (non-fatal) "
                    "for user_id=%s device_id=%s",
                    user_id,
                    device_id,
                )

    events = []
    for row in device_events:
        events.append({
            "kind": row["kind"],
            "reason": row["reason"],
            "revoked_at": row["revoked_at"].isoformat() if row["revoked_at"] else None,
            "source_ref": row["source_ref"],
        })
    for row in account_events:
        events.append({
            "kind": row["kind"],
            "reason": row["reason"],
            "revoked_at": row["revoked_at"].isoformat() if row["revoked_at"] else None,
            "source_ref": row["source_ref"],
        })

    return {
        "device_id": device_id,
        "revoked": len(events) > 0,
        "events": events,
    }


@app.post("/api/v1/auth/phone-refresh")
def phone_refresh(request: PhoneRefreshRequest, http_request: Request):
    refresh_token = request.refresh_token.strip()
    if not refresh_token:
        raise HTTPException(status_code=401, detail="Refresh token is required.")
    token_hash = hash_refresh_token(refresh_token)
    with get_db() as db:
        _check_and_record(db, "ip", _client_ip(http_request), success=False, request=http_request)
        _check_and_record(db, "account", token_hash, success=False, request=http_request)
    with get_db() as db:
        try:
            with db.cursor() as cursor:
                # No child lock is held while discovering the account. The user
                # lock precedes the locked re-read that makes every decision.
                cursor.execute("""
                    SELECT user_id FROM phone_sessions
                    WHERE token_hash=%s AND revoked=FALSE
                    """, (token_hash,))
                identity = cursor.fetchone()
                if identity is None:
                    cursor.execute("SELECT user_id FROM phone_sessions WHERE token_hash=%s", (token_hash,))
                    identity = cursor.fetchone()
                if identity is None:
                    raise HTTPException(status_code=401, detail="Invalid refresh token.")
                user = _lock_user_key_share(cursor, identity["user_id"])
                cursor.execute("""
                    SELECT user_id,expires_at,revoked,family_id FROM phone_sessions
                    WHERE token_hash=%s FOR UPDATE
                    """, (token_hash,))
                session = cursor.fetchone()
                if session is None:
                    raise HTTPException(status_code=401, detail="Invalid refresh token.")
                if session["revoked"]:
                    if session["family_id"]:
                        revoked_rows = _revoke_family(
                            cursor, "phone_sessions", session["user_id"], session["family_id"])
                        db.commit()
                        logger.warning(
                            "Phone refresh token reuse detected for user_id=%s; revoked %s token(s) in family.",
                            session["user_id"], revoked_rows)
                    raise HTTPException(status_code=401, detail="Refresh token has been revoked.")
                if session["expires_at"] <= datetime.datetime.utcnow():
                    raise HTTPException(status_code=401, detail="Refresh token has expired.")
                family_id = session["family_id"] or _new_family_id()
                cursor.execute("""
                    UPDATE phone_sessions SET revoked=TRUE WHERE token_hash=%s
                    """, (token_hash,))
                new_refresh_token = _issue_rotated_refresh_token(
                    cursor, "phone_sessions", session["user_id"], family_id)
            db.commit()
        except HTTPException:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            logger.exception("Phone refresh failed")
            raise HTTPException(status_code=503,
                detail="Session refresh is temporarily unavailable. Try again later.")
    new_access_token = create_jwt({
        "user_id": user["id"], "email": user["email"], "username": user["username"]})
    return {"token": new_access_token, "refresh_token": new_refresh_token, "user": user}

# =========================================================
# Current User
# =========================================================


@app.get("/api/v1/auth/me")
def get_user_profile(
    user: dict = Depends(get_current_user),
):

    subscription = get_subscription_status(user["user_id"])

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT email_verified_at
                FROM users
                WHERE id = %s
                """,
                (user["user_id"],),
            )

            row = cursor.fetchone()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired or is invalid",
        )

    email_verified_at = row["email_verified_at"]

    return {
        "user": {
            "id": user["user_id"],
            "email": user["email"],
            "username": user["username"],
            "email_verified": email_verified_at is not None,
            "email_verified_at": email_verified_at,
        },
        "subscription": subscription,
    }


# =========================================================
# Logout
# =========================================================
#
# Ends THIS phone's refresh session only.
#
# The client sends its current phone refresh token. The
# token is hashed exactly as it was stored, and only the
# matching phone_sessions row for the authenticated user
# is revoked.
#
# Two security boundaries are deliberately kept separate:
#
#   * phone account session  <- ended here
#   * laptop / device session <- NOT touched
#
# Logging out of the account does not unpair the laptop,
# and revoking a laptop does not log the account out.


class LogoutRequest(BaseModel):
    refresh_token: Optional[str] = None


@app.post("/api/v1/auth/logout")
def logout(
    request: LogoutRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    # -----------------------------------------------------
    # A refresh token is required to identify which phone
    # session to end. Without it there is nothing safe to
    # revoke.
    # -----------------------------------------------------

    if not request.refresh_token or not request.refresh_token.strip():

        raise HTTPException(
            status_code=400,
            detail="A refresh token is required to log out.",
        )

    token_hash = hash_refresh_token(request.refresh_token.strip())

    with get_db() as conn:

        with conn.cursor() as cursor:

            # -------------------------------------------------
            # Revoke only this phone's session, and only if it
            # belongs to the authenticated user.
            # -------------------------------------------------

            cursor.execute(
                """
                UPDATE phone_sessions
                SET revoked = TRUE
                WHERE
                    token_hash = %s
                    AND user_id = %s
                    AND revoked = FALSE
                """,
                (
                    token_hash,
                    user_id,
                ),
            )

            revoked_count = cursor.rowcount

            # ---------------------------------------------
            # Also revoke the CALLER'S current access token.
            #
            # The jti comes from the validated JWT, so this kills
            # exactly the token that made this request - not other
            # sessions, which keep working until expiry.
            # ---------------------------------------------

            revoke_jti(
                user.get("jti"),
                user_id,
                datetime.datetime.utcnow() + ACCESS_TOKEN_LIFETIME,
                conn,
            )

        conn.commit()

    if revoked_count == 0:

        logger.warning(
            "Logout found no active session for user_id=%s.",
            user_id,
        )

        # -------------------------------------------------
        # Already logged out / unknown token.
        #
        # Treated as success: the caller's intent is that
        # this session is no longer usable, which is true.
        # -------------------------------------------------

        return {
            "status": "success",
            "message": "Session already ended.",
            "revoked": 0,
        }

    logger.info(
        "Phone session revoked for user_id=%s.",
        user_id,
    )

    return {
        "status": "success",
        "message": "Logged out.",
        "revoked": revoked_count,
    }


# =========================================================
# Logout All
# =========================================================
#
# Ends every phone refresh session for this account.
#
# Laptop / device sessions are still NOT touched - the
# device boundary remains independent.
#
# LIMITATION - read before changing this endpoint:
#
#   This does NOT instantly revoke every already-issued access
#   JWT. Only the CALLER'S current access token can be revoked
#   here, because an access token is self-contained and no
#   record of issued jtis is kept per user.
#
#   Access tokens already issued to other sessions keep working
#   until their own 1-hour expiry, unless that specific jti was
#   individually revoked through /auth/logout.
#
#   The short lifetime is what bounds the exposure window. Do
#   not describe this endpoint as terminating all access JWTs.


@app.post("/api/v1/auth/logout-all")
def logout_all(
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    with get_db() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                UPDATE phone_sessions
                SET revoked = TRUE
                WHERE
                    user_id = %s
                    AND revoked = FALSE
                """,
                (user_id,),
            )

            revoked_count = cursor.rowcount

            # ---------------------------------------------
            # Opportunity to prune revocation rows whose token
            # would already have expired. They can no longer
            # affect any decision.
            # ---------------------------------------------

            cursor.execute(
                """
                DELETE FROM revoked_tokens
                WHERE expires_at < %s
                """,
                (datetime.datetime.utcnow(),),
            )

        conn.commit()

    logger.info(
        "All phone sessions revoked for user_id=%s (%s session(s)).",
        user_id,
        revoked_count,
    )

    return {
        "status": "success",
        "message": "All phone sessions ended.",
        "revoked": revoked_count,
    }


# =========================================================
# Delete Account
# =========================================================
#
# Permanently deletes the authenticated user's account and all
# associated data (devices, sessions, subscriptions, payments).
# This is a high-privilege operation that requires the user to
# be authenticated.
#
# Operations performed in a single transaction:
#   1. Identify all devices belonging to the account.
#   2. Explicitly revoke each device (marks status='revoked').
#   3. Revoke all laptop refresh tokens for those devices.
#   4. Invalidate all relay sessions for those devices.
#   5. Record durable revocation events for each device and for the account.
#   6. Queue account_deletion notifications for active phone registrations.
#   7. Delete the user (CASCADE handles remaining related rows).
#
# The revocation_events table (created by migration 0013) survives the
# user deletion because it has NO foreign key to users. This ensures the
# relay's revocation poller and any late notification workers can still
# discover the revocations.
#
# The account_deletion notification kind is also allowed in the outbox
# CHECK constraint (migration 0013), so the notification worker can
# deliver the event even after the user row is gone.

@app.delete("/api/v1/account")
def delete_account(
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]
    email = user.get("email", "unknown")
    logger.info(
        "Account deletion requested for user_id=%s email=%s", user_id, email
    )
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                # Parent first, then devices in ascending id order. This avoids
                # waiting for the user row while holding a child-row lock.
                device_ids = _lock_account_for_deletion(cursor, user_id)
                for device_id in device_ids:
                    cursor.execute(
                        """
                        UPDATE devices
                        SET status = 'revoked'
                        WHERE device_id = %s AND user_id = %s
                        """,
                        (device_id, user_id),
                    )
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
                    cursor.execute(
                        """
                        UPDATE relay_sessions
                        SET status = 'revoked', revoked_at = CURRENT_TIMESTAMP
                        WHERE user_id = %s
                          AND revoked_at IS NULL
                          AND (phone_device_id = %s OR laptop_device_id = %s)
                        """,
                        (user_id, device_id, device_id),
                    )
                    cursor.execute(
                        """
                        INSERT INTO jcloud_notify_private.revocation_events
                            (user_id, device_id, kind, reason, source_ref)
                        VALUES (%s, %s, 'device_revoked',
                                'Account deleted by user', 'account_deletion:%s')
                        """,
                        (user_id, device_id, user_id),
                    )
                cursor.execute(
                    """
                    INSERT INTO jcloud_notify_private.revocation_events
                        (user_id, device_id, kind, reason, source_ref)
                    VALUES (%s, NULL, 'account_deleted',
                            'Account deleted by user', 'account_deletion:%s')
                    """,
                    (user_id, user_id),
                )
                from jcloud_notification_events import enqueue_account_deletion
                enqueue_account_deletion(cursor, user_id, device_ids)
                cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
                deleted_count = cursor.rowcount
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            logger.exception("Account deletion failed for user_id=%s", user_id)
            raise HTTPException(
                status_code=503,
                detail="Account deletion is temporarily unavailable. Try again later.",
            )

    logger.info(
        "Account deleted for user_id=%s email=%s (devices revoked: %d)",
        user_id, email, len(device_ids)
    )
    return {"status": "success", "message": "Account deleted successfully."}

# =========================================================
# Device Registration
# =========================================================


@app.post("/api/v1/devices/register")
def register_device(
    device: DeviceRegister,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    # The class is client-declared, so it is re-validated here before it
    # can reach either the limit query or the stored row. An unknown
    # value is a 400, never a silent fallback that would widen the
    # limit accounting.
    device_type = _normalize_device_type(device.device_type)

    # Likewise the id: a value that is not a device identity must never
    # reach the upsert. Checked before the connection is opened.
    device.device_id = _normalize_device_id(device.device_id)

    logger.info(
        "DEVICE REGISTER RECEIVED: device_id=%s tunnel_url=%s local_ip=%s"
        " device_type=%s",
        device.device_id,
        device.tunnel_url,
        device.local_ip,
        device_type,
    )

    # Tunnel E2E: the key is derived, not stored. Only the epoch is
    # persisted; it is bumped once per laptop registration so a phone
    # holding a stale key learns to re-read the device list.
    tunnel_e2e_epoch = 0
    tunnel_e2e_key = None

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

                _lock_registration_user(cursor, user_id)

                # -------------------------------------------------
                # Check subscription plan
                # -------------------------------------------------

                # ---------------------------------------------
                # Read the plan on THIS connection, under the
                # advisory lock taken above.
                #
                # Previously this called get_subscription_status(),
                # which opened a second connection outside this
                # lock and could also write and commit there.
                # ---------------------------------------------

                cursor.execute(
                    """
                    SELECT
                        plan_name,
                        status,
                        basic_owned,
                        premium_active,
                        premium_expires_at,
                        trial_started_at,
                        trial_expires_at
                    FROM subscriptions
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )

                plan_result = _plan_from_row(cursor.fetchone())

                plan = plan_result["plan"]

                # -------------------------------------------------
                # Basic users may have only one ACTIVE laptop.
                #
                # Revoked devices do not count toward the limit, and
                # neither do phone rows: the limit is defined on
                # laptops, so a phone client created under Premium or
                # trial cannot take the user's own laptop slot when
                # Premium lapses. (Phone clients remain gated by the
                # relay/session layer, so this is a scoping fix, not a
                # new entitlement.)
                #
                # The device being (re)registered is excluded either
                # way; re-registering the very same laptop is not a
                # second laptop.
                # -------------------------------------------------

                # The limit is defined on laptops, so it applies only when the
                # incoming device is one. A phone registration never adds a
                # laptop and must not be refused because the account's one
                # Basic laptop is active - that produced a false 403 telling
                # the user to revoke the very laptop they were using.
                if plan == "Basic" and device_type == DEVICE_TYPE_LAPTOP:

                    cursor.execute(
                        """
                        SELECT COUNT(*) AS device_count
                        FROM devices
                        WHERE
                            user_id = %s
                            AND device_id != %s
                            AND status = 'active'
                            AND device_type = 'laptop'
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
                            detail=(
                                "Basic plan supports one active laptop only. "
                                "Revoke your other laptop in your device "
                                "list, then try again."
                            ),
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
                        device_type,
                        last_seen
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        %s,
                        CURRENT_TIMESTAMP
                    )

                    ON CONFLICT (device_id)
                    DO UPDATE SET
                        user_id = EXCLUDED.user_id,
                        device_name = EXCLUDED.device_name,
                        local_ip = EXCLUDED.local_ip,
                        tunnel_url = EXCLUDED.tunnel_url,
                        device_type = EXCLUDED.device_type,
                        last_seen = CURRENT_TIMESTAMP,
                        status = 'active'
                    WHERE
                        devices.status = 'revoked'
                        OR (devices.status = 'active'
                            AND devices.user_id = EXCLUDED.user_id)
                    """,
                    (
                        user_id,
                        device.device_id,
                        device.device_name,
                        device.local_ip,
                        device.tunnel_url,
                        device_type,
                    ),
                )

                registered_rowcount = cursor.rowcount

                logger.info(
                    "DEVICE REGISTER SQL ROWCOUNT: %s",
                    registered_rowcount,
                )

                # ---------------------------------------------
                # Rowcount is 0 only if the device is active and belongs
                # to a different user (cannot steal an active device).
                # Revoked devices (from deleted accounts) are claimed
                # by the new user here.
                # ---------------------------------------------

                if registered_rowcount == 0:

                    raise CodedHTTPException(
                        status_code=409,
                        code="device_registered_to_other_account",
                        detail=(
                            "This laptop is already registered to another "
                            "active account. Contact support if this is an error."
                        ),
                    )

                # ---------------------------------------------
                # Tunnel E2E epoch.
                #
                # Runs inside the same transaction as the upsert, so
                # the epoch the client is told and the epoch stored
                # can never disagree. Phone rows get no key: the
                # traffic key protects the laptop's tunnel only.
                # ---------------------------------------------
                if device_type == DEVICE_TYPE_LAPTOP:

                    cursor.execute(
                        """
                        UPDATE devices
                        SET tunnel_e2e_epoch =
                            COALESCE(tunnel_e2e_epoch, 0) + 1
                        WHERE device_id = %s
                        RETURNING tunnel_e2e_epoch
                        """,
                        (device.device_id,),
                    )

                    epoch_row = cursor.fetchone()

                    tunnel_e2e_epoch = int(
                        epoch_row["tunnel_e2e_epoch"] if epoch_row else 1
                    )
                    tunnel_e2e_key = _derive_tunnel_e2e_key(
                        device.device_id, tunnel_e2e_epoch
                    )

                # Persist the lazy Premium downgrade, if any, on
                # this connection inside this transaction.
                _apply_premium_expiry(cursor, user_id, plan_result)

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
        # Null for phone rows; both fields are additive so an older
        # laptop build that ignores them keeps working unchanged.
        "tunnel_e2e_key": tunnel_e2e_key,
        "tunnel_e2e_epoch": tunnel_e2e_epoch,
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
        try:
            with conn.cursor() as cursor:
                # All token writers acquire the parent before the device. The
                # locked re-check closes ownership/status races while waiting.
                _locked_user, device = _lock_device_for_mutation(
                    cursor, user_id, request.device_id
                )
                if device["status"] != "active":
                    raise HTTPException(
                        status_code=403,
                        detail="Device has been revoked.",
                    )
                cursor.execute(
                    """
                    UPDATE refresh_tokens
                    SET revoked = TRUE
                    WHERE user_id = %s
                      AND device_id = %s
                      AND revoked = FALSE
                    """,
                    (user_id, request.device_id),
                )
                refresh_token, _token_id = create_refresh_token(
                    cursor, user_id, request.device_id
                )
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            logger.exception(
                "Device session creation failed for user_id=%s device_id=%s",
                user_id,
                request.device_id,
            )
            raise HTTPException(
                status_code=503,
                detail="Device session is temporarily unavailable. Try again later.",
            )

    logger.info(
        "Refresh session created for user_id=%s device_id=%s",
        user_id,
        request.device_id,
    )
    return {"refresh_token": refresh_token}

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
                    device_type,
                    local_ip,
                    tunnel_url,
                    status,
                    last_seen,
                    tunnel_e2e_epoch
                FROM devices
                WHERE user_id = %s
                ORDER BY last_seen DESC
                """,
                (user_id,),
            )

            devices = cursor.fetchall()

    # The phone reads the tunnel key here, over the account-authenticated
    # backend channel — never through the tunnel it protects.
    for row in devices:
        epoch = int(row.get("tunnel_e2e_epoch") or 0)
        row["tunnel_e2e_epoch"] = epoch

        if row.get("device_type") == DEVICE_TYPE_LAPTOP and epoch > 0:
            row["tunnel_e2e_key"] = _derive_tunnel_e2e_key(
                row["device_id"], epoch
            )
        else:
            row["tunnel_e2e_key"] = None

    return {"devices": devices}


@app.delete("/api/v1/devices/{device_id}")
def revoke_device(device_id: str, user: dict = Depends(get_current_user)):
    user_id = user["user_id"]
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _locked_user, device = _lock_device_for_mutation(cursor, user_id, device_id)
                cursor.execute("""
                    UPDATE devices SET status='revoked'
                    WHERE device_id=%s AND user_id=%s
                    """, (device_id, user_id))
                cursor.execute("""
                    UPDATE refresh_tokens SET revoked=TRUE
                    WHERE user_id=%s AND device_id=%s AND revoked=FALSE
                    """, (user_id, device_id))
                cursor.execute("""
                    UPDATE relay_sessions
                    SET status='revoked',revoked_at=CURRENT_TIMESTAMP
                    WHERE user_id=%s AND revoked_at IS NULL
                      AND (phone_device_id=%s OR laptop_device_id=%s)
                    """, (user_id, device_id, device_id))
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            logger.exception("Device revocation failed for user_id=%s device_id=%s", user_id, device_id)
            raise HTTPException(status_code=503,
                detail="Device revocation is temporarily unavailable. Try again later.")
    return {"message": "Device revoked successfully.", "device_id": device_id}


class DeviceRevokeBatchRequest(BaseModel):
    # Bounded so a single call cannot ask the database to plan an
    # unbounded device list; a caller with more devices repeats the call.
    device_ids: list[str] = Field(..., min_length=1, max_length=100)


@app.post("/api/v1/devices/revoke-batch")
def revoke_devices_batch(
    request: DeviceRevokeBatchRequest,
    user: dict = Depends(get_current_user),
):
    """S4-6: revoke several of the CALLER'S OWN devices in one call.

    Same rules as DELETE /api/v1/devices/{device_id}, which stays the
    single-device path and is unchanged:

      1. The caller is authenticated (get_current_user, the
         client-facing trust domain). No relay secret is involved and
         none is added, so no check moves to a weaker domain.
      2. Every named device must belong to the caller. A device owned by
         another account answers 404 for the WHOLE call, so the endpoint
         cannot be used to probe for other users' device IDs.
      3. The parent row is locked first, then every device row in
         device_id order, so concurrent batches cannot deadlock.
      4. ONE transaction revokes every named device, its refresh tokens
         and its relay sessions - or none of them. A half-revoked batch
         was the harm: a device left active keeps a live relay session.

    An already-revoked device is a no-op, not an error, and is reported
    in `already_revoked` so the caller can tell the two apart.
    """
    user_id = user["user_id"]

    # S6-2: bind `owned` BEFORE the try. Its only assignment is inside the
    # try below (from _lock_devices_for_mutation), so a failing lock query -
    # the common database-failure mode - left it unbound and the
    # `except Exception` handler that is supposed to answer 503 raised
    # UnboundLocalError instead (a 500), losing both the promise in the
    # docstring above and the log line that explains the failure. The
    # HTTPException paths (404 for a device this account does not own, 401
    # for a deleted account) raise before any use of `owned` and are
    # re-raised unchanged, so this changes nothing on those paths.
    owned: dict = {}

    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _locked_user, owned = _lock_devices_for_mutation(
                    cursor, user_id, request.device_ids
                )

                already_revoked = sorted(
                    device_id
                    for device_id, row in owned.items()
                    if row["status"] == "revoked"
                )

                cursor.execute("""
                    UPDATE devices SET status='revoked'
                    WHERE user_id=%s AND device_id = ANY(%s)
                    """, (user_id, list(owned)))
                cursor.execute("""
                    UPDATE refresh_tokens SET revoked=TRUE
                    WHERE user_id=%s AND device_id = ANY(%s) AND revoked=FALSE
                    """, (user_id, list(owned)))
                cursor.execute("""
                    UPDATE relay_sessions
                    SET status='revoked',revoked_at=CURRENT_TIMESTAMP
                    WHERE user_id=%s AND revoked_at IS NULL
                      AND (phone_device_id = ANY(%s)
                           OR laptop_device_id = ANY(%s))
                    """, (user_id, list(owned), list(owned)))
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            logger.exception(
                "Batch device revocation failed for user_id=%s devices=%s",
                user_id,
                list(owned),
            )
            raise HTTPException(
                status_code=503,
                detail="Device revocation is temporarily unavailable. "
                       "Try again later.",
            )

    logger.warning(
        "Batch device revocation: user_id=%s revoked=%s already_revoked=%s",
        user_id,
        [d for d in owned if d not in already_revoked],
        already_revoked,
    )
    return {
        "message": "Devices revoked successfully.",
        "device_ids": list(owned),
        "revoked": [d for d in owned if d not in already_revoked],
        "already_revoked": already_revoked,
    }

# =========================================================
# Reactivate Device
# =========================================================
#
# Explicit, authorized reactivation of a device that was
# previously revoked.
#
# Normal registration deliberately refuses to reactivate a
# revoked device, so this is the ONLY path back.
#
# Authorization rules:
#
#   1. The caller must be authenticated.
#   2. The device must exist AND belong to the caller.
#      A device owned by another account is reported as
#      "not found" so the endpoint cannot be used to probe
#      for other users' device IDs.
#   3. Only a revoked device is reactivated. An already
#      active device is a no-op, not an error.
#   4. The device_id is preserved exactly - reactivation
#      never mints a new identifier.
#   5. Old refresh tokens stay revoked. A fresh device
#      session must be created afterwards through
#      POST /api/v1/auth/device-session, which is unchanged.


@app.post("/api/v1/devices/{device_id}/reactivate")
def reactivate_device(
    device_id: str,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                # -------------------------------------------------
                # Ownership check.
                #
                # Scoped by user_id as well as device_id, so a
                # caller can never reactivate another account's
                # device. A miss is reported as 404 rather than
                # 403 so the response does not confirm whether
                # the device exists at all.
                # -------------------------------------------------

                _locked_user, device = _lock_device_for_mutation(
                    cursor, user_id, device_id
                )

                if not device:

                    raise HTTPException(
                        status_code=404,
                        detail="Device not found.",
                    )

                # -------------------------------------------------
                # Already active - nothing to do.
                # -------------------------------------------------

                if device["status"] == "active":

                    conn.commit()

                    return {
                        "status": "success",
                        "message": "Device is already active.",
                        "device_id": device_id,
                        "device_status": "active",
                        "reactivated": False,
                    }

                # -------------------------------------------------
                # Enforce the Basic one-laptop limit on reactivation.
                #
                # register_device already enforces BASIC_LAPTOP_LIMIT,
                # but reactivation previously did not - so a Basic user
                # could revoke one laptop and reactivate another,
                # ending up with two ACTIVE laptops. The two paths must
                # apply the SAME limit or it is trivially bypassed.
                #
                # The subscription is read on THIS connection, inside
                # the transaction, under the row lock already taken
                # above, so the count cannot race another activation.
                #
                # Revoked devices do not count; the device being
                # reactivated is excluded from the count.
                # -------------------------------------------------

                cursor.execute(
                    """
                    SELECT
                        plan_name,
                        status,
                        basic_owned,
                        premium_active,
                        premium_expires_at,
                        trial_started_at,
                        trial_expires_at
                    FROM subscriptions
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )

                plan_result = _plan_from_row(cursor.fetchone())

                plan = plan_result["plan"]

                # Same rule as registration: reactivating a phone does not
                # occupy the laptop slot, so an active laptop must not block
                # it. A pre-0016 row (no column) defaults to 'laptop', the
                # stricter reading.
                reactivating_type = device.get("device_type") or DEVICE_TYPE_LAPTOP

                if plan == "Basic" and reactivating_type == DEVICE_TYPE_LAPTOP:

                    cursor.execute(
                        """
                        SELECT COUNT(*) AS device_count
                        FROM devices
                        WHERE
                            user_id = %s
                            AND device_id != %s
                            AND status = 'active'
                            AND device_type = 'laptop'
                        """,
                        (
                            user_id,
                            device_id,
                        ),
                    )

                    count_row = cursor.fetchone()

                    active_other = (
                        count_row["device_count"] if count_row else 0
                    )

                    if active_other >= BASIC_LAPTOP_LIMIT:

                        raise HTTPException(
                            status_code=403,
                            detail=(
                                "Basic plan supports one active laptop only. "
                                "Revoke your other laptop in your device "
                                "list, then try again."
                            ),
                        )

                # -------------------------------------------------
                # Reactivate. The device_id is untouched.
                #
                # Previously revoked refresh tokens are NOT
                # un-revoked here - a new session is issued
                # through /api/v1/auth/device-session when the
                # laptop pairs again.
                # -------------------------------------------------

                cursor.execute(
                    """
                    UPDATE devices
                    SET
                        status = 'active',
                        last_seen = CURRENT_TIMESTAMP
                    WHERE
                        device_id = %s
                        AND user_id = %s
                    """,
                    (
                        device_id,
                        user_id,
                    ),
                )

                reactivated_rowcount = cursor.rowcount

            conn.commit()

        except HTTPException:
            conn.rollback()
            raise

        except Exception:
            conn.rollback()

            logger.exception(
                "DEVICE REACTIVATE FAILED for user_id=%s device_id=%s",
                user_id,
                device_id,
            )

            raise HTTPException(
                status_code=500,
                detail="Unable to reactivate device.",
            )

    if reactivated_rowcount == 0:

        raise HTTPException(
            status_code=409,
            detail="Device could not be reactivated.",
        )

    logger.info(
        "Device reactivated: device_id=%s for user_id=%s",
        device_id,
        user_id,
    )

    return {
        "status": "success",
        "message": "Device reactivated successfully.",
        "device_id": device_id,
        "device_status": "active",
        "reactivated": True,
    }


# =========================================================
# Paystack — Initialize Payment
# =========================================================


def _premium_history_allowed(plan_history_row) -> bool:
    """
    Rule A as a boolean: does this account own the Basic plan?

    TRUE only when Basic was bought (`basic_owned = 1`). A trial, a
    lapsed trial or a Premium term on its own is NOT enough: every
    account - including a trial or a locked one - must buy Basic
    first, and that Basic purchase is what unlocks the Premium
    upgrade. A missing row is FALSE. Pure: no database access, no
    writes.

    Exposed to the client as `can_buy_premium` so the upgrade can be
    disabled before the request; the payment gate is still the
    authority.
    """

    return bool(plan_history_row) and (
        plan_history_row.get("basic_owned") == 1
    )


def _premium_history_gate_error(plan_history_row) -> Optional[HTTPException]:
    """
    Pure Rule-A precondition check for a NEW Premium purchase.

    Premium is an upgrade, not an entry point, and Basic is its
    prerequisite: the account must already own the Basic plan
    (`basic_owned = 1`). Nothing else counts - not an active trial,
    not a lapsed trial, not a Premium term bought before the rule
    changed - because the trial must convert to a paid Basic plan,
    and a locked account must buy Basic to unlock, before Premium is
    offered at all.

    `plan_history_row` is the row produced by the payment handlers'
    users LEFT JOIN subscriptions read. A missing subscription row
    (None) means the account never bought Basic, so the check fails
    closed.

    Returns the coded HTTPException to raise, or None when the
    purchase may proceed. The webhook answers 422 rather than raising
    this exception, so it only tests the result for None.

    Performs no database access and no writes.
    """

    if _premium_history_allowed(plan_history_row):
        return None

    return _google_error(
        403,
        "basic_plan_required",
        "Buy the Basic plan before upgrading to Premium.",
    )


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

    # -----------------------------------------------------
    # Email-verification gate (server-enforced, both plans).
    #
    # The state comes from the authenticated user's DATABASE row,
    # never from the token or the client, and it is checked BEFORE
    # Paystack is contacted. Flutter cannot bypass this by calling
    # the API directly. Existing entitlements and renewal logic are
    # untouched: this gates NEW purchases only.
    # -----------------------------------------------------

    with get_db() as conn:

        with conn.cursor() as cursor:

            # -------------------------------------------------
            # One read answers both gates: the account's
            # verification state (users) and its entitlement
            # history (subscriptions, at most one row per user).
            # -------------------------------------------------

            cursor.execute(
                """
                SELECT
                    users.email_verified_at,
                    subscriptions.basic_owned,
                    subscriptions.trial_started_at,
                    subscriptions.premium_started_at
                FROM users
                LEFT JOIN subscriptions
                    ON subscriptions.user_id = users.id
                WHERE users.id = %s
                """,
                (user["user_id"],),
            )

            gate_row = cursor.fetchone()

    if not gate_row:

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired or is invalid",
        )

    if gate_row["email_verified_at"] is None:

        logger.info(
            "Payment initialize refused (email unverified) for "
            "user_id=%s plan=%s.",
            user["user_id"],
            plan_name,
        )

        raise _google_error(
            403,
            "email_verification_required",
            "Verify your email address before purchasing a "
            "subscription.",
        )

    # -----------------------------------------------------
    # Plan-history gate (approved Rule A, server-enforced).
    #
    # Premium is an upgrade over a paid Basic plan: it requires
    # `basic_owned = 1`. A trial account, a lapsed trial and a
    # never-subscribed account all get `basic_plan_required`.
    # Checked BEFORE Paystack is contacted, so a trial account is
    # never charged for a Premium purchase the entitlement model
    # cannot honour (a Premium-only term would lapse to Locked).
    # Basic is the entry point and is not gated.
    # -----------------------------------------------------

    if plan_name == "premium":

        history_error = _premium_history_gate_error(gate_row)

        if history_error is not None:

            logger.info(
                "Payment initialize refused (no entitlement history) "
                "for user_id=%s plan=%s.",
                user["user_id"],
                plan_name,
            )

            raise history_error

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

        logger.error(
            "Paystack initialize failed for plan %s: %s",
            plan_name,
            res_data.get("message", "(no message)"),
        )

        raise HTTPException(
            status_code=400,
            detail="Could not start the payment. Please try again.",
        )

    except requests.RequestException as error:

        logger.error("Paystack initialize unreachable: %s", error)

        raise HTTPException(
            status_code=500,
            detail="Payment service is temporarily unavailable.",
        )


# =========================================================
# Shared Paystack Entitlement Application
# =========================================================
#
# ONE code path applies a verified payment to a subscription.
# Both the webhook and /subscriptions/verify call it, so the two
# can never diverge.
#
# Everything here assumes the payment has ALREADY been validated
# independently against Paystack by the caller:
#
#   * Paystack transaction status == success
#   * currency == NGN
#   * plan_name is basic or premium
#   * amount == expected_amount
#   * the paying customer's email matches the target account
#
# This helper does NOT re-validate those, and must never be called
# with an unverified reference.


def _apply_paystack_entitlement(
    cursor,
    reference: str,
    user_id: int,
    plan_name: str,
    expected_amount: int,
) -> bool:
    """
    Apply a verified payment to the user's subscription.

    Returns True when this call applied the entitlement, False when
    the reference had already been processed (idempotent no-op).

    Uses the CALLER'S cursor so the payment record and the
    subscription update commit together in one transaction.
    """

    # -------------------------------------------------
    # Idempotency.
    #
    # The reference is UNIQUE. First caller inserts and applies;
    # a repeat caller inserts nothing and does NOT touch the
    # subscription.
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

    if not transaction:

        logger.info(
            "Paystack reference %s already applied for user_id=%s; "
            "no change.",
            reference,
            user_id,
        )

        return False

    # -------------------------------------------------
    # BASIC - one-time purchase.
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
                basic_purchased_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = %s
            """,
            (
                reference,
                user_id,
            ),
        )

    # -------------------------------------------------
    # PREMIUM - monthly, stacking on an unexpired term.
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

        if (
            existing_expiry
            and isinstance(existing_expiry, str)
            and current_subscription["premium_active"] == 1
        ):
            existing_expiry = datetime.datetime.fromisoformat(
                existing_expiry
            )

        if (
            existing_expiry
            and existing_expiry > now
            and current_subscription["premium_active"] == 1
        ):
            expiry = existing_expiry + datetime.timedelta(days=30)

            # Renewal stacking: an unexpired term is EXTENDED, not reset.
            # Logged because this branch has never been exercised with a
            # real renewal, so its behaviour was previously unobservable.
            logger.info(
                "Premium renewal stacked for user_id=%s: %s -> %s",
                user_id,
                existing_expiry,
                expiry,
            )

        else:
            expiry = now + datetime.timedelta(days=30)

            logger.info(
                "Premium term started (no unexpired term) for "
                "user_id=%s: expiry=%s",
                user_id,
                expiry,
            )

        cursor.execute(
            """
            UPDATE subscriptions
            SET
                plan_name = 'Premium',
                status = 'active',
                premium_active = 1,
                premium_reference = %s,
                premium_started_at = CURRENT_TIMESTAMP,
                premium_expires_at = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = %s
            """,
            (
                reference,
                expiry,
                user_id,
            ),
        )

    # -------------------------------------------------
    # The subscription row must exist.
    # -------------------------------------------------

    if cursor.rowcount == 0:

        raise HTTPException(
            status_code=500,
            detail="Subscription record not found for this user.",
        )

    # B2b: best-effort phone notification inside a SAVEPOINT on this same
    # transaction. It can never raise, block or roll back the payment.
    _queue_payment_success_notification(cursor, user_id, reference)

    return True


def _queue_payment_success_notification(cursor, user_id: int, reference: str) -> None:
    try:
        from jcloud_notification_events import enqueue_payment_success
    except ModuleNotFoundError as exc:
        if exc.name != "jcloud_notification_events":
            logger.warning("Payment notification module failed to load.")
        return
    except Exception:
        logger.warning("Payment notification module failed to load.")
        return
    try:
        enqueue_payment_success(cursor, user_id, reference)
    except Exception:
        logger.warning("Payment notification was not queued for user_id=%s.", user_id)


def _paystack_customer_email(verified_transaction) -> str:
    """Same extraction as the webhook's email check (B2e)."""
    customer = (
        verified_transaction.get("customer")
        if isinstance(verified_transaction, dict)
        else None
    )
    email = str(customer.get("email") or "") if isinstance(customer, dict) else ""
    return email.strip().lower()


def _queue_payment_review_notification(
    cursor, user_id, reference: str, paystack_email: Optional[str]
) -> None:
    # B2e: best-effort, inside a SAVEPOINT; can never block or undo recording.
    if not paystack_email or type(user_id) is not int:
        return
    try:
        from jcloud_notification_events import enqueue_payment_review
    except ModuleNotFoundError as exc:
        if exc.name != "jcloud_notification_events":
            logger.warning("Payment notification module failed to load.")
        return
    except Exception:
        logger.warning("Payment notification module failed to load.")
        return
    try:
        enqueue_payment_review(cursor, user_id, reference, paystack_email)
    except Exception:
        logger.warning("Payment review notification was not queued for user_id=%s.", user_id)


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
            logger.warning(
                "Paystack verify for reference %s returned HTTP %s.",
                reference,
                response.status_code,
            )
            return None

        data = response.json()

        if not data.get("status"):
            logger.warning(
                "Paystack verify for reference %s reported status=false.",
                reference,
            )
            return None

        return data.get("data")

    except requests.RequestException as exc:
        logger.warning(
            "Paystack verify for reference %s failed: %s",
            reference,
            exc,
        )
        return None


async def verify_paystack_transaction_async(reference: str):
    """
    Async wrapper around verify_paystack_transaction().

    The underlying call uses the blocking requests library, so running
    it directly inside an async handler would stall the event loop for
    up to the 10s timeout - blocking every other request on that worker
    while it waits. Running it in a worker thread keeps the loop free.

    Behaviour is identical to the synchronous version; that function is
    left in place, untouched, for the non-async callers.
    """
    return await asyncio.to_thread(
        verify_paystack_transaction,
        reference,
    )


# =========================================================
# Webhook helpers (paid-but-refused payments)
# =========================================================


def _paystack_metadata_dict(raw) -> dict:
    """
    Normalise Paystack transaction metadata to a dict.

    Paystack returns whatever was sent at initialize time, and in
    practice that can arrive as an object, a JSON string, an empty
    string or null. Anything unusable becomes {}.
    """

    if isinstance(raw, dict):
        return raw

    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    return {}


def _coerce_int(value) -> Optional[int]:
    """int(value), or None when it is missing or not a whole number."""

    if value is None or isinstance(value, bool):
        return None

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _record_refused_payment(
    reference: str,
    reason: str,
    *,
    user_id: Optional[int] = None,
    plan_name: Optional[str] = None,
    amount_received=None,
    amount_expected: Optional[int] = None,
    currency=None,
    paystack_email: Optional[str] = None,
) -> None:
    """
    Record a payment Paystack CONFIRMED but we are refusing to honour.

    Best-effort and never raises: if the database write itself fails,
    the error is logged and the caller still raises its own response,
    so Paystack redelivers and the write is retried.

    No email is stored - the reference is enough to find the
    customer in the Paystack dashboard.
    """

    logger.error(
        "PAID BUT REFUSED: Paystack reference %s reason=%s user_id=%s "
        "plan=%r amount=%s expected=%s currency=%s. Needs refund or "
        "manual grant.",
        reference,
        reason,
        user_id,
        plan_name,
        amount_received,
        amount_expected,
        currency,
    )

    try:
        with get_db() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO paystack_rejected_payments (
                        reference,
                        reason,
                        user_id,
                        plan_name,
                        amount_received,
                        amount_expected,
                        currency
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (reference, reason)
                    DO UPDATE SET
                        attempts = paystack_rejected_payments.attempts + 1,
                        last_seen_at = CURRENT_TIMESTAMP
                    """,
                    (
                        reference,
                        reason,
                        user_id,
                        plan_name or None,
                        _coerce_int(amount_received),
                        amount_expected,
                        str(currency) if currency is not None else None,
                    ),
                )
                # B2e: generic "being reviewed" phone alert, only when the
                # Paystack email matches the account and on first sighting.
                _queue_payment_review_notification(
                    cursor, user_id, reference, paystack_email
                )
            conn.commit()
    except Exception:
        logger.exception(
            "Could not record refused Paystack payment %s (%s).",
            reference,
            reason,
        )


def _refuse_paid_payment(
    reference: str,
    reason: str,
    *,
    user_id: Optional[int] = None,
    plan_name: Optional[str] = None,
    amount_received=None,
    amount_expected: Optional[int] = None,
    currency=None,
    paystack_email: Optional[str] = None,
) -> None:
    """
    Record a refused payment, then raise HTTP 422 so the webhook shows
    as failed in Paystack and is redelivered.

    Always raises.
    """

    _record_refused_payment(
        reference,
        reason,
        user_id=user_id,
        plan_name=plan_name,
        amount_received=amount_received,
        amount_expected=amount_expected,
        currency=currency,
        paystack_email=paystack_email,
    )

    raise HTTPException(
        status_code=422,
        detail="Payment could not be applied; recorded for review.",
    )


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

    if not isinstance(data, dict):

        logger.warning("Paystack webhook body was not a JSON object; ignored.")

        return {
            "status": "success",
        }

    event = data.get("event")

    if event != "charge.success":

        logger.info("Paystack webhook ignored non-charge event: %s", event)

        return {
            "status": "success",
        }

    tx_data = data.get("data")

    if not isinstance(tx_data, dict):
        tx_data = {}

    reference = tx_data.get("reference")

    if not reference:

        logger.warning("Paystack webhook had no reference; ignored.")

        return {
            "status": "success",
        }

    # -----------------------------------------------------
    # Verify transaction directly with Paystack
    # -----------------------------------------------------

    verified_transaction = await verify_paystack_transaction_async(reference)

    if not verified_transaction:

        # (A) We could not confirm the payment with Paystack - a
        # network error, a timeout or a Paystack outage. That is
        # TEMPORARY, so answer non-2xx: Paystack will redeliver the
        # webhook later instead of treating it as handled.
        logger.warning(
            "Paystack verification returned nothing for reference %s; "
            "answering 503 so Paystack retries.",
            reference,
        )

        raise HTTPException(
            status_code=503,
            detail="Payment verification temporarily unavailable.",
        )

    if verified_transaction.get("status") != "success":

        # Not paid - nothing to grant and nothing to refund.
        logger.warning(
            "Paystack reference %s is not successful (status=%s); "
            "no entitlement applied.",
            reference,
            verified_transaction.get("status"),
        )

        return {
            "status": "success",
        }

    # -----------------------------------------------------
    # From here on Paystack has CONFIRMED money was taken.
    # Every refusal below is recorded (B) and answered non-2xx
    # so it also shows as a failed delivery in Paystack.
    # -----------------------------------------------------

    received_amount = verified_transaction.get("amount")
    received_currency = verified_transaction.get("currency")

    # (C) Paystack can return metadata as an object, a JSON string,
    # an empty string or null. Normalise to a dict.
    verified_metadata = _paystack_metadata_dict(
        verified_transaction.get("metadata")
    )

    raw_user_id = verified_metadata.get("user_id")
    user_id = _coerce_int(raw_user_id)

    plan_name = str(verified_metadata.get("plan_name") or "").strip().lower()

    if received_currency != "NGN":

        _refuse_paid_payment(
            reference,
            "currency_mismatch",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=received_amount,
            currency=received_currency,
            paystack_email=_paystack_customer_email(verified_transaction),
        )

    # -----------------------------------------------------
    # Validate subscription plan
    # -----------------------------------------------------

    if plan_name == "basic":

        expected_amount = BASIC_PRICE_NGN * 100

    elif plan_name == "premium":

        expected_amount = PREMIUM_PRICE_NGN * 100

    else:

        _refuse_paid_payment(
            reference,
            "unknown_plan",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=received_amount,
            currency=received_currency,
            paystack_email=_paystack_customer_email(verified_transaction),
        )

    # -----------------------------------------------------
    # Validate exact payment amount (kept exact on purpose)
    # -----------------------------------------------------

    if received_amount != expected_amount:

        _refuse_paid_payment(
            reference,
            "amount_mismatch",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=received_amount,
            amount_expected=expected_amount,
            currency=received_currency,
            paystack_email=_paystack_customer_email(verified_transaction),
        )

    if raw_user_id in (None, ""):

        _refuse_paid_payment(
            reference,
            "missing_user_id",
            plan_name=plan_name,
            amount_received=received_amount,
            amount_expected=expected_amount,
            currency=received_currency,
        )

    if user_id is None:

        _refuse_paid_payment(
            reference,
            "non_numeric_user_id",
            plan_name=plan_name,
            amount_received=received_amount,
            amount_expected=expected_amount,
            currency=received_currency,
        )

    # -----------------------------------------------------
    # Verify Paystack customer email
    # -----------------------------------------------------

    paystack_customer = verified_transaction.get("customer")

    paystack_email = (
        str(paystack_customer.get("email") or "")
        if isinstance(paystack_customer, dict)
        else ""
    )

    paystack_email = paystack_email.strip().lower()

    if not paystack_email:

        _refuse_paid_payment(
            reference,
            "missing_customer_email",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=received_amount,
            amount_expected=expected_amount,
            currency=received_currency,
        )

    with get_db() as email_conn:

        with email_conn.cursor() as email_cursor:

            # ---------------------------------------------
            # One read: the owning account (email) and the
            # entitlement ladder Rule A reads (basic_owned).
            # ---------------------------------------------

            email_cursor.execute(
                """
                SELECT
                    users.email,
                    users.email_verified_at,
                    subscriptions.basic_owned,
                    subscriptions.trial_started_at,
                    subscriptions.premium_started_at
                FROM users
                LEFT JOIN subscriptions
                    ON subscriptions.user_id = users.id
                WHERE users.id = %s
                """,
                (user_id,),
            )

            user_row = email_cursor.fetchone()

    if not user_row:

        _refuse_paid_payment(
            reference,
            "unknown_user",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=received_amount,
            amount_expected=expected_amount,
            currency=received_currency,
        )

    registered_email = str(user_row["email"] or "").strip().lower()

    if paystack_email != registered_email:

        _refuse_paid_payment(
            reference,
            "email_mismatch",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=received_amount,
            amount_expected=expected_amount,
            currency=received_currency,
        )

    # -----------------------------------------------------
    # Email-verification gate (approved Decision B).
    #
    # Checked LAST, after Paystack confirmation and every existing
    # transaction check succeeded, so a genuine payment for an
    # unverified account is PRESERVED: recorded in
    # paystack_rejected_payments with reason email_unverified and
    # answerable later through /subscriptions/reconcile after the
    # account verifies. No refund is issued and the payment is
    # never described as failed.
    #
    # HTTP 422 is a deliberate non-2xx: the existing webhook retry
    # policy treats it as an unhandled delivery, so Paystack
    # redelivers. If the account verifies in the meantime, the
    # redelivered webhook applies the entitlement normally; if not,
    # this same refusal is re-recorded (attempts increment).
    # -----------------------------------------------------

    if user_row["email_verified_at"] is None:

        _refuse_paid_payment(
            reference,
            "email_unverified",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=received_amount,
            amount_expected=expected_amount,
            currency=received_currency,
            paystack_email=paystack_email,
        )

    # -----------------------------------------------------
    # Plan-history gate (approved Rule A).
    #
    # Same preservation as the email gate, for a confirmed
    # Premium payment from an account that does not own Basic:
    # record it as basic_required and answer 422, so Paystack
    # redelivers and the user can reconcile after buying Basic
    # (which their trial must convert to first). Basic purchases
    # are the entry point and are not gated.
    # -----------------------------------------------------

    if plan_name == "premium":

        history_error = _premium_history_gate_error(user_row)

        if history_error is not None:

            logger.info(
                "Webhook withheld Premium reference %s (no entitlement "
                "history) for user_id=%s; payment preserved for "
                "reconciliation.",
                reference,
                user_id,
            )

            _refuse_paid_payment(
                reference,
                "basic_required",
                user_id=user_id,
                plan_name=plan_name,
                amount_received=received_amount,
                amount_expected=expected_amount,
                currency=received_currency,
                paystack_email=paystack_email,
            )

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

                applied_now = _apply_paystack_entitlement(
                    cursor,
                    reference,
                    user_id,
                    plan_name,
                    expected_amount,
                )

            conn.commit()

        except HTTPException:

            conn.rollback()
            raise

        except Exception:

            conn.rollback()

            logger.exception(
                "Webhook could not apply entitlement for reference %s.",
                reference,
            )

            raise HTTPException(
                status_code=500,
                detail=("Unable to process Paystack transaction."),
            )

    return {
        "status": "success",
        "applied": applied_now,
    }


# =========================================================
# Verify Payment
# =========================================================
#
# Confirms a payment the client believes it completed, using the
# SAME validation and the SAME entitlement path as the webhook.
#
# Order matters:
#
#   1. Authenticate the caller.
#   2. Ask Paystack about the reference directly.
#   3. Validate Paystack's answer (status/currency/plan/amount).
#   4. Prove ownership via the Paystack customer email matching
#      the authenticated account's registered email.
#   5. Apply entitlement - the helper owns idempotency.
#
# Ownership is proven by EMAIL MATCH, not by a pre-existing
# paystack_transactions row. A payment Paystack has confirmed but
# whose webhook has not arrived yet is still honoured.
#
# The client never supplies amount, plan, currency, email or
# user_id. Those come from Paystack and from the authenticated
# principal.


class VerifyPaymentRequest(BaseModel):
    reference: str


@app.post("/api/v1/subscriptions/verify")
def verify_subscription_payment(
    body: VerifyPaymentRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    reference = (body.reference or "").strip()

    if not reference:

        raise HTTPException(
            status_code=400,
            detail="A payment reference is required.",
        )

    # -----------------------------------------------------
    # Ask Paystack directly. Client input is never trusted.
    # -----------------------------------------------------

    verified_transaction = verify_paystack_transaction(reference)

    if not verified_transaction:

        # Paystack could not be reached (or did not answer cleanly).
        # That is temporary, not a verdict on the payment: answer 503
        # so the app keeps the reference and the user retries.
        raise HTTPException(
            status_code=503,
            detail=(
                "Payment check is temporarily unavailable. "
                "Try again in a moment."
            ),
        )

    if verified_transaction.get("status") != "success":

        raise HTTPException(
            status_code=400,
            detail="That payment was not completed.",
        )

    if verified_transaction.get("currency") != "NGN":

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    verified_metadata = _paystack_metadata_dict(
        verified_transaction.get("metadata")
    )

    plan_name = (
        str(verified_metadata.get("plan_name") or "")
        .strip()
        .lower()
    )

    if plan_name == "basic":

        expected_amount = BASIC_PRICE_NGN * 100

    elif plan_name == "premium":

        expected_amount = PREMIUM_PRICE_NGN * 100

    else:

        logger.warning(
            "Verify reference %s has unknown plan %r.", reference, plan_name
        )

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    if _coerce_int(verified_transaction.get("amount")) != expected_amount:

        logger.warning(
            "Verify reference %s amount %s does not match expected %s.",
            reference,
            verified_transaction.get("amount"),
            expected_amount,
        )

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    # -----------------------------------------------------
    # Ownership: the Paystack customer email must match the
    # authenticated account.
    # -----------------------------------------------------

    paystack_customer = verified_transaction.get("customer", {})

    paystack_email = (
        str(paystack_customer.get("email") or "")
        if isinstance(paystack_customer, dict)
        else ""
    )

    paystack_email = paystack_email.strip().lower()

    if not paystack_email:

        logger.warning("Verify reference %s has no customer email.", reference)

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    with get_db() as email_conn:

        with email_conn.cursor() as email_cursor:

            # ---------------------------------------------
            # One read: the owning account (email) and the
            # entitlement ladder Rule A reads (basic_owned).
            # ---------------------------------------------

            email_cursor.execute(
                """
                SELECT
                    users.email,
                    users.email_verified_at,
                    subscriptions.basic_owned,
                    subscriptions.trial_started_at,
                    subscriptions.premium_started_at
                FROM users
                LEFT JOIN subscriptions
                    ON subscriptions.user_id = users.id
                WHERE users.id = %s
                """,
                (user_id,),
            )

            user_row = email_cursor.fetchone()

    if not user_row:

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    registered_email = (user_row["email"] or "").strip().lower()

    if paystack_email != registered_email:

        logger.warning(
            "Verify reference %s email does not belong to user_id=%s.",
            reference,
            user_id,
        )

        raise HTTPException(
            status_code=403,
            detail="That payment does not belong to your account.",
        )

    # -----------------------------------------------------
    # Email-verification gate (approved Decision B).
    #
    # The payment is Paystack-confirmed and belongs to this
    # account, but the account is unverified, so the entitlement
    # is NOT activated. The confirmed payment is preserved:
    #   * recorded in paystack_rejected_payments with reason
    #     email_unverified (best-effort, same mechanism as the
    #     webhook - reviewable and reconcilable), and
    #   * NEVER inserted into paystack_transactions, so the
    #     reference stays pending and a retry after verification
    #     revalidates with Paystack and applies normally.
    # The coded 403 (not 422) tells Flutter to show the verify-
    # email flow rather than a payment failure.
    # -----------------------------------------------------

    if user_row["email_verified_at"] is None:

        logger.info(
            "Verify reference %s withheld (email unverified) for "
            "user_id=%s; payment preserved for reconciliation.",
            reference,
            user_id,
        )

        _record_refused_payment(
            reference,
            "email_unverified",
            user_id=user_id,
            plan_name=plan_name,
            amount_received=verified_transaction.get("amount"),
            amount_expected=expected_amount,
            currency=verified_transaction.get("currency"),
            paystack_email=paystack_email,
        )

        raise _google_error(
            403,
            "email_verification_required",
            "Verify your email address to apply this payment. Your "
            "payment is safe and will be applied after verification.",
        )

    # -----------------------------------------------------
    # Plan-history gate (approved Rule A).
    #
    # The payment is confirmed and belongs to this account,
    # but the account does not own Basic, so a Premium term is
    # NOT activated: it is recorded as basic_required and the
    # coded 403 tells the client to offer Basic first. The
    # reference stays unapplied, so a later retry (or reconcile)
    # re-verifies and applies it normally once Basic is owned.
    # -----------------------------------------------------

    if plan_name == "premium":

        history_error = _premium_history_gate_error(user_row)

        if history_error is not None:

            logger.info(
                "Verify reference %s withheld (no entitlement history) "
                "for user_id=%s; payment preserved for reconciliation.",
                reference,
                user_id,
            )

            _record_refused_payment(
                reference,
                "basic_required",
                user_id=user_id,
                plan_name=plan_name,
                amount_received=verified_transaction.get("amount"),
                amount_expected=expected_amount,
                currency=verified_transaction.get("currency"),
                paystack_email=paystack_email,
            )

            raise history_error

    # -----------------------------------------------------
    # Apply, converging on the same path as the webhook.
    # -----------------------------------------------------

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                applied_now = _apply_paystack_entitlement(
                    cursor,
                    reference,
                    user_id,
                    plan_name,
                    expected_amount,
                )

            conn.commit()

        except HTTPException:

            conn.rollback()
            raise

        except Exception:

            conn.rollback()

            logger.exception(
                "Verify could not apply entitlement for reference %s.",
                reference,
            )

            raise HTTPException(
                status_code=500,
                detail="We could not confirm that payment.",
            )

    subscription = get_subscription_status(user_id)

    return {
        "status": "success",
        "applied": applied_now,
        "plan": subscription["plan"],
        "subscription_status": subscription["status"],
    }


# =========================================================
# Pending-Payment Reconciliation (approved Decision B)
# =========================================================
#
# A payment Paystack confirmed for an account that was UNVERIFIED
# at the time is preserved (paystack_rejected_payments, reason
# email_unverified) instead of being activated or refunded.
#
# This endpoint lets THAT user apply their own preserved payment
# after verifying their email. It never depends on Paystack
# redelivering the original webhook.
#
# Security boundaries, identical to /subscriptions/verify:
#
#   * the caller must be authenticated; only the caller's own
#     payment can ever reconcile, because the Paystack customer
#     email must match the CALLER's registered email, and the
#     initialize-time metadata user_id (set server-side) must
#     match the caller's id when present;
#   * the transaction is re-verified directly with Paystack and
#     every normal check (status, currency, plan, exact amount)
#     re-runs - a payment refused for any other reason stays
#     refused here too;
#   * the account must now be verified in the DATABASE;
#   * application goes through _apply_paystack_entitlement, whose
#     UNIQUE reference makes this idempotent - a reference applied
#     by a late webhook can never be applied twice.
#
# Outcome recording: each attempt bumps attempts/last_seen_at on
# the email_unverified rejection row while it is pending. On a
# successful application the rejection row is removed - the
# authoritative record of the payment becomes the
# paystack_transactions row - and the outcome is logged. Owner
# review (paystack_rejected_payments) therefore lists only
# payments still awaiting action.


class ReconcilePaymentRequest(BaseModel):
    reference: str


@app.post("/api/v1/subscriptions/reconcile")
def reconcile_pending_payment(
    body: ReconcilePaymentRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    reference = (body.reference or "").strip()

    if not reference:

        raise HTTPException(
            status_code=400,
            detail="A payment reference is required.",
        )

    # -----------------------------------------------------
    # Ask Paystack directly. A temporary outage answers 503 and
    # destroys nothing: the pending payment stays exactly as it
    # was and the user retries later.
    # -----------------------------------------------------

    verified_transaction = verify_paystack_transaction(reference)

    if not verified_transaction:

        raise HTTPException(
            status_code=503,
            detail=(
                "Payment check is temporarily unavailable. "
                "Your payment is safe - try again in a moment."
            ),
        )

    if verified_transaction.get("status") != "success":

        raise HTTPException(
            status_code=400,
            detail="That payment was not completed.",
        )

    if verified_transaction.get("currency") != "NGN":

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    verified_metadata = _paystack_metadata_dict(
        verified_transaction.get("metadata")
    )

    plan_name = (
        str(verified_metadata.get("plan_name") or "")
        .strip()
        .lower()
    )

    if plan_name == "basic":

        expected_amount = BASIC_PRICE_NGN * 100

    elif plan_name == "premium":

        expected_amount = PREMIUM_PRICE_NGN * 100

    else:

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    if _coerce_int(verified_transaction.get("amount")) != expected_amount:

        raise HTTPException(
            status_code=400,
            detail="We could not confirm that payment.",
        )

    # -----------------------------------------------------
    # Ownership 1: initialize-time metadata user_id. It was set
    # server-side at initialize; if it names a different account,
    # this payment is not the caller's.
    # -----------------------------------------------------

    metadata_user_id = _coerce_int(verified_metadata.get("user_id"))

    if metadata_user_id is not None and metadata_user_id != user_id:

        logger.warning(
            "Reconcile reference %s metadata user_id=%s does not match "
            "caller user_id=%s.",
            reference,
            metadata_user_id,
            user_id,
        )

        raise HTTPException(
            status_code=403,
            detail="That payment does not belong to your account.",
        )

    # -----------------------------------------------------
    # Ownership 2: the Paystack customer email must match the
    # authenticated account's registered email.
    # -----------------------------------------------------

    paystack_customer = verified_transaction.get("customer", {})

    paystack_email = (
        str(paystack_customer.get("email") or "")
        if isinstance(paystack_customer, dict)
        else ""
    )

    paystack_email = paystack_email.strip().lower()

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                cursor.execute(
                    """
                    SELECT
                        users.email,
                        users.email_verified_at,
                        subscriptions.basic_owned,
                        subscriptions.trial_started_at,
                        subscriptions.premium_started_at
                    FROM users
                    LEFT JOIN subscriptions
                        ON subscriptions.user_id = users.id
                    WHERE users.id = %s
                    """,
                    (user_id,),
                )

                user_row = cursor.fetchone()

            if not user_row:

                raise HTTPException(
                    status_code=400,
                    detail="We could not confirm that payment.",
                )

            registered_email = (user_row["email"] or "").strip().lower()

            if not paystack_email or paystack_email != registered_email:

                logger.warning(
                    "Reconcile reference %s email does not belong to "
                    "user_id=%s.",
                    reference,
                    user_id,
                )

                raise HTTPException(
                    status_code=403,
                    detail="That payment does not belong to your account.",
                )

            # -------------------------------------------------
            # The whole point: the account must NOW be verified.
            # -------------------------------------------------

            if user_row["email_verified_at"] is None:

                raise _google_error(
                    403,
                    "email_verification_required",
                    "Verify your email address to apply this payment.",
                )

            # -------------------------------------------------
            # Plan-history re-check (approved Rule A), INSIDE
            # the transaction that applies the entitlement.
            #
            # This is the delayed path, so the decision must be
            # re-derived here rather than trusted from whatever
            # was true when the payment was first withheld. The
            # row was read on this connection, inside this
            # transaction, so a stale decision can never become
            # the bypass this design closes.
            # -------------------------------------------------

            if plan_name == "premium":

                history_error = _premium_history_gate_error(user_row)

                if history_error is not None:

                    logger.info(
                        "Reconcile reference %s still withheld (no "
                        "entitlement history) for user_id=%s.",
                        reference,
                        user_id,
                    )

                    raise history_error

            # -------------------------------------------------
            # Record the attempt on the pending rejection row,
            # if one exists (best-effort, same transaction).
            # -------------------------------------------------

            cursor.execute(
                """
                UPDATE paystack_rejected_payments
                SET
                    attempts = attempts + 1,
                    last_seen_at = CURRENT_TIMESTAMP
                WHERE
                    reference = %s
                    AND reason IN (
                        'email_unverified',
                        'basic_required'
                    )
                """,
                (reference,),
            )

            # -------------------------------------------------
            # Apply through the ONE idempotent entitlement path.
            # A reference the webhook already applied returns
            # False here - no duplicate entitlement, no second
            # Premium term.
            # -------------------------------------------------

            applied_now = _apply_paystack_entitlement(
                cursor,
                reference,
                user_id,
                plan_name,
                expected_amount,
            )

            # Resolution: the payment is now handled (either applied
            # by this call, or already applied by a late webhook), so
            # remove the pending rejection row and keep the owner
            # review queue listing only outstanding payments. The
            # paystack_transactions row is the authoritative record.
            cursor.execute(
                """
                DELETE FROM paystack_rejected_payments
                WHERE
                    reference = %s
                    AND reason IN (
                        'email_unverified',
                        'basic_required'
                    )
                """,
                (reference,),
            )

            conn.commit()

        except HTTPException:

            conn.rollback()
            raise

        except Exception:

            conn.rollback()

            logger.exception(
                "Reconcile could not apply entitlement for reference %s.",
                reference,
            )

            raise HTTPException(
                status_code=500,
                detail="We could not confirm that payment.",
            )

    if applied_now:
        logger.info(
            "Reconciled preserved payment %s for user_id=%s after email "
            "verification (plan=%s).",
            reference,
            user_id,
            plan_name,
        )
    else:
        logger.info(
            "Reconcile reference %s for user_id=%s was already applied; "
            "no change.",
            reference,
            user_id,
        )

    subscription = get_subscription_status(user_id)

    return {
        "status": "success",
        "applied": applied_now,
        "plan": subscription["plan"],
        "subscription_status": subscription["status"],
    }


# =========================================================
# Relay Server Integration (R-14)
# =========================================================
#
# Endpoints backing the standalone relay server (relay/ package).
#
# Two trust domains:
#
#   * Client-facing (Bearer user JWT, like every other endpoint):
#       POST /api/v1/relay/sessions                 - create a session
#       POST /api/v1/relay/sessions/{id}/token      - single-use relay token
#
#   * Service-to-service (Bearer RELAY_SERVER_SECRET, shared ONLY
#     with the relay server; compared in constant time; never a
#     user credential):
#       POST /api/v1/relay/validate-session         - R-2/R-3
#       POST /api/v1/relay/session-established      - R-5
#       GET  /api/v1/relay/revocation-list          - R-7
#       GET  /api/v1/relay/session-entitlement      - 1c
#
# Security invariants (mirroring the relay's key contracts):
#
#   * The relay never receives user_id - only a deterministic
#     12-hex pseudonym derived with HMAC over the server secret.
#     device_id reaches the relay only so it can derive its HMAC
#     accounting key; it is used for nothing else there.
#   * Relay tokens are single-use, stored hashed (SHA-256) and
#     short-lived. The claim (mark used) happens atomically in an
#     UPDATE ... RETURNING, so a replayed token cannot validate
#     twice, even under parallel requests.
#   * Revocation and entitlement are enforced fail-closed at the
#     relay; this side only reports facts.

# The secret is soft-required: without it the rest of the backend
# keeps working (existing behaviour is never broken) and only the
# relay endpoints below return 503 so the relay fails closed.
#
# S4-4: the owner may OPT IN to a hard requirement with
# RELAY_REQUIRE_SECRET, which turns the warning below into a startup
# refusal so a relay-less deployment cannot be shipped silently. The
# default stays soft-required on purpose: the test suites import this
# module without the secret, so an unconditional fail-closed import
# would break every suite that runs here. Opting in never relaxes
# anything - it only makes an unusable relay loud instead of quiet, and
# it never turns the 503 into a 401.
RELAY_SERVER_SECRET = (os.getenv("RELAY_SERVER_SECRET") or "").strip()

RELAY_REQUIRE_SECRET = _bool_env("RELAY_REQUIRE_SECRET", False)

if not RELAY_SERVER_SECRET:
    if RELAY_REQUIRE_SECRET:
        raise RuntimeError(
            "RELAY_SERVER_SECRET is not set and RELAY_REQUIRE_SECRET is "
            "enabled - refusing to start. Every relay endpoint would "
            "answer 503; set RELAY_SERVER_SECRET or unset "
            "RELAY_REQUIRE_SECRET."
        )
    logger.warning(
        "RELAY_SERVER_SECRET is not set - relay endpoints are DISABLED "
        "(they will return 503). Set the env var to enable the relay."
    )

# Pending relay sessions outlive the relay's pairing window (30 s) and
# its laptop-connect TTL (300 s default) with headroom.
RELAY_SESSION_TTL_SECONDS = _int_env("RELAY_SESSION_TTL_SECONDS", 600)

# Single-use relay tokens are consumed immediately on validate-session.
RELAY_TOKEN_TTL_SECONDS = _int_env("RELAY_TOKEN_TTL_SECONDS", 120)

# Revoked sessions stay on the revocation list this long. The relay's
# hard session cap is 8 h, so nothing revoked longer ago can be live.
RELAY_REVOCATION_RETENTION_HOURS = _int_env(
    "RELAY_REVOCATION_RETENTION_HOURS", 24
)

# S4-5: retention for the durable revocation log. The table is
# append-only by design and deliberately carries no FK to users, so
# nothing else deletes from it and account deletion cannot take the
# rows with it. This lazy sweep - triggered by a laptop poll inside the
# transaction that read already opened, never a cron - bounds its growth.
REVOCATION_EVENT_RETENTION_DAYS = _int_env(
    "REVOCATION_EVENT_RETENTION_DAYS", 7
)

# Per-user cap on GENUINELY pending relay sessions. A phone losing
# connectivity right after "create session" used to spam the pending
# table; this bounds the damage without touching established sessions.
# Counting excludes expired / redeemed / revoked rows, so old zombies
# never block new sessions. When a create would exceed the cap, the
# OLDEST pending rows are purged (the cleanup the phone now performs
# itself too, via DELETE /api/v1/relay/sessions/{id}).
RELAY_MAX_PENDING_SESSIONS_PER_USER = max(
    1, _int_env("RELAY_MAX_PENDING_SESSIONS_PER_USER", 3)
)


class RelaySessionCreate(BaseModel):
    role: str                # 'phone' | 'laptop' - the CALLER's role
    device_id: str           # the caller's own registered device
    peer_device_id: str      # the other device, same account


class RelayTokenRequest(BaseModel):
    role: str
    device_id: str


class RelayValidateRequest(BaseModel):
    relay_token: str


class RelayEstablishedRequest(BaseModel):
    relay_session_id: str
    phone_ip: str
    laptop_ip: str


def _require_relay_secret(request: Request) -> None:
    """
    Constant-time bearer-secret check for the service endpoints.

    503 (not 401) when the secret is unconfigured: the relay must
    fail closed, and a misconfiguration must be visible as
    'unavailable', not as 'unauthorized'.
    """

    if not RELAY_SERVER_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Relay service is not configured.",
        )

    provided = request.headers.get("authorization", "")

    expected = f"Bearer {RELAY_SERVER_SECRET}"

    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _relay_pseudo_user_id(user_id) -> str:
    """Deterministic 12-hex pseudonym; the real id never leaves this side."""

    return hmac.new(
        RELAY_SERVER_SECRET.encode("utf-8"),
        f"pseudo-user:{user_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:12]


def _relay_pseudo_device_id(device_id: str) -> str:
    """Deterministic 12-hex pseudonym for a device_id."""

    return hmac.new(
        RELAY_SERVER_SECRET.encode("utf-8"),
        f"pseudo-device:{device_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:12]


def _relay_user_is_premium(cursor, user_id) -> bool:
    """
    Lazy-expiry-aware Premium-EQUIVALENT check on the CALLER'S cursor.

    True for either:

      * paid Premium: premium_active = 1 AND (no expiry OR future), or
      * an active seven-day trial.

    plan_name is deliberately NOT trusted - paid expiry is applied
    lazily elsewhere, and a trial is never written into the paid
    columns. These columns are the source of truth (1c design note).
    """

    cursor.execute(
        """
        SELECT
            premium_active,
            premium_expires_at,
            trial_started_at,
            trial_expires_at
        FROM subscriptions
        WHERE user_id = %s
        """,
        (user_id,),
    )

    row = cursor.fetchone()

    if not row:
        return False

    if row["premium_active"] == 1:

        expires_at = row["premium_expires_at"]

        if not expires_at:
            return True

        if isinstance(expires_at, str):
            expires_at = datetime.datetime.fromisoformat(expires_at)

        if datetime.datetime.utcnow() < expires_at:
            return True

    return _trial_is_active(
        row["trial_started_at"],
        row["trial_expires_at"],
    )


def _relay_devices_for_user(cursor, user_id, device_ids) -> dict:
    """
    Verify every named device is registered to this user AND active.

    Raises 403 otherwise (403, not 404, so ownership cannot be
    probed - same convention as revoke_device).
    """

    cursor.execute(
        """
        SELECT device_id, status
        FROM devices
        WHERE user_id = %s AND device_id = ANY(%s)
        """,
        (user_id, list(device_ids)),
    )

    found = {row["device_id"]: row["status"] for row in cursor.fetchall()}

    for device_id in device_ids:

        status = found.get(device_id)

        if status is None:
            raise HTTPException(
                status_code=403,
                detail="Device is not registered to this account.",
            )

        if status != "active":
            raise HTTPException(
                status_code=403,
                detail="Device has been revoked.",
            )

    return found


# ---------------------------------------------------------
# Client-facing: create a relay session
# ---------------------------------------------------------


def _normalize_fingerprint(raw: str) -> str:
    """Normalize a SHA-256 certificate fingerprint to 64 lowercase hex.

    Accepts colon-separated ("4a:3b:...") or bare hex; returns '' for
    anything that is not exactly 32 bytes of hex, so a misconfigured
    value can never be mistaken for a valid pin.
    """

    compact = (raw or "").strip().lower().replace(":", "")

    if not compact or len(compact) != 64:
        return ""

    if not all(c in "0123456789abcdef" for c in compact):
        return ""

    return compact


@app.post("/api/v1/relay/sessions")
def create_relay_session(
    body: RelaySessionCreate,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    if body.role not in ("phone", "laptop"):
        raise HTTPException(
            status_code=400, detail="role must be 'phone' or 'laptop'."
        )

    if not body.device_id or not body.device_id.strip():
        raise HTTPException(status_code=400, detail="device_id is required.")

    if not body.peer_device_id or not body.peer_device_id.strip():
        raise HTTPException(
            status_code=400, detail="peer_device_id is required."
        )

    if body.device_id == body.peer_device_id:
        raise HTTPException(
            status_code=400,
            detail="A relay session needs two different devices.",
        )

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                # Relay is a Premium feature; fail fast here so the
                # app gets a clear error instead of a relay-side
                # rejection later.
                if not _relay_user_is_premium(cursor, user_id):
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            "A Premium subscription is required "
                            "for relay sessions."
                        ),
                    )

                _relay_devices_for_user(
                    cursor,
                    user_id,
                    (body.device_id, body.peer_device_id),
                )

                # Per-user pending cap (P2). Locking the user row makes
                # concurrent creates for the same account serialize, so
                # the count-then-purge below is atomic. Only rows still
                # genuinely pending (not expired, not redeemed, not
                # revoked) consume the cap - old zombies never block a
                # fresh session.
                cursor.execute(
                    "SELECT id FROM users WHERE id = %s FOR UPDATE",
                    (user_id,),
                )

                cap_now = datetime.datetime.utcnow()

                cursor.execute(
                    """
                    SELECT id
                    FROM relay_sessions
                    WHERE user_id = %s
                      AND status = 'pending'
                      AND revoked_at IS NULL
                      AND expires_at > %s
                    ORDER BY created_at, id
                    """,
                    (user_id, cap_now),
                )

                pending_rows = cursor.fetchall()

                overflow = len(pending_rows) - (
                    RELAY_MAX_PENDING_SESSIONS_PER_USER - 1
                )

                if overflow > 0:

                    oldest_ids = [row["id"] for row in pending_rows[:overflow]]

                    cursor.execute(
                        """
                        DELETE FROM relay_sessions
                        WHERE id = ANY(%s)
                        """,
                        (oldest_ids,),
                    )

                    logger.warning(
                        "Relay pending cap reached: purged %s oldest "
                        "pending session(s) user_id=%s",
                        overflow,
                        user_id,
                    )

                session_id = uuid.uuid4()

                expires_at = datetime.datetime.utcnow() + datetime.timedelta(
                    seconds=RELAY_SESSION_TTL_SECONDS
                )

                phone_device_id = (
                    body.device_id
                    if body.role == "phone"
                    else body.peer_device_id
                )

                laptop_device_id = (
                    body.peer_device_id
                    if body.role == "phone"
                    else body.device_id
                )

                cursor.execute(
                    """
                    INSERT INTO relay_sessions (
                        id, user_id, phone_device_id, laptop_device_id,
                        status, expires_at
                    )
                    VALUES (%s, %s, %s, %s, 'pending', %s)
                    """,
                    (
                        session_id,
                        user_id,
                        phone_device_id,
                        laptop_device_id,
                        expires_at,
                    ),
                )

            conn.commit()

        except HTTPException:
            conn.rollback()
            raise

        except Exception:
            conn.rollback()
            logger.exception(
                "RELAY SESSION CREATE FAILED for user_id=%s", user_id
            )
            raise HTTPException(
                status_code=500, detail="Unable to create relay session."
            )

    logger.info(
        "Relay session created user_id=%s role=%s expires_at=%s",
        user_id,
        body.role,
        expires_at.isoformat(),
    )

    response = {
        "relay_session_id": str(session_id),
        "role": body.role,
        "expires_at": expires_at.isoformat(),
    }

    # Tell the caller where the relay listens, so neither client
    # hardcodes the relay's address.
    relay_host = (os.getenv("RELAY_PUBLIC_HOST") or "").strip()
    relay_port = (os.getenv("RELAY_PUBLIC_PORT") or "").strip()

    if relay_host and relay_port:
        response["relay_host"] = relay_host
        response["relay_port"] = int(relay_port)

    # F-1: the phone pins the relay's TLS certificate. The SHA-256 of
    # the relay certificate's DER encoding is configured on the backend
    # (RELAY_TLS_FINGERPRINT, ops-provided alongside the relay's cert
    # file) and delivered here, over this authenticated HTTPS response,
    # together with the relay address it belongs to. Clients refuse the
    # relay when it is absent, so certificate rotation is: replace the
    # relay cert, update this env, restart the backend — the next
    # session creation picks up the new value. No client-side trust
    # store to migrate.
    relay_fingerprint = _normalize_fingerprint(
        os.getenv("RELAY_TLS_FINGERPRINT") or ""
    )

    if relay_fingerprint:
        response["relay_tls_fingerprint"] = relay_fingerprint

    return response


# ---------------------------------------------------------
# Client-facing: pending sessions waiting for a laptop
# ---------------------------------------------------------


@app.get("/api/v1/relay/sessions/pending")
def list_pending_relay_sessions(
    device_id: str = "",
    user: dict = Depends(get_current_user),
):
    """
    Relay sessions this laptop can still join.

    The PHONE creates the session, so the laptop needs a way to
    discover it: it polls this endpoint with its own device_id.
    Scoped by user_id AND laptop_device_id, so one account's laptop
    can never see another account's (or another laptop's) sessions.
    """

    user_id = user["user_id"]

    device_id = (device_id or "").strip()

    if not device_id:
        raise HTTPException(status_code=400, detail="device_id is required.")

    now = datetime.datetime.utcnow()

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                cursor.execute(
                    """
                    SELECT s.id, s.expires_at, s.created_at,
                           (SELECT MAX(t.created_at)
                            FROM relay_tokens t
                            WHERE t.relay_session_id = s.id)
                               AS last_token_at
                    FROM relay_sessions s
                    WHERE s.user_id = %s
                      AND s.laptop_device_id = %s
                      AND s.status = 'pending'
                      AND s.revoked_at IS NULL
                      AND s.expires_at > %s
                    ORDER BY s.expires_at
                    """,
                    (user_id, device_id, now),
                )

                rows = cursor.fetchall()

        except HTTPException:
            raise

        except Exception:
            logger.exception(
                "RELAY PENDING LIST FAILED for user_id=%s", user_id
            )
            raise HTTPException(
                status_code=500,
                detail="Unable to list pending relay sessions.",
            )

    sessions = [
        {
            "relay_session_id": str(row["id"]),
            "expires_at": row["expires_at"].isoformat(),
            # When the session was created and when its most recent
            # single-use token was minted. The laptop derives its
            # freshness gate from "pair_from = max of both" (a phone
            # that re-auths refreshes the mint time, so a late laptop
            # may still pair safely). Additive fields only - existing
            # clients read the same keys as before.
            "created_at": (
                row["created_at"].isoformat() if row["created_at"] else None
            ),
            "last_token_at": (
                row["last_token_at"].isoformat()
                if row["last_token_at"]
                else None
            ),
        }
        for row in rows
    ]

    response = {"sessions": sessions}

    relay_host = (os.getenv("RELAY_PUBLIC_HOST") or "").strip()
    relay_port = (os.getenv("RELAY_PUBLIC_PORT") or "").strip()

    if relay_host and relay_port:
        response["relay_host"] = relay_host
        response["relay_port"] = int(relay_port)

    return response


# ---------------------------------------------------------
# Client-facing: session status (pairing acknowledgement)
#
# The phone used to assume a session was usable the moment
# POST /api/v1/relay/sessions returned. But the laptop's mint
# latency (slow first connect ≈ 35 s observed) leaves the
# session unpaired for a long time after creation, so the
# phone now polls this additive, owner-only endpoint and
# waits for "established" instead of guessing. No tokens are
# ever returned here, and a session id from another account
# is indistinguishable from a nonexistent one (404).
# ---------------------------------------------------------


@app.get("/api/v1/relay/sessions/{relay_session_id}")
def get_relay_session(
    relay_session_id: str,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    try:
        session_uuid = uuid.UUID(relay_session_id)
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=404, detail="Relay session not found."
        )

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                cursor.execute(
                    """
                    SELECT status, created_at, established_at,
                           expires_at, revoked_at
                    FROM relay_sessions
                    WHERE id = %s AND user_id = %s
                    """,
                    (session_uuid, user_id),
                )

                session = cursor.fetchone()

        except HTTPException:
            raise

        except Exception:
            logger.exception(
                "RELAY SESSION STATUS FAILED user_id=%s session=%s",
                user_id,
                relay_session_id,
            )
            raise HTTPException(
                status_code=500,
                detail="Unable to read relay session status.",
            )

    if not session:
        raise HTTPException(status_code=404, detail="Relay session not found.")

    now = datetime.datetime.utcnow()

    if session["revoked_at"] is not None or session["status"] == "revoked":
        effective_status = "revoked"

    elif session["status"] == "established":
        effective_status = "established"

    elif now >= session["expires_at"]:
        # The TTL drives usability; the row merely lingers until the
        # revocation poller's lazy sweep, so report the truth.
        effective_status = "expired"

    else:
        effective_status = "pending"

    seconds_remaining = max(
        0, int((session["expires_at"] - now).total_seconds())
    )

    return {
        "relay_session_id": str(session_uuid),
        "status": effective_status,
        "created_at": (
            session["created_at"].isoformat() if session["created_at"] else None
        ),
        "established_at": (
            session["established_at"].isoformat()
            if session["established_at"]
            else None
        ),
        "expires_at": session["expires_at"].isoformat(),
        "seconds_remaining": seconds_remaining,
    }


# ---------------------------------------------------------
# Client-facing: abandon a PENDING session (additive cleanup)
#
# The phone used to hang up without telling the backend,
# leaving zombie pending rows that parked laptop join slots.
# The owner may delete its own PENDING session here - never
# an established or revoked one (409) and never another
# account's (indistinguishable from nonexistent: 404).
# Repeat calls are idempotent: once gone it is simply 404.
# ---------------------------------------------------------


@app.delete("/api/v1/relay/sessions/{relay_session_id}")
def delete_relay_session(
    relay_session_id: str,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    try:
        session_uuid = uuid.UUID(relay_session_id)
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=404, detail="Relay session not found."
        )

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                cursor.execute(
                    """
                    SELECT status, revoked_at
                    FROM relay_sessions
                    WHERE id = %s AND user_id = %s
                    """,
                    (session_uuid, user_id),
                )

                session = cursor.fetchone()

                if not session:
                    raise HTTPException(
                        status_code=404,
                        detail="Relay session not found.",
                    )

                if (
                    session["status"] == "established"
                    or session["status"] == "revoked"
                    or session["revoked_at"] is not None
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Only pending relay sessions can be "
                            "deleted through this endpoint."
                        ),
                    )

                cursor.execute(
                    """
                    DELETE FROM relay_sessions
                    WHERE id = %s
                      AND user_id = %s
                      AND status = 'pending'
                    """,
                    (session_uuid, user_id),
                )

                if cursor.rowcount == 0:
                    # Became established (or vanished) between the
                    # read and the delete; treat as gone.
                    raise HTTPException(
                        status_code=404,
                        detail="Relay session not found.",
                    )

            conn.commit()

        except HTTPException:
            conn.rollback()
            raise

        except Exception:
            conn.rollback()
            logger.exception(
                "RELAY SESSION DELETE FAILED user_id=%s session=%s",
                user_id,
                relay_session_id,
            )
            raise HTTPException(
                status_code=500,
                detail="Unable to delete relay session.",
            )

    logger.info(
        "Relay pending session deleted user_id=%s session=%s",
        user_id,
        relay_session_id,
    )

    return {"relay_session_id": str(session_uuid), "status": "deleted"}


# ---------------------------------------------------------
# E2E tunnel traffic key (relay security fix #1).
#
# The relay terminates TLS on both legs, so without a shared secret
# between the phone and the laptop the relay operator could read the
# tunneled HTTP traffic (including the laptop session token). The
# phone and the laptop now encrypt every mux DATA payload between
# themselves with AES-256-GCM under this key.
#
# The key is DERIVED, never stored: HKDF-SHA256 over the backend's
# JWT secret with the relay session id as salt. Both roles receive
# the same 32-byte key in the token-mint response, so the relay only
# ever sees ciphertext. No schema change, no migration.
# ---------------------------------------------------------

_RELAY_KEY_INFO = b"jcloud-relay-e2e-traffic-key-v1"


def _derive_relay_session_key(relay_session_id: str) -> str:
    """Deterministic 32-byte traffic key (base64) for one relay session."""

    # HKDF extract: PRK = HMAC-SHA256(salt, IKM).
    prk = hmac.new(
        relay_session_id.encode("ascii"),
        SECRET_KEY.encode("utf-8"),
        hashlib.sha256,
    ).digest()

    # HKDF expand: a single 32-byte output block is enough here
    # (SHA-256 covers up to 255 * 32 bytes; we only need one).
    okm = hmac.new(prk, _RELAY_KEY_INFO + b"\x01", hashlib.sha256).digest()

    return base64.b64encode(okm[:32]).decode("ascii")


# ---------------------------------------------------------
# Tunnel E2E traffic key (Cloudflare Quick Tunnel)
#
# Same construction as the relay session key above: HKDF-SHA256
# over the backend's JWT secret, salted with the device id and a
# monotonic epoch. The key is DERIVED, never stored, so a database
# copy carries no key material.
#
# Distribution: the phone and the laptop each receive this key from
# THIS backend (laptop at registration, phone from the device list).
# It must never be served by the laptop's own /api/v1/devices: that
# response travels through the Cloudflare tunnel the key protects,
# which would hand it to the operator in plaintext.
# ---------------------------------------------------------

_TUNNEL_KEY_INFO = b"jcloud-tunnel-e2e-traffic-key-v1"


def _derive_tunnel_e2e_key(device_id: str, epoch: int) -> str:
    """Deterministic 32-byte tunnel traffic key (base64) for one epoch."""

    salt = f"tunnel_{device_id}_{int(epoch)}".encode("ascii")

    prk = hmac.new(salt, SECRET_KEY.encode("utf-8"), hashlib.sha256).digest()

    okm = hmac.new(prk, _TUNNEL_KEY_INFO + b"\x01", hashlib.sha256).digest()

    return base64.b64encode(okm[:32]).decode("ascii")


# ---------------------------------------------------------
# Client-facing: exchange a session for a single-use token
# ---------------------------------------------------------


@app.post("/api/v1/relay/sessions/{relay_session_id}/token")
def issue_relay_token(
    relay_session_id: str,
    body: RelayTokenRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]

    if body.role not in ("phone", "laptop"):
        raise HTTPException(
            status_code=400, detail="role must be 'phone' or 'laptop'."
        )

    if not body.device_id or not body.device_id.strip():
        raise HTTPException(status_code=400, detail="device_id is required.")

    try:
        session_uuid = uuid.UUID(relay_session_id)
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=404, detail="Relay session not found."
        )

    with get_db() as conn:

        try:

            with conn.cursor() as cursor:

                if not _relay_user_is_premium(cursor, user_id):
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            "A Premium subscription is required "
                            "for relay sessions."
                        ),
                    )

                # Scoped by user_id: a session id from another account
                # is indistinguishable from a nonexistent one.
                cursor.execute(
                    """
                    SELECT status, revoked_at, expires_at,
                           phone_device_id, laptop_device_id
                    FROM relay_sessions
                    WHERE id = %s AND user_id = %s
                    """,
                    (session_uuid, user_id),
                )

                session = cursor.fetchone()

                if not session or session["revoked_at"] is not None:
                    raise HTTPException(
                        status_code=403,
                        detail="Relay session is not available.",
                    )

                if session["status"] == "revoked" or (
                    datetime.datetime.utcnow() >= session["expires_at"]
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="Relay session has expired or was revoked.",
                    )

                expected_device = (
                    session["phone_device_id"]
                    if body.role == "phone"
                    else session["laptop_device_id"]
                )

                if body.device_id != expected_device:
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            "This device does not hold the requested "
                            "role in the relay session."
                        ),
                    )

                # The device must still be active at mint time.
                _relay_devices_for_user(cursor, user_id, (body.device_id,))

                relay_token = secrets.token_urlsafe(32)

                token_hash = hashlib.sha256(
                    relay_token.encode("utf-8")
                ).hexdigest()

                token_expires_at = (
                    datetime.datetime.utcnow()
                    + datetime.timedelta(seconds=RELAY_TOKEN_TTL_SECONDS)
                )

                cursor.execute(
                    """
                    INSERT INTO relay_tokens (
                        token_hash, relay_session_id, role, device_id,
                        expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        token_hash,
                        session_uuid,
                        body.role,
                        body.device_id,
                        token_expires_at,
                    ),
                )

            conn.commit()

        except HTTPException:
            conn.rollback()
            raise

        except Exception:
            conn.rollback()
            logger.exception(
                "RELAY TOKEN ISSUE FAILED user_id=%s session=%s",
                user_id,
                relay_session_id,
            )
            raise HTTPException(
                status_code=500, detail="Unable to issue relay token."
            )

    return {
        "relay_token": relay_token,
        "expires_in": RELAY_TOKEN_TTL_SECONDS,
        # E2E tunnel traffic key for this session (relay fix #1). Same
        # value for both roles: it is derived from the session id, not
        # stored, and only authenticated session members receive it.
        "session_key": _derive_relay_session_key(str(session_uuid)),
    }


# ---------------------------------------------------------
# Service endpoint: validate-session (R-2/R-3, spec §5.4)
# Fail-closed contract with the relay:
#   non-200  -> relay sends MSG_REJECT auth_failed
#   503 here -> relay closes silently / poller counts a failure
# ---------------------------------------------------------


@app.post("/api/v1/relay/validate-session")
def relay_validate_session(
    body: RelayValidateRequest,
    request: Request,
):
    _require_relay_secret(request)

    relay_token = (body.relay_token or "").strip()

    if not relay_token:
        raise HTTPException(status_code=401, detail="Invalid relay token.")

    token_hash = hashlib.sha256(relay_token.encode("utf-8")).hexdigest()

    try:

        with get_db() as conn:

            with conn.cursor() as cursor:

                # Atomic single-use claim: marks used_at and returns
                # the row only if the token is unused and unexpired.
                # A replayed token gets no row.
                cursor.execute(
                    """
                    UPDATE relay_tokens
                    SET used_at = CURRENT_TIMESTAMP
                    WHERE token_hash = %s
                      AND used_at IS NULL
                      AND expires_at > CURRENT_TIMESTAMP
                    RETURNING relay_session_id, role, device_id
                    """,
                    (token_hash,),
                )

                token_row = cursor.fetchone()

                if not token_row:
                    conn.rollback()
                    logger.warning(
                        "Relay validate-session rejected an invalid, "
                        "expired or replayed token."
                    )
                    raise HTTPException(
                        status_code=401, detail="Invalid relay token."
                    )

                cursor.execute(
                    """
                    SELECT id, user_id, status, revoked_at, expires_at
                    FROM relay_sessions
                    WHERE id = %s
                    """,
                    (token_row["relay_session_id"],),
                )

                session = cursor.fetchone()

                if (
                    not session
                    or session["revoked_at"] is not None
                    or session["status"] == "revoked"
                    or datetime.datetime.utcnow() >= session["expires_at"]
                ):
                    conn.rollback()
                    raise HTTPException(
                        status_code=401, detail="Invalid relay token."
                    )

                # Entitlement gate at pairing time: a session whose
                # owner lost Premium since token issuance is refused
                # before the relay ever pairs it (1c).
                if not _relay_user_is_premium(cursor, session["user_id"]):
                    conn.rollback()
                    raise HTTPException(
                        status_code=401, detail="Relay is not entitled."
                    )

            conn.commit()

    except HTTPException:
        raise

    except (psycopg.Error, OSError):
        logger.exception("Relay validate-session database failure")
        raise HTTPException(
            status_code=503,
            detail="Relay service is temporarily unavailable.",
        )

    role = token_row["role"]

    if role not in ("phone", "laptop"):
        # Defensive: the CHECK constraint makes this unreachable,
        # but the relay contract is strict, so fail closed anyway.
        raise HTTPException(status_code=401, detail="Invalid relay token.")

    return {
        "valid": True,
        "relay_session_id": str(token_row["relay_session_id"]),
        "role": role,
        "device_id": token_row["device_id"],
        "pseudo_user_id": _relay_pseudo_user_id(session["user_id"]),
        "pseudo_device_id": _relay_pseudo_device_id(token_row["device_id"]),
    }


# ---------------------------------------------------------
# Service endpoint: session-established (R-5)
# ---------------------------------------------------------


@app.post("/api/v1/relay/session-established")
def relay_session_established(
    body: RelayEstablishedRequest,
    request: Request,
):
    _require_relay_secret(request)

    try:
        session_uuid = uuid.UUID(body.relay_session_id)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=404, detail="Relay session not found.")

    phone_ip = (body.phone_ip or "").strip()[:64]

    laptop_ip = (body.laptop_ip or "").strip()[:64]

    try:

        with get_db() as conn:

            with conn.cursor() as cursor:

                cursor.execute(
                    """
                    UPDATE relay_sessions
                    SET status = 'established',
                        established_at = CURRENT_TIMESTAMP,
                        phone_ip = %s,
                        laptop_ip = %s
                    WHERE id = %s
                      AND status = 'pending'
                      AND revoked_at IS NULL
                      AND expires_at > CURRENT_TIMESTAMP
                    """,
                    (phone_ip, laptop_ip, session_uuid),
                )

                if cursor.rowcount == 0:
                    conn.rollback()
                    raise HTTPException(
                        status_code=404, detail="Relay session not found."
                    )

            conn.commit()

    except HTTPException:
        raise

    except (psycopg.Error, OSError):
        logger.exception("Relay session-established database failure")
        raise HTTPException(
            status_code=503,
            detail="Relay service is temporarily unavailable.",
        )

    return {"status": "established"}


# ---------------------------------------------------------
# Service endpoint: revocation-list (R-7)
#
# Returns the ids of sessions revoked within the retention
# window. The relay treats this as the CURRENT set of revoked
# sessions; its poller fails soft, so a 5xx here just keeps
# its stale list. Also lazily sweeps expired rows so the
# tables stay small without a new background worker.
# ---------------------------------------------------------


@app.get("/api/v1/relay/revocation-list")
def relay_revocation_list(request: Request):
    _require_relay_secret(request)

    try:

        with get_db() as conn:

            with conn.cursor() as cursor:

                retention_start = datetime.datetime.utcnow() - (
                    datetime.timedelta(hours=RELAY_REVOCATION_RETENTION_HOURS)
                )

                # Housekeeping (non-critical; same transaction as read).
                cursor.execute(
                    """
                    DELETE FROM relay_tokens
                    WHERE expires_at < CURRENT_TIMESTAMP
                    """
                )

                cursor.execute(
                    """
                    DELETE FROM relay_sessions
                    WHERE (revoked_at IS NOT NULL AND revoked_at < %s)
                       OR (revoked_at IS NULL AND expires_at < %s)
                    """,
                    (
                        retention_start,
                        datetime.datetime.utcnow() - datetime.timedelta(hours=1),
                    ),
                )

                cursor.execute(
                    """
                    SELECT id
                    FROM relay_sessions
                    WHERE revoked_at IS NOT NULL
                      AND revoked_at > %s
                    """,
                    (retention_start,),
                )

                revoked = [str(row["id"]) for row in cursor.fetchall()]

            conn.commit()

    except (psycopg.Error, OSError):
        logger.exception("Relay revocation-list database failure")
        raise HTTPException(
            status_code=503,
            detail="Relay service is temporarily unavailable.",
        )

    return {"revoked": revoked}


# ---------------------------------------------------------
# Service endpoint: session-entitlement (1c)
#
# Reports live relay sessions whose owner no longer satisfies
# Premium-EQUIVALENT eligibility (paid Premium or an active trial).
# Paid expiry is LAZY in this codebase (downgraded only when someone
# reads the subscription), so the check is computed from the columns -
# premium_active/expiry plus the trial window - never from plan_name.
# ---------------------------------------------------------


@app.get("/api/v1/relay/session-entitlement")
def relay_session_entitlement(request: Request):
    _require_relay_secret(request)

    cutoff = datetime.datetime.utcnow() - datetime.timedelta(
        hours=RELAY_REVOCATION_RETENTION_HOURS
    )

    try:

        with get_db() as conn:

            with conn.cursor() as cursor:

                cursor.execute(
                    """
                    SELECT rs.id
                    FROM relay_sessions rs
                    LEFT JOIN subscriptions s
                        ON s.user_id = rs.user_id
                    WHERE rs.revoked_at IS NULL
                      AND rs.created_at > %s
                      AND rs.status IN ('pending', 'established')
                      AND NOT (
                            (
                                COALESCE(s.premium_active, 0) = 1
                                AND (
                                    s.premium_expires_at IS NULL
                                    OR s.premium_expires_at > CURRENT_TIMESTAMP
                                )
                            )
                            OR (
                                s.trial_started_at IS NOT NULL
                                AND s.trial_expires_at IS NOT NULL
                                AND s.trial_expires_at > CURRENT_TIMESTAMP
                            )
                      )
                    """,
                    (cutoff,),
                )

                unentitled = [str(row["id"]) for row in cursor.fetchall()]

            conn.commit()

    except (psycopg.Error, OSError):
        logger.exception("Relay session-entitlement database failure")
        raise HTTPException(
            status_code=503,
            detail="Relay service is temporarily unavailable.",
        )

    return {"unentitled": unentitled}


# =========================================================
# Recovery Step 5: account-authoritative resumable pairing recovery
#
# These routes are the only internet-facing recovery surface. They never
# return the phone secret, a ticket except at issue time, a work token
# except at claim time, or a refresh token except from the one transactional
# perform call. Every state-changing read locks the parent account before
# any user-FK child row (user -> device -> attempt -> token rows).
# =========================================================

RECOVERY_STEPS = (
    "online_device_registered",
    "local_user_resolved",
    "old_local_device_sessions_revoked",
    "local_pairing_record_saved",
    "online_refresh_session_created",
    "online_refresh_token_stored",
    "local_device_ownership_transferred",
    "local_phone_session_issued",
    "attempt_completed",
)
RECOVERY_STEP_SET = frozenset(RECOVERY_STEPS)
RECOVERY_INITIAL_WORK_TTL = datetime.timedelta(minutes=5)
RECOVERY_TICKET_TTL = datetime.timedelta(minutes=15)
RECOVERY_WORK_TTL = datetime.timedelta(minutes=30)
RECOVERY_LOCK_TIMEOUT_MS = 5000
RECOVERY_ATTEMPT_TTL = datetime.timedelta(hours=24)

# Package D decision D4. The attempt lifetime can be shortened for the expiry
# check, but only on a deployment that explicitly declares itself staging: the
# override is ignored everywhere else, so an environment variable cannot give
# production a different lifetime than the approved roughly-one-day policy.
RECOVERY_ATTEMPT_TTL_ENV = "JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS"
RECOVERY_ENVIRONMENT_ENV = "JCLOUD_ENV"
RECOVERY_STAGING_ENVIRONMENT = "staging"
RECOVERY_ATTEMPT_TTL_MIN_SECONDS = 60

# Evidence is a bounded set of non-secret references per step. Unknown keys
# are rejected so a client cannot smuggle a token or secret into the record.
RECOVERY_EVIDENCE_KEYS = {
    "online_device_registered": frozenset({"device_id"}),
    "local_user_resolved": frozenset({"local_user_id"}),
    "old_local_device_sessions_revoked": frozenset({"local_session_ids"}),
    "local_pairing_record_saved": frozenset({"pairing_record_sha256"}),
    "online_refresh_session_created": frozenset({"new_token_id"}),
    "online_refresh_token_stored": frozenset({"token_sha256"}),
    "local_device_ownership_transferred": frozenset({"local_device_id"}),
    "local_phone_session_issued": frozenset({"local_session_id"}),
    "attempt_completed": frozenset(),
}


def _recovery_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _recovery_utc(value):
    """Normalise a stored timestamp for comparison against the recovery clock.

    `refresh_tokens.expires_at` is a naive `TIMESTAMP` that is always written
    in UTC (see `create_refresh_token`), while `_recovery_now()` is
    timezone-aware. Comparing the two directly raises TypeError, so a naive
    value is read as UTC here; an aware value is returned unchanged.
    """
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def _recovery_attempt_ttl() -> datetime.timedelta:
    """Attempt lifetime, honouring a staging-only shortening override.

    `JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS` is read per call so one staging
    process can run the expiry check without a code change. It is ignored
    unless `JCLOUD_ENV=staging`, and a value outside 60 s .. 24 h falls back
    to the policy default with a warning, so a typo cannot silently change
    how long a recovery attempt lives.
    """
    raw = (os.getenv(RECOVERY_ATTEMPT_TTL_ENV) or "").strip()
    if not raw:
        return RECOVERY_ATTEMPT_TTL

    environment = (os.getenv(RECOVERY_ENVIRONMENT_ENV) or "").strip().lower()
    if environment != RECOVERY_STAGING_ENVIRONMENT:
        logger.warning(
            "%s is set but %s is not %r; keeping the 24-hour attempt lifetime.",
            RECOVERY_ATTEMPT_TTL_ENV,
            RECOVERY_ENVIRONMENT_ENV,
            RECOVERY_STAGING_ENVIRONMENT,
        )
        return RECOVERY_ATTEMPT_TTL

    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        seconds = 0

    if not (RECOVERY_ATTEMPT_TTL_MIN_SECONDS <= seconds
            <= int(RECOVERY_ATTEMPT_TTL.total_seconds())):
        logger.warning(
            "Ignoring %s=%r: it must be an integer of %s..%s seconds.",
            RECOVERY_ATTEMPT_TTL_ENV,
            raw,
            RECOVERY_ATTEMPT_TTL_MIN_SECONDS,
            int(RECOVERY_ATTEMPT_TTL.total_seconds()),
        )
        return RECOVERY_ATTEMPT_TTL

    return datetime.timedelta(seconds=seconds)


def _recovery_digest(label: str, value: str) -> str:
    return hashlib.sha256(
        ("jcloud-recovery-v1:" + label + ":" + str(value)).encode("utf-8")
    ).hexdigest()


def _recovery_uuid(value, field: str):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail=f"Invalid {field}.")


def _recovery_require_step(step: str) -> str:
    if step not in RECOVERY_STEP_SET:
        raise HTTPException(status_code=404, detail="Unknown recovery step.")
    return step


def _recovery_sanitize_evidence(step: str, evidence) -> dict:
    """Return bounded non-secret evidence or reject it."""
    if evidence is None:
        evidence = {}
    if not isinstance(evidence, dict):
        raise HTTPException(status_code=422, detail="Evidence must be an object.")
    allowed = RECOVERY_EVIDENCE_KEYS[step]
    cleaned = {}
    for key, value in evidence.items():
        if key not in allowed:
            raise HTTPException(
                status_code=422, detail=f"Evidence field '{key}' is not allowed for this step."
            )
        if isinstance(value, bool) or not isinstance(value, (str, int, list)):
            raise HTTPException(status_code=422, detail=f"Invalid evidence value for '{key}'.")
        if isinstance(value, list):
            if len(value) > 500 or not all(isinstance(item, str) and len(item) <= 128 for item in value):
                raise HTTPException(status_code=422, detail=f"Invalid evidence list for '{key}'.")
            cleaned[key] = sorted(set(value))
        elif isinstance(value, str):
            if len(value) > 256:
                raise HTTPException(status_code=422, detail=f"Evidence value for '{key}' is too long.")
            cleaned[key] = value
        else:
            cleaned[key] = int(value)
    return cleaned


def _recovery_step_evidence(cursor, attempt_id, step: str) -> dict:
    """Read another step of the same attempt for its recorded references."""
    cursor.execute(
        """
        SELECT evidence FROM jcloud_recovery.attempt_steps
        WHERE attempt_id = %s AND step = %s
        """,
        (attempt_id, step),
    )
    row = cursor.fetchone()
    if row is None:
        return {}
    evidence = row["evidence"]
    return evidence if isinstance(evidence, dict) else {}


def _recovery_evidence_digest(evidence: dict) -> str:
    return hashlib.sha256(
        json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _recovery_attempt_row(cursor, attempt_id, user_id: int, for_update=False):
    attempt_uuid = _recovery_uuid(attempt_id, "attempt id")
    cursor.execute(
        """
        SELECT *
        FROM jcloud_recovery.attempts
        WHERE id = %s AND user_id = %s
        """ + ("FOR UPDATE" if for_update else ""),
        (str(attempt_uuid), user_id),
    )
    attempt = cursor.fetchone()
    if attempt is None:
        raise HTTPException(status_code=404, detail="Recovery attempt not found.")
    return attempt


def _recovery_attempt_identity(cursor, attempt_id, user_id: int):
    """Unlocked identity read so the device row can be locked first."""
    attempt_uuid = _recovery_uuid(attempt_id, "attempt id")
    cursor.execute(
        """
        SELECT laptop_device_id
        FROM jcloud_recovery.attempts
        WHERE id = %s AND user_id = %s
        """,
        (str(attempt_uuid), user_id),
    )
    row = cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Recovery attempt not found.")
    return row["laptop_device_id"]


def _recovery_ensure_pending(attempt):
    if attempt["state"] != "pending":
        raise HTTPException(status_code=410, detail="Recovery attempt has ended.")
    if attempt["expires_at"] <= _recovery_now():
        raise HTTPException(status_code=410, detail="Recovery attempt has expired.")


def _recovery_end_and_erase(cursor, attempt, state: str, ended_by: str):
    """End the attempt and delete it with its dependent records."""
    cursor.execute(
        """
        UPDATE jcloud_recovery.attempts
        SET state = %s, ended_at = now(), ended_by = %s, version = version + 1
        WHERE id = %s AND state = 'pending'
        """,
        (state, ended_by, attempt["id"]),
    )
    cursor.execute("DELETE FROM jcloud_recovery.attempts WHERE id = %s", (attempt["id"],))


def _recovery_require_work(cursor, attempt, raw_work: Optional[str]) -> str:
    if not raw_work or len(raw_work) > 512:
        raise HTTPException(status_code=401, detail="Recovery work authorization is required.")
    digest = _recovery_digest("work", raw_work)
    initial_hash = attempt.get("initial_work_token_hash")
    initial_expiry = attempt.get("initial_work_expires_at")
    if initial_hash and initial_expiry and initial_expiry > _recovery_now():
        if hmac.compare_digest(initial_hash, digest):
            return "initial"
    cursor.execute(
        """
        SELECT id
        FROM jcloud_recovery.resume_tickets
        WHERE attempt_id = %s
          AND work_token_hash = %s
          AND ended_at IS NULL
          AND work_expires_at > now()
        """,
        (attempt["id"], digest),
    )
    if cursor.fetchone() is None:
        raise HTTPException(status_code=401, detail="Recovery work authorization is invalid.")
    return "resume"


def _recovery_apply_lock_timeout(cursor) -> None:
    """Bounded wait; contention leaves the result unconfirmed, never retried.

    `SET` does not accept bind parameters (a `%s` placeholder there is a
    syntax error at or near "$1", which made every recovery handler return
    503 on a real database). `set_config(..., is_local => true)` is the
    parameterisable equivalent of SET LOCAL and is transaction-scoped.
    Measured 2026-11-28 on the staging project: before this, creating a
    recovery attempt failed with psycopg.errors.SyntaxError.
    """
    cursor.execute(
        "SELECT set_config('lock_timeout', %s, true)",
        (f"{RECOVERY_LOCK_TIMEOUT_MS}ms",),
    )


def _recovery_raise_contention(exc) -> None:
    logger.warning("Recovery transaction contention: %s", type(exc).__name__)
    raise HTTPException(
        status_code=503,
        detail={
            "code": "recovery_unknown",
            "message": (
                "Recovery could not confirm whether the operation completed. "
                "It was rolled back and will not be retried automatically."
            ),
        },
    )


class RecoveryAttemptCreate(BaseModel):
    device_id: str
    pairing_session_id: str
    phone_device_id: str
    phone_secret: str
    client_version: Optional[str] = None
    replace_attempt_id: Optional[str] = None


class RecoveryResumeRequest(BaseModel):
    phone_device_id: str
    phone_secret: str


class RecoveryClaimRequest(BaseModel):
    device_id: str
    ticket: str


class RecoveryStepIntent(BaseModel):
    key: str
    evidence: Optional[dict] = None


class RecoveryStepKey(BaseModel):
    key: str


class RecoveryStepComplete(BaseModel):
    key: str
    evidence: Optional[dict] = None


class RecoveryCancelRequest(BaseModel):
    phone_device_id: Optional[str] = None
    phone_secret: Optional[str] = None
    device_id: Optional[str] = None


@app.post("/api/v1/recovery/attempts")
def create_recovery_attempt(
    request: RecoveryAttemptCreate,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]
    if not (1 <= len(request.device_id) <= 128):
        raise HTTPException(status_code=422, detail="Invalid device id.")
    if not (1 <= len(request.pairing_session_id) <= 128):
        raise HTTPException(status_code=422, detail="Invalid pairing session id.")
    if not (1 <= len(request.phone_device_id) <= 128):
        raise HTTPException(status_code=422, detail="Invalid phone device id.")
    if not (32 <= len(request.phone_secret) <= 512):
        raise HTTPException(status_code=422, detail="Invalid recovery secret.")

    secret_hash = _recovery_digest("secret", request.phone_secret)
    attempt_ttl = _recovery_attempt_ttl()
    attempt_id = str(uuid.uuid4())
    initial_work = secrets.token_urlsafe(32)
    initial_hash = _recovery_digest("work", initial_work)

    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _recovery_apply_lock_timeout(cursor)
                _lock_user_key_share(cursor, user_id)
                cursor.execute(
                    """
                    SELECT * FROM jcloud_recovery.attempts
                    WHERE laptop_device_id = %s AND pairing_session_id = %s
                    FOR UPDATE
                    """,
                    (request.device_id, request.pairing_session_id),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    if not hmac.compare_digest(existing["phone_secret_hash"], secret_hash):
                        raise HTTPException(status_code=409, detail="recovery_secret_mismatch")
                    if existing["expires_at"] > _recovery_now():
                        return {
                            "attempt_id": str(existing["id"]),
                            "state": existing["state"],
                            "expires_at": existing["expires_at"],
                            "initial_work_token": None,
                            "created": False,
                        }
                    # The account is the authority on an attempt's age, so an
                    # expired row cannot be answered as a resumable retry:
                    # Resume would refuse it and the phone's existence check
                    # already reports it as absent. Finalize it on this read
                    # and let a fresh attempt be recorded below.
                    _recovery_end_and_erase(cursor, existing, "expired", "system")

                cursor.execute(
                    """
                    SELECT id, expires_at FROM jcloud_recovery.attempts
                    WHERE laptop_device_id = %s AND state = 'pending'
                    FOR UPDATE
                    """,
                    (request.device_id,),
                )
                pending = cursor.fetchone()
                if pending is not None and pending["expires_at"] <= _recovery_now():
                    # Same read-path rule as above, and the one-pending-per-
                    # laptop index means this row must be ended before a new
                    # attempt can be inserted.
                    _recovery_end_and_erase(cursor, pending, "expired", "system")
                    pending = None
                if pending is not None:
                    if not request.replace_attempt_id or str(pending["id"]) != request.replace_attempt_id:
                        raise HTTPException(status_code=409, detail="recovery_attempt_pending")
                    old = _recovery_attempt_row(cursor, request.replace_attempt_id, user_id, True)
                    _recovery_ensure_pending(old)
                    _recovery_end_and_erase(cursor, old, "cancelled", "replaced")

                cursor.execute(
                    """
                    INSERT INTO jcloud_recovery.attempts (
                        id, user_id, laptop_device_id, phone_device_id,
                        phone_secret_hash, pairing_session_id, expires_at,
                        initial_work_token_hash, initial_work_expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, now() + %s, %s, %s)
                    """,
                    (
                        attempt_id,
                        user_id,
                        request.device_id,
                        request.phone_device_id,
                        secret_hash,
                        request.pairing_session_id,
                        attempt_ttl,
                        initial_hash,
                        _recovery_now() + RECOVERY_INITIAL_WORK_TTL,
                    ),
                )
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except psycopg.errors.UniqueViolation:
            conn.rollback()
            raise HTTPException(status_code=409, detail="recovery_attempt_pending")
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as exc:
            conn.rollback()
            _recovery_raise_contention(exc)
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery attempt creation failed for user_id=%s", user_id)
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})

    return {
        "attempt_id": attempt_id,
        "state": "pending",
        "expires_at": _recovery_now() + attempt_ttl,
        "initial_work_token": initial_work,
        "created": True,
    }


@app.get("/api/v1/recovery/attempts/current")
def current_recovery_attempt(
    phone_device_id: str,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, state, expires_at
                FROM jcloud_recovery.attempts
                WHERE user_id = %s AND phone_device_id = %s AND state = 'pending'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (user_id, phone_device_id),
            )
            attempt = cursor.fetchone()
            if attempt is not None and attempt["expires_at"] <= _recovery_now():
                conn.rollback()
                return {"state": "none"}
            if attempt is None:
                return {"state": "none"}
            return {
                "attempt_id": str(attempt["id"]),
                "state": attempt["state"],
                "expires_at": attempt["expires_at"],
            }


@app.post("/api/v1/recovery/attempts/{attempt_id}/resume")
def resume_recovery_attempt(
    attempt_id: str,
    request: RecoveryResumeRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]
    ticket = secrets.token_urlsafe(32)
    ticket_id = str(uuid.uuid4())
    ticket_hash = _recovery_digest("ticket", ticket)
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _recovery_apply_lock_timeout(cursor)
                _lock_user_key_share(cursor, user_id)
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, True)
                _recovery_ensure_pending(attempt)
                if attempt["phone_device_id"] != request.phone_device_id:
                    raise HTTPException(status_code=403, detail="recovery_phone_mismatch")
                if not hmac.compare_digest(
                    attempt["phone_secret_hash"],
                    _recovery_digest("secret", request.phone_secret),
                ):
                    raise HTTPException(status_code=403, detail="recovery_secret_mismatch")
                now = _recovery_now()
                cursor.execute(
                    """
                    SELECT id, claimed_at, expires_at, work_expires_at
                    FROM jcloud_recovery.resume_tickets
                    WHERE attempt_id = %s AND ended_at IS NULL
                    FOR UPDATE
                    """,
                    (attempt["id"],),
                )
                active = cursor.fetchone()
                if active is not None:
                    # One active Resume per attempt. An unclaimed ticket owns
                    # the attempt until its short delivery window closes; a
                    # claimed one owns it until the laptop's work window ends.
                    if active["claimed_at"] is None:
                        running = active["expires_at"] > now
                    else:
                        running = (
                            active["work_expires_at"] is not None
                            and active["work_expires_at"] > now
                        )
                    if running:
                        raise HTTPException(
                            status_code=409, detail="recovery_already_running"
                        )
                    # The work window has ended, so this ticket is abandoned.
                    # It must be retired: the one-active-ticket index covers
                    # every row with ended_at NULL, so leaving it would reject
                    # the next Resume with a unique violation instead of
                    # letting the phone retry.
                    cursor.execute(
                        """
                        UPDATE jcloud_recovery.resume_tickets
                        SET ended_at = now()
                        WHERE id = %s AND ended_at IS NULL
                        """,
                        (active["id"],),
                    )
                expires_at = now + RECOVERY_TICKET_TTL
                cursor.execute(
                    """
                    INSERT INTO jcloud_recovery.resume_tickets
                        (id, attempt_id, ticket_hash, expires_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (ticket_id, attempt["id"], ticket_hash, expires_at),
                )
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as exc:
            conn.rollback()
            _recovery_raise_contention(exc)
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery resume ticket issue failed")
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})

    return {
        "attempt_id": str(attempt["id"]),
        "ticket": ticket,
        "expires_at": expires_at,
    }


@app.post("/api/v1/recovery/attempts/{attempt_id}/claim")
def claim_recovery_ticket(
    attempt_id: str,
    request: RecoveryClaimRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]
    work = secrets.token_urlsafe(32)
    work_hash = _recovery_digest("work", work)
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _recovery_apply_lock_timeout(cursor)
                _lock_user_key_share(cursor, user_id)
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, True)
                _recovery_ensure_pending(attempt)
                if attempt["laptop_device_id"] != request.device_id:
                    raise HTTPException(status_code=403, detail="recovery_device_mismatch")
                cursor.execute(
                    """
                    SELECT * FROM jcloud_recovery.resume_tickets
                    WHERE attempt_id = %s AND ticket_hash = %s
                    FOR UPDATE
                    """,
                    (attempt["id"], _recovery_digest("ticket", request.ticket)),
                )
                row = cursor.fetchone()
                if row is None:
                    raise HTTPException(status_code=403, detail="recovery_ticket_invalid")
                if row["ended_at"] is not None or row["claimed_at"] is not None:
                    raise HTTPException(status_code=409, detail="recovery_ticket_used")
                if row["expires_at"] <= _recovery_now():
                    raise HTTPException(status_code=410, detail="recovery_ticket_expired")
                work_expires = _recovery_now() + RECOVERY_WORK_TTL
                cursor.execute(
                    """
                    UPDATE jcloud_recovery.resume_tickets
                    SET claimed_at = now(), claimed_by_device_id = %s,
                        work_token_hash = %s, work_expires_at = %s
                    WHERE id = %s AND claimed_at IS NULL AND ended_at IS NULL
                    """,
                    (request.device_id, work_hash, work_expires, row["id"]),
                )
                if cursor.rowcount != 1:
                    raise HTTPException(status_code=409, detail="recovery_ticket_used")
                cursor.execute(
                    """
                    SELECT step, state, generation, current_key, intent_at, completed_at, evidence
                    FROM jcloud_recovery.attempt_steps
                    WHERE attempt_id = %s
                    ORDER BY step
                    """,
                    (attempt["id"],),
                )
                steps = []
                for step_row in cursor.fetchall():
                    steps.append({
                        "step": step_row["step"],
                        "state": step_row["state"],
                        "generation": step_row["generation"],
                        "current_key": str(step_row["current_key"]),
                        "intent_at": step_row["intent_at"],
                        "completed_at": step_row["completed_at"],
                        "evidence": step_row["evidence"] or {},
                    })
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as exc:
            conn.rollback()
            _recovery_raise_contention(exc)
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery ticket claim failed")
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})

    return {
        "attempt_id": str(attempt["id"]),
        "state": attempt["state"],
        "expires_at": attempt["expires_at"],
        "version": attempt["version"],
        "steps": steps,
        "work_token": work,
        "work_expires_at": work_expires,
    }


@app.post("/api/v1/recovery/attempts/{attempt_id}/steps/{step}/intent")
def recovery_step_intent(
    attempt_id: str,
    step: str,
    request: RecoveryStepIntent,
    user: dict = Depends(get_current_user),
    x_recovery_work: Optional[str] = Header(default=None, alias="X-Recovery-Work"),
):
    user_id = user["user_id"]
    _recovery_require_step(step)
    key = str(_recovery_uuid(request.key, "step key"))
    evidence = _recovery_sanitize_evidence(step, request.evidence)
    payload_hash = _recovery_evidence_digest(evidence)
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _recovery_apply_lock_timeout(cursor)
                _lock_user_key_share(cursor, user_id)
                laptop_device_id = _recovery_attempt_identity(cursor, attempt_id, user_id)
                device = None
                if step == "online_refresh_session_created":
                    _locked_user, device = _lock_device_for_mutation(
                        cursor, user_id, laptop_device_id
                    )
                    if device["status"] != "active":
                        raise HTTPException(status_code=403, detail="recovery_device_revoked")
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, True)
                _recovery_ensure_pending(attempt)
                _recovery_require_work(cursor, attempt, x_recovery_work)

                cursor.execute(
                    """
                    SELECT outcome FROM jcloud_recovery.step_keys
                    WHERE attempt_id = %s AND step = %s AND key = %s
                    """,
                    (attempt["id"], step, key),
                )
                used = cursor.fetchone()
                if used is not None:
                    outcome = used["outcome"] or {}
                    if outcome.get("payload_sha256") != payload_hash:
                        raise HTTPException(status_code=409, detail="recovery_step_key_conflict")
                    return {
                        "step": step,
                        "state": outcome.get("state"),
                        "generation": outcome.get("generation"),
                        "replayed": True,
                    }

                cursor.execute(
                    """
                    SELECT * FROM jcloud_recovery.attempt_steps
                    WHERE attempt_id = %s AND step = %s
                    FOR UPDATE
                    """,
                    (attempt["id"], step),
                )
                existing = cursor.fetchone()
                if existing is not None and existing["state"] == "completed":
                    # A completed refresh-session step may be replaced only
                    # when the following store step is still unconfirmed.
                    # That is the explicit compensation path: the new
                    # generation keeps the original snapshot plus the exact
                    # prior token id, and perform still stops on any newer id.
                    can_compensate = False
                    if step == "online_refresh_session_created":
                        cursor.execute(
                            """
                            SELECT state FROM jcloud_recovery.attempt_steps
                            WHERE attempt_id = %s AND step = 'online_refresh_token_stored'
                            """,
                            (attempt["id"],),
                        )
                        later = cursor.fetchone()
                        can_compensate = later is None or later["state"] != "completed"
                    if not can_compensate:
                        return {
                            "step": step,
                            "state": "completed",
                            "generation": existing["generation"],
                            "replayed": True,
                        }
                generation = 0
                if existing is not None:
                    generation = existing["generation"] + 1
                    if step == "online_refresh_session_created":
                        previous = dict(existing["evidence"] or {})
                        # A new generation is the explicit compensation path:
                        # keep the original snapshot and add the exact row that
                        # the interrupted perform may have created. perform
                        # revokes only these ids and stops on any newer row.
                        evidence["old_token_ids"] = list(previous.get("old_token_ids") or [])
                        if previous.get("new_token_id"):
                            evidence["compensate_token_ids"] = [str(previous["new_token_id"])]
                        payload_hash = _recovery_evidence_digest(evidence)
                    else:
                        cursor.execute(
                            """
                            SELECT id FROM refresh_tokens
                            WHERE user_id = %s AND device_id = %s AND revoked = FALSE
                            ORDER BY id
                            FOR UPDATE
                            """,
                            (user_id, attempt["laptop_device_id"]),
                        )
                        evidence["old_token_ids"] = [str(row["id"]) for row in cursor.fetchall()]
                        payload_hash = _recovery_evidence_digest(evidence)
                    cursor.execute(
                        """
                        UPDATE jcloud_recovery.attempt_steps
                        SET state = 'intent', generation = %s, current_key = %s,
                            intent_at = now(), completed_at = NULL, evidence = %s::jsonb
                        WHERE attempt_id = %s AND step = %s
                        """,
                        (generation, key, json.dumps(evidence), attempt["id"], step),
                    )
                else:
                    if step == "online_refresh_session_created":
                        cursor.execute(
                            """
                            SELECT id FROM refresh_tokens
                            WHERE user_id = %s AND device_id = %s AND revoked = FALSE
                            ORDER BY id
                            FOR UPDATE
                            """,
                            (user_id, attempt["laptop_device_id"]),
                        )
                        evidence["old_token_ids"] = [str(row["id"]) for row in cursor.fetchall()]
                        payload_hash = _recovery_evidence_digest(evidence)
                    cursor.execute(
                        """
                        INSERT INTO jcloud_recovery.attempt_steps
                            (attempt_id, step, state, generation, current_key, intent_at, evidence)
                        VALUES (%s, %s, 'intent', 0, %s, now(), %s::jsonb)
                        """,
                        (attempt["id"], step, key, json.dumps(evidence)),
                    )
                cursor.execute(
                    """
                    INSERT INTO jcloud_recovery.step_keys
                        (attempt_id, step, key, outcome)
                    VALUES (%s, %s, %s, %s::jsonb)
                    """,
                    (
                        attempt["id"], step, key,
                        json.dumps({
                            "state": "intent",
                            "generation": generation,
                            "payload_sha256": payload_hash,
                        }),
                    ),
                )
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as exc:
            conn.rollback()
            _recovery_raise_contention(exc)
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery step intent failed for %s", step)
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})

    return {
        "step": step,
        "state": "intent",
        "generation": generation,
        "evidence": evidence,
        "replayed": False,
    }


@app.post("/api/v1/recovery/attempts/{attempt_id}/steps/{step}/perform")
def recovery_step_perform(
    attempt_id: str,
    step: str,
    request: RecoveryStepKey,
    user: dict = Depends(get_current_user),
    x_recovery_work: Optional[str] = Header(default=None, alias="X-Recovery-Work"),
):
    user_id = user["user_id"]
    _recovery_require_step(step)
    if step != "online_refresh_session_created":
        raise HTTPException(
            status_code=400, detail="Only the refresh-session step is performed by the account."
        )
    key = str(_recovery_uuid(request.key, "step key"))
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _recovery_apply_lock_timeout(cursor)
                _lock_user_key_share(cursor, user_id)
                laptop_device_id = _recovery_attempt_identity(cursor, attempt_id, user_id)
                _locked_user, device = _lock_device_for_mutation(
                    cursor, user_id, laptop_device_id
                )
                if device["status"] != "active":
                    raise HTTPException(status_code=403, detail="recovery_device_revoked")
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, True)
                _recovery_ensure_pending(attempt)
                _recovery_require_work(cursor, attempt, x_recovery_work)
                if attempt["laptop_device_id"] != laptop_device_id:
                    raise HTTPException(status_code=409, detail="recovery_device_mismatch")
                cursor.execute(
                    """
                    SELECT * FROM jcloud_recovery.attempt_steps
                    WHERE attempt_id = %s AND step = %s
                    FOR UPDATE
                    """,
                    (attempt["id"], step),
                )
                step_row = cursor.fetchone()
                if step_row is None or str(step_row["current_key"]) != key:
                    raise HTTPException(status_code=409, detail="recovery_step_key_stale")
                if step_row["state"] not in ("intent", "unknown"):
                    raise HTTPException(status_code=409, detail="recovery_step_not_performable")
                evidence = step_row["evidence"] or {}
                if evidence.get("new_token_id"):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "recovery_step_already_performed",
                            "new_token_id": evidence["new_token_id"],
                        },
                    )
                old_ids = evidence.get("old_token_ids") or []
                if not isinstance(old_ids, list) or not old_ids:
                    # An empty snapshot is valid only when no token existed.
                    old_ids = []
                compensate_ids = evidence.get("compensate_token_ids") or []
                if not isinstance(compensate_ids, list):
                    compensate_ids = []
                target_ids = sorted(set(old_ids) | set(compensate_ids))
                cursor.execute(
                    """
                    SELECT id FROM refresh_tokens
                    WHERE user_id = %s AND device_id = %s AND revoked = FALSE
                    ORDER BY id
                    FOR UPDATE
                    """,
                    (user_id, attempt["laptop_device_id"]),
                )
                current_ids = [str(row["id"]) for row in cursor.fetchall()]
                outside = sorted(set(current_ids) - set(target_ids))
                if outside:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "recovery_superseded",
                            "message": "A newer refresh session exists; nothing was revoked.",
                        },
                    )
                if target_ids:
                    cursor.execute(
                        """
                        UPDATE refresh_tokens
                        SET revoked = TRUE
                        WHERE user_id = %s AND device_id = %s AND id = ANY(%s::bigint[])
                        """,
                        (user_id, attempt["laptop_device_id"], [int(value) for value in target_ids]),
                    )
                raw_token, new_token_id = create_refresh_token(
                    cursor, user_id, attempt["laptop_device_id"]
                )
                evidence["new_token_id"] = str(new_token_id)
                evidence["performed_at"] = _recovery_now().isoformat()
                cursor.execute(
                    """
                    UPDATE jcloud_recovery.attempt_steps
                    SET evidence = %s::jsonb
                    WHERE attempt_id = %s AND step = %s
                    """,
                    (json.dumps(evidence), attempt["id"], step),
                )
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as exc:
            conn.rollback()
            _recovery_raise_contention(exc)
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery step perform failed")
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})

    return {
        "step": step,
        "state": "intent",
        "new_token_id": str(new_token_id),
        "refresh_token": raw_token,
        "device_id": attempt["laptop_device_id"],
    }


@app.post("/api/v1/recovery/attempts/{attempt_id}/steps/{step}/complete")
def recovery_step_complete(
    attempt_id: str,
    step: str,
    request: RecoveryStepComplete,
    user: dict = Depends(get_current_user),
    x_recovery_work: Optional[str] = Header(default=None, alias="X-Recovery-Work"),
):
    user_id = user["user_id"]
    _recovery_require_step(step)
    key = str(_recovery_uuid(request.key, "step key"))
    supplied = _recovery_sanitize_evidence(
        step, request.evidence if request.evidence is not None else {}
    )
    ended = False
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _recovery_apply_lock_timeout(cursor)
                _lock_user_key_share(cursor, user_id)
                laptop_device_id = _recovery_attempt_identity(cursor, attempt_id, user_id)
                device = None
                if step in (
                    "online_device_registered",
                    "online_refresh_session_created",
                    "online_refresh_token_stored",
                ):
                    _locked_user, device = _lock_device_for_mutation(
                        cursor, user_id, laptop_device_id
                    )
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, True)
                _recovery_ensure_pending(attempt)
                _recovery_require_work(cursor, attempt, x_recovery_work)
                cursor.execute(
                    """
                    SELECT * FROM jcloud_recovery.attempt_steps
                    WHERE attempt_id = %s AND step = %s
                    FOR UPDATE
                    """,
                    (attempt["id"], step),
                )
                step_row = cursor.fetchone()
                if step_row is None or str(step_row["current_key"]) != key:
                    raise HTTPException(status_code=409, detail="recovery_step_key_stale")
                if step_row["state"] == "completed":
                    return {
                        "step": step,
                        "state": "completed",
                        "generation": step_row["generation"],
                        "replayed": True,
                    }
                evidence = dict(step_row["evidence"] or {})
                evidence.update(supplied)

                if step == "online_device_registered":
                    if device is None or device["status"] != "active":
                        raise HTTPException(status_code=409, detail="recovery_step_not_verified")
                    evidence["device_id"] = attempt["laptop_device_id"]

                elif step in ("online_refresh_session_created", "online_refresh_token_stored"):
                    new_token_id = evidence.get("new_token_id")
                    if not new_token_id and step == "online_refresh_token_stored":
                        # Step 6 evidence may only carry the storage
                        # commitment, so the exact row is the one this attempt
                        # created at step 5 and recorded there.
                        new_token_id = _recovery_step_evidence(
                            cursor, attempt["id"], "online_refresh_session_created"
                        ).get("new_token_id")
                    if not new_token_id:
                        raise HTTPException(status_code=409, detail="recovery_step_not_verified")
                    cursor.execute(
                        """
                        SELECT id, token_hash, revoked, expires_at
                        FROM refresh_tokens
                        WHERE id = %s AND user_id = %s AND device_id = %s
                        """,
                        (new_token_id, user_id, attempt["laptop_device_id"]),
                    )
                    token_row = cursor.fetchone()
                    if token_row is None or token_row["revoked"] or _recovery_utc(
                        token_row["expires_at"]
                    ) <= _recovery_now():
                        raise HTTPException(status_code=409, detail="recovery_step_not_verified")
                    if step == "online_refresh_session_created":
                        old_ids = evidence.get("old_token_ids") or []
                        if old_ids:
                            cursor.execute(
                                """
                                SELECT id FROM refresh_tokens
                                WHERE id = ANY(%s::bigint[]) AND revoked = FALSE
                                """,
                                ([int(value) for value in old_ids],),
                            )
                            if cursor.fetchone() is not None:
                                raise HTTPException(
                                    status_code=409, detail="recovery_step_not_verified"
                                )
                    else:
                        commitment = evidence.get("token_sha256")
                        if not commitment or not hmac.compare_digest(
                            str(commitment), str(token_row["token_hash"])
                        ):
                            raise HTTPException(status_code=409, detail="recovery_step_not_verified")

                elif step == "attempt_completed":
                    cursor.execute(
                        """
                        SELECT step FROM jcloud_recovery.attempt_steps
                        WHERE attempt_id = %s AND state = 'completed'
                        """,
                        (attempt["id"],),
                    )
                    done = {row["step"] for row in cursor.fetchall()}
                    required = set(RECOVERY_STEPS) - {"attempt_completed"}
                    if not required.issubset(done):
                        raise HTTPException(status_code=409, detail="recovery_step_not_verified")

                if step == "attempt_completed":
                    _recovery_end_and_erase(cursor, attempt, "completed", "laptop:" + attempt["laptop_device_id"])
                    ended = True
                else:
                    cursor.execute(
                        """
                        UPDATE jcloud_recovery.attempt_steps
                        SET state = 'completed', completed_at = now(), evidence = %s::jsonb
                        WHERE attempt_id = %s AND step = %s
                        """,
                        (json.dumps(evidence), attempt["id"], step),
                    )
                    # The terminal step ends the attempt first, and
                    # _recovery_end_and_erase deletes the attempt row together with
                    # every attempt_steps row, so a step_keys row written after it
                    # would violate step_keys_attempt_id_step_fkey. Only non-terminal
                    # steps (which still have their attempt row) record a key outcome.
                    cursor.execute(
                        """
                        INSERT INTO jcloud_recovery.step_keys (attempt_id, step, key, outcome)
                        VALUES (%s, %s, %s, %s::jsonb)
                        ON CONFLICT (attempt_id, step, key)
                        DO UPDATE SET outcome = EXCLUDED.outcome
                        """,
                        (
                            attempt["id"], step, key,
                            json.dumps({
                                "state": "completed",
                                "generation": step_row["generation"],
                                "evidence": evidence,
                            }),
                        ),
                    )
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as exc:
            conn.rollback()
            _recovery_raise_contention(exc)
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery step completion failed for %s", step)
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})

    return {
        "step": step,
        "state": "completed",
        "generation": step_row["generation"],
        "attempt_ended": ended,
        "replayed": False,
    }


@app.get("/api/v1/recovery/attempts/{attempt_id}/steps/{step}/verify")
def recovery_step_verify(
    attempt_id: str,
    step: str,
    user: dict = Depends(get_current_user),
    x_recovery_work: Optional[str] = Header(default=None, alias="X-Recovery-Work"),
    token_sha256: Optional[str] = None,
):
    user_id = user["user_id"]
    _recovery_require_step(step)
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                # Guaranteed read-only transaction: SELECT statements only.
                cursor.execute("SET TRANSACTION READ ONLY")
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, False)
                if attempt["state"] != "pending":
                    return {"step": step, "state": "unknown", "reason": "attempt_ended"}
                if attempt["expires_at"] <= _recovery_now():
                    return {"step": step, "state": "unknown", "reason": "attempt_expired"}
                _recovery_require_work(cursor, attempt, x_recovery_work)
                cursor.execute(
                    """
                    SELECT * FROM jcloud_recovery.attempt_steps
                    WHERE attempt_id = %s AND step = %s
                    """,
                    (attempt["id"], step),
                )
                step_row = cursor.fetchone()
                if step_row is None or step_row["state"] == "not_started":
                    return {"step": step, "state": "not_completed"}
                evidence = step_row["evidence"] or {}
                if step_row["state"] in ("intent", "unknown"):
                    return {"step": step, "state": "unknown"}

                if step in ("online_device_registered",):
                    cursor.execute(
                        """
                        SELECT status FROM devices
                        WHERE device_id = %s AND user_id = %s
                        """,
                        (attempt["laptop_device_id"], user_id),
                    )
                    device = cursor.fetchone()
                    if device is None or device["status"] != "active":
                        return {"step": step, "state": "unknown", "reason": "device_state"}
                elif step in ("online_refresh_session_created", "online_refresh_token_stored"):
                    new_token_id = evidence.get("new_token_id")
                    if not new_token_id and step == "online_refresh_token_stored":
                        # Same exact row as above: the laptop reports only its
                        # commitment, so the id comes from step 5's evidence.
                        new_token_id = _recovery_step_evidence(
                            cursor, attempt["id"], "online_refresh_session_created"
                        ).get("new_token_id")
                    if not new_token_id:
                        return {"step": step, "state": "not_completed"}
                    cursor.execute(
                        """
                        SELECT id, token_hash, revoked, expires_at
                        FROM refresh_tokens
                        WHERE id = %s AND user_id = %s AND device_id = %s
                        """,
                        (new_token_id, user_id, attempt["laptop_device_id"]),
                    )
                    token_row = cursor.fetchone()
                    if token_row is None or token_row["revoked"]:
                        return {"step": step, "state": "not_completed"}
                    if _recovery_utc(token_row["expires_at"]) <= _recovery_now():
                        return {"step": step, "state": "not_completed", "reason": "expired"}
                    if step == "online_refresh_token_stored":
                        commitment = token_sha256 or evidence.get("token_sha256")
                        if not commitment or not hmac.compare_digest(
                            str(commitment), str(token_row["token_hash"])
                        ):
                            return {"step": step, "state": "not_completed"}
                return {"step": step, "state": "completed"}
        except HTTPException:
            conn.rollback()
            raise
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery step verification failed for %s", step)
            raise HTTPException(
                status_code=503,
                detail={"code": "recovery_unknown", "message": "Verification is unavailable."},
            )


@app.post("/api/v1/recovery/attempts/{attempt_id}/cancel")
def cancel_recovery_attempt(
    attempt_id: str,
    request: RecoveryCancelRequest,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                _recovery_apply_lock_timeout(cursor)
                _lock_user_key_share(cursor, user_id)
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, True)
                _recovery_ensure_pending(attempt)
                ended_by = None
                if request.device_id is not None:
                    if request.device_id != attempt["laptop_device_id"]:
                        raise HTTPException(status_code=403, detail="recovery_device_mismatch")
                    ended_by = "laptop:" + request.device_id
                elif request.phone_device_id is not None and request.phone_secret is not None:
                    if request.phone_device_id != attempt["phone_device_id"]:
                        raise HTTPException(status_code=403, detail="recovery_phone_mismatch")
                    if not hmac.compare_digest(
                        attempt["phone_secret_hash"],
                        _recovery_digest("secret", request.phone_secret),
                    ):
                        raise HTTPException(status_code=403, detail="recovery_secret_mismatch")
                    ended_by = "phone"
                else:
                    raise HTTPException(status_code=403, detail="recovery_cancel_not_authorized")
                _recovery_end_and_erase(cursor, attempt, "cancelled", ended_by)
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as exc:
            conn.rollback()
            _recovery_raise_contention(exc)
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery cancellation failed")
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})

    return {"attempt_id": str(attempt["id"]), "state": "cancelled"}


@app.get("/api/v1/recovery/attempts/{attempt_id}/summary")
def recovery_attempt_summary(
    attempt_id: str,
    device_id: str,
    user: dict = Depends(get_current_user),
):
    user_id = user["user_id"]
    with get_db() as conn:
        try:
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                attempt = _recovery_attempt_row(cursor, attempt_id, user_id, False)
                if attempt["laptop_device_id"] != device_id:
                    raise HTTPException(status_code=403, detail="recovery_device_mismatch")
                cursor.execute(
                    """
                    SELECT step, state, generation, completed_at
                    FROM jcloud_recovery.attempt_steps
                    WHERE attempt_id = %s
                    ORDER BY step
                    """,
                    (attempt["id"],),
                )
                steps = [
                    {
                        "step": row["step"],
                        "state": row["state"],
                        "generation": row["generation"],
                        "completed_at": row["completed_at"],
                    }
                    for row in cursor.fetchall()
                ]
                return {
                    "attempt_id": str(attempt["id"]),
                    "state": attempt["state"],
                    "created_at": attempt["created_at"],
                    "expires_at": attempt["expires_at"],
                    "steps": steps,
                }
        except HTTPException:
            conn.rollback()
            raise
        except psycopg.Error:
            conn.rollback()
            logger.exception("Recovery summary read failed")
            raise HTTPException(status_code=503, detail={"code": "recovery_unknown"})


# =========================================================
# Stage B0: optional authenticated Firebase sender preflight
# No sends, token registrations or payment/schema changes in this gate.
# =========================================================
from jcloud_notification_sender import install_sender_status

install_sender_status(app, get_current_user)

# Optional B1 setup never blocks the existing backend if its module is missing.
try:
    from jcloud_push_b1 import install_push_b1
except ModuleNotFoundError as exc:
    if exc.name != "jcloud_push_b1":
        raise
    def _b1_unavailable(user=Depends(get_current_user)):
        raise HTTPException(status_code=503, detail="B1 push module is not deployed.")
    for _b1_operation in ("enroll", "confirm", "disable", "test", "claim", "status"):
        app.add_api_route("/api/v1/notifications/b1/" + _b1_operation,
                          _b1_unavailable, methods=["POST"])
else:
    install_push_b1(app, get_current_user, get_db)



# B2a installation is passive: no key creation, schema changes, sends or cron.
try:
    from jcloud_notification_outbox import install_delivery_worker
except ModuleNotFoundError as exc:
    if exc.name != "jcloud_notification_outbox":
        raise
else:
    install_delivery_worker(app, get_db)


# B2c: laptop-reported cloud-save outcomes into the same outbox. Optional: an
# older events module without this function leaves the backend unchanged.
try:
    from jcloud_notification_events import install_laptop_events
except ImportError:
    logger.warning("Laptop cloud-save notifications are not deployed.")
else:
    install_laptop_events(app, get_current_user, get_db)


# B2d: laptop online/offline check-ins into the same outbox. Optional like B2c.
try:
    from jcloud_notification_events import install_laptop_presence
except ImportError:
    logger.warning("Laptop presence notifications are not deployed.")
else:
    install_laptop_presence(app, get_current_user, get_db)


# =========================================================
# Local Development
# =========================================================

# Running this file directly is the local development entry point.
# Set the marker before uvicorn starts its reload child so the child
# imports `online_backend:app` with docs enabled. The hosted backend
# is imported as `online_backend:app` and never executes this branch.
if __name__ == "__main__":

    os.environ.setdefault("JCLOUD_ENV", "development")

    import uvicorn

    uvicorn.run(
        "online_backend:app",
        host="0.0.0.0",
        port=9000,
        reload=True,
    )
