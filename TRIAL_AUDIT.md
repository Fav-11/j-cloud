# J-Cloud — Seven-Day Full-Access Trial
## Stage 1 Audit and Stage 2 Design Proposal

**Status:** audit complete, awaiting approval. No source file, database row, migration or
production setting was changed while producing this report.

**Repositories inspected**

| Component | Path |
| --- | --- |
| Online control backend | `C:\Users\FAV-11\Documents\j-cloud project\online_backend.py` |
| Windows laptop server | `C:\Users\FAV-11\Documents\j-cloud project\server.py`, `relay_client.py` |
| Relay | `C:\Users\FAV-11\Documents\relay_r5\relay\` |
| Flutter app | `C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app\lib\` |
| Migrations | `C:\Users\FAV-11\Documents\j-cloud project\migrations\versions\` |

**Method:** direct inspection of the code paths that create accounts, resolve plans, apply
payments, authorize file access, authorize relay sessions and render subscription state.
Every statement below was checked against the files on disk. No endpoint or column was
assumed to exist.

---

## A. Confirmed existing behaviour

### A.1 Account creation

There are two creation paths, and both currently create the same starter subscription row.

1. **Email registration** — `POST /api/v1/auth/register` → `register_user()`
   (`online_backend.py`, decorator at 2387).
   - Rate limits by IP and by email, committed before the duplicate check.
   - Inserts `users`, then inserts `subscriptions (user_id, plan_name, status)`
     `VALUES (…, 'Locked', 'inactive')` in the same transaction (insert at 2483–2493).
   - Commits, then issues an access JWT and a phone refresh token.
   - Responds **201** with `token`, `phone_refresh_token`, `user`.

2. **Google sign-in** — `POST /api/v1/auth/google` → `google_sign_in()`
   (`online_backend.py` 2916). When the verified Google identity has no linked account,
   it inserts `users`, then the same `'Locked'` / `'inactive'` subscription row (insert at
   2984–2994), then `google_identities`, in one transaction.

**Authoritative registration-success point:** the commit of the `users` + `subscriptions`
insert in those two handlers. `POST /api/v1/auth/verify-email` only records
`users.email_verified_at` (migration `0009`); login does **not** require it. Therefore a
trial that starts "at registration" can be granted atomically in those two transactions.

### A.2 Authentication domains (deliberately separate)

- **Phone:** access JWT (`create_jwt`) + phone refresh token (`create_phone_refresh_token`,
  `phone_sessions`).
- **Laptop:** device session (`POST /api/v1/auth/device-session`) into `refresh_tokens`,
  plus a laptop access JWT. The laptop server stores its online access/refresh tokens as
  DPAPI-protected files (`save_online_user_token`, `request_online_refresh_token`).
- **Relay:** short-lived, single-use relay tokens minted by
  `POST /api/v1/relay/sessions/{id}/token`, validated against
  `POST /api/v1/relay/validate-session`, with a shared `X-Relay-Secret` for service calls.

Nothing in this audit proposes merging these.

### A.3 Where the plan actually lives

`public.subscriptions` (created by `_init_db_schema`, `online_backend.py` 753+):

```
id, user_id UNIQUE,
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
updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
```

The **paid entitlement is authoritative** in `basic_owned`, `premium_active` and
`premium_expires_at`. `plan_name` / `status` are denormalized display labels that are
rewritten lazily; `_relay_user_is_premium` explicitly does not trust `plan_name`.

### A.4 Plan resolution (single logical rule, two implementations)

`_plan_from_row(row)` (`online_backend.py` 1713) is the pure resolver:

```
premium_active = row.premium_active == 1
if premium_active and premium_expires_at is in the past:  premium_active = False
if premium_active:  Premium / active
elif basic_owned:   Basic / active
else:               Locked / inactive
```

`get_subscription_status(user_id)` (1810) repeats the same resolution over its own
connection and persists the lazy Premium downgrade. `_apply_premium_expiry()` (1780)
writes the downgrade on the caller's cursor.

`GET /api/v1/subscriptions/status` (1932) returns only:

```json
{"plan": "Premium|Basic|Locked", "status": "active|inactive"}
```

No expiry is exposed to any client today, for paid plans either.

### A.5 Laptop server: how it learns and enforces the plan

- `get_online_subscription_status(force=False, fail_closed=False)` (`server.py` 3049)
  calls `GET /api/v1/subscriptions/status` with its bearer token, uppercases `plan`,
  caches the result for **300 s**, refreshes the token on 401, and on network failure
  either serves the cache (local) or reports `LOCKED` (`fail_closed=True`).
- `require_subscription_access` (3177):
  - local/LAN request: `plan ∈ {BASIC, PREMIUM}` and `status == active`;
  - remote request (`is_remote_cloudflare_request`, 1729): **fresh** check,
    fail-closed, `plan == PREMIUM` and `status == active`.
- `require_premium_access` (3230): `plan == PREMIUM` and active.
- `consume_online_usage` (3251): `LOCKED`/inactive → 403; `PREMIUM` → unlimited;
  `BASIC` → `POST /api/v1/usage/consume` (fails closed with 503).
- `check_online_usage_allowance` (3456): read-only `GET /api/v1/usage/status`
  pre-check; Premium returns immediately.
- `is_remote_cloudflare_request` (1729) classifies by **socket peer**: private peer =
  LAN, loopback only counts as remote with a Cloudflare header, anything else = remote.
  The laptop relay client injects `X-JCloud-Relay: 1`, which this function treats as
  remote (see `relay_client.py` docstring).

**Endpoints protected by `require_subscription_access`:**
`browse_files` (5073), `recent_files` (5258), `download_file` (5423), `preview_file`
(5625), `upload_file` (5724), `rename_file` (6026), `delete_file` (6131) — plus
`create_folder` (6216) protected by `require_premium_access`.

**Additional direct Premium gates inside the laptop:**
- video preview (`preview_file`, 5666) → 402 unless PREMIUM;
- cloud save to Google Drive / OneDrive (`create_export`, 7182) → 403 if Locked,
  402 unless PREMIUM (fresh, fail-closed check);
- all relay sessions (below).

**Tunnel:** `startup_cloudflare_tunnel` (2848) starts cloudflared unconditionally at
laptop startup, regardless of plan. Exposure is still gated per request by the checks
above.

### A.6 Flutter app

- `ApiService` (`lib/services/api_service.dart`):
  - stores `_subscriptionPlan` / `_subscriptionStatus` (235–239), persisted in prefs,
    default `'Locked'` / `'inactive'`;
  - `fetchSubscriptionStatus()` (2118) calls `/api/v1/subscriptions/status`, stores both
    values (2155–2168);
  - remote-access decision (793–802): refresh status, then require
    `_subscriptionPlan.toUpperCase() == 'PREMIUM'`, otherwise `offline`.
- `subscription_screen.dart`: `_plan` (43); `_startPayment` (261) →
  `OnlineService.initializePaymentResult`; verification (143) →
  `OnlineService.verifyPayment`; rendering branches only on
  `locked` / `basic` / `premium` (1039–1050), with `_buildLockedCard` (717).
- `settings_tab.dart` `_planLabel` (357) displays `plan` or `plan_name`.
- Payment HTTP lives in `online_service.dart` (initialize 930/1009/1044, verify
  1125/1160). **There is no `lib/services/payment_service.dart` or
  `connection_service.dart`**; connection logic is in `api_service.dart` and
  `relay_service.dart`.
- Relay on the phone is reached only after the Premium gate above, and the relay itself
  re-checks entitlement.

### A.7 Payments (unchanged by this feature)

- `POST /api/v1/subscriptions/initialize` (4640): server-priced from
  `BASIC_PRICE_NGN = 499`, `PREMIUM_PRICE_NGN = 999`; Paystack metadata carries
  `user_id` and `plan_name`.
- `POST /api/v1/subscriptions/webhook` (5176): requires `x-paystack-signature`,
  HMAC-SHA512 with `PAYSTACK_SECRET_KEY`, ignores non-`charge.success`, re-verifies the
  reference directly with Paystack, then validates currency/amount/email.
- `POST /api/v1/subscriptions/verify` (5532): same verification, same applier.
- `_apply_paystack_entitlement` (4746) is the **single** application path:
  - `INSERT INTO paystack_transactions … ON CONFLICT (reference) DO NOTHING RETURNING id`
    → duplicate webhook/verify is an idempotent no-op;
  - Basic: `basic_owned = 1`, `plan_name = 'Basic'`;
  - Premium: locks the row `FOR UPDATE`, stacks 30 days on an unexpired term, or starts
    30 days from now; sets `premium_active = 1`, `premium_reference`,
    `premium_started_at`, `premium_expires_at`.
- Transient Paystack verification failure answers **503** so Paystack retries; refusals
  after a confirmed charge are recorded in `paystack_rejected_payments`.

### A.8 Relay authorization

- Session creation `POST /api/v1/relay/sessions` (5934) requires
  `_relay_user_is_premium` (5856) and both devices registered+active
  (`_relay_devices_for_user`, 5891).
- Token issuance (6146, check at 6175) and session validation (6289, check at 6361)
  repeat the same Premium check.
- `_relay_user_is_premium` reads only `premium_active` and `premium_expires_at` with
  lazy expiry — never `plan_name`.
- `GET /api/v1/relay/session-entitlement` (6539) returns live session IDs whose owner is
  no longer entitled. Its SQL (6563) is also column-based:
  `NOT (premium_active = 1 AND (premium_expires_at IS NULL OR premium_expires_at > now))`.
- `relay/entitlement.py` polls that endpoint (`EntitlementPoller`, interval from
  `relay/config.py` `entitlement_poll_interval`, fail limit
  `entitlement_fail_limit`), terminates flagged sessions at the next check with
  reason `unauthorized`, and deliberately does not drop sessions on backend outage until
  the fail limit.

### A.9 Devices

- `POST /api/v1/devices/register` (4020): Basic accounts may hold exactly one **active**
  laptop (`BASIC_LAPTOP_LIMIT = 1`, check at 4111). Premium and Locked have no limit;
  this is pre-existing behaviour.
- `DELETE /api/v1/devices/{device_id}` (4341): sets `status = 'revoked'`, revokes the
  device's `refresh_tokens`, and marks every non-revoked relay session involving it
  `revoked` for the relay revocation poller.
- Laptop `require_auth` (`server.py` 1418) verifies the local session, the local device
  row and, for device sessions, the online device status. A non-`active` online verdict
  deactivates the local device, deletes its local sessions and returns 401. A network
  failure may fall back to a cached `active` verdict for **LAN only**; remote requests
  never get that grace.
- Reactivation is only through `POST /api/v1/devices/{device_id}/reactivate` (4435).

### A.10 Quick Tunnel and relay bypass

Both transports present as remote to `is_remote_cloudflare_request`, so
`require_subscription_access` forces a fresh, fail-closed Premium check. A Locked or
Basic account cannot use either transport to read files, even though cloudflared keeps
running and the relay client stays connected.

---

## B. Existing subscription state model

### B.1 Stored state

| Field | Meaning |
| --- | --- |
| `basic_owned` | 0/1, permanent once purchased |
| `premium_active` | 0/1, cleared lazily on read after expiry |
| `premium_expires_at` | end of paid Premium term, UTC timestamp |
| `plan_name`, `status` | cached labels only; not authorization inputs |
| `upload_count`, `download_count`, `usage_date` | Basic daily counters |

### B.2 Effective states and transitions

```
                 register / Google new user
                            │
                            ▼
                         LOCKED  ◄──────────────┐
                            │                  │
        Basic payment       │      Premium     │ Premium expires and
        (basic_owned=1)     │      payment     │ basic_owned = 0
                            ▼                  │
                         BASIC ────────────────┤
                            │                  │
        Premium payment     ▼                  │
                        PREMIUM ───────────────┘
                     (30 days, stacking)
