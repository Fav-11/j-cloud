# Recovery implementation report

Recorded 2026-11-28. Written after the two work items the owner authorised for
this turn: the Item zero second-copy bundle (roadmap item 3) and the Package E
refresh-locking contract run.

## What was executed

### 1. Item zero second-copy bundle — DONE, verified

Artifacts live in [staging/item_zero/](staging/item_zero) (uncommitted, and
`staging/` is git-ignored, so nothing was staged):

| Artifact | Size | Content |
|---|---|---|
| `item_zero_backend.bundle` | 1 057 227 B | Backend repo, full history to `bab6d35`, containing `1dba72f` |
| `item_zero_backend.patch` | 642 790 B | `1dba72f` alone (9 213 insertions) |
| `item_zero_backend.paths.txt` | 324 B | Path list for `1dba72f` |
| `phone-item-zero.2f45a6c.bundle` | 1 105 384 B | Phone repo, full history to `d166b44`, containing `2f45a6c` |
| `phone-item-zero.2f45a6c.patch` | 101 623 B | `2f45a6c` alone (2 129 insertions, 188 deletions) |
| `phone-item-zero.2f45a6c.paths.txt` | — | Path list for `2f45a6c` |
| `CHECKSUMS.sha256` | — | SHA-256 of all six artifacts above |
| `README.md` | — | Restore/verification instructions for the owner |

Verification actually run, not assumed:

- `sha256sum` produced the four digests in `CHECKSUMS.sha256` from the written
  files themselves.
- `git bundle verify` on **both** bundles in fresh empty clones: each reports
  "The bundle records a complete history" and is okay. So either change set can
  be restored on a machine that has never seen this repository, without needing
  this one to stay alive.
- Backend tip `bab6d356bf72269ce174fb24e50d53901ee1c9ec`; phone tip
  `d166b448a548aac3744553184ebee27e4317ebaf`. Both match the local `HEAD`s.
- Phone change set is 8 files: `MainActivity.kt`, `recovery_models.dart`,
  `pairing_screen.dart`, `root_shell.dart`, `api_service.dart`,
  `network_prefix_service.dart`, `pairing_recovery.dart`,
  `test/pairing_recovery_test.dart`.

**Owner action remaining (item 3):** copy `staging/item_zero/` off this machine
and re-run `sha256sum -c CHECKSUMS.sha256` there. Nothing in these bundles
contains Supabase credentials, the disposable cluster's data, or the
working-tree changes that are yours (`.gitignore`,
`UNSIGNED_INSTALLER_LIMITATIONS.md`, `build_desktop.ps1`,
`jcloud_push_b1.py`, `server.py`) — those were deliberately excluded.

### 2. Package E refresh-locking contract — RUN, all green

`venv-backend/Scripts/python.exe -m unittest test_refresh_locking_contract -v`

- **14 tests, 0 failures, 0 errors, 0 skipped**, 11.862 s, exit 0 ("OK").
- This is the E-4 Option B contract: fail-closed reuse detection with **no**
  replay/recovery cache. Covered, among others:
  - `test_phone_refresh_reuse_still_revokes_only_its_family` — reuse still
    revokes its own family and commits once, 401, no `UPDATE refresh_tokens`
    on the reuse path. This is the concrete evidence that Option B is intact.
  - `test_refresh_locks_before_locked_reread_and_rotation`,
    `test_refresh_executes_locked_reread_and_single_rotation_commit`,
    `test_refresh_rotation_failure_is_not_reported_as_success` — lock order and
    the "a failed rotation is never reported as success" boundary.
  - `test_phone_refresh_rotation_preserves_response_and_lock_order`,
    `test_phone_refresh_locks_user_before_phone_session`.
  - `test_guard_detects_a_future_direct_writer`,
    `test_no_unregistered_or_inverted_token_device_writer`,
    `test_registration_advisory_then_user_then_upsert` — the AST guards that
    stop a future writer from inverting lock order.
