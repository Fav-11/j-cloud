"""B2b: automatic account events queued into the private B2a outbox.

First event: payment_success only. Rules:
- Best-effort. A notification can NEVER block, delay or roll back a payment.
  Every write runs inside a SAVEPOINT on the caller's payment transaction, so
  a failure here undoes only the notification rows.
- Only called AFTER ownership is proven (Paystack email == account email)
  and the entitlement was applied for the first time.
- One outbox row per active, confirmed phone registration with a live phone
  session. Deterministic event ids make repeats a no-op (ON CONFLICT).
- Nothing about the payment (amount, plan, reference) is stored in the
  outbox or sent to Google. The phone learns the event kind only after an
  authenticated claim.
"""
from __future__ import annotations
import base64
import hashlib
import logging
import re
import threading
import time
from jcloud_notification_contracts import EVENT_KINDS, OPAQUE

logger = logging.getLogger("jcloud.notifications")
MAX_PHONES = 10
EVENT_LIFETIME_MINUTES = 60


def event_id(kind, source_ref, registration_id):
    """43-char opaque id; stable for (kind, source, phone) so repeats dedupe."""
    if kind not in EVENT_KINDS or not isinstance(source_ref, str) or not source_ref:
        raise ValueError("Invalid event source")
    if not isinstance(registration_id, str) or OPAQUE.fullmatch(registration_id) is None:
        raise ValueError("Invalid registration")
    raw = ("jcloud-event-v1\n" + kind + "\n" + source_ref + "\n" + registration_id).encode("utf-8")
    value = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")
    if OPAQUE.fullmatch(value) is None:
        raise ValueError("Invalid event id")
    return value


def _enqueue(cursor, kind, user_id, source_ref):
    from jcloud_notification_outbox import enabled, worker_key
    if not enabled() or worker_key() is None:
        return 0
    if type(user_id) is not int or user_id < 1:
        return 0
    queued = 0
    # SAVEPOINT on the caller's transaction (psycopg 3 nested transaction).
    with cursor.connection.transaction():
        cursor.execute("""SELECT r.id, r.family_id FROM public.jcloud_push_registrations r
            WHERE r.user_id=%s AND r.state='active' AND r.fcm_token IS NOT NULL
              AND EXISTS (SELECT 1 FROM public.phone_sessions p
                WHERE p.user_id=r.user_id AND p.family_id=r.family_id AND NOT p.revoked
                AND p.expires_at>(CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))
            ORDER BY r.created_at DESC LIMIT %s""", (user_id, MAX_PHONES))
        rows = cursor.fetchall()
        for row in rows:
            cursor.execute("""INSERT INTO jcloud_notify_private.outbox
                (event_id,kind,user_id,registration_id,family_id,available_at,expires_at)
                VALUES (%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,
                    CURRENT_TIMESTAMP + (%s * INTERVAL '1 minute'))
                ON CONFLICT (event_id) DO NOTHING""",
                (event_id(kind, source_ref, row["id"]), kind, user_id, row["id"],
                 row["family_id"], EVENT_LIFETIME_MINUTES))
            queued += max(cursor.rowcount, 0)
    return queued


def enqueue_payment_success(cursor, user_id, reference):
    """Never raises. Returns how many phone notifications were queued."""
    try:
        return _enqueue(cursor, "payment_success", user_id, "paystack:" + str(reference))
    except Exception:
        # No reference, token or DB parameters in logs.
        logger.warning("Payment notification was not queued for user_id=%s.", user_id)
        return 0


# ---------------------------------------------------------------------------
# B2c: laptop-reported cloud-save outcomes.
# The laptop (server.py) reports only {device_id, job_id, outcome}. No file
# name, path, provider or upload URL reaches this backend, the outbox or Google.
# Trust: the report is authenticated as the account owner, and the laptop must
# be an ACTIVE device of that same account. Worst case a user triggers a generic
# notice on their own phones; it never changes a job, plan or usage.
# ---------------------------------------------------------------------------
CLOUD_SAVE_KINDS = {"done": "cloud_save_done", "failed": "cloud_save_failed"}
JOB_ID = re.compile(r"[0-9a-f]{32}\Z")
DEVICE_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
LAPTOP_EVENTS_PER_HOUR = 120


def enqueue_cloud_save(cursor, user_id, device_id, job_id, outcome):
    """Never raises. Source key is per laptop + job, so laptop retries dedupe."""
    try:
        return _enqueue(cursor, CLOUD_SAVE_KINDS[outcome], user_id,
                        "export:" + device_id + ":" + job_id)
    except Exception:
        logger.warning("Cloud-save notification was not queued for user_id=%s.", user_id)
        return 0


def install_laptop_events(app, get_current_user, get_db):
    from fastapi import Depends, HTTPException
    from pydantic import BaseModel

    class LaptopEvent(BaseModel):
        device_id: str
        job_id: str
        outcome: str

    recent = {}
    lock = threading.Lock()

    def allow(uid):
        now = time.monotonic()
        with lock:
            hits = [t for t in recent.get(uid, ()) if now - t < 3600]
            if len(hits) >= LAPTOP_EVENTS_PER_HOUR:
                recent[uid] = hits
                return False
            hits.append(now)
            recent[uid] = hits
            return True

    @app.post("/api/v1/notifications/b2/laptop-event", status_code=202)
    def laptop_event(req: LaptopEvent, user=Depends(get_current_user)):
        if (DEVICE_ID.fullmatch(req.device_id) is None
                or JOB_ID.fullmatch(req.job_id) is None
                or req.outcome not in CLOUD_SAVE_KINDS):
            raise HTTPException(status_code=400, detail="Invalid laptop event.")
        uid = user.get("user_id") if isinstance(user, dict) else None
        if type(uid) is not int or uid < 1:
            raise HTTPException(status_code=401, detail="Not authenticated.")
        if not allow(uid):
            raise HTTPException(status_code=429, detail="Too many laptop events.")
        from jcloud_notification_outbox import enabled, worker_key
        if not enabled() or worker_key() is None:
            return {"queued": 0}
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT 1 FROM devices
                    WHERE device_id=%s AND user_id=%s AND status='active'""",
                    (req.device_id, uid))
                if cur.fetchone() is None:
                    raise HTTPException(status_code=403,
                                        detail="This laptop is not active on this account.")
                queued = enqueue_cloud_save(cur, uid, req.device_id, req.job_id, req.outcome)
        return {"queued": queued}


def claim_event(cur, req, uid, family):
    """Called ONLY from B1's claim route AFTER its JWT, live phone-session and
    registration-guard checks. Returns the event kind once, else None."""
    cur.execute("""UPDATE jcloud_notify_private.outbox SET claimed_at=CURRENT_TIMESTAMP,
            updated_at=CURRENT_TIMESTAMP
        WHERE event_id=%s AND user_id=%s AND registration_id=%s AND family_id=%s
          AND kind<>'b1_test' AND claimed_at IS NULL AND expires_at>CURRENT_TIMESTAMP
        RETURNING kind""", (req.event_id, uid, req.registration_id, family))
    row = cur.fetchone()
    return row["kind"] if row and row["kind"] in EVENT_KINDS else None
