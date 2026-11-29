"""Laptop-side helpers for Resumable Pairing Recovery (Recovery Step 5).

This module contains no FastAPI, database, DPAPI, or filesystem code. It is a
thin, testable client for the account-authoritative recovery API plus the
fixed step catalogue shared with the plan.

Security rules enforced here:
  * the phone secret, ticket, work authorization, account token, refresh
    token, and local session token are never logged;
  * a definitive 404/501 from attempt creation is the ONLY response that
    permits the laptop to continue with legacy pairing;
  * a timeout, connection error, or 5xx never looks like success.

No automatic retry is performed anywhere in this module.
"""

import os
import time
import uuid

import requests

# A recovery step may legitimately take longer than a plain HTTP call: the
# handler waits on a bounded per-step lock and the database is a remote pool.
# Abandoning a request the server is still executing splits intent from
# completion and forces the user into "Resume pairing" for a pairing that was
# working, so wait well past the server-side lock timeout (5s) plus round trips.
RECOVERY_CALL_TIMEOUT_SECONDS = int(
    os.getenv("ACCOUNT_RECOVERY_TIMEOUT_SECONDS", "45") or "45"
)

STEPS = (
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

STEP_DEVICE = STEPS[0]
STEP_LOCAL_USER = STEPS[1]
STEP_OLD_SESSIONS = STEPS[2]
STEP_PAIRING_RECORD = STEPS[3]
STEP_REFRESH_SESSION = STEPS[4]
STEP_REFRESH_STORED = STEPS[5]
STEP_OWNERSHIP = STEPS[6]
STEP_PHONE_SESSION = STEPS[7]
STEP_COMPLETED = STEPS[8]


class RecoveryError(Exception):
    """A recovery call failed or its outcome cannot be established.

    `cause` and `elapsed` are for attribution only: the laptop's log is the
    only record of why an account-side call failed, and a timeout that the
    server is still executing looks identical to a refusal without them.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str = "",
        cause: str = "",
        elapsed: float = 0.0,
    ):
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        # The transport failure class, empty when the account answered.
        self.cause = cause
        # Seconds the call took; 0.0 when it was never measured.
        self.elapsed = elapsed

    @property
    def unknown(self) -> bool:
        return self.status_code == 0 or self.status_code >= 500


class RecoveryUnsupported(RecoveryError):
    """The backend definitively does not implement recovery."""


def new_step_key() -> str:
    return str(uuid.uuid4())


def parse_pairing_recovery(payload) -> dict | None:
    """Validate the optional `recovery` object from a /pair request.

    Returns None when absent. Raises ValueError when present but malformed;
    callers must refuse pairing rather than silently ignoring a malformed
    recovery request.
    """
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise ValueError("recovery must be an object")
    secret = payload.get("attempt_secret")
    phone_id = payload.get("phone_device_id")
    if not isinstance(secret, str) or not (32 <= len(secret) <= 512):
        raise ValueError("invalid recovery secret")
    if not isinstance(phone_id, str) or not (1 <= len(phone_id) <= 128):
        raise ValueError("invalid phone device id")
    version = payload.get("client_version")
    if version is not None and not isinstance(version, str):
        raise ValueError("invalid client version")
    replace_id = payload.get("replace_attempt_id")
    if replace_id is not None and (
        not isinstance(replace_id, str) or not (1 <= len(replace_id) <= 64)
    ):
        raise ValueError("invalid replace attempt id")
    return {
        "attempt_secret": secret,
        "phone_device_id": phone_id,
        "client_version": (version or "")[:64] or None,
        "replace_attempt_id": replace_id,
    }


class AccountRecoveryClient:
    """Account recovery API client bound to one account access token."""

    def __init__(
        self,
        base_url: str,
        access_token: str,
        timeout: int = RECOVERY_CALL_TIMEOUT_SECONDS,
    ):
        self.base_url = base_url.rstrip("/")
        self._access_token = access_token
        self.timeout = timeout

    def _call(self, method: str, path: str, body=None, work=None):
        headers = {"Authorization": f"Bearer {self._access_token}"}
        if work:
            headers["X-Recovery-Work"] = work
        started = time.monotonic()
        try:
            response = requests.request(
                method,
                self.base_url + path,
                headers=headers,
                json=body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            # The account may still be executing this call, so the failure
            # carries the transport cause and the time already spent: the
            # laptop can log how far it got instead of a bare 503.
            raise RecoveryError(
                0,
                "recovery_unreachable",
                cause=type(exc).__name__,
                elapsed=time.monotonic() - started,
            ) from exc
        elapsed = time.monotonic() - started
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code in (200, 201):
            return data
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, dict):
            code = str(detail.get("code") or "recovery_failed")
            message = str(detail.get("message") or "")
        elif isinstance(detail, str):
            code = detail
            message = detail
        else:
            code = "recovery_failed"
            message = ""
        raise RecoveryError(
            response.status_code,
            code,
            message,
            elapsed=elapsed,
        )

    def create_attempt(
        self,
        device_id: str,
        pairing_session_id: str,
        phone_device_id: str,
        phone_secret: str,
        client_version: str | None = None,
        replace_attempt_id: str | None = None,
    ) -> dict:
        body = {
            "device_id": device_id,
            "pairing_session_id": pairing_session_id,
            "phone_device_id": phone_device_id,
            "phone_secret": phone_secret,
        }
        if client_version:
            body["client_version"] = client_version
        if replace_attempt_id:
            body["replace_attempt_id"] = replace_attempt_id
        try:
            return self._call("POST", "/api/v1/recovery/attempts", body)
        except RecoveryError as exc:
            if exc.status_code in (404, 501):
                raise RecoveryUnsupported(exc.status_code, exc.code, exc.detail)
            raise

    def resume(self, attempt_id: str, phone_device_id: str, phone_secret: str) -> dict:
        return self._call(
            "POST",
            f"/api/v1/recovery/attempts/{attempt_id}/resume",
            {"phone_device_id": phone_device_id, "phone_secret": phone_secret},
        )

    def claim(self, attempt_id: str, device_id: str, ticket: str) -> dict:
        return self._call(
            "POST",
            f"/api/v1/recovery/attempts/{attempt_id}/claim",
            {"device_id": device_id, "ticket": ticket},
        )

    def intent(self, attempt_id: str, step: str, key: str, evidence=None, work=None) -> dict:
        return self._call(
            "POST",
            f"/api/v1/recovery/attempts/{attempt_id}/steps/{step}/intent",
            {"key": key, "evidence": evidence or {}},
            work=work,
        )

    def perform(self, attempt_id: str, step: str, key: str, work=None) -> dict:
        return self._call(
            "POST",
            f"/api/v1/recovery/attempts/{attempt_id}/steps/{step}/perform",
            {"key": key},
            work=work,
        )

    def complete(self, attempt_id: str, step: str, key: str, evidence=None, work=None) -> dict:
        return self._call(
            "POST",
            f"/api/v1/recovery/attempts/{attempt_id}/steps/{step}/complete",
            {"key": key, "evidence": evidence or {}},
            work=work,
        )

    def verify(self, attempt_id: str, step: str, work=None, token_sha256=None) -> dict:
        path = f"/api/v1/recovery/attempts/{attempt_id}/steps/{step}/verify"
        if token_sha256:
            path += "?token_sha256=" + token_sha256
        return self._call("GET", path, work=work)

    def summary(self, attempt_id: str, device_id: str) -> dict:
        return self._call(
            "GET",
            f"/api/v1/recovery/attempts/{attempt_id}/summary?device_id={device_id}",
        )

    def cancel(
        self,
        attempt_id: str,
        phone_device_id: str | None = None,
        phone_secret: str | None = None,
        device_id: str | None = None,
    ) -> dict:
        body = {}
        if phone_device_id is not None:
            body["phone_device_id"] = phone_device_id
        if phone_secret is not None:
            body["phone_secret"] = phone_secret
        if device_id is not None:
            body["device_id"] = device_id
        return self._call(
            "POST", f"/api/v1/recovery/attempts/{attempt_id}/cancel", body
        )
