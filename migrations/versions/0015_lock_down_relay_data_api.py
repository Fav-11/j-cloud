"""Lock the relay tables away from Supabase's public Data API.

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-28

Why: `relay_sessions` and `relay_tokens` are created by `init_db()` in
`online_backend.py` at backend startup (lines 1257 and 1304) and appear in no
migration, so `0002`'s lock-down table list never covered them. On a fresh
Supabase project they therefore keep the account-wide default grants that
give the public Data API roles full access: measured on the disposable Package
D project at head, both tables had `relrowsecurity = false` and
`has_table_privilege` was true for `anon` and `authenticated` on SELECT,
INSERT, UPDATE, DELETE, TRUNCATE, TRIGGER and REFERENCES. Anyone holding the
project's anon key could read live relay sessions, mint tokens, or mark them
used.

What it does, in one transaction (all or nothing), following `0002`:
  1. Stops unless both tables exist and are owned by the user running this
     migration. The backend signs in as that same owner, and an owner is not
     subject to row level security, so the backend keeps working.
  2. Turns row level security on for both tables. No policies are added, so
     anon and authenticated see no rows (as in 0002 and 0014).
  3. Removes every privilege `anon` and `authenticated` have on both tables,
     and on the sequence behind `relay_tokens.id` (`relay_tokens_id_seq`,
     created by BIGSERIAL; nothing outside the backend ever needs it). PUBLIC
     is revoked too, as in 0003.
  4. Removes the account-wide default privilege grants for TABLES and
     SEQUENCES, so a table the backend creates later in public is not left
     open. FUNCTIONS already revoked in 0002 is deliberately not repeated.

Downgrade restores exactly the state this migration found, and nothing else.
"""
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

TABLES = ("relay_sessions", "relay_tokens")
API_ROLES = ("anon", "authenticated")
# The sequence behind relay_tokens.id (BIGSERIAL). Guarded: it may be absent.
SEQUENCE = "public.relay_tokens_id_seq"
DEFAULT_KINDS = ("TABLES", "SEQUENCES")


def _table_list() -> str:
    return ", ".join("public." + t for t in TABLES)


def _table_array() -> str:
    return "ARRAY[" + ", ".join("'" + t + "'" for t in TABLES) + "]"


def _sequence_is_ours() -> str:
    return (
        "to_regclass('" + SEQUENCE + "') IS NULL OR "
        "(SELECT pg_get_userbyid(c.relowner) = current_user FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'relay_tokens_id_seq')"
    )


def _revoke_sequence(role: str) -> str:
    return (
        "IF to_regclass('" + SEQUENCE + "') IS NOT NULL THEN "
        "EXECUTE 'REVOKE ALL ON SEQUENCE " + SEQUENCE + " FROM " + role + "'; "
        "END IF; "
    )


def _grant_sequence(role: str) -> str:
    return (
        "IF to_regclass('" + SEQUENCE + "') IS NOT NULL THEN "
        "EXECUTE 'GRANT ALL ON SEQUENCE " + SEQUENCE + " TO " + role + "'; "
        "END IF; "
    )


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
    IF found <> """ + str(len(TABLES)) + """ THEN
        RAISE EXCEPTION USING MESSAGE = 'Stopped: expected """ + str(len(TABLES)) + """ relay tables, found ' || found;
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
    op.execute(
        "DO $$ BEGIN IF NOT (" + _sequence_is_ours() + ") THEN "
        "RAISE EXCEPTION USING MESSAGE = 'Stopped: relay_tokens_id_seq is not owned by "
        "' || current_user; END IF; END $$"
    )
    for t in TABLES:
        op.execute("ALTER TABLE public." + t + " ENABLE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN "
        "EXECUTE 'REVOKE ALL ON TABLE " + _table_list() + " FROM PUBLIC'; "
        "IF to_regclass('" + SEQUENCE + "') IS NOT NULL THEN "
        "EXECUTE 'REVOKE ALL ON SEQUENCE " + SEQUENCE + " FROM PUBLIC'; "
        "END IF; END $$"
    )
    for role in API_ROLES:
        op.execute(
            "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
            "EXECUTE 'REVOKE ALL ON TABLE " + _table_list() + " FROM " + role + "'; "
            + _revoke_sequence(role) +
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
        for kind in DEFAULT_KINDS:
            op.execute(
                "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
                "EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON " + kind + " TO " + role + "'; "
                "END IF; END $$"
            )
        op.execute(
            "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
            "EXECUTE 'GRANT ALL ON TABLE " + _table_list() + " TO " + role + "'; "
            + _grant_sequence(role) +
            "END IF; END $$"
        )
    op.execute(
        "DO $$ BEGIN IF to_regclass('" + SEQUENCE + "') IS NOT NULL THEN "
        "EXECUTE 'GRANT ALL ON SEQUENCE " + SEQUENCE + " TO PUBLIC'; "
        "END IF; END $$"
    )
    for t in TABLES:
        op.execute("ALTER TABLE public." + t + " DISABLE ROW LEVEL SECURITY")