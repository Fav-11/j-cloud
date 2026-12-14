# Stage 6 — Final security regression and integration review

**Status: review executed 2026-12-02. No source change, no migration, no deployment,
no production access, no commit.** Three new findings (S6-1 … S6-3) are open and are
recorded here for a go-ahead decision, not fixed. Every claim below was re-read in
this working copy; the suite results are results produced in this environment.

## 0. What was in scope, and the state of the tree

Stage 6's own scope list is: cross-stage interactions and regression testing,
authentication/authorization boundaries, account deletion and revocation, device
identity and ownership, pairing and credential consistency, relay security,
subscription/device-limit enforcement, partial failures and recovery, outstanding
risks, and implemented fixes against the original findings.

The tree at the time of this review:

| Work | Location | State |
|---|---|---|
| Stage 5 identity fixes (S5-1, S5-2) | `server.py`, `online_backend.py`, two test modules, `STAGE5_FIX_DESIGN.md` | **Committed** as `09daf27` |
| Stage 4 fixes (S4-1 … S4-6) | `server.py`, `online_backend.py`, `relay_client.py` (+ uncommitted test edits) | **Working tree only, uncommitted** |
| Stage 4/5 documentation | `STAGE4_FIX_DESIGN.md`, `STAGE4_ACCOUNT_DELETION_LIFECYCLE_FINDINGS.md`, `STAGE5_FIX_DESIGN.md` | Untracked working-tree files |
| Stage 3 (device limit) | schema `0016`/`0017`, `d3ff523` | Committed, applied and deployed earlier |

So this review is mixed-state on purpose: it verifies the committed Stage 5 code and
the uncommitted Stage 4 code together, because that is the combination a build made
from this working copy would ship.

## 1. Method (AGENTS.md §1)

Each finding was re-read at the cited lines rather than trusted from its stage
document; every caller of a changed function was grepped; each fix was checked in the
trust domain it actually runs in; and the two defect claims in §5 were reproduced by
execution, not inferred. What could not be run (PostgreSQL, staging, a real phone or
laptop, the relay server) is stated in §7 rather than designed around.

## 2. The §12.8.1 deferred suites — run, in their own processes

§12.8.1 was an obligation list, not a result list. It is discharged here: every suite
it names was executed on 2026-12-02, each in its own process, and the suites the
Stage 4/5 changes touch were run alongside them.

| Suite | Runner | Result |
|---|---|---|
| `test_relay_session_lifecycle.py` | unittest | **20 passed**, exit 0 |
| `test_recovery_state_machine.py` | unittest | **21 passed**, exit 0 |
| `test_refresh_locking_contract.py` | unittest | **20 passed**, exit 0 |
| `test_device_account_lifecycle.py` | unittest | **25 passed**, exit 0 |
| `test_server_restart.py` | pytest | **14 passed**, exit 0 |
| `test_startup_notification.py` | pytest | **3 passed**, exit 0 |
| `test_trial_activation.py` | unittest | **15 passed**, exit 0 |
| `test_trial_entitlement.py` | unittest | **18 passed**, exit 0 |
| `test_s4_verification.py` | unittest | **8 passed**, exit 0 |
| `test_pairing_identity.py` | unittest | **35 passed**, exit 0 |
| `test_local_renewal.py` | unittest | **14 passed**, exit 0 |
| `test_system_status.py` | unittest | **8 passed**, exit 0 |
| `test_pairing_recovery.py` | unittest | **10 passed**, exit 0 |
| `test_pairing_recovery_client.py` | unittest | **14 passed**, exit 0 |
| `test_relay_join_policy.py` | unittest | **27 passed**, exit 0 |
| `test_require_auth_failures.py` | unittest | **9 passed**, exit 0 |
| `test_connection_stability.py` | pytest | **3 passed**, exit 0 |
| `test_secret_storage.py` | unittest | **10 passed**, exit 0 |
| `test_payment_verification_gate.py` | unittest | **26 passed**, exit 0 |
| `test_recovery_migration_contract.py` | unittest | **20 passed**, exit 0 |
| `test_relay_client_e2e.py` | unittest | **1 passed**, exit 0 |
| `test_relay_e2e_cipher.py` | unittest | **7 passed**, exit 0 |

