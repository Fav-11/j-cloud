"""B1 private phone registration and expiring manual-test records.

Requires 0002. No existing auth/payment/device table is rebuilt or backfilled.
Owner applies through jcloud_migrate.ps1 (backup gate); never at app startup.
Downgrade removes only B1 data, so all phones must re-enroll after re-upgrade.
"""
from alembic import op
revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None
TABLES = ('jcloud_push_registrations', 'jcloud_push_tests')


def upgrade():
    op.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname='phone_sessions'
            AND pg_get_userbyid(c.relowner)=current_user) THEN
            RAISE EXCEPTION 'Stopped: migration must use the phone_sessions owner';
        END IF;
        IF to_regclass('public.jcloud_push_registrations') IS NOT NULL OR
           to_regclass('public.jcloud_push_tests') IS NOT NULL THEN
            RAISE EXCEPTION 'Stopped: B1 table names already exist; review before replacing';
        END IF;
    END $$""")
    op.execute("""CREATE TABLE public.jcloud_push_registrations (
        id TEXT PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9_-]{43}$'),
        user_id BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        family_id TEXT NOT NULL,
        guard_hash TEXT NOT NULL CHECK (length(guard_hash)=64),
        token_hash TEXT NOT NULL CHECK (length(token_hash)=64),
        fcm_token TEXT CHECK (length(fcm_token) BETWEEN 32 AND 4096),
        challenge_hash TEXT,
        challenge_status TEXT NOT NULL DEFAULT 'reserved' CHECK (challenge_status IN ('reserved','fcm_accepted','fcm_rejected','send_outcome_unknown','sender_unavailable')),
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','active','disabled')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    op.execute("CREATE UNIQUE INDEX jcloud_push_active_token ON public.jcloud_push_registrations(token_hash) WHERE state='active'")
    op.execute("CREATE UNIQUE INDEX jcloud_push_active_family ON public.jcloud_push_registrations(user_id,family_id) WHERE state='active'")
    op.execute("CREATE INDEX jcloud_push_registration_age ON public.jcloud_push_registrations(user_id,created_at)")
    op.execute("""CREATE TABLE public.jcloud_push_tests (
        id TEXT PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9_-]{43}$'),
        user_id BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        registration_id TEXT NOT NULL REFERENCES public.jcloud_push_registrations(id) ON DELETE CASCADE,
        send_status TEXT NOT NULL DEFAULT 'reserved' CHECK (send_status IN ('reserved','fcm_accepted','fcm_rejected','send_outcome_unknown','sender_unavailable')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        claimed_at TIMESTAMPTZ
    )""")
    op.execute("CREATE INDEX jcloud_push_test_age ON public.jcloud_push_tests(user_id,created_at)")
    for table in TABLES:
        op.execute('ALTER TABLE public.' + table + ' ENABLE ROW LEVEL SECURITY')
        op.execute('REVOKE ALL ON TABLE public.' + table + ' FROM PUBLIC')
        for role in ('anon','authenticated'):
            op.execute("DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
                "EXECUTE 'REVOKE ALL ON TABLE public." + table + " FROM " + role + "'; "
                "END IF; END $$")


def downgrade():
    op.execute('DROP TABLE public.jcloud_push_tests')
    op.execute('DROP TABLE public.jcloud_push_registrations')
