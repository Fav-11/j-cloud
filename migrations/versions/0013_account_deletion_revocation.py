"""Account deletion: explicit device revocation and durable revocation events.

Down revision: 0012. Owner applies through the existing backup gate.

Changes:
1. Adds 'account_deletion' to outbox_kind_check in jcloud_notify_private.outbox.
2. Creates jcloud_notify_private.revocation_events: a durable, append-only log of
   device/account revocations that SURVIVES user deletion (no FK to users).
   This is the authoritative source for the relay revocation poller and any
   late-arriving notification workers.
3. Removes ON DELETE CASCADE from outbox.user_id FK so that account_deletion
   notifications survive user deletion and can be delivered.
4. Adds indexes for efficient revocation lookup by device_id and timestamp.
5. No cron, no extension, no secret, no grant changes, no backfill.
"""
from alembic import op

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None

OLD_KINDS = ("('b1_test','payment_success','cloud_save_done','cloud_save_failed',"
             "'laptop_offline','laptop_online','payment_review','server_restarted')")
NEW_KINDS = ("('b1_test','payment_success','cloud_save_done','cloud_save_failed',"
             "'laptop_offline','laptop_online','payment_review','server_restarted','account_deletion')")

GUARD_SQL = """DO $$
DECLARE rule text;
BEGIN
    SELECT pg_get_constraintdef(c.oid) INTO rule FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c';
    IF rule IS NULL OR position('server_restarted' IN rule)=0 THEN
        RAISE EXCEPTION 'Stopped: expected 0012 outbox_kind_check not found; inspect before changing';
    END IF;
    IF position('account_deletion' IN rule)>0 THEN
        RAISE EXCEPTION 'Stopped: account_deletion already allowed; inspect before changing';
    END IF;
END $$"""

REVOCATION_EVENTS_SQL = """
CREATE TABLE IF NOT EXISTS jcloud_notify_private.revocation_events (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    device_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('device_revoked', 'account_deleted')),
    reason TEXT,
    revoked_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source_ref TEXT
);
CREATE INDEX IF NOT EXISTS revocation_events_user_id ON jcloud_notify_private.revocation_events (user_id);
CREATE INDEX IF NOT EXISTS revocation_events_device_id ON jcloud_notify_private.revocation_events (device_id);
CREATE INDEX IF NOT EXISTS revocation_events_revoked_at ON jcloud_notify_private.revocation_events (revoked_at);
ALTER TABLE jcloud_notify_private.revocation_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE jcloud_notify_private.revocation_events FROM PUBLIC,anon,authenticated;
"""

def _secure():
    op.execute('ALTER TABLE jcloud_notify_private.outbox ENABLE ROW LEVEL SECURITY')
    op.execute('REVOKE ALL ON TABLE jcloud_notify_private.outbox FROM PUBLIC,anon,authenticated')

def upgrade():
    op.execute(GUARD_SQL)
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute('ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check CHECK (kind IN ' + NEW_KINDS + ')')
    # Remove ON DELETE CASCADE from user_id FK so account_deletion notifications survive
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT IF EXISTS outbox_user_id_fkey')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox
        ADD CONSTRAINT outbox_user_id_fkey
        FOREIGN KEY (user_id) REFERENCES public.users(id)
        ON DELETE SET NULL""")
    op.execute('ALTER TABLE jcloud_notify_private.outbox ALTER COLUMN user_id DROP NOT NULL')
    op.execute(REVOCATION_EVENTS_SQL)
    _secure()

def downgrade():
    # account_deletion rows cannot satisfy the 0012 CHECK; remove them first
    op.execute("DELETE FROM jcloud_notify_private.outbox WHERE kind='account_deletion'")
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute('ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check CHECK (kind IN ' + OLD_KINDS + ')')
    # Restore original FK with ON DELETE CASCADE
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT IF EXISTS outbox_user_id_fkey')
    op.execute('ALTER TABLE jcloud_notify_private.outbox ALTER COLUMN user_id SET NOT NULL')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox
        ADD CONSTRAINT outbox_user_id_fkey
        FOREIGN KEY (user_id) REFERENCES public.users(id)
        ON DELETE CASCADE""")
    op.execute('DROP TABLE IF EXISTS jcloud_notify_private.revocation_events')
    _secure()