**328 tests, 25 suites, 0 failures, 0 errors.** `test_server_restart`,
`test_startup_notification` and `test_connection_stability` are pytest-style modules:
under `python -m unittest` they collect nothing and exit 5 ("no tests ran"), which is
a collection artefact and not a failure — they were re-run with `pytest`, which is the
runner that sees them (pytest 9.2.0 in this venv). Recording that distinction matters,
because an exit-5 read as a pass would be wrong and an exit-5 read as a failure would
also be wrong.

**What this does and does not discharge.** It discharges the obligation to *run* the
deferred suites and record their outcome. It does not turn any of them into live
verification: all of these import the modules and drive endpoints with scripted fakes
— no database, no network, no FastAPI startup. The Stage 4 caveat that nothing has
been exercised against PostgreSQL, staging or a real device therefore stands
unchanged.

## 3. Implemented fixes against the original findings

### S4-1 — established relay session survives until the relay's next poll

**Implemented**: `relay_client.py:431` (`_stop_event`), `:443` (`_loop` captured in
`run`), `:445` (`while not self._stop_event.is_set()`), `:475` (`request_stop`),
`:505` (`_apply_stop`), `:1297` (`_ACTIVE_CLIENT`), `:1300` (`stop_relay_client`), and
`server.py:11068-11070` calls it from `_handle_revocation`.

**Verified**: source-level plus the suites above. Two details worth stating precisely
because the design described them slightly differently:

- `_apply_stop` cancels `_active_tasks`, not `_session_tasks`. That is sufficient:
  `relay_client.py:631` adds every session task to **both** sets, so the cancel
  reaches joins in flight and their `finally` blocks close the socket
  (`:647-651`). No leak found.
- The poll wait is now `asyncio.wait_for(self._stop_event.wait(), timeout=...)`
  instead of `asyncio.sleep`, so a revocation ends the wait immediately rather than
  after the current delay.

**Still open, as designed and as reported**: the *phone's* established relay session
is not ended by this — the phone side is the Flutter client, outside this copy — and
the relay server's poll interval is not pinned anywhere here. S4-1 reduces the laptop
side to "immediately" and leaves the phone side bounded only by the relay's 8 h cap.

### S4-2 — the account-deletion notice cannot be read by the deleted account

**Implemented**: `server.py:10934` — when the revocation GET answers 401, the refresh
is attempted, and if the refresh cannot succeed the laptop revokes itself locally with
`kind="token_refresh_refused"`. The discriminator it relies on
(`server.py:6273`, `:6303`, `:6356`):

| Refresh outcome | `_last_refresh_failure` | Treated as revocation? |
|---|---|---|
| 401 / 403 | `(401, n)` / `(403, n)` | **Yes** — intended |
| 429 or other non-200 | `(status, n)` | No |
| transport failure | `(0, 0)` | No |
| no refresh token stored | `None` (early return) | **Yes** — intended |
| **200 with no `token` in the body** | **`None`** | **Yes** — *not* intended → **S6-1** |

**Verified**: the table above was produced by execution, not inferred (§5, S6-1).

### S4-3 — the reason is logged server-side and shown to nobody

**Implemented**: `_handle_revocation(device_id, kind, reason)` (`server.py:11031`)
builds a user-facing sentence in `_revocation_tray_message` (`:11009`) and shows it
with `_notify_tray(...)` (`:11076`); `_check_revocation_events` passes the event's
kind and reason through (`:10994-11006`).

**Verified**: source-level; `test_s4_verification` asserts the call is present in the
handler body. That test is a source-text assertion, so it proves wiring, not a tray
actually showing a toast — `_notify_tray` returns early when no tray icon exists
(`server.py:3487-3488`), which is the normal state in a headless run.

**Deviation from the design, recorded**: the design also said the reason would be
"included in the published status payload so the tray shows why". It is not — nothing
in the status payload carries a revocation reason (grep for `revocation` around the
status functions returns only the log lines and the handler). The toast is shown once
at the moment of revocation; a later UI refresh cannot recover the reason. Not a
security defect, but the design promised two surfaces and delivered one.

### S4-4 — `RELAY_SERVER_SECRET` soft-required

**Implemented**: `/api/v1/health` now reports `"relay": "configured" |
"not_configured"` (`online_backend.py:2761`), and a new opt-in
`RELAY_REQUIRE_SECRET` (`:6952`) raises at import when the secret is missing
(`:6955-6961`). `_require_relay_secret` is untouched and still answers 503.