- The one traceback printed in the log (`RuntimeError: deadlock`) is the
  injected fault for the rotation-failure test and is expected output, not a
  failure; the test asserted around it and reported `ok`.

Adjacent regression run, same interpreter:
`python -m unittest test_pairing_recovery_client -v` — **10 tests, OK**, exit 0
(0.027 s). Covers that a state-changing recovery call is never repeated, a
connection error is `unknown` and single-attempt, 404/501 mean unsupported,
500 is not downgraded, the recovery payload is trimmed and bounded, and the step
catalogue still matches the approved order.

**Limitations, stated plainly.** Both files are local SQL/AST and mocked
checks, as their own docstring says: they do not access PostgreSQL and do not
prove real lock contention, foreign-key behaviour, deadlock detection or
transaction isolation. Real contention was measured separately on the staging
cluster (17/17). Package E's *implementation* authorisation (item 7) is still
outstanding — these runs verify the current contract holds, they are not a
claim that a Step 6 feature was built.

## Decisions still with the owner

| # | Item | State after this turn |
|---|---|---|
| 1 | Android phone attached | You said you will connect one — pending on your side |
| 2 | Staging services on the LAN | Pending |
| 4 | Deploy laptop build with Package A + C, and Package B | Pending |
| 5 | Production migration approval (0014/0015), read-before-migrate | Pending |
| 6 | Confirm 24-hour production attempt lifetime | Pending |
| 7 | Package E implementation authorisation | Pending |
| 8 | Teardown of cluster / staging backend / laptop instances / `staging/` / Supabase project | Pending, defers behind the phone steps |
| 9 | Teardown trigger | Left deferred, no cost |

Items 1 and 2 gate the only remaining Package D evidence; everything else can
be granted independently whenever you wish.

## Nothing destructiveNo commit, push, deploy, migration or deletion was performed. The bundles are
new untracked files. The disposable cluster on `127.0.0.1:5544`, the local
online backend on `127.0.0.1:9123`, both laptop staging instances and the
throwaway Supabase project are all still exactly as they were.

## 2026-11-29 — the five open items worked

All five items below were authorized. Results, including what is still not
done, are recorded here rather than implied.

