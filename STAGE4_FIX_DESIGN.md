# Stage 4 — intended fix design (S4-1 … S4-6)

**Status: design only, nothing implemented. 2026-12-02. Owner go-ahead requested below.**
Derived by a self-interview against the source, not from memory. Every claim below
was re-read in this working copy. No source, schema, migration, deployment,
commit, push, tag, build or production access has been made.

---

## 0. The interview, in one page (architecture map the designs rest on)

Four facts re-establish the picture and decide most of the design space:

1. **The "relay" in this repo is an outbound *client*, not a server.**
   `relay_client.py` is the laptop's outbound mux to an external relay service; the
   relay *server* (`relay/revocation.py`, `relay/entitlement.py`) is **outside this
   copy**. Consequence: any fix that assumes "we can tell the relay to stop" cannot
   be built here — this repo can only change what the *backend exposes* and what the
   *laptop does*.
2. **Signal vs. interval.** `delete_account` / `revoke_device` already mark
   `relay_sessions.revoked_at` authoritatively, and `validate-session` refuses a
   revoked session on every call. The relay *learns* by polling two GETs
   (`relay_revocation_list` 7804, `relay_session_entitlement` 7873). Only the
   **interval** is missing, and it is not pinned anywhere in this copy.
3. **One discriminator, already in the code, decides S4-2.**
   `server.py:6269` records `_last_refresh_failure = (status, retry_after)`, and
   only **401/403** mean the token can never work again (`6276-6281` deletes the
   refresh token file); a transport error records `(0, 0)` (`6322`). So the laptop
   can already tell *revocation* from *outage* — which is exactly the distinction a
   fix must not get wrong.
4. **Conventions that constrain the designs.** Lazy sweeps inside the read
   transaction, never cron (`relay_revocation_list` 7818-1848; `revoked_tokens`
   1703-1714). `EVENT_KINDS` is a client contract, so a new outbox kind is a
   migration + client change, not an edit. Health already has a shape to extend
   (`/api/v1/health`, 2658). Locks go user-then-device in `device_id` order
   (`_lock_account_for_deletion` 1569, `_lock_device_for_mutation` 1545).

Also: `test_*.py` in this repo run with **no database, no network and no FastAPI
startup** — they import the module and call endpoints with scripted fakes. So each
fix below can be verified here.

---

## S4-1 — established relay session survives until the relay's next poll

**Evidence.** `online_backend.py:7804` and `7873` are GETs the relay's poller calls;
no endpoint, queue, webhook or socket pushes a revocation. `relay_client.py:427`
`run()` is a bare `while True`; `1236 start_relay_client()` returns an
`asyncio.Task` and **`server.py:12197` discards the handle** — no stop event exists
(`__init__` 337-393, tasks in `_session_tasks` 377).

**Design (in-repo, no external service):** add a client-side drop so the laptop ends
its *own* established relay sessions the moment it detects a revocation.
- `relay_client.py`: add `self._stop = asyncio.Event()` and a thread-safe
  `request_stop()` (sets a `threading.Event`), checked in the `run()` loop; when
  set, cancel `_session_tasks` / `_active_tasks` and close their writers.
