"""B2b: allow automatic payment_success events in the private outbox.

Changes ONLY jcloud_notify_private.outbox:
  - kind CHECK widened from ('b1_test') to ('b1_test','payment_success')
  - nullable claimed_at column (one-time phone receipt for events)
No new tables, grants, cron jobs, secrets or data backfill. RLS stays on and
anon/authenticated stay revoked (inherited from 0004; re-asserted below).
Down revision: 0004. Owner applies through the existing backup gate.
"""
from alembic import op
revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None

GUARD_SQL = """DO $$ BEGIN
    IF to_regclass('jcloud_notify_private.outbox') IS NULL THEN
        RAISE EXCEPTION 'Stopped: B2a outbox (0004) is missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c') THEN
        RAISE EXCEPTION 'Stopped: expected outbox_kind_check not found; inspect before changing';
    END IF;
    IF EXISTS (SELECT 1 FROM information_schema.columns
        WHERE table_schema='jcloud_notify_private' AND table_name='outbox'
          AND column_name='claimed_at') THEN
        RAISE EXCEPTION 'Stopped: outbox.claimed_at already exists; inspect before changing';
    END IF;
END $$"""


def upgrade():
    op.execute(GUARD_SQL)
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check
        CHECK (kind IN ('b1_test','payment_success'))""")
    op.execute('ALTER TABLE jcloud_notify_private.outbox ADD COLUMN claimed_at TIMESTAMPTZ')
    op.execute('ALTER TABLE jcloud_notify_private.outbox ENABLE ROW LEVEL SECURITY')
    op.execute('REVOKE ALL ON TABLE jcloud_notify_private.outbox FROM PUBLIC,anon,authenticated')


def downgrade():
    # Event rows cannot satisfy the old CHECK; remove them first (notifications only).
    op.execute("DELETE FROM jcloud_notify_private.outbox WHERE kind<>'b1_test'")
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP COLUMN claimed_at')
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check
        CHECK (kind='b1_test')""")
