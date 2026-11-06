"""Trial-eligibility marker on public.subscriptions.

Adds one NOT NULL BOOLEAN column, `trial_eligible`, defaulting to FALSE.

Deliberate behaviours:

* Existing rows are NOT backfilled to TRUE. The default FALSE means no
  account created before this migration can ever claim a free trial -
  including accounts whose trial (migration 0010) already expired.
* Existing ACTIVE trial rows are untouched: their trial_started_at /
  trial_expires_at timestamps and entitlement behaviour stay exactly as
  they are; the new column is irrelevant to them because a trial that
  already started can never be started again (the activation path
  requires both trial timestamps to be NULL).
* New accounts created AFTER this migration set trial_eligible = TRUE
  explicitly in the account-creation transaction. The marker is written
  by the backend only - no client, webhook or payment path can set it.
* Activation sets trial_eligible = FALSE when it writes the trial
  window, so the marker can only ever be TRUE once per account.

No payment column is touched. No existing entitlement (Basic, Premium,
Locked) changes value.

Owner applies through jcloud_migrate.ps1 (backup gate); never at startup.
"""
from alembic import op

revision = "0011"
down_revision = "0010"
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
              AND column_name = 'trial_eligible'
        ) THEN
            RAISE EXCEPTION 'Stopped: subscriptions.trial_eligible already exists';
        END IF;
    END $$""")

    op.execute(
        "ALTER TABLE public.subscriptions "
        "ADD COLUMN trial_eligible BOOLEAN NOT NULL DEFAULT FALSE"
    )

    # Defensive guard: an account with a trial already on disk must never
    # be marked eligible. A 0010-style row (trial timestamps written at
    # registration) can only exist for accounts created before this
    # migration, and none of them may claim another trial.
    op.execute(
        "UPDATE public.subscriptions "
        "SET trial_eligible = FALSE "
        "WHERE trial_started_at IS NOT NULL "
        "   OR trial_expires_at IS NOT NULL"
    )


def downgrade():
    op.execute(
        "ALTER TABLE public.subscriptions "
        "DROP COLUMN IF EXISTS trial_eligible"
    )
