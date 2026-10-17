"""Private B2a delivery outbox and conditional signed-wakeup function.
Installs NO cron job, secret, extension, event backfill or automatic DDL hook.
Down revision: deployed B1 / 0003. Owner applies through the existing backup gate.
"""
from alembic import op
revision='0004'
down_revision='0003'
branch_labels=None
depends_on=None

GUARD_SQL="""DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='jcloud_notify_private') THEN
        RAISE EXCEPTION 'Stopped: B2 private schema already exists; inspect before replacing';
    END IF;
    IF (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname IN ('jcloud_push_registrations','jcloud_push_tests')
        AND pg_get_userbyid(c.relowner)=current_user) <> 2 THEN
        RAISE EXCEPTION 'Stopped: use the existing B1 table owner';
    END IF;
    IF to_regprocedure('net.http_post(text,jsonb,jsonb,jsonb,integer)') IS NULL
       OR to_regprocedure('extensions.hmac(bytea,bytea,text)') IS NULL
       OR to_regprocedure('extensions.digest(bytea,text)') IS NULL
       OR to_regprocedure('extensions.gen_random_bytes(integer)') IS NULL
       OR to_regclass('vault.decrypted_secrets') IS NULL THEN
        RAISE EXCEPTION 'Stopped: expected scheduler/crypto/Vault dependencies missing';
    END IF;
END $$"""

WAKE_SQL="""CREATE FUNCTION jcloud_notify_private.wake_due()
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


def upgrade():
    op.execute(GUARD_SQL)
    op.execute('CREATE SCHEMA jcloud_notify_private')
    op.execute('REVOKE ALL ON SCHEMA jcloud_notify_private FROM PUBLIC,anon,authenticated')
    op.execute("""CREATE TABLE jcloud_notify_private.outbox (
        event_id TEXT PRIMARY KEY CHECK (event_id ~ '^[A-Za-z0-9_-]{43}$'),
        kind TEXT NOT NULL CHECK (kind='b1_test'),
        user_id BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        registration_id TEXT NOT NULL REFERENCES public.jcloud_push_registrations(id) ON DELETE CASCADE,
        family_id TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN
          ('queued','retry','sending','accepted','received','rejected','exhausted','expired','suppressed')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 8),
        available_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMPTZ NOT NULL,
        lease_token TEXT CHECK (lease_token IS NULL OR lease_token ~ '^[A-Za-z0-9_-]{43}$'),
        lease_until TIMESTAMPTZ,
        last_status TEXT CHECK (last_status IS NULL OR last_status IN
          ('fcm_accepted','fcm_rejected','send_outcome_unknown','sender_unavailable')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK (expires_at>created_at),
        CHECK ((state='sending' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
          OR (state<>'sending' AND lease_token IS NULL AND lease_until IS NULL))
    )""")
    op.execute("""CREATE INDEX jcloud_notify_due ON jcloud_notify_private.outbox(available_at,event_id)
        WHERE state IN ('queued','retry','sending')""")
    op.execute("""CREATE TABLE jcloud_notify_private.wake_nonces (
        nonce TEXT PRIMARY KEY CHECK (nonce ~ '^[A-Za-z0-9_-]{43}$'),
        expires_at TIMESTAMPTZ NOT NULL
    )""")
    op.execute('CREATE INDEX jcloud_notify_nonce_age ON jcloud_notify_private.wake_nonces(expires_at)')
    for table in ('outbox','wake_nonces'):
        op.execute(f'ALTER TABLE jcloud_notify_private.{table} ENABLE ROW LEVEL SECURITY')
        op.execute(f'REVOKE ALL ON TABLE jcloud_notify_private.{table} FROM PUBLIC,anon,authenticated')
    op.execute(WAKE_SQL)
    op.execute('REVOKE ALL ON FUNCTION jcloud_notify_private.wake_due() FROM PUBLIC,anon,authenticated')


def downgrade():
    # Never leave an active job pointing to removed schema/functions.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM cron.job WHERE command LIKE '%jcloud_notify_private%') THEN
            RAISE EXCEPTION 'Stop: unschedule B2 notification cron jobs before downgrade';
        END IF;
    END $$""")
    op.execute('DROP FUNCTION jcloud_notify_private.wake_due()')
    op.execute('DROP TABLE jcloud_notify_private.wake_nonces')
    op.execute('DROP TABLE jcloud_notify_private.outbox')
    op.execute('DROP SCHEMA jcloud_notify_private')
