"""Alembic environment for the J-Cloud online database (Supabase).

The backend uses raw psycopg, not SQLAlchemy models, so there is no
metadata and no autogenerate: every migration is written by hand.

Connection details come from environment variables set by
jcloud_migrate.ps1 for the length of one run:
  JCLOUD_DB_HOST, JCLOUD_DB_PORT, JCLOUD_DB_USER, JCLOUD_DB_NAME
  PGPASSWORD and PGSSLMODE are read by libpq itself, so the password
  never appears in a URL, a file or a log line.
"""
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import URL

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = None


def _db_url() -> URL:
    missing = [n for n in ("JCLOUD_DB_HOST", "JCLOUD_DB_PORT", "JCLOUD_DB_USER",
                           "JCLOUD_DB_NAME", "PGPASSWORD") if not os.environ.get(n)]
    if missing:
        raise SystemExit("Missing " + ", ".join(missing)
                         + ". Run migrations through jcloud_migrate.ps1.")
    port = int(os.environ["JCLOUD_DB_PORT"])
    if port == 6543:
        # The transaction pooler can switch server sessions between
        # statements; schema changes must use the session pooler (5432).
        raise SystemExit("Refusing port 6543 (transaction pooler). Use the session pooler on 5432.")
    return URL.create(
        "postgresql+psycopg",
        username=os.environ["JCLOUD_DB_USER"],
        host=os.environ["JCLOUD_DB_HOST"],
        port=port,
        database=os.environ["JCLOUD_DB_NAME"],
        query={"sslmode": os.environ.get("PGSSLMODE", "require")},
    )


def run_migrations_offline() -> None:
    """Preview mode (--sql): prints the SQL, never connects."""
    context.configure(
        dialect_name="postgresql",
        target_metadata=target_metadata,
        literal_binds=True,
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_db_url(), poolclass=pool.NullPool)
    try:
        with engine.connect() as conn:
            # Session settings (startup options are ignored by the Supabase
            # pooler, so they are set here). A change that cannot get its
            # lock within 5 s fails instead of queueing behind the live app.
            conn.execute(text("SET lock_timeout = '5s'"))
            conn.execute(text("SET statement_timeout = '120s'"))
            conn.commit()
            context.configure(
                connection=conn,
                target_metadata=target_metadata,
                transaction_per_migration=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
