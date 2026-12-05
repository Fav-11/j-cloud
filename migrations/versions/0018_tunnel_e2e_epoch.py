"""Persist the tunnel E2E key epoch on device rows.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-05

Why: the phone and the laptop need a shared 32-byte traffic key so the
Cloudflare Quick Tunnel can carry request/response bodies as ciphertext.
The key itself is DERIVED from the backend's JWT secret (see
`_derive_tunnel_e2e_key` in online_backend.py), exactly as the relay
session key is derived — it is never stored. What must be persisted is
the epoch that feeds the derivation: it is bumped on every laptop
registration, and the phone compares the epoch it holds against the one
on its device row so a stale key is replaced instead of retried forever.

What it does, in one transaction (all or nothing), following 0016:
  1. Stops unless `public.devices` exists and is owned by the user
     running this migration.
  2. Stops unless the `tunnel_e2e_epoch` column is absent, so a rerun
     stops loudly instead of silently no-op'ing.
  3. Adds `tunnel_e2e_epoch INTEGER NOT NULL DEFAULT 0`. PostgreSQL 11+
     stores a constant default without a table rewrite. Existing rows
     read 0, which means "no epoch issued yet": a laptop row at epoch 0
     is treated as having no key, and the first registration after this
     migration bumps it to 1.
  4. Re-asserts row level security and removes the anon/authenticated
     grants on `devices`, matching 0015/0016's rule that `init_db()`
     must not drift open.

Downgrade drops the column, restoring exactly the shape 0017 left.
Nothing else in the schema is touched.

NOT APPLIED HERE. The owner applies this through jcloud_migrate.ps1
before deploying the backend code that reads the column.
"""
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

TABLE = "public.devices"
COLUMN = "tunnel_e2e_epoch"
API_ROLES = ("anon", "authenticated")

GUARD_SQL = """
DO $$
DECLARE
    owned integer;
    has_column integer;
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
      AND a.attname = 'tunnel_e2e_epoch' AND NOT a.attisdropped;
    IF has_column > 0 THEN
        RAISE EXCEPTION 'Stopped: public.devices.tunnel_e2e_epoch already exists; inspect before changing';
    END IF;
END $$"""

DOWNGRADE_GUARD_SQL = """
DO $$
DECLARE
    has_column integer;
BEGIN
    SELECT count(*) INTO has_column
    FROM pg_attribute a
    WHERE a.attrelid = 'public.devices'::regclass
      AND a.attname = 'tunnel_e2e_epoch' AND NOT a.attisdropped;
    IF has_column = 0 THEN
        RAISE EXCEPTION 'Stopped: public.devices.tunnel_e2e_epoch is missing; inspect before changing';
    END IF;
END $$"""


def _secure() -> None:
    """Re-assert 0002's lock-down for this table, as 0015/0016 did."""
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
        "ADD COLUMN " + COLUMN + " INTEGER NOT NULL DEFAULT 0"
    )
    _secure()


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD_SQL)
    op.execute("ALTER TABLE " + TABLE + " DROP COLUMN IF EXISTS " + COLUMN)
    _secure()
