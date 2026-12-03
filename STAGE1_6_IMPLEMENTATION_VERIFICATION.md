# Stage 1–6 implementation verification (2026-12-03)

**Addendum — 2026-12-03 (later), re-run against `9361f1f`.** The sweep and the
source spot-checks below were re-executed against the current working tree
(one uncommitted 2-line change to `online_backend.py`: the pool auto-reopen in
`_PooledConnection.__enter__`, added for the staging e2e harness — not a stage
fix, not committed). Result: **identical to the recorded figure** — 26 suites,
429 passed, 0 failed, 0 errors, 25 subtests, plus `test_connection_stability`
3 skipped behind the `JCLOUD_LIVE_PROBE` gate; every suite exited 0.
`verify_bundle_vs_head.py` re-run: still `RESULT: MISMATCH` — `dist/` predates
`HEAD`. Line-number drift found and re-confirmed: the S6-1 sentinel is now at
`server.py:6362` (not :6329); `owned: dict = {}` at `online_backend.py:5079`;
`_is_device_identity` at `server.py:5752`; the Stage 1 transfer gate at
`server.py:1864`/`1911`; the Stage 3 laptop-scoped counts at
`online_backend.py:4786`/`5268`; the ten `/api/v1/recovery` routes at
`online_backend.py:8508`–9439.

Independent re-check of what Stages 1–6 claim, against the **committed source at
`db0f565`** and an executed sweep of every `test_*.py` in this working copy.
Written because the register and the code had drifted apart: `§12.8` still
described the six Stage 4 findings as "open, no fix" while `db0f565` implements
all six.

This document does **not** convert any finding into a security pass. Every
executed check below uses fakes — no PostgreSQL, no staging, no production
account, no deployed backend, no relay server and no Flutter client.

---

## 1. Verdict

| Stage | Claimed status | Verdict after this check |
|---|---|---|
| 1 — Revoked-device transfer | "Completed — reported, not independently verified" | **Implemented and exercised by tests in this copy.** Source gate at `server.py:1860-1925`; six Stage 1 tests in `test_pairing_identity.py` pass. Live pairing still unverified. |
| 2 — Pairing transaction safety | "Active — multiple branches unfinished" | **Correctly described as incomplete.** Implemented in this copy: 2B-1 per-session claim, Package A codes, Package C laptop-wide transaction, Package E readback, Recovery Steps 5. Still open by design: E-1 second-device overlap test, E-3 minimum client version, E-4 lost-refresh-response, Package B/phone UX (Flutter not in this copy). |
| 3 — Basic device limit | "F1/F1-B/F1-C/F2/F3 remediated; migrations applied; backend deployed" | **Implemented in source and covered by passing tests.** Laptop-scoped count in both paths (`online_backend.py:4784`, `5266`), phone-only guard (`plan == "Basic" and device_type == DEVICE_TYPE_LAPTOP`), migration `0016` present. The production/migration/ deployment claims are **not verifiable here**. |
| 4 — Relay revocation / deletion | Register said "open, no fix" (stale) | **All six implemented in `db0f565`.** S4-1 stop hook, S4-2 refresh-refusal signalling, S4-3 reason in tray, S4-4 opt-in hard requirement, S4-5 retention sweep, S4-6 batch revocation. Unit/source tests pass. Live database and the relay's own poll interval remain unverified. |
| 5 — Device identity | "Committed `09daf27`; not deployed" | **Implemented and tested.** `_is_device_identity` on both accessors, `_normalize_device_id` before `get_db()`; `test_pairing_identity` 35, `test_device_account_lifecycle` 25. Not deployed. |
| 6 — Final regression | "S6-1…3 fixed and committed" | **Implemented and tested.** Sentinel `(-1, 0)`, `owned` bound before the `try`, predicate mirrors the backend; 9 tests. Not deployed. |

**Answer to "is the full Stage 1–6 correctly implemented?"** No single yes:
Stages 1, 3, 4, 5 and 6 are implemented at the level this copy can prove;
**Stage 2 is still an active branch with deliberately open items**, and the
Stage 3/4 deployment claims plus every Stage 2 phone-side item are outside what
this working copy can verify.

