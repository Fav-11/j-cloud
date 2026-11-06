"""B2a: disabled-by-default durable PRIVATE TEST delivery.
No business-event producer, account mutations, startup DDL or resident timers.
Only the authenticated B1 test route can enqueue; signed ticks select due rows.
"""
from __future__ import annotations
import asyncio
from contextlib import contextmanager
import os
import secrets
import time
from jcloud_notification_contracts import PATH, OPAQUE, MAX_AGE, MAX_FUTURE, EVENT_KINDS, verify_wake, delivery_decision

FLAG = 'JCLOUD_B2_DURABLE_TESTS_ENABLED'
KEY = 'JCLOUD_NOTIFICATION_WORKER_KEY'
STATES = frozenset(('accepted','received','rejected','exhausted','expired','suppressed','retry'))


def enabled():
    return os.environ.get(FLAG, '') == '1'


def worker_key():
    value = os.environ.get(KEY, '')
    return value if OPAQUE.fullmatch(value) else None


def enqueue_test(cur, req, uid, family):
    """Use ONLY within the authenticated B1 INSERT transaction, never standalone.
    Stores no guard, phone refresh token or FCM token. INSERT errors roll back
    the B1 test too; do not silently fall back to a potentially duplicate send.
    """
    if not enabled() or worker_key() is None:
        raise RuntimeError('Durable test dispatcher is not configured')
    cur.execute('''INSERT INTO jcloud_notify_private.outbox
        (event_id,kind,user_id,registration_id,family_id,available_at,expires_at)
        VALUES (%s,'b1_test',%s,%s,%s,
            CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
            CURRENT_TIMESTAMP + INTERVAL '5 minutes')''',
        (req.event_id,uid,req.registration_id,family,15 if req.delayed else 0))


def claim_test(cur,req,uid,family):
    # Called only AFTER B1's JWT, live phone-family and registration-guard checks.
    # Ordinary B1 tests retain 2 minutes. Only an owned, durable B2a row extends
    # that individual test's claim window to its fixed five-minute expiry.
    cur.execute("""UPDATE public.jcloud_push_tests t SET claimed_at=CURRENT_TIMESTAMP
        WHERE t.id=%s AND t.user_id=%s AND t.registration_id=%s AND t.claimed_at IS NULL
          AND (t.created_at>CURRENT_TIMESTAMP - INTERVAL '2 minutes' OR EXISTS (
            SELECT 1 FROM jcloud_notify_private.outbox o WHERE o.event_id=t.id
              AND o.kind='b1_test' AND o.user_id=t.user_id
              AND o.registration_id=t.registration_id AND o.family_id=%s
              AND o.expires_at>CURRENT_TIMESTAMP)) RETURNING id""",
        (req.event_id,uid,req.registration_id,family))
    return cur.fetchone() is not None


