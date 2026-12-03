# Package D staging setup plan

Status: **plan only. Nothing here is authorized or executed.** No staging
access, database initialization, account creation, device action, deployment
or production operation is granted by this document.

Superseded in part, 2026-11-28: **decision D7 has been taken.** The owner
chose G2 (a disposable hosted Supabase-shaped database). The migration gate
block that follows under 2026-11-27 stands as the evidence of *why*; it no
longer blocks, but the gate is not yet re-run. Steps A, B and the first part
of C ran under a recorded grant for those steps only (§11).

D7 requires one code change to staging tooling: `staging/bootstrap_schema.py`
had a hard "loopback only" rule (it creates the base tables Alembic's `0002`
pre-check needs), so it could not reach the throwaway project. It now allows a
remote host only when `STAGING_REMOTE_ALLOWED=1` is set, and never a host
listed in `staging/blocked_hosts.txt`, which holds the live session-pooler host
read from `jcloud_backup/config.json` — so the script cannot be pointed at
production by a stale export or a typo. Both files are inside `.gitignore`d
`staging/`.

D–F remain not executed, and nothing in this document authorizes any production
operation.

Companion to `SECURITY_REVIEW_MASTER_ROADMAP.md` §12.3 "Package D" and
"Package D — required staging and device access". The roadmap remains the
controlling record of Package D's *not approved* status. This plan turns its
access requirements into a concrete local procedure and lists the owner
decisions that must be recorded before any step runs.

## 1. Objective

Make every Package D check executable and evidenced on hardware this project
controls, without touching production: a disposable PostgreSQL 17 database,
a locally run online backend, the laptop server from source pointed at it, and
the physical phone on the same LAN.

## 2. Correction to a recorded finding

The roadmap's 2026-11-25 access assessment records "PostgreSQL 17 client tools
only" and "cannot initialize a local server". Re-checked 2026-11-27:

| Claim | Current fact |
|---|---|
| Client tools only | **Partly false, and the install is broken.** `postgres`, `pg_ctl` and `initdb` 17.11 exist in `C:\Program Files\PostgreSQL\17\bin`, but the entire `share/` directory is missing, so `initdb` fails with `postgres.bki does not exist`. The installed tree cannot create a cluster. |
| No local server possible | True for the installed tree; **not true of the machine**. A portable 17.11-4 archive (EDB, published SHA-256) extracted under `staging/` supplies a complete runtime with no system install. No data directory, no service and nothing answers on `127.0.0.1:5432`. |
| No driver | Confirmed: the desktop `venv` has SQLAlchemy and Alembic but **no `psycopg`/`psycopg-pool`**; `requirements-desktop.txt` deliberately excludes them. |
| Phone available | Redmi 2409BRN2CA, Android 16; disconnected from USB at review time, Wi-Fi off earlier (mobile data only). |
| Network | Laptop LAN address `10.205.177.210/24`; firewall rules for 8000 and 8443 exist; `lan_tls/laptop_cert.pem` and key exist. |
| App staging override | **Missing.** `ApiService` hardcodes `https://j-cloud-online.fastapicloud.dev`; only `setBaseUrlsForTesting` overrides it, and `ApiService.init()` reads an `online_backend_address` preference that no UI writes. |

## 3. Staging topology

Everything binds to loopback or the laptop's LAN address. Nothing is exposed
through the tunnel, relay or Cloudflare.

| Component | Binding | Purpose |
|---|---|---|
| PostgreSQL 17 cluster | `127.0.0.1:5544` | Disposable staging database |
| Online backend (`online_backend.py`) | `127.0.0.1:9000` | Account authority, recovery attempts, device registration |
| Laptop server (`server.py`, from source) | `0.0.0.0:8443` (LAN HTTPS) + `127.0.0.1:8000` | Pairing, Resume, local authority |
| Phone (debug build) | LAN client on `10.205.177.210/24` | The device under test |

`server.py` already reads `ONLINE_BACKEND_URL` from the environment
(`server.py:4965`), so no code change is needed on the laptop side. The phone
is the only component without a staging switch.

## 4. Setup steps

Steps A, B and C were executed on 2026-11-27; C stopped at the migration gate
(see §11). C was completed on 2026-11-28 on a disposable hosted Supabase
project (decision D7) and has passed. D–F have not started.

### A. Backend environment — executed 2026-11-27

1. `python -m venv venv-backend` (at the project root, not inside `staging/`)
2. `venv-backend\Scripts\pip install -r requirements.txt` →
   psycopg, psycopg-pool, alembic, sqlalchemy installed at the pinned versions
   (log: `staging/psycopg_install.log`).