**Verified**: source-level; the module imports cleanly without the secret in every
suite run above, which is the property the design required (an unconditional
import-time failure would have broken all 25 suites).

**Deviations, recorded**: the design said health would say `ok`/`disabled` (shipped:
`configured`/`not_configured`) and that the strict path would `sys.exit(1)` (shipped:
`RuntimeError`). Both are equivalent for the stated purpose — a process that refuses
to start — and the health key wording only matters to whatever monitors it. No
relaxation of any check.

### S4-5 — `revocation_events` has no retention path

**Implemented**: a best-effort `DELETE ... WHERE revoked_at < CURRENT_TIMESTAMP -
(%s * INTERVAL '1 day')` inside the transaction `device_revocation_check` already
opened, with `REVOCATION_EVENT_RETENTION_DAYS` (default 7, env-tunable) at
`online_backend.py:6985`. The delete is wrapped so a failure is logged and never
blocks the read.

**Verified**: source-level. The SQL was read, not executed: no PostgreSQL instance is
available here, and the statement runs only inside a live transaction.

**Deviation, recorded**: the design proposed `REVOCATION_EVENTS_RETENTION_HOURS = 168`
(hours); the implementation uses days with default 7. Same window.

**Accepted risk, unchanged**: a laptop offline longer than the window loses its
durable reason row. It still detects the revocation through S4-2's refresh-refusal
signal, which needs no row.

### S4-6 — no account-scoped device revocation short of deleting the account

**Implemented**: `POST /api/v1/devices/revoke-batch`
(`online_backend.py:5042`), body `DeviceRevokeBatchRequest` (`:5035`), locking through
`_lock_devices_for_mutation` (`:1616`), one transaction, ownership enforced with 404
for the whole call, deterministic `device_id` ordering, and `already_revoked`
reported separately.

**Verified**: `test_device_account_lifecycle` 25 passed and
`test_refresh_locking_contract` 20 passed (the latter asserts the batch helper locks
the parent account before the device rows and orders by `device_id`).

**Defect found in the failure path → S6-2** (§5). The design's cap was 50; the
implementation caps at 100 (`Field(..., min_length=1, max_length=100)`). Bounded
either way; recorded as a deviation.

### S5-1 / S5-2 — device identity (committed)

**S5-1**: `_is_device_identity` (`server.py:5745`) is applied in
`get_or_create_device_id` (`:5775`, `:5791`) and `get_persisted_device_id`
(`:5823`). A corrupt file is no longer returned; reconciliation supplies the real
token; a bare `laptop-` counts as corrupt.
**S5-2**: `_normalize_device_id` (`online_backend.py:132`) is called at `:4695`,
before any connection is opened.

**Verified**: committed tree extracted alone with `git checkout-index` and run there
(`test_pairing_identity` + `test_device_account_lifecycle`, 60 passed), plus the
mutation checks recorded in `STAGE5_FIX_DESIGN.md`. The new enforcement is
**not** deployed: it lives in the commit and the working copy, so a client running
against the deployed backend still has the old behaviour until a deployment happens.

## 4. Cross-stage interactions checked

1. **Stage 5 empty identity × Stage 4 auto-revoke.** The highest-risk interaction:
   S4-2/S4-3 make a 404 an automatic local revocation, and Stage 5 can now return
   `""` where it previously returned garbage. `_check_revocation_events` refuses to
   ask when the identity is empty (`server.py:10897-10899`, with a comment naming
   exactly this hazard), so an unconfirmable identity cannot disable the laptop.
   **No regression.** The two changes are complementary, not conflicting.
2. **Stage 5 gate × Stage 3 device limit.** The gate runs before `get_db()`
   (`online_backend.py:4695`), so a rejected id performs no SQL and cannot consume a
   Basic laptop slot. `test_malformed_device_id_is_refused_before_any_database_work`
   asserts an empty SQL log, which is the observation that proves it.
3. **Stage 4 batch revoke × Stage 3 limit.** Revocation sets `status='revoked'`, and
   the Basic count filters `status = 'active' AND device_type = 'laptop'`
   (`online_backend.py:4783-4784`, `:5254-5255`), so revoking through the batch path
   frees the slot exactly as single-device revocation does.