---

## 2. What was executed

Runner: `.tooling/run_all_stage_suites.sh` — one process per suite, because each
import starts the discovery listener and a database pool. `pytest 9.2.0`,
Python 3.14.7, this machine.

| Suite | Result |
|---|---|
| test_auto_start | 18 passed |
| test_connection_stability | 3 passed |
| test_device_account_lifecycle | 25 passed + 6 subtests |
| test_firewall_rules | 57 passed |
| test_local_renewal | 14 passed |
| test_pairing_identity | 35 passed + 4 subtests |
| test_pairing_recovery | 10 passed |
| test_pairing_recovery_client | 14 passed |
| test_payment_verification_gate | 26 passed |
| test_recovery_migration_contract | 20 passed |
| test_recovery_state_machine | 21 passed + 3 subtests |
| test_refresh_locking_contract | 20 passed |
| test_relay_client_e2e | 1 passed |
| test_relay_e2e_cipher | 7 passed |
| test_relay_join_policy | 27 passed |
| test_relay_session_lifecycle | 20 passed |
| test_require_auth_failures | 9 passed |
| test_s4_verification | 8 passed |
| test_s6_regression_fixes | 9 passed + 12 subtests |
| test_sandbox_root | 20 passed |
| test_secret_storage | 10 passed |
| test_server_restart | 14 passed |
| test_startup_notification | 3 passed |
| test_system_status | 8 passed (after the fixture correction in §3.1) |
| test_trial_activation | 15 passed |
| test_trial_entitlement | 18 passed |

**26 suites, 432 tests, 0 failures, 0 errors** (plus 25 subtests). No suite was
skipped.

**Suites must not be co-imported.** Running `pytest test_system_status.py
test_s6_regression_fixes.py` in one process fails three S6 tests, because both
modules reconfigure the shared `server` module's credential paths at import; each
suite passes in its own process (8/8, 9/9 + 12 subtests, re-run after the edits).
A single `pytest test_*.py` invocation is therefore **not** a valid sweep, and
any future CI must keep the per-suite process boundary. A second instance of the
same class was confirmed on 2026-12-03 after the deployment: `pytest
test_pairing_identity.py test_s6_regression_fixes.py` in one process fails the
same three S6 tests (`test_predicate_and_backend_accept_the_same_laptop_ids`,
`..._reject_the_same_laptop_ids`, `test_unstorable_stored_identity_is_re_minted_not_trusted`)
with `AssertionError: Refusing to run: '…\Temp\jcloud_identity_test_wyr9j1f2\.device_id' escaped the temp data dir` —
`test_pairing_identity` leaves `JCLOUD_LOCAL_DATA_DIR` pointed at its own temp
dir, so the S6 identity predicate sees a path outside the data root. Both
suites pass alone (35 passed + 4 subtests; 9 passed + 12 subtests), and this is
cross-suite import state, not a product defect.

Baseline: the first sweep ran before the fixture correction and produced
`test_system_status`: 2 failed, 6 passed. That failure is the one real defect
this pass found, and it is a stale test fixture, not a product regression — see
§3.1.

---

## 3. Findings

### 3.1 Fixed here — `test_system_status` used an id the backend rejects

`test_02` wrote `laptop-token-12345` to `.device_id` and expected `paired: true`;
`test_03` wrote `laptop-token-divergence`. Since S6-3 the local predicate and
`_normalize_device_id` both reject a suffix containing `-` (measured directly:
`laptop-token-12345` → local `False`, and the backend's rule is suffix
`isalnum()`). The fixture therefore asserted on an identity the product can
never hold, and the endpoint correctly reported it as unusable.

Fixed by changing only the fixture ids to `laptop-token12345` and
`laptop-divergence`; every assertion and the test's intent are unchanged. Suite
now 8/8. **This is a test-only change and was not mutation-checked against the
old predicate.**

### 3.2 Corrected in the roadmap — §12.8 contradicted `db0f565`

