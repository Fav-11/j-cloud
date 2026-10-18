"""B2d: laptop online/offline alerts.

Adds ONE private table jcloud_notify_private.laptop_presence (laptop id, owner,
online/offline/stopped, last check-in, daily alert count). Allows the outbox
kinds 'laptop_offline' and 'laptop_online'. Re-creates wake_due() with exactly
the 0004 body plus one extra wake reason: an online laptop silent for 15-120
minutes. No cron job, secret, extension, grant or data backfill. RLS on and
anon/authenticated revoked (re-asserted below).
Down revision: 0006. Owner applies through the existing backup gate.
"""
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None

GUARD_SQL = """DO $$
DECLARE rule text; body text;
BEGIN
    IF to_regclass('jcloud_notify_private.outbox') IS NULL THEN
        RAISE EXCEPTION 'Stopped: outbox is missing';
    END IF;
    IF to_regclass('jcloud_notify_private.laptop_presence') IS NOT NULL THEN
        RAISE EXCEPTION 'Stopped: laptop_presence already exists; inspect before replacing';
    END IF;
    SELECT pg_get_constraintdef(c.oid) INTO rule FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c';
    IF rule IS NULL OR position('cloud_save_failed' IN rule)=0 THEN
        RAISE EXCEPTION 'Stopped: expected 0006 outbox_kind_check not found; inspect before changing';
    END IF;
    IF position('laptop_' IN rule)>0 THEN
        RAISE EXCEPTION 'Stopped: laptop kinds already allowed; inspect before changing';
    END IF;
    SELECT p.prosrc INTO body FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='jcloud_notify_private' AND p.proname='wake_due';
    IF body IS NULL OR position('Do not wake idle app replicas' IN body)=0
       OR position('laptop_presence' IN body)>0 THEN
        RAISE EXCEPTION 'Stopped: wake_due() is not the 0004 version; inspect before changing';
    END IF;
    IF to_regclass('public.users') IS NULL THEN
        RAISE EXCEPTION 'Stopped: users table missing';
    END IF;
END $$"""

# The 0004 function, unchanged (used by downgrade).
WAKE_0004_SQL = """CREATE OR REPLACE FUNCTION jcloud_notify_private.wake_due()
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    secret_value text;
    stamp text;
    nonce_value text;
    canonical_value text;
    signature_value text;
BEGIN
    -- Maintenance is bounded and applies ONLY to this private notification schema.
    UPDATE jcloud_notify_private.outbox SET
        state=CASE WHEN expires_at<=CURRENT_TIMESTAMP THEN 'expired' ELSE 'exhausted' END,
        lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP
    WHERE event_id IN (SELECT event_id FROM jcloud_notify_private.outbox
        WHERE state IN ('queued','retry','sending')
          AND (lease_until IS NULL OR lease_until<=CURRENT_TIMESTAMP)
          AND (expires_at<=CURRENT_TIMESTAMP OR attempts>=8) LIMIT 256);
    DELETE FROM jcloud_notify_private.outbox WHERE event_id IN
        (SELECT event_id FROM jcloud_notify_private.outbox
         WHERE state NOT IN ('queued','retry','sending')
           AND created_at<CURRENT_TIMESTAMP-INTERVAL '7 days' LIMIT 256);
    DELETE FROM jcloud_notify_private.wake_nonces WHERE nonce IN
        (SELECT nonce FROM jcloud_notify_private.wake_nonces
         WHERE expires_at<CURRENT_TIMESTAMP LIMIT 256);
    IF NOT EXISTS (SELECT 1 FROM jcloud_notify_private.outbox
        WHERE state IN ('queued','retry','sending') AND attempts<8
          AND available_at<=CURRENT_TIMESTAMP AND expires_at>CURRENT_TIMESTAMP
          AND (lease_until IS NULL OR lease_until<=CURRENT_TIMESTAMP)) THEN
        RETURN NULL; -- Do not wake idle app replicas.
    END IF;
    SELECT decrypted_secret INTO STRICT secret_value FROM vault.decrypted_secrets
        WHERE name='jcloud_notification_worker_hmac_v1';
    IF secret_value IS NULL OR secret_value !~ '^[A-Za-z0-9_-]{43}$' THEN
        RAISE EXCEPTION 'Notification scheduler credential is not configured';
    END IF;
    stamp=floor(extract(epoch FROM clock_timestamp()))::bigint::text;
    nonce_value=rtrim(translate(encode(extensions.gen_random_bytes(32),'base64'),'+/','-_'),'=');
    canonical_value='jcloud-notification-worker-v1' || E'\nPOST\n' ||
        'https://j-cloud-online.fastapicloud.dev' || E'\n' ||
        '/api/v1/notifications/b2/dispatch' || E'\n' || stamp || E'\n' ||
        nonce_value || E'\n' || encode(extensions.digest(convert_to('{}','UTF8'),'sha256'),'hex');
    signature_value=encode(extensions.hmac(convert_to(canonical_value,'UTF8'),
        convert_to(secret_value,'UTF8'),'sha256'),'hex');
    RETURN net.http_post(
        url:='https://j-cloud-online.fastapicloud.dev/api/v1/notifications/b2/dispatch',
        body:='{}'::jsonb,params:='{}'::jsonb,
        headers:=jsonb_build_object('Content-Type','application/json',
            'X-JCloud-Worker-Timestamp',stamp,'X-JCloud-Worker-Nonce',nonce_value,
            'X-JCloud-Worker-Signature',signature_value),
        timeout_milliseconds:=90000);
END $$"""

