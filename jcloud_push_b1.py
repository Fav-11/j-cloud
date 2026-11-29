"""B1 manual, data-only push. No business events or automatic startup DDL.
All destinations come from confirmed, owned registrations; no arbitrary sender.
"""
from __future__ import annotations
import hashlib
import hmac
import os
import re
import secrets
import time
from contextlib import contextmanager
from functools import wraps
from pydantic import BaseModel, SecretStr

OPAQUE = re.compile(r"[A-Za-z0-9_-]{43}\Z")

class PhoneProof(BaseModel):
    refresh_token: SecretStr
    registration_id: str
    guard: SecretStr

class Enrollment(PhoneProof):
    fcm_token: SecretStr

class Confirmation(PhoneProof):
    challenge: SecretStr

class TestPush(PhoneProof):
    event_id: str
    delayed: bool = False

class Receipt(PhoneProof):
    event_id: str


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def opaque(value):
    return isinstance(value, str) and OPAQUE.fullmatch(value) is not None


def owns_registration(row, uid, family, guard, *, state="active"):
    return (row is not None and row["user_id"] == uid and
            row["family_id"] == family and row["state"] == state and
            opaque(guard) and hmac.compare_digest(row["guard_hash"], digest(guard)))


def message_payload(token, registration_id, kind, **data):
    # Never add an FCM 'notification' object: OS auto-display bypasses validation.
    if kind not in ("jcloud_b1_challenge", "jcloud_b1_test", "jcloud_event"):
        raise ValueError("Unsupported B1 payload")
    expected = {"challenge"} if kind.endswith("challenge") else {"event_id"}
    if set(data) != expected or not opaque(registration_id) or not all(opaque(v) for v in data.values()):
        raise ValueError("Invalid B1 payload")
    return {"message": {"token": token,
            "data": {"kind": kind, "registration_id": registration_id, **data},
            "android": {"priority": ("normal" if kind.endswith("challenge") else "high"),
                        "ttl": ("3600s" if kind == "jcloud_event" else "120s")}}}


