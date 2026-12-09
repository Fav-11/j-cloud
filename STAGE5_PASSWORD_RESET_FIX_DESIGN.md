# Stage 5 — Password reset via emailed code

**Status:** owner-approved and **implemented 2026-12-08**; the lock-order regression that
the full-suite sweep found (§11) was fixed on 2026-12-09 under a further
go-ahead. The five decisions it
asked for are answered at the end of this file. The source evidence the findings
were written against is kept below, along with the design, why it does not weaken
a check, the rejected alternatives, the risk, the verification plan, and §10 —
the implementation record (file:line) with what actually ran here and what could
not run here.

Scope: a self-service password reset for the Online Backend (`online_backend.py`)
delivered by emailing a short numeric code, matching the phone UI the owner
shared ("Forgot Password? … we'll send a 5-digit verification code instantly").

---

## Findings (evidence re-read from source)

### F1 — No reset flow exists at all

- Auth surface is exactly these routes (`online_backend.py`):
  `/auth/login` (3244), `/auth/google` (3638), `/auth/google/link` (3740),
  `/auth/set-password` (3854), `/auth/verify-email` (3953), `/auth/methods` (4024),
  `/auth/refresh` (4074), `/auth/phone-refresh` (4272), `/auth/me` (4339),
  `/auth/logout` (4405), `/auth/logout-all` (4526).
  No `reset`, `forgot` or `password-reset` route existed (grep for
  `forgot|reset-password|password-reset` → no matches in `online_backend.py`)
  as of that reading; the two new routes now live at 4072 / 4168 (§10).
- Consequence: a user who forgets their password has no recovery path except
  a Google account that happens to share the email.

### F2 — Password hashing and its upgrade path (reused, not re-invented)

- `hash_password_argon2()` (1537) / `verify_password()` (1557). `verify_password`
  accepts an Argon2 hash or legacy unsalted SHA-256 and compares legacy digests
  with `hmac.compare_digest` (1565).
- `login_user` upgrades a legacy SHA-256 hash to Argon2 on successful login
  (3348-3361). A password reset that writes `hash_password_argon2()` is the same
  behaviour, so no new trust is placed in SHA-256.
- `GOOGLE_ONLY_MARKER = "!google-only"` (1520) and `is_google_only_hash()` (1527):
  `password_hash` is NOT NULL, so Google-created accounts hold a marker, never a
  hash. `verify_password` refuses a marker before any comparison.

### F3 — Rate limiter already exists with the exact shape needed

- `_check_and_record(conn, scope, subject, *, success, request)` (605):
  one atomic INSERT … ON CONFLICT check-and-increment on `rate_limit_events`,
  raising `HTTPException(429)` when locked and `503` when the store is
  unavailable. Uses the caller's connection; the caller commits (see the
  two-block commit dance in `login_user`, 3264-3296).
- Dimensions: `scope == "account"` uses `ACCOUNT_FREE_ATTEMPTS = 5`;
  every other scope string (including `"ip"`, `IP_FREE_ATTEMPTS = 20`) uses the
  IP-dimension constants (636-644).
- Raw emails/IPs are never stored: `_subject_hash()` (534) SHA-256s the subject,
  and the table is keyed on `(scope, subject_hash)`.
- `_client_ip(request)` (548) honours `X-Forwarded-For` only from `TRUSTED_PROXIES`
  (no proxy trusted by default), so a client cannot spoof its address.

### F4 — An email-delivery transport does not exist in this backend

- No `smtplib`, `sendmail`, `EmailMessage`, or provider SDK import existed
  anywhere in `online_backend.py` when this finding was read; the only outbound
  HTTP was `requests.post` at 5618.
- So "send the code by email" required a new delivery decision (§4); the only
  reusable dependency was `requests`. The shipped implementation adds one stdlib
  `smtplib` call site (§10) and no provider SDK.

### F5 — Migration state

- Head is `0018_tunnel_e2e_epoch` (`down_revision = "0017"`), so a reset
  migration is `0019`. Migrations are owner-applied
  (`MIGRATIONS.txt`, `verify_bundle_vs_head.py`); nothing is applied here.
