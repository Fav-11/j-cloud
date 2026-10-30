"""Store persistent email-verification evidence for J-Cloud accounts.

Adds one nullable timestamp to public.users. Existing rows remain NULL so
no account is marked verified without evidence. No account identity,
authentication, subscription, payment, device or relay data is changed.
Owner applies through jcloud_migrate.ps1 (backup gate); never at startup.
"""
from alembic import op

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""DO $$ BEGIN
        IF to_regclass('public.users') IS NULL THEN
            RAISE EXCEPTION 'Stopped: public.users is missing';
        END IF;
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'users'
              AND column_name = 'email_verified_at'
        ) THEN
            RAISE EXCEPTION 'Stopped: public.users.email_verified_at already exists';
        END IF;
    END $$""")
    op.execute(
        'ALTER TABLE public.users '
        'ADD COLUMN email_verified_at TIMESTAMP NULL'
    )


def downgrade():
    op.execute(
        'ALTER TABLE public.users '
        'DROP COLUMN IF EXISTS email_verified_at'
    )
