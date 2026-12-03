## Stage 3 — Basic-plan device-limit enforcement

**Status: investigation complete, and the E-6 remediation (Option A plus C's notification, decided by the owner 2026-12-01) is APPLIED and verified — see §6.** Migrations `0016`/`0017` ran on production (read-only verified at head `0017` on 2026-12-02) and the backend change set is committed (`d3ff523`); the Flutter client declares `device_type: "phone"` on registration. An end-to-end downgrade run on disposable PostgreSQL 17 (16/16 checks) then found and fixed a remaining false 403 for phone activation under Basic (F1-C, below). The findings below record the state as investigated, before the remediation. F1, F1-C and F2 are remediated and database-verified in §6; F1-B's message correction and F3's labelling correction are in source. The committed backend is deployed to FastAPI Cloud (2026-12-02, deployment `j-cloud-online`, app `fbba649d`, exit 0), so the running production count is now laptop-scoped: read against production rows it returns 1 for every device-holding account where the pre-`0016` unscoped count returned 2. No production account is on Basic today (all 8 subscription rows are `Locked` with `basic_owned = 0`), so the Basic guard itself has not been exercised on a real downgraded account; the exercised Basic evidence remains the disposable PostgreSQL 17 run.

**Owner decision on E-6 (2026-12-01): Option A together with C's notification.** `devices` gains a persisted
type/role, the Basic count is scoped to laptops, the type is exposed in `list_devices`/`count_devices`, and the
user is notified when a phone row is counted against or removed by the Basic limit when Premium ends. Nothing
below is fixed by that decision: F1, F1-B, F2 and F3 remain open until the migration, the count scoping, the type
exposure and the notification exist and are verified. One genuine defect found (F1), two user-visible
consequences of it (F1-B, F3), one remediation-requiring gap (F2), one correctness confirmation (F4), one
cross-check that needs no action (F5).

Verification class separation applies: everything below is **source-level evidence plus local contract-test
results**. No PostgreSQL instance, no real accounts, no staging database and no production traffic were
exercised. No item here is converted into a security pass.

**Flutter-side citations re-verified (2026-12-01).** The Flutter sources are not part of this working copy —
zero `.dart` files are tracked or present here — but they were re-read on 2026-12-01 at
`C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app\lib`, so every Flutter citation below is confirmed rather
than carried over. The citations stand as written: `relay_service.dart`'s `_ensurePhoneDeviceId` def at line 548 (body 548-592) with the register POST at 571-578, `subscription_screen.dart`'s laptop wording at 1374/1384/1391, and `devices_screen.dart`'s row icon/revoke tooltip/confirmation/empty state at 247/358/113/470. Every backend citation was re-read
against the Python sources in this working copy.

---

### 1. What Stage 3 asked

Roadmap scope: "Whether Basic limits are enforced correctly, whether device types are counted as intended,
and whether phones and laptops share the same limit." Two additional questions were carried in from Stage 2:
enforcement across endpoints, and consistency of the rule a user can infer.

### 2. Direct answers

**Are Basic limits enforced correctly?** Partially. The count itself is correct and correctly locked, and it is
consistently enforced across every endpoint that can activate a device. The rule it enforces is *"at most one
active device row per account"*, not *"at most one active laptop"*.

**Are device types counted as intended?** No. There is no device type anywhere in the schema or the count query.
`devices` has eight columns and no role/type column (`CREATE TABLE IF NOT EXISTS devices`, `online_backend.py:876-892`:
`id`, `user_id`, `device_id`, `device_name`, `local_ip`, `tunnel_url`, `status`, `last_seen`). `register_device` counts **all** active rows for the account. Phones are
therefore counted identically to laptops.

**Do phones and laptops share the same limit?** Yes, on paid Basic. There is no path by which a paid Basic
account can hold a phone device row today, because relay setup (the only thing that registers a phone) is gated
behind `_relay_user_is_premium` — see F0 below. But a phone row created while an account was Premium or on trial
**survives** into Basic, and then it is counted against the Basic limit.

### 3. Findings

#### F0 — Relay is entitle-gated, so a paid Basic account registers no phone row (mitigating fact)

`online_backend.py`:
- `_relay_user_is_premium()` (`online_backend.py:6677`) gates relay setup on a paid Premium subscription
  (`premium`) or an active trial (`trial`). Its call sites are lines 6825, 7357 and 7547. The setup refusals
  are 403 `"A Premium subscription is required for relay sessions."` at `online_backend.py:6826-6832` and
  `7358-7364`; the third call (7547) refuses an already-paired session with 401 `"Relay is not entitled."`
  at `7548-7551`.

`my_cloud_app/lib/services/relay_service.dart`:
- Phone device registration is reachable only through relay setup: `_ensurePhoneDeviceId()` (def at line 548,
  body 548-592) is called from `_ensureLocked()` (def at line 247, called at line 229), which POSTs
  `/api/v1/devices/register` (via `_postOnline`, def at line 630) with the generated id
  `phone-<base36><seed>`, `device_name: 'My Cloud phone'`. The id is `phone-` plus `millisecondsSinceEpoch` in
  base 36 plus `deviceIdHashSeed() & 0xFFFF` in base 36 (lines 565-567).

Consequence: the phone limit-sharing is **latent** for a paid Basic user who has never been Premium or on trial.
It is **live** for anyone who has. This is why F1 is rated High by impact rather than Low by likelihood alone.

#### F1 (High) — A phone device row survives into Basic and is counted against the one-laptop limit, so the
laptop is refused and mislabelled

**Remediation status 2026-12-02: applied and verified.** `0016` types existing `phone-*` rows as
'phone' and the Basic count in `register_device` and `reactivate_device` now filters
`device_type = 'laptop'`. Production was read-only verified at `0017` on 2026-12-02 (column and CHECK
present, the `phone-%` backfill run, `devices` RLS-on with no anon/authenticated grants), a disposable
PostgreSQL replay of the real `0016`/`0017` exercised the CHECK, the backfill, RLS and the outbox
`premium_ended` kind, and an F1 run on that database confirmed a Premium/trial phone row survives into
Basic while the laptop-scoped Basic count returns 0, so the laptop still registers. The Flutter register
POST (`relay_service.dart:585`) sends `device_type: 'phone'`, so new phone rows are typed at registration
instead of defaulting to `'laptop'`. F1 is remediated and database-verified on that evidence. The
endpoint-level run then exposed F1-C, now fixed. The deployment gap is closed: the committed backend was
deployed to production on 2026-12-02 (upload completed, build finished, exit 0, app ready at
https://j-cloud-online.fastapicloud.dev). Still unexercised: the end-to-end path on a real downgraded
production account — no production account holds a Basic entitlement (all 8 subscription rows are
`Locked`, `basic_owned = 0`), so the laptop guard has not been hit under a live Basic plan.

Evidence chain:

1. **Phone rows exist.** `relay_service.dart:_ensurePhoneDeviceId()` (def `my_cloud_app/lib/services/relay_service.dart:548`, body 548-592) generates a
   `phone-<base36><seed>` id and creates a `devices` row via `POST /api/v1/devices/register` (lines 571-578).
2. **Nothing revokes it on downgrade.** `online_backend.py:_apply_paystack_entitlement()` (def at line
   5147, body 5163-5334) writes only the `subscriptions` and `paystack_transactions` rows — the Basic branch
   sets `plan_name`/`status`/`basic_owned`/`basic_purchase_reference`/`basic_purchased_at` and the Premium
   branch sets `plan_name`/`status`/`premium_active`/`premium_reference`/`premium_started_at`/
   `premium_expires_at`. Neither writes `devices`. The lazy downgrade writer `_apply_premium_expiry()`
   (def at line 2035) likewise issues one `UPDATE subscriptions` and no statement mentions `devices`.
   (An earlier revision of this finding cited "lines 3288-3390" for `_apply_paystack_entitlement`; that range is
   Google token verification. The correct location is 5147 onward.) The columns named in the superseded text
   — `subscription_status`, `subscription_plan`, `subscription_expires_at`,
   trial/expiry timestamps, cancellation flags, Paystack ids). It never touches `devices`. So when Premium
   lapses or a trial expires into Basic, the phone row remains `status='active'` forever.
3. **The count has no type filter.** `online_backend.py:register_device()` (def at line 4456, body 4456-4575):

   ```sql
   SELECT COUNT(*) AS device_count FROM devices
   WHERE user_id=%s AND device_id != %s AND status='active'
   ```

   The intent is documented in the same block (*"a spare keys partial index on device_id is what guarantees a
   genuinely different second laptop is refused while the same laptop can re-register"*) — the query implements
   "one active device", not "one active laptop".
4. **The refusal hits the laptop.** `server.py:register_with_online_backend()` (def at `server.py:6033`) POSTs
   `/api/v1/devices/register`; it is called from `/pair` at `server.py:7544`, from a re-register path at
   `server.py:7988`, and on every device activation at startup (`server.py:12034`). With a stale phone row present the count is 2 and the endpoint answers
   403 (`online_backend.py:4545-4547`).
   `server.py:_record_registration_failure()` (def at line 5828) maps 403 to `kind="limit"`, and
   `raise_registration_error()` (def at line 5970) produces:

   > "Basic plan supports one active laptop only. Remove your old laptop from your account, then pair again."

   `server.py:12044-12052` shows the reactivation refusal reusing the same "Revoke the other laptop first."
   wording, and the client offers to remove "the other laptop" at
   `DELETE /api/v1/devices/phone-<12-char-id>` — the remediation the message names is not the problem, and the
   blast radius of fixing it wrong is the laptop's own row.
5. **The same block hits reactivation.** `online_backend.py:reactivate_device()` (def at line 4800, body
   4800-4955) raises 403 at lines 4909-4914 after the same count query at 4888-4912
   (`active_other >= BASIC_LAPTOP_LIMIT`). `server.py:12044-12052` surfaces that directly as
   "Your Basic plan already has an active laptop. Revoke the other laptop first." So the user-visible effect is
   not limited to pairing: **a Basic user who ever used Premium relay can be unable to reactivate their
   own laptop.**

The effective outcome is that the laptop's access depends on an id the user cannot see, cannot recognise
(`phone-2k4hd8f1m2xq`) and is warned about by a message that describes the wrong device class. That is the
defect, and it is the precise subject of Stage 3's "counted as intended" question.

#### F1-B — the count is right, the label is wrong, and the guidance is unsafe

**Remediation status 2026-12-02: messages corrected in source, and `0016` is applied.** The
403 wording now names only what the laptop-scoped count can block on: `online_backend.py` says "Revoke your
other laptop in your device list, then try again." in both `register_device` (line 4674) and
`reactivate_device` (line 5049), and that message is pinned by
`test_device_account_lifecycle.py::test_second_active_laptop_is_still_refused`.
`server.py` no longer writes a refusal of its own: all three 403 paths — `reactivate_removed_laptop()`
(5931), `raise_registration_error()`'s `limit` kind (5994) and `reactivate_laptop()` (12058) — surface the
backend's detail verbatim, because it is already complete, and fall back to a laptop-scoped sentence only
when the backend was silent. Appending "Remove your other laptop … then pair again." on top of that was
what described a phone row as the laptop to remove. The Flutter strings were corrected with them
(`devices_screen.dart` dialog name, `online_service.dart` revoke failures, `delete_account_dialog.dart`).
No message in either codebase describes a phone row as "your old laptop" or "the other laptop" any more.
The schema is live: `0016` ran on production and the client declares its type on registration, so the
rows carry their class. The count query itself is now deployed with `d3ff523` (2026-12-02), so the running backend's count is
laptop-scoped: on production's real rows each of the four device-holding accounts (user ids 19, 21, 22,
24) has one active `laptop-*` row and one active `phone-*` row, the deployed predicate returns 1, and
the pre-`0016` unscoped count returned 2. A real downgraded production account is still not exercised:
all 8 subscription rows read `Locked` with `basic_owned = 0`, so no account is on Basic and the guard has
not been triggered by a live Basic plan.

The row is no longer invisible in the UI: `list_devices()` (def `online_backend.py:4843`) now also returns
`device_type` (line 4858), and the phone app draws the account's own phone with `LucideIcons.smartphone` and
names a row with no `device_name` 'Phone' instead of 'Laptop' (`devices_screen.dart`, which still defaults to
the laptop icon for an older backend that sends no type).

#### F1-C (Medium) — the Basic one-laptop guard was applied to phone activations, refusing them once the laptop was active

**Found and fixed 2026-12-02 during the end-to-end downgrade run.** The scoped count was correct, but the
`if plan == "Basic":` guard in `register_device` and `reactivate_device` ran for every device class. Once a
Basic account's one laptop was active, re-registering or reactivating its own phone row was refused 403
"Basic plan supports one active laptop only. Revoke your other laptop…" — naming the laptop the user was
working on — and the phone's stored identity was not refreshed. The count was right; the guard around it
was not.

Fixed in `2825f64`. `register_device` enforces the limit only when the device being registered is a laptop, and
`reactivate_device` only when the row being reactivated is a laptop. `_lock_device_for_mutation` now returns
`device_type`, and a pre-`0016` row defaults to the stricter `'laptop'`. Pinned by
`test_phone_registration_is_not_blocked_by_an_active_laptop` and
`test_reactivation_of_a_phone_is_not_blocked_by_an_active_laptop`.

#### F2 (Medium) — no type-aware fix is possible today; a data-model change is required

**Remediation status 2026-12-02: applied and verified.** Option A's data-model change is
`0016` + the `_normalize_device_type` gate + the scoped counts, and C's notification is
`_notify_premium_downgrade_phone` reached from `_apply_premium_expiry`. `0016` and `0017` ran on production
and were read-only verified at `0017`, and a disposable PostgreSQL replay of the real migrations confirmed
the CHECK, the backfill and RLS hold and that the outbox accepts `'premium_ended'` (it rejected that kind
in `0013`'s shape). The end-to-end run then observed exactly one `premium_ended` outbox row written by the
real downgrade path; what remains unobserved is that path on a real downgraded production account.

Any remediation that excludes phones from the Basic count needs one of the following, all of which are
authorised-change territory (migrations against the production database are not something this review performs):

- **(a)** Migration adding a persisted device type/role with a rollback-safe backfill for existing `phone-*`
  rows, plus a type-filtered count query.
- **(b)** Server-side exclusion by a server-chosen signal (for example a documented
  `device_id LIKE 'phone-%'` rule), i.e. the prefix becomes a contract.
- **(c)** `_apply_paystack_entitlement()` revokes/reassigns phone rows on downgrade so the count self-heals, with
  a matching user notification and no silent access loss.

F2 also implies an API surface change: `GET /api/v1/devices` and `GET /api/v1/devices/count` would need to
report type (or explicitly state they report laptops only), otherwise the count route keeps contradicting the
list route.

#### F3 (Medium) — user-visible device list is labelled as laptops and contains the phone row

- `my_cloud_app/lib/screens/subscription_screen.dart` (lines 1368-1398): heading **"Paired Devices"**
  (line 1374), error string *"Could not load your laptops. Pull down to try again."* (line 1384), empty state
  *"No laptops registered with your account yet."* (line 1391).
- `my_cloud_app/lib/screens/devices_screen.dart`: the same naming — `LucideIcons.laptop` per row (line 247),
  a per-row `tooltip: 'Revoke'` `IconButton` (line 358), the `'Revoke laptop?'` dialog (line 113) and the
  empty state *"No laptops registered to your account yet."* (line 470).
- `online_backend.py:list_devices()` returns the phone row under that heading for a Premium/trial user.
- Stale comment at `relay_service.dart:538` — *"The phone is not a \"device\" in the online backend yet."* — is
  contradicted by the code immediately below it. Documentation drift.

So a premium user sees their own phone presented as a laptop, and can revoke it from that screen. This is a
separate defect from F1 (it is a labelling defect, not a limit defect) and it is live on Premium rather than Basic.

**Remediation status 2026-12-01 (verified in the client source 2026-12-02): corrected in source (Flutter side).** The device list no longer
labels the class: the headings, empty states and failure strings say "device(s)", the revoke dialog and its
snackbar say "device", and each row is drawn by its reported `device_type` (`devices_screen.dart`), so the
phone row is shown as a phone. The stale comment at `relay_service.dart:538` is rewritten to say the phone
registers itself as a device of class `phone`. The phone row is still listed and still revocable — it is the
account's own device, and that listing is the point of the screen.

`my_cloud_app/test/device_list_type_test.dart` (untracked) pins this: a phone row resolves to
`LucideIcons.smartphone`, a laptop row and an older backend response keep `LucideIcons.laptop`, a row with no
`device_name` is named after its own class, and an unrecognised `device_type` falls back to laptop rather
than being drawn as the phone.

#### F4 (Low) — enforcement is otherwise consistent; this is remediation evidence, not a defect

The activation paths are internally consistent with each other, and the limit rule is visible in the public
plan list:

| Path | Enforcement | Evidence |
|---|---|---|
| `register_device` | yes — `_lock_registration_user` (def `online_backend.py:1532`) user advisory lock, plan read on the same connection/transaction, count excluding the registering `device_id`, then upsert | `online_backend.py:4456-4575` |
| `reactivate_device` | yes — identical check, added deliberately after registration was fixed | `online_backend.py:4800-4914` |
| `revoke_device` | yes — sets revoked, revokes that device's refresh tokens and relay sessions, so decrements the count | `online_backend.py:4742-4772` |
| `list_devices`, `count_devices`, `/api/v1/plans` | read-only, self-consistent (`laptop_limit: 1` for Basic, `null` for Premium) | `online_backend.py:2462-2499` |

Confirmed: **no endpoint other than register/reactivate writes `status='active'`.** The count cannot be bypassed
through a second activation path, so F1 is a mis-scoped rule rather than a missing one.

#### F5 (Info) — cross-account protection is intact and unrelated

`register_device` refuses to upsert an active `devices` row owned by a different account
(409 `device_registered_to_other_account`, checked after the user-first advisory lock), while revoked rows are
reclaimable. This is Stage 1 territory and does not need reopening here; it is recorded only because Stage 3's
"device types" question touches the same table.

### 4. Local verification actually run

```
venv\Scripts\python.exe -m unittest test_device_account_lifecycle -v
Ran 12 tests — OK

venv\Scripts\python.exe -m unittest test_device_account_lifecycle test_refresh_locking_contract -v
Ran 31 tests — OK
```

This covers the refresh/registration lock contract (`_lock_registration_user` then upsert, phone refresh lock
order, rotation, reuse) and `test_device_account_lifecycle`'s lifecycle tests including
`BasicReactivationLimitTests` (which documents the reactivation cap that F1's chain rides on) and
`test_basic_genuinely_different_second_laptop_is_rejected`. After the remediation, the pair plus the
notification suites run as `python -m pytest test_device_account_lifecycle.py test_refresh_locking_contract.py -q`
→ **39 passed** (26.9 s); `test_server_restart.py` 14, `test_startup_notification.py` 3, `test_trial_activation.py`
15 and `test_trial_entitlement.py` 18 each pass in their own process — they error during setup if combined,
because each module import starts a discovery listener and a database pool.

#### Executable evidence (Stage 3 continuation, updated 2026-12-01 after the remediation was written)

`BasicDeviceTypeScopeTests` in `test_device_account_lifecycle.py` first pinned the pre-remediation behaviour
and was rewritten when the remediation landed, so the suite now pins the implemented rule instead of the
old defect. `test_premium_lapse_write_never_touches_devices` became
`test_premium_lapse_write_revokes_no_device_row` (the downgrade still writes no device row — typing the row is
`0016`'s job, not the writer's), and `test_basic_limit_counts_a_phone_row_as_a_laptop` was replaced by
`test_phone_row_does_not_consume_the_basic_laptop_slot`.

| Test | What it pins | Finding it closes a gap in |
|---|---|---|
| `test_phone_row_does_not_consume_the_basic_laptop_slot` | a phone row is registered and a laptop still registers, because the Basic count SQL filters `device_type = 'laptop'` | F1 — the count is now scoped to laptops, in source *and* in the emitted SQL |
| `test_premium_lapse_resolves_the_effective_plan_to_basic` | `_plan_from_row` (`online_backend.py:1930`) resolves a lapsed Premium row with `basic_owned` to `plan:"Basic"` | F1 — the effective plan really does become Basic |
| `test_premium_lapse_write_revokes_no_device_row` | `_apply_premium_expiry` (`online_backend.py:2033`) writes one `UPDATE subscriptions` and no statement mentions `devices` | F1 — the phone row is never revoked, deleted or even read on downgrade |
| `test_second_active_laptop_is_still_refused` | a second *laptop* row still returns 403 | F1 — the scoping did not widen the Basic limit |
| `test_reactivation_counts_laptops_only` / `test_reactivation_of_a_second_active_laptop_is_refused` | reactivation uses the same laptop-only count | F1 — both activation paths agree |
| `test_phone_registration_persists_its_device_type` | the declared type reaches the INSERT and the `ON CONFLICT` refresh | E-6 A — the row really records what the client declared |
| `test_unknown_device_type_is_rejected_before_any_query` | an unknown class is a 400 before the limit query runs | E-6 A — no silent fallback to the less-restricted class |
| `test_list_devices_reports_each_rows_type` | `/api/v1/devices` returns `device_type` per row | F3 — the user can now see which row is the phone |
| `test_premium_lapse_queues_one_notice_when_a_phone_row_is_active` / `..._without_a_phone_row` | `_apply_premium_expiry` queues exactly one `premium_ended` event only while an ACTIVE phone row exists | E-6 C — the notice is truthful |

The relay pairing-time gate was also re-read: `online_backend.py:7547` re-checks `_relay_user_is_premium`
at pairing, and session create/join (lines 6825 and 7357) already return 403
"A Premium subscription is required for relay sessions." once the owner has lost Premium. That stops the phone
reaching the laptop, but it does
not remove the phone's `devices` row, so it does not resolve F1 either.

Still not covered by any of this: what the two rows actually are at runtime, because no database was queried.

### 5. Explicitly not verified

- No PostgreSQL database was queried; every claim about table contents is from source queries and comments.
- No downgrade was executed against a real Paystack-verified account, so the "phone row survives" consequence of
  F1 is inferred from `_apply_paystack_entitlement`'s column set, not observed end-to-end.
- The Flutter limit strings (`subscription_screen.dart`) were not exercised on the deployed build; Package C's
  cross-device verification is still outstanding per the roadmap.
- No claim is made that the phone registration path is reachable in production for Basic accounts — see F0 for
  why it is gated, and F1 for why the gate is not the fix.

### 6. Recommended next step

F1 and F3 were owner decisions, not agent-selected changes: they alter what counts as a device and what a user
is told, and F2 requires a migration against the production schema. The owner recorded that decision on
2026-12-01 as E-6 resolved in favour of **Option A plus C's notification** (§2 above), so the rule is now fixed:
the phone registers with an explicit device type, the Basic count is scoped to laptops, the type is exposed in
`count_devices`/`list_devices`, and a user is notified when a phone row is counted against or removed by the
Basic limit as Premium ends.

The remediation was **applied to production on 2026-12-02** (`0016` backfill plus `0017`) and is read-only
verified at head `0017`. The change set:

- `migrations/versions/0016_device_type.py` adds `devices.device_type TEXT NOT NULL DEFAULT 'laptop'` with
  `CHECK (device_type IN ('laptop','phone'))`, backfills `device_id LIKE 'phone-%'` rows to `'phone'` once,
  re-asserts row level security and removes the anon/authenticated grants. `0017_widen_outbox_event_kinds.py`
  widens the notification outbox's kind CHECK to allow `'premium_ended'`.
- In `online_backend.py` (committed at `d3ff523`, together with the migrations):
  `_normalize_device_type()` accepts only the two known classes;
  `DeviceRegister` declares `device_type` defaulting to `'laptop'`; `register_device` re-validates it before the
  limit query, writes it and refreshes it on re-registration; the Basic count in `register_device` and
  `reactivate_device` is scoped to `device_type = 'laptop'`; `list_devices` returns the column; and
  `_apply_premium_expiry` calls `_notify_premium_downgrade_phone()`, which queues exactly one `premium_ended`
  event and only while the account still holds an ACTIVE phone row.

The Flutter half is in place: `relay_service.dart`'s register POST (`_ensurePhoneDeviceId`, def line 548,
body 571-587 — outside this working copy) sends `device_type: 'phone'` (line 585), so a row registered after
`0016` is typed `'phone'` at insert rather than defaulting to `'laptop'` and re-occupying the laptop slot.

Evidence: a read-only production check at `0017` (`jcloud_migrate.ps1 verify`, 2026-12-02), plus a disposable
PostgreSQL 17 replay of the real `0016`/`0017` — the CHECK rejects anything but laptop/phone, the `phone-%`
backfill types a pre-`0016` phone row `'phone'`, RLS/grants hold and the outbox accepts `'premium_ended'
(it rejected that kind in `0013`'s shape).

The endpoint-level run then drove the real `register_device()` function on that database, 16/16 checks:
a Premium row with an expired term registers its phone as `'phone'`; the same transaction applies the lazy
downgrade and queues exactly one `premium_ended` row; the laptop then registers under Basic while the
laptop-scoped count is 0 and the pre-`0016` unscoped count is 1 (the original 403); re-registering the
phone after the laptop is active succeeds with no duplicate notice; and `device_type='tablet'` is refused
400. That run is `staging/stage3_downgrade_e2e.py` (Git-ignored), with per-check evidence in
`staging/evidence/stage3_downgrade_e2e.json`.F1, F1-C and F2 are remediated and database-verified on that evidence, and the production behaviour change
is deployed: the committed backend went to FastAPI Cloud on 2026-12-02 (exit 0), with live `/api/v1/plans`
returning Basic `laptop_limit: 1`. As of 2026-12-03 the Basic guard has also run on a real Basic row
(`staging/evidence/live_basic_guard.json`, 24/24 — see the live-probe section above), so the remaining gaps
are the payment-driven downgrade itself and F3's real-device label check. What is still not exercised is a
**payment-driven** downgrade: the live run wrote the Basic row by SQL, so `_apply_paystack_entitlement` /
`_apply_premium_expiry` and the `premium_ended` outbox row remain unexercised on a real account.
F3's labelling correction is in the client source
and pinned by `my_cloud_app/test/device_list_type_test.dart`; what remains for F3 is a real-device screenshot,
not a code change.

## Live probe, 2026-12-03 — calibrated, then run against production: 24/24

The live Basic-guard probe (`staging/live_basic_guard_probe.py`) closes the one remaining gap — a real Basic
plan on a real account. It was written, never executed, and never calibrated against the deployed endpoints,
so before the authorized run it was re-read against the source and four checks were found mis-specified. All
four were corrected; a fifth was found by the run itself and corrected afterwards. The owner then authorized
the production write, and the probe ran against user 24 (josseypeter) on the deployed backend.

**Result: 24/24 checks passed.** Evidence `staging/evidence/live_basic_guard.json`, run log
`staging/evidence/live_basic_guard_run.log`; the probe device log is `staging/evidence/live_basic_probe_devices.txt`.
All are Git-ignored, under `staging/`.

The Basic state was produced by **one `UPDATE` of one subscription row**, replicating the shape a paid
downgrade leaves behind (`plan_name='Basic'`, `status='active'`, `basic_owned=1`, `basic_purchased_at=CURRENT_TIMESTAMP`,
premium columns cleared). The full pre-image of that row was written to `staging/evidence/live_basic_preimage.csv`
before the update and restored from it afterwards — this is a row shape, **not** a payment event, and the
limitations section below records what that leaves unexercised.

How the read, write and pre-image were done: `staging/_live_gate_sql.ps1` (`snapshot`, `set-basic`, `readpre`,
`insert-device`, `delete-device`, `restore`, `restore-from`), one bounded statement per call against one user
id, reusing the backup's saved login (`config.json` + DPAPI `db.cred`, session-pooler port). Nothing in the
helper prints a credential or deletes a row outside the probe pattern.

What the run established, per group: identity from the `get_user_profile` envelope; `/api/v1/plans` Basic
`laptop_limit: 1`; the status payload carries no `laptop_limit`; plan `Basic` and status `active`; the own
laptop registers 200; a **second laptop is refused 403 on all three paths** — registration, reactivation of
a `revoked` row, and after the other laptop is revoked — with the corrected F1-B text verbatim; an
already-active reactivation is the documented 200 no-op; a **phone registers 200 under Basic with an active
laptop present** (F1-C); the relay session is refused 403 by the premium gate; a third laptop is still 403
while the own laptop is active; and the own laptop still registers 200 after the other laptop is revoked.

1. **Identity.** `/api/v1/auth/me` answers with the `get_user_profile` envelope — the id and username are under
   `me["user"]` (`online_backend.py:4325`). The probe read `me.get("id")` and so always saw `None`.
2. **`laptop_limit`.** It is a `/api/v1/plans` field (Basic `1` at `online_backend.py:2672`, Premium `null` at
   2683) and `_subscription_status_payload` (2306-2344) has no such key, so both status-payload checks were
   meaningless: one failed for a missing key, the other "passed" against `None`. The value is now asserted
   on `/plans`, and the status checks pin the documented payload shape.
3. **Reactivation.** `reactivate_device` (5163) returns `200 "Device is already active."` *before* the guard,
   so a 403 was unreachable against an already-active probe row. The corrected probe documents that no-op
   and then asserts the guard's 403 on a **revoked** row (cap at 5266-5289, same F1-B message).
4. **The post-revocation count.** The count is account-wide: `user_id = %s AND device_id != %s AND
   status = 'active' AND device_type = 'laptop'`. This account's own laptop is active, so a new laptop is
   refused whether or not the second probe laptop was revoked — a `200` there was never achievable. The
   probe now asserts the 403 while the own laptop is active, plus the own-laptop `200` after the revoke,
   which is the real per-device statement of the rule.
5. **Output format, found by the run itself.** The `set-basic` verification grepped `applied` for `'Basic'` in
   single quotes, while `to_jsonb` prints `"Basic"`. That check **failed on the first run while the row was
   exactly right** — the only failure in 24 — so the reported defect was a probe bug, not a product one. The
   check now parses the helper's `AFTER=` JSON and compares values.

Recording that fourth point matters for the finding itself: the limit is one active laptop per account, not
per registration attempt, and the two are easy to confuse in a test that only ever has one live laptop of
its own. The same rule is what the disposable-PostgreSQL replay exercised (laptop-scoped count 0 → the
laptop registers; unscoped count 1 → the original 403); only the row that holds the single active laptop
differs on a live account.

### The anti-pattern this run demonstrated

Points 1, 2 and 3 are the same failure mode as the withdrawn Stage 4 claims: a check asserted from memory of
an interface, not from the interface. Each would have returned a clean verdict for a reason unrelated to the
device limit — point 2's worse variant (expecting `None` from `laptop_limit`) would have been marked PASS.
Point 5 shows the third direction of the same mistake: asserting an **output format** from memory. The fix in
every case was to read the produced output and the endpoint source, not to relax the check.

### What the live run does not establish

- **The downgrade path.** The Basic row was written by SQL, not by a payment event. `_apply_paystack_entitlement`,
  `_apply_premium_expiry` and the `premium_ended` outbox row are still unexercised on a real account:
  `OUTBOX_ROWS=0` before and after, and all live subscription rows remain inert.
- **A client.** No Flutter app, no second physical device, no relay server, and no phone-side UI reaction to
  the relay 403 — the relay refusal was asserted on the backend's response body only.
- **Stage 3's own status.** The device-limit guard is now live-verified; Stage 3 is **not** fully closed, because
  F3 still lacks a real-device label check and the downgrade is still unexercised end to end.

No PostgreSQL migration, deployment, commit, push or store upload resulted from this run; the probe and its
helper are Git-ignored, and the subscription row was restored from the run's own pre-image.