# Same as 0004 plus one wake reason (silent online laptop, 15-120 minutes).
WAKE_0007_SQL = """CREATE OR REPLACE FUNCTION jcloud_notify_private.wake_due()
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    secret_value text;
    stamp text;
    nonce_value text;
    canonical_value text;
    signature_value text;
BEGIN
    -- Maintenance is bounded and applies ONLY to this private notification schema.
    UPDATE jcloud_notify_private.outbox SET
        state=CASE WHEN expires_at<=CURRENT_TIMESTAMP THEN 'expired' ELSE 'exhausted' END,
        lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP
    WHERE event_id IN (SELECT event_id FROM jcloud_notify_private.outbox
        WHERE state IN ('queued','retry','sending')
          AND (lease_until IS NULL OR lease_until<=CURRENT_TIMESTAMP)
          AND (expires_at<=CURRENT_TIMESTAMP OR attempts>=8) LIMIT 256);
    DELETE FROM jcloud_notify_private.outbox WHERE event_id IN
        (SELECT event_id FROM jcloud_notify_private.outbox
         WHERE state NOT IN ('queued','retry','sending')
           AND created_at<CURRENT_TIMESTAMP-INTERVAL '7 days' LIMIT 256);
    DELETE FROM jcloud_notify_private.wake_nonces WHERE nonce IN
        (SELECT nonce FROM jcloud_notify_private.wake_nonces
         WHERE expires_at<CURRENT_TIMESTAMP LIMIT 256);
    IF NOT EXISTS (SELECT 1 FROM jcloud_notify_private.outbox
        WHERE state IN ('queued','retry','sending') AND attempts<8
          AND available_at<=CURRENT_TIMESTAMP AND expires_at>CURRENT_TIMESTAMP
          AND (lease_until IS NULL OR lease_until<=CURRENT_TIMESTAMP))
       AND NOT EXISTS (SELECT 1 FROM jcloud_notify_private.laptop_presence
        WHERE state='online'
          AND last_heartbeat<CURRENT_TIMESTAMP-INTERVAL '15 minutes'
          AND last_heartbeat>=CURRENT_TIMESTAMP-INTERVAL '120 minutes') THEN
        RETURN NULL; -- Do not wake idle app replicas.
    END IF;
    SELECT decrypted_secret INTO STRICT secret_value FROM vault.decrypted_secrets
        WHERE name='jcloud_notification_worker_hmac_v1';
    IF secret_value IS NULL OR secret_value !~ '^[A-Za-z0-9_-]{43}$' THEN
        RAISE EXCEPTION 'Notification scheduler credential is not configured';
    END IF;
    stamp=floor(extract(epoch FROM clock_timestamp()))::bigint::text;
    nonce_value=rtrim(translate(encode(extensions.gen_random_bytes(32),'base64'),'+/','-_'),'=');
    canonical_value='jcloud-notification-worker-v1' || E'\nPOST\n' ||
        'https://j-cloud-online.fastapicloud.dev' || E'\n' ||
        '/api/v1/notifications/b2/dispatch' || E'\n' || stamp || E'\n' ||
        nonce_value || E'\n' || encode(extensions.digest(convert_to('{}','UTF8'),'sha256'),'hex');
    signature_value=encode(extensions.hmac(convert_to(canonical_value,'UTF8'),
        convert_to(secret_value,'UTF8'),'sha256'),'hex');
    RETURN net.http_post(
        url:='https://j-cloud-online.fastapicloud.dev/api/v1/notifications/b2/dispatch',
        body:='{}'::jsonb,params:='{}'::jsonb,
        headers:=jsonb_build_object('Content-Type','application/json',
            'X-JCloud-Worker-Timestamp',stamp,'X-JCloud-Worker-Nonce',nonce_value,
            'X-JCloud-Worker-Signature',signature_value),
        timeout_milliseconds:=90000);
END $$"""


