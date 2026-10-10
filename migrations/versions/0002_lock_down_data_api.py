"""Lock the J-Cloud tables away from Supabase's public Data API.

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-09

Why: the Data API is enabled and row level security was off, so anyone
holding the project's anon key could read or change these tables directly,
bypassing the backend.

What it does, in one transaction (all or nothing):
  1. Stops unless all 10 tables exist and are owned by the user running
     this migration. The backend signs in as that same owner, and an owner
     is not subject to row level security, so the backend keeps working.
  2. Turns row level security on for the 10 tables (no policies are added,
     so the anon and authenticated roles see no rows).
  3. Removes every privilege the anon and authenticated roles have on the
     10 tables and on the sequences in public.
  The same is done for Alembic's own alembic_version table (created by the
  stamp; verify showed anon could read and change it).
  4. Stops tables, sequences and functions created later in public from
     being granted to anon and authenticated automatically.

Downgrade undoes all four.
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = (
    "devices",
    "google_identities",
    "paystack_rejected_payments",
    "paystack_transactions",
    "phone_sessions",
    "rate_limit_events",
    "refresh_tokens",
    "revoked_tokens",
    "subscriptions",
    "users",
)
# Every table this migration locks: the 10 J-Cloud tables plus Alembic's own.
LOCKED = TABLES + ("alembic_version",)
API_ROLES = ("anon", "authenticated")
DEFAULT_KINDS = ("TABLES", "SEQUENCES", "FUNCTIONS")


def _table_array() -> str:
    return "ARRAY[" + ", ".join("'" + t + "'" for t in LOCKED) + "]"


def _table_list() -> str:
    return ", ".join("public." + t for t in LOCKED)


def upgrade() -> None:
    op.execute(
        """
DO $$
DECLARE
    found integer;
    not_owned text;
BEGIN
    SELECT count(*) INTO found
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = ANY (""" + _table_array() + """);
    IF found <> """ + str(len(LOCKED)) + """ THEN
        RAISE EXCEPTION USING MESSAGE = 'Stopped: expected """ + str(len(LOCKED)) + """ tables, found ' || found;
    END IF;
    SELECT string_agg(c.relname || ' (owner ' || pg_get_userbyid(c.relowner) || ')', ', ') INTO not_owned
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = ANY (""" + _table_array() + """)
      AND pg_get_userbyid(c.relowner) <> current_user;
    IF not_owned IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'Stopped: not owned by ' || current_user || ': ' || not_owned;
    END IF;
END
$$
"""
    )
    for t in LOCKED:
        op.execute("ALTER TABLE public." + t + " ENABLE ROW LEVEL SECURITY")
    for role in API_ROLES:
        op.execute(
            "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
            "EXECUTE 'REVOKE ALL ON TABLE " + _table_list() + " FROM " + role + "'; "
            "EXECUTE 'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM " + role + "'; "
            "END IF; END $$"
        )
        for kind in DEFAULT_KINDS:
            op.execute(
                "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
                "EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON " + kind + " FROM " + role + "'; "
                "END IF; END $$"
            )


def downgrade() -> None:
    for role in API_ROLES:
        op.execute(
            "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
            "EXECUTE 'GRANT ALL ON TABLE " + _table_list() + " TO " + role + "'; "
            "EXECUTE 'GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO " + role + "'; "
            "END IF; END $$"
        )
        for kind in DEFAULT_KINDS:
            op.execute(
                "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
                "EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON " + kind + " TO " + role + "'; "
                "END IF; END $$"
            )
    for t in LOCKED:
        op.execute("ALTER TABLE public." + t + " DISABLE ROW LEVEL SECURITY")
