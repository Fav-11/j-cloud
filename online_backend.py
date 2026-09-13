# online_backend.py
import sqlite3
import datetime
import hmac
import hashlib
import os
from typing import Optional
from fastapi import FastAPI, HTTPException, Depends, Header, Request, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr
import jwt
import requests
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------
SECRET_KEY = os.getenv("JWT_SECRET")
if not SECRET_KEY:
    raise RuntimeError("JWT_SECRET environment variable is required")
ALGORITHM = "HS256"
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY")
if not PAYSTACK_SECRET_KEY:
    raise RuntimeError("PAYSTACK_SECRET_KEY environment variable is required")
DB_NAME = "online_control.db"
# ---------------------------------------------------------
# Subscription Plans
# ---------------------------------------------------------
BASIC_PRICE_NGN = 499
PREMIUM_PRICE_NGN = 999

BASIC_UPLOAD_LIMIT = 10
BASIC_DOWNLOAD_LIMIT = 10

BASIC_LAPTOP_LIMIT = 1

app = FastAPI(
    title="My Cloud Online Control Backend",
    description="Centralized authentication, device pairing, and Paystack subscription service.",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# ---------------------------------------------------------
# Subscription Plans
# ---------------------------------------------------------
BASIC_PRICE_NGN = 499
PREMIUM_PRICE_NGN = 999

BASIC_UPLOAD_LIMIT = 10
BASIC_DOWNLOAD_LIMIT = 10

BASIC_LAPTOP_LIMIT = 1

# ---------------------------------------------------------
# Database Setup
# ---------------------------------------------------------
def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    def migrate_subscription_table():
     with get_db() as conn:
        cursor = conn.cursor()

        columns = {
            "basic_owned": "INTEGER DEFAULT 0",
            "basic_purchase_reference": "TEXT",
            "basic_purchased_at": "TIMESTAMP",
            "premium_active": "INTEGER DEFAULT 0",
            "premium_reference": "TEXT",
            "premium_started_at": "TIMESTAMP",
            "premium_expires_at": "TIMESTAMP",
            "upload_count": "INTEGER DEFAULT 0",
            "download_count": "INTEGER DEFAULT 0",
            "usage_date": "TEXT",
        }

        existing_columns = {
            row["name"]
            for row in cursor.execute(
                "PRAGMA table_info(subscriptions)"
            ).fetchall()
        }

        for column_name, column_definition in columns.items():
            if column_name not in existing_columns:
                cursor.execute(
                    f"ALTER TABLE subscriptions ADD COLUMN "
                    f"{column_name} {column_definition}"
                )

        conn.commit()

    migrate_subscription_table()
    with get_db() as conn:
        cursor = conn.cursor()
        
        # Users Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Devices (Paired Laptops) Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                device_id TEXT UNIQUE NOT NULL,
                device_name TEXT NOT NULL,
                local_ip TEXT,
                tunnel_url TEXT,
                status TEXT DEFAULT 'active',
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id)
            )
        """)
        
        # Subscriptions Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS subscriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER UNIQUE NOT NULL,

        plan_name TEXT DEFAULT 'Locked',
        status TEXT DEFAULT 'inactive',

        basic_owned INTEGER DEFAULT 0,
        basic_purchase_reference TEXT,
        basic_purchased_at TIMESTAMP,

        premium_active INTEGER DEFAULT 0,
        premium_reference TEXT,
        premium_started_at TIMESTAMP,
        premium_expires_at TIMESTAMP,

        upload_count INTEGER DEFAULT 0,
        download_count INTEGER DEFAULT 0,
        usage_date TEXT,

        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

        FOREIGN KEY (user_id) REFERENCES users(id)
    )
""")

def migrate_devices_table():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    columns = [
        row[1]
        for row in cursor.execute("PRAGMA table_info(devices)").fetchall()
    ]

    if "tunnel_url" not in columns:
        cursor.execute(
            "ALTER TABLE devices ADD COLUMN tunnel_url TEXT"
        )

    conn.commit()
    conn.close()
    migrate_devices_table()