| # | Item | Result |
|---|---|---|
| 1 | Package D verification | Phone `ZPSW8LAULVFEEAO7` is attached. Pinned-TLS LAN pairing measured twice at `https://10.205.177.210:8443` from `10.205.177.62` (codes `546507`, `387745`), device registered, pairing saved. Two launch defects fixed: the laptop launcher now refuses an occupied port (exit 2), and the backend launcher gained `PKGD_BACKEND_HOST`/`PKGD_BACKEND_PORT` for a LAN bind, with the same guard. **§4 F group now executed:** pinned LAN Resume with ticket delivery completed steps 1–9 and erased the attempt; an attempt survived a backend kill across its 60 s window; expiry returns `state:none` on the phone lookup, 410 on resume, and does not block a new attempt. The run also found and fixed a Resume blocker — an abandoned resume ticket was never retired, so every retry was refused 409 or would hit the one-active-ticket index (fix in `online_backend.py`, three tests, `test_recovery_state_machine` 21/21). **Still not done:** the on-device expiry prompt (this build's connect rows do not open the pairing screen and its landscape layout clips the actions) and the phone-side Resume timeout, which abandons a Resume the server completes. |
| 2 | Package E (Recovery Step 6) | Implemented as authorized: verification and documentation only, E-4 Option B. Four new tests in `test_refresh_locking_contract.py` (one attempt per call; concurrent callers share one rotation; transient failure keeps the unspent token; lost success ends in reuse refusal with the token deleted and no replay). The E-4 limitation is now stated in `PAIRING_COMPATIBILITY_ROLLOUT.md` §5/$6 and `RECOVERY_IMPLEMENTATION_PLAN.md` §17.9. No source change, no replay cache. Committed 2026-11-30 as `50b2838` (tests plus `MIGRATIONS.txt` and §17.9). |
| 3 | Deployment | **Production migration applied and verified.** Read-before: 0013, no `jcloud_recovery` schema, pg_net present. `jcloud_migrate.ps1 upgrade` took backup `jcloud_2026-11-29_2109.dump` and applied 0013 → 0014 → 0015 (exit 0). After: 0015, four `jcloud_recovery` tables all `rls=true` with zero anon/authenticated grants, `relay_sessions` and `relay_tokens` now `rls=true`. Installer rebuilt from this commit: `JCloudServer-Setup.exe`, SHA-256 `aae0e91d…4c99`, whose frozen exe passed the smoke harness (`SMOKE_OK`). **Not done:** installing it. The running staging laptop holds TCP 8443, so installing and letting the app autostart now would collide with the verification stack. |
| 4 | Second-copy confirmation | `sha256sum -c CHECKSUMS.sha256` passes for all four artifacts, and both bundles verify in fresh empty repositories ("The bundle records a complete history"). **Not done:** copying `staging/item_zero/` off this machine — that needs a destination you supply (USB drive, another machine, cloud folder). |
| 5 | Owner inputs | Attempt lifetime confirmed: `RECOVERY_ATTEMPT_TTL` is 24 h with no production override; only a `JCLOUD_ENV=staging` process may shorten it within 60 s…24 h. E-3 parameters remain undeterminable until a released build sends `client_version`; recording a number now would gate on a field no client sends. Teardown stays deferred because §4 F still needs the throwaway project and the staging stack. |

**Full suite:** `python -m unittest discover -p "test_*.py"` — **370 tests, OK, exit 0** (366 before, plus the four Package E tests). The same suite is **373 tests, OK, exit 0** after the three ticket-retirement tests added on 2026-11-30 (`ca8f76d`); no source changed after that run.

**What still blocks a completion claim:** installing the rebuilt laptop on a machine where the busy contract can be exercised with two clients, and the off-machine copy. The three §4 F device checks ran on 2026-11-29/30; see below for what the phone run did and did not prove.

## 2026-11-30 — the §4 F phone group executed

The phone group ran against the staging stack (backend on `0.0.0.0:9123`, laptop on
`https://10.205.177.210:8443`) with the 60-second attempt lifetime only for the
expiry steps. Full detail is in `PACKAGE_D_STAGING_PLAN.md`; the outcome:

- **Pinned LAN Resume:** the phone's Resume returned 200, the laptop claimed the
ticket and completed steps 1–5; a step-6 401 (an access token an hour past issue)
left the attempt pending. Retrying was refused 409 because an abandoned resume
ticket was never retired — fixed in `online_backend.py` with three regression
tests. After the fix, the next Resume completed steps 5–9 and erased the attempt.
- **Interrupted-attempt survival:** killing the backend the instant the row
  appeared left the attempt pending with its window intact through the restart.
- **Expiry:** `attempts/current` returns `{"state":"none"}`, resume returns 410,
  and a new attempt is accepted with the expired row retired.
- **Not proven on the device:** the absence of a Resume prompt after expiry. The
  debug build's connect rows do not open the pairing screen, its landscape layout
  clips the actions (66 px overflow), and the app used a different phone identity
  for the lookup than the interrupted row carries. The phone-side Resume timeout
  is also shorter than the server work: the app reported "could not reach your
  laptop" for a Resume the account completed about six seconds later. These are
  app-repository items; no phone source exists here.

The ticket-retirement fix and its three tests are **committed** as `ca8f76d`
(2026-11-30), and the four Package E refresh-contract tests as `50b2838`. The
tracked working tree is clean; nothing from these runs is still sitting uncommitted
in it. The §4 F raw evidence stays in the git-ignored `staging/` tree by design,
and the outstanding items are not commits — the rebuilt laptop is not installed,
and the on-device prompt and the phone's Resume timeout are app-repository
defects.
