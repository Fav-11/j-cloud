"""B2b: automatic account events queued into the private B2a outbox.

Kinds today: payment_success, payment_review, cloud_save_done/failed,
laptop_online/offline, server_restarted, account_deletion, premium_ended.
Rules, for every one of them:
- Best-effort. A notification can NEVER block, delay or roll back the
  operation that caused it. Every write runs inside a SAVEPOINT on the
  caller's transaction, so a failure here undoes only the notification rows.
- Only called AFTER ownership is proven and the state change it reports
  has actually been applied.
- One outbox row per active, confirmed phone registration with a live phone
  session. Deterministic event ids make repeats a no-op (ON CONFLICT).
- Nothing sensitive is stored in the outbox or sent to Google. The phone
  learns the event kind only after an authenticated claim.
"""
from __future__ import annotations
import base64
import hashlib
import logging
import re
import threading
import time
from jcloud_notification_contracts import EVENT_KINDS, OPAQUE
from pydantic import BaseModel


# Request bodies live at module level: with "from __future__ import annotations"
# FastAPI resolves the endpoint annotation by name in this module. A class made
# inside install_*() cannot be found, so FastAPI treated the body as a required
# query value (every request -> 422) and /openapi.json failed (500).
class LaptopEvent(BaseModel):
    device_id: str
    job_id: str
    outcome: str


class LaptopPresence(BaseModel):
    device_id: str
    state: str


class LaptopRestart(BaseModel):
    device_id: str
    restart_id: str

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
# B2e: "payment received, but it's being reviewed".
# Called only when Paystack CONFIRMED a charge that the backend refused and
# recorded in paystack_rejected_payments. Alerts the account ONLY when the
# Paystack customer email equals that account's email, and only on the FIRST
# sighting of the reference (Paystack webhook retries never re-alert). The
# push stays generic: no amount, plan, reason or reference leaves the backend.
# ---------------------------------------------------------------------------
def enqueue_payment_review(cursor, user_id, reference, paystack_email):
    """Never raises. Returns how many phone notifications were queued."""
    try:
        if (type(user_id) is not int or user_id < 1 or not reference
                or not isinstance(paystack_email, str) or not paystack_email.strip()):
            return 0
        with cursor.connection.transaction():
            cursor.execute("SELECT email FROM public.users WHERE id=%s", (user_id,))
            row = cursor.fetchone()
            if row is None or str(row["email"] or "").strip().lower() != paystack_email.strip().lower():
                return 0
            cursor.execute("""SELECT COALESCE(SUM(attempts),0) AS seen
                FROM public.paystack_rejected_payments WHERE reference=%s""", (str(reference),))
            if int(cursor.fetchone()["seen"]) != 1:
                return 0
        return _enqueue(cursor, "payment_review", user_id, "paystack-review:" + str(reference))
    except Exception:
        # No reference, email or DB parameters in logs.
        logger.warning("Payment review notification was not queued for user_id=%s.", user_id)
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


def enqueue_server_restarted(cursor, user_id, device_id, restart_id):
    """Never raises. Source key is per laptop + restart, so retries dedupe."""
    try:
        return _enqueue(cursor, "server_restarted", user_id,
                        "restart:" + device_id + ":" + restart_id)
    except Exception:
        logger.warning("Restart notification was not queued for user_id=%s.", user_id)
        return 0


def enqueue_account_deletion(cursor, user_id, device_ids):
    """Never raises. Queues account_deletion notification for all active phones.
    Source key includes all device_ids so retries dedupe."""
    try:
        if not device_ids:
            return 0
        source_ref = "account_deletion:" + ":".join(sorted(device_ids))
        return _enqueue(cursor, "account_deletion", user_id, source_ref)
    except Exception:
        logger.warning("Account deletion notification was not queued for user_id=%s.", user_id)
        return 0


def enqueue_premium_ended(cursor, user_id, source_ref):
    """Never raises. Source key is per account + Premium term, so retries dedupe.

    Stage 3 / E-6: Premium (or the trial-equivalent access it granted) has
    ended and the account held an ACTIVE phone device row. The caller has
    already checked for that row, so this carries no extra query. The
    notification stays generic: the outbox holds the kind only, and the
    phone's wording is the client's to render.
    """
    try:
        return _enqueue(cursor, "premium_ended", user_id, source_ref)
    except Exception:
        logger.warning("Premium-ended notification was not queued for user_id=%s.", user_id)
        return 0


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

    # B2f: the laptop restarted its server and passed its health check.
    # Other paired phones get one generic notice; the laptop itself and the
    # triggering device keep their own in-app feedback. The payload carries
    # only {device_id, restart_id} - no reason, address or session data.
    @app.post("/api/v1/notifications/b2/laptop-restart", status_code=202)
    def laptop_restart(req: LaptopRestart, user=Depends(get_current_user)):
        if (DEVICE_ID.fullmatch(req.device_id) is None
                or JOB_ID.fullmatch(req.restart_id) is None):
            raise HTTPException(status_code=400, detail="Invalid laptop restart event.")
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
                queued = enqueue_server_restarted(
                    cur, uid, req.device_id, req.restart_id)
        return {"queued": queued}


# ---------------------------------------------------------------------------
# B2d: laptop online/offline alerts.
# The laptop checks in every 60 s with only {device_id, state}. A laptop that
# stays silent for 15 minutes gets ONE generic "offline" alert; when check-ins
# resume after that alert, ONE "back online" alert. A normal quit ("stopping")
# never alerts. At most 10 laptop alerts per account per UTC day: an offline
# alert is queued only if its back-online pair still fits under the limit.
# Laptops silent for over 2 hours are retired quietly (a late alert is noise).
# Nothing here can change a device, job, plan or usage.
# ---------------------------------------------------------------------------
OFFLINE_AFTER_MINUTES = 15
RETIRE_AFTER_MINUTES = 120
LAPTOP_ALERTS_PER_DAY = 10
PRESENCE_PER_HOUR = 240
PRESENCE_STATES = ("online", "stopping")
_TODAY = "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date"