`§12.8` said all six Stage 4 rows were "Open, no fix" and that "nothing below may
be read as a remediation". `db0f565` is titled "close the Stage 4 relay and
account-deletion gaps" and `STAGE4_FIX_DESIGN.md` carries the execution record.
The register is now updated to "fixed in source, not deployed", with the
mechanism cited per row. The Stage 4 status paragraph in §A is updated the same
way.

### 3.3 Not fixed here — verification is not reproducible from `HEAD`

11 of the 26 suites are untracked local files, including every relay suite
(`test_relay_session_lifecycle`, `test_relay_join_policy`, `test_s4_verification`,
`test_system_status`, `test_require_auth_failures`, `test_local_renewal`,
`test_startup_notification`, `test_connection_stability`, `test_auto_start`,
`test_firewall_rules`, `test_sandbox_root`). Tracked: 15.

Consequences:

- `§12.8.2`'s "25 suites, 328 tests" cannot be reproduced by anyone who has only
  this commit; the numbers above (26 / 432) come from this working copy.
- `AGENTS.md`, `STAGE6_REGRESSION_REVIEW.md`, `STAGE4_ACCOUNT_DELETION_LIFECYCLE_FINDINGS.md`
  and `verify_bundle_vs_head.py` are also untracked, so the instructions and the
  Stage 4/6 evidence a reader would look for are not in the commit either.
- Committing them is a repository decision, not a verification step, so it is
  reported rather than done.

**Update 2026-12-03 (later).** Ten of those eleven suites are now tracked
(`07c6740` plus the follow-up test commit): all except
`test_connection_stability.py`, which is deliberately left out because it is not
a hermetic test. It probes the live backend and relay
(`j-cloud-online.fastapicloud.dev`, `13.51.64.177:7700`) and its three
`test_*` functions return `(bool, message)` tuples, so pytest reports three
passes regardless of the probe's outcome. The reproducible count is therefore
**429 hermetic tests across 25 tracked suites**, plus those 3 non-asserting live
probes; the earlier 432 figure includes them.

**Update (same day, later still).** The probe now carries a
`JCLOUD_LIVE_PROBE` skip guard and is tracked: under pytest it reports
`3 skipped` by default and contacts nothing, and `JCLOUD_LIVE_PROBE=1` collects
all three. All 26 suites are now in the repository; the default sweep is
**429 passed + 3 skipped**.

### 3.4 Not fixed here — the built bundle predates `HEAD`

