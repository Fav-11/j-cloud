"""App release registry for the sideload Android updater (Phase 1).

Down revision: 0019. Execute upgrade/downgrade only through the approved backup
procedures (`jcloud_migrate.ps1`). Owner-applied: no backend start-up path runs
this DDL and this migration has NOT been applied by the change that added it.

Public, non-account metadata for `GET /api/v1/app/update`: the Android
`version_code` (strictly increasing, primary key), version name, HTTPS APK URL
(GitHub Releases), APK SHA-256, byte size, release notes and publish time.
Only the secret-authenticated `POST /api/v1/app/releases` endpoint writes here.

RLS is enabled and every PUBLIC/anon/authenticated grant is revoked, following
the public-table pattern of migration 0003; the backend connects as the table
owner. Downgrade drops only this table.
"""
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

TABLE = "app_releases"


def _secure(table):
    op.execute("ALTER TABLE public." + table + " ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE public." + table + " FROM PUBLIC")
    for role in ("anon", "authenticated"):
        op.execute(
            "DO $$ BEGIN IF to_regrole('" + role + "') IS NOT NULL THEN "
            "EXECUTE 'REVOKE ALL ON TABLE public." + table + " FROM " + role + "'; "
            "END IF; END $$"
        )


def upgrade():
    op.execute("""DO $$ BEGIN
        IF to_regclass('public.users') IS NULL THEN
            RAISE EXCEPTION 'Stopped: public.users is required';
        END IF;
        IF to_regclass('public.app_releases') IS NOT NULL THEN
            RAISE EXCEPTION 'Stopped: public.app_releases already exists; inspect before applying 0020';
        END IF;
    END $$""")
    op.execute("""CREATE TABLE public.app_releases (
        version_code INTEGER PRIMARY KEY CHECK (version_code > 0),
        version_name TEXT NOT NULL CHECK (length(btrim(version_name)) BETWEEN 1 AND 32),
        apk_url TEXT NOT NULL CHECK (apk_url ~ '^https://[^[:space:]]+$' AND length(apk_url) <= 2048),
        apk_sha256 TEXT NOT NULL CHECK (apk_sha256 ~ '^[0-9a-f]{64}$'),
        apk_size_bytes BIGINT NOT NULL CHECK (apk_size_bytes > 0 AND apk_size_bytes <= 2147483647),
        release_notes TEXT NOT NULL DEFAULT '' CHECK (length(release_notes) <= 4000),
        published_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")
    _secure(TABLE)


def downgrade():
    op.execute("DROP TABLE IF EXISTS public.app_releases")
