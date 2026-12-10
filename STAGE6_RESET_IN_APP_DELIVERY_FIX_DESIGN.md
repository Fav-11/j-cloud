# Stage 6 — Password reset: in-app code delivery (Option A′) + change-password (Option D)

Date: 2026-12-09. Owner-approved at this session: **implement Option A′ on the
password-reset request endpoint with hermetic tests; design Option D only.**

## §0 Findings this design rests on (self-interviewed against the source, not memory)

| # | Claim | Evidence |
|---|-------|----------|
| 1 | Reset delivery is dead in production: with no `RESEND_API_KEY`/`PASSWORD_RESET_FROM`, the code is committed but never delivered, and the endpoint still answers the generic 202. | [online_backend.py:4175-4197](online_backend.py#L4175-L4197) (`_send_reset_email` → `_reset_delivery_recorded("unconfigured")`) and [online_backend.py:4218-4228](online_backend.py#L4218-L4228) |
| 2 | The generic answer is one object, identical for known/unknown addresses: `{"ok": True, "message": "If an account exists for that email, a reset code has been sent."}`. | [online_backend.py:4238-4245](online_backend.py#L4238-L4245) |
| 3 | The B1 phone proof sequence (user row `FOR KEY SHARE` → `phone_sessions ... FOR UPDATE` → advisory lock → `jcloud_push_registrations ... FOR UPDATE` → `owns_registration`) is proven and tested; reusing it moves no check to a weaker domain. | [jcloud_push_b1.py:141-172](jcloud_push_b1.py#L141-L172), `owns_registration` [jcloud_push_b1.py:55-61](jcloud_push_b1.py#L55-L61), tests in [test_refresh_locking_contract.py](test_refresh_locking_contract.py) |
| 4 | The phone persists exactly the proof `jcloud_push_b1.PhoneProof` consumes (registration `{id, guard}` and `phone_refresh_token`), so no new credential is created. | push_notification_service.dart:375, :109-110 (registration persisted); api_service.dart:437 / online_service.dart:247-310 (`phone_refresh_token` in secure storage) |
| 5 | Codes are already stored only as SHA-256, single live code per account, 15-minute TTL, 5 attempts, and a successful confirm revokes every refresh token and phone session. | [online_backend.py:4010-4018](online_backend.py#L4010-L4018) (`_hash_reset_code`), 4203-4218, [online_backend.py:4376-4410](online_backend.py#L4376-L4410) |
| 6 | `get_current_user` fails closed (jti required, revocation store unreadable → 503) — wrapping it in an optional dependency that swallows **only** HTTPException preserves that for token-carrying callers while unauthenticated callers keep today's behaviour. | [online_backend.py:1900-1969](online_backend.py#L1900-L1969) |
| 7 | The laptop/desktop has no password endpoint at all (`grep` over server.py). Option D's design therefore names the server module, not the desktop. | server.py grep, 0 matches |

Corrections to STAGE5_RESET_DELIVERY_ALTERNATIVES.md folded in: email
verification is Google-token-based, not email-delivered
([online_backend.py:4475-4544](online_backend.py#L4475-L4544)); a create-only
Google-gated `set-password` already exists
([online_backend.py:3872-3996](online_backend.py#L3872-L3996)) but no
change-password for password accounts exists.

## §1 Option A′ — design (implemented in this change)

**Flow.** `POST /api/v1/auth/password-reset/request` keeps its unauthenticated
contract. It accepts one **optional** thing the authenticated phone already
holds: `Authorization: Bearer <access JWT>` plus body fields
`phone_refresh_token`, `registration_id`, `guard` (all optional, empty if
absent).

1. Limiter first, unchanged — `reset_ip` and `reset_account` count in their own
   committed block **before** any proof work ([online_backend.py:4152-4173](online_backend.py#L4152-L4173)).
   The proof path cannot bypass the limiter, and the limiter cannot lock out
   sign-in.
2. Email lookup and code creation are **byte-identical to today**: a known
   address deletes any unconsumed code, inserts the SHA-256 of a fresh
   five-digit code, and (if configured) calls `_send_reset_email`. A proof that
   fails validation must not change any of this — otherwise a broken proof
   becomes an existence oracle via the *absence* of a code.
3. **Only when** the optional proof validates — the exact B1 sequence
   (`phone()` then `registration()`/`owns_registration`), read-only, no writes —
   **and** the proven account is the account the addressed email resolved to,
   does the response gain one field: `"reset_code": <the code>` (plus
   `"expires_in"`). Otherwise the response is exactly finding 2's object.

**Why it does not weaken security.**

- **Constant-answer invariant holds by construction.** Unproven, malformed,
  revoked, expired or mismatched proofs all produce finding 2's object. A
  caller who can obtain a `reset_code` must already control a live phone
  session (token hash, not revoked, unexpired, `FOR UPDATE`) *and* the
  registration's `guard` (hmac-compared digest, `active` state) *for the same
  account the email names* — i.e. exactly the possession the phone B1 test push
  route already treats as proof ([jcloud_push_b1.py:296-320](jcloud_push_b1.py#L296-L320)).
  Nothing is moved from the service domain to the client domain; the client
  proves possession, the server decides.
- **No new trust in the client.** The JWT is verified server-side with the
  existing fail-closed revocation check (finding 6); the refresh token and
  guard are hashed and compared server-side; the code is generated by the
  server with `secrets`.
- **No enumeration is added.** The body differs only for a caller who already
  owns the account; every unproven caller sees one answer whether the address
  exists, the proof is stale, or it belongs to a different account.
- **Lock order is the existing one, not a new one.** Proof validation runs
  after the email lookup (which, as in `password_reset_confirm`, legitimately
  precedes any lock) and takes the parent user row `FOR KEY SHARE` *before*
  `phone_sessions FOR UPDATE`, *before* the advisory lock, *before* the
  registration row, and *before* any `jcloud_password_reset.codes` write —
  the same order as finding 3. A newly added contract test pins this.
- **Codes never appear anywhere durable in a new place**: same hashed column,
  no logging (existing tests assert the code is not in `send.call_args_list`;
  the new tests assert it is not in any SQL parameter).

**Rejected alternatives (from STAGE5_RESET_DELIVERY_ALTERNATIVES.md, still rejected):**
A (push/FCM outbox delivery) — needs migration 0020 + `EVENT_KINDS` change and
depends on the unverified `wake_due()` cron; strictly more machinery for the
same coverage. B (SMTP) — no smtplib in the tree, unverified egress.
C (code in response to everyone) — a reset-anybody primitive. F (manual) —
does not scale. E (delivery-account) — credential custody AGENTS.md §4 forbids.

**Risk.** Scope: one optional dependency, one read-only helper, three optional
model fields, one conditional response field. If the phone proof is ever
removed, deleting the helper restores today's behaviour exactly.

**Verification (all runnable in this environment, no DB/network/FastAPI startup):**
`test_password_reset.py` gains: (a) complete valid proof + matching account →
`reset_code` present, matches the code the insert hashed; (b) valid proof whose
JWT account is a *different* account than the addressed email → generic object,
no `reset_code`, code still issued; (c) revoked/absent phone session →
generic object; (d) malformed fields (short/oversized/non-opaque) → generic
object and **no phone SQL executed at all**; (e) limiter rows are still
consulted when a proof is attached; (f) source-level: the code never appears in
connection SQL or logger arguments. `test_refresh_locking_contract.py` gains a
lock-order test for the request route. Not verifiable here: the Dart half
(outside this repo, needs rebuild+install — AGENTS.md §3b), live PostgreSQL
locking, real FCM/phone sessions.

## §2 Option D — change-password for signed-in users (implemented 2026-12-09 — see §4)

**Motivation.** A′ covers users whose phone is enrolled. A signed-in user on the
laptop/desktop with a password has no way to rotate it without a reset: the
only password endpoint is Google-only and create-only
([online_backend.py:3872-3996](online_backend.py#L3872-L3996), 409
`password_already_set`), and the desktop has none (finding 7).

**Design.** `POST /api/v1/auth/change-password` in `online_backend.py`,
authenticated with the **existing** `get_current_user` (the client domain —
same as verify-email and set-password; never weaker):

- Body: `current_password`, `new_password`. Length floor
  `NEW_PASSWORD_MIN_LENGTH` (8), reused exactly as the reset enforces it
  ([online_backend.py:4166-4172](online_backend.py#L4166-L4172)); no new
  strength policy, matching the comment at 4006-4008.
- Verify `current_password` with the existing Argon2 verifier
  `verify_password_argon2` ([online_backend.py:1552](online_backend.py#L1552),
  the same one login uses) before any write; wrong current password → 401
  `current_password_incorrect`, same generic shape the login failure uses so
  the two cannot be told apart from outside.
- Parent account row locked `FOR KEY SHARE` via the existing
  `_lock_user_key_share` (the shared order — see
  [online_backend.py:4309](online_backend.py#L4309) usage in confirm) **before**
  re-reading `users.password_hash`, then a **conditional** update `UPDATE users
  SET password_hash = %s WHERE id = %s AND password_hash = %s` on the
  re-read value, exactly as `set-password` guards against a parallel write
  ([online_backend.py:3969-3996](online_backend.py#L3969-L3996)); rowcount ≠ 1
  → 409 `password_changed_in_parallel`.
- On success, revoke **other** sessions: the current access token's `jti`
  survives (the response returns a fresh rotation for web? — simplest: revoke
  all `refresh_tokens` for the account except the caller's current family, and
  all `phone_sessions` except the caller's own phone family when the caller is
  the phone). The reset endpoint's revoke-everything
  ([online_backend.py:4376-4396](online_backend.py#L4376-L4396)) is the wrong
  default here: changing a password should not silently sign the phone out
  mid-backup. Decision needed from owner: revoke-others (recommended) vs
  revoke-all.
- Client: a "Change password" row in the existing settings section beside the
  "Set password" entry in the Flutter app
  (`lib/screens/settings_tab.dart:248,452`), API method in
  `lib/services/api_service.dart` following the `_authRequest` pattern.
  Desktop: a change-password entry in the existing settings surface, since the
  desktop currently has **no** password endpoint (finding 7).

**Security properties.** No unauthenticated path; no enumeration (only a
signed-in caller can learn that a current password is wrong); no new
credential; same verifier, same minimum length, same conditional-write guard as
the approved `set-password`.

**Verification (implemented).** `test_change_password.py`: wrong current
password → 401 with no `UPDATE users` executed; correct → rowcount-1 path taken
and sessions revoked except the caller's own; parallel-change → 409; short new
password → 400 before DB access; lock-order contract test in the locking-contract
suite (`_lock_user_key_share` before the `password_hash` re-read and update).
Results in §4. **Open questions for the owner:** (1) ~~revoke-others vs
revoke-all on success~~ **resolved: revoke-others**, with an optional
`keep_refresh_token` body field naming the one session left alive (absent →
revoke everything, the fail-safe default); (2) whether the desktop gets an
entry in the same change; (3) whether Google-only accounts may also set a
password here (they already can, via `set-password` + Google re-auth — this
endpoint answers them the generic 401, same as a wrong password).

## §3 Implementation record — Option A′ (2026-12-09)

**Changed files.** `online_backend.py` (endpoint + model + optional auth
dependency + read-only proof helper), `test_password_reset.py` (8 new hermetic
cases in `PasswordResetInAppDeliveryTests`, existing request `_run` now passes
`user=None` explicitly), `test_refresh_locking_contract.py` (new lock-order
test `test_reset_in_app_proof_locks_account_before_phone_child_rows`).
Option D was implemented later the same day — see §4.

**Deviation found and fixed during implementation.** The first applied edit
renamed the email-lookup row to `account` but left the supersede
`DELETE ... WHERE user_id = %s` parameterized with `user["id"]` — the optional
JWT payload, which is `None` on the unauthenticated path and would have raised
`TypeError` on every plain reset request. Caught by re-reading the diff before
running tests; fixed to `account["id"]`
([online_backend.py](online_backend.py) password-reset request route). The
new hermetic tests would also have caught it (they call the endpoint with
`user=None`).

**Lock order as implemented.** `_reset_phone_proof_confirms` takes
`users FOR KEY SHARE` → `phone_sessions FOR UPDATE` → `pg_advisory_xact_lock`
→ `jcloud_push_registrations FOR UPDATE`, all strictly before the
`jcloud_password_reset.codes` DELETE/INSERT in the same transaction; pinned by
the new contract test.

**Verification actually run in this environment (2026-12-09, no DB, no
network, no FastAPI startup):**

- `python -m unittest test_password_reset -v` → **27 tests, OK**, including
  the 8 new cases: valid proof + matching account → `reset_code` present and
  equal to the code whose SHA-256 was inserted (plaintext never in any SQL
  params), supersede-before-insert, `expires_in` set; proof for a different
  account → generic object and the phone tables are never queried; dead
  session, guard mismatch, malformed proof → generic object; no proof fields
  / no access token → response keys exactly `{ok, message}`; limiter locked
  → 429 before the main connection is even opened.
- `python -m unittest test_refresh_locking_contract` → **26 tests, OK**,
  including the new A′ lock-order test.

**Not verifiable here (recorded, not claimed):** the Flutter phone half that
would attach the proof and display the code
(`my_cloud_app/lib/screens/auth/forgot_password_screen.dart`,
`lib/services/api_service.dart`) — outside this repo (AGENTS.md §3b), needs a
rebuild and install; live PostgreSQL lock interleavings; real FCM/phone
sessions. A user with no enrolled phone and no working email remains covered
only by domain+Resend or manual recovery — unchanged from the §1 risk note.

## §4 Implementation record — Option D (2026-12-09)

**Changed files.** `online_backend.py` (`ChangePasswordRequest` model next to
`PasswordResetConfirm`; `POST /api/v1/auth/change-password` route after
`password_reset_confirm`), `test_change_password.py` (new, 9 hermetic cases,
written red first — all 9 errored on the missing route/model, then passed
green), `test_refresh_locking_contract.py` (`"change_password":
"_lock_user_key_share"` added to `LOCKED_WRITERS` so the source scan pins the
parent-account lock before both child-table revocations).

**As implemented.** Body: `current_password` (SecretStr), `new_password`,
optional `keep_refresh_token` (SecretStr). Length floor `NEW_PASSWORD_MIN_LENGTH`
and ceiling `MAX_PASSWORD_LENGTH`, both rejected 400 before any DB access.
The account limiter (`_check_and_record` scope `"account"`, subject
`"user:<id>"` from the verified token) is checked+recorded on its own
connection first — a locked account gets 429 before the password is read.
Then on the main connection: `_lock_user_key_share` (401 if the account is
gone) → re-read `password_hash` → `verify_password` (the login verifier; a
Google-only hash fails it) → wrong/absent answers 401
`"Invalid email or password"`, the login failure's exact generic shape, with
no write → conditional `UPDATE users SET password_hash = %s WHERE id = %s AND
password_hash = %s` on the re-read value, rowcount ≠ 1 → 409
`password_changed_in_parallel` with no revocation → on success, revoke-others:
`UPDATE refresh_tokens` / `UPDATE phone_sessions ... SET revoked = TRUE WHERE
user_id = %s AND revoked = FALSE` plus `AND token_hash <> %s` when a keep
token is supplied (params: account id, `hash_refresh_token(keep)`), plain
revoke-all otherwise → `_check_and_record(..., success=True)` clears the
account limiter, same as a successful login → commit. The two revocation
statements are written out explicitly (not looped over a table name) so the
locking-contract regexes see them. Response: `{"ok": True, "message": ...}`.
No migration, no new table, no new credential, no client change — the
desktop/Flutter entries remain open questions (2)/(3) in §2.

**Security properties.** Existing `get_current_user` only (client domain, same
as verify-email/set-password); current password verified with the login
verifier before any write; wrong password and Google-only account are
indistinguishable from a login failure; conditional write defeats a parallel
change; revoke-others keeps the caller signed in while ending every other
session, and without a provable keep token nothing survives; limiter counts
wrong-password attempts and clears on success.

**Verification actually run in this environment (2026-12-09, no DB, no
network, no FastAPI startup):**

- Red first: `venv/Scripts/python.exe -m unittest test_change_password -v` →
  9 tests, all ERROR (`AttributeError: module 'online_backend' has no
  attribute 'change_password'` / `'ChangePasswordRequest'`).
- Green: same command → **9 tests, OK** (wrong current password → 401, no
  `UPDATE users`/`refresh_tokens`/`phone_sessions`; Google-only → same 401;
  deleted account → 401 at the lock; short/long new password → 400 with zero
  DB connections handed out; success → argon2 hash of the NEW password in the
  conditional UPDATE params `(new_hash, 7, old_hash)`, both child tables
  revoked with `token_hash <> keep_hash` params `(7, keep_hash)`, limiter
  cleared with scope `account`; no keep token → revoke-all with params `(7,)`;
  parallel change → 409, nothing revoked; locked limiter → 429 with the main
  connection never opened).
- `venv/Scripts/python.exe -m unittest test_refresh_locking_contract` →
  **26 tests, OK**, including the new `change_password` entry in
  `LOCKED_WRITERS` (lock precedes both child-table mutations).
- Focused: `pytest -q test_password_reset.py test_device_account_lifecycle.py
  test_change_password.py test_refresh_locking_contract.py` → **87 passed**.
- Full sweep, one process per suite, all 35 `test_*.py` files (log:
  `.tooling/option_d_sweep.log`) → **every file rc=0, all passed**
  (includes `test_change_password.py` 9 passed, `test_password_reset.py`
  27 passed, `test_refresh_locking_contract.py` 26 passed).

**Not verifiable here (recorded, not claimed):** live PostgreSQL lock
interleavings against a real deletion in flight; the Flutter/desktop settings
entry that would call this endpoint (open questions §2 (2)/(3)); a real
signed-in session end to end.