`verify_bundle_vs_head.py` **does run in this environment** (PyInstaller is
installed in `venv`; the Stage 4 design's "could not run here" note is stale) and
reports:

```
RESULT: MISMATCH
  - relay_client: bytecode differs from HEAD (relay_client.py)
  - server: bytecode differs from HEAD (server.py)
  - _internal/relay_client.py differs from HEAD
```

`dist/JCloudServer/JCloudServer.exe` therefore contains pre-`db0f565` code — as
expected, since no rebuild or deployment of Stage 4/6 was authorized. The
operational consequence must be stated plainly: **deploying the existing
`dist/` or `JCloudServer-Setup.exe` would ship code without S4, S5 or S6.**

### 3.5 Deviations from the Stage 4 design (none harmful)

- **S4-3:** the reason reaches the tray notification
  (`_revocation_tray_message`, `server.py:11053`), but the design also promised
  the reason in the published status payload; no `revocation_reason` field
  exists. The user-visible purpose (show why) is met by the notification.
- **S4-4:** the hard requirement raises `RuntimeError` at import rather than
  `sys.exit(1)`, and `/api/v1/health` reports `configured` / `not_configured`
  rather than `ok` / `disabled`. Both are equivalent for a deployment gate.
- **S4-5:** retention is expressed in days (`REVOCATION_EVENT_RETENTION_DAYS`,
  default 7) rather than hours. Same effect.

### 3.6 Verified mechanisms (spot-check, file:line in `db0f565`)

| Item | Evidence |
|---|---|
| Stage 1 transfer gate | `try_pair_device` refuses a non-active foreign device unless `allow_account_transfer`, and clears that device's local sessions on transfer/reactivation (`server.py:1860-1925`); six tests in `test_pairing_identity.py` (test_08–test_14) pass |
| Stage 2 same-session claim / busy outcome | `_pairing_transaction_lock` + `_busy_pairing_error` (`server.py:1145-1175`), used at 7433/7481/7990 |
| Stage 2 device-session atomicity | one transaction, user→device locks, single commit (`create_device_session`, `online_backend.py:4910-4955`) |
| Stage 2 refresh rotation | locked re-read, `FOR UPDATE`, one commit (`refresh_access_token`, `online_backend.py:4061-4125`) |
| Stage 2 credential readback | `_read_secret` compared to the issued token (`server.py:8183`) |
| Stage 2 recovery API | ten `/api/v1/recovery` routes; migration `0014` |
| Stage 3 laptop-scoped count | `device_type = 'laptop'` in both count queries (`online_backend.py:4784`, `5266`) |
| Stage 3 F1-C | guard runs only when the incoming/reactivating device is a laptop |
| Stage 4 S4-1 | `request_stop`/`_apply_stop` (`relay_client.py:475-510`), called from `_handle_revocation` (`server.py:11118`) |
| Stage 4 S4-2 | 401 → refresh → revoke only on 401/403 or no stored refresh token (`server.py:10956-10988`) |
| Stage 4 S4-3 | kind/reason → `_revocation_tray_message` → `_notify_tray` (`server.py:11053`, `11131`) |
| Stage 4 S4-4 | `RELAY_REQUIRE_SECRET` opt-in (`online_backend.py:6963-6979`), health key at 2761 |
| Stage 4 S4-5 | non-fatal `DELETE ... revocation_events` in the read transaction (`online_backend.py:4213-4231`), constant at 6996 |
| Stage 4 S4-6 | `POST /api/v1/devices/revoke-batch`, `get_current_user`, 404 for foreign ids, user→device lock order (`online_backend.py:5041-5125`) |
| Stage 5 S5-1/S5-2 | `_is_device_identity` on all three consumers (`server.py:5752`), `_normalize_device_id` before `get_db()` (`online_backend.py:132`) |
| Stage 6 S6-1/2/3 | sentinel `(-1, 0)`; `owned: dict = {}` before `try`; predicate ≤64 ASCII alnum |

Two notes on evidence quality:

- `test_s4_verification.py`'s 8 tests read **source text** (`inspect.getsource`)
  rather than drive behaviour. They prove the code shape, not that the stop hook
  or sweep works at runtime.
- `test_refresh_locking_contract.py`'s batch test is a source/AST-level lock
  contract, not contention.

---

## 4. What this copy cannot verify

- **Production**: that `0016`/`0017` are applied, that the backend deployment
  carries `2825f64`/`d3ff523`, or that production is at the claimed revision.
  Those are recorded claims in `MIGRATIONS.txt` and the roadmap; they were not
  re-executed here.
- **PostgreSQL behaviour**: lock contention, the retention sweep against a real
  table, `FOR UPDATE` ordering and the 503-capable transaction.
- **Relay server**: whether its poller actually stops on `request_stop` and what
  its poll interval is. S4-1's phone-side interval gap remains open.
- **Flutter/phone**: Package B, Package E's phone half and F3's labels — no
  `.dart` file is in this working copy.
- **Deployed build**: `dist/` predates `HEAD` (§3.4), so no deployed-build test
  was possible.
- **E-1** (second-device overlap), **E-3** (minimum client version), **E-4**
  (lost refresh response) — documented as open; nothing here closes them.

---

## 5. Register discipline

- Executed here: 26 suites / 432 tests, plus the direct predicate probe in §3.1.
- Changed here: one test fixture (`test_system_status.py`), this document, the
  §12.8 register and the Stage 1/Stage 4 status paragraphs in the roadmap, and
  a correction note in `STAGE4_FIX_DESIGN.md` §"Schema outcome".
- Not changed: no source fix, no migration, no commit, no push, no deployment,
  no production access.
- No item above is a security pass, and §3.3/§3.4 are open repository-hygiene
  items, not code defects.
