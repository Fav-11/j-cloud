"""B2e: allow 'payment_review' events in the private outbox.

Only widens outbox_kind_check by one kind. No table, function, cron job,
secret, extension, grant or backfill. RLS re-asserted, anon/authenticated revoked.
Down revision: 0007. Owner applies through the existing backup gate.
"""
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None

OLD_KINDS = "('b1_test','payment_success','cloud_save_done','cloud_save_failed','laptop_offline','laptop_online')"
NEW_KINDS = "('b1_test','payment_success','cloud_save_done','cloud_save_failed','laptop_offline','laptop_online','payment_review')"

GUARD_SQL = """DO $$
DECLARE rule text;
BEGIN
    SELECT pg_get_constraintdef(c.oid) INTO rule FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c';
    IF rule IS NULL OR position('laptop_online' IN rule)=0 THEN
        RAISE EXCEPTION 'Stopped: expected 0007 outbox_kind_check not found; inspect before changing';
    END IF;
    IF position('payment_review' IN rule)>0 THEN
        RAISE EXCEPTION 'Stopped: payment_review already allowed; inspect before changing';
    END IF;
    IF to_regclass('public.paystack_rejected_payments') IS NULL THEN
        RAISE EXCEPTION 'Stopped: paystack_rejected_payments missing';
    END IF;
END $$"""


def _secure():
    op.execute('ALTER TABLE jcloud_notify_private.outbox ENABLE ROW LEVEL SECURITY')
    op.execute('REVOKE ALL ON TABLE jcloud_notify_private.outbox FROM PUBLIC,anon,authenticated')


def upgrade():
    op.execute(GUARD_SQL)
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute('ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check CHECK (kind IN ' + NEW_KINDS + ')')
    _secure()


def downgrade():
    # payment_review rows cannot satisfy the 0007 CHECK; remove them first (notifications only).
    op.execute("DELETE FROM jcloud_notify_private.outbox WHERE kind='payment_review'")
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute('ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check CHECK (kind IN ' + OLD_KINDS + ')')
    _secure()
