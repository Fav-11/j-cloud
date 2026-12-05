# Recovery implementation — decision review and implementation plan

**Prepared by:** Codebuff, acting as the project's senior engineer.
**Date:** 2026-11-28.
**Subject:** Items 1–9 of the outstanding decision list for finishing Recovery Step 5 (branch 2BR) and Recovery Step 6 (Package E).

## Method and standing

Each item was cross-checked against the current source in both repositories before any
recommendation was written. Evidence is cited as `file:line`. Where the architecture gives a
defensible answer, this document states a **determination**. Where an item touches production
data, deployment, or market policy, it states a determination *plus* the one explicit go/no-go
still required, so a single approval discharges it.

**Engineering standing used:** the two authorised Item zero change sets (`1dba72f` backend,
`2f45a6c` phone) are commits in fact — both resolve, and the phone-side recovery files that the
roadmap's E-3 entry still lists as untracked are now tracked. Package D's own decisions D1–D7
are all settled and D2, D4 and D7 are implemented and measured. Nothing below reopens a design
decision (Decisions 1–32 and E-1–E-5 all stand).

## Summary

| # | Decision | Verdict | Blocked by |
|---|---|---|---|
| 1 | Android device access | **Approve as scoped** — the 2026-11-27 Redmi unit | You (connecting the device) |
| 2 | LAN exposure of staging services | **Approve, scoped, no production code change** | Your go-ahead + one elevated firewall command |
| 3 | Second-copy confirmation of Item zero | **Produce the evidence now; confirmation is yours to state** | Nothing — I can run it |
| 4 | Laptop build deployment (A + C) | **Approve; constraint already satisfied by today's launch model** | Your go-ahead to build/install |
| 5 | Production migration 0014 + 0015 | **Approve, sequenced last, with a mandatory pre-flight read** | Your go-ahead + `alembic current` on the live project |
| 6 | Exact attempt lifetime | **Determined: 24 hours, ratify** | Nothing |
| 7 | Package E implementation | **Approve for verify-and-document only** | Nothing |
| 8 | E-3 rollout parameters | **Determination rules fixed; gate implementation to be authorised** | Your authorisation of the gate build |
| 9 | Teardown | **Defer to a fixed trigger, not a repeated question** | Nothing |

## 1 — Android device access

**Architecture check.** The phone side requires Keystore-backed secure storage
(`flutter_secure_storage: ^10.3.1`, `pubspec.yaml:49`) and a lock screen; `minSdk` is inherited
from the pinned Flutter SDK (`android/app/build.gradle.kts:55`). The one unit that has already
run an authorised Package B device test is a **Redmi 2409BRN2CA on Android 16** (roadmap
change-history entry 2026-11-27). It satisfies the Keystore requirement and the project's
`minSdkVersion` by construction, and its MIUI install guard is already handled by the prompt
watcher used for Package B.

**Determination:** reconnect that device. No emulator: the recovery path performs a real pinned
TLS handshake and real interface enumeration, neither of which an emulator evidences.

**Implementation.**
1. Attach USB, unlock, keep Wi-Fi on the `10.205.177.0/24` LAN; confirm `flutter devices` lists it.
2. Build `--dart-define=JCLOUD_ONLINE_BASE_URL=http://10.205.177.210:9123` (decision 2 fixes the address).
3. Before each scenario, assert the resolved host in the app log and the laptop log; abort on mismatch.
4. Clear app data between the interrupted-attempt and expiry scenarios so the stored pin and pairing record start clean.

**Verification / evidence:** device model, Android build, app build id, and a redacted log line
showing the staging host actually resolved on-device.

## 2 — LAN exposure of the staging services (the only real blocker)

**Architecture check — the constraint is in the staging harness, not the product.**
- The laptop already listens on every interface by default: `HTTP_BIND_HOST = "0.0.0.0"`
  (`server.py:12110`) and the HTTPS listener binds `0.0.0.0:8443` with the LAN certificate
  (`server.py:12229-12232`); discovery binds UDP `0.0.0.0:8765` (`server.py:12064,12070`).
- What is loopback is the *staging wrapper*: `uvicorn.run(server.app, host="127.0.0.1", port=8200)`
  with **no** `ssl_certfile` (`staging/run_laptop_staging.py`), plus the hand-started
  `uvicorn online_backend:app --host 127.0.0.1 --port 9123`.
- The pin is **host-independent**: the phone stores `sha256(cert.der)`
  (`lib/services/laptop_trust.dart:92`) and accepts on `port == 8443` with a matching
  fingerprint only (`:189-190`, `:132`). Binding the laptop to a LAN IP therefore does *not*
  invalidate the pin and needs **no phone code change** — but the staging laptop *must* serve
  HTTPS on **8443**, because `lanPort = 8443` (`:39`) and a plain-HTTP staging instance on 8200
  can never be trusted by the app.
