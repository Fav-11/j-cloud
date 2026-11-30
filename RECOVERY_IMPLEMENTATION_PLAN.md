# Recovery Step 5 — Implementation Plan (Revised for Option A; Approved for Staged Local Implementation)

**Status:** Final scope explicitly approved by the owner on 2026-11-21 for staged local implementation and testing only. No deployment, production migration, commit, or push is authorized.
**Design basis:** `SECURITY_REVIEW_MASTER_ROADMAP.md` Decisions 3–28, including the Decision 21 amendment (phone-generated secret) and Decision 28 (same-network Resume).
**Prepared:** 2026-11-21. **Revised:** 2026-11-22 (Checkpoints 1–5 locally complete; deployment-blocking verification outstanding).

This revision:

1. Records **Option A — same-network Resume** and removes the remote/pending-transport alternatives.
2. Defines how the phone rediscovers the original laptop without trusting an address or a supplied fingerprint.
3. Defines a **phone-side pending certificate pin** established during the original check-code pairing, never trust-on-first-use.
4. Replaces timestamp-window compensation with **exact row-ID correlation** for refresh tokens and local sessions.
5. Adds a **user-first lock order and shared per-device database lock** for every refresh-token and device-status mutation, because the attempt-row lock alone cannot stop a concurrent token insert and the device lock alone cannot prevent a user-foreign-key deadlock.
6. Replaces the assumed `/24` sweep with **actual interface prefix lengths** and a strictly bounded scan.
7. Confirms the seven recovery-secret safeguards and their remaining limitations.
8. Reviews migration 0014, tests, rollout, and the authority boundaries.

**It does not approve or begin implementation.** It is ready for the user's separate final approval.

---

## 1. Verified current behavior (read-only inspection)

### 1.1 Laptop — `server.py`

