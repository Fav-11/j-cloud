"""Password reset codes; stores only code hashes, never codes.

Down revision: 0018. Execute upgrade/downgrade only through the approved backup
and disposable-local-database procedures. Owner-applied: this migration is NOT
applied by any backend start-up path.

APPLIED to production on 2026-12-08 (`.\\jcloud_migrate.ps1 upgrade`, 0018 -> 0019,
after an automatic verified backup) and read-only verified: RLS on, no
anon/authenticated/PUBLIC grant. Its downgrade has not been executed - the only
local PostgreSQL 17 is the command-line-tools-only build, so no disposable
cluster exists here; see MIGRATIONS.txt.

The table holds a credential-adjacent secret (a hash that, if matched, changes
an account password), so it lives in its own schema with row level security
enabled and every default grant revoked - the same lockdown pattern migration
0014 applied to jcloud_recovery.
"""
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def _secure(table):
    op.execute(f"ALTER TABLE jcloud_password_reset.{table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"REVOKE ALL ON TABLE jcloud_password_reset.{table} FROM PUBLIC,anon,authenticated")


def upgrade():
    op.execute("""
    DO $$
    BEGIN
        IF to_regclass('public.users') IS NULL THEN
            RAISE EXCEPTION 'Stopped: public.users is required';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='jcloud_password_reset') THEN
            RAISE EXCEPTION 'Stopped: jcloud_password_reset already exists; inspect before applying 0019';
        END IF;
    END $$
    """)
    op.execute("CREATE SCHEMA jcloud_password_reset")
    op.execute("""
    CREATE TABLE jcloud_password_reset.codes (
        id          BIGSERIAL PRIMARY KEY,
        user_id     BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        code_hash   TEXT NOT NULL,
        attempts    SMALLINT NOT NULL DEFAULT 0,
        created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        expires_at  TIMESTAMP NOT NULL,
        consumed_at TIMESTAMP,
        CONSTRAINT reset_code_expiry CHECK (expires_at > created_at),
        CONSTRAINT reset_code_consumed_or_live CHECK (consumed_at IS NULL OR attempts >= 0)
    )""")
    op.execute("""
    CREATE UNIQUE INDEX reset_one_pending_per_user
    ON jcloud_password_reset.codes(user_id)
    WHERE consumed_at IS NULL""")
    op.execute("""
    CREATE INDEX reset_code_expiry
    ON jcloud_password_reset.codes(expires_at)""")
    _secure("codes")


def downgrade():
    op.execute("DROP INDEX IF EXISTS jcloud_password_reset.reset_code_expiry")
    op.execute("DROP INDEX IF EXISTS jcloud_password_reset.reset_one_pending_per_user")
    op.execute("DROP TABLE IF EXISTS jcloud_password_reset.codes")
    op.execute("""
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_tables
            WHERE schemaname='jcloud_password_reset'
        ) THEN
            EXECUTE 'DROP SCHEMA IF EXISTS jcloud_password_reset';
        END IF;
    END $$
    """)