```

Rules as implemented:

- Premium wins over Basic while unexpired.
- Premium expiry is lazy: evaluated when the row is read, then persisted by
  `_apply_premium_expiry`.
- Basic never expires.
- Locked is the absence of both.
- A new account starts Locked; today there is no free access of any kind.

### B.3 Where the trial fits (proposed)

```
   registration ──► TRIAL (7 days, premium-equivalent access)
                        │
        ┌───────────────┼────────────────┐
        │               │                │
   trial ends      Basic paid       Premium paid
        │               │                │
        ▼               ▼                ▼
     LOCKED           BASIC           PREMIUM
   (or BASIC if     (immediately     (immediately;
    Basic was        effective)       30-day term)
    bought)
```

The trial is a fourth logical state but is stored as **trial timestamps plus the
existing paid columns**, not as a fake payment. It never writes `premium_active`,
`premium_reference` or `premium_expires_at`.

---

## C. Files and functions affected (proposed minimal scope)

### C.1 Database

| Object | Change |
| --- | --- |
| `public.subscriptions` | add `trial_started_at TIMESTAMP NULL`, `trial_expires_at TIMESTAMP NULL` |
| New migration | `0010_subscription_trial.py` (guarded, additive, no backfill) |

No new table, no new database, no change to `users`, `payments`, `devices`,
`relay_sessions` or RLS policies.

### C.2 Online backend (`online_backend.py`)

| Symbol | Change |
| --- | --- |
| `register_user` (2387) | create the trial in the same transaction as the account |
| `google_sign_in` (2916) | same trial creation on the new-user branch |
| `_plan_from_row` (1713) | recognise an active trial; report `is_trial` + trial timestamps |
| `get_subscription_status` (1810) | return `is_trial`, `trial_expires_at`, `trial_days_remaining` |
| `usage_status` (2061) | SELECT trial columns (row feeds `_plan_from_row`) |
| `consume_usage` (2186) | SELECT trial columns |
| `register_device` (4020) | SELECT trial columns |
| `reactivate_device` (4435) | SELECT trial columns |
| `_relay_user_is_premium` (5856) | treat an active trial as Premium-equivalent |
| `relay_session_entitlement` (6539) | include trial-active sessions in the entitled set |

No change to `initialize_payment`, `paystack_webhook`,
`verify_subscription_payment`, `_apply_paystack_entitlement`, `list_plans`,
login/JWT/refresh, device revoke, or any price constant.

### C.3 Laptop server

**No change required** under the recommended design, because the status endpoint keeps
reporting the access tier `Premium` while a trial is active. All existing gates
(`require_subscription_access`, `require_premium_access`, video preview, cloud exports,
usage, relay limits) then behave exactly as they do for a paying Premium user.

This is the single biggest reduction in risk: the 300 s cache, fail-closed remote check,
Quick Tunnel classification and relay client all stay untouched.

### C.4 Flutter

| File | Change |
| --- | --- |
| `lib/services/api_service.dart` | store `is_trial`, `trial_expires_at`, `trial_days_remaining`; expose getters; persist/clear |
| `lib/screens/subscription_screen.dart` | a Trial branch and trial card ("N days left", end date), with Basic/Premium still purchasable |
| `lib/screens/settings_tab.dart` | show "Premium (Trial)" instead of "Premium" while on trial |

No change to `online_service.dart` payment calls, Paystack flow, prices, relay service or
connection flow.

### C.5 Relay

No code change in `relay_r5`. The relay keeps consuming
`/api/v1/relay/session-entitlement`; only that endpoint's SQL and
`_relay_user_is_premium` gain trial awareness.

---

## D. Missing functionality

1. **No trial fields or logic exist anywhere.** A source-wide search for `trial` across
   the backend, relay, laptop and Flutter `lib/` returns nothing.
2. **No expiry is exposed to clients.** `/subscriptions/status` returns only
   `plan` and `status`, so Flutter cannot show a trial countdown or end date.
3. **Flutter has no fourth state.** The subscription screen branches only on
   Locked/Basic/Premium; a new plan string would render an empty screen, and a
   `Premium` + flag design needs an explicit trial branch.
4. **The laptop cannot distinguish trial from paid.** This is acceptable — and is the
   basis of the recommended design — but it means the laptop cannot display "Trial".
5. **Relay entitlement is paid-Premium only.** Trial users would be rejected at session
   creation and, worse, existing sessions would be terminated by the entitlement poller
   because `premium_active = 0`.
6. **Usage endpoints have no trial branch.** `consume_usage` falls through
   `plan == "Premium"` to the Basic counter path, so a new plan string would silently
   impose Basic limits.
7. **No trial tests, fixtures or controlled-clock hooks.**
8. **No trial reminder notification.** Not required by the specification; noted only.

Also note: the specification names `lib/services/payment_service.dart` and
`lib/services/connection_service.dart`, which do not exist. Their real equivalents are
`online_service.dart` + `subscription_screen.dart` (payments) and `api_service.dart` +
`relay_service.dart` (connection).

---

## E. Potential conflicts and risks

| # | Risk | Assessment |
| --- | --- | --- |
| 1 | **Relay cuts off trial sessions** | High if missed. `_relay_user_is_premium` and the session-entitlement SQL are column-based; both must accept an active trial. Otherwise a trial user connects successfully and is dropped at the next poll. |
| 2 | **Usage silently becomes Basic-limited** | High if a new `plan` string is introduced without touching `consume_usage`/`usage_status`. The recommended design avoids this entirely. |
| 3 | **Laptop rejects trial as non-Premium** | High if the status endpoint suddenly returns `Trial` before the laptop understands it. Keeping `premium` as the access tier removes the risk; a `Trial` wire value would require simultaneous laptop deployment. |
| 4 | **Basic laptop limit** | A trial mapped to Premium has no laptop limit. This matches "all Premium features" but must be confirmed as intended. |
| 5 | **Payment during trial** | Existing Premium terms start at payment time (`now + 30 days`), so paying on day 2 of a trial yields 32 days of access. Basic is recorded but stays masked by trial until expiry. No verification rule changes; this is a product decision. |
| 6 | **Trial expiry latency** | Laptop local/LAN checks use a 300 s cache; remote checks are always fresh; relay closes within one entitlement poll interval. A trial can therefore outlive its expiry by up to ~5 minutes on LAN. |
| 7 | **Trial farming** | Email verification exists (`email_verified_at`, migration 0009) but is not required to log in, so disposable addresses can create repeated trials. Out of scope unless requested. |
| 8 | **Quick Tunnel stays up** | cloudflared starts regardless of plan (pre-existing). Every remote request is still checked, so a Locked account gets 403, not files. No change needed. |
| 9 | **`plan_name` remains 'Locked' during trial** | Intentional: `plan_name`/`status` stay the paid-plan label, as today for new accounts. `/subscriptions/status` is authoritative. Avoids a lazy-write path for trial expiry. |
| 10 | **Existing users** | Migration adds nullable columns with no backfill; every pre-existing row stays NULL and therefore never gains a trial. Reinstall/logout cannot create one because the trial is created only inside the two account-creation transactions. |
| 11 | **Deployment order** | New backend code reads columns that must already exist. Migration must run first; old code ignores the columns, so the reverse order would produce 500s on every subscription read. |
| 12 | **Rollback** | Dropping the columns reverts trial users to Locked; paid entitlements are unaffected. Code rollback should precede migration downgrade. |

No conflict was found with: Paystack signature/amount/email checks, reference
uniqueness, duplicate webhook handling, device revocation, relay token single-use rules,
phone/laptop token separation, or the relay cryptographic protocol.

### E.1 The one architectural decision to approve

Two viable representations:

**Option B — recommended: trial fields, access tier stays `Premium`.**
`/subscriptions/status` returns:

```json
{
  "plan": "Premium",
  "status": "active",
  "is_trial": true,
  "trial_started_at": "2026-10-30T09:00:00",
  "trial_expires_at": "2026-11-06T09:00:00",
  "trial_days_remaining": 7
}
```

No payment is implied: `premium_active = 0`, `premium_reference = NULL`; the trial is
explicit in its own columns and in `is_trial`. Flutter renders "Trial". Every laptop,
usage and relay-paid check keeps working unchanged; only the two relay column checks must
learn about trials.

**Option C — stricter wire label: `plan: "Trial"` plus `entitlement: "premium"`.**
More literal in logs, but requires the laptop to read the new `entitlement` field, the
phone remote gate to accept it, and every `plan` comparison to be audited. It also makes
deployment order matter for new sign-ups. Roughly 15 decision points instead of 3.

Unless the wire label itself is a requirement, Option B is the smallest safe change and
the one this report recommends.

---

## F. Proposed implementation (Option B)

### F.1 Trial creation

One helper in `online_backend.py`, called from exactly the two account-creation
transactions:

```sql
INSERT INTO subscriptions (
    user_id, plan_name, status, trial_started_at, trial_expires_at
)
VALUES (
    %s, 'Locked', 'inactive',
    CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP + INTERVAL '7 days'
)
```

- Start time is the database clock, not the app server's and never the phone's.
- Duration is exactly 7 × 24 h, inclusive of the registration transaction.
- The row is written once; nothing updates the trial columns afterwards.
- `trial_started_at` doubles as "trial already consumed" — no third column is needed.

### F.2 Effective entitlement

`_plan_from_row` gains, after the paid-Premium branch and before Basic:

```
trial_active = trial_started_at is not null and now < trial_expires_at
if trial_active:
    Premium / active, is_trial = True, trial_expires_at, days_remaining