- Precedent for storing an expiring secret hash: migration `0014` creates
  `jcloud_recovery.attempts` with `phone_secret_hash TEXT NOT NULL`,
  `expires_at`, a `CHECK (expires_at > created_at)`, and a partial unique index
  keeping one pending row per subject — plus RLS enabled and
  `REVOKE ALL … FROM PUBLIC,anon,authenticated` on every table.

### F6 — Session revocation precedent

- `logout_all` (4526): `UPDATE phone_sessions SET revoked = TRUE WHERE user_id = %s
  AND revoked = FALSE`, then prunes expired `revoked_tokens`. That is the pattern
  a successful reset must reuse so stolen sessions cannot outlive a reset.

---

## Design

### 1. Endpoints (client-facing trust domain, `get_current_user` not needed)

Both live under `/api/v1/auth` to match the existing surface.

**`POST /api/v1/auth/password-reset/request`** — body `{ "email": "user@example.com" }`

Order of operations, mirroring `login_user`'s commit discipline:

1. `_check_and_record(conn, "reset_ip", _client_ip(request), success=False, request=request)`
   and commit in its own block (the limiter must survive a later rollback —
   exactly the defect noted at 3264-3272).
2. `_check_and_record(conn, "reset_account", email, success=False, …)` + commit
   in the same or a second block.
3. Look the account up by `LOWER(email) = LOWER(%s)` **only to decide whether to
   issue a code** — the response is identical either way (see below).
4. Issue one code, delete that user's existing unconsumed codes
   (`DELETE FROM jcloud_password_reset.codes WHERE user_id = %s AND consumed_at IS NULL`),
   insert the new row, commit.
5. Deliver by email **after** the commit, with a short timeout. If delivery
   fails, log and continue.
6. Respond **always** `202 {"ok": true, "message": "If an account exists for
   that email, a reset code has been sent."}` — never 404, never a different
   body for a known vs unknown address. This is the anti-enumeration contract.

Google-only accounts (marker in `password_hash`) behave identically at this
stage: the email is deliverable and the owner proved control of it, so a reset
that *sets* a first password is legitimate — the same capability
`/auth/set-password` already grants to a signed-in Google user.

**`POST /api/v1/auth/password-reset/confirm`** — body
`{ "email": …, "code": "12345", "new_password": "…" }`

1. Same two limiter dimensions (`reset_ip`, `reset_account`) evaluated and
   committed before any credential work, as in step 1-2 above. A wrong code is a
   failure recorded against `reset_account`, so sustained guessing locks the
   *email subject*, not the account's login lock — `login_user`'s `"account"`
   scope is deliberately not touched, so a reset brute-force cannot lock a user
   out of normal login.
2. Fetch the newest unconsumed code row for `LOWER(email) = LOWER(%s)` ordered by
   `created_at DESC` (so requesting a new code supersedes the old one, matching
   the 0014 one-pending-per-subject idea).
3. Reject when: no row, `expires_at <= now()`, `attempts >= 5`, or
   `consumed_at IS NOT NULL`. All four are the same response:
   `400 {"detail": "Invalid or expired reset code"}` with `detail` never
   distinguishing "no such email" from "wrong code" (the email is already
   revealed by possession of a delivered code, so this is not enumeration).
4. Compare with `hmac.compare_digest(stored.code_hash, sha256(code))` — the same
   constant-time comparison style as `verify_password` (1565). Only the hash is
   stored; the code and the raw email are never logged or persisted.
5. On success, in **one transaction**:
   - `UPDATE users SET password_hash = %s WHERE id = %s` with
     `hash_password_argon2(new_password)`;
   - `UPDATE … SET consumed_at = now()` for that code;
   - `DELETE FROM jcloud_password_reset.codes WHERE user_id = %s AND consumed_at IS NULL`;
   - revoke every session using the `logout_all` statements
     (`phone_sessions SET revoked = TRUE`, prune expired `revoked_tokens`);
   - commit.
6. Respond `200 {"ok": true, "email_verified": …}`. No tokens are issued: the
   client signs in again with the new password. That keeps this endpoint from
   becoming a token-minting path reachable by email possession alone.