init_db()

# ---------------------------------------------------------
# Models
# ---------------------------------------------------------
class UserRegister(BaseModel):
    email: EmailStr
    username: str
    password: str

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class DeviceRegister(BaseModel):
    device_id: str
    device_name: str
    local_ip: Optional[str] = None
    tunnel_url: Optional[str] = None

class PaymentInit(BaseModel):
    plan_name: str
    
    
class UsageConsume(BaseModel):
    operation: str
# ---------------------------------------------------------
# Auth Helpers
# ---------------------------------------------------------
def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()

def create_jwt(data: dict) -> str:
    payload = data.copy()
    payload["exp"] = datetime.datetime.utcnow() + datetime.timedelta(days=30)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)

security_scheme = HTTPBearer()

def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security_scheme)):
    token = credentials.credentials
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired or is invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )
def get_subscription_status(user_id: int):
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT
            plan_name,
            status,
            basic_owned,
            premium_active,
            premium_expires_at
        FROM subscriptions
        WHERE user_id = ?
    """, (user_id,))

    subscription = cursor.fetchone()

    if not subscription:
        conn.close()
        return {
            "plan": "Locked",
            "status": "inactive",
        }

    # Check whether Premium has expired
    if subscription["premium_active"] == 1:
        expires_at = subscription["premium_expires_at"]

        if expires_at:
            expiry = datetime.datetime.fromisoformat(expires_at)

            if datetime.datetime.utcnow() >= expiry:
                cursor.execute("""
                    UPDATE subscriptions
                    SET
                        premium_active = 0,
                        plan_name = CASE
                            WHEN basic_owned = 1 THEN 'Basic'
                            ELSE 'Locked'
                        END,
                        status = CASE
                            WHEN basic_owned = 1 THEN 'active'
                            ELSE 'inactive'
                        END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = ?
                """, (user_id,))

                conn.commit()

                subscription = dict(subscription)
                subscription["premium_active"] = 0

    # Determine the user's current plan
    if subscription["premium_active"] == 1:
        plan = "Premium"
        status = "active"

    elif subscription["basic_owned"] == 1:
        plan = "Basic"
        status = "active"

    else:
        plan = "Locked"
        status = "inactive"

    conn.close()

    return {
        "plan": plan,
        "status": status,
    }    

@app.get("/api/v1/subscriptions/status")
def subscription_status(
    user: dict = Depends(get_current_user)
):
    return get_subscription_status(user["user_id"])

# ---------------------------------------------------------
# Usage Limits
# ---------------------------------------------------------

@app.get("/api/v1/usage/status")
def usage_status(
    user: dict = Depends(get_current_user)
):
    user_id = user["user_id"]

    # Make sure Premium expiry is handled first
    subscription = get_subscription_status(user_id)

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT
            upload_count,
            download_count,
            usage_date
        FROM subscriptions
        WHERE user_id = ?
    """, (user_id,))

    row = cursor.fetchone()

    if not row:
        conn.close()

        return {
            "plan": "Locked",
            "uploads_used": 0,
            "uploads_limit": 0,
            "downloads_used": 0,
            "downloads_limit": 0,
        }

    today = datetime.datetime.utcnow().date().isoformat()

    if row["usage_date"] != today:
        cursor.execute("""
            UPDATE subscriptions
            SET
                upload_count = 0,
                download_count = 0,
                usage_date = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
        """, (today, user_id))

        conn.commit()

        upload_count = 0
        download_count = 0
    else:
        upload_count = row["upload_count"] or 0
        download_count = row["download_count"] or 0

    conn.close()

    plan = subscription["plan"]

    if plan == "Premium":
        return {
            "plan": "Premium",
            "uploads_used": upload_count,
            "uploads_limit": None,
            "downloads_used": download_count,
            "downloads_limit": None,
        }

    if plan == "Basic":
        return {
            "plan": "Basic",
            "uploads_used": upload_count,
            "uploads_limit": BASIC_UPLOAD_LIMIT,
            "downloads_used": download_count,
            "downloads_limit": BASIC_DOWNLOAD_LIMIT,
        }

    return {
        "plan": "Locked",
        "uploads_used": 0,
        "uploads_limit": 0,
        "downloads_used": 0,
        "downloads_limit": 0,
    }