```

Ordering is deliberate:

| Situation | Result |
| --- | --- |
| paid Premium active | Premium, `is_trial false` (trial hidden) |
| trial active | Premium, `is_trial true` |
| trial expired, Basic owned | Basic |
| trial expired, no plan | Locked |

`get_subscription_status` uses the same resolver (preserving the lazy Premium-expiry
write) and adds the trial metadata to its response. Existing keys keep their meaning and
type, so the laptop needs no change.

`trial_days_remaining` is computed server-side as
`ceil((trial_expires_at - utcnow) / 1 day)`, clamped at 0.

### F.3 Enforcement points that must change

1. `_relay_user_is_premium` — also true when
   `trial_started_at IS NOT NULL AND trial_expires_at > now`.
2. `relay_session_entitlement` SQL — the entitled predicate becomes
   `(premium_active = 1 AND premium not expired) OR (trial active)`, so trial sessions
   stay up and are dropped correctly after expiry.
3. The five SELECTs that feed `_plan_from_row` must include the two new columns.
4. `get_subscription_status`'s SELECT likewise.

Nothing else in the laptop, relay or payment paths changes.

### F.4 Flutter

- Parse and persist the three new fields alongside plan/status.
- Show a Trial card on the subscription screen: "Free trial", days remaining, end date,
  and what happens at expiry (Locked, or Basic if Basic was purchased), with both plans
  still purchasable.
- Settings badge shows "Premium (Trial)".
- Existing Locked screen is the post-expiry state; no new screen.
- All expiry text is derived from the server timestamp; no local clock arithmetic
  decides entitlement.

### F.5 Explicitly unchanged

Pricing, plan catalogue, Paystack initialization/verification/webhook, duplicate-payment
protection, JWT/refresh rotation, device registration/revocation, relay protocol and
tokens, Quick Tunnel, local file storage and permissions, and every existing paid
entitlement.

---

## G. Database migration proposal — `0010_subscription_trial.py`

```python
"""Seven-day trial timestamps on subscriptions.

Additive and nullable. Existing rows are NOT backfilled, so no existing
account can acquire a trial. Owner applies via jcloud_migrate.ps1.
"""