- The online backend may be plain HTTP: D2's validation accepts a bare http(s) URL and is applied
  on the LAN discovery path. Staging carries synthetic accounts only (D3) with locally generated
  secrets (D6), so a cleartext staging backend on a private LAN is an acceptable, bounded exposure.

**Determination:** approve, scoped to the run window.
- Staging laptop instance: bind `10.205.177.210:8443`, serving TLS with the certificate
  `init_lan_certificate()` already creates (`server.LAN_CERT_FILE` / `LAN_KEY_FILE`), own data
  directory, `lifespan="off"`.
- Staging online backend: `--host 10.205.177.210 --port 9123` from `venv-backend` with the existing
  staging environment. All driver scripts already read `PKGD_BACKEND_URL`, so nothing else changes.
- Firewall: one inbound rule, **Private profile only**, scoped to remote address `10.205.177.0/24`,
  ports TCP 8443 and 9123 and UDP 8765. Adding it needs administrator rights, so I will submit it
  through `request_elevation` with the exact `netsh` command rather than running it silently.

**Implementation (harness only, four small edits to `staging/run_laptop_staging.py`):**
read `PKGD_LAPTOP_HOST` (default `127.0.0.1`), `PKGD_LAPTOP_TLS` (default off), and pass
`ssl_certfile`/`ssl_keyfile` when TLS is on — no product code, no phone code, no config file in
the app.

**Rollback:** restart both services on `127.0.0.1`, delete the firewall rule, remove the
`PKGD_LAPTOP_HOST` values. Each step is a process restart, nothing persists.

## 3 — Second copy of the Item zero change sets

**Architecture check.** Both commits resolve (`git log -1 1dba72f` in the backend repo,
`git log -1 2f45a6c` in the phone repo), and every file the roadmap's E-3 entry still describes
as untracked — `pairing_recovery.dart`, `network_prefix_service.dart`, `recovery_models.dart`,
`api_service.dart` — is now tracked. The change sets are complete in history.

**Determination:** "confirm the second copy" becomes a mechanical, verifiable act rather than a
manual assertion. I produce it; you keep one copy off this machine.

**Implementation.** For each repository: `git bundle create` covering history through the commit,
`git bundle verify`, record the bundle tip SHA, and write a `sha256` of each bundle plus the exact
path list per commit. Output lands in the ignored `staging/item_zero/` directory. To keep a genuine
second copy you place one bundle on separate media; the checksums in the record let you prove the
two are identical.

## 4 — Laptop build deployment (Package A + Package C)

**Architecture check.** Package C's interlock is `_pairing_transaction_lock = threading.Lock()`
(`server.py:1145`), acquired non-blocking and released on every exit path
(`server.py:1168,1174`) — an **in-process** lock. The launch path builds both listeners in a
**single process**: two `uvicorn.Server` objects over one `app`, `reload=False`, no `workers=`
(`server.py:12199-12248`). The interlock therefore already covers HTTP 8000 and HTTPS 8443.

**Determination:** the "documented single-process deployment assumption" is **satisfied by the
current binary**; it is a constraint to record, not a blocker to fix. Approval means: build the
installer and install it.

**Implementation.** Build via `build_desktop.ps1`, publish the SHA-256 alongside
(`UNSIGNED_INSTALLER_LIMITATIONS.md` already covers the SmartScreen "Run anyway" path), install on
the Windows machine that hosts the phone scenarios — one laptop is enough, because the interlock
is laptop-wide by design. Record the constraint verbatim in the deployment notes: **never run the
laptop server as multiple worker processes** (a `workers=` count, an external process manager
spawning copies, or a second tray instance), because the pairing interlock would then be
per-process and Decision 32's guarantee would silently narrow.

**Verification:** after install, exercise Decision 32 on the deployed binary — start two pairing
transactions and assert the second is refused busy with no side effects and the lock released on
success, failure and exception.

## 5 — Production migration 0014 + 0015

**Architecture check.** Head is `0015` (`down_revision = "0014"`). `0015` closes a *measured*
hole, not a theoretical one: on the disposable project at head, `relay_sessions` and
`relay_tokens` had `relrowsecurity = false` and full `anon`/`authenticated` privileges, so
anyone with the project's anon key could read live relay sessions or mint tokens. Production is
Supabase, where `0004`'s pg_net / `extensions` / Vault dependencies exist, so the chain
`0004 → 0015` runs exactly as rehearsed on the throwaway project.

**Determination:** approve in principle, sequenced **last**, with a mandatory pre-flight read.
The live project's current Alembic version is **not recorded anywhere** in this repository; it
must be read, never assumed, before anything runs.