class PgOutbox:
    def __init__(self,get_db):
        self.get_db=get_db

    @contextmanager
    def transaction(self):
        with self.get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '3s'")
                cur.execute("SET LOCAL statement_timeout = '5s'")
                yield cur

    def consume_nonce(self,proof):
        with self.transaction() as cur:
            cur.execute('''DELETE FROM jcloud_notify_private.wake_nonces WHERE nonce IN
                (SELECT nonce FROM jcloud_notify_private.wake_nonces
                 WHERE expires_at < CURRENT_TIMESTAMP LIMIT 256)''')
            cur.execute('''INSERT INTO jcloud_notify_private.wake_nonces(nonce,expires_at)
                SELECT %s,to_timestamp(%s)
                WHERE clock_timestamp() BETWEEN to_timestamp(%s) AND to_timestamp(%s)
                ON CONFLICT (nonce) DO NOTHING RETURNING nonce''',
                (proof.nonce,proof.retain_nonce_until,proof.timestamp-MAX_FUTURE,proof.timestamp+MAX_AGE))
            return cur.fetchone() is not None

    def claim(self):
        token=secrets.token_urlsafe(32)
        with self.transaction() as cur:
            cur.execute('''WITH candidate AS (
                SELECT event_id FROM jcloud_notify_private.outbox
                WHERE state IN ('queued','retry','sending') AND attempts < 8
                  AND available_at <= CURRENT_TIMESTAMP AND expires_at > CURRENT_TIMESTAMP
                  AND (lease_until IS NULL OR lease_until <= CURRENT_TIMESTAMP)
                ORDER BY available_at,event_id FOR UPDATE SKIP LOCKED LIMIT 1
            ) UPDATE jcloud_notify_private.outbox o SET state='sending',
                attempts=o.attempts+1,lease_token=%s,
                lease_until=CURRENT_TIMESTAMP + INTERVAL '90 seconds',
                updated_at=CURRENT_TIMESTAMP
                FROM candidate c WHERE o.event_id=c.event_id RETURNING o.*''',(token,))
            return cur.fetchone()

    def delivery(self,job):
        with self.transaction() as cur:
            # Fencing before send; another worker's lease must never be used.
            cur.execute('''SELECT event_id FROM jcloud_notify_private.outbox
                WHERE event_id=%s AND lease_token=%s AND lease_until>CURRENT_TIMESTAMP
                  AND state='sending' AND expires_at>CURRENT_TIMESTAMP FOR UPDATE''',
                (job['event_id'],job['lease_token']))
            if cur.fetchone() is None:
                return 'lost',None
            if job['kind'] in EVENT_KINDS:
                # B2b event: receipt lives on the outbox row itself (0005).
                cur.execute('''SELECT claimed_at FROM jcloud_notify_private.outbox
                    WHERE event_id=%s''',(job['event_id'],))
                if cur.fetchone()['claimed_at'] is not None:
                    return 'received',None
                # account_deletion notifications survive user deletion (user_id is NULL after delete).
                # Query by registration_id + family_id only since registration_id is PK.
                if job['kind'] == 'account_deletion':
                    cur.execute('''SELECT r.fcm_token FROM public.jcloud_push_registrations r
                        WHERE r.id=%s AND r.family_id=%s
                          AND r.state='active' AND r.fcm_token IS NOT NULL
                          AND EXISTS (SELECT 1 FROM public.phone_sessions p
                            WHERE p.family_id=r.family_id AND NOT p.revoked
                            AND p.expires_at>(CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))''',
                        (job['registration_id'],job['family_id']))
                else:
                    cur.execute('''SELECT r.fcm_token FROM public.jcloud_push_registrations r
                        WHERE r.id=%s AND r.user_id=%s AND r.family_id=%s
                          AND r.state='active' AND r.fcm_token IS NOT NULL
                          AND EXISTS (SELECT 1 FROM public.phone_sessions p
                            WHERE p.user_id=r.user_id AND p.family_id=r.family_id AND NOT p.revoked
                            AND p.expires_at>(CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))''',
                        (job['registration_id'],job['user_id'],job['family_id']))
                row=cur.fetchone()
                return ('send',row['fcm_token']) if row else ('suppressed',None)
            if job['kind'] != 'b1_test':
                return 'suppressed',None
            cur.execute('''SELECT claimed_at FROM public.jcloud_push_tests
                WHERE id=%s AND user_id=%s AND registration_id=%s
                  AND created_at>CURRENT_TIMESTAMP - INTERVAL '5 minutes' ''',
                (job['event_id'],job['user_id'],job['registration_id']))
            test=cur.fetchone()
            if test is None:
                return 'expired',None
            if test['claimed_at'] is not None:
                return 'received',None
            cur.execute('''SELECT r.fcm_token FROM public.jcloud_push_registrations r
                WHERE r.id=%s AND r.user_id=%s AND r.family_id=%s
                  AND r.state='active' AND r.fcm_token IS NOT NULL
                  AND EXISTS (SELECT 1 FROM public.phone_sessions p
                    WHERE p.user_id=r.user_id AND p.family_id=r.family_id AND NOT p.revoked
                    AND p.expires_at>(CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))''',
                (job['registration_id'],job['user_id'],job['family_id']))
            row=cur.fetchone()
            return ('send',row['fcm_token']) if row else ('suppressed',None)

    def finish(self,job,outcome=None,terminal=None):
        with self.transaction() as cur:
            cur.execute('''SELECT floor(extract(epoch FROM CURRENT_TIMESTAMP))::bigint AS now_epoch,
                floor(extract(epoch FROM expires_at))::bigint AS expiry_epoch
                FROM jcloud_notify_private.outbox
                WHERE event_id=%s AND lease_token=%s AND state='sending'
                  AND lease_until>CURRENT_TIMESTAMP FOR UPDATE''',
                (job['event_id'],job['lease_token']))
            clock=cur.fetchone()
            if clock is None:
                return 'lost'
            if job['kind'] in EVENT_KINDS:
                cur.execute('''SELECT claimed_at FROM jcloud_notify_private.outbox
                    WHERE event_id=%s''',(job['event_id'],))
            else:
                cur.execute('''SELECT claimed_at FROM public.jcloud_push_tests
                    WHERE id=%s AND user_id=%s AND registration_id=%s''',
                    (job['event_id'],job['user_id'],job['registration_id']))
            row=cur.fetchone()
            if row is not None and row['claimed_at'] is not None:
                state,delay='received',0
            elif terminal is not None:
                if terminal not in ('received','suppressed','expired'):
                    raise ValueError('Invalid terminal state')
                state,delay=terminal,0
            else:
                verdict=delivery_decision(outcome,job['attempts'],
                    now=int(clock['now_epoch']),expires_at=int(clock['expiry_epoch']))
                state,delay=verdict.state,verdict.retry_after_seconds or 0
            if state not in STATES:
                raise ValueError('Invalid outbox result')
            if outcome is not None and job['kind']=='b1_test':
                cur.execute('''UPDATE public.jcloud_push_tests SET send_status=%s
                    WHERE id=%s AND user_id=%s AND registration_id=%s''',
                    (outcome,job['event_id'],job['user_id'],job['registration_id']))
            cur.execute('''UPDATE jcloud_notify_private.outbox SET state=%s,
                last_status=COALESCE(%s,last_status),lease_token=NULL,lease_until=NULL,
                available_at=CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                updated_at=CURRENT_TIMESTAMP WHERE event_id=%s AND lease_token=%s''',
                (state,outcome,delay,job['event_id'],job['lease_token']))
            return state