| Area | Current behavior |
|---|---|
| Pair start | `pair_start` (`POST /api/v1/system/pair/start`) creates one in-memory `_pair_session` with a laptop nonce, TTL, and the certificate's SHA-256. No account, phone, or device identity is involved. |
| Code reveal | `pair_reveal` accepts the phone nonce once, derives the 6-digit code, and shows it on the laptop. |
| Pair commit | `pair_device` (`POST /api/v1/system/pair`) runs under `_pairing_session_transaction`. The decorator atomically claims the session and ends it on unexpected failure, except for the confirmed removed-device retry. |
| Verified side-effect order | 1. `get_online_user` (may refresh the phone's access token) → 2. `save_online_user_token` → 3. `register_with_online_backend` → 4. `get_or_create_local_user` → 5. delete local sessions for a device changing owners → 6. `save_active_pairing` → 7. `request_online_refresh_token` → 8. `save_online_refresh_token` → 9. `try_pair_device` → 10. `issue_session` → 11. `_end_pair_session`. |
| Refresh-token save | `save_online_refresh_token` catches **every** exception and only logs it. Pairing continues and can return success while no token was persisted. |
| Local session | `issue_session` always inserts a new `SessionModel` row and commits inside the helper. |
| LAN certificate | `_load_or_create_lan_certificate` creates one persistent EC key + self-signed certificate in `lan_tls/`, refuses to replace half a pair, and returns the SHA-256 of the certificate DER. The private key never leaves the laptop. |
| LAN-only guard | `is_remote_cloudflare_request` classifies socket peers: loopback is remote only with Cloudflare/relay headers; private peers are local; unparseable peers fail closed as remote. Existing sign-in recovery refuses remote tunnel callers. |
| Status surfaces | `system_status` reports local pairing presence only; `_tray_status_text` feeds the tray. |
| Identity repair | `reconcile_pairing_identity()` reconstructs a lost identity only from unambiguous local DB state. |

**Consequences for recovery:** online registration precedes every local completion step; the pairing record can be saved before the online refresh session exists; a refresh failure can leave the pairing record updated but no usable online session; a lost success response after `issue_session` leaves an orphan local session whose token never reached the phone.

### 1.2 Online backend — `online_backend.py`

| Endpoint / function | Relevant behavior |
|---|---|
| `POST /api/v1/devices/register` | Per-user advisory lock; Basic one-laptop limit; upserts by `device_id`; a revoked device is reclaimed and set `active`; an active device owned by another account returns 409. |
| `POST /api/v1/auth/device-session` | Verifies ownership/status, **revokes all previous refresh tokens for that device in one commit**, then calls `create_refresh_token`, which opens a second connection and commits separately. Failure between them leaves no valid refresh session. |
| `POST /api/v1/devices/{device_id}/reactivate` | Reclaims a revoked device after confirmation. |
| `GET /api/v1/devices` | Lists the account's devices including `status`, `last_seen`, `tunnel_url`. No read-only session-status query. |
| `create_refresh_token` | 64 random bytes (`token_urlsafe(64)`); stores only `sha256(token)`; 90-day expiry. It currently has no `RETURNING id`, so the caller cannot record the exact row it created. |
| `refresh_tokens` columns | `id`, `user_id`, `device_id`, `token_hash`, `expires_at`, `created_at`, `revoked`, plus `family_id` from a later migration. |
| Account deletion | Cascades users/devices/refresh tokens; migration 0013 adds durable revocation events. |

### 1.3 Migrations

Latest is `0013_account_deletion_revocation.py`. Conventions: raw SQL through `op.execute`, a guard block that aborts when the expected prior state is missing, new tables enable RLS and `REVOKE ALL ... FROM PUBLIC, anon, authenticated`, no schema changes in startup code, no cron, no extension, no backfill.

### 1.4 Phone — `j_cloud_app/my_cloud_app`

| Area | Current behavior |
|---|---|
| `ApiService.startSecurePairing` | Discovers a laptop, calls `/pair/start`, records the certificate(s) seen per host, requires exactly one certificate matching the returned `cert_sha256`, calls `/pair/reveal`, verifies the commitment, and derives the expected code. Nothing is sent with state-changing effect during discovery. |
| Discovery | `_findSecureLaptop` tries the saved `_localAddress`, then scans only `x.x.x.200`–`x.x.x.220`, accepting the first `/api/v1/health` response from any J-Cloud laptop. `discoverLaptop` refuses to scan when `LaptopTrust.hasPin` is false. |
| `finishSecurePairing` | Posts `session_id`, `pairing_code`, `user_token`, `reactivate` to `/pair` through a client pinned to the fingerprint. On success it saves the pin (`LaptopTrust.savePin`), local token, local address, and paired laptop id. |
| Pin storage | `LaptopTrust` has one confirmed-pin key. `hasPin` and `acceptPinned` use only that key. The pin is saved **only after** `/pair` succeeds. |
| Startup address | On the next launch, a saved local address is discarded unless `LaptopTrust.hasPin` is true. An interrupted pairing therefore has no durable pinned connection. |
| 409 defect | Every 409 is treated as “needs reactivation,” including `pairing_in_progress`. |
| Secure storage | `flutter_secure_storage` is already used by `laptop_trust.dart`; no new dependency is needed for a recovery secret or a pending pin. |

**The gap identified:** the current pairing process proves the certificate during the check-code exchange, but it discards that proof if `/pair` fails. Resume cannot rely on a confirmed pin or on an account-supplied fingerprint. This plan adds a separate pending pin, held only on the phone, that is saved before `/pair` and is never used for normal connections until pairing succeeds.

### 1.5 Tests

`unittest` + FastAPI `TestClient` + SQLite, with `SessionLocal` patched and network helpers mocked. Relevant suites: `test_pairing_identity.py` (19), `test_pairing_recovery.py` (10), `test_local_renewal.py`, `test_device_account_lifecycle.py`, `test_relay_session_lifecycle.py`. There is **no PostgreSQL-backed harness** for `online_backend.py` in this repository.

---

## 2. Decision 21 amendment — phone-generated recovery secret (approved)

The phone generates the secret, stores it before the pairing request, and sends it with `/pair`. The account stores only a verifier. The laptop forwards the secret to the account over HTTPS and must not persist or log it. On Resume the phone presents the secret to the account; the account hashes and compares it in constant time.

### 2.1 Safeguards mapped to design rules

| Safeguard | Design rule |
|---|---|
| Cryptographically secure random generator | 32 bytes from the platform CSPRNG (`secrets.token_bytes` / `Random.secure`), base64url without padding. Never a timestamp, device id, or password-derived value. |
| Android secure storage | `flutter_secure_storage` under an account-bound draft key, written **before** `/pair`. Never SharedPreferences, logs, analytics, or crash reports. |
| No secret or verifier in logs | `/pair` and resume request bodies are excluded from application/server logs, error text, diagnostics, analytics, and crash reports. The account logs only attempt id and outcome. A redaction test asserts the secret does not appear in captured logs. |
| Verifier is not proof | The verifier is a one-way hash. The server never accepts a stored verifier as the presented secret: it always hashes what the client presents and compares. Presenting the verifier produces a different hash and fails. The verifier is never returned to any client. |
| Replay and cross-attempt reuse | The verifier is bound to one attempt, account, laptop, and phone reference. Tickets are single-use and short-lived. Resume rejects ended, expired, cancelled, replaced, or mismatched attempts. The phone deletes the secret when the attempt ends; it is useless afterwards. |
| Secret saved but request never reached the backend | The phone keeps a pairing draft containing the secret, account reference, pending laptop address, and pending pin. A read-only lookup by phone id finds no attempt; the phone may reuse the same draft secret on retry, or discard it on Cancel. No account state is invented. |
| Interrupted request must not create a competing identity | Attempt creation is idempotent on `(laptop_device_id, pairing_session_id)`. If an attempt exists for that pair with a different verifier, the account rejects it (`409 recovery_secret_mismatch`) and does not update the verifier. The phone reuses the stored draft on retry. A genuinely new pairing is an explicit, confirmed replacement. |

### 2.2 Phone draft and pending-pin lifecycle

- One draft per account at a time: `{secret, account_id, created_at, pending_laptop_address, pending_laptop_pin}`.
- The secret and pending pin are written before `/pair`. If either cannot be saved, the phone **does not start pairing** and explains that secure storage is unavailable.
- The pending pin is established only after the commitment check (Section 3.3). It is stored under a separate key and is not visible to `LaptopTrust.hasPin` or `acceptPinned`.
- The draft is reused across retries of the same logical pairing. A retry must reuse the same secret; it must not generate a new one.
- The draft and pending pin are cleared when: the attempt completes, the user cancels, the account confirms the attempt ended/expired/absent and the user starts over, or the draft exceeds the approved roughly-one-day window.
- A new pairing after Cancel generates a new secret and a new pending pin. A new pairing while a pending account attempt exists requires the Decision 12 warning and confirmation, then cancels/replaces the old attempt before a new secret is created.
- A lost or unreadable secret or pending pin means no Resume; a fresh pairing is required (Decision 4). The phone never reconstructs either from an identifier.

### 2.3 Transient handling on the laptop

The current pairing flow requires the phone to send the secret through the laptop to the account. The laptop therefore holds it transiently in request memory. It must not write it to disk, include it in exception text, or log the request body. The account hashes it immediately and stores only the verifier. A stricter phone-to-account-direct creation was considered but not adopted, because the phone does not know the laptop's stable device binding before `/pair` completes; adopting it would require a new pre-pair identity exchange.

---

## 3. Decision 28 — Option A same-network Resume

### 3.1 Decision recorded

The original phone resumes by reconnecting **directly to the original laptop over the local network**. It delivers the recovery authorization (the account-issued ticket) through that authenticated local connection. The account remains the authority for attempts, validity, expiry, and per-step completion. The local connection is only transport; it authorizes nothing by itself. No new **laptop** recovery endpoint reachable from the public internet and no remote Resume transport are introduced. The account-side recovery API already described in this plan remains the only internet-facing surface. If the original laptop cannot be reached locally, Resume waits and performs no state-changing operation.

### 3.2 Architecture

```
PHONE                         ACCOUNT (authoritative)                 LAPTOP (display + actor)
  |  secret S (secure storage)   |  attempt: id, account, laptop,        |  display copy:
  |  pending pin + address       |  phone, verifier(S), created_at,      |  attempt id, expiry,
  |  phone_device_id             |  expiry, per-step states, keys        |  state -- never authoritative
  |                             |                                        |
  |--- /pair (code, token, S) -->|                                        |
  |                             |<-- create attempt (idempotent) --------|
  |                             |<-- step intent / perform / complete ---|
  |                             |--- read-only verification -------------|
  |--- resume lookup + S ------->|  server clock decides expiry          |
  |<-- ticket (once) ------------|                                        |
  |--- pinned LAN TLS: ticket + account token --------------------------->|
  |                             |<-- claim ticket, verify, perform steps |
  |<-- local session token ----------------------------------------------|
```

- The account alone decides existence, validity, age, per-step state, and cancellation.
- The laptop's display copy is rendered, never consulted to authorize Resume.
- No token, credential, or copy of `S` enters the attempt record.
- The phone's Resume is explicit (Decision 3); a ticket is created only by that call.
- Read-only status checks may happen automatically (Decision 6); state-changing work needs the explicit Resume and a valid ticket.

### 3.3 Certificate identity and the pending pin

The current pairing exchange already has the material needed to authenticate the laptop's certificate; the gap is that the proof is discarded on failure.

1. `/pair/start` returns `session_id`, `cert_sha256`, and `commitment = SHA256(label || cert_sha256 || laptop_nonce)`.
2. The phone's recording client observes the certificate actually presented on the socket. `_onlySeen` requires exactly one certificate for that host and requires it to equal `cert_sha256`.
3. `/pair/reveal` returns `laptop_nonce`. The phone recomputes the commitment and requires an exact match. This proves the laptop knew its nonce and is the certificate holder.
4. The 6-digit code is `SHA256(code_label || cert_sha256 || laptop_nonce || phone_nonce) % 1_000_000`. The user reads it from the laptop screen and types it. The phone checks the typed code against its own expected value **before sending anything**; a mismatch never leaves the phone. A different laptop with a different certificate produces a different code, so a network intermediary cannot obtain the phone's account token or recovery secret by presenting its own certificate.
5. **After the commitment check, and only after the typed code matches the phone's expected value**, immediately before `/pair`, the phone saves the **pending pin** (`cert_sha256`) in secure storage; the secret was already saved at pairing start. The pending pin is bound to the account and the draft. It is not copied into the confirmed `LaptopTrust` pin. A code mismatch aborts before this save and before any state-changing request.
6. `/pair` is sent only through `LaptopTrust.clientPinnedTo(pendingPin)`. If that connection succeeds and the laptop accepts the code, the identity is proven. If `/pair` fails after the attempt was created, the pending pin remains available for Resume.
7. On successful pairing, the pending pin is promoted to the confirmed pin and the pending copy is cleared. On cancel, expiry, or confirmed absence, it is deleted.

**During Resume:**

- The phone connects using `clientPinnedTo(pendingPin)`. A certificate that does not match fails the TLS handshake; there is no fallback to an unpinned connection.
- The account never supplies the fingerprint. The phone never trusts a fingerprint from the network or from a laptop's `/health` response. No trust-on-first-use occurs during Resume.
- Certificate rotation or a wiped `lan_tls/` directory changes the laptop's identity. The pin no longer matches. Recovery stops, explains that the laptop's identity changed, and offers a fresh pairing. It never silently re-pins.
- If the pending pin is missing or unreadable, Resume is unavailable, consistent with Decision 4.

**Answer to the identified gap:** the existing process proves the certificate during pairing but saves it only on success. The plan does not pretend this is solved; it adds the separate pending pin, saved before `/pair`, and tests that it cannot be used as a confirmed pin.

### 3.4 Rediscovering the original laptop

Saving an IP address is not a solution. After a router restart, DHCP change, or network change, the address may be stale.

**What the app can actually learn.** Dart's `NetworkInterface.list` exposes an address but not its prefix length, and `connectivity_plus` reports only the active transport. The app therefore cannot safely infer that a network is `/24`. The plan adds one small native method to the existing `MainActivity` MethodChannel, using `java.net.NetworkInterface.getInterfaceAddresses()`. It returns each up, non-loopback interface's IPv4 address **and real prefix length**. This is a standard Android/Java API: it needs no new dependency and no runtime permission, and the app already declares `ACCESS_NETWORK_STATE`. Some OEM builds may hide an interface; if enumeration fails or returns no usable IPv4 prefix, Resume waits rather than guessing a `/24`.

The Resume path uses a dedicated, read-only locator:

1. **Saved pending address first.** Try the address recorded with the draft, using a client pinned to the pending pin, `GET /api/v1/health` only. If it answers and the pin matches, the laptop is found.
2. **Enumerate real local networks.** Collect the native address/prefix pairs for usable local interfaces (Wi-Fi, hotspot, USB/Ethernet: names such as `wlan*`, `ap*`, `swlan*`, `eth*`, `rndis*`, `usb*`). Exclude loopback, cellular (`rmnet*`, `ccmni*`), and VPN/point-to-point (`tun*`, `ppp*`) interfaces, because Option A is a local-network resume. Deduplicate overlapping ranges. A phone with Wi-Fi and a hotspot may yield two networks; both are eligible.
3. **Compute the actual range.** From the address and prefix length, compute the network and host count, using the **actual prefix for every subnet**. Never assume `/24`. For `/30` and longer prefixes, exclude the network and broadcast addresses and the phone's own address. For `/31`, both addresses are usable point-to-point endpoints: **probe only the other endpoint, never the phone itself**. For `/32`, there is no other host in the subnet: **attempt no subnet scan at all**. The saved pending address is still tried first as a single independent probe, even when the current interface is `/32`; that is not a subnet scan.
4. **Apply strict bounds; do not substitute a `/24`.** At most **1,024 probes per interface** and **2,048 total**, with at most **32 concurrent** probes, a **1.5-second timeout** per probe, and a **60-second overall deadline**. Scan a subnet only when its actual host count is at most 1,024 (that is, `/22`–`/32`; `/22` has 1,022 usable hosts, `/31` has one other endpoint, `/32` has none). If the actual prefix is shorter than `/22`, the subnet is too large: **do not scan it, and do not fall back to the phone's own `/24`**. Resume explains that the network is too large to search safely and waits. The saved pending address remains the only probe on such a network unless another usable interface provides a bounded subnet.
5. **Probe only candidates, then prove identity.** Each probe is `GET /api/v1/health` through a client pinned to the pending certificate. A health response alone is never accepted: the TLS certificate must match the pending pin. A different J-Cloud laptop fails the pinned handshake, and the scan continues. Only a matching pin is a candidate; the locator never selects “the first J-Cloud laptop.”
6. **No pairing calls during discovery.** The locator never calls `/pair/start`, `/pair/reveal`, or `/pair`; it cannot create a pairing session, show a code, or change state. It is triggered only by the explicit Resume action, never by a background timer.
7. **If the laptop is not found:** stop, explain that the phone must be on the laptop's local network and the laptop must be running, and leave the attempt unchanged. The user may retry; no fresh pairing is required before expiry.
8. **Limits:** a different subnet, VPN, guest-network client isolation, any network whose real prefix is shorter than `/22` (too large to scan safely), or an IPv6-only network cannot be searched. An OEM build that hides interface prefixes is also unsupported. Resume waits; it never falls back to an unpinned connection, a guessed `/24`, a partial `/24` of a larger network, or a public endpoint.

This replaces the existing `discoverLaptop`, which refuses without a confirmed pin and scans only `.200`–`.220`. The new locator runs only on an explicit Resume, so its cost is bounded and user-initiated. No new dependency is introduced.

### 3.5 Laptop resume endpoint

- New `POST /api/v1/system/pair/resume` on the laptop's pinned LAN TLS listener.
- It rejects any request classified as remote by `is_remote_cloudflare_request` and rejects relay-marked requests. It is not reachable through the public tunnel or the relay.
- It requires the account-issued ticket plus the phone's account access token. The laptop verifies both with the account before doing any step work. The phone-supplied account token is used for the claim and step calls, so Resume does not depend on the laptop's own token still being usable.
- It never accepts a pairing code and never re-enters the original `/pair` transaction.
- It is rate-limited and returns no secret, no ticket, and no account token.
- If verification fails, it returns a coded refusal and performs no state-changing work.

---

## 4. Database migration — new `0014_recovery_attempts.py`

Follows 0013's conventions: guard block, schema-qualified tables, RLS, `REVOKE ALL ... FROM PUBLIC, anon, authenticated`, no backfill, no cron, no extension, no startup DDL.

### 4.1 `jcloud_recovery.attempts`

| Column | Purpose |
|---|---|
| `id uuid primary key` | Application-generated attempt identity (no extension dependency). |
| `user_id bigint not null references public.users(id) on delete cascade` | Account binding; account deletion removes the attempt. |
| `laptop_device_id text not null` | Original laptop binding. |
| `phone_device_id text not null` | Original phone binding. |
| `phone_secret_hash text not null` | Verifier only, never the secret. |
| `verifier_version smallint not null default 1` | Allows a future verifier change without ambiguity. |
| `pairing_session_id text not null` | Creation idempotency key with the laptop id. |
| `created_at timestamptz not null default now()` | Server clock. |
| `expires_at timestamptz not null` | `created_at + 24 hours`; never extended. |
| `state text not null default 'pending' check (state in ('pending','completed','cancelled','expired','invalid'))` | Attempt state. |
| `ended_at timestamptz`, `ended_by text` | Who ended it: `phone`, `laptop:<device_id>`, `system`, `replaced`. |
| `version int not null default 1` | Optimistic concurrency for state transitions. |
| `initial_work_token_hash text`, `initial_work_expires_at timestamptz` | Short-lived authorization for step writes during the original `/pair`. Hashed at rest, expires with the pairing session (five minutes proposed), and is never accepted by the Resume path. |

**No certificate fingerprint is stored here.** The trusted pin is phone-side, established during the original pairing. Storing a self-reported fingerprint on the account would create a value the phone is told to trust; the design avoids that.

Constraints and indexes:

- `unique (laptop_device_id, pairing_session_id)` — attempt creation is idempotent.
- `unique (laptop_device_id) where state = 'pending'` — at most one waiting attempt per laptop (Decision 12, enforced by the database).
- `check (expires_at > created_at)`.
- `check ((state = 'pending') = (ended_at is null))`.
- Indexes on `(user_id, state)`, `(expires_at)`, and `(laptop_device_id, state)`.

### 4.2 `jcloud_recovery.attempt_steps`

| Column | Purpose |
|---|---|
| `attempt_id uuid not null references jcloud_recovery.attempts(id) on delete cascade` | Parent attempt. |
| `step text not null check (step in (...))` | Fixed catalogue from Section 6. |
| `state text not null default 'not_started' check (state in ('not_started','intent','completed','unknown'))` | Current state. |
| `generation int not null default 0` | Increments when compensation legitimately starts a new attempt at the same step. |
| `current_key uuid not null` | The idempotency key for the current generation. |
| `intent_at timestamptz`, `completed_at timestamptz` | Audit timestamps, never used to decide which artifact to revoke. |
| `evidence jsonb` | Exact, checkable references: `old_token_ids`, `new_token_id`, `local_session_id`, local record id, device id. Never a token or secret. |
| Primary key | `(attempt_id, step)`. |
| Constraint | `state = 'completed'` requires `completed_at is not null`. |

### 4.3 `jcloud_recovery.step_keys`

Every key ever used for a step is retained until the attempt is erased, so a repeat with an *old* key returns the earlier outcome instead of re-running work.

| Column | Purpose |
|---|---|
| `attempt_id`, `step`, `key uuid` | Composite primary key; `key` is generated per operation. |
| `outcome jsonb` | Bounded result for repeat-with-same-key. Never a token, secret, or reusable credential. |
| `created_at timestamptz not null default now()` | Audit. |

Foreign key `(attempt_id, step)` references `attempt_steps` with cascade.

### 4.4 `jcloud_recovery.resume_tickets`

| Column | Purpose |
|---|---|
| `id uuid primary key` | Ticket identity. |
| `attempt_id uuid not null references ... on delete cascade` | Bound attempt. |
| `ticket_hash text not null unique` | Hash only; the plaintext ticket exists only in the phone→laptop delivery. |
| `issued_at`, `expires_at` | Short TTL (15 minutes proposed). |
| `claimed_at`, `claimed_by_device_id` | Single claim by the bound laptop. |
| `work_token_hash`, `work_expires_at` | Short-lived authorization returned by the claim for the remaining step calls. It grants only the remaining recovery steps, is not an account or laptop session credential, and is erased with the attempt. |
| `ended_at` | Set when the ticket is consumed, its work window ends, or it expires. |

Constraint: `unique (attempt_id) where ended_at is null` — one active ticket/work authorization per attempt, including a claimed-but-still-working ticket. A second Resume while one is active returns “recovery already running.” Index on `(attempt_id, ended_at)`.

### 4.5 Database review answers

| Check | Result |
|---|---|
| Only required information | Yes: identities, times, step states, exact artifact references, secret verifier, ticket hashes. |
| Secrets/tokens/passwords excluded | No plaintext secret, no account token, no refresh token, no local session token, no password. The verifier is one-way. Initial-work, ticket, and work values are short-lived attempt-scoped authorization artifacts stored only as hashes; they grant nothing beyond the step writes in their phase and are erased with the attempt. |
| Ownership boundaries | `user_id` FK, `laptop_device_id`, `phone_device_id`, attempt-scoped ticket, device-bound claim. Every read also checks the attempt's account and state. |
| RLS/permissions | Enabled and revoked in the same migration, following 0013. The backend's owner/service role is the only writer; no anon/authenticated policies. |
| Expiry without the laptop clock | `now()` from PostgreSQL on every access; the laptop clock is never authoritative. |
| Migration failure | Single transactional migration; guard block aborts before changes; additive tables; the old application keeps working if the migration is not applied. No startup DDL. |
| Rollback | `downgrade()` drops the four tables and the schema after confirming they are the 0014 objects; no user data outside the new schema is touched. |
| Cleanup | On completion, cancellation, expiry, replacement, or invalidation, the attempt row is deleted in the same transaction that ends it. If deletion fails, the row is marked `invalid`/`expired` so it is never usable, and a bounded opportunistic sweep retries deletion. **No cron, no background worker.** |
| Retention of step keys | Deleted with the attempt; a key can never authorize later work. |

---

## 5. Account endpoints

All endpoints require the account access token. There is no unauthenticated recovery surface.

| Endpoint | Caller | Purpose |
|---|---|---|
| `POST /api/v1/recovery/attempts` | Laptop, during `/pair` | Create the attempt before device/ownership/session work. Body: `pairing_session_id`, `phone_device_id`, `phone_secret`, `client_version`. Idempotent on `(laptop_device_id, pairing_session_id)`. Returns attempt id, state, expiry, and a one-time **initial work token** (hashed at rest) for step writes during this `/pair`. A mismatched verifier for an existing pair is `409 recovery_secret_mismatch`. A different pending attempt is `409 recovery_attempt_pending`; replacement requires `replace_attempt_id` after the Decision 12 confirmation and cancels the old attempt in the same transaction. |
| `GET /api/v1/recovery/attempts/current?phone_device_id=` | Phone | Minimal existence check. Returns attempt id, state, and expiry only; no progress, no secret material. `{"state":"none"}` when absent. |
| `POST /api/v1/recovery/attempts/{id}/resume` | Phone | Verifies `hash(S)` in constant time, account match, phone match, pending state, and server-clock freshness. Issues one single-use ticket and returns it once with its expiry. No step detail is returned to the phone. |
| `POST /api/v1/recovery/attempts/{id}/claim` | Laptop, with ticket + account token | Verifies the ticket hash, attempt/device binding, state, and expiry; marks the single claim; returns the step states, evidence references, and a short-lived work authorization. |
| `POST /api/v1/recovery/attempts/{id}/steps/{step}/intent` | Laptop + work authorization | Records intent with a new step key. For step 5 it snapshots the exact unrevoked `refresh_tokens.id` values; for step 3 it snapshots the exact local session ids. Repeat with the same key is a no-op returning the earlier outcome; a different payload under the same key is rejected. |
| `POST /api/v1/recovery/attempts/{id}/steps/{step}/perform` | Laptop + work authorization | Performs an account-side step. Only the refresh-session step uses it. It runs in one transaction with user `FOR KEY SHARE` → device `FOR UPDATE` → attempt `FOR UPDATE` → token rows, records the exact new row id, and returns the raw token once to the laptop. A proposed transaction-local five-second lock timeout leaves the result unconfirmed on contention; no automatic replay. The token is never stored in the attempt record. |
| `POST /api/v1/recovery/attempts/{id}/steps/{step}/complete` | Laptop + work authorization | Records verified completion and bounded evidence. Repeat with the same key returns the stored outcome. The account re-checks account-side facts; it does not accept a bare claim for them. |
| `GET /api/v1/recovery/attempts/{id}/steps/{step}/verify` | Laptop + work authorization | Read-only verification. Returns `completed`, `not_completed`, or `unknown`. For the refresh-session step it performs the check in Section 8 internally. |
| `POST /api/v1/recovery/attempts/{id}/cancel` | Phone with secret, or laptop with device auth + account token | Ends the attempt; audited with `ended_by`; returns no ticket, secret, session, or pairing result. |
| `GET /api/v1/recovery/attempts/{id}/summary` | Laptop with account token + device id | Display-only state for `system_status` and the tray. No secret, ticket, or token. |

Every read compares the server clock to `expires_at`; an expired attempt is finalized as `expired` and cannot be resumed.

**Phase authorization:** step writes during the original `/pair` use the short-lived initial work token returned by attempt creation. After that request ends or its token expires, state-changing recovery steps require a phone-issued Resume ticket and the work authorization returned by its claim. The initial token is never accepted on the Resume path, so it cannot cause automatic continuation. If attempt creation's response is lost, an idempotent retry returns the same attempt but does not reissue the initial work token; the laptop stops and Resume handles the remaining steps.

**Attempt creation failure policy:** a definitive “recovery unsupported” response (404/501 from an older backend) may downgrade to today's pairing behavior with no attempt record and no display copy. A timeout, connection error, or 5xx must stop before device/ownership/session work, because the account may have created the attempt.

---

## 6. Recovery step catalogue (corrected to the verified order)

| # | Step | Verified result | If result cannot be established |
|---|---|---|---|
| 1 | `online_device_registered` | `devices` row for this `device_id` is `active` and owned by this account. | Absent → not done, perform once on Resume. Other active owner, revoked, or read failure → stop; no automatic re-registration. |
| 2 | `local_user_resolved` | Local `UserModel` exists for the online account id. | Idempotent; read failure → `unknown`, stop. Not security-sensitive on its own. |
| 3 | `old_local_device_sessions_revoked` | The exact local `SessionModel.id` values snapshotted at intent are absent. No device-wide delete. | New ids not in the snapshot → stop; do not delete them. Read failure → `unknown`. |
| 4 | `local_pairing_record_saved` | `.pairing_state` reads back with the intended `local_user_id` and `online_user_id`, DPAPI read succeeds. | Unreadable/wrong → not done; write once on Resume. Never treat an unreadable record as success. |
| 5 | `online_refresh_session_created` | One `refresh_tokens` row exists whose exact `id` is recorded in this step's evidence, is unrevoked and unexpired; the old ids in the intent snapshot are revoked. | Account read/commit failure → `unknown`, stop. Never re-run the public device-session endpoint automatically. |
| 6 | `online_refresh_token_stored` | `.online_refresh_token` reads back and its `sha256` commitment equals the `token_hash` of the exact row recorded in step 5. | Missing/mismatch → not delivered. On Resume, compensate the exact row and perform step 5 again under a new key. |
| 7 | `local_device_ownership_transferred` | Local `DeviceModel` has `user_id == local_user.id`, `is_active`, and `device_token == online device id`. | Mismatch/read failure → `unknown`; no blind re-transfer. |
| 8 | `local_phone_session_issued` | The exact local `SessionModel.id` recorded by the step exists and its token can be delivered to the phone. | Row exists but delivery unknown → re-deliver the token by that exact id. Missing → create one replacement and record its exact id; delete only the identified orphan. |
| 9 | `attempt_completed` | All prior steps verified; attempt marked `completed`; record erased under Decision 13. | Stop; never declare completion from partial evidence. |

**Step 8 delivery is not idempotent by key alone.** The step key prevents a second local session, but the token itself must not be stored as the key's outcome (Decision 25 forbids credentials in stored outcomes). On a repeated delivery, the laptop re-reads or re-issues the token for the recorded local session id; it never creates a second session merely because the response was lost.

---

## 7. Idempotency and partial-failure plan

### 7.1 What is and is not guaranteed

- **Local idempotency is achievable.** A step key plus a bounded outcome prevents duplicate account-side effects and lets a repeat return the earlier result.
- **Exactly-once across systems is not achievable.** Device registration, refresh-session creation, and revocation happen in separate transactions or services. After a timeout the account cannot know whether the effect occurred.
- **The only safe responses to ambiguity are verify or stop.** The attempt record is a reconciliation log, not a distributed transaction participant.

### 7.2 Every state-changing operation

| Operation | Intent recorded before | Independent verification | Response lost | Partial change | Duplicate prevention | Reconciliation |
|---|---|---|---|---|---|---|
| Account attempt creation | Attempt row inserted with idempotency pair. | Read back by `(laptop_device_id, pairing_session_id)`. | Retry returns the same attempt; a different verifier is rejected. | Row exists but `/pair` never continued. | Unique pair; one-pending-per-laptop index. | Read-only lookup; reused on retry; expires if abandoned. |
| Online device registration | Step 1 `intent` with key. | `devices` read: active + same owner. | Verify first; do not blind-retry. | Row created/updated or revoked-device reclaimed. | Step key; registration itself is an upsert. | Verified done → continue; absent → perform once; other owner/revoked → stop. |
| Local user creation | Step 2 `intent`. | Local `UserModel` read. | Idempotent by account id. | Row may exist without later steps. | Unique account lookup; step key. | Read back; no deletion. |
| Old local session deletion | Step 3 `intent`; exact ids snapshotted. | Those exact ids are absent. | Re-delete only the snapshot ids. | Some snapshot ids deleted, some not. | Step key; exact ids. | Delete only the recorded ids; any new id → stop, do not delete. |
| Pairing record save | Step 4 `intent`. | Read `.pairing_state`. | Re-write the same content. | File may be partially written/unreadable. | Step key; content is idempotent. | Unreadable → not done; write once; never infer success from a swallowed exception. |
| Online refresh session (revoke old + create new) | Step 5 `intent`: under user `FOR KEY SHARE`, device `FOR UPDATE`, and attempt `FOR UPDATE` locks, snapshot exact unrevoked token ids. | The exact new row id is in evidence; old snapshot ids are revoked. | Not retried automatically. The new row id is known; verify the laptop's commitment. | Transaction rollback leaves old tokens intact. A committed new row with no delivered token is an orphan. | Step key; one transaction; user/device/attempt locks; exact row ids; new token uses a new family. | If laptop lacks the token, revoke **only** `new_token_id`; perform again under a new generation. Any unrevoked id outside the snapshot → stop; never revoke it. |
| Local refresh-token save | Step 6 `intent`. | Read `.online_refresh_token`; compare `sha256` to the exact row's `token_hash`. | Re-read; absent means not stored. | File may be missing or stale. | Step key; commitment comparison. | Not delivered → compensate exact row, re-perform step 5, store again. |
| Local device ownership transfer | Step 7 `intent`. | Local `DeviceModel` read (user, active, device token). | Idempotent update. | Row may exist with old owner or inactive. | Step key; update scoped to this device id. | Re-apply only after verification; no blind re-transfer. |
| Local phone session creation + token delivery | Step 8 `intent`. | The exact local `SessionModel.id` recorded by the step. | Response lost → phone lacks token. | Row exists but not delivered. | Step key prevents a second row; exact id; token never stored in the outcome. | Re-deliver by exact id; if impossible, create one replacement and record its exact id; delete only the identified orphan. |
| Pairing session consumption | None; in-memory. | Session no longer live. | The code is consumed; Resume does not need it. | Session ended while recovery continues. | Single claim in `_pairing_session_transaction`. | Resume uses the attempt, not the code. Never un-consume or replay the code. |
| Initial pairing step writes | Attempt creation issues a short-lived initial work token; each call carries a step key. | Account-side facts re-checked; local facts attested. | Same key returns the earlier outcome. | A crash can leave the token valid for its short TTL. | Step key; token TTL; attempt must be `pending`. | The laptop stops on failure; the token expires; Resume requires a phone-issued ticket. |
| Step intent/perform/complete writes | Each call carries the step key and the phase authorization (initial token or Resume work token). | Account-side facts re-checked; local facts attested by the laptop. | Same key returns the earlier outcome. | Intent with no completion → `intent`/`unknown`. | Unique step key; payload fingerprint. | Verify the intended result; never treat `intent` as done. |
| Resume ticket issue/claim | Ticket row with hash before returning it. | Hash lookup + attempt/device binding. | Phone may not have received it; another explicit Resume can request another. | Ticket issued but not claimed. | One active ticket per attempt; single claim. | Expire unused tickets; never reuse a consumed one. |
| Cancellation | Attempt row read/updated with `ended_by`. | Read back state + `ended_at`. | Report “connection needed,” not success. | Attempt ended but response lost. | Idempotent cancel returns the ended state for the same attempt. | Re-read; never claim rollback; never grant access. |
| Cleanup/erasure | Attempt state set to ended before delete. | Row absent after delete. | Retry deletion lazily. | Delete failed. | Same attempt id; delete is idempotent. | Mark `invalid`/`expired` if delete fails, so unusable; bounded sweep retries. |
| Access-token refresh during auth (`get_online_user`) | Not a recovery step. | Token validity on the next call. | May rotate the phone token. | Unrelated to device/ownership state. | Existing refresh rotation behavior. | Out of recovery scope; documented so it is not mistaken for a recovery step. |

### 7.3 Shared synchronization for laptop refresh tokens

**The attempt-row lock is not a token lock.** The database session runs at PostgreSQL's default `READ COMMITTED`. Locking the recovery-attempt row serializes other recovery operations on that attempt, but it does not stop `/auth/device-session` or `/auth/refresh` from inserting a token for the same account and device after recovery has read its snapshot and before recovery commits. The current code has no shared lock:

| Route / function | Can create | Can revoke / rotate | Current synchronization |
|---|---|---|---|
| `POST /api/v1/auth/device-session` → `create_device_session`, `create_refresh_token` | Yes | Yes (revokes all old tokens) | No shared lock; revocation and insertion are **separate commits** |
| `POST /api/v1/auth/refresh` → `_issue_rotated_refresh_token`, `_revoke_family` | Yes (new row) | Yes (presented token, expired token, family) | No `FOR UPDATE`; race between two refreshes and with recovery |
| `DELETE /api/v1/devices/{device_id}` → `revoke_device` | No | Yes | No shared lock |
| `DELETE /api/v1/account` → `delete_account` | No | Yes | No shared lock |
| `POST /api/v1/devices/{device_id}/reactivate` | No | No (status only) | Device row `FOR UPDATE` |
| `POST /api/v1/devices/register` → `register_device` | No | No (status/owner only) | User advisory lock; device upsert |
| Previous Step 5 design (not implemented) | Would create | Would revoke snapshot only | Attempt-row lock only in the earlier plan; corrected below |
| `POST /api/v1/auth/phone-refresh` | No laptop token | No laptop token | Separate `phone_sessions`; outside the laptop-token lock but inside the account-deletion lock-order boundary below |

No cleanup worker, scheduler, or other function inserts or revokes laptop refresh tokens. Local renewal on the laptop calls the same `/auth/device-session` route, so it is covered by the same lock. The revocation and insertion in `create_device_session` must become **one transaction**: a lock cannot span two commits, and the current split is also the partial-failure gap already recorded.

**Chosen mechanism: a user-first lock order followed by a per-device row lock on `public.devices`.** The existing backend normally references these tables without a schema qualifier; `public` is the actual schema used by the migrations.

Every operation that creates, revokes, rotates, or replaces a laptop refresh token, or that changes the owning account or active status of the device, takes this lock at the start of its token/status transaction:

```sql
SELECT 1 FROM public.devices
 WHERE device_id = %s AND user_id = %s
 FOR UPDATE;
```

The device lock is exact (no hash collision), needs no schema change, and is the natural shared object: a token must belong to a device, and the device row already carries owner and status. It is **not sufficient by itself**. `devices.user_id` and `refresh_tokens.user_id` both reference `users(id) ON DELETE CASCADE`. Registration and token insertion can therefore need a `FOR KEY SHARE` lock on the user row. Account deletion needs a conflicting user-row lock and later cascades through those child rows. If one transaction holds a device/token child lock while waiting for the user row, and deletion holds the user row while waiting for that child, PostgreSQL can report a deadlock.

**The proposed complete order is user first, then device, then attempt, then tokens.** The following is design, not current code:

- `/auth/device-session`: take the user row `FOR KEY SHARE`, then the device row `FOR UPDATE`, re-check active/owner, revoke all old tokens and insert the new row with `RETURNING id` in the **same transaction**, then commit. A failure rolls back both, so the laptop never loses its old session to a half-finished rotation.
- `/auth/refresh`: read the presented token once to learn its user/device (no lock), take the user row `FOR KEY SHARE`, then the device row `FOR UPDATE`, and re-select the token `FOR UPDATE`. If it is revoked in the meantime, normal reuse handling applies under the same locks; if it is active, rotate under the locks. A second refresh waits and then sees the committed state instead of inserting a competing row.
- `revoke_device`: take the user row `FOR KEY SHARE`, then the device row `FOR UPDATE`, re-check it, update status, revoke tokens, and update relay rows in one transaction.
- `delete_account`: take the user row `FOR UPDATE` **first**, then lock all of the account's device rows in ascending `device_id` order with `ORDER BY device_id FOR UPDATE`, then mutate refresh tokens, relay sessions, and revocation/notification records, and only then delete the user. Sorting is mandatory even though the user lock already serializes deletions for one account. Waiting registration/device/token operations then fail their user existence/ownership re-check instead of proceeding for a deleted account.
- `reactivate_device`: take the user row `FOR KEY SHARE`, then its existing device-row `FOR UPDATE`, before the Basic-limit check and status update.
- `register_device`: retain its user advisory lock, take the user row `FOR KEY SHARE` immediately after it, and only then perform the device upsert. No other listed operation takes the user advisory lock, and no path takes it after a device lock.
- Recovery step 5 `intent`: take the user row `FOR KEY SHARE`, then the device row `FOR UPDATE`, then the attempt row `FOR UPDATE`, and snapshot the exact unrevoked token ids. The attempt lock prevents competing recovery writes while the earlier locks prevent token/device/deletion races.
- Recovery step 5 `perform`: take the user row `FOR KEY SHARE`, then the device row `FOR UPDATE`, re-check that the device is active and still owned by this account, then lock the attempt row `FOR UPDATE`, re-read the token ids, and stop if any id is outside the intent snapshot. Only then revoke the exact snapshot ids and insert the new row. Compensation uses the identical order.

A token operation that starts **after** recovery holds the device lock waits until recovery commits and may then legitimately supersede the recovery session; that is a later session, not a token recovery revokes. A token operation that starts **before** recovery is either committed before recovery's snapshot (so recovery sees it) or waits for the lock; recovery re-reads after acquiring it and stops on a new id. This closes the insert-after-snapshot race without a timestamp window.

#### Lock roles and exact operation order

| Operation | Required lock/write order (proposed) | Why it is safe within this operation set |
|---|---|---|
| `POST /api/v1/devices/register` → `register_device` | user advisory `pg_advisory_xact_lock(user_id)` → user row `FOR KEY SHARE` → device `INSERT ... ON CONFLICT` upsert | The advisory lock serializes Basic-limit registrations for one account. The user lock prevents account deletion from overtaking the upsert. The unique device constraint and upsert serialize the actual device creation/conflict. |
| `POST /api/v1/auth/device-session` → `create_device_session` | user `FOR KEY SHARE` → device `FOR UPDATE` → refresh-token revoke/insert in one transaction | It cannot hold the device while later waiting for the user lock. Competing writers for the device serialize. |
| `POST /api/v1/auth/refresh` → `refresh_access_token` | unlocked token lookup to learn user/device → user `FOR KEY SHARE` → device `FOR UPDATE` → presented token `FOR UPDATE` → rotation/reuse-family writes | The first lookup takes no lock and therefore does not invert the order. The locked re-read decides reuse versus rotation from current state. |
| `DELETE /api/v1/devices/{device_id}` → `revoke_device` | user `FOR KEY SHARE` → device `FOR UPDATE` → refresh tokens → relay sessions | Device/status and token/relay effects share one order and one transaction. |
| `POST /api/v1/devices/{device_id}/reactivate` → `reactivate_device` | user `FOR KEY SHARE` → existing device `FOR UPDATE` → Basic-limit read/status update | Its existing device lock remains, but moves after the user lock. |
| Recovery step 5 `intent`, `perform`, and compensation (proposed recovery handlers) | user `FOR KEY SHARE` → device `FOR UPDATE` → recovery attempt `FOR UPDATE` → refresh-token snapshot/revoke/insert | No path takes a token lock and then an attempt or device lock. Other attempt-only operations never take token locks. |
| `DELETE /api/v1/account` → `delete_account` | user `FOR UPDATE` → every device `FOR UPDATE` in ascending `device_id` order → refresh tokens → relay sessions → revocation/notification records → delete user | Deletion takes the strongest user lock first. New child writers wait before touching a device; existing `KEY SHARE` holders finish before deletion proceeds. Device rows have one deterministic multi-row order. |

`FOR KEY SHARE` is deliberately weaker than deletion's `FOR UPDATE`: compatible device/token writers can still work concurrently on different devices, but none can hold a device while waiting behind account deletion for the user row. `FOR UPDATE` on the device is the shared per-device mutex. The attempt row serializes only recovery transitions. Token rows are touched last. Registration's advisory lock is used only for the per-account Basic-limit invariant; it is not a substitute for the user-row lock.

**Registration when the device row does not exist.** There is no `SELECT ... FOR UPDATE` on a nonexistent row. Registration first takes the user advisory lock and the user-row `FOR KEY SHARE`, then executes the existing `INSERT INTO devices ... ON CONFLICT (device_id) DO UPDATE`. For two registrations of the same new device, PostgreSQL's unique constraint makes one insert win and the other wait/recheck the conflict. The upsert's `WHERE` then permits an update only for a revoked device or an active device already owned by that same account; an active foreign device still returns 409. Thus the user advisory lock covers same-account limit checks, while the unique constraint/upsert covers same-device conflicts, including cross-account attempts. If the transaction outcome is ambiguous, recovery verifies the row rather than assuming registration happened.

**Circular-wait conclusion.** Within registration, device-session creation, refresh, revocation, reactivation, recovery, and account deletion, this order removes the identified cycles. These operations may wait for one another, but a waiting transaction never holds a later device/attempt/token object while requesting an earlier user object. Account deletion takes no user advisory lock, and no device-scoped path takes one at all, so there is no advisory-lock inversion. Only account deletion takes multiple device rows, always in ascending `device_id`; every other listed operation takes at most one. This is a proposed ordering proof for the named set, not a test result or a claim that current code is deadlock-free.

**Boundary of the proof.** The same user-first invariant must cover every writer that can hold another `users`-FK child-row lock before inserting/updating a child that needs the user lock. A concrete additional case is `POST /api/v1/auth/phone-refresh` → `phone_refresh`: current source locks `phone_sessions ... FOR UPDATE` and later inserts a phone-session row with `user_id REFERENCES users(id)`. Because account deletion cascades through phone sessions too, that handler must take its user `FOR KEY SHARE` **before** the phone-session row lock. Otherwise the account-deletion guarantee above would be false even if all laptop-token routes were correct. The implementation preflight must enumerate other `users`-FK child writers (including subscription/relay paths) and apply the same invariant or document a proof that they cannot create the inverse wait. No whole-backend deadlock-freedom claim is made without that enumeration and staging tests.

**Final-approval phone/authentication boundary.** Checkpoint 1 begins with a focused, read-only writer inventory of `phone_refresh`, `create_phone_refresh_token` and its relevant callers, `delete_account`, `revoke_device`, and the related phone-session/relay effects. Record the exact current behavior and lock order before editing. Do not redesign phone authentication, change phone-session semantics, or put every phone operation behind the laptop device lock. Make only the changes needed to preserve user-first ordering, account-deletion safety, device revocation, and the approved account/device boundaries. If the inventory shows that a broader redesign or a new product/security decision is required, stop and consult the user instead of expanding scope.

#### Shared helper inventory and bypass prevention

Proposed helpers:

- `_lock_user_key_share(cursor, user_id)` — `SELECT 1 FROM users WHERE id = %s FOR KEY SHARE`; no row means stop.
- `_lock_device_for_mutation(cursor, user_id, device_id)` — calls `_lock_user_key_share`, then selects the device by user/device `FOR UPDATE`; no row means stop. It never takes the user advisory lock.
- `_lock_registration_user(cursor, user_id)` — takes the existing user advisory lock, then `_lock_user_key_share`; registration then uses its unique/upsert path for a possibly nonexistent device.
- `_lock_account_for_deletion(cursor, user_id)` — takes `users ... FOR UPDATE`, then selects device ids `ORDER BY device_id FOR UPDATE`.

`register_device`, `create_device_session`, `refresh_access_token`, `revoke_device`, `reactivate_device`, recovery step 5 intent/perform/compensation, and `delete_account` must use the corresponding helper. `create_refresh_token` must accept the caller's cursor and use `RETURNING id` rather than opening a second connection; it and `_issue_rotated_refresh_token`/`_revoke_family` may execute only after the caller has acquired the required locks. Recovery registration reuses the registration helper internally rather than calling the public endpoint over HTTP. Recovery endpoints that only create/read/cancel an attempt do not take device/token locks; their attempt-only lock does not invert the device → attempt order.

A local `test_refresh_locking_contract.py` AST/SQL-contract test will enumerate functions containing `INSERT`/`UPDATE`/`DELETE` against `refresh_tokens` and writes to device `user_id`/`status`. It will allow those writes only in the designated helpers or in functions that call the required locking helper first; dynamic SQL for these tables is disallowed. A companion check enforces `ORDER BY device_id FOR UPDATE` for multi-device deletion and rejects `pg_advisory_xact_lock(user_id)` outside registration. This catches a future direct write or inverted lock at CI time, without PostgreSQL. Real lock contention and foreign-key behavior still require staging tests; the AST test is a guardrail, not a substitute for them.

#### Deadlock, lock timeout, and commit ambiguity

Recovery's account-side step 5 transaction should set a bounded, transaction-local `lock_timeout` (five seconds proposed) so an explicitly resumed operation cannot wait indefinitely. This value is **proposed, not implemented**. `DeadlockDetected`, `LockNotAvailable`, statement/query cancellation, and other transaction failures cause an explicit rollback. The handler returns a coded unconfirmed/busy result; it never reports completion. A previously committed intent remains `intent`/`unknown`; a failed intent in the same rolled-back transaction simply is not persisted. No state-changing operation is automatically replayed. A later explicit Resume first verifies the exact attempt, device, token ids, and evidence before deciding what remains.

A deadlock/timeout is not proof that the operation completed, and an error while sending the commit response is not proof that it rolled back. Commit/connection ambiguity therefore remains `unknown` and follows the same exact-row verification. Compensation failures likewise revoke nothing speculatively and never claim that compensation occurred. Other endpoints must roll back their own failed transactions; they must not translate a database exception into success.

**Alternatives considered and not chosen:**

- An **account-level** lock would serialize every device of one account, including unrelated laptops and phones, and is still cooperative. The device row is the smallest exact scope that covers the token's owner.
- A recovery-only `LOCK TABLE refresh_tokens IN SHARE ROW EXCLUSIVE MODE` is simple and makes every writer wait automatically, but it pauses **all** token writes for every account during recovery and still does not fix refresh-versus-refresh races. It is a possible backstop, not the primary mechanism.
- A unique partial index on `(user_id, device_id) WHERE revoked = FALSE` would enforce one active row structurally, but expired-but-unrevoked tokens and existing duplicates make it unsafe without a cleanup that could revoke tokens broadly. It also does not by itself preserve a newer legitimate token.
- `SERIALIZABLE` isolation is not reliable here: the backend mixes isolation levels, and a serialization failure would have to be retried or treated as unknown, adding a new failure path without a shared lock.
- A hashed advisory lock per device would be granular, but it is still cooperative and adds a collision domain for no benefit over the existing device row.

**Residual maintenance rule:** the lock order is cooperative. Any future route that inserts, revokes, or rotates a laptop refresh token or changes device ownership/status must use the required helper and preserve user → device → attempt → token order. The AST contract, lock-probe/concurrency tests, and code review enforce this for known and future direct writes. A recovery-only table lock would be a possible backstop but is not assumed or silently substituted for the user-first correction.

**What this does not claim:** it does not retroactively make historical duplicate active tokens impossible, and it does not change `/auth/refresh`'s existing reuse-family revocation. Recovery stops if it finds any unrevoked token outside its snapshot; it never revokes such a token.

### 7.4 Exact correlation and compensation

Timestamp windows are **not** used to decide which artifact belongs to an operation. The account records exact identifiers before and after the operation.

**Refresh-session step (step 5):**

1. At `intent`, while holding the **user-row `FOR KEY SHARE`, device-row `FOR UPDATE`, and attempt-row `FOR UPDATE` locks in that order**, the account records the exact unrevoked `refresh_tokens.id` values for this account and device in `attempt_steps.evidence.old_token_ids`. The snapshot is consistent with any committed rotation before it; a rotation after it is caught at `perform`.
2. At `perform`, one database transaction, in this order:
   - locks the **user row `FOR KEY SHARE`**, then the **device row `FOR UPDATE`**, and re-checks the device is active and still owned by this account;
   - locks the attempt row and re-checks it is `pending`, belongs to this account and laptop, is unexpired, and has a valid work authorization;
   - re-reads the current unrevoked ids; if any id is not in `old_token_ids`, a concurrent or newer session exists → rollback and stop, revoking nothing;
   - revokes exactly the `old_token_ids`;
   - inserts the new token with `RETURNING id`. The new row uses a **new family (or no family), never the family of an old rotating token**, so a later reuse-family revocation of the old token cannot revoke the recovery token;
   - writes `new_token_id` into the step evidence;
   - commits and returns the raw token once to the laptop.
3. **Lost response:** the row and evidence are committed. The laptop's step 6 commitment either matches that exact row or it does not.

**The four lost-response cases:**

| Case | Evidence | Safe action |
|---|---|---|
| Backend committed, laptop never received the response | Exact `new_token_id` in evidence; no token on the laptop; step 6 cannot produce a commitment | If and only if the exact row is still unrevoked and no unrevoked id exists outside the intent snapshot, revoke **only** `new_token_id`, then re-perform under a new generation. |
| Laptop received the token but failed to persist it | Step 6 reads durable storage, not memory; no matching commitment | Same exact-row compensation as above. Any in-memory copy is abandoned; it is never treated as delivery. |
| Persistence succeeded but the acknowledgement was lost | Step 6 reads the stored token and its `sha256` matches the exact row's `token_hash` | Mark step 6 complete; **no compensation**, no revocation. |
| Persistence succeeded, then another legitimate session rotated or revoked the row | The exact row is revoked/absent, or an unrevoked id outside the snapshot exists; the commitment no longer matches | Do **not** revoke anything. Stop as superseded/unknown and explain; never destroy the newer session. |

4. **Compensation conditions (all required):** the user `FOR KEY SHARE` and device `FOR UPDATE` locks are held in that order and the device is still active/owned; the attempt is still `pending`; `new_token_id` is the exact row recorded by `perform`; that row is still unrevoked; no unrevoked token exists outside the intent snapshot; and the laptop cannot produce a matching commitment from durable storage. If any condition is unknown, stop without revocation.
5. **Compensation scope:** `UPDATE refresh_tokens SET revoked = TRUE WHERE id = evidence.new_token_id`. No device-wide update, no timestamp window, no `_revoke_family`, and no deletion of a token merely because it is newer than the intent.
6. **Replacement:** a new generation of step 5 takes a fresh snapshot under the user → device → attempt locks. It never reuses the old key or the old row id.
7. **Newer legitimate session:** any unrevoked id outside the intent snapshot causes a stop, not a revocation. The attempt is treated as superseded or contradictory, and the user is offered a fresh pairing.

This replaces the first plan's “created within the intent window” rule. The window is not proof of ownership; the exact id is. A request idempotency key is also not proof: it prevents a repeated request from taking a second step, but the token row can still exist without the laptop holding it.

**Local session step (step 8):**

1. The laptop inserts the `SessionModel` row and records its exact `id` in the same local transaction, in a DPAPI-protected local recovery record.
2. It reports that exact id to the account as evidence.
3. A lost response re-delivers the token by reading that exact id. It never creates a second session merely because the response was lost.
4. Compensation deletes only `SessionModel.id == evidence.local_session_id`. It never deletes all sessions for a device or user.
5. If the local record is lost but the account evidence has the id, the account can return it on Resume. If both are lost, recovery stops as `unknown`; no broad deletion is attempted.

**Old local sessions (step 3):** the same pattern. Intent snapshots exact local ids; perform deletes exactly those ids; a new id outside the snapshot causes a stop, not a deletion.

**Other operations:** registration, local user creation, the pairing record, and ownership transfer have no safe “undo.” They are verified and either continued or stopped; no rollback is claimed.

### 7.5 Concurrency and ordering

- One pending attempt per laptop is enforced by a partial unique index.
- One active Resume per attempt is enforced by the ticket index; a second Resume while a ticket is active returns “recovery already running,” a calm state, not a terminal error.
- **All laptop refresh-token and device-status mutations follow 7.3: user `FOR KEY SHARE` → device `FOR UPDATE` → attempt `FOR UPDATE` when applicable → token rows.** `/auth/device-session` is one transaction; `/auth/refresh` takes the user/device locks and re-selects the token `FOR UPDATE`; revoke, reactivate, and recovery use the same helper. Registration alone takes the user advisory lock before the user row; account deletion takes user `FOR UPDATE`, then every device in ascending `device_id`, then tokens/relay/notification records.
- Attempt state transitions use `SELECT ... FOR UPDATE` on the attempt row and the `version` column.
- Step writes use unique keys; `perform` and `complete` re-check account-side facts in the same transaction.
- The laptop guards against its own double execution with an in-process flag plus the step key; the account remains the final arbiter.
- The existing pairing-session claim continues to serialize `/pair`; recovery endpoints never bypass it for the original pairing transaction.
- A token operation that commits after recovery may legitimately replace the recovery session; recovery does not treat that later session as its own and never revokes it.

### 7.6 Honest limits

Some outcomes cannot be determined: a lost response with no independent artifact, a database read failure, deadlock/lock timeout, ambiguous commit result, a contradictory device owner, or a ticket whose claim result is lost. In those cases recovery rolls back the failed transaction, leaves the step unconfirmed/`unknown`, and stops without automatically replaying state-changing work. A later explicit Resume verifies first; fresh pairing is required only when the evidence cannot safely be reconciled. This is deliberate and matches Decision 23.

---

## 8. Refresh-session status review (answers to the six questions)

**Conclusion: the fact is necessary; a standalone public endpoint is not.** `refresh_tokens` lives in the same database as the recovery service, so step verification can query it server-side. No new external route is proposed.

1. **What it inspects.** For the attempt's account and laptop device id: the exact `refresh_tokens.id` recorded by step 5, whether it is unrevoked and unexpired, whether the intent snapshot's old ids are revoked, and whether the laptop's presented `sha256(token)` equals that row's `token_hash`. It never reads or returns a token value.
2. **Which identity may request it.** The phone, through the attempt secret on `.../resume`; the laptop, through the single-use ticket/work authorization bound to the attempt plus its account token and device id. No other identity.
3. **How it proves the session belongs to the right laptop/account/attempt.** The account id in the token must equal `attempts.user_id`; the device id must equal `attempts.laptop_device_id`; the attempt must be `pending` and unexpired; the phone must match `phone_device_id` and the verifier; the laptop must hold the ticket bound to the same attempt. The refresh row is scoped by the same `user_id` and `device_id` and is the exact row id in the step evidence.
4. **Without exposing a refresh token or reusable credential.** The response is an enum (`completed`, `not_completed`, `unknown`) plus non-secret timestamps/ids. The optional commitment is `sha256` of the token the laptop already holds; it is not accepted by `/api/v1/auth/refresh` (which hashes its input again), is never logged, never returned, and is not stored anywhere new. A token value never crosses the API.
5. **Guaranteed read-only.** The handler opens a `READ ONLY` transaction and issues only `SELECT` statements. It does not call `create_refresh_token`, the device-session endpoint, rotation, or revocation code. A test asserts the handler executes no `INSERT`, `UPDATE`, or `DELETE` on `refresh_tokens`, and a code-review rule keeps it that way.
6. **When the state cannot be established.** It returns `unknown`, not `absent` and not `completed`. A database error, timeout, ambiguous ownership, or unreadable evidence is `unknown`. The caller stops; it never guesses.

**Limitation:** “a live row exists” is not the same as “the laptop holds it.” The exact row id plus the commitment comparison closes that gap. When the laptop has no token, the honest answer is “not delivered,” which leads to compensation rather than a false completion.

---

## 9. Cancellation and authority boundaries (preserved)

| Boundary | Enforcement |
|---|---|
| Account authoritative | Validity, age, progress, and cancellation are server-side; the laptop copy is rendered only. |
| Laptop copy non-authoritative | `system_status` and the tray read the cached summary; Resume is offered only after an account refresh. |
| Original phone only | Verifier match plus account and `phone_device_id` match on the same attempt. |
| Laptop cancellation authorized, not assumed | No unauthenticated localhost cancel. Tray action → native confirmation → account access token + device id; the account accepts only if the attempt is bound to that laptop/account and is pending. Returns nothing usable. |
| Offline cancellation | Cannot be reported as completed; the laptop says a connection is required and the attempt remains pending. |
| Unknown never assumed | `intent`/`unknown` becomes `completed` only through step-specific verification; otherwise stop. |
| No credentials in the record | Evidence is references and hashes, never tokens or `S`. |

**Cancellation credential limitation:** if the interruption happened before a usable online refresh session was stored, and the laptop's saved access token has expired, the laptop may be unable to authenticate a cancellation. It must explain that it cannot reach the account and leave the attempt pending. It must not fall back to a local-only cancellation that the account does not record.

---

## 10. Laptop changes (`server.py` plus one new module)

| Change | Detail |
|---|---|
| New module `jcloud_pairing_recovery.py` | Pure step catalogue, state transitions, verification helpers, and redaction helpers; unit-testable without FastAPI. |
| `/pair` request | Optional `recovery` object: `attempt_secret`, `phone_device_id`, `client_version`. Missing object = today's behavior, unchanged. |
| Attempt creation | Before `register_with_online_backend`, create the attempt with key `pairing_session_id`, hold the one-time initial work token in memory for this `/pair`, and forward the secret only over HTTPS. A definitive unsupported response may downgrade; a timeout/5xx stops before side effects. The initial token is discarded on success or failure and never written to disk. |
| Step recording | Wrap each existing side effect in `intent` → perform → verify → `complete`, in the corrected order. |
| Refresh-token save | Change `save_online_refresh_token` to return success/failure; step 6 records completion only after the file reads back. |
| Exact ids | Step 3 snapshots exact local session ids. Step 5 uses the transactional perform path and records the exact new `refresh_tokens.id`. Step 8 records the exact local `SessionModel.id` in the same local transaction. |
| Local recovery record | New DPAPI-protected record for exact local artifact ids and attested local step state. It is **not** an authorization source; Resume still requires the account. |
| Display copy | New `.pairing_recovery_display` (DPAPI) containing only attempt id, expiry, state, last check. Never read for authorization. |
| `system_status` | Add `pending_pairing_recovery` and `last_checked_at`; no attempt id exposed publicly. |
| Tray | Add **Pairing interrupted — waiting for phone** and a **Cancel interrupted pairing** item with native confirmation. |
| Failure handling | `_pairing_session_transaction` must stop erasing recovery-relevant state blindly; the attempt survives the pairing session. The pairing session still ends as today unless a step is `unknown` and recovery must continue. |
| Startup | Refresh the display summary once, read-only, when account credentials exist; never resume. If the display copy is lost but the account attempt exists, rewrite the copy from the read-only summary. |
| Resume endpoint | New `POST /api/v1/system/pair/resume`, LAN-only and pinned; rejects remote/relay sources; verifies the ticket + phone-supplied account token with the account before step work; uses that token for the claim and step calls so an expired local token does not block Resume; rate-limited; no code accepted. |
| Logging | Redact `/pair` and resume bodies; never log the secret, verifier, ticket, token, or pending pin. |

---

## 11. Phone changes

| Change | Detail |
|---|---|
| Secret creation | 32 CSPRNG bytes at pairing start; stored in `flutter_secure_storage` under an account-bound draft key **before** `/pair`. |
| Pending pin | New secure-storage key, written after the commitment check and before `/pair`; not visible to `hasPin`/`acceptPinned`; promoted on success, deleted on cancel/expiry/absence. |
| Save failure | If the secret or pending pin cannot be saved, do not call `/pair`; explain that secure storage is unavailable. |
| Draft reuse | One draft per account; reuse on retry; clear on completion, cancel, confirmed ended/expired, or the one-day window. A new pairing after Cancel generates a new secret and pin. |
| Pending attempt warning | If the account has a pending attempt and the user starts a new pairing, warn plainly and require confirmation before replacement. |
| 409 handling fix | Distinguish `pairing_in_progress`, `recovery_secret_mismatch`, `recovery_attempt_pending`, and removed-device reactivation; no “needs reactivation” for recovery states. |
| Recovery lookup | Read-only call by phone id after launch or **Not now**; no state change. |
| Discovery | Try the saved pending address with the pending pin; if stale, use native interface address + real prefix length, scan within the strict bound, and accept only a matching certificate; never call `/pair/start` or `/pair` during discovery. If the prefix cannot be read, wait rather than guessing `/24`. |
| UI | Minimal message **“Pairing didn’t finish. Tap Resume pairing to continue.”** plus **Not now** and **Cancel pairing**. Separate calm state for “Recovery already running.” No technical checklist. |
| Resume | Explicit tap only; no automatic retry; no automatic repeat of a state-changing step. The ticket is delivered only over the pinned LAN connection. |
| Not found | Stop, explain that the phone must be on the laptop's network, and leave the attempt unchanged. No unpinned fallback, no fresh pairing required before expiry. |
| Certificate mismatch | Stop, explain that the laptop's identity changed, and offer a fresh pairing. Never re-pin silently. |
| Expiry/absence/mismatch | Show the fresh-pairing message; never claim rollback or that nothing changed. |
| Cleanup | Delete the stored secret and pending pin when the attempt ends, expires, or is cancelled. If the user chooses Cancel while the account is unreachable, the phone may clear its draft because the user deliberately abandoned it, but it must say the account attempt could not be ended and will expire; it must not claim the attempt was cancelled. |

---

## 12. Compatibility and rollout

Deployment order: migration 0014 → online backend → laptop → phone. The migration is additive and safe before any client uses it.

| Scenario | Behavior |
|---|---|
| New phone + old laptop | Old laptop ignores the `recovery` object; today's pairing. No account attempt, no Resume. The phone sees no attempt and must not offer Resume. |
| Old phone + new laptop | No `recovery` object; the laptop must **not** create an attempt without a phone secret/phone id. Today's pairing; no display copy. |
| New clients + backend without 0014 | Attempt creation returns 404/501; the laptop may downgrade only on that definitive response. Timeout/5xx stops. |
| Attempt created before the feature deployed | Impossible: the table does not exist before 0014. |
| Phone loses the secret or pending pin | No Resume; a fresh pairing is required. The laptop may cancel or the attempt expires. |
| Laptop loses the display copy | The account attempt remains authoritative. On startup the laptop may rewrite the display copy from a read-only summary; it never offers Resume from the copy. |
| Account deleted mid-attempt | FK cascade deletes the attempt; resume returns absent; fresh pairing. |
| Device revoked mid-attempt | Registration/refresh verification shows revoked; recovery stops; fresh pairing. |
| Device transferred to another account | Attempt account no longer matches the device owner; recovery stops. No takeover path. |
| App reinstalled | Secret and pending pin are gone (OS secure storage); fresh pairing. |
| Laptop certificate changed or `lan_tls/` wiped | Pending pin mismatch; recovery stops; fresh pairing. No silent re-pin. |
| Laptop on another subnet / client isolation | Local discovery cannot find it; Resume waits. No remote fallback. |
| Basic plan at one-laptop limit | Registration verification returns the existing conflict; recovery stops; no automatic re-registration. |

No path weakens the original-phone possession requirement.

---

## 13. Testing strategy

| Category | Tests | What it can prove | What it cannot prove |
|---|---|---|---|
| Locally executable | `test_recovery_state_machine.py` (transitions, expiry, unknown, mismatch, duplicate keys, no-salvage), laptop endpoint tests with `TestClient` + SQLite, secret and pending-pin redaction tests, exact-id compensation tests with a fake token table, discovery unit tests with a fake pinned client and prefix cases (`/22`, `/24`, `/31`, `/32`, large prefix, no prefix), `test_pairing_identity.py` + `test_pairing_recovery.py` + `test_local_renewal.py` + `test_device_account_lifecycle.py` + `test_relay_session_lifecycle.py` + `test_require_auth_failures.py` regressions. | Logic, local transitions, auth behavior, redaction, exact-id deletion, bounded prefix arithmetic, no-regression in SQLite. | PostgreSQL behavior/locking, RLS, real network/ticket delivery, Android interface enumeration, secure storage, real TLS pinning, real pairing. |
| SQL-contract / mocked, no PostgreSQL required | `test_recovery_migration_contract.py` asserts 0014 SQL shape; `test_refresh_locking_contract.py` parses the backend AST/SQL and rejects direct refresh-token or device ownership/status writes that bypass the required helper, inverted user/device order, registration advisory locks outside registration, or unsorted multi-device locking. Mocked handler tests cover deadlock, lock timeout, rollback, commit ambiguity, and no automatic replay. Assertions confirm that compensation never uses a device-wide or timestamp-window predicate. | Migration text matches the design; direct-write guardrails exist; failures map to unconfirmed/unknown rather than success. | Real PostgreSQL lock conflicts, foreign-key lock behavior, deadlock detection, isolation, and RLS. |
| PostgreSQL staging, required before deployment | Apply 0014 up/down; RLS as anon/authenticated; partial unique indexes; transactional device-session and recovery perform; concurrent refresh versus refresh, device-session, recovery, registration, revoke/reactivate, and account deletion; same-new-device registrations for one and two accounts; revoked-device transfer versus deletion; ascending multi-device locks; no lock inversion; the phone-refresh/user-child boundary; lock-probe proof that each writer waits on the required user/device lock; forced deadlock and five-second lock timeout with rollback/`unknown` and no automatic replay; exact-id revocation; lost-response cases; deletion cascade; shifted-clock expiry; migration rollback. | Real database semantics, lock contention, FK/cascade behavior, timeout/deadlock handling, and permissions. | Phone/laptop transport, Android storage, real TLS. These tests must pass before the locking design can be called verified. |
| Real Android + laptop | End-to-end pairing, interrupted pairing, Resume after server restart, stale address, native prefix discovery on a bounded `/24` or `/22`, `/31` probing only the peer, `/32` producing no subnet probes, a prefix shorter than `/22` producing no subnet scan and no `/24` fallback, a second J-Cloud laptop, Wi-Fi + hotspot, certificate mismatch/rotation, lost responses, secret/pending-pin loss, cancellation, expiry, offline cancellation, and remote/tunnel refusal. | User-visible flow, native prefix enumeration, exact-prefix probe counts, secure storage, pinning, and LAN-only/read-only enforcement. | Production data or deployment behavior. |
| Requires separate deployment approval | Any migration on a shared database, backend deploy, laptop release, phone release, live account/device testing. | Nothing yet. | Not authorized. |

**Honest limitation:** SQL-contract tests are not PostgreSQL integration tests. `online_backend.py` has no local PostgreSQL harness, so its recovery endpoints cannot be claimed as locally integration-tested. Staging verification is required before deployment. No production migration or deployment is authorized by this plan.

**Disposable-local-database rule for 0014 upgrade/downgrade.** Any actual execution of migration 0014, including its downgrade, is limited to a newly created disposable local database containing no valuable or user data. The current local-only approval does not authorize running it against staging, production, or a shared database. If no disposable local PostgreSQL database is available, only the SQL-contract checks run; the upgrade/downgrade execution must be reported as unavailable, not passed.

Before any downgrade test, the test record must state that downgrade removes, in dependency order, `jcloud_recovery.resume_tickets`, `jcloud_recovery.step_keys`, `jcloud_recovery.attempt_steps`, and `jcloud_recovery.attempts`, then the empty `jcloud_recovery` schema after object-identity guards. The removed data is limited to recovery attempts, step state/evidence references, duplicate-prevention keys, and hashed ticket/work-authorization artifacts in those tables. It must not remove or rewrite `public.users`, `devices`, `refresh_tokens`, `phone_sessions`, relay sessions, notification/outbox records, subscriptions, payments, or any other pre-existing table or data. Actual upgrade/downgrade results and limitations must be reported separately from SQL-contract results.

**Specific regression to watch:** making `save_online_refresh_token` return failure can turn a previously “successful” pairing into a reported failure when DPAPI or disk is unavailable. That is intentional, but it must be covered by a test and called out in release notes.

---

## 14. Risks and limitations

| Risk | Mitigation / status |
|---|---|
| Phone cannot find the laptop | Saved pending address first; native interface address + real prefix length; bounded scan (1,024 probes/interface, 2,048 total, 32 concurrent, 1.5 s, 60 s); every candidate pinned; if not found, wait and explain. Different subnet/client isolation, VPN, IPv6-only, or a network with a real prefix shorter than `/22` remains a limitation; no `/24` fallback is used. |
| Phone cannot read interface prefix lengths | Do not guess `/24`. If the native enumeration fails or returns no usable IPv4 prefix, Resume waits and explains; no unpinned fallback. |
| Refresh-token insert races recovery's snapshot | User `FOR KEY SHARE` → device `FOR UPDATE` → attempt `FOR UPDATE` → token rows in every token/status mutation; `device-session` becomes one transaction; refresh re-selects `FOR UPDATE`; recovery stops on any outside id. |
| User-row/device-row circular wait | User lock always precedes device/child locks. Registration alone takes advisory → user key-share → upsert; account deletion takes user `FOR UPDATE` first, then sorted device rows. Proposed order requires PostgreSQL staging verification. |
| Deadlock or lock timeout misreported as success | Roll back, return unconfirmed/busy, retain `intent`/`unknown`, and never auto-replay. Commit-response ambiguity also remains unknown and is verified by exact evidence. |
| Lost refresh response triggers family reuse revocation | Existing `/auth/refresh` behavior is unchanged and outside recovery's compensation. Recovery's new token uses a new family (or none), so an old-family revocation cannot revoke it. A later legitimate rotation supersedes it; recovery stops rather than revoking. |
| Required lock omitted by a future route | AST/SQL contract rejects direct token/device writes and lock inversion; staging lock probes cover known routes. The user-first rule must also cover other `users`-FK child writers, including `phone_refresh`, before any whole-backend deadlock claim. |
| Another J-Cloud laptop is found first | Pinned TLS identity selects the original; health response alone is never accepted. |
| Trust-on-first-use during Resume | Prohibited. The pending pin is established during the original code-checked pairing; a missing pin means no Resume. |
| Pending pin lost or secure storage fails | No Resume; pairing does not start if the pin/secret cannot be saved. |
| Certificate rotation | Pin mismatch stops recovery; fresh pairing. Never silently re-pin. |
| Duplicate effects after a lost response | Intent/completion, exact row ids, verification; no exactly-once claim. |
| Orphan refresh token counted as delivered | Exact row id + commitment; absent commitment → not delivered → compensate exact id. |
| Compensation revokes a newer legitimate token | Exact `new_token_id` only; any unrevoked id outside the intent snapshot causes a stop, never a revocation. |
| Local cleanup deletes the wrong session | Exact `SessionModel.id` only; new ids outside the snapshot cause a stop. |
| Laptop copy becomes de facto authority | Separate display file, no auth reads, tests asserting it cannot authorize. |
| `save_online_refresh_token` swallow | Change to checked result; step 6 verifies read-back. |
| Cancellation without a usable credential | Report connection needed; attempt stays pending; no local-only cancellation. |
| Expiry cleanup never runs | Read-time expiry authoritative; end-of-attempt delete; failed delete → unusable; bounded sweep. |
| Secret lost on reinstall | Accepted: no recovery, fresh pairing (Decision 4). |
| Secret/verifier in logs | Redaction helper + captured-log test; request-body logging disabled for these routes. |
| Transient secret on the laptop | In-memory only; no disk/log; account hashes immediately. Residual exposure is documented; a phone-to-account-direct flow would need a new pre-pair binding and is not adopted. |
| Server clock manipulation | Account clock only; local clock never decides. |
| Basic-plan/account deletion mid-attempt | Next read returns contradiction/absence; stop; fresh pairing. |
| Migration mistakes | Guard, additive transaction, RLS/revokes contract test, staging up/down. |
| Initial work-token window after a crash | Short TTL, attempt must remain `pending`, and the token is never accepted for Resume; the laptop stops on failure. Residual window documented. |
| Scope creep | No refactor beyond the required recording hooks, one-transaction `create_device_session`, user-first/device locking corrections needed for safe account deletion and recovery, and the small native interface method; no new dependency, scheduler, or framework. |

---

## 15. Explicit non-goals

- No credential synchronization (Recovery Step 6).
- No changes to Master Stages 3–6.
- No new dependency, framework, background scheduler, or cron.
- No refactor of the pairing transaction beyond the required recording hooks and the explicit `/auth/device-session` one-transaction plus user-first locking corrections needed for race and deadlock prevention.
- No production access, deployment, migration, or live pairing in this review.
- No standalone refresh-session endpoint and no remote Resume transport.

---

## 16. Approval status

**Approved for staged local implementation and testing on 2026-11-21; Checkpoints 1–5 are locally complete.** Decision 28 settles the transport. The phone-generated secret is settled by the Decision 21 amendment. The refresh-token race is resolved with a shared per-device row lock under a complete user-first lock order, and the discovery plan uses real interface prefix lengths with strict bounds and no `/24` fallback. No further product decision is open. Deployment, production migration, commit, and push remain unauthorized; PostgreSQL staging and physical-device verification remain outstanding.

Four implementation facts must remain visible: `/auth/device-session` must become one transaction; every refresh-token/device-status writer must take the user-key-share and device-row locks in the documented order; the account-deletion preflight must cover other `users`-FK child writers, including `phone_refresh`; and a subnet with a real prefix shorter than `/22` is not scanned at all rather than partially scanned as a `/24`. These are test requirements, not optional polish. A broader large-network scan or a manual-address fallback would be a separate product/UX decision.

The separate approval later authorized local implementation and testing only. It did not authorize deployment, production migration, commit, push, or Step 6.

---

## 17. Approval-gate clarifications and staged implementation record

The owner completed the final implementation-approval interview and chose staged checkpoints, inclusion of the required existing authentication/device changes, preservation of all recovery restrictions, exact-artifact cleanup, local-only testing, and stopping at failed checkpoints. These are workflow/scope choices, not changes to Decisions 1–28 and not final implementation approval.

### 17.1 Mandatory checkpoint completion criteria

A checkpoint is **not** complete merely because its code has been written or its tests have been created. It may be declared complete only after:

1. Its changes have been inspected against the approved scope and the pre-existing user work.
2. Every test required for that local checkpoint has actually been executed.
3. Test results, failures, and unavailable checks have been reported honestly.
4. Every blocking issue has been resolved within the approved scope and the affected checks rerun.
5. No unresolved security, architectural, or correctness issue remains that affects a dependent stage.

An unavailable test is **not a pass**. Dependent implementation stages must not proceed past a failed or unverified blocking checkpoint. Deferred PostgreSQL staging and physical-device checks remain clearly labelled as deployment-blocking verification, not local passes. Routine corrections stay within scope; broader refactoring, weakened security, skipped tests, or new product/architecture decisions require stopping and consulting the owner.

### 17.2 Approval status after clarification — APPROVED FOR LOCAL IMPLEMENTATION; CHECKPOINT 1 COMPLETE

The final approval gate was presented with the exact expected file scope, migration 0014, staged sequence, local-only verification boundary, selective rollback rules, and explicit exclusions. The owner then explicitly stated: “I approve the final Recovery Step 5 implementation scope summarized at the approval gate, including the saved clarifications. I authorize local implementation and testing only, with no deployment, production migration, commit, or push.” All checkpoint completion criteria and scope exclusions remain binding.

### 17.3 Checkpoint 1 preflight blocker — additional-file decision required

The required read-only writer inventory found a concrete user-first inversion in `jcloud_push_b1.py`, which was not included in the approved file scope. Its nested `phone()` helper locks `public.phone_sessions ... FOR UPDATE`; enrollment/test paths can subsequently insert `public.jcloud_push_registrations` or `public.jcloud_push_tests`, both with `user_id REFERENCES public.users(id)`. Proposed account deletion takes the user lock first and later cascades through those children. A push transaction can therefore hold the phone-session row while waiting for the user row as deletion holds the user row and waits for that child. This is a source-derived risk, not a reproduced deadlock.

Checkpoint 1 is blocked before application-code edits. The proposed minimal correction is one user-row `FOR KEY SHARE` acquisition at the start of that helper, before the phone-session lock, covered by the already-approved locking-contract test. This would add `jcloud_push_b1.py` to the approved file scope without changing push authentication semantics. The owner must approve that additional file or pause implementation; no silent scope expansion is permitted. Other inspected paths did not require equivalent edits: relay creation already locks the user first, payment inserts its user-FK row before locking subscriptions, `create_phone_refresh_token` has no earlier child-row lock, and laptop-presence insertion obtains the user FK before its presence lock.


### 17.4 Checkpoint 1 completed; additional push-writer scope approved

The owner selected Option A and explicitly approved adding `jcloud_push_b1.py` only for the minimal user-first lock correction and its existing locking-contract coverage. No push authentication or notification behavior was redesigned.

Checkpoint 1 implemented the shared account/device synchronization foundation in `online_backend.py`: registration uses advisory → user `FOR KEY SHARE` → device upsert; device-scoped token/status writers use user `FOR KEY SHARE` → device `FOR UPDATE` → token rows; account deletion uses user `FOR UPDATE` → ascending `device_id` device locks → child effects → user deletion. Device-session revocation/insertion now share one transaction and return the exact new token row id to the caller. Laptop and phone refresh use unlocked identity discovery followed by user/device locking as applicable and a locked token re-read. Existing ownership, active-status, expiry, Basic-limit, and reuse-family behavior is retained. The push helper now locks the user before the phone session.

`test_refresh_locking_contract.py` adds AST/SQL future-writer detection, exact lock-order assertions, atomic device-session checks, locked refresh re-read checks, phone rotation/reuse coverage, and simulated lock-failure rollback tests. `test_device_account_lifecycle.py`'s database double was extended to return the already-authenticated account for the new lock queries; its original assertions were preserved.

**Executed local results:** 14 locking-contract tests passed; 5 device/account lifecycle tests passed; 9 auth-failure tests passed; 14 local-renewal plus 20 relay-lifecycle tests passed (62 total across four commands). Python compilation passed for the edited backend modules. Importing `server.py` in the auth/local-renewal commands logged a pre-existing/environmental UDP discovery-port conflict (`WinError 10048`), but all 43 tests in those two commands passed. No real PostgreSQL database was accessed. Real lock contention, foreign-key/deadlock behavior, and isolation remain unverified and require the separately authorized PostgreSQL staging checks before deployment; they are not represented as local passes.

### 17.5 Checkpoint 2 implemented and locally complete

Checkpoint 2 added the additive migration `migrations/versions/0014_recovery_attempts.py` and the account-side recovery service in `online_backend.py`. The migration creates `jcloud_recovery.attempts`, `attempt_steps`, `step_keys`, and `resume_tickets` with the Section 4 columns, the two uniqueness rules (`(laptop_device_id, pairing_session_id)` and one pending attempt per laptop), the expiry/state checks, RLS, and `REVOKE ALL` for every table. No plaintext secret, ticket, work authorization, account token, refresh token, or password is stored. `downgrade()` is guarded by an unexpected-object check and a table-identity check, and drops only the four 0014 tables in dependency order plus the empty `jcloud_recovery` schema.

The backend now exposes the ten Section 5 routes and only those routes. State-changing handlers take a transaction-local 5-second `lock_timeout`; the device-bound handlers read the attempt's laptop id without a lock, acquire user `FOR KEY SHARE` and device `FOR UPDATE` through `_lock_device_for_mutation`, and only then lock the attempt row. Step 5 performs in one transaction: it snapshots unrevoked token ids at intent, stops without revocation if any unrevoked id lies outside the snapshot plus the exact prior compensation id, revokes only the exact recorded ids, and inserts the replacement with no reused family id. A repeated `perform` with the same key returns `recovery_step_already_performed` and never issues a second token. A new generation is the explicit compensation path: it retains the original snapshot and adds only the prior exact `new_token_id`, so a newer legitimate session still causes `recovery_superseded` rather than revocation. Verification runs in a `READ ONLY` transaction. Every attempt read uses the server clock; expiry and every end state erase the attempt and its dependent rows. Work, ticket, and secret verifiers use distinct domain-separated SHA-256 labels and `hmac.compare_digest`; evidence is a strict per-step allowlist that rejects unknown fields. No recovery request body or secret is logged.

**Executed local results:** 10 state-machine tests passed (idempotent creation, secret mismatch, replacement, single-use ticket, device-bound claim, step-key replay/conflict, evidence rejection, exact-id perform, supersession stop, cancellation authorization). 13 SQL/AST contract tests passed (migration shape, uniqueness, RLS/revokes, guarded downgrade, all ten routes, device-before-attempt order, read-only verification, bounded lock timeout, contention mapping, digest separation, no request logging). The 13 existing locking-contract tests and 28 device/account/auth regressions also passed. Python compilation passed. No PostgreSQL database was accessed; migration upgrade/downgrade, real lock contention, deadlock/lock-timeout behavior, foreign-key locking, isolation, and RLS remain unverified and are not claimed as passes. They remain required staging checks before deployment.

### 17.6 Checkpoint 3 implemented and locally complete

Checkpoint 3 added `jcloud_pairing_recovery.py` (pure step catalogue, `/pair` recovery-object validation, and an account-API client that performs exactly one HTTP attempt per call and never retries) and wired it into `server.py`. `/pair` now accepts the optional recovery object; malformed input is refused before any state-changing work; attempt creation stops on timeout/connection error/5xx and downgrades only on a definitive 404/501. Every existing side effect is wrapped in `intent` → perform → `complete`, with exact ids recorded for the old local sessions, the refreshed account token row, and the issued local session. `save_online_refresh_token` returns a checked result and step 6 completes only after the write succeeds. The attempt survives pairing-session cleanup; the display copy is DPAPI-protected and display-only, `system_status` exposes `pending_pairing_recovery` without an attempt id, and the tray offers a disabled “Pairing interrupted — waiting for phone” item plus a confirmed “Cancel interrupted pairing” action. The new `POST /api/v1/system/pair/resume` rejects remote/relay sources, requires LAN access, accepts no pairing code, claims the phone-issued ticket with the phone-supplied account token, and reuses the same step catalogue. It uses the laptop's own persisted device id for the claim rather than accepting a device id from the phone. No secret, ticket, work authorization, account token, refresh token, or local session token is logged or written into the display copy.

**Executed local results:** `test_pairing_recovery_client.py` (9 tests: legacy/malformed payloads, step order, 404/501 downgrade only, 5xx and connection error staying unknown with one attempt, work header only, backend code preservation, no retry loops) passed. The existing `test_pairing_recovery.py` (5), `test_pairing_identity.py` (25), and `test_local_renewal.py` (14) regressions also passed: **53 tests across four commands**. Python compilation passed for `server.py`, `online_backend.py`, and the new module. Real LAN TLS, ticket delivery, a physical phone, PostgreSQL, and real interrupted pairing were not executed and are not claimed as passes; they remain deployment-blocking verification.

### 17.7 Checkpoint 4 implemented and locally complete

Checkpoint 4 added the phone half of Recovery Step 5. `MainActivity.kt` exposes each usable IPv4 interface's address and real `networkPrefixLength` through the `com.jcloud.mycloud/network_prefix` MethodChannel; no runtime permission is requested. `network_prefix_service.dart` is pure, testable arithmetic over those values: the real prefix is used for every subnet, `/22`–`/30` scan only their usable range excluding network, broadcast, and the phone, `/31` probes only the other endpoint, `/32` performs no subnet scan, and a real prefix shorter than `/22` is skipped entirely with no `/24` guess. All of the phone's own addresses are excluded across every interface, and the bounds stay at 1,024 probes per interface, 2,048 total, 32 concurrent, 1.5 s each, with a 60 s scan deadline. `pairing_recovery.dart` stores one account-bound draft in `flutter_secure_storage`: a 32-byte secret and opaque phone id are written before `/pair`; the pending pin is written only after the commitment check and before `/pair`; an absent, malformed, or older-than-24-hours draft is deleted rather than reused. The locator is read-only and pinned: it tries the saved pending address first, then the real-prefix range, and accepts only a pinned TLS handshake plus `GET /api/v1/health` returning `service=j-cloud-laptop` with `lan_tls`. It never calls `/pair/start`, `/pair/reveal`, `/pair`, or `/pair/resume`. The pairing screen and root prompt offer only an explicit Resume (no automatic retry), a deliberate Cancel with honest wording, and a read-only pending lookup after launch or Not now; the prompt now says “Pairing didn’t finish” rather than claiming the phone was never paired. `/pair` sends the recovery object, and refusal handling distinguishes secret/phone mismatch, pending attempt, already-running Resume, superseded, unsupported, and unknown outcomes. Resume requires the pending pin, obtains a ticket from the account, and posts to the laptop's pinned LAN endpoint with no pairing code.

**Executed local results:** `flutter analyze lib` reported no issues. 68 Dart tests passed across seven files (`pairing_recovery_test`, `secure_pairing_persistence_test`, `secure_pairing_laptop_identity_test`, `pairing_restart_test`, `persistent_pairing_test`, `paired_laptop_device_id_test`, `lan_recovery_test`), covering `/22`, `/24`, `/31` peer-only, `/32` no-scan, shorter-than-`/22` no-fallback, deduplication and total bounds, cellular/VPN exclusion, draft creation/reuse/account scoping/expiry/clear, and the existing pairing and LAN regressions. The seven backend modules also passed 87 tests, and Python compilation passed for the edited backend modules. Native MethodChannel enumeration, OEM prefix behavior, real secure storage, pinned TLS, a real LAN scan, a physical phone/laptop, a live account, ticket delivery, and PostgreSQL were **not** executed and are not claimed as passes; they remain deployment-blocking verification, as do the PostgreSQL checks in Section 13.

### 17.8 Checkpoint 5 complete: final local verification and evidence

Checkpoint 5 re-ran the approved local verification after the last phone-side edit and inspected the resulting change set. No production system, database, commit, push, or deployment was touched.

**Final local results (executed 2026-11-22):**

- `python -m py_compile server.py online_backend.py jcloud_pairing_recovery.py jcloud_push_b1.py` — passed.
- `python -m unittest test_recovery_state_machine test_recovery_migration_contract test_refresh_locking_contract test_device_account_lifecycle test_require_auth_failures test_local_renewal test_relay_session_lifecycle test_pairing_recovery test_pairing_recovery_client test_pairing_identity` — **130 tests passed**, exit status 0.
- `flutter analyze lib` — **no issues found**.
- `flutter test` on the seven pairing/recovery suites — **68 tests passed**, exit status 0.

**Change inspection:** This stage's backend edits were limited to `server.py`, `online_backend.py`, and the previously approved minimal `jcloud_push_b1.py` user-first correction. New backend files are `jcloud_pairing_recovery.py`, `migrations/versions/0014_recovery_attempts.py`, `test_pairing_recovery_client.py`, `test_recovery_state_machine.py`, `test_recovery_migration_contract.py`, and `test_refresh_locking_contract.py`. This stage's phone edits were limited to `MainActivity.kt`, `api_service.dart`, `pairing_screen.dart`, and `root_shell.dart`, with new `network_prefix_service.dart`, `recovery_models.dart`, `pairing_recovery.dart`, and `test/pairing_recovery_test.dart`. Both planning documents were updated. Pre-existing modified/untracked work in both repositories was left in place; `api_service.dart.bak`, `android/gradle.properties`, and unrelated pre-existing edits were not created or altered by this stage. No migration, schema, configuration, dependency, or production change was executed.

**Honest limits:** This checkpoint proves local logic, contracts, compilation, and regression behavior only. Real PostgreSQL migration upgrade/downgrade, RLS, lock contention, deadlock/lock-timeout behavior, and foreign-key locking remain unexecuted. Native Android interface enumeration, OEM prefix values, secure storage on a device, pinned TLS, real LAN discovery, ticket delivery, a physical phone/laptop, a live account, and real interrupted pairing also remain unexecuted. Those are deployment-blocking checks, not passes. Production deployment, production migration, commits, and pushes remain unauthorized.

### 17.9 Recovery Step 6 (Package E) verified locally — 2026-11-29

Package E is verification and documentation under the authorized E-4 Option B, not a
feature build. It adds no table, column, endpoint, cache or credential retention:
the fail-closed reuse rule and family revocation are unchanged.

**Added to `test_refresh_locking_contract.py`** (new `LaptopRefreshContractTests`, four
tests against a fake HTTP endpoint and a temp token file):

- One HTTP attempt per call. `_refresh_online_access_token_locked` contains exactly one
  `requests.post(` and no retry loop, so no call can consume two tokens.
- Concurrent callers rotate once. With the first caller holding the refresh lock across
  a blocked response, the second caller observes the rotated token and returns success
  without a second request; the replacement is saved once.
- A transient failure (connection error, no server-side rotation) keeps the still-valid
  token and its file, reports failure, and a later attempt rotates normally. This is the
  honest counterpart to E-4: only a lost *success* is unrecoverable.
- A lost success response ends in reuse refusal, not replay: the first attempt keeps the
  now-spent token after its response is lost; the next attempt presents the same token,
  receives 401, deletes the token file and clears memory, with no second request inside
  either call and no call to `save_online_refresh_token`.

**Executed results:** `test_refresh_locking_contract.LaptopRefreshContractTests` —
4 tests, `OK`, exit 0, repeated twice to check the threaded test for flakiness. The whole
module — 19 tests, `OK`, exit 0. No source file changed for this package.

**Limits:** these are mocked laptop-side contract tests. They do not execute
PostgreSQL, do not prove a real lost response, and do not convert any Package D check
into a pass. The accepted E-4 limitation is recorded in
`PAIRING_COMPATIBILITY_ROLLOUT.md` §5 and §6 so it travels with the recovery wording.

**Attempt lifetime (owner input, resolved by code inspection):** `RECOVERY_ATTEMPT_TTL`
is `datetime.timedelta(hours=24)` with no production override;
`JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS` is honoured only when `JCLOUD_ENV=staging` and only
within 60 s…24 h. The approved roughly-one-day policy is therefore the default and is
unchanged; no production shortening path exists.

**E-3 parameters (unchanged):** neither the minimum recovery-capable client version nor
the compatibility-window duration can be recorded as numbers yet. The minimum is the
first released build that sends `client_version` in the `/api/v1/system/pair` recovery
object — no released build does, so no value can be named; the window starts at that
release and its duration remains an owner input at that point. Recording a number now
would gate on a field no client sends.