4. **Stage 4 relay stop × Stage 5 identity.** `_handle_revocation` now imports
   `stop_relay_client` inside a `try` and logs a failure rather than raising
   (`server.py:11066-11072`), so a relay-module problem cannot break revocation
   handling. Import is lazy, so `server` does not gain a hard dependency on
   `relay_client` at import time.
5. **Stage 2/recovery × Stage 5 gate.** Recovery re-registers through
   `register_with_online_backend` (`server.py:7592`, `:8021`), i.e. through the same
   gate as normal pairing, so a laptop whose stored id the backend rejects fails
   registration in both places rather than succeeding in one. Consistent, but see
   S6-3 for what that means for an id the local predicate wrongly accepts.
6. **Stage 4 refresh signal × Stage 2 refresh locking.** The refusal path reads
   `_last_refresh_failure`, which is written under the refresh lock; the 20-test
   locking suite passes with the new consumer in place.

## 5. New findings from this review

### S6-1 — a successful refresh with no token in the body is treated as revocation

**Harm**: the laptop signs itself out, wipes both online tokens and disables its local
device because the *backend* returned a 200 whose body lacked a `token` — a server or
proxy contract failure, not a revocation. It is the same end state as a real
revocation, triggered by something that may be transient or a deployment bug.

**Evidence**: `server.py:6273` resets `_last_refresh_failure = None`; a 200 with no
`token` returns `False` at `:6329` without recording a failure; `:10934` then treats
`refresh_status is None` as "cannot ever succeed". Executed:

```text
refresh returned: False
_last_refresh_failure: None
=> revocation branch taken: True
```

Only 401/403, or *no stored refresh token at all*, legitimately mean "this can never
succeed"; a malformed 200 does not.

**Smallest fix**: distinguish the two `None` cases where the refresh happens — record
`(-1, 0)` (or any non-zero sentinel) at `:6329` for "200 but no token", and make the
revocation branch require either `refresh_status in (401, 403)` or
`(refresh_status is None and not _online_refresh_token)`. That keeps the "no
refresh token" case (which must revoke) and removes the malformed-200 case.

**Rejected larger alternative**: dropping the `None` case entirely. It would restore
S4-2's dead flow for a laptop with no token at all, which is the case the design
deliberately closed.

**Risk**: low. The sentinel must not be confused with `(0, 0)` (transport), or a 200
with no token would be retried forever; a distinct value keeps `(0, 0)` meaning
"backend unreachable".

**Verification**: a `test_require_auth_failures` / `test_refresh_locking_contract`
style fake-`requests` test for both cases (401 → revoke; 200-without-token → no
revoke, `_last_refresh_failure != None`).

### S6-2 — the batch revoke endpoint raises `UnboundLocalError` where it promises 503

**Harm**: `revoke_devices_batch`'s `except Exception` handler logs `list(owned)` and
raises `HTTPException(503)`; but `owned` is assigned by
`_lock_devices_for_mutation` *inside* the same `try`
(`online_backend.py:5042-5110`). If the lock query itself fails — the common
database-failure mode — `owned` is unbound when the handler runs, so the caller gets a
500/`UnboundLocalError` instead of the documented 503, and the log line that was
supposed to explain the failure raises instead.

**Evidence**: reproduced by calling the endpoint with a connection whose lock query
raises:

```text
raised: UnboundLocalError -> no status_code
```

(expected: `HTTPException` with `status_code == 503`)

**Smallest fix**: initialise `owned: dict = {}` before the `try` (and use
`list(owned)` as now). One line; no behaviour change on the success path.

**Rejected alternative**: catching `UnboundLocalError` — hides the real error and
still loses the 503 contract.

**Risk**: none identified; the 404 path is unaffected because it raises before any
`owned` use and is re-raised by the dedicated `except HTTPException` clause.

**Verification**: a test with a failing `execute` asserting `HTTPException(503)` and
that `rollback()` was called. No such test exists today — the batch endpoint is
covered only by a source-level lock-order assertion.

### S6-3 — the local and backend predicates disagree, so some ids are trusted locally and refused forever

**Harm**: `_is_device_identity` accepts any non-empty suffix and any length;
`_normalize_device_id` requires an ASCII-alphanumeric suffix of total length ≤ 64.
An id in the gap is accepted by the laptop (so it is never reconciled or re-minted)
but rejected by the backend with 400, so registration and recovery fail on every
attempt with no self-repair path.

