"""Stage B0: authenticated hosted sender preflight, NOT notification delivery.

Optional configuration failures do not prevent backend startup or change auth,
payments, device state, laptop files, plans, quotas or database schema.
Google credentials, OAuth tokens and raw provider errors are never returned/logged.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time

EXPECTED_PROJECT = "j-cloud-app"
TOKEN_URI = "https://oauth2.googleapis.com/token"
IAM_URL = "https://cloudresourcemanager.googleapis.com/v1/projects/j-cloud-app:testIamPermissions"
SEND_PERMISSION = "cloudmessaging.messages.create"
_LOCK = threading.Lock()
_CACHE_KEY = None
_CACHE_TIME = 0.0
_CACHE_RESULT = None


def _result(code: str, *, configured=False, google_authorized=False,
            send_permission=False) -> dict:
    return {
        "code": code,
        "configured": configured,
        "google_authorized": google_authorized,
        "send_permission": send_permission,
        "notification_delivery_tested": False,
    }


def _validate_configuration(raw: str, project: str):
    if not raw or not project:
        return None, "not_configured"
    if project != EXPECTED_PROJECT:
        return None, "project_mismatch"
    if len(raw.encode("utf-8")) > 65536:
        return None, "invalid_configuration"
    try:
        info = json.loads(raw)
    except (ValueError, TypeError):
        return None, "invalid_configuration"
    if not isinstance(info, dict) or info.get("type") != "service_account":
        return None, "invalid_configuration"
    if info.get("project_id") != project:
        return None, "project_mismatch"
    if info.get("token_uri") != TOKEN_URI or info.get("universe_domain", "googleapis.com") != "googleapis.com":
        return None, "invalid_configuration"
    email = info.get("client_email")
    key = info.get("private_key")
    if not isinstance(email, str) or not email.endswith(".iam.gserviceaccount.com"):
        return None, "invalid_configuration"
    if not isinstance(key, str) or not key.startswith("-----BEGIN PRIVATE KEY-----"):
        return None, "invalid_configuration"
    return info, None


def _perform_check(raw: str, project: str) -> dict:
    info, error = _validate_configuration(raw, project)
    if error:
        return _result(error)
    # Lazy imports: an optional diagnostic must not break working startup.
    try:
        import requests
        from requests.auth import AuthBase
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request
    except ImportError:
        return _result("dependency_unavailable", configured=True)

    class NoNetrcAuth(AuthBase):
        def __call__(self, request):
            return request

    class BoundedSession(requests.Session):
        def request(self, method, url, **kwargs):
            kwargs["timeout"] = (5, 10)
            kwargs["allow_redirects"] = False
            kwargs["verify"] = True
            return super().request(method, url, **kwargs)

    with BoundedSession() as session:
        # Honor the deployment's normal network/CA configuration, but do not
        # load unrelated netrc login credentials. TLS validation stays on.
        session.auth = NoNetrcAuth()
        try:
            credentials = service_account.Credentials.from_service_account_info(
                info, scopes=["https://www.googleapis.com/auth/iam.test"],
            )
            credentials.refresh(Request(session=session))
            if not credentials.token:
                return _result("google_authorization_failed", configured=True)
        except Exception:
            return _result("google_authorization_failed", configured=True)
        try:
            response = session.post(
                IAM_URL,
                headers={"Authorization": "Bearer " + credentials.token},
                json={"permissions": [SEND_PERMISSION]},
            )
            try:
                if response.status_code != 200:
                    return _result("permission_check_unavailable", configured=True,
                                   google_authorized=True)
                payload = response.json()
                permissions = payload.get("permissions") if isinstance(payload, dict) else None
                if not isinstance(permissions, list):
                    return _result("permission_check_unavailable", configured=True,
                                   google_authorized=True)
                if SEND_PERMISSION not in permissions:
                    return _result("send_permission_missing", configured=True,
                                   google_authorized=True)
                return _result("sender_preflight_passed", configured=True,
                               google_authorized=True, send_permission=True)
            finally:
                response.close()
        except Exception:
            return _result("permission_check_unavailable", configured=True,
                           google_authorized=True)


def sender_status() -> dict:
    """Cache once per config/process for 60 seconds; do not queue concurrent checks."""
    global _CACHE_KEY, _CACHE_TIME, _CACHE_RESULT
    raw = os.environ.get("JCLOUD_FIREBASE_CREDENTIALS_JSON", "")
    project = os.environ.get("JCLOUD_FIREBASE_PROJECT_ID", "")
    fingerprint = hashlib.sha256((project + "\0" + raw).encode("utf-8")).digest()
    now = time.monotonic()
    if _CACHE_KEY == fingerprint and _CACHE_RESULT is not None and now - _CACHE_TIME < 60:
        return dict(_CACHE_RESULT)
    if not _LOCK.acquire(blocking=False):
        return _result("check_in_progress")
    try:
        now = time.monotonic()
        if _CACHE_KEY == fingerprint and _CACHE_RESULT is not None and now - _CACHE_TIME < 60:
            return dict(_CACHE_RESULT)
        try:
            result = _perform_check(raw, project)
        except Exception:
            # Last safety boundary: never expose an optional sender exception.
            result = _result("sender_check_unavailable")
        _CACHE_KEY = fingerprint
        _CACHE_RESULT = dict(result)
        _CACHE_TIME = time.monotonic()
        return dict(result)
    finally:
        _LOCK.release()


def install_sender_status(app, get_current_user) -> None:
    """Use the EXISTING validated/revocation-aware account authentication."""
    from fastapi import Depends

    @app.get("/api/v1/notifications/sender-status")
    def notification_sender_status(user=Depends(get_current_user)):
        # user is authenticated by the existing backend dependency. Nothing
        # in this endpoint accepts arbitrary keys, project IDs or destinations.
        return sender_status()