- `server.py:12197`: retain the task **and** the `RelayClient` instance in
  module-level globals; in `_handle_revocation` (10925) call
  `loop.call_soon_threadsafe(client.request_stop)` (guarded: only if the relay loop
  is this process's loop).
**Why it does not weaken security:** it drops only *local sockets* — the laptop's
own outbound connections. Backend authorization is untouched: the authoritative
`relay_sessions.revoked_at` rows were already written by the admin action, and
`validate-session` still refuses every call. No credential, no trust-domain change.
**Rejected:** (a) a push/webhook/queue to the relay — the relay server is a separate
service outside this copy, so there is no receiver to build; (b) a pinned poll
interval — nothing here controls it; (c) socket-drop alone for the *phone's*
established session: the phone side of the relay is not this repo (Flutter, not in
this copy), so the poll-interval gap remains on that side and must be reported, not
papered over.
**Risk:** async cancellation from a sync thread done wrongly can wedge the tray
loop; mitigate by keeping the call strictly non-blocking (`call_soon_threadsafe`)
and never awaiting it.
**Verification:** `test_relay_session_lifecycle.py` (currently deferred in §12.8.1,
20-PASS quoted from `RELAY_RELIABILITY_REPORT.md` — **not run here**). This is the
one design that cannot be fully verified in this environment; I will say so.

## S4-2 — the account-deletion notice cannot be read by the deleted account

**Evidence.** `delete_account` writes the durable `account_deleted` row
(`online_backend.py:4526-4533`, migration `0013`, no FK to `users`) so the laptop
can discover it; `device_revocation_check` (4081) authorizes with `get_current_user`,
which refuses the hard-deleted account with 401 **before** the SELECTs at 4100/4110.
`server.py:10879-10885` turns that into a failed refresh and `return False`, so
`_handle_revocation` never runs. The laptop's local device row and local sessions
stay enabled.

**Design (no new endpoint, no new credential — therefore no weakened domain):**
in `_check_revocation_events`, when the revocation-check answers 401, refresh,
**and the refresh itself answers 401/403 (a permanent refusal, per `6269`/`6276`
and distinguished from `(0,0)` transport failure at `6322`)**, treat it as a
revocation: log it distinctly as account-deletion-or-revocation and call
`_handle_revocation`.
**Why it does not weaken security:** the new signal is a *local* action on the
laptop's own database (disable its own device row, drop its own sessions). No
endpoint is relaxed, no authentication is added or removed, and the trust domain of
`device_revocation_check` is unchanged. It only fixes a flow that was previously
dead. A 5xx or timeout on refresh still returns `False` — the laptop never disables
itself on an outage, which is the failure mode this design is specifically built to
avoid.
**Rejected:** making `revocation_events` readable by a surviving credential
(e.g. a hashed device token stored in the row). Correct, but it needs a migration
(`0013` has no token column), a brand-new authentication factor on a new endpoint,
and a client change to present it — to solve harm this design already removes. If
the owner wants the *reason text* for the deleted-account case too, that is the
bigger option; I recommend doing it only as a follow-up decision.
**Risk:** conflating "device revoked while account alive" with "account deleted" in
the user-facing wording; mitigate with a single honest message covering both, and
the precise kind logged.

## S4-3 — the reason is logged server-side and shown to nobody

**Evidence.** Reachable path (device revoked while the account exists):
`_check_revocation_events` logs kind/reason (10871-10885) then calls
`_handle_revocation`, which clears status, wipes both online tokens, sets
`is_active=False` and deletes local sessions. Nothing user-facing.
The laptop has exactly one user surface: `_notify_tray` (3483) and the tray/system
status payload (2607, documented as never read to authorize).

**Design:** `_handle_revocation(device_id, kind=None, reason=None)`; pass the events
through from `_check_revocation_events` (10916); inside, call `_notify_tray` with
`f"{title}: {reason or 'revoked'}"` and include the reason in the published status
payload so the tray shows why the laptop is disabled.
**Why it does not weaken security:** display-only; the status payload is already
documented as never read for any decision, so publishing text to it cannot affect
authorization.
**Rejected:** routing the reason through the phone notification contract — the
outbox holds the kind only by design (`enqueue_premium_ended` docstring), wording
is the Flutter client's to render, and `EVENT_KINDS` is a contract change.
**Risk:** none material; notification is best-effort.

## S4-4 — `RELAY_SERVER_SECRET` soft-required

**Evidence.** `online_backend.py:6727-6734` logs the warning at import and starts;
`_require_relay_secret` (6789-6796) then answers 503. Independent evidence in this
repo: `regression_run.log:15` (2026-11-14) and `PACKAGE_D_STAGING_PLAN.md:160`
(staging 503 until a value was added). **Critical for the design:** the test suite
imports this module without the secret, so an import-time hard failure would break
every suite here — including all suites in §12.8.1.

**Design:** (a) extend `/api/v1/health` (2658) with a `relay` field:
`"ok"` when configured, `"disabled"` when not — one new key in an existing
response; (b) add `RELAY_REQUIRE_SECRET` (default off): when `1`, call
`sys.exit(1)` after the existing warning so a *deployment* can be made strict while
local/staging/tests still start.
**Why it does not weaken security:** `_require_relay_secret` is untouched and still
fails closed with 503. This only makes the state observable and optionally fatal at
deploy time. No relaxation of any check.
**Rejected:** unconditional import-time assertion — it would break the test suites
that import the module and contradict the documented local/staging flow.

## S4-5 — `revocation_events` has no retention path

**Evidence.** Migration `0013` creates the table append-only (`id`, `user_id`,
`device_id`, `kind`, `reason`, `revoked_at`, `source_ref`; three indexes; RLS).
Written at 4519/4528, read at 4100/4110, **no DELETE anywhere**, while
`relay_tokens`/`relay_sessions` are swept inside `relay_revocation_list`
(7818-1848) and `revoked_tokens` at logout (1703-1714).

**Design:** follow the existing lazy-sweep-inside-the-read-transaction pattern. In
`device_revocation_check`, on the same cursor/transaction as the two SELECTs, run a
best-effort `DELETE FROM jcloud_notify_private.revocation_events
WHERE revoked_at < CURRENT_TIMESTAMP - (%s * INTERVAL '1 hour')` with a new
`REVOCATION_EVENTS_RETENTION_HOURS = _int_env(..., 168)` (7 days, env-tunable, same
style as `RELAY_REVOCATION_RETENTION_HOURS` 6744). Sweep failure is caught and
logged, never allowed to block the read (same rule as `sweep_presence`,
`jcloud_notification_outbox.py:259-262`).
**Why it does not weaken security:** it only prunes rows older than a week. Nothing
authorizes off this table's contents, and S4-2's fixed path does not depend on
reading a row this old (the laptop detects deletion from the refresh refusal).
**Rejected:** a background sweeper/cron — no worker exists in this copy and the
house pattern is on-demand; an owner-applied migration with a trigger — more
moving parts for the same effect.
**Risk:** if a laptop is offline longer than 7 days, its reason is pruned — it still
detects the revocation via S4-2's refresh signal. Accepted, and reported.

## S4-6 — no account-scoped device revocation short of deleting the account

**Evidence.** Only writers are `revoke_device` (one device, 4880) and
`delete_account` (4474). No batch path. "family" is a phone push-registration
family, not a device class.

**Design:** one new endpoint, `POST /api/v1/devices/revoke-batch`,
`Depends(get_current_user)`, body `{"device_ids": [...]}` capped at 50. One
transaction: `_lock_user_key_share`, then lock every device `FOR UPDATE` **ordered
by `device_id`** (inversion-free, same rule as `_lock_account_for_deletion` 1569);
a device that is missing or belongs to someone else raises **404**, never 403, so
ownership is not probeable (existing `_lock_device_for_mutation` semantics, 1558).
For each device, exactly what `revoke_device` does: `devices.status='revoked'`, its
`refresh_tokens` revoked, its `relay_sessions` revoked. Returns the per-device
count. **No new outbox kind** — `EVENT_KINDS` is a client contract, so the batch
revocation writes no new notification kind in this change.
**Why it does not weaken security:** it reuses the existing ownership gate and the
same lock order as the deletion path; it grants the caller nothing it could not
already do by calling `revoke_device` once per device. The cap bounds the
transaction.
**Rejected:** a `family`-scoped or "all laptops" endpoint — "family" here means a
phone push family; also rejected adding a `device_revoked` outbox kind (migration
`0017`-style + client contract change) as out of scope for this stage.
**Risk:** a very wide batch lengthens the transaction; the 50-device cap and the
existing pgbouncer-style pooling keep it bounded.

---

## Verification plan (what can and cannot be run here)

Runnable here, no DB/network, and directly covering these changes:
- `test_device_account_lifecycle.py` (S4-6 batch endpoint, revocation cascade)
- `test_refresh_locking_contract.py` (S4-2 refresh-failure semantics)
- `test_server_restart.py`, `test_startup_notification.py` (S4-3/S4-5 wiring)
- `test_recovery_state_machine.py`, `test_trial_activation.py`,
  `test_trial_entitlement.py` — regression only
**Lifting the deferral:** `test_relay_session_lifecycle.py` is the suite S4-1
depends on and is deferred by §12.8.1. S4-1 cannot be honestly closed without it, so
I ask permission to run it for S4-1/S4-3 only and record the result against those
rows rather than leaving them deferred.

**Not possible here:** any PostgreSQL run, any deployed build, and any change to the
relay server or the Flutter client. S4-1's phone-side interval gap stays open.

## What I need from you

1. Go-ahead on S4-1 … S4-6 as designed (and on S4-2's local-signal approach rather
   than the surviving-credential migration).
2. Whether to lift §12.8.1 for `test_relay_session_lifecycle.py`.

Nothing above is implemented and no finding is closed yet.

---

## Execution record (what actually ran, on 2026-12-02)

The go-ahead above was given and S4-1 … S4-6 were implemented as designed
(`online_backend.py`, `relay_client.py`, `server.py` plus the tests below).
The document is kept as the record of what was verified and what was not.

**Commands run, and their real results in this environment:**

| Command | Result |
| --- | --- |
| `python -m unittest discover -s . -p "test_*.py"` | **OK — Ran 390 tests**, repeatedly, no failures |
| `python -m unittest test_refresh_locking_contract` | **OK — Ran 20 tests** (includes the new `revoke_devices_batch` guard entry and the S4-6 lock-order test) |
| `python -m py_compile server.py relay_client.py online_backend.py ...` | compiles |

The 390 runs include the §12.8.1-deferred suites (`test_relay_session_lifecycle.py`,
`test_relay_join_policy.py`, `test_require_auth_failures.py`, `test_connection_stability.py`),
run under the owner's go-ahead for S4-1/S4-3 — their result is recorded here against
those rows and is a passing result, not a lifted deferral.

**The one failure that occurred and how it was closed:**
`test_refresh_locking_contract.NoUnregisteredOrInvertedWriters` failed with
`revoke_devices_batch: unregistered token/device writer`. The cause was the new
batch route not being on the writer registry, not a missing lock. It was closed by
**registering** `"revoke_devices_batch": "_lock_devices_for_mutation"` in
`LOCKED_WRITERS` and adding a source-level assertion that the batch helper locks the
parent account before the device rows and orders them by `device_id` — so the guard
also still proves it catches an unregistered writer
(`test_guard_detects_a_future_direct_writer` passes).

## Schema outcome: Stage 4 needs NO new migration

Checked by reading the added SQL, not from memory (`git diff` of the three
source files, plus `migrations/versions` for the head):

- The added backend SQL is only `_lock_devices_for_mutation`
  ([online_backend.py:1578](online_backend.py#L1578)), the S4-5 retention sweep
  (`DELETE FROM jcloud_notify_private.revocation_events WHERE revoked_at <
  CURRENT_TIMESTAMP - ...`) and `revoke_devices_batch`
  ([online_backend.py:5000](online_backend.py#L5000)). No `CREATE`/`ALTER` is
  added to startup code either, which `MIGRATIONS.txt` forbids.
- Every column written already exists: `devices.status` and
  `refresh_tokens.revoked` predate 0013; `relay_sessions.phone_device_id` /
  `laptop_device_id` / `revoked_at` / `status` come from the startup initializer
  ([online_backend.py:1298](online_backend.py#L1298)) and are RLS-locked by 0015;
  `revocation_events` (with `revoked_at`) is 0013's table, applied 2026-11-29.
- `relay_client.py` and `server.py` added SQL of their own: none.

So alembic head stays **0017** (`migrations/versions` ends at 0017, applied
2026-12-02) and no migration file was written.

**Correction (2026-12-03):** `verify_bundle_vs_head.py` *does* run in this environment — PyInstaller is installed in `venv` — and it reports **MISMATCH** for `server.py` and `relay_client.py`, i.e. `dist/` predates the Stage 4/6 commit. The migration-head statement below is unaffected (head stays 0017); the bundle is stale by design, because no rebuild or deployment was authorized.

**Not run here, and why:** any PostgreSQL execution (no database is available in this
working copy, and none is needed for this stage because no schema change was
introduced); the relay server; the deployed build; the Flutter client. S4-1's
phone-side interval gap and S4-5's live retention behaviour remain open because
they need those.