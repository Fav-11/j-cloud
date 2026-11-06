"""B2f: allow 'server_restarted' events in the private outbox.

Only widens outbox_kind_check by one kind. No table, function, cron job,
secret, extension, grant or backfill. RLS re-asserted, anon/authenticated
revoked. Down revision: 0011. Owner applies through the existing backup gate.
"""
from alembic import op

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None

OLD_KINDS = ("('b1_test','payment_success','cloud_save_done','cloud_save_failed',"
             "'laptop_offline','laptop_online','payment_review')")
NEW_KINDS = ("('b1_test','payment_success','cloud_save_done','cloud_save_failed',"
             "'laptop_offline','laptop_online','payment_review','server_restarted')")

GUARD_SQL = """DO $$
DECLARE rule text;
BEGIN
    SELECT pg_get_constraintdef(c.oid) INTO rule FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c';
    IF rule IS NULL OR position('payment_review' IN rule)=0 THEN
        RAISE EXCEPTION 'Stopped: expected 0008 outbox_kind_check not found; inspect before changing';
    END IF;
    IF position('server_restarted' IN rule)>0 THEN
        RAISE EXCEPTION 'Stopped: server_restarted already allowed; inspect before changing';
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
    # server_restarted rows cannot satisfy the 0011 CHECK; remove them first
    # (notifications only).
    op.execute("DELETE FROM jcloud_notify_private.outbox WHERE kind='server_restarted'")
    op.execute('ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check')
    op.execute('ALTER TABLE jcloud_notify_private.outbox ADD CONSTRAINT outbox_kind_check CHECK (kind IN ' + OLD_KINDS + ')')
    _secure()
