"""Resumable pairing recovery records; contains no raw credentials.

Down revision: 0013. Execute upgrade/downgrade only through the approved backup
and disposable-local-database procedures. Downgrade removes only this schema's
four recovery tables and then the empty schema after object-identity guards.
"""
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

STEPS = "('online_device_registered','local_user_resolved','old_local_device_sessions_revoked','local_pairing_record_saved','online_refresh_session_created','online_refresh_token_stored','local_device_ownership_transferred','local_phone_session_issued','attempt_completed')"


def _secure(table):
    op.execute(f"ALTER TABLE jcloud_recovery.{table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"REVOKE ALL ON TABLE jcloud_recovery.{table} FROM PUBLIC,anon,authenticated")


def upgrade():
    op.execute("""
    DO $$
    BEGIN
        IF to_regclass('public.users') IS NULL THEN
            RAISE EXCEPTION 'Stopped: public.users is required';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='jcloud_recovery') THEN
            RAISE EXCEPTION 'Stopped: jcloud_recovery already exists; inspect before applying 0014';
        END IF;
    END $$
    """)
    op.execute("CREATE SCHEMA jcloud_recovery")
    op.execute("""
    CREATE TABLE jcloud_recovery.attempts (
        id UUID PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        laptop_device_id TEXT NOT NULL,
        phone_device_id TEXT NOT NULL,
        phone_secret_hash TEXT NOT NULL,
        verifier_version SMALLINT NOT NULL DEFAULT 1,
        pairing_session_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','completed','cancelled','expired','invalid')),
        ended_at TIMESTAMPTZ,
        ended_by TEXT,
        version INTEGER NOT NULL DEFAULT 1,
        initial_work_token_hash TEXT,
        initial_work_expires_at TIMESTAMPTZ,
        UNIQUE (laptop_device_id,pairing_session_id),
        CHECK (expires_at > created_at),
        CHECK ((state='pending')=(ended_at IS NULL))
    )""")
    op.execute("CREATE UNIQUE INDEX recovery_one_pending_laptop ON jcloud_recovery.attempts(laptop_device_id) WHERE state='pending'")
    op.execute("CREATE INDEX recovery_attempt_user_state ON jcloud_recovery.attempts(user_id,state)")
    op.execute("CREATE INDEX recovery_attempt_expiry ON jcloud_recovery.attempts(expires_at)")
    op.execute("CREATE INDEX recovery_attempt_laptop_state ON jcloud_recovery.attempts(laptop_device_id,state)")
    op.execute(f"""
    CREATE TABLE jcloud_recovery.attempt_steps (
        attempt_id UUID NOT NULL REFERENCES jcloud_recovery.attempts(id) ON DELETE CASCADE,
        step TEXT NOT NULL CHECK (step IN {STEPS}),
        state TEXT NOT NULL DEFAULT 'not_started' CHECK (state IN ('not_started','intent','completed','unknown')),
        generation INTEGER NOT NULL DEFAULT 0,
        current_key UUID NOT NULL,
        intent_at TIMESTAMPTZ,
        completed_at TIMESTAMPTZ,
        evidence JSONB,
        PRIMARY KEY (attempt_id,step),
        CHECK (state<>'completed' OR completed_at IS NOT NULL)
    )""")
    op.execute("""
    CREATE TABLE jcloud_recovery.step_keys (
        attempt_id UUID NOT NULL,
        step TEXT NOT NULL,
        key UUID NOT NULL,
        outcome JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (attempt_id,step,key),
        FOREIGN KEY (attempt_id,step) REFERENCES jcloud_recovery.attempt_steps(attempt_id,step) ON DELETE CASCADE
    )""")
    op.execute("""
    CREATE TABLE jcloud_recovery.resume_tickets (
        id UUID PRIMARY KEY,
        attempt_id UUID NOT NULL REFERENCES jcloud_recovery.attempts(id) ON DELETE CASCADE,
        ticket_hash TEXT NOT NULL UNIQUE,
        issued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL,
        claimed_at TIMESTAMPTZ,
        claimed_by_device_id TEXT,
        work_token_hash TEXT,
        work_expires_at TIMESTAMPTZ,
        ended_at TIMESTAMPTZ
    )""")
    op.execute("CREATE UNIQUE INDEX recovery_one_active_ticket ON jcloud_recovery.resume_tickets(attempt_id) WHERE ended_at IS NULL")
    op.execute("CREATE INDEX recovery_ticket_attempt_active ON jcloud_recovery.resume_tickets(attempt_id,ended_at)")
    for table in ("attempts", "attempt_steps", "step_keys", "resume_tickets"):
        _secure(table)


def downgrade():
    # These guards deliberately stop rather than dropping an unexpected schema.
    op.execute("""
    DO $$
    DECLARE expected text[] := ARRAY['attempts','attempt_steps','step_keys','resume_tickets'];
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='jcloud_recovery' AND c.relkind IN ('r','v','m','S')
              AND c.relname<>ALL(expected)) THEN
            RAISE EXCEPTION 'Stopped: unexpected object in jcloud_recovery';
        END IF;
        IF to_regclass('jcloud_recovery.attempts') IS NULL
           OR to_regclass('jcloud_recovery.attempt_steps') IS NULL
           OR to_regclass('jcloud_recovery.step_keys') IS NULL
           OR to_regclass('jcloud_recovery.resume_tickets') IS NULL THEN
            RAISE EXCEPTION 'Stopped: expected 0014 recovery tables are missing';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
            WHERE table_schema='jcloud_recovery' AND table_name='attempts'
              AND column_name='phone_secret_hash')
           OR NOT EXISTS (SELECT 1 FROM information_schema.columns
            WHERE table_schema='jcloud_recovery' AND table_name='attempt_steps'
              AND column_name='current_key') THEN
            RAISE EXCEPTION 'Stopped: recovery table identity does not match 0014';
        END IF;
    END $$
    """)
    for table in ("resume_tickets", "step_keys", "attempt_steps", "attempts"):
        op.execute(f"DROP TABLE jcloud_recovery.{table}")
    op.execute("DROP SCHEMA jcloud_recovery")