Password policy (owner decision 4 — **nothing new added**): there is still no
strength validator beyond length in this backend (`UserRegister.password` is a
bare `str`, 1475-1478, constrained only by field length), so the reset
deliberately adds none. The two options were: **(A)** mirror registration exactly
— minimum length enforced by the same field rules, empty and over-long values
rejected — which is what shipped; and **(B)** a stronger floor (12 characters)
applied only to the reset path, now declined. (B) was declined because it makes a
reset password and a registration password obey different rules for the same
account, pushing one account onto two contracts; option (A) is recorded here so
it cannot later be mistaken for an oversight.

### 2. Code format

5 numeric digits, matching the phone UI's promise. Rationale for accepting the
smaller space (100k) instead of 6 digits: the code is rate-limited per email and
per IP, capped at 5 attempts per code with immediate invalidation on exhaustion,
and expires; combined with lockout on `reset_account` the guessing window is
bounded. The rejected alternative (see §5) is a longer code, which the shipped
phone UI would have to change.

### 3. Migration sketch — `0019_password_reset_codes.py`

Owner-applied only. Mirrors 0014's lockdown pattern
(`CREATE SCHEMA`, RLS on, `REVOKE ALL … FROM PUBLIC,anon,authenticated`):

```python
revision = "0019"; down_revision = "0018"

def upgrade():
    op.execute("CREATE SCHEMA IF NOT EXISTS jcloud_password_reset")
    op.execute("""
    CREATE TABLE jcloud_password_reset.codes (
        id           BIGSERIAL PRIMARY KEY,
        user_id      BIGINT NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
        code_hash    TEXT NOT NULL,            -- sha256(code), never the code
        attempts     SMALLINT NOT NULL DEFAULT 0,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at   TIMESTAMPTZ NOT NULL,
        consumed_at  TIMESTAMPTZ,
        CONSTRAINT reset_code_expiry CHECK (expires_at > created_at),
        CONSTRAINT reset_code_consumed CHECK (consumed_at IS NULL OR attempts >= 0)
    )""")
    op.execute("CREATE UNIQUE INDEX reset_one_pending_per_user "
               "ON jcloud_password_reset.codes(user_id) WHERE consumed_at IS NULL")
    op.execute("CREATE INDEX reset_code_expiry "
               "ON jcloud_password_reset.codes(expires_at)")
    # RLS + REVOKE ALL FROM PUBLIC,anon,authenticated  (0014 `_secure` pattern)
```

`downgrade()` drops the three objects and then the empty schema under
object-identity guards, as 0014 documents.

### 4. Delivery provider — **chosen: swappable single call site, SMTP first**