@app.post("/api/v1/usage/consume")
def consume_usage(
    usage: UsageConsume,
    user: dict = Depends(get_current_user)
):
    user_id = user["user_id"]
    operation = usage.operation.strip().lower()

    if operation not in ("upload", "download"):
        raise HTTPException(
            status_code=400,
            detail="Invalid usage operation."
        )

    # Check current subscription
    subscription = get_subscription_status(user_id)
    plan = subscription["plan"]

    # Locked users cannot use file operations
    if plan == "Locked":
        raise HTTPException(
            status_code=403,
            detail="An active subscription is required."
        )

    # Premium has no usage limit
    if plan == "Premium":
        return {
            "allowed": True,
            "plan": "Premium",
            "unlimited": True,
        }

    # -----------------------------------------------------
    # Basic plan — enforce daily limit
    # -----------------------------------------------------

    limit = (
        BASIC_UPLOAD_LIMIT
        if operation == "upload"
        else BASIC_DOWNLOAD_LIMIT
    )

    column = (
        "upload_count"
        if operation == "upload"
        else "download_count"
    )

    today = datetime.datetime.utcnow().date().isoformat()

    conn = get_db()

    try:
        # Prevent two simultaneous requests from bypassing
        # the daily limit.
        conn.execute("BEGIN IMMEDIATE")

        cursor = conn.cursor()

        cursor.execute("""
            SELECT
                upload_count,
                download_count,
                usage_date
            FROM subscriptions
            WHERE user_id = ?
        """, (user_id,))

        row = cursor.fetchone()

        if not row:
            conn.rollback()

            raise HTTPException(
                status_code=403,
                detail="Subscription record not found."
            )

        # Reset counters when a new day starts
        if row["usage_date"] != today:
            cursor.execute("""
                UPDATE subscriptions
                SET
                    upload_count = 0,
                    download_count = 0,
                    usage_date = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ?
            """, (today, user_id))

        # Atomically consume one operation
        cursor.execute(
            f"""
            UPDATE subscriptions
            SET
                {column} = {column} + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
              AND {column} < ?
            """,
            (user_id, limit)
        )

        if cursor.rowcount == 0:
            conn.rollback()

            used = (
                row["upload_count"] or 0
                if operation == "upload"
                else row["download_count"] or 0
            )

            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"Daily {operation} limit reached.",
                    "operation": operation,
                    "used": used,
                    "limit": limit,
                }
            )

        conn.commit()

        return {
            "allowed": True,
            "plan": "Basic",
            "unlimited": False,
            "operation": operation,
            "limit": limit,
        }

    except HTTPException:
        raise

    except Exception:
        conn.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to update usage."
        )

    finally:
        conn.close()
    
# ---------------------------------------------------------
# Auth Endpoints
# ---------------------------------------------------------
@app.get("/api/v1/auth/me")
def get_me(current_user: dict = Depends(get_current_user)):
    return {
        "id": current_user["user_id"],
        "email": current_user["email"],
        "username": current_user["username"],
    }
@app.post("/api/v1/auth/register", status_code=201)
def register_user(user: UserRegister):
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("SELECT id FROM users WHERE email = ?", (user.email,))
    if cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Email already registered")
    
    pwd_hash = hash_password(user.password)
    cursor.execute(
        "INSERT INTO users (email, username, password_hash) VALUES (?, ?, ?)",
        (user.email, user.username, pwd_hash)
    )
    user_id = cursor.lastrowid
    
   # Initialize locked subscription
    cursor.execute(
    "INSERT INTO subscriptions (user_id, plan_name, status) VALUES (?, 'Locked', 'inactive')",
    (user_id,)
)
    conn.commit()
    conn.close()
    
    token = create_jwt({"user_id": user_id, "email": user.email, "username": user.username})
    return {"token": token, "user": {"id": user_id, "email": user.email, "username": user.username}}