def upgrade():
    op.execute(GUARD_SQL)
    op.execute("""CREATE TABLE jcloud_notify_private.laptop_presence (
        device_id TEXT PRIMARY KEY CHECK (device_id ~ '^[A-Za-z0-9._:-]{1,128}$'),
        user_id BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK (state IN ('online','offline','stopped')),
        last_heartbeat TIMESTAMPTZ NOT NULL,
        offline_alerted BOOLEAN NOT NULL DEFAULT false,
        offline_seq INTEGER NOT NULL DEFAULT 0 CHECK (offline_seq>=0),
        alert_day DATE,
        alerts_today INTEGER NOT NULL DEFAULT 0 CHECK (alerts_today BETWEEN 0 AND 1000),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    op.execute("""CREATE INDEX jcloud_presence_silent ON jcloud_notify_private.laptop_presence(last_heartbeat)
        WHERE state='online'""")
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check
        CHECK (kind IN ('b1_test','payment_success','cloud_save_done','cloud_save_failed',
                        'laptop_offline','laptop_online'))""")
    op.execute(WAKE_0007_SQL)
    for table in ('outbox', 'laptop_presence'):
        op.execute(f'ALTER TABLE jcloud_notify_private.{table} ENABLE ROW LEVEL SECURITY')
        op.execute(f'REVOKE ALL ON TABLE jcloud_notify_private.{table} FROM PUBLIC,anon,authenticated')
    op.execute('REVOKE ALL ON FUNCTION jcloud_notify_private.wake_due() FROM PUBLIC,anon,authenticated')


def downgrade():
    op.execute(WAKE_0004_SQL)
    op.execute('REVOKE ALL ON FUNCTION jcloud_notify_private.wake_due() FROM PUBLIC,anon,authenticated')
    # Laptop rows cannot satisfy the 0006 CHECK; remove them first (notifications only).
    op.execute("DELETE FROM jcloud_notify_private.outbox WHERE kind IN ('laptop_offline','laptop_online')")
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check
        CHECK (kind IN ('b1_test','payment_success','cloud_save_done','cloud_save_failed'))""")
    op.execute('DROP TABLE jcloud_notify_private.laptop_presence')