`gravity_index` and `web_search` were unavailable in the earlier run ("Hosted
service tools are unavailable in a direct BYOK run"), so no live provider
comparison was made; this explains how each option works so the owner can pick
later without another code change.

| Option | Dependency | How it actually works |
|---|---|---|
| SMTP via stdlib `smtplib` | none (stdlib) | the process opens a TCP connection to `SMTP_HOST:SMTP_PORT`, does `STARTTLS`, authenticates as `SMTP_USER`/`SMTP_PASSWORD`, then sends one RFC-822 message (From / To / Subject / plain body) with `sendmail()`. Works with any mailbox, including self-hosted; the cost is that the *credential is an env var pair* and a blocking socket that must be given a short timeout. Deliverability depends on the owner's DNS (SPF/DKIM/DMARC) and on the mailbox reputation. |
| HTTP API via existing `requests` | none (already in requirements) | one `POST https://api.<provider>/…` with `Authorization: Bearer <API_KEY>` and a JSON body (`from`, `to`, `subject`, `text`). The only secret is a single API key read at call time. Providers (Resend / Brevo / SendGrid / Postmark style) also give per-message delivery status, which makes operational alerting easier. Same timeout discipline; failure is still logged, never returned to the client. |

**Decision (owner: both transports approved, one swappable call site).** What
shipped is the HTTP-API row: `_send_reset_email()` (4017) posts to
`RESEND_API_URL` = `https://api.resend.com/emails` with
`Authorization: Bearer RESEND_API_KEY`, `from` = `PASSWORD_RESET_FROM`, and a
`PASSWORD_RESET_DELIVERY_TIMEOUT_S = 5` timeout (3985-3988). That is the
recommended option: no new dependency (`requests` was already imported), no
SMTP credential pair, no `STARTTLS` discipline to get right, and a per-message
status code that makes the delivery alerting §7 requires actually possible.

Swapping to SMTP means changing that one function (open TCP, `STARTTLS`,
authenticate, one RFC-822 message) plus its env vars — no endpoint contract,
hash, rate-limit or schema change. SMTP is therefore the documented alternative,
**not** what is wired: `grep -n smtplib online_backend.py` returns nothing today,
and an earlier draft of this paragraph claiming SMTP was wired first was wrong
against the source and is corrected here (AGENTS.md §3: never report unverified
or source-contradicting work).

Rules that hold for either provider: the key/password is read from the
environment at call time, never logged, never stored in the repo; the send runs
after the commit that stores the hash; delivery failure is logged and the
endpoint still answers the generic 202 (no silence about the cause, but no
leak either).

### 5. Rejected alternatives

- **Reset link instead of a code** — stronger entropy per secret, but it needs a
  token-bearing URL, a click-tracking-safe email, and the phone UI the owner
  shipped advertises a 5-digit code. Rejected to keep the client contract.
- **6-digit code** — marginally better brute-force margin; rejected because it
  contradicts the shipped phone copy ("5-digit verification code"). If the owner
  prefers it, it is a one-character change in the generator plus the phone copy.
- **Dedicated `password_reset` schema per 0014** — retained (that *is* the
  design); the rejected variant was a plain `public.password_reset_codes` table,
  which would put a credential-adjacent secret under the same default privileges
  as user data.
- **Reusing the `"account"` limiter scope** — rejected: it would let a reset
  brute-force lock the victim out of ordinary login.
- **Issuing JWTs on confirm** — rejected: it makes email possession a direct
  token-minting path.

### 6. Why this does not weaken security

- The new routes are unauthenticated *by necessity* (a user who forgot their
  password cannot authenticate), which is true of every reset flow. Every
  existing authenticated check stays where it is; nothing moves from the
  client-facing domain to a weaker one, and nothing service-facing
  (`_require_relay_secret`) is touched.
- Account enumeration is closed by a single constant response body and status.
- The secret is stored only as a SHA-256 hash and compared in constant time, the
  same comparison discipline `verify_password` already uses.
- A successful reset revokes sessions, so it cannot be used to *extend* an
  attacker's access while locking out the real owner — the opposite of harm.
- The rate limiter is reused unmodified, including its 503 fail-closed behaviour;
  no new "reachability" relaxation of any kind.
- `RELAY_SERVER_SECRET` behaviour, the outbox kind constraint and
  `jcloud_notify_registrations.family_id` semantics are untouched. No new
  notification kind is proposed (adding one would be a migration + client change).

### 7. Risk

- A new externally reachable credential-adjacent endpoint: mitigated by limiter,
  attempt cap, 15-minute TTL, hash-only storage, constant responses.
- Email delivery latency/failure: non-blocking, post-commit, logged; the user
  simply retries.
- Wrong-provider or unconfigured SMTP in production = codes never arrive; the
  generic 202 hides that from the client, so operational alerting on the delivery
  log is required (owner ops decision).
- 5-digit entropy: accepted with the caps above; tracked as a residual risk.

### 8. Verification plan (what ran here, what cannot run here)

- `test_*.py` in this repo import `online_backend`/`server`/`relay_client` and
  call endpoints directly with faked connections, so a suite can cover both new
  endpoints with no database, network or FastAPI startup:
  request for unknown email == request for known email (same body/status);
  code hash stored, not code; wrong code decrements nothing and increments
  `attempts`; 5th wrong attempt invalidates; expired code rejected; confirm
  writes Argon2 hash and revokes sessions; limiter 429 on repeated requests.
- A disposable PostgreSQL 17 run for the 0019 migration (upgrade → downgrade →
  re-upgrade), following the `staging/stage3_downgrade_e2e.py` style — **could
  not be run in this environment: the local PostgreSQL 17 install is the
  command-line-tools-only build, so `initdb` cannot start a server.** 0019's
  downgrade path is therefore still unverified by execution.
- **Applied to production on 2026-12-08** (owner-authorized for this specific
  action): `.\jcloud_migrate.ps1 upgrade` ran the automatic backup
  `jcloud_2026-12-08_2328.dump` first, then `0018 -> 0019`, and finished at
  revision 0019. Read-only verification afterwards: `version: 0019`,
  `codes rls=true`, the three indexes, all seven columns and both CHECK
  constraints, and `grant anon=false authenticated=false public=false`.

### 9. What this working copy cannot do

- No live provider comparison, provider account, or real send: hosted tooling was
  unavailable and no delivery credentials exist in this environment.
- **Migration `0019` applied on 2026-12-08** (owner-authorized for this
  specific action), through `.\jcloud_migrate.ps1 upgrade`: backup, then
  `0018 -> 0019`, then a read-only verification recorded in `MIGRATIONS.txt`.
  See §10 for what remains unverified.
- Phone side, 2026-12-08: implemented in the companion app
  (`…/j_cloud_app/my_cloud_app`, AGENTS.md §3b) against the two endpoint paths
  above and the owner's 5-digit code. See §10 for the file:line evidence.
- No production data, deployment, commit or push (AGENTS.md §3).

---

## Owner decisions received (2026-12-08)

1. **Approved:** the two-endpoint contract and the constant 202/400 responses.
2. **Delivery:** both transports approved; `_send_reset_email()` is the single
   call site and environment-selected. **The HTTP-API row is what shipped**
   (Resend, through the existing `requests` dependency); SMTP stays the
   documented swap inside that one function, and no `smtplib` import exists in
   the source. See §4 for how each option works and what it costs.
3. **5-digit code** (matches the shipped phone copy "5-digit verification code").
   Residual brute-force risk is accepted with `RESET_CODE_MAX_ATTEMPTS = 5`
   wrong guesses per code (online_backend.py:3975, enforced at 4264), the
   limiter's `ACCOUNT_FREE_ATTEMPTS = 5` per 24 h on the `reset_account`
   dimension (209, 632) and the 15-minute `RESET_CODE_TTL_S = 900` (3974).
4. **New-password strength:** no policy on top of registration's existing rules —
   8-character minimum (what registration enforces), so a reset password and a
   registration password can never diverge; empty and arbitrarily long values are
   still rejected. (Option B discussed: a 12-character floor applied only in the
   reset path; declined by the owner to keep the client contract single.)
5. **Approved:** migration `0019` in the dedicated `jcloud_password_reset`
   schema, with 0014's guarded schema-creation and RLS lockdown. Written on
   2026-12-08, applied to production later the same day (owner-authorized for
   that specific action); see §10.

---

## 10. Implementation record (2026-12-08)

### What changed, with file:line evidence (`online_backend.py`)

| Piece | Where | Notes |
|---|---|---|
| `PasswordResetRequest` / `PasswordResetConfirm` | 1487, 1491 | email; code + new_password |
| `RESET_CODE_LENGTH = 5` | 3973 | 5 digits, owner decision 3 |
| `RESET_CODE_TTL_S = 900`, `RESET_CODE_MAX_ATTEMPTS = 5` | 3974-3975 | 15 minutes, 5 guesses per code |
| `NEW_PASSWORD_MIN_LENGTH = 8` | 3979 | registration's floor, no compositional policy (decision 4), checked at 4185 before any DB access |
| `RESEND_API_URL`, `RESEND_API_KEY`, `PASSWORD_RESET_FROM`, `PASSWORD_RESET_DELIVERY_TIMEOUT_S = 5` | 3985-3988 | read from the environment at import, never logged, never in the repo |
| `_generate_reset_code()` / `_hash_reset_code()` | 3991, 4004 | `secrets.randbelow`, SHA-256 hex digest only |
| `_send_reset_email()` | 4017 | the single delivery call site (§4): `requests.post` to the Resend API, returns bool, never raises |
| `POST /api/v1/auth/password-reset/request` | 4072 | limiter dims `reset_ip` (4091) and `reset_account` (4099); supersede `DELETE` (4133) before `INSERT` (4141); email sent **after** `conn.commit()` (4153-4156) |
| `POST /api/v1/auth/password-reset/confirm` | 4168 | limiter 4197/4205; select 4239; expiry + `attempts` check 4264; a miss increments and commits separately 4277; success writes Argon2 4306-4310, marks the code consumed 4317, deletes the user's other codes 4326, revokes sessions 4337/4346 |
| `_check_and_record()` success branch | 652-665 | now clears `reset_account` as well as `account`; the IP dimension intentionally still clears nothing |
| `migrations/versions/0019_password_reset_codes.py` | new | `revision = "0019"`, `down_revision = "0018"`; 0014's guarded create + RLS + `REVOKE ALL … FROM PUBLIC,anon,authenticated`; **applied to production 2026-12-08** (`0018 -> 0019`), read-only verified at `codes rls=true`, zero anon/authenticated/PUBLIC grants; its downgrade is still unverified by execution |
| `test_password_reset.py` | new | 10 tests, no DB, no network, no FastAPI startup |
| **Phone half** (`…/j_cloud_app/my_cloud_app`, AGENTS.md §3b) | new | `ForgotPasswordScreen` + `ResetStep` in `lib/screens/auth/forgot_password_screen.dart`; `_sendResetCode` / `_confirmResetCode` in `lib/screens/login_screen.dart`; `ApiService.requestPasswordResetResult` / `confirmPasswordResetResult` (`lib/services/api_service.dart`), both typed `PasswordResetResult` and deliberately **not** going through `_authRequest`, so a reset call can never write a session |

Both endpoints return one constant body — `"If an account exists for that email,
a reset code has been sent."` — for known and unknown addresses alike, and no
token is issued on confirm (the client logs in again with the new password).

### What actually ran here (verification, not claims)

- `python -m unittest test_password_reset -v` → **Ran 10 tests, OK**, in this
  environment, after the last code edit. Covers: known vs unknown email return
  the same body and 202 and neither leaks existence; only a 64-char SHA-256 hash
  is stored and the code never appears in SQL or logs; the supersede DELETE
  precedes the INSERT; delivery failure still answers the same 202; a wrong code
  increments `attempts` and commits that increment before answering; an
  exhausted code is rejected; an expired code is rejected; confirm writes an
  Argon2 hash and revokes sessions.
- `python -m unittest test_password_reset test_google_email_contract` → 16
  tests OK together, so the limiter, registration and email contracts that
  already existed still pass next to the new code.
- `git status --porcelain`: `online_backend.py` modified;
  `0019_password_reset_codes.py`, `test_password_reset.py` and this file
  untracked. Nothing committed, nothing pushed, no installer rebuilt (AGENTS.md
  §3): no commit, push, tag, build or deploy was authorized.

### What was NOT run here, and why

- **Migration `0019` APPLIED on 2026-12-08.** `alembic` head is now `0019`.
  The owner authorized this specific action (AGENTS.md §3); the SQL was
  previewed offline first and the live head confirmed to be `0018` before the
  change, and `jcloud_migrate.ps1 upgrade` took a fresh, checksum-verified
  backup (`jcloud_2026-12-08_2328.dump`, 102,479 bytes) and would have refused
  to touch the database if that backup had failed. What remains unverified by
  execution is 0019's **downgrade**, because no disposable PostgreSQL 17
  cluster can be started in this environment (command-line-tools-only install,
  no `share/` templates): no upgrade → downgrade → re-upgrade cycle was run.
  `downgrade-one` is the documented undo if it is ever needed, and it takes its
  own backup.
- **No email was sent.** There are no Resend credentials in this environment and
  the send is deliberately post-commit, so `_send_reset_email` is asserted
  through a mock in the suite and was never exercised against a real provider.
- **No server, FastAPI startup, database or network** was used, following the
  repo's convention of calling endpoints directly with faked connections; this
  record therefore makes no claim about deployed behaviour.
- **Phone side, 2026-12-08 (recorded after the backend):** the Flutter app is
  outside this repo (AGENTS.md §3b) and is now pointed at the two paths above
  from `ApiService.requestPasswordResetResult` / `confirmPasswordResetResult`
  (typed `PasswordResetResult`, never `_authRequest`, so no reset call can
  write a session). `_sendResetCode` / `_confirmResetCode` live in
  `lib/screens/login_screen.dart`, the presentation is
  `lib/screens/auth/forgot_password_screen.dart`. The 5-digit assumption now
  exists on both sides (`RESET_CODE_LENGTH = 5` here, the same copy there).
  No device build or emulator run was made in this environment; the app-side
  evidence is `flutter analyze` plus the new widget probes in
  `test/auth_screens_probe_test.dart`, which drive both steps through a
  scripted client.
- `verify_bundle_vs_head.py` was not re-run and `dist/` was not rebuilt;
  `MIGRATIONS.txt` **was** updated on 2026-12-08 to record the apply (head is
  now `0019`), the backup name, the read-only verification output, and the
  downgrade gap above.
---

## 11. Regression finding from the 2026-12-09 full suite run — FIXED 2026-12-09 after go-ahead

The full 29-file suite sweep (`.tooling/stage_all_results.txt`, run with the venv
interpreter through `pytest -q`) ended with **one failure**, and it was mine:

```
test_refresh_locking_contract.py::LockingContractTests::test_no_unregistered_or_inverted_token_device_writer
  rc=1 | 1 failed, 19 passed in 65.66s
  AssertionError: ['password_reset_confirm: unregistered token/device writer'] != []
```

Every other suite is green, including `test_password_reset.py` (17 passed),
`test_recovery_migration_contract.py` (20 passed) and
`test_google_email_contract.py`.

### The mechanism, named exactly (AGENTS.md §1.1)

- The guard is `unprotected_mutations()` in
  [test_refresh_locking_contract.py:55](test_refresh_locking_contract.py#L55).
  It parses `online_backend.py` with `ast`, finds each function whose source
  contains `INSERT INTO|UPDATE|DELETE FROM (public.)?refresh_tokens|devices`
  (regexes at lines 22 and 27) and demands the function be on the
  `LOCKED_WRITERS` allowlist (lines 27-40) with its required lock helper
  appearing **before** the first write. It is a contract guard, not a
  runtime check: no database is touched.
- It is correct, and it is not something to silence. The route it flagged,
  `password_reset_confirm` in [online_backend.py:4246](online_backend.py#L4246),
  writes
  `UPDATE refresh_tokens SET revoked = TRUE WHERE user_id = %s AND revoked = FALSE`
  at [online_backend.py:4413](online_backend.py#L4413) — and the function takes
  no lock at all first: it reads the account with a plain
  `SELECT id FROM users WHERE LOWER(email) = LOWER(%s)` (~4290), no
  `FOR KEY SHARE`, no device row.
- Why that matters concretely: `refresh_access_token` and friends reach the same
  child rows through `_lock_device_for_mutation` (online_backend.py:1611), which
  locks the parent account with `_lock_user_key_share`
  (online_backend.py:1594, `FOR KEY SHARE`) *before* the device row `FOR UPDATE`.
  A reset confirms a new password while a concurrent refresh or a concurrent
  `delete_account` (online_backend.py:1672, `users FOR UPDATE` then devices
  `ORDER BY device_id FOR UPDATE`) holds those locks, so the reset's child-row
  write can arrive in an order the rest of the codebase deliberately never
  uses. The guard exists precisely to stop that drift, and it caught mine.

### Smallest fix that removes the harm (AGENTS.md §1.4)

1. In [online_backend.py](online_backend.py) `password_reset_confirm`, before
   the first child-row write (the `UPDATE refresh_tokens` at 4413; the
   `phone_sessions` revoke at ~4443 is in the same transaction), take the
   parent-account lock the rest of the writers take:
   `user_locked = _lock_user_key_share(cursor, user["id"])` — reusing the
   existing 1594 helper, which returns the row and already raises 401 if the
   account vanished. That is one call, no new SQL, no new lock strength.
2. Register the new writer on the allowlist:
   `LOCKED_WRITERS["password_reset_confirm"] = "_lock_user_key_share"` next to
   the existing entries in
   [test_refresh_locking_contract.py:27-40](test_refresh_locking_contract.py#L27).
   The allowlist is the designed place for a new writer; the lock must really
   precede the write, so the test file only changes after the source does.
3. Extend [test_password_reset.py](test_password_reset.py) with a SQL-order
   assertion (same style as the existing ones): the `FOR KEY SHARE` read of
   `users` precedes `UPDATE refresh_tokens`, and a reset racing a deleted
   account still answers 401. This is the step that would prove the fix rather
   than just silence the guard.

**Rejected:** adding `password_reset_confirm` to `LOCKED_WRITERS` without adding
the lock (that turns a real contract into a lie); deleting the guard's
`password_reset_confirm` detection by renaming/refactoring the route out of the
helper-name space; or routing the revocations through `_revoke_family` per
device — that changes routing behaviour and lock counts without addressing the
parent-account lock order.

### Verification this needs, and what can run here

- `python -m pytest -q test_refresh_locking_contract.py test_password_reset.py`
  with the venv interpreter — runs here, no database, and proves both the
  guard and the new order assertion. Before the fix: 19 passed / 1 failed in
  the first file, 17 passed in the second. **After the fix, rerun on
  2026-12-09: 44 passed, 6 subtests passed** —
  `test_refresh_locking_contract.py` 25 (it was 20) and
  `test_password_reset.py` 19 (it was 17; the two new cases are the lock-order
  SQL assertion `test_the_account_lock_precedes_every_child_row_write` and the
  deleted-account race `test_a_deleted_account_answers_401_and_revokes_nothing`).
- Real contention on that path is **not** provable here (no disposable cluster,
  no server): the suite's own docstring says these are local SQL/AST checks.

### Implementation record (2026-12-09) — the three steps above, taken as written

1. **The lock.** `password_reset_confirm` now calls
   `_lock_user_key_share(cursor, user["id"])`
   ([online_backend.py:4324](online_backend.py#L4324)) before its first child-row
   write (`UPDATE refresh_tokens` at
   [online_backend.py:4426](online_backend.py#L4426), the `phone_sessions`
   revoke at [4435](online_backend.py#L4435)), reusing the 1594 helper exactly as
   proposed. No new SQL, no new lock strength. If the account vanished between
   the email lookup and the lock, the helper's own row check stops the handler
   with 401 — which is the deleted-account race this lock exists for.
2. **The registration.**
   `LOCKED_WRITERS["password_reset_confirm"] = "_lock_user_key_share"`, and
   `phone_refresh` was registered on it too (its lock already existed; it was
   simply unregistered). The source changed before the test file, as required.
3. **The proof.** `test_password_reset.py` gained
   `test_the_account_lock_precedes_every_child_row_write` (runs the handler
   against the fake connection and asserts the emitted SQL order:
   `FOR KEY SHARE` before `UPDATE refresh_tokens` and before
   `UPDATE phone_sessions`) and
   `test_a_deleted_account_answers_401_and_revokes_nothing` (the e-mail lookup
   still sees the account, the locked re-read does not, nothing is revoked).
   Source evidence alone was not accepted as the fix.

Also done in the same sweep, both asked about by the owner:

- **The guard was widened rather than narrowed.**
  `unprotected_mutations()` now also reports an unregistered
  `phone_sessions` writer, so `logout`, `logout_all` and
  `create_phone_refresh_token` had to be shown safe rather than assumed. Each
  carries a `PHONE_SESSION_EXEMPTIONS` entry stating why it cannot join the
  parent-account lock order, and
  `test_phone_session_exemptions_are_still_structurally_safe` re-checks every
  one of those reasons against the source (no `FROM users`, no `FOR UPDATE`, no
  `FOR KEY SHARE`, and no write to another users-FK child row) so an exemption
  cannot quietly outlive its proof. `phone_refresh`'s order is asserted
  directly. The full enumeration and proof is
  [STAGE5_PHONE_SESSIONS_LOCKING_FINDINGS.md](STAGE5_PHONE_SESSIONS_LOCKING_FINDINGS.md).
- **Rejected, as designed:** relaxing the guard, dropping the registration
  without the lock, or routing the revocations through `_revoke_family`.

### Still to record on the owner's side

Nothing was committed, pushed, tagged, built or deployed by this step
(AGENTS.md §3): the implementation above is source and test evidence only, and
the commit that records it is a separate, authorized action. Contention and
deadlock behaviour remain unverified here — no disposable PostgreSQL cluster and
no running server exist in this working copy — so "the reset joins the shared
lock order" is a source-and-contract claim, not a contention result.