revision = "0010"
down_revision = "0009"


def upgrade():
    op.execute("""DO $$ BEGIN
        IF to_regclass('public.subscriptions') IS NULL THEN
            RAISE EXCEPTION 'Stopped: public.subscriptions is missing';
        END IF;
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema='public' AND table_name='subscriptions'
                     AND column_name='trial_started_at') THEN
            RAISE EXCEPTION 'Stopped: trial columns already exist';
        END IF;
    END $$""")
    op.execute("ALTER TABLE public.subscriptions "
               "ADD COLUMN trial_started_at TIMESTAMP NULL, "
               "ADD COLUMN trial_expires_at TIMESTAMP NULL")
    op.execute("ALTER TABLE public.subscriptions "
               "ADD CONSTRAINT subscriptions_trial_window_check CHECK ("
               "  (trial_started_at IS NULL AND trial_expires_at IS NULL)"
               "  OR (trial_started_at IS NOT NULL AND trial_expires_at IS NOT NULL"
               "      AND trial_expires_at > trial_started_at))")


def downgrade():
    op.execute("ALTER TABLE public.subscriptions "
               "DROP CONSTRAINT IF EXISTS subscriptions_trial_window_check")
    op.execute("ALTER TABLE public.subscriptions "
               "DROP COLUMN IF EXISTS trial_expires_at, "
               "DROP COLUMN IF EXISTS trial_started_at")