def dispatch_one(store,proof,send):
    """One recipient per tick in B2a. Replay gate MUST commit before dequeue.
    Crash after provider acceptance can cause a later same-event retry; B1's
    authenticated atomic claim suppresses extra display attempts. Not exactly-once
    delivery, and receipt claim does not prove Android displayed an alert.
    """
    now=int(time.time())
    if proof.timestamp < now-MAX_AGE or proof.timestamp > now+MAX_FUTURE:
        return {'status':'expired_wake_ignored'}
    if not store.consume_nonce(proof):
        return {'status':'replay_ignored'}
    job=store.claim()
    if job is None:
        return {'status':'idle'}
    verdict,token=store.delivery(job)
    if verdict=='lost':
        return {'status':'lease_lost'}
    if verdict!='send':
        store.finish(job,terminal=verdict)
        return {'status':'processed'}
    try:
        # Events travel as one generic data kind; Google never sees the event type.
        wire='jcloud_b1_test' if job['kind']=='b1_test' else 'jcloud_event'
        outcome=send(token,job['registration_id'],wire,event_id=job['event_id'])
    except Exception:
        outcome='send_outcome_unknown'
    if outcome not in ('fcm_accepted','fcm_rejected','send_outcome_unknown','sender_unavailable'):
        outcome='send_outcome_unknown'
    store.finish(job,outcome=outcome)
    return {'status':'processed'}


def install_delivery_worker(app,get_db):
    from fastapi import HTTPException,Request
    globals()['Request']=Request

    async def bounded_body(request):
        size=0;parts=[]
        async for part in request.stream():
            size+=len(part)
            if size>2:
                raise ValueError('Unexpected body')
            parts.append(part)
        return b''.join(parts)

    @app.post(PATH)
    async def dispatch(request: Request):
        if not enabled() or worker_key() is None:
            raise HTTPException(status_code=503,detail='Notification dispatcher is disabled.')
        names=('x-jcloud-worker-timestamp','x-jcloud-worker-nonce','x-jcloud-worker-signature')
        if request.url.query or any(len(request.headers.getlist(name))!=1 for name in names):
            raise HTTPException(status_code=401,detail='Worker request refused.')
        timestamp,nonce,signature=(request.headers[name] for name in names)
        proof=verify_wake(worker_key(),timestamp,nonce,signature,now=int(time.time()))
        if proof is None:
            raise HTTPException(status_code=401,detail='Worker request refused.')
        try:
            body=await asyncio.wait_for(bounded_body(request),timeout=2)
            if body!=b'{}':
                raise ValueError('Unexpected body')
        except Exception:
            raise HTTPException(status_code=400,detail='Worker request refused.') from None
        # B2d: mark silent laptops offline first (queues at most one alert each).
        # Separate and best-effort: a sweep problem never blocks delivery.
        try:
            from jcloud_notification_events import sweep_presence
            await asyncio.to_thread(sweep_presence,get_db)
        except Exception:
            pass
        try:
            # Lazy import preserves startup and keeps existing B1 provider behavior.
            from jcloud_push_b1 import send_data
            return await asyncio.to_thread(dispatch_one,PgOutbox(get_db),proof,send_data)
        except Exception:
            # Never log DB parameters, provider bodies, signatures or key material.
            raise HTTPException(status_code=503,detail='Notification dispatcher is unavailable.') from None
