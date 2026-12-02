"""Stage 3 / E-6: allow 'premium_ended' rows in the notification outbox.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-01

Down revision: 0016. Owner applies through the existing backup gate.

Why: `devices` now carries a persisted `device_type` (0016) and the Basic
one-laptop limit counts laptop rows only, so a phone row created while the
account held Premium no longer occupies the account's laptop slot. What that
change owes the user is a truthful notification rather than a silent
reclassification: `_apply_premium_expiry` queues one generic "premium_ended"
outbox row when the account still holds an ACTIVE phone row at the moment
Premium lapses (`_notify_premium_downgrade_phone`).

The outbox's `kind` column is CHECK-constrained (`outbox_kind_check`, widened
once per new event kind since 0005), so without this migration every insert
for that kind fails, the SAVEPOINT around it unwinds, and the notice is simply
never queued - the backend keeps working and the user is never told. This is
the whole change, and it follows 0012/0013 exactly:

  1. Stops unless the current constraint (0013's shape, which includes
     'account_deletion') is what is actually installed.
  2. Stops unless 'premium_ended' is not already allowed, so a rerun stops
     loudly instead of silently no-op'ing.
  3. Drops and re-adds `outbox_kind_check` with 'premium_ended' appended.
  4. Re-asserts row level security and removes the anon/authenticated grants,
     matching 0013: a fresh deployment and a migrated one must not differ.

Nothing else changes: no new table, no cron, no extension, no grant changes,
no backfill and no writes to `public.devices`. Downgrade deletes only
'premium_ended' rows, which cannot satisfy 0013's CHECK.
"""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

NEW_KIND = "premium_ended"

OLD_KINDS = ("('b1_test','payment_success','cloud_save_done','cloud_save_failed',"
             "'laptop_offline','laptop_online','payment_review','server_restarted',"
             "'account_deletion')")
NEW_KINDS = ("('b1_test','payment_success','cloud_save_done','cloud_save_failed',"
             "'laptop_offline','laptop_online','payment_review','server_restarted',"
             "'account_deletion','premium_ended')")

GUARD_SQL = """DO $$
DECLARE rule text;
BEGIN
    SELECT pg_get_constraintdef(c.oid) INTO rule FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c';
    IF rule IS NULL OR position('account_deletion' IN rule)=0 THEN
        RAISE EXCEPTION 'Stopped: expected 0013 outbox_kind_check not found; inspect before changing';
    END IF;
    IF position('premium_ended' IN rule)>0 THEN
        RAISE EXCEPTION 'Stopped: premium_ended already allowed; inspect before changing';
    END IF;
END $$"""

DOWNGRADE_GUARD_SQL = """DO $$
DECLARE rule text;
BEGIN
    SELECT pg_get_constraintdef(c.oid) INTO rule FROM pg_constraint c
        WHERE c.conrelid='jcloud_notify_private.outbox'::regclass
          AND c.conname='outbox_kind_check' AND c.contype='c';
    IF rule IS NULL OR position('premium_ended' IN rule)=0 THEN
        RAISE EXCEPTION 'Stopped: 0017 outbox_kind_check not found; inspect before changing';
    END IF;
END $$"""


def _secure() -> None:
    """Re-assert 0004/0013's lock-down, as every outbox revision has."""
    op.execute("ALTER TABLE jcloud_notify_private.outbox ENABLE ROW LEVEL SECURITY")
    for role in ("anon", "authenticated"):
        op.execute(
            "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
            "EXECUTE 'REVOKE ALL ON TABLE jcloud_notify_private.outbox FROM " + role + "'; "
            "END IF; END $$"
        )


def upgrade() -> None:
    op.execute(GUARD_SQL)
    op.execute("ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check")
    op.execute(
        "ALTER TABLE jcloud_notify_private.outbox "
        "ADD CONSTRAINT outbox_kind_check CHECK (kind IN " + NEW_KINDS + ")"
    )
    _secure()


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD_SQL)
    op.execute(
        "DELETE FROM jcloud_notify_private.outbox WHERE kind='" + NEW_KIND + "'"
    )
    op.execute("ALTER TABLE jcloud_notify_private.outbox DROP CONSTRAINT outbox_kind_check")
    op.execute(
        "ALTER TABLE jcloud_notify_private.outbox "
        "ADD CONSTRAINT outbox_kind_check CHECK (kind IN " + OLD_KINDS + ")"
    )
    _secure()