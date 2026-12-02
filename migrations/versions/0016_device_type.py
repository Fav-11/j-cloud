"""Give every device row a persisted type: laptop or phone.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-01

Why: `public.devices` has no type/role column anywhere in the schema, so the
Basic one-device limit is really "at most one active devices row". The phone
creates its own row through POST /api/v1/devices/register (a `phone-` prefixed
id), so a row created while the account held Premium or a trial survives the
Premium downgrade: `_apply_premium_expiry` and `_apply_paystack_entitlement`
write subscription columns only and never touch `devices`. That surviving row
then blocks the account's own laptop with a 403 whose message names the phone
as "your old laptop".

What it does, in one transaction (all or nothing), following 0002 and 0015:
  1. Stops unless `public.devices` exists and is owned by the user running
     this migration. The backend signs in as that same owner, and an owner is
     not subject to row level security, so the backend keeps working.
  2. Stops unless the `device_type` column and its CHECK constraint are both
     absent, so a rerun stops loudly instead of silently no-op'ing.
  3. Adds `device_type TEXT NOT NULL DEFAULT 'laptop'`. PostgreSQL 11+
     stores a constant default without a table rewrite, so this is cheap on a
     large table; the NOT NULL is satisfied by the default for existing rows.
  4. Adds CHECK (device_type IN ('laptop','phone')): the only two classes the
     backend and the client ever write. No 'tablet', no NULL, no free text.
  5. Backfills `device_id LIKE 'phone-%'` to 'phone'. This prefix is the
     phone's actual convention (`phone-` + base36, relay_service.dart
     _ensurePhoneDeviceId), and it becomes a contract: this migration is the
     last time a row's type is inferred. After 0016 the type is what the
     client declares at registration, exactly as the prefix rule did before.
  6. Re-asserts row level security and removes the anon/authenticated grants
     on `devices`, matching 0015's lesson that anything `init_db()` touches
     drifts open: a fresh deployment and a migrated one must not differ.

Downgrade drops the CHECK and the column, restoring exactly the shape 0015
left. Nothing else in the schema is touched.
"""
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

TABLE = "public.devices"
COLUMN = "device_type"
CONSTRAINT = "devices_device_type_check"
API_ROLES = ("anon", "authenticated")

GUARD_SQL = """
DO $$
DECLARE
    owned integer;
    has_column integer;
    has_check integer;
BEGIN
    SELECT count(*) INTO owned
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = 'devices'
      AND pg_get_userbyid(c.relowner) = current_user;
    IF owned <> 1 THEN
        RAISE EXCEPTION 'Stopped: public.devices is missing or not owned by %', current_user;
    END IF;
    SELECT count(*) INTO has_column
    FROM pg_attribute a
    WHERE a.attrelid = 'public.devices'::regclass
      AND a.attname = 'device_type' AND NOT a.attisdropped;
    IF has_column > 0 THEN
        RAISE EXCEPTION 'Stopped: public.devices.device_type already exists; inspect before changing';
    END IF;
    SELECT count(*) INTO has_check
    FROM pg_constraint c
    WHERE c.conrelid = 'public.devices'::regclass
      AND c.conname = '""" + CONSTRAINT + """' AND c.contype = 'c';
    IF has_check > 0 THEN
        RAISE EXCEPTION 'Stopped: devices_device_type_check already exists; inspect before changing';
    END IF;
END $$"""

# The column is the only writer of a row's type from here on; the prefix rule
# survives in exactly one place, this backfill.
BACKFILL_SQL = """
UPDATE public.devices
SET device_type = 'phone'
WHERE device_id LIKE 'phone-%'
  AND device_type = 'laptop'"""

DOWNGRADE_GUARD_SQL = """
DO $$
DECLARE
    has_column integer;
BEGIN
    SELECT count(*) INTO has_column
    FROM pg_attribute a
    WHERE a.attrelid = 'public.devices'::regclass
      AND a.attname = 'device_type' AND NOT a.attisdropped;
    IF has_column = 0 THEN
        RAISE EXCEPTION 'Stopped: public.devices.device_type is missing; inspect before changing';
    END IF;
END $$"""


def _secure() -> None:
    """Re-assert 0002's lock-down for this table, as 0015 did for its two."""
    op.execute("ALTER TABLE " + TABLE + " ENABLE ROW LEVEL SECURITY")
    for role in API_ROLES:
        op.execute(
            "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
            "EXECUTE 'REVOKE ALL ON TABLE " + TABLE + " FROM " + role + "'; "
            "END IF; END $$"
        )


def upgrade() -> None:
    op.execute(GUARD_SQL)
    op.execute(
        "ALTER TABLE " + TABLE + " "
        "ADD COLUMN " + COLUMN + " TEXT NOT NULL DEFAULT 'laptop'"
    )
    op.execute(
        "ALTER TABLE " + TABLE + " "
        "ADD CONSTRAINT " + CONSTRAINT + " "
        "CHECK (" + COLUMN + " IN ('laptop','phone'))"
    )
    op.execute(BACKFILL_SQL)
    _secure()


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD_SQL)
    op.execute(
        "ALTER TABLE " + TABLE + " DROP CONSTRAINT IF EXISTS " + CONSTRAINT
    )
    op.execute("ALTER TABLE " + TABLE + " DROP COLUMN IF EXISTS " + COLUMN)
    _secure()