def sweep_presence(get_db):
    """Run by the B2a dispatcher after a valid signed wake. Never raises.
    Returns how many silent laptops were marked."""
    try:
        from jcloud_notification_outbox import enabled, worker_key
        if not enabled() or worker_key() is None:
            return 0
        marked = 0
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""UPDATE jcloud_notify_private.laptop_presence
                    SET state='stopped', offline_alerted=false, updated_at=CURRENT_TIMESTAMP
                    WHERE device_id IN (SELECT device_id FROM jcloud_notify_private.laptop_presence
                        WHERE state='online'
                          AND last_heartbeat<CURRENT_TIMESTAMP-(%s * INTERVAL '1 minute')
                        LIMIT 256)""", (RETIRE_AFTER_MINUTES,))
                cur.execute("""SELECT p.device_id, p.user_id, p.offline_seq,
                        CASE WHEN p.alert_day=""" + _TODAY + """ THEN p.alerts_today ELSE 0 END AS used,
                        (d.device_id IS NOT NULL) AS active
                    FROM jcloud_notify_private.laptop_presence p
                    LEFT JOIN devices d ON d.device_id=p.device_id
                        AND d.user_id=p.user_id AND d.status='active'
                    WHERE p.state='online'
                      AND p.last_heartbeat<CURRENT_TIMESTAMP-(%s * INTERVAL '1 minute')
                    ORDER BY p.last_heartbeat LIMIT 50
                    FOR UPDATE OF p SKIP LOCKED""", (OFFLINE_AFTER_MINUTES,))
                for row in cur.fetchall():
                    seq = int(row["offline_seq"]) + 1
                    active = bool(row["active"])
                    queued = 0
                    if active and int(row["used"]) + 2 <= LAPTOP_ALERTS_PER_DAY:
                        try:
                            queued = _enqueue(cur, "laptop_offline", row["user_id"],
                                              "presence:%s:%d:offline" % (row["device_id"], seq))
                        except Exception:
                            queued = 0
                    alerted = queued > 0
                    cur.execute("""UPDATE jcloud_notify_private.laptop_presence SET
                        state=%s, offline_seq=%s, offline_alerted=%s,
                        alerts_today=CASE WHEN alert_day=""" + _TODAY + """ THEN alerts_today ELSE 0 END + %s,
                        alert_day=""" + _TODAY + """, updated_at=CURRENT_TIMESTAMP
                        WHERE device_id=%s""",
                        ("offline" if active else "stopped", seq, alerted,
                         1 if alerted else 0, row["device_id"]))
                    marked += 1
        return marked
    except Exception:
        logger.warning("Laptop presence sweep did not run.")
        return 0


def install_laptop_presence(app, get_current_user, get_db):
    from fastapi import Depends, HTTPException

    recent = {}
    lock = threading.Lock()

    def allow(uid):
        now = time.monotonic()
        with lock:
            hits = [t for t in recent.get(uid, ()) if now - t < 3600]
            if len(hits) >= PRESENCE_PER_HOUR:
                recent[uid] = hits
                return False
            hits.append(now)
            recent[uid] = hits
            return True

    @app.post("/api/v1/notifications/b2/laptop-presence", status_code=202)
    def laptop_presence(req: LaptopPresence, user=Depends(get_current_user)):
        if DEVICE_ID.fullmatch(req.device_id) is None or req.state not in PRESENCE_STATES:
            raise HTTPException(status_code=400, detail="Invalid laptop check-in.")
        uid = user.get("user_id") if isinstance(user, dict) else None
        if type(uid) is not int or uid < 1:
            raise HTTPException(status_code=401, detail="Not authenticated.")
        if not allow(uid):
            raise HTTPException(status_code=429, detail="Too many laptop check-ins.")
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
                cur.execute("""INSERT INTO jcloud_notify_private.laptop_presence
                    (device_id,user_id,state,last_heartbeat)
                    VALUES (%s,%s,'stopped',CURRENT_TIMESTAMP)
                    ON CONFLICT (device_id) DO NOTHING""", (req.device_id, uid))
                cur.execute("""SELECT user_id,state,offline_alerted,offline_seq
                    FROM jcloud_notify_private.laptop_presence
                    WHERE device_id=%s FOR UPDATE""", (req.device_id,))
                row = cur.fetchone()
                queued = 0
                if (req.state == "online" and row["user_id"] == uid
                        and row["state"] == "offline" and row["offline_alerted"]):
                    try:
                        queued = _enqueue(cur, "laptop_online", uid, "presence:%s:%d:online"
                                          % (req.device_id, int(row["offline_seq"])))
                    except Exception:
                        queued = 0
                cur.execute("""UPDATE jcloud_notify_private.laptop_presence SET
                    user_id=%s, state=%s, last_heartbeat=CURRENT_TIMESTAMP,
                    offline_alerted=false,
                    alerts_today=CASE WHEN alert_day=""" + _TODAY + """ THEN alerts_today ELSE 0 END + %s,
                    alert_day=""" + _TODAY + """, updated_at=CURRENT_TIMESTAMP
                    WHERE device_id=%s""",
                    (uid, "online" if req.state == "online" else "stopped",
                     1 if queued > 0 else 0, req.device_id))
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