**Implementation (E-3 Option C order).**
1. Deploy the laptop build from item 4, which still accepts the legacy no-recovery pairing path.
2. Read `alembic current` on the live project and stop if it is not the expected revision.
3. Run `0014` then `0015`; capture before/after `current`, the `jcloud_recovery` object inventory,
   per-table RLS, and the privilege state of both relay tables.
4. Ship the recovery-capable client (item 8). Only then enable any client gate.

**Rollback:** `0015`'s downgrade restores exactly the state it found and stops rather than
dropping anything unexpected; `0014`'s downgrade was rehearsed twice on the throwaway project
(exit 0 both times). No production claim is made from that rehearsal — it is the same code on a
same-version database, not the live data set.

## 6 — Exact attempt lifetime

**Determination: 24 hours.** `RECOVERY_ATTEMPT_TTL = timedelta(hours=24)`
(`online_backend.py:7806`) is the value `_recovery_attempt_ttl()` returns by default
(`:7836-7870`); Decision 11 set "roughly one day" and Decision 18 makes the **online account**
the only judge of an attempt's age, so the number is a server-side policy with no client
dependency. Staging's D4 override (`JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS`, honoured only when
`JCLOUD_ENV=staging`) is measured and stays as the only staging seam.

**Implementation:** record 24 h as the ratified production value in the roadmap; no code change.
If it ever needs to change, that is a code change in this one constant, deliberately **not** an
environment variable in production.

## 7 — Package E implementation

**Determination: approve for verification and documentation only, no code change.** E-4 Option B
is already ratified and explicitly adds no replay cache and no credential retention, and
`test_refresh_locking_contract.py` exists with 14 tests to execute and extend.

**Finding to fold into that verification (worse than the roadmap records).** The unchecked
`save_online_refresh_token` return is not one call site but **three legacy sites** —
`server.py:4823`, `server.py:6271` and `server.py:7781` — while the recovery-aware path checks
it at `server.py:8076`. The roadmap cites only the pairing-time one. Any "credential persistence
verified" claim must therefore be scoped to the recovery-aware path precisely, and the three
legacy sites are a documented accepted boundary, not a defect to silently patch inside Package E.

**Implementation:** run the 14 tests, extend them for serialized refresh, one-commit rotation and
reuse-triggered family revocation, and state the E-4 availability limitation wherever recovery is
described.

## 8 — E-3 rollout parameters

**Determination.** The two numbers stay indeterminate until a recovery-capable build ships — that
is correct and I am not going to guess them. What *is* now determined is the end state and the
route: **Option A** (every new pairing requires a recovery-capable client) reached through
**Option C** (ship the capable client, then enable the gate). Confirmed: `client_version` appears
**zero** times in the phone app's `lib/` and `test/`, and the backend forwards but never compares
it.

**Implementation, authorisation needed.** A small, separable change set: send `client_version`
from the single version source (`pubspec.yaml` `version: 1.0.0+1`) in the recovery object of
`/api/v1/system/pair`; compare it server-side against a configured minimum, **accepting every
client while the minimum is unset** and failing closed with a coded, presentable refusal once it
is. The numeric minimum and the window duration are then recorded at that release from install
data, exactly as E-3's determination rules already require.

## 9 — Teardown

**Determination: defer to a fixed trigger.** Teardown runs when **either** the §4 F phone steps
complete **or** you say so — not as a standing question. Live right now (verified during this
review): PostgreSQL cluster on `127.0.0.1:5544` (PID 6688), staging laptop instances on
`127.0.0.1:8200` (12212) and `8201` (31212), staging online backend on `127.0.0.1:9123` (23808),
plus the throwaway Supabase project `mszeufsvabxhluouezjn` with its two synthetic accounts.

The teardown runbook is: delete the Supabase **project** (a paused free-tier project is not a
clean removal), stop the four processes, delete `staging/` and `venv-backend/`. Note the urgency
is bounded: a Supabase project left idle **pauses** rather than deletes, so its data survives a
delay — the accounts are recreatable in seconds from `staging/create_pkgd_accounts.py` anyway.

## Execution order

1. **Now, no approval needed:** item 3 (bundles + checksums) and item 7 (Package E test run).
2. **On your go-ahead, no code needed beyond the harness:** item 2 + item 1 → the §4 F phone
   scenarios are the only remaining Package D evidence.
3. **On your go-ahead to build:** item 4, then item 5 in the Option C order, then item 8's gate.
4. **Recorded:** item 6 ratified, item 9 deferred to its trigger.

**Policy inputs that remain yours, stated plainly:** the LAN exposure window (item 2), permission
to build and install the laptop binary (item 4), permission to migrate production (item 5), and
authorisation to build the E-3 client gate (item 8). Everything else in this list is already
determined and needs no further decision from you.