"""B2c: allow cloud-save events in the private outbox.

Changes ONLY the CHECK constraint on jcloud_notify_private.outbox.kind:
  ('b1_test','payment_success') -> + 'cloud_save_done','cloud_save_failed'
No new tables, columns, grants, cron jobs, secrets or data backfill. RLS stays
on and anon/authenticated stay revoked (re-asserted below).
Down revision: 0005. Owner applies through the existing backup gate.
"""
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None

GUARD_SQL = """DO $$
DECLARE rule text;
BEGIN
    IF to_regclass('jcloud_notify_private.outbox') IS NULL THEN
        RAISE EXCEPTION 'Stopped: outbox is missing';
    END IF;
    SELECT pg_get_constraintdef(c.oid) INTO rule FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c';
    IF rule IS NULL OR position('payment_success' IN rule)=0 THEN
        RAISE EXCEPTION 'Stopped: expected 0005 outbox_kind_check not found; inspect before changing';
    END IF;
    IF position('cloud_save' IN rule)>0 THEN
        RAISE EXCEPTION 'Stopped: cloud-save kinds already allowed; inspect before changing';
    END IF;
END $$"""


def upgrade():
    op.execute(GUARD_SQL)
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check
        CHECK (kind IN ('b1_test','payment_success','cloud_save_done','cloud_save_failed'))""")
    op.execute('ALTER TABLE jcloud_notify_private.outbox ENABLE ROW LEVEL SECURITY')
    op.execute('REVOKE ALL ON TABLE jcloud_notify_private.outbox FROM PUBLIC,anon,authenticated')


def downgrade():
    # Cloud-save rows cannot satisfy the 0005 CHECK; remove them first (notifications only).
    op.execute("DELETE FROM jcloud_notify_private.outbox WHERE kind IN ('cloud_save_done','cloud_save_failed')")
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute("""ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check
        CHECK (kind IN ('b1_test','payment_success'))""")