**Evidence**: both functions called directly in one process. Five mismatches
measured, for example:

| id | local | backend |
|---|---|---|
| `laptop-a_b` | accept | 400 |
| `laptop-a.b` | accept | 400 |
| `laptop-` + 59 × `a` (66 chars) | accept | 400 |

(`phone-…` ids also differ, but the local predicate is deliberately laptop-only — a
laptop never holds a phone id — so that is not counted as a defect.)

**Likelihood**: low. Every minting path produces `laptop-<8 hex>`, and every id used
by the suites (`laptop-stable`, `laptop-abc12345`, `laptop-recovered1`, …) passes
both. The harm requires a stored file that is plausible-looking but not alphanumeric
— e.g. a truncated or editor-mangled copy.

**Smallest fix**: make the local predicate mirror the backend's rule (ASCII
alphanumeric suffix, total length ≤ 64) so such a value is treated as corrupt and
reconciled/re-minted. This is a three-line change to `server.py:5745` plus updating
`STAGE5_FIX_DESIGN.md` §2, which currently argues for *not* checking the charset.

**Rejected alternative**: relaxing the backend to accept anything the laptop accepts.
That would reopen S5-2 — the backend gate is the one that protects `devices` rows.

**Risk**: an id that fails the tightened local rule is re-minted, which is exactly
what happens today for `garbage-…`; the only behaviour change is that a
plausible-but-invalid id now repairs itself instead of wedging.

## 6. Deviations from the Stage 4 design, collected

| Design said | Shipped | Effect |
|---|---|---|
| Health `relay: ok` / `disabled` | `configured` / `not_configured` | Cosmetic; monitors must match the shipped key |
| Strict mode calls `sys.exit(1)` | raises `RuntimeError` | Same: the process refuses to start |
| Batch cap 50 | cap 100 | Still bounded; transaction a little larger |
| Reason in the tray **and** the status payload | tray toast only | Reason not recoverable after the toast |
| Retention in hours (168) | days (7) | Same window |

None of these weakens a check. They are recorded so the stage documents and the code
agree the next time someone reads them.

## 7. Outstanding risks and what could not be verified here

