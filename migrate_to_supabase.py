# migrate_to_supabase.py
import sqlite3
import psycopg
from psycopg.rows import dict_row
import os

SQLITE_DB = "online_control.db"
DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set.")

print("Reading old SQLite database...")

sqlite_conn = sqlite3.connect(SQLITE_DB)
sqlite_conn.row_factory = sqlite3.Row

pg_conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)

try:
    with pg_conn.transaction():
        with pg_conn.cursor() as pg:

            # -------------------------------------------------
            # USERS
            # -------------------------------------------------
            users = sqlite_conn.execute("""
                SELECT id, email, username, password_hash, created_at
                FROM users
                ORDER BY id
            """).fetchall()

            print(f"Found {len(users)} users.")

            for user in users:
                pg.execute(
                    """
                    INSERT INTO users
                        (id, email, username, password_hash, created_at)
                    VALUES
                        (%s, %s, %s, %s, %s)
                    ON CONFLICT (email)
                    DO UPDATE SET
                        username = EXCLUDED.username,
                        password_hash = EXCLUDED.password_hash
                """,
                    (
                        user["id"],
                        user["email"],
                        user["username"],
                        user["password_hash"],
                        user["created_at"],
                    ),
                )

            # -------------------------------------------------
            # SUBSCRIPTIONS
            # -------------------------------------------------
            subscriptions = sqlite_conn.execute("""
                SELECT
                    id,
                    user_id,
                    plan_name,
                    status,
                    basic_owned,
                    basic_purchase_reference,
                    basic_purchased_at,
                    premium_active,
                    premium_reference,
                    premium_started_at,
                    premium_expires_at,
                    upload_count,
                    download_count,
                    usage_date,
                    updated_at
                FROM subscriptions
                ORDER BY id
            """).fetchall()

            print(f"Found {len(subscriptions)} subscriptions.")

            for sub in subscriptions:
                pg.execute(
                    """
                    INSERT INTO subscriptions (
                        id,
                        user_id,
                        plan_name,
                        status,
                        basic_owned,
                        basic_purchase_reference,
                        basic_purchased_at,
                        premium_active,
                        premium_reference,
                        premium_started_at,
                        premium_expires_at,
                        upload_count,
                        download_count,
                        usage_date,
                        updated_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (user_id)
                    DO UPDATE SET
                        plan_name = EXCLUDED.plan_name,
                        status = EXCLUDED.status,
                        basic_owned = EXCLUDED.basic_owned,
                        basic_purchase_reference = EXCLUDED.basic_purchase_reference,
                        basic_purchased_at = EXCLUDED.basic_purchased_at,
                        premium_active = EXCLUDED.premium_active,
                        premium_reference = EXCLUDED.premium_reference,
                        premium_started_at = EXCLUDED.premium_started_at,
                        premium_expires_at = EXCLUDED.premium_expires_at,
                        upload_count = EXCLUDED.upload_count,
                        download_count = EXCLUDED.download_count,
                        usage_date = EXCLUDED.usage_date,
                        updated_at = EXCLUDED.updated_at
                """,
                    (
                        sub["id"],
                        sub["user_id"],
                        sub["plan_name"],
                        sub["status"],
                        sub["basic_owned"],
                        sub["basic_purchase_reference"],
                        sub["basic_purchased_at"],
                        sub["premium_active"],
                        sub["premium_reference"],
                        sub["premium_started_at"],
                        sub["premium_expires_at"],
                        sub["upload_count"],
                        sub["download_count"],
                        sub["usage_date"],
                        sub["updated_at"],
                    ),
                )

            # -------------------------------------------------
            # DEVICES
            # -------------------------------------------------
            devices = sqlite_conn.execute("""
                SELECT
                    id,
                    user_id,
                    device_id,
                    device_name,
                    local_ip,
                    tunnel_url,
                    status,
                    last_seen
                FROM devices
                ORDER BY id
            """).fetchall()

            print(f"Found {len(devices)} devices.")

            for device in devices:
                pg.execute(
                    """
                    INSERT INTO devices (
                        id,
                        user_id,
                        device_id,
                        device_name,
                        local_ip,
                        tunnel_url,
                        status,
                        last_seen
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (device_id)
                    DO UPDATE SET
                        user_id = EXCLUDED.user_id,
                        device_name = EXCLUDED.device_name,
                        local_ip = EXCLUDED.local_ip,
                        tunnel_url = EXCLUDED.tunnel_url,
                        status = EXCLUDED.status,
                        last_seen = EXCLUDED.last_seen
                """,
                    (
                        device["id"],
                        device["user_id"],
                        device["device_id"],
                        device["device_name"],
                        device["local_ip"],
                        device["tunnel_url"],
                        device["status"],
                        device["last_seen"],
                    ),
                )

            # -------------------------------------------------
            # RESET POSTGRESQL ID SEQUENCES
            # -------------------------------------------------
            pg.execute("""
                SELECT setval(
                    pg_get_serial_sequence('users', 'id'),
                    COALESCE((SELECT MAX(id) FROM users), 1),
                    true
                )
            """)

            pg.execute("""
                SELECT setval(
                    pg_get_serial_sequence('subscriptions', 'id'),
                    COALESCE((SELECT MAX(id) FROM subscriptions), 1),
                    true
                )
            """)

            pg.execute("""
                SELECT setval(
                    pg_get_serial_sequence('devices', 'id'),
                    COALESCE((SELECT MAX(id) FROM devices), 1),
                    true
                )
            """)

    print()
    print("===================================")
    print("MIGRATION SUCCESSFUL")
    print("===================================")

finally:
    sqlite_conn.close()
    pg_conn.close()