```

Notes:

- `TIMESTAMP` (without time zone) matches every existing column in this schema; values
  remain naive UTC by convention.
- No index is proposed: lookups are by `user_id`, which is already `UNIQUE`; trial
  columns are only read with the row.
- No RLS change: the `subscriptions` policy is unchanged from migration `0002`.
- No backfill, no default, no `NOT NULL`.
- Apply with `jcloud_migrate.ps1 upgrade` **before** deploying backend code.
- Rollback order: revert backend code, then `downgrade-one`. Dropping the columns loses
  only trial history; paid entitlements are untouched.

---

## H. Test plan

### H.1 Unit / pure logic

1. `_plan_from_row` matrix: no row; Locked; Basic; paid Premium; expired Premium;
   active trial; trial + Basic; trial + paid Premium; trial expired + Basic;
   trial expired + nothing; trial boundary at exactly `expires_at` (inactive).
2. `trial_days_remaining` rounding at 6 d 23 h, 1 h, 0 h, negative.
3. Response contract: existing keys unchanged; new keys present and typed.

### H.2 Functional (staging backend + database)

1. Email registration: 201; exactly one subscription row; `trial_started_at` and
   `trial_expires_at` differ by exactly 604800 s; status reports `is_trial true`.
2. Google new-user sign-in: same assertions.
3. Existing Premium, Basic and Locked fixtures (trial columns NULL): plans unchanged
   and `is_trial false`.
4. Login and reinstall: no new trial row or timestamp change.
5. Controlled expiry: set `trial_expires_at` in the staging DB (or freeze time), then
   status → Locked; a Basic-owned fixture → Basic.
6. Expired trial + Basic payment → Basic active.
7. Trial + Premium payment → Premium, `is_trial false`; trial columns unchanged;
   duplicate webhook does not add a second term.
8. Trial + Basic payment during trial → still trial-Premium until expiry, then Basic.
9. Usage: trial upload/download succeeds with no counter increment; after expiry,
   Locked → 403.
10. Device registration: second active laptop allowed during trial; existing Basic
    limit unchanged for Basic accounts.

### H.3 Laptop / transport

1. Trial: LAN browse/download/upload/rename/delete allowed.
2. Trial: remote via Cloudflare and via relay allowed (fresh check returns Premium).
3. Trial: video preview and Google Drive/OneDrive export allowed.
4. After expiry: LAN → 403 for all file endpoints; create-folder → 403; video → 402;
   cloud save → 403/402; remote → 403 with the Premium message.
5. Quick Tunnel and relay bypass attempts as a Locked account still return 403
   (header spoofing from a private peer remains classified as LAN).
6. Cached-plan latency: after expiry, remote is blocked immediately, LAN within 300 s.

### H.4 Relay

1. Create session, mint token, validate session during trial → all succeed.
2. `/relay/session-entitlement` does not list trial sessions.
3. After simulated expiry, the session appears in the next poll and is closed with
   `unauthorized`; a client cannot mint a new token.
4. Poll failure does not drop trial sessions before the fail limit.
5. Device revoke still revokes relay sessions during a trial.

### H.5 Security / concurrency

1. No API accepts client-supplied trial fields (attempt via register/payment payloads is
   ignored or 422).
2. Re-registering an existing email does not create a second row or trial.
3. Changing the phone clock does not extend the trial (server timestamps only).
4. Two concurrent webhook deliveries: one entitlement application, one no-op.
5. Concurrent status reads during expiry: consistent answer, no double downgrade.
6. Phone/laptop tokens remain role-separated; relay `X-Relay-Secret` endpoints reject
   user tokens.

### H.6 Data preservation and regression

1. File bytes, folders and local DB rows are unchanged before/after expiry and payment.
2. Full existing suites: `pytest` in `relay_r5`, the laptop relay E2E
   (`test_relay_client_e2e.py`), and `flutter test` for the app.
3. Migration: upgrade on a staging copy, verify no row was backfilled, verify downgrade
   restores the prior schema.

### H.7 Manual acceptance (staging only)

Register → trial banner and end date → kill/relaunch → still trial → logout/login →
still trial → force expiry → Locked screen → pay Basic → Basic → pay Premium →
Premium. Repeat file operations over LAN, tunnel and relay.

---

## I. Direct answers to the 15 audit questions

| # | Question | Finding |
| --- | --- | --- |
| 1 | Where is an account created? | `register_user` (email) and the new-user branch of `google_sign_in` in `online_backend.py`. |
| 2 | Authoritative registration-success point? | The commit of the `users` + `subscriptions` inserts in those handlers (HTTP 201 / session response). Email verification is not required to log in. |
| 3 | Where are Basic/Premium/Locked stored? | `public.subscriptions`: `basic_owned`, `premium_active`, `premium_expires_at`; `plan_name`/`status` are lazy labels. |
| 4 | How is Premium determined? | `_plan_from_row` / `get_subscription_status` on the backend; `_relay_user_is_premium` and the entitlement SQL for relay. |
| 5 | How does the laptop get subscription info? | `get_online_subscription_status` → `GET /api/v1/subscriptions/status`, 300 s cache, 401 refresh, fail-closed for remote. |
| 6 | How does Flutter receive/display it? | `ApiService.fetchSubscriptionStatus` stores plan/status in prefs; subscription screen and settings render them. |
| 7 | How are Paystack payments verified/applied? | Webhook HMAC-SHA512 + direct Paystack re-verification; `/subscriptions/verify`; one shared `_apply_paystack_entitlement`. |
| 8 | Unique references / duplicate webhooks? | `paystack_transactions.reference UNIQUE` + `ON CONFLICT DO NOTHING RETURNING id`; duplicate delivery cannot re-apply. |
| 9 | Which endpoints authorize file operations? | Browse, recent, download, preview, upload, rename, delete via `require_subscription_access`; create-folder via `require_premium_access`; exports via usage + Premium checks. |
| 10 | Which endpoints enforce Premium-only remote access? | Every `require_subscription_access` route when `is_remote_cloudflare_request` is true; create-folder; video preview; cloud exports; relay session/token/validate. |
| 11 | How does the relay validate Premium? | `_relay_user_is_premium` at create/token/validate, plus the entitlement poller and `/relay/session-entitlement`. |
| 12 | Expired/revoked devices? | Online `revoke_device` marks revoked, kills refresh tokens and relay sessions; laptop `require_auth` re-checks online status, deactivates locally, deletes local sessions; LAN-only cached grace on outage. |
| 13 | Can existing accounts be distinguished? | Yes: all existing rows keep `trial_started_at = NULL`; only new inserts set it. |
| 14 | Any existing trial fields/logic? | None. A source-wide search returns no match. |
| 15 | Conflicting transitions? | Relay entitlement (highest), usage fall-through, laptop plan parsing, Basic laptop limit, payment-during-trial term, and the 300 s LAN cache. All addressed or explicitly accepted in E. |

---

## J. Stage 2 conclusion and approval request

The existing architecture already has the two properties this feature needs: **one
authoritative entitlement resolution** and **lazy server-side expiry**. A seven-day trial
is therefore an additive change to one table, one resolver, two account-creation
transactions, two relay checks and one Flutter screen.

Recommended scope: **Option B** (trial timestamps + `is_trial`, access tier remains
`Premium`) because it adds zero enforcement points on the laptop and cannot regress paid
or locked accounts.

Not started, pending approval:

- migration `0010`;
- backend trial creation and status metadata;
- relay helper and entitlement SQL;
- Flutter trial card and settings label;
- tests in H.

Open decisions for the approver:

1. Option B vs Option C (wire label `Trial`).
2. Laptop limit during trial: unlimited (recommended, Premium-equivalent) or one.
3. Payment during trial: keep the existing 30-days-from-payment rule, or defer the paid
   term to trial end (larger change; not recommended).
4. Whether to gate trials on verified email to reduce trial farming (not in scope).
5. Whether the trial end should notify the user (not in scope).
