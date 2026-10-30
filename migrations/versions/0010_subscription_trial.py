"""Seven-day trial timestamps on public.subscriptions.

Adds two nullable TIMESTAMP columns. Existing rows are deliberately NOT
backfilled, so no account created before this migration can acquire a
trial. New accounts get their trial window written once, in the same
transaction that creates the account.

No payment column is touched: premium_active stays 0 and no Paystack
reference is written for a trial. The paid entitlement columns remain
the only source of paid entitlements.

The CHECK constraint keeps the pair internally consistent; it allows
both columns to be NULL so every existing row stays valid.

Owner applies through jcloud_migrate.ps1 (backup gate); never at startup.
"""
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""DO $$ BEGIN
        IF to_regclass('public.subscriptions') IS NULL THEN
            RAISE EXCEPTION 'Stopped: public.subscriptions is missing';
        END IF;
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'subscriptions'
              AND column_name = 'trial_started_at'
        ) THEN
            RAISE EXCEPTION 'Stopped: subscriptions.trial_started_at already exists';
        END IF;
    END $$""")

    op.execute(
        "ALTER TABLE public.subscriptions "
        "ADD COLUMN trial_started_at TIMESTAMP NULL, "
        "ADD COLUMN trial_expires_at TIMESTAMP NULL"
    )

    op.execute(
        "ALTER TABLE public.subscriptions "
        "ADD CONSTRAINT subscriptions_trial_window_check CHECK ("
        "  (trial_started_at IS NULL AND trial_expires_at IS NULL)"
        "  OR ("
        "    trial_started_at IS NOT NULL"
        "    AND trial_expires_at IS NOT NULL"
        "    AND trial_expires_at > trial_started_at"
        "  )"
        ")"
    )


def downgrade():
    op.execute(
        "ALTER TABLE public.subscriptions "
        "DROP CONSTRAINT IF EXISTS subscriptions_trial_window_check"
    )
    op.execute(
        "ALTER TABLE public.subscriptions "
        "DROP COLUMN IF EXISTS trial_expires_at, "
        "DROP COLUMN IF EXISTS trial_started_at"
    )