def send_data(token, registration_id, kind, **data):
    """One send attempt only. Provider acceptance is not proof of display."""
    try:
        from jcloud_notification_sender import _validate_configuration
        info, error = _validate_configuration(
            os.environ.get("JCLOUD_FIREBASE_CREDENTIALS_JSON", ""),
            os.environ.get("JCLOUD_FIREBASE_PROJECT_ID", ""))
    except Exception:
        return "sender_unavailable"
    if error:
        return "sender_unavailable"
    try:
        import requests
        from requests.auth import AuthBase
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request
        class NoNetrc(AuthBase):
            def __call__(self, request):
                return request
        class Bounded(requests.Session):
            def request(self, method, url, **kwargs):
                kwargs.update(timeout=(5, 8), allow_redirects=False, verify=True)
                return super().request(method, url, **kwargs)
        with Bounded() as session:
            session.auth = NoNetrc()
            creds = service_account.Credentials.from_service_account_info(
                info, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
            try:
                creds.refresh(Request(session=session))
            except Exception:
                return "sender_unavailable"
            if not creds.token:
                return "sender_unavailable"
            try:
                response = session.post(
                    "https://fcm.googleapis.com/v1/projects/j-cloud-app/messages:send",
                    headers={"Authorization": "Bearer " + creds.token},
                    json=message_payload(token, registration_id, kind, **data))
                try:
                    if response.status_code == 200:
                        return "fcm_accepted"
                    return "fcm_rejected"
                finally:
                    response.close()
            except Exception:
                # Do not re-send on timeout: Google might already have accepted it.
                return "send_outcome_unknown"
    except Exception:
        return "sender_unavailable"


def install_push_b1(app, get_current_user, get_db):
    from fastapi import Depends, HTTPException, BackgroundTasks
    globals()["BackgroundTasks"] = BackgroundTasks

    def reject(status=403, text="Push request refused."):
        raise HTTPException(status_code=status, detail=text)

    def safe(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except HTTPException:
                raise
            except Exception:
                # Never expose DB parameter/provider errors (tokens/guards).
                reject(503, "Phone push is unavailable. Check the B1 migration and deployment.")
        return wrapped

    @contextmanager
    def transaction():
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '3s'")
                cur.execute("SET LOCAL statement_timeout = '5s'")
                yield cur

    def phone(cur, req, user):
        uid = user.get("user_id")
        if type(uid) is not int or uid < 1:
            reject()
        # Account deletion locks the user before cascading through child rows.
        # Acquire the same parent lock before retaining the phone-session lock.
        cur.execute("SELECT 1 FROM public.users WHERE id=%s FOR KEY SHARE", (uid,))
        if cur.fetchone() is None:
            reject(401, "User account no longer exists.")
        rt = req.refresh_token.get_secret_value().strip()
        guard = req.guard.get_secret_value()
        if not opaque(req.registration_id) or not opaque(guard) or not (32 <= len(rt) <= 512):
            reject()
        cur.execute("""SELECT user_id, family_id FROM public.phone_sessions
            WHERE token_hash=%s AND user_id=%s AND NOT revoked
            AND expires_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') FOR UPDATE""",
            (digest(rt), uid))
        row = cur.fetchone()
        if row is None:
            reject(409, "Phone session changed. Reopen the app and register again.")
        family = row["family_id"]
        if not family:
            # The existing phone-refresh SELECT must also use FOR UPDATE.
            family = secrets.token_urlsafe(32)
            cur.execute("UPDATE public.phone_sessions SET family_id=%s WHERE token_hash=%s AND user_id=%s",
                        (family, digest(rt), uid))
        # Account-wide serialization protects takeover/dedup/rate-limit changes.
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (uid,))
        return uid, family, guard

    def registration(cur, req, uid, family, guard, state="active"):
        cur.execute("SELECT * FROM public.jcloud_push_registrations WHERE id=%s FOR UPDATE", (req.registration_id,))
        row = cur.fetchone()
        if not owns_registration(row, uid, family, guard, state=state):
            reject()
        return row

    def dispatch_challenge(token, req, challenge):
        outcome = send_data(token, req.registration_id, "jcloud_b1_challenge", challenge=challenge)
        try:
            with transaction() as cur:
                cur.execute("UPDATE public.jcloud_push_registrations SET challenge_status=%s WHERE id=%s", (outcome, req.registration_id))
        except Exception:
            return

    @app.post("/api/v1/notifications/b1/status")
    @safe
    def status(req: PhoneProof, user=Depends(get_current_user)):
        with transaction() as cur:
            uid, family, guard = phone(cur, req, user)
            cur.execute("SELECT * FROM public.jcloud_push_registrations WHERE id=%s", (req.registration_id,))
            row = cur.fetchone()
            if row is None or not owns_registration(row, uid, family, guard, state=row["state"]):
                reject()
            cur.execute("SELECT send_status,claimed_at FROM public.jcloud_push_tests WHERE registration_id=%s AND user_id=%s ORDER BY created_at DESC LIMIT 1", (req.registration_id, uid))
            last = cur.fetchone()
        return {"registration_state": row["state"], "challenge_status": row["challenge_status"],
                "test_status": last["send_status"] if last else "not_requested",
                "test_received_and_validated": bool(last and last["claimed_at"] is not None)}

    @app.post("/api/v1/notifications/b1/enroll")
    @safe
    def enroll(req: Enrollment, tasks: BackgroundTasks, user=Depends(get_current_user)):
        token = req.fcm_token.get_secret_value()
        if not (32 <= len(token) <= 4096) or any(c.isspace() for c in token):
            reject(400, "Invalid phone push token.")
        challenge = secrets.token_urlsafe(32)
        with transaction() as cur:
            uid, family, guard = phone(cur, req, user)
            cur.execute("DELETE FROM public.jcloud_push_registrations WHERE user_id=%s AND state<>'active' AND created_at < CURRENT_TIMESTAMP - INTERVAL '7 days'", (uid,))
            cur.execute("UPDATE public.jcloud_push_registrations SET state='disabled',fcm_token=NULL WHERE user_id=%s AND state='pending' AND created_at < CURRENT_TIMESTAMP - INTERVAL '5 minutes'", (uid,))
            cur.execute("DELETE FROM public.jcloud_push_tests WHERE user_id=%s AND created_at < CURRENT_TIMESTAMP - INTERVAL '7 days'", (uid,))
            cur.execute("SELECT count(*) AS n FROM public.jcloud_push_registrations WHERE user_id=%s AND created_at > CURRENT_TIMESTAMP - INTERVAL '1 hour'", (uid,))
            if cur.fetchone()["n"] >= 20:
                reject(429, "Too many phone registrations. Try again later.")
            cur.execute("""INSERT INTO public.jcloud_push_registrations
                (id,user_id,family_id,guard_hash,token_hash,fcm_token,challenge_hash)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING RETURNING id""",
                (req.registration_id, uid, family, digest(guard), digest(token), token, digest(challenge)))
            if cur.fetchone() is None:
                reject(409, "Enrollment already exists. Start a new registration.")
        tasks.add_task(dispatch_challenge, token, req, challenge)
        return {"status": "challenge_scheduled", "registration_id": req.registration_id}

    @app.post("/api/v1/notifications/b1/confirm")
    @safe
    def confirm(req: Confirmation, user=Depends(get_current_user)):
        challenge = req.challenge.get_secret_value()
        if not opaque(challenge):
            reject()
        with transaction() as cur:
            uid, family, guard = phone(cur, req, user)
            row = registration(cur, req, uid, family, guard, "pending")
            cur.execute("SELECT id FROM public.jcloud_push_registrations WHERE id=%s AND created_at > CURRENT_TIMESTAMP - INTERVAL '5 minutes'", (req.registration_id,))
            if cur.fetchone() is None or not hmac.compare_digest(row["challenge_hash"], digest(challenge)):
                reject()
            # Only proven possession permits displacing a previous token binding.
            # Lock the token across users; never trust an arbitrary upsert alone.
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (row["token_hash"],))
            cur.execute("""UPDATE public.jcloud_push_registrations SET state='disabled',fcm_token=NULL
                WHERE state='active' AND id<>%s AND (token_hash=%s OR (user_id=%s AND family_id=%s))""",
                (req.registration_id, row["token_hash"], uid, family))
            cur.execute("UPDATE public.jcloud_push_registrations SET state='active',challenge_hash=NULL WHERE id=%s", (req.registration_id,))
        return {"status": "confirmed"}

    @app.post("/api/v1/notifications/b1/disable")
    @safe
    def disable(req: PhoneProof, user=Depends(get_current_user)):
        with transaction() as cur:
            uid, family, guard = phone(cur, req, user)
            registration(cur, req, uid, family, guard)
            cur.execute("UPDATE public.jcloud_push_registrations SET state='disabled',fcm_token=NULL WHERE id=%s", (req.registration_id,))
        return {"status": "disabled"}

    def dispatch(req, uid, family, guard):
        try:
            if req.delayed:
                time.sleep(15)  # Manual ephemeral test ONLY, not a durable worker.
            with transaction() as cur:
                row = registration(cur, req, uid, family, guard)
                cur.execute("SELECT 1 FROM public.phone_sessions WHERE user_id=%s AND family_id=%s AND NOT revoked AND expires_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')", (uid, family))
                if cur.fetchone() is None:
                    return
                token = row["fcm_token"]
            outcome = send_data(token, req.registration_id, "jcloud_b1_test", event_id=req.event_id)
            with transaction() as cur:
                # Receipt may have arrived first. Never regress its state.
                cur.execute("UPDATE public.jcloud_push_tests SET send_status=%s WHERE id=%s AND user_id=%s", (outcome, req.event_id, uid))
        except Exception:
            # Unclaimed reserved records expire; do not replay blindly.
            return

    @app.post("/api/v1/notifications/b1/test")
    @safe
    def test(req: TestPush, tasks: BackgroundTasks, user=Depends(get_current_user)):
        if not opaque(req.event_id):
            reject()
        with transaction() as cur:
            uid, family, guard = phone(cur, req, user)
            registration(cur, req, uid, family, guard)
            cur.execute("SELECT * FROM public.jcloud_push_tests WHERE id=%s", (req.event_id,))
            old = cur.fetchone()
            if old:
                if old["user_id"] != uid or old["registration_id"] != req.registration_id:
                    reject()
                return {"status": old["send_status"], "event_id": req.event_id}
            cur.execute("SELECT count(*) AS n FROM public.jcloud_push_tests WHERE user_id=%s AND created_at > CURRENT_TIMESTAMP - INTERVAL '1 hour'", (uid,))
            if cur.fetchone()["n"] >= 12:
                reject(429, "Test push limit reached. Try again later.")
            cur.execute("INSERT INTO public.jcloud_push_tests(id,user_id,registration_id) VALUES (%s,%s,%s)", (req.event_id, uid, req.registration_id))
            durable = os.environ.get("JCLOUD_B2_DURABLE_TESTS_ENABLED", "") == "1"
            if durable:
                from jcloud_notification_outbox import enqueue_test
                enqueue_test(cur, req, uid, family)
        if not durable:
            tasks.add_task(dispatch, req, uid, family, guard)
        return {"status": "scheduled", "event_id": req.event_id}

    @app.post("/api/v1/notifications/b1/claim")
    @safe
    def claim(req: Receipt, user=Depends(get_current_user)):
        if not opaque(req.event_id):
            reject()
        with transaction() as cur:
            uid, family, guard = phone(cur, req, user)
            registration(cur, req, uid, family, guard)
            if os.environ.get("JCLOUD_B2_DURABLE_TESTS_ENABLED", "") == "1":
                from jcloud_notification_outbox import claim_test
                allowed = claim_test(cur, req, uid, family)
                if not allowed:
                    # B2b: same authenticated proof, then a one-time event claim.
                    try:
                        from jcloud_notification_events import claim_event
                    except ModuleNotFoundError as exc:
                        if exc.name != "jcloud_notification_events":
                            raise
                    else:
                        event = claim_event(cur, req, uid, family)
                        if event is not None:
                            return {"display": True, "event": event}
            else:
                cur.execute("""UPDATE public.jcloud_push_tests SET claimed_at=CURRENT_TIMESTAMP
                    WHERE id=%s AND user_id=%s AND registration_id=%s AND claimed_at IS NULL
                    AND created_at > CURRENT_TIMESTAMP - INTERVAL '2 minutes' RETURNING id""",
                    (req.event_id, uid, req.registration_id))
                allowed = cur.fetchone() is not None
        return {"display": allowed}