@app.post("/api/v1/auth/login")
def login_user(credentials: UserLogin):
    conn = get_db()
    cursor = conn.cursor()
    
    pwd_hash = hash_password(credentials.password)
    cursor.execute(
        "SELECT id, email, username FROM users WHERE email = ? AND password_hash = ?",
        (credentials.email, pwd_hash)
    )
    user = cursor.fetchone()
    conn.close()
    
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    token = create_jwt({"user_id": user["id"], "email": user["email"], "username": user["username"]})
    return {
        "token": token,
        "user": {"id": user["id"], "email": user["email"], "username": user["username"]}
    }


@app.get("/api/v1/auth/me")
def get_user_profile(user: dict = Depends(get_current_user)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute
    ("SELECT user_id, plan_name, status, expires_at FROM subscriptions WHERE user_id = ?", (user["user_id"],))
    sub = cursor.fetchone()
    conn.close()
    
    return {
        "user": user,
        "subscription": dict(sub) if sub else {"plan_name": "Free", "status": "active"}
    }
@app.get("/api/v1/subscriptions/status")
def subscription_status(user: dict = Depends(get_current_user)):
    return get_subscription_status(user["user_id"])


# ---------------------------------------------------------
# Device Pairing Endpoints
# ---------------------------------------------------------
@app.post("/api/v1/devices/register")
def register_device(device: DeviceRegister, user: dict = Depends(get_current_user)):
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("""
       INSERT INTO devices (user_id, device_id, device_name, local_ip, tunnel_url, last_seen)
VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
       ON CONFLICT(device_id) DO UPDATE SET
    user_id = excluded.user_id,
    device_name = excluded.device_name,
    local_ip = excluded.local_ip,
    tunnel_url = excluded.tunnel_url,
    last_seen = CURRENT_TIMESTAMP
    """,(
    user["user_id"],
    device.device_id,
    device.device_name,
    device.local_ip,
    device.tunnel_url
))
    
    conn.commit()
    conn.close()
    return {"message": "Device registered successfully", "device_id": device.device_id}

@app.get("/api/v1/devices")
def list_devices(user: dict = Depends(get_current_user)):
    print("DEVICES DEBUG - USER:", user)
    conn = get_db()
    cursor = conn.cursor()
    print("DEVICES DEBUG - DB:", DB_NAME)
    rows = cursor.execute(
    "SELECT id, user_id, device_id, tunnel_url FROM devices"
     ).fetchall()

    print("DEVICES DEBUG - ROWS:", [tuple(row) for row in rows]) 

    print("DEVICES DEBUG - USER ID:", repr(user["user_id"]), type(user["user_id"]))

    test = cursor.execute(
    "SELECT user_id, typeof(user_id) FROM devices"
    ).fetchall()

    print("DEVICES DEBUG - STORED USER ID:", [tuple(row) for row in test])
    user_id = user["user_id"]

    print("DEVICES TEST USER ID:", repr(user_id), type(user_id))

    cursor.execute(
    "SELECT device_id, device_name, local_ip, tunnel_url, status, last_seen "
    "FROM devices WHERE user_id = ?",
    (user_id,)
)

    raw_rows = cursor.fetchall()

    print("DEVICES TEST MATCHING ROWS:", [tuple(row) for row in raw_rows])

    devices = [dict(row) for row in raw_rows]
    print("DEVICES DEBUG - FILTERED DEVICES:", devices)
    conn.close()

    return {"devices": devices}

# ---------------------------------------------------------
# Paystack Subscription & Billing Endpoints
# ---------------------------------------------------------
@app.post("/api/v1/subscriptions/initialize")
def initialize_payment(
    payment: PaymentInit,
    user: dict = Depends(get_current_user)
):
    """Initializes a Paystack transaction using server-controlled pricing."""
    print("================================")
    print("PAYMENT REQUEST RECEIVED")
    print("PLAN:", payment.plan_name)
    print("USER ID:", user["user_id"])
    print("USER EMAIL:", user["email"])
    print("================================")
    """Initializes a Paystack transaction using server-controlled pricing."""

    plan_name = payment.plan_name.strip().lower()

    if plan_name == "basic":
        amount_kobo = BASIC_PRICE_NGN * 100

    elif plan_name == "premium":
        amount_kobo = PREMIUM_PRICE_NGN * 100

    else:
        raise HTTPException(
            status_code=400,
            detail="Invalid subscription plan."
        )

    url = "https://api.paystack.co/transaction/initialize"

    headers = {
        "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
        "Content-Type": "application/json"
    }

    payload = {
        "email": user["email"],
        "amount": amount_kobo,
        "metadata": {
            "user_id": user["user_id"],
            "plan_name": plan_name
        }
    }

    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=10
        )

        res_data = response.json()

        if res_data.get("status"):
            return {
                "authorization_url": res_data["data"]["authorization_url"],
                "access_code": res_data["data"]["access_code"],
                "reference": res_data["data"]["reference"],
                "plan_name": plan_name,
                "amount_kobo": amount_kobo
            }
        print("PAYSTACK RESPONSE:", res_data)

        raise HTTPException(
            status_code=400,
            detail=res_data.get("message", "Paystack error")
        )

    except requests.RequestException as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to connect to Paystack: {str(e)}"
        )