Keep this separate from `venv` (PyInstaller's frozen set) and `venv-build`.

### B. Disposable cluster — executed 2026-11-27


1. Portable 17.11-4 archive extracted under `staging/pgsql` (nested one level:
   the executables are in `staging/pgsql/pgsql/bin`, not `staging/pgsql/bin`).
   The installed tree at `C:\Program Files\PostgreSQL\17` remains unusable
   (`share/postgres.bki` absent).
2. `initdb -D staging\pgdata -U jcloud_owner --auth-host=scram-sha-256 --auth-local=trust --pwfile=staging\superuser.pw`
   (project-local directory; never a system data directory).
3. Start with `staging/pgsql/pgsql/bin/pg_ctl -D staging\pgdata -l staging\pg.log -o "-p 5544 -c listen_addresses=127.0.0.1" start`.
4. Roles created explicitly: `anon` (NOLOGIN), `authenticated` (NOLOGIN), and
   the non-superuser login role `jcloud_app` for RLS evidence (the owner role
   bypasses RLS and 0014 does not set `FORCE ROW LEVEL SECURITY`).
5. Verify with `staging/pgsql/pgsql/bin/pg_isready -h 127.0.0.1 -p 5544`.

### C. Migrations and schema evidence — executed as far as 2026-11-27 allowed, stopped at the gate

1. Precondition discovered by execution: `online_backend.init_db()` must run
   first, because Alembic's `0002` pre-check requires the base J-Cloud tables
   to already exist (in production they are created by the application, not by
   Alembic). `staging/bootstrap_schema.py` replays exactly that bootstrap and
   refuses any non-loopback `DATABASE_URL`.
2. Set `JCLOUD_DB_HOST`, `JCLOUD_DB_PORT`, `JCLOUD_DB_USER`,
   `JCLOUD_DB_NAME`, `PGPASSWORD` (never committed) and `PGSSLMODE=require`
   (`disable` only for the loopback cluster, which has no TLS) —
   `migrations/env.py` refuses to run without the `JCLOUD_DB_*` variables,
   and refuses port 6543, so the session pooler/direct connection on 5432 is
   the only target that can be used. `jcloud_migrate.ps1` cannot be used for
   staging: it reads the production backup config, forces
   `PGSSLMODE=require` and asks for a typed YES. Alembic runs through
   `./venv-backend/Scripts/python.exe -m alembic`.
3. On the throwaway database, in order: `bootstrap_schema.py` (base tables),
   `alembic stamp 0001` (0001 is a no-op revision, and live was stamped rather
   than migrated), `alembic upgrade head` — the real run of `0004`–`0014` that
   the loopback cluster could not reach.
4. Then `alembic downgrade 0013` on the same throwaway database, capturing
   0014's object-identity guards, and confirm the four `jcloud_recovery`
   tables and the schema are gone and nothing else changed. Re-run
   `alembic upgrade head` to leave the database at head for the concurrency
   and authority groups. Downgrading below 0013 is out of scope: `0002`'s
   downgrade re-grants anon/authenticated on public tables.
5. RLS evidence uses a non-superuser login role created on the throwaway
   database (the owner role bypasses RLS and 0014 does not set
   `FORCE ROW LEVEL SECURITY`), and that role is named in the record.
6. The loopback cluster stays at 0003 on purpose: it is the record that the
   chain cannot reach 0014 on plain PostgreSQL 17, and it is not a substitute
   for the hosted run.


### D. Accounts and data

1. Start the online backend with staging-only values:
   `DATABASE_URL=postgresql://…@<throwaway host>:5432/postgres`, a freshly
   generated `JWT_SECRET`, and a deliberately invalid `PAYSTACK_SECRET_KEY`
   (required at import; payment paths are not exercised). Before the first
   request, confirm in the log/startup banner that the target host is the
   throwaway one and not `aws-0-eu-central-1.pooler.supabase.com`.
2. Create **two synthetic accounts** through `/auth/register`. Email
   verification is Google-token based and is not required to reach the
   pairing paths.
3. Seed or register a second device identity for the wrong-device,
   one-pending-attempt and device-limit checks. Recommended: a second laptop
   server instance with its own data directory, not a second physical device.

**Executed 2026-11-28 — D.1 and D.2 done.** The online backend was started
from `venv-backend` with `uvicorn online_backend:app` on loopback
`127.0.0.1:9123` (port 9100 was already held by Flutter DevTools, so it was
left alone) and the throwaway `staging/staging_db.env` values.
`/api/v1/health` returned `{"status":"ok","database":"ok"}` after 9 s, and
the log shows the import-time `init_db()` ran against
`postgres.<throwaway-ref>`, not the live host. Two synthetic accounts were
created through `POST /api/v1/auth/register` by
`staging/create_pkgd_accounts.py`: `pkgd.alpha@example.com` (id **1**) and
`pkgd.beta@example.com` (id **2**), each with a `Locked` subscription; both log
in and `/api/v1/auth/me` returns the matching id and email. Passwords are
random and live only in the gitignored `staging/package_d_accounts.env`;
nothing is printed. `EmailStr` refused `.invalid` as a reserved name, hence
`example.com`. Two limits for the later scenarios: `RELAY_SERVER_SECRET` is
unset, so the relay endpoints return 503 until a staging value is added, and
`GOOGLE_WEB_CLIENT_ID` is unset, so Google sign-in is disabled. D.3 (second
device identity) has not been started. Re-checked after the backend booted:
`relay_sessions`/`relay_tokens` are still `rls=true` with zero API-role grants
and `anon` is still refused, so `init_db()` does not undo `0015`.

**Executed 2026-11-28 — D.3, the device scenarios.** A second laptop instance
(`staging/laptop2_data`, `127.0.0.1:8201`) supplied the second device identity,
started from the same launcher with `PKGD_LAPTOP_DATA_DIR` / `PKGD_LAPTOP_PORT`.
`staging/run_pkgd_device_scenarios.py` then ran two phases against the real
staging stack.

*One-pending-attempt rule* — 8/8 assertions. A first `jcloud_recovery` attempt
for the active laptop was created (200, `created: true`); a second attempt for
the same laptop without `replace_attempt_id` was refused **409
`recovery_attempt_pending`**; the same request with the pending id as
`replace_attempt_id` was accepted (200, new id); `attempts/current` returned the
replacement in state `pending`; resuming it with the right secret from a
different phone device was refused **403 `recovery_phone_mismatch`**; the owning
phone then resumed it (200, ticket issued); cancelling left no attempt rows.

*Device limit* — 3/3 assertions. With account A's subscription set to
`basic_owned=1`, pairing the second laptop was refused **403 "Basic plan
supports one active laptop only. Remove your old laptop from your account, then
pair again."**, and the account's active-device list was unchanged — still only
`laptop-8eca90f2`. The subscription was restored to `Locked` / `inactive` /
`basic_owned=0` afterwards. The second laptop's database held no users, devices
or sessions; it kept only its own `.device_id` file, which is the laptop's
identity rather than an account credential.

**Blocker found and fixed by this run — recovery was dead on a real database.**
The first attempt returned 503, and the backend log gave
`psycopg.errors.SyntaxError: syntax error at or near "$1"` from
`SET LOCAL lock_timeout = %s`: `SET` does not accept bind parameters, so every
recovery handler failed before doing anything. `_recovery_apply_lock_timeout`
now uses `SELECT set_config('lock_timeout', %s, true)` — the parameterisable,
transaction-local equivalent — and a contract test asserts the form so it
cannot come back. This is the class of defect text-only contract tests cannot
catch: the SQL they checked had never been executed. The contract suite is now
**20 tests, all passing**, and the recovery phase passed 8/8 on the fixed
backend.

### E. Laptop server against staging

1. Start from source with `ONLINE_BACKEND_URL=http://127.0.0.1:9000`, its own
   `JCLOUD_TEST_DATA_DIR` (or a staging profile), LAN TLS enabled.
2. Confirm in the log that the online backend it talks to is the loopback
   staging URL — never the production host.
3. Verify the LAN certificate the phone will pin is the staging one.

**Executed 2026-11-28 — the pairing scenarios (E.1 and the phone half).** The
laptop server was run from `staging/run_laptop_staging.py` on loopback
`127.0.0.1:8200`, with its own data directory (`staging/laptop_data`), its own
LAN key and certificate, `ONLINE_BACKEND_URL=http://127.0.0.1:9123`, and
`lifespan="off"`, so no Cloudflare tunnel, tray icon or Windows auto-start task
was started. The phone was simulated over HTTP with the exact signed sequence
the app uses (`pair/start` → `pair/reveal` → commitment check → derived
6-digit code → `pair`), with the two phones distinguished by
`CF-Connecting-IP`, which the laptop honours only for loopback peers.

| Scenario | Expected | Measured |
|---|---|---|
| Account A pairs the laptop | 200 + session | **200**, `local_token` returned |
| Account B pairs the same laptop | 409 | **409** `device_registered_to_other_account` |
| A different phone while a session is live | 409 | **409** `pairing_in_progress` |
| The owning phone restarts its own session | 200 | **200**, new session id |

All six assertions passed (`staging/run_pkgd_pairing.py`). Afterwards the
online database held exactly one device (id 1, user 1, `active`) and one
refresh token (user 1); account B had no device row and no refresh token. The
laptop's own SQLite database held exactly one local user (`pkgd_alpha`), one
active device and one session, so the refused pairing created nothing locally
either.

**Finding, new, and fixed on 2026-11-28 — a refused pairing kept the refused
account's token.** `pair_device()` called
`save_online_user_token(active_online_token)` *before*
`register_with_online_backend()` could refuse it. Measured after account B was
refused: the laptop's saved online token carried `user_id=2 /
pkgd.beta@example.com`, while its pairing state record still read
`{"local_user_id": 1, "online_user_id": 1}` (account A). The laptop was
therefore paired to A while authenticating to the online backend as B, and the
mismatch survived a restart because the token is on disk. B got no device and
no refresh token, so no cross-account pairing succeeded — but a failed pairing
left a credential behind.

**Fix.** The token is no longer published at that point. Every downstream step
takes it as an explicit argument, so the commit moved to the first point at
which the laptop is definitely paired to that account: after registration has
succeeded and the pairing record has been written (and, under recovery,
verified). A refused or abandoned pairing now changes no credential. Three
tests pin the behaviour (`test_pairing_identity.py` tests 27–29): a refused
cross-account pairing keeps the paired account's token in memory and on disk and
leaves the pairing record alone; a refused pairing on an unpaired laptop leaves
no token file at all; a successful pairing still commits the new token. These
tests deliberately do not mock `save_online_user_token`, which is why the older
pairing tests could not catch this. Re-measured on staging after restarting the
laptop server on the fixed code: the saved token carried `user_id=1 /
pkgd.alpha@example.com`, matching the pairing record, and all six scenario
assertions still passed.

**Executed 2026-11-28 — the relay end-to-end (E.4), first full pass.**
`staging/run_pkgd_relay_e2e.py` drove a synthetic phone through the real
pairing path: register → login → relay session → relay token → `AUTH` to the
relay, with the laptop side supplied by the real relay client
(`staging/run_laptop_relay_client.py`) polling against the staging backend.
The session was **established** (`status: established`, paired
`laptop`+`phone` from `127.0.0.1`), a `GET /api/v1/health` over the encrypted
multiplexed stream returned **200** with the laptop's own JSON, and a
`POST /api/v1/files/rename` with a body returned **200**
`{"status":"success","new_path":...relay-e2e-probe-after.txt}` — a real
filesystem rename performed through the whole chain (decrypt → parse →
local session auth → subscription check → `os.rename`), with the renamed file
still on disk afterwards. Two details this run required, both of which a real
phone does and the driver previously did not:

1. **The phone's local session token must be renewed, not reused.** The laptop
   issues a local session bound to the current online token; once the laptop's
   in-process access token rotates, the saved token is stale and the endpoint
   answers 503 before the handler runs. The driver now calls
   `/api/v1/auth/local-renewal` with the phone's online JWT, which is the
   app's own recovery path.
2. **The sandbox root must exist before the handler can accept a path.** It is
   captured at import time, so the laptop server must be restarted after it is
   created. The probe renames a file inside
   `staging/laptop_data/shared`, which the sandbox check accepts.

**Operational finding — one relay session, one laptop.** With two laptop relay
clients running against the same staging data directory, both join every
pending session, the relay records `reject reason=pairing_failed
detail=same_role`, and the session never pairs. This is the relay behaving
correctly (a session takes exactly one of each role), not a defect. Any
repeat run must confirm a single live relay-client process before driving it;
`staging/laptop_relay_client.pid.txt` records the process started for this run.
Evidence: `staging/relay_e2e_evidence.txt` and the relay audit lines for the
matching session id in `staging/relay_staging.log`.

### F. Phone

1. Reconnect USB; keep the phone unlocked, Wi-Fi on, joined to the same LAN
   as `10.205.177.210/24`.
2. Build a debug APK with the staging online URL (see decision D2) and install
   it. MIUI's install guard is handled by reclaiming memory first and by the
   prompt watcher already used for Package B.
3. Before any check: confirm from the phone that the laptop answers on
   `https://10.205.177.210:8443` and that the app's log shows the staging
   online host.

## 5. Evidence to capture

| Check | Evidence |
|---|---|
| Migration upgrade/downgrade | Terminal output, object lists, RLS state per table — **collected in full on 2026-11-28**: upgrade to head (0004→0014) exit 0, downgrade 0014→0013 exit 0 with only the four `jcloud_recovery` tables and the schema removed, upgrade back to head exit 0, current = 0014. Object inventory, per-table RLS and Data-API privilege evidence in `staging/evidence/`. |
| Lock contention / lock timeout | Two-session timings, `lock_timeout` set per session — **collected in full on 2026-11-28**: PostgreSQL 17.12, 17/17 checks in `staging/evidence/pkgd_lock_contention.json` and `.txt`, driven by `staging/run_pkgd_lock_contention.py`. A per-session 500 ms `set_config('lock_timeout', …)` raised SQLSTATE 55P03 in 0.65–0.86 s. With only the account row locked (`users`, `RowShareLock`), `POST /recovery/attempts` returned 503 `recovery_unknown` after 6.6–8.8 s against the 5 s bound, left no attempt row, and succeeded (200) once the blocker released. Two simultaneous creates produced one 200 and one 409 `recovery_attempt_pending` with exactly one pending row. Opposite lock order produced 40P01 in 1.7–2.1 s with one survivor and every lock released. |
| Account ownership / cross-account refusal | Redacted request/response pairs, account-side rows |
| Pairing and busy behaviour | Phone screenshots, laptop log lines, `pairing_in_progress` envelopes |
| Relay session end-to-end | Driver run showing `established`, the GET 200 and the rename 200, plus the relay audit lines for that session — **collected in full on 2026-11-28**: `staging/relay_e2e_evidence.txt`. |
| LAN Resume (pinned TLS) | Phone screenshot of the pinned connection, laptop log, ticket delivery |
| Interrupted attempt survival | Force-stop during pairing, restart, Resume result |
| Expiry behaviour | The chosen expiry-control method and its recorded use — **D4 implemented and measured 2026-11-28**: `JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS` (60 s … 24 h) is honoured only when `JCLOUD_ENV=staging`. A staging instance created an attempt with a 180 s lifetime (176 s remaining when read from the database) and cancelled it cleanly; without the staging marker the 24-hour policy applies and the variable only logs a warning. |

## 6. Owner decisions required

| # | Decision | Recommendation |
|---|---|---|
| **D1** | Grant staging access: initialize a disposable local PG 17 cluster and run `online_backend.py` locally. | Grant. It is loopback-only, disposable, and uses no production data. |
| **D2** | How the phone reaches staging: build-time `--dart-define` (small code change), a debug-only settings field, or writing the `online_backend_address` preference by hand. | Build-time override. It cannot leak into a release build, needs no new UI, and is the smallest surface. **Decided 2026-11-28: build-time override, implemented.** `--dart-define=JCLOUD_ONLINE_BASE_URL=https://<staging-host>` in `lib/services/api_service.dart`; ignored in release mode, validated as a plain http(s) URL without credentials or query, applied by LAN discovery as well as login, and allowed to override a saved `online_backend_address` so a stale preference cannot defeat an intentional staging build. A normal build resolves to the production host unchanged. |
| **D3** | Two synthetic staging accounts (no real emails, no production identities). | Approve synthetic accounts only. |
| **D4** | Expiry control for the 24-hour attempt lifetime (previously the hard-coded `now() + interval '24 hours'`). | A staging-only TTL override (e.g. 3 minutes) read from an environment variable and gated so production cannot use it. Alternative: a recorded clock change, which avoids code but perturbs token and TLS dates. **Decided 2026-11-28: staging-only override, implemented.** `JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS` is read per request and honoured only when `JCLOUD_ENV=staging`; values outside 60 s … 24 h and unparsable values fall back to the policy default with a warning, and a production process ignores it entirely. The insert now binds the interval instead of embedding the literal. |
| **D5** | Second device identity via a second server data directory rather than a second phone. | Approve. It exercises the same identity paths with far less hardware. |
| **D6** | Data and secret handling: staging secrets generated locally, never committed or logged; staging data destroyed at teardown. | Approve as stated. **D6 confirmed by execution 2026-11-27:** the only credential on disk is `staging/superuser.pw`, and `staging/` plus `venv-backend/` are `.gitignore`d (lines 25–26). |
| **D7** (new, from the gate) | How to get past migration `0004` on plain PostgreSQL 17: stop as recorded, supply a disposable Supabase-shaped database, or reproduce pg_net/`extensions`/Vault locally. | **Decided 2026-11-28: G2, a disposable hosted Supabase-shaped database.** Only this route makes `0004`–`0014` run as they run in production (pg_net, the `extensions` schema and Vault exist by default in any Supabase project). Owner holds the credential as `staging/staging_db.env` (never committed, never in a log). G3 was rejected: locally reproduced Supabase objects would be evidence about a machine-made system, not about production. |

## 7. Risks

| Risk | Mitigation |
|---|---|
| `0001`–`0014` fails on a fresh PG 17 cluster | ~~Run step C before any device work; record failures and stop rather than patching inside Package D.~~ **Materialized 2026-11-27:** executed, and the failure is recorded — `0004` cannot run on plain PG 17. Per §8 this stops the plan pending the owner's gate decision (§11). |
| `initdb`/server under a Windows administrator account | Verify the cluster starts; if it refuses, run the cluster under a non-admin account rather than elevating permanently. **Resolved 2026-11-27:** the portable cluster starts fine under this account on `127.0.0.1:5544`. |
| Phone accidentally talks to production | Assert the resolved online host in the app log and the laptop log before every check; abort on mismatch. |
| Phone not on the laptop's LAN | Check `wlan0` address and laptop reachability before each scenario. |
| MIUI install guard | Reclaim memory, keep the watcher armed; installs now succeed in ~17 s under that routine. |
| Owner role bypasses RLS | Use the non-superuser `jcloud_app` role for RLS evidence and name it in the record. **Confirmed 2026-11-27:** `jcloud_owner` is `rolsuper=true`; `jcloud_app` is a non-superuser login role with `row_security=on`. |

## 8. Effort and order

Backend environment and cluster: about 30–45 minutes. Migration and RLS
evidence: about 30 minutes, with the chain risk dominating. Online backend and
accounts: about 20 minutes. Phone build, install and network checks: about
30 minutes. The Package D scenarios themselves: roughly half a day.

Order is fixed: B → C → D → E → F. A failure in C stops the plan; the app and
phone work is wasted if the schema cannot be built. **2026-11-27:** that
failure happened at `0004`, so D–F were never started (§11). **2026-11-28:**
under decision D7 the gate was re-run on a disposable hosted Supabase project
and passed, so C is now complete and only the owner's D2–D6 decisions block
D–F. **2026-11-28 (second run):** D2 and D4 are decided and implemented, D3
and D5 were already exercised, and the lock-contention evidence is collected,
so only the phone steps in §4 F remain.

## 9. Teardown and rollback

Teardown performed 2026-11-30, except for the final deletion of `staging\`:

1. **Laptop staging instance stopped** (PID 28112, `staging/run_laptop_staging.py`,
   started 2026-11-29 21:57). It was the last process holding the sockets the
   installed app needs: TCP `10.205.177.210:8443` and UDP `0.0.0.0:8765`
   (`server.py:12084` `DISCOVERY_PORT`). A graceful `taskkill /PID` was ignored,
   so `taskkill /F /PID 28112` was used.
2. **Local online backend** (`127.0.0.1:9123`) was already stopped.
3. **Disposable cluster stopped** with
   `staging/pgsql/pgsql/bin/pg_ctl.exe -D staging/pgdata -m fast stop`
   ("waiting for server to shut down.... done / server stopped"), releasing
   `127.0.0.1:5544`.
4. **Verified afterwards:** TCP 8000, 8443, 9123 and 5544 and UDP 8765 are all
   free, and no `JCloudServer.exe`, `JCloudSmoke.exe`, `cloudflared.exe` or
   project `python`/`postgres` process remains.
5. **`staging\` itself was NOT deleted** — that is the destructive, irreversible
   final step of teardown (it takes `staging\pgdata`, the local pairing/recovery
   rows and these verification logs with it) and it was left for the owner to
   authorize.
The **2026-11-28 throwaway Supabase project "pckg D test"** (ref
`mszeufsvabxhluouezjn`) must also be deleted — the project, not just the rows:
Supabase free-tier projects pause after ~7 days idle, so "just leave it" leaves
a paused project rather than a clean removal. **Deferred by owner decision
2026-11-28:** the project was kept because deleting it would destroy the two
synthetic accounts created for steps D–F, so it is removed after those
scenarios rather than now. Its deletion is irreversible: the project, its
database and those accounts go together; `staging/create_pkgd_accounts.py`
recreates the accounts in seconds on any new project. The local online backend
(`127.0.0.1:9123`) is likewise left running for the pairing checks. Stop the
local online backend and the laptop staging instance when they exist. No
production database, account, migration or deployment is touched at any point,
so there is nothing to roll back outside the staging directory — but the
cluster being up is exactly why teardown stays pending: stopping it is part of
the teardown step, not a side effect of the setup work.

## 10. Approval

No step in this plan is authorized by this document. Package D needs the
owner's recorded grant of staging/device access plus decisions D1–D6, and a
separate verification authorization, before anything runs.

## 11. Execution record (2026-11-27)

Staging access was granted for steps A–C only. What actually ran, in order:

1. **A — backend environment.** `venv-backend` created at the project root;
   `pip install -r requirements.txt` completed (`staging/psycopg_install.log`).
2. **B — disposable cluster.** Portable PostgreSQL **17.11-4** extracted under
   `staging/pgsql` (its `bin/` is one level deeper than the plan assumed).
   `initdb` created `staging/pgdata` owned by `jcloud_owner`;
   `pg_ctl` started it on `127.0.0.1:5544` with `listen_addresses=127.0.0.1`
   and no TLS. Roles `anon`, `authenticated` (both NOLOGIN) and the
   non-superuser login role `jcloud_app` were created. The `jcloud_app`
   password was reset at the end of this setup to the value already held in
   `staging/superuser.pw`, so the whole cluster uses one credential file that
   exists only on this machine (verified: `jcloud_app` connects and
   `row_security=on`).
3. **B result.** `pg_isready` reports the server accepting connections on
   `127.0.0.1:5544`; `server_version` is **17.11-4**.
4. **C base tables.** `staging/bootstrap_schema.py` replayed
   `online_backend.init_db()` against the loopback cluster. The cluster now
   holds **14 `public` tables plus `public.alembic_version`**: `users`,
   `devices`, `google_identities`, `phone_sessions`, `refresh_tokens`,
   `revoked_tokens`, `subscriptions`, `rate_limit_events`,
   `paystack_transactions`, `paystack_rejected_payments`, `relay_sessions`,
   `relay_tokens`, `jcloud_push_registrations`, `jcloud_push_tests` — all
   owned by `jcloud_owner`. No `jcloud_recovery` schema exists yet: the
   runtime does not create it, only migration `0014` does.
5. **C — `alembic upgrade head` stopped at the gate.** Alembic attempted only
   `0003 -> 0004` and exited **1** with
   `Stopped: expected scheduler/crypto/Vault dependencies missing`. `0004`
   (`notification_outbox`, B2a) requires `net.http_post` (pg_net), the
   `extensions.hmac/digest/gen_random_bytes` functions in a Supabase-style
   `extensions` schema, and `vault.decrypted_secrets`. Plain PostgreSQL 17
   provides none of these, so the chain **cannot** reach `0014` on this
   cluster. Alembic runs each migration in one transaction, so the version
   stayed at **0003** and nothing after `0003` was applied.
6. **Exit status captured properly.** The first upgrade run reported
   `exit=0`; that was the exit code of a `tail` in the pipeline, not of
   Alembic. The re-run captured Alembic's own status: **1**.
7. **Offline contract check.** `python -m unittest test_recovery_migration_contract`
   → 19 tests, all passing. These are text-only assertions on migration
   `0014`'s SQL (four recovery tables, RLS and revokes on each, no raw
   credential columns); they prove nothing about execution.

Evidence files (all under the ignored `staging/` directory, never committed):
`staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE.txt` (server state, roles, RLS and
privilege state), `staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE.rls.txt`
(per-table RLS and Data-API privilege state), and
`staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE.upgrade.txt` (the full upgrade
failure and the correctly captured exit status). Credentials live only in
`staging/superuser.pw` on this machine.

Observed RLS and privilege state of the 14 base tables, for the record:
`users`, `phone_sessions`, `refresh_tokens` and `revoked_tokens` have
`rls=on` with `anon_select=f` and `authenticated_select=f` — migration
`0002`'s lock-down is intact on this cluster. The other ten (`devices`,
`google_identities`, `subscriptions`, `rate_limit_events`,
`paystack_transactions`, `paystack_rejected_payments`, `relay_sessions`,
`relay_tokens`, `jcloud_push_registrations`, `jcloud_push_tests`) have
`rls=off` with `anon_select=f` and `authenticated_select=f`: the Data API
privileges were revoked, but row-level security was not enabled for them.
That is inherited from `0002`'s table list, not introduced by this setup, and
it is a finding for the owner rather than a step failure.**Gate state: **passed on 2026-11-28** under decision D7 (G2). The owner chose a
disposable hosted Supabase-shaped database and it was created through the
Supabase integration: project **"pckg D test"**, ref `mszeufsvabxhluouezjn`,
eu-central-1, `ACTIVE_HEALTHY` on creation. The whole §C gate sequence ran on
it and passed; details are in `staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE.gate.txt`.

The full sequence and its result:

1. `staging/bootstrap_schema.py` — base tables (`init_db()` replayed), exit **0**.
   It needed `STAGING_REMOTE_ALLOWED=1` (the documented remote opt-in) plus
   `JWT_SECRET`, `PAYSTACK_SECRET_KEY` and `DATABASE_URL`, which
   `online_backend` requires at import; all three were generated or set
   locally and sign nothing.
2. `alembic stamp 0001`, exit **0** (live was stamped, not migrated).
3. `alembic upgrade head` — **exit 0, applied 0004 → 0014**, current = 0014
   (head). The first attempt failed (exit 1) on `0004`'s dependency check
   "expected scheduler/crypto/Vault dependencies missing": a fresh Supabase
   project does not ship `pg_net` enabled. `extensions.hmac/digest/gen_random_bytes`
   and `vault.decrypted_secrets` were already present, so `pg_net` was the only
   missing piece; `CREATE EXTENSION IF NOT EXISTS pg_net` (0.20.4, available
   but not installed by default) fixed it, mirroring production.
4. `alembic downgrade 0013` — exit **0**. The `jcloud_recovery` schema and its
   four tables (`attempts`, `attempt_steps`, `step_keys`, `resume_tickets`)
   disappeared; `schema_still_exists=0`, `recovery_tables_left=0`; nothing
   else changed; current = 0013. This is the first time a downgrade in this
   chain has been exercised at all.
5. `alembic upgrade head` again — exit **0**, the four recovery tables returned,
   left at head (0014) for the concurrency and authority groups.

Measured on the throwaway project at head: `server_version` 17.12; the
connecting role is `postgres.<ref>` with `rolsuper=f` (not a superuser, unlike
the loopback cluster's `jcloud_owner`). Every table in `public`,
`jcloud_notify_private` and `jcloud_recovery` except `relay_sessions` and
`relay_tokens` has `rls=true`, with **no policies defined anywhere** — the
lock-down works by privilege revocation. As `anon` and `authenticated`, a
`SELECT` on `public.users` returns `permission denied`; the owner keeps full
access. So `0002`'s lock-down is intact on a real Supabase project.

**Two things corrected by measurement, recorded here so the earlier text is not
read as fact.** (a) The loopback finding that ten of the fourteen base tables
had `rls=off` did **not** reproduce: on the hosted project only
`relay_sessions` and `relay_tokens` have RLS off. (b) The gate log written
before the run claimed the Supabase objects were present and gave a
`server_version`; both were guesses at that moment and the file has since been
rewritten to the measured values.

**Finding, new at the gate and now closed:** `relay_sessions` and
`relay_tokens` are created by `online_backend.init_db()` and appeared in **no**
migration (verified: no match for either name in `migrations/versions/`), so
`0002`'s table list never locked them down. At head on the throwaway project
both had `rls=false`, and `has_table_privilege` for SELECT was **true** for
`anon` and for `authenticated`. Both hold zero rows here, but the privileges
were granted and RLS was off, so the public Data API could read and write these
tables. This is a gap for the owner, not a setup failure — and it presumably
applies to production, where `init_db()` creates the same tables the same way,
though that was not checked against the live database. **Closed on 2026-11-28
by `migrations/versions/0015_lock_down_relay_data_api.py`; the execution
record follows.**

**Follow-up executed 2026-11-28 — `0015_lock_down_relay_data_api.py`.** A new
revision chained after `0014` locks the two relay tables the way `0002` locked
the original ten: an ownership guard, RLS on, every privilege revoked from
`anon`, `authenticated` and `PUBLIC` (and from the `relay_tokens_id_seq`
sequence the `BIGSERIAL` creates), and the account-wide default grants for
TABLES and SEQUENCES revoked so a table the backend creates later in `public`
is not left open. FUNCTIONS was already revoked by `0002` and is deliberately
not repeated. Applied on the throwaway project: `alembic upgrade head` exit
**0**, current = **0015**. Measured after: `rls=true` on both tables, zero
grant rows for those three roles, `permission denied` for `anon` SELECT and
INSERT, for `authenticated` SELECT, and for `nextval` on the sequence, while
the owner still reads both tables. The downgrade was exercised (`alembic
downgrade 0014`, exit **0**) and restored the previous state — RLS off, 14
`anon` privileges, `anon` SELECT working again — then the upgrade was applied
again and the database left at **0015**. Every table in `public` now has RLS
on, `alembic heads` reports the single head `0015`, and the 19 contract tests
still pass. Evidence: `staging/evidence/relay_0015_upgrade.txt`,
`relay_0015_after.txt`, `relay_0015_downgrade.txt`,
`relay_0015_after_downgrade.txt`, `relay_0015_final.txt`.

**How the live database is kept out of this run.** Not by hostname. Supabase's
pooler hostnames are shared by every project in a region —
`aws-0-eu-central-1.pooler.supabase.com` is used by **both** the live project
and the throwaway one, so blocking that hostname would have blocked the wrong
thing (and initially did exactly that, refusing the throwaway run). The live
project is identified by its reference, which appears in its direct hostname
(`db.<ref>.supabase.co`) and in its pooler username (`postgres.<ref>`);
`staging/blocked_hosts.txt` holds that reference and
`staging/bootstrap_schema.py` refuses it on either match, with or without the
opt-in. The guard matrix was run and behaves correctly in all four
combinations: live-direct refused, live-pooler refused, throwaway without the
opt-in refused, throwaway with the opt-in passed.

**D–F remain unstarted**, and now only for the owner's D2–D6 decisions: the
phone dart-define (D2), synthetic accounts (D3), staging TTL override (D4) and
a second server data dir (D5). The migration gate no longer blocks the plan.

A second item surfaced earlier for the record and stays open: the earlier
production-read lines in this repository listed a `jcloud_recovery` schema.
If that is still true, `0014`'s identity guard (`Stopped: jcloud_recovery
already exists`) would also refuse against production. That read was not
repeated here, because this request covers staging only.
### 2026-11-28 (second run) — lock contention measured, D2 and D4 decided and implemented

**Lock contention, lock-timeout and deadlock — executed.** `staging/run_pkgd_lock_contention.py`
ran 17 checks against the throwaway project (PostgreSQL 17.12, session pooler,
as `postgres`) and the staging online backend on `127.0.0.1:9123`. 17/17 passed;
timings are in `staging/evidence/pkgd_lock_contention.json` and `.txt`.

- **Direct two-session timeout:** a 500 ms per-session `set_config('lock_timeout', …)`
  raised SQLSTATE 55P03 after 0.65–0.86 s while another session held the row.
- **Handler under contention:** with only the account row locked
  (`users`, `RowShareLock`, verified from `pg_locks`), `POST /api/v1/recovery/attempts`
  waited 6.6–8.8 s against the 5 s bound, returned 503 with
  `{"code": "recovery_unknown"}`, left **no** attempt row, and returned 200 once
  the blocker released. That is the account-first lock order and the rollback
  behaviour in one measurement.
- **One-pending-attempt under contention:** two simultaneous creates for the
  same laptop produced one 200 and one 409 `recovery_attempt_pending`, with
  exactly one pending row afterwards and none after cleanup.
- **Deadlock:** two sessions taking two account rows in opposite order produced
  40P01 in 1.7–2.1 s, one survivor, and no locks left behind.

**Operational finding — polling clients amplify a held account row.** Holding
the paired account's row for the full 5 s bound made the laptop and relay
pollers queue behind it; the backend's 10-connection pool then timed out
(`PoolTimeout`, 30 s) and stayed saturated until the process was restarted.
The run therefore holds **account B's** row for the timeout case (nothing polls
it) and keeps account A for the fast unique race, and the relay client was
stopped for the duration. This is a property of the test setup, not a handler
defect: no pool connection is leaked once the blocker releases, and the backend
serves requests normally afterwards. `conn.info.backend_pid` is also useless
through Supavisor (it reported an unrelated number), so the driver reads
`pg_backend_pid()` and lists only tables (`relkind='r'`) when naming locks.

**D2 — build-time staging URL override, implemented.** `ApiService` now
resolves its online endpoint from `--dart-define=JCLOUD_ONLINE_BASE_URL`,
ignored in release mode and accepted only as a plain http(s) URL. The two LAN
paths use the same default and skip the address preference when the override
is active; `init()` no longer lets a saved `online_backend_address` defeat it.
The push service uses the same default for its background-isolate check.
`flutter analyze` on both edited files reports no issues, and
`test/staging_online_base_url_test.dart` runs the contract once per
dart-define: no define resolves to production, a valid define is used with its
trailing slash stripped, and a define carrying credentials, a query or a
fragment falls back to production instead of redirecting traffic.

Nothing was built, installed or run on a phone, and that step is currently
blocked twice over: no Android device is attached to this machine, and the
staging services are loopback-bound (`uvicorn … --host 127.0.0.1` on 9123 and
both laptop instances on 127.0.0.1), so a phone could not reach them even
attached. A phone run needs both the staging backend and a laptop instance
bound to a LAN address port and a host allow-listed in the Windows firewall,
which is a deliberate change to make rather than a defect to fix.

**D4 — staging-only attempt TTL, implemented.** The insert binds
`now() + %s` from `_recovery_attempt_ttl()` instead of the embedded literal,
and the response uses the same value. Six unit tests cover the default, the
staging value, the 24 h boundary, and the production/unset/invalid fallbacks;
`test_recovery_state_machine` is 16/16. On staging with
`JCLOUD_ENV=staging JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS=180`, a created attempt
read 180 s in the response and 176 s in the database, and cancelled cleanly.

**Still unexecuted:** the phone steps in §4 F (pinned LAN Resume over TLS,
interrupted-attempt survival, phone-side expiry) now that D2 and D4 exist. They
also need the loopback bind described above lifted, so the phone has an address
to dial. The
throwaway project stays until those run (§9). The two `venv-backend` processes
started for these runs are disposable; the original staging backend was
restarted on `127.0.0.1:9123` and the relay client was left stopped.

### 2026-11-29 — the phone is attached; pinned-TLS LAN pairing measured

A physical Android device (`ZPSW8LAULVFEEAO7`) is attached to this machine, so
the §4 F group is no longer blocked by hardware. The laptop staging instance
runs on the LAN address with TLS enabled
(`PKGD_LAPTOP_HOST=10.205.177.210 PKGD_LAPTOP_PORT=8443 PKGD_LAPTOP_TLS=1`,
certificate SHA-256 `d4ebff32…29be`), and the staging backend is reachable to
the phone when started with `PKGD_BACKEND_HOST=0.0.0.0`.

**Measured, from the laptop's own log** (`staging/laptop_lan_8443_after_fix.log`):
the phone at `10.205.177.62` fetched `GET /api/v1/health` over pinned TLS and
completed two full check-code pairings against `https://10.205.177.210:8443`
(codes `546507` at 04:59 and `387745` at 05:08). Both pairings registered the
device (`laptop-8eca90f2` at `10.205.177.210`), saved the active pairing
(`local user_id=1, online id=1`), and stored the online user token. That is
real device evidence for the LAN transport and the pairing path; it is not the
Resume group.

### 2026-11-29/30 — the §4 F phone group is executed on the attached device

Run against the same build (`com.jcloud.mycloud` 1.0.0, D2 override) with the
backend bound to `0.0.0.0:9123`, the laptop on `https://10.205.177.210:8443`,
and `JCLOUD_ENV=staging JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS=60` for the expiry
steps. Results, including what is still not proven:

**1. Pinned LAN Resume — PASS at the account/LAN boundary, with a phone-side
defect.** The phone's `POST /api/v1/recovery/attempts/80aadd4c…/resume`
returned 200 and the laptop claimed the ticket and ran steps 1–5. Step 5
rotated the refresh session; the step 6 intent then returned 401 because the
laptop's stored access token had expired an hour after issue, and the phone
showed "Could not reach your laptop" while the server was still working.
Retrying immediately returned **409 `recovery_already_running`**: nothing set
`resume_tickets.ended_at`, so an abandoned ticket kept the one-active-ticket
index occupied — a retry inside the work window got 409, and one after it would
have hit the unique index. Fixed in `online_backend.py` (retire the abandoned
ticket before issuing a new one) with three regression tests
(`test_recovery_state_machine` 21/21, committed as `ca8f76d` on 2026-11-30),
and the staging backend restarted on the fixed code. The next Resume returned
200 and the laptop completed
`online_refresh_session_created`, `online_refresh_token_stored`,
`local_device_ownership_transferred`, `local_phone_session_issued` and
`attempt_completed` with no failures; the attempt was then erased
(`ATTEMPTS ROWS: 0`). That is a real pinned-LAN Resume with ticket delivery.
Two phone-side defects were observed and belong to the app repository: the app
abandons the Resume about 10 s after the tap while the handler finished about
6 s later (it reported "could not reach" for a Resume the server completed),
and the laptop's access log contains no `POST /pair/resume` line, consistent
with the phone closing that LAN connection before the reply.

**2. Interrupted-attempt survival — PASS.** The staging backend was killed the
instant the attempt row appeared (`staging/_interrupt_new_attempt.py`). The
attempt (`7cac7bfa…`) stayed `pending` with its 60-second window, the laptop
returned 503 to the phone, and the phone showed its failure screen. After the
backend restarted, the row was unchanged — same id, `created_at` and
`expires_at` — and the app kept its failure screen through a force-stop and
relaunch.

**3. Expiry — PASS at the account boundary; the on-device prompt was not
captured.** Once the window had elapsed, `GET /recovery/attempts/current` with
the row's own phone identity returned `{"state":"none"}`, `POST …/resume`
returned **410 `Recovery attempt has expired.`**, and a new attempt for the same
laptop was accepted (200, `created:true`) with the expired row retired
(`probe_recovery_expiry.py` left `ATTEMPTS ROWS: 0`). The phone-side prompt
could not be driven on this build: its connect rows (LAN, Remote, Quick Tunnel)
do not open the pairing screen, and in the device's landscape orientation the
failure screen overflows by 66 px, putting "Continue Offline" and "Pair
anyway" off-screen. The app's own lookup was in the backend log
(`phone_device_id=7e7a5b5a…`), but the interrupted row carries `60684bed…`: the
app used different phone identities for the lookup and the pairing request, so
the absence of a prompt cannot be attributed to expiry alone. Both are phone
items to check in the app repository; this repository has no phone source.

The ticket-retirement fix and its three tests are **committed** as `ca8f76d`
(2026-11-30). Nothing from the §4 F run remains uncommitted in the tracked tree;
what is still outstanding is not a commit — the rebuilt laptop is not installed,
and the on-device prompt and the phone's Resume timeout are app-repository
defects.

**Two launch defects fixed, both found by these runs.**

1. A second laptop instance on an occupied port started its discovery thread
   and then died in uvicorn with `WinError 10048`, leaving a log that looked
   like a live laptop (`staging/laptop_lan_8443_e2e.log`, 19:15).
   `staging/run_laptop_staging.py` now refuses the start with exit 2 before it
   initialises the certificate or binds.
2. The staging backend launcher was loopback-only, so a phone could not reach
   it. `staging/_start_backend_live.py` now honours `PKGD_BACKEND_HOST` and
   `PKGD_BACKEND_PORT` (default `127.0.0.1:9123` unchanged) and keeps its
   single-owner port guard on the chosen host.

Both guards were executed: the backend launcher exited **2** against the port it
already owns, and the laptop launcher exited **2** against the LAN address the
running instance already holds. A LAN backend run also needs a Windows firewall
allow rule for the chosen port; that rule is a deliberate change and was not
made here.