- **Not run here, and not implied by any pass above**: PostgreSQL (so the deletion
  transaction, the retention `DELETE`, and the batch endpoint's SQL are unexecuted),
  staging, a real phone/laptop pairing, the relay server, the deployed FastAPI Cloud
  service, and any Flutter client behaviour. Every suite above uses fakes.
- **S4-1's phone-side gap stays open**: nothing in this copy ends the phone's
  established relay session; the bound remains the relay's own 8 h cap.
- **S4-5 pruning vs a long-offline laptop** stays accepted, with S4-2 as the fallback
  detection path.
- **S5-2 is not deployed.** The backend in production still accepts a malformed
  `device_id` until a deployment carries `09daf27`.
- **The Stage 4 fixes are not committed**, so a build from HEAD lacks S4-1 … S4-6
  entirely; `test_s4_verification` passes only because it reads the working tree.
- **Stage 1 and Stage 2 remain "completed — reported, not independently verified"**
  in the roadmap. This review did not re-open them; it only ran their suites
  (`test_pairing_identity`, `test_pairing_recovery*`, `test_refresh_locking_contract`)
  and found them green.

## 8. What this needs from the owner

1. Go-ahead to fix **S6-1**, **S6-2** and **S6-3** as described (three small changes
   plus tests), or a decision to accept any of them as a documented risk.
2. Whether the **Stage 4 fixes** should be committed as their own focused commit (the
   same hunk-level split used for `09daf27`), since Stage 6's evidence currently
   depends on uncommitted code.
3. Whether the roadmap should now record Stage 5 as implemented/committed and Stage 6
   as review-executed with three open findings. It has been updated in this working
   tree to say exactly that, and nothing else.

No code has been changed for S6-1 … S6-3. No finding is closed by this document.

> **Superseded for S6-1 by §9 (2026-12-11).**

## 9. S6-1 revision (2026-12-11) — "no refresh token" is not a revocation

S6-1 originally kept one inference: a 401 from the revocation check plus no refresh
token at all means the grant is gone, so revoke. Runtime evidence shows that state is
not proof of revocation, and acting on it destroys a valid pairing.

**Evidence.** Laptop log (local time, UTC+1) against the relay journal (UTC):

```
09:42:36.996  Online user token restored successfully.
09:42:37.605  Revocation check: access token refused and the refresh cannot
              succeed (status=None) for device_id=laptop-afa2e6ff
09:42:37.610  Online user token saved successfully.
09:42:37.615  Online refresh token saved successfully.
09:42:37.650  Disabled local device and cleared sessions for device_id=laptop-afa2e6ff
09:42:37.658  Revocation detected on startup, presence heartbeat not started
09:42:37.673  Relay client stopped.
09:43:52      Check-code pairing started (device registered 09:44:08, reactivated 09:44:38)
```

The refresh token was written **ten milliseconds** after the decision. `_handle_revocation`
(`server.py:13379`) had already wiped both tokens, set `is_active = False`, deleted every
`SessionModel` row for the device and stopped the relay client. The relay then stayed
stopped for the rest of the session: the phone authenticated eleven times between 08:47
and 08:58 UTC and every attempt ended `reject reason=pairing_timeout`, because no
`AUDIT auth role=laptop` line exists after 2026-12-10 21:17:34 UTC.

**Mechanism, with file:line.**

- `server.py:13285` (pre-change) revoked when
  `refresh_status in (401, 403) or (refresh_status is None and not _online_refresh_token)`.
- `refresh_status` was `None` rather than a status because
  `_refresh_online_access_token_locked` resets `_last_refresh_failure = None`
  (`server.py:7311`) and the no-token early return (`server.py:7313`) records nothing.
  So `None` meant "we never presented a credential", which the code read as permanent.
- Nothing loaded the refresh token at startup: `load_online_refresh_token`
  (`server.py:3613`) is called only at `server.py:6035` and `server.py:8246`, while
  startup calls only `load_online_user_token` (`server.py:3582`).

**Fix as implemented.**

1. `_check_revocation_events` loads the stored refresh token before judging it, so a
   token on disk is presented instead of counted as missing.
2. Revocation now requires a real refusal: `refresh_status in (401, 403)`, a 404
   device-not-found, or `revoked: true`. Holding no renewable credential logs and
   returns `False`.
3. The stale comments that described "no token" as a permanent refusal were corrected.

**Why this does not weaken the revocation domain.** `_check_revocation_events` is
laptop-local. The relay enforces independently on every frame
(`relay/connection.py:178`, `:192`, `relay/transport.py:97-99`, `:220`), so a laptop
that under-revokes gains no relay access; and a laptop holding no valid access token
cannot poll for sessions, mint a relay token or join one. Genuine signals are unchanged.

**Verification, run in this environment.**

- `test_s6_regression_fixes.py`: **12 passed** — the rewritten
  `test_no_renewable_credential_does_not_revoke`, the new
  `test_refresh_token_on_disk_is_used_before_deciding`, and the characterization guards
  `test_device_not_found_still_revokes` and `test_revoked_answer_still_revokes`.
- Token/revocation suites (`test_s4_verification`, `test_local_renewal`,
  `test_pairing_recovery`, `test_refresh_locking_contract`,
  `test_require_auth_failures`): **67 passed**.
- All 36 `test_*.py` files run **individually**: no failures. Running the tree in one
  pytest process fails collection with `psycopg_c.pq` attribute errors before any test
  executes — a pre-existing cross-file import interaction, not this change, and the
  reason the per-file run is the meaningful one.

**Not verified here.** No live 401 against the deployed backend (needs a genuinely
expired token), no relaunch of the running `JCloudServer.exe`, no real phone pairing.
The startup race is reproduced only with mocks.

**Still open, deliberately not fixed here.** A *genuine* revocation followed by a
legitimate re-pair leaves the relay client stopped until the app restarts:
`start_relay_client` needs a running loop (`asyncio.ensure_future`,
`relay_client.py:1359`) and its only call site is the async runner (`server.py:14674`),
while the reactivation path (`server.py:2257`) is a sync threadpool function with no
loop. A correct restart needs loop capture plus an idempotent
`ensure_relay_client_started()` — a separate lifecycle change, proposed `relay_client.py`
work and not implemented.