@app.post("/api/v1/subscriptions/webhook")
async def paystack_webhook(request: Request):
    """Secure webhook for Paystack server-to-server transaction verification."""

    body = await request.body()
    paystack_signature = request.headers.get("x-paystack-signature")

    if not paystack_signature:
        raise HTTPException(
            status_code=400,
            detail="Missing signature header"
        )

    # Verify HMAC SHA512 signature
    expected_signature = hmac.new(
        PAYSTACK_SECRET_KEY.encode("utf-8"),
        body,
        hashlib.sha512
    ).hexdigest()

    if not hmac.compare_digest(
        paystack_signature,
        expected_signature
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid signature"
        )

    data = await request.json()
    event = data.get("event")

    if event == "charge.success":

        tx_data = data.get("data", {})

        reference = tx_data.get("reference")
        metadata = tx_data.get("metadata", {})

        user_id = metadata.get("user_id")
        plan_name = metadata.get("plan_name", "").strip().lower()

        if not user_id:
            return {"status": "success"}

        if not reference:
            return {"status": "success"}

        conn = get_db()
        cursor = conn.cursor()

        # ---------------------------------------------------------
        # BASIC — ₦499 one-time purchase
        # ---------------------------------------------------------
        if plan_name == "basic":

            cursor.execute("""
                UPDATE subscriptions
                SET
                    plan_name = 'Basic',
                    status = 'active',
                    basic_owned = 1,
                    basic_purchase_reference = ?,
                    basic_purchased_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ?
            """, (
                reference,
                user_id
            ))

        # ---------------------------------------------------------
        # PREMIUM — ₦999/month
        # ---------------------------------------------------------
        elif plan_name == "premium":

            expiry = (
                datetime.datetime.utcnow()
                + datetime.timedelta(days=30)
            )

            cursor.execute("""
                UPDATE subscriptions
                SET
                    plan_name = 'Premium',
                    status = 'active',
                    premium_active = 1,
                    premium_reference = ?,
                    premium_started_at = CURRENT_TIMESTAMP,
                    premium_expires_at = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ?
            """, (
                reference,
                expiry,
                user_id
            ))

        conn.commit()
        conn.close()

    return {"status": "success"}
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("online_backend:app", host="0.0.0.0", port=9000, reload=True)