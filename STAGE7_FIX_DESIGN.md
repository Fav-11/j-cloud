# Stage 7 — F3 fix design: Basic-before-Premium (Rule B)

**Status: designed and approved, implementation begun 2026-12-04.** The owner approved
F3 with **Rule B** and delegated **D3** and **D7** to the implementer as professional
decisions. Nothing is deployed, committed or pushed; no migration is added; Alembic
head stays **0017**.

This document exists because `AGENTS.md` §2 requires the design to be written down
before the code, and §3 requires the verification result to be recorded next to it.
Every line number below was re-read in this working copy on 2026-12-04.

---

## 0. The self-interview (AGENTS.md §1)

1. **Is the mechanism named correctly?** Yes, re-read in this copy:
   `_plan_from_row` (pure, def `online_backend.py:2055`), `initialize_payment`
   (def `:5368`), `_apply_paystack_entitlement` (def `:5521`),
   `_record_refused_payment` (def `:5866`), `_refuse_paid_payment` (def `:5945`),
   `paystack_webhook` (def `:5981`), `verify_subscription_payment` (users read
   `:6489`), `reconcile_pending_payment` (def `:6654`, users read `:6779`).
   `subscriptions.user_id` is `BIGINT UNIQUE NOT NULL` (`:1020`), so joining
   `users` → `subscriptions` cannot fan out to more than one row.
2. **Who calls this?** `_apply_paystack_entitlement` is called from exactly three
   places — the webhook (`:6303`), `/subscriptions/verify` (`:6573`) and
   `/subscriptions/reconcile` (`:6848`) — plus tests
   (`test_payment_verification_gate.py`, mocked). `initialize_payment` is called
   only by tests (`:258`, `:287`, `:320`); no other production caller. There is no
   existing test for plan history at initialize, so the new gate is new coverage.
3. **Trust domain.** Everything below stays in the client-facing
   `get_current_user` domain. The plan history is read from the database row for the
   authenticated user, never from the token, the request body or a client claim. No
   check is relaxed; one is added.
4. **Smallest change that removes the harm?** A pure history predicate plus one
   gate at initialize (before Paystack) and the same predicate at the three grant
   paths. Rejected: a new column / migration (unnecessary — the history is already
   derivable); a schema-level `NOT NULL` (cannot express a conditional rule);
   granting Premium and logging (leaves the authoritative path unenforced and the
   account still collapses to Locked at expiry).
5. **Does it work end to end?** Walked per path in §2. The only conditional step is
   that a withheld payment must be re-appliable later; that is the existing
   `paystack_rejected_payments` + `/subscriptions/reconcile` mechanism, already
   exercised for `email_unverified`.
6. **What can this copy not do?** No PostgreSQL, no Paystack, no Google tokeninfo,
   no Flutter build, no deployed backend, no production data. The tests fake the
   connection and the Paystack HTTP calls.
7. **What verifies it, and can that run here?** `test_payment_verification_gate.py`
   (fake DB + mocked `requests`), runnable here:
   `venv\Scripts\python.exe -m unittest test_payment_verification_gate`. The new
   tests are listed in §6. What they prove: the gate refuses before Paystack, every
   grant path withholds, reconcile re-checks in-transaction, and the existing 26
   tests stay green. What they do not prove: production database behaviour or a
   real Paystack charge.

---

## 1. Evidence — what is actually broken

`initialize_payment` (`:5368`) reads **only** `users.email_verified_at`
(`SELECT` at `:5410`) and then calls Paystack. It never reads `subscriptions`, so a
free account can buy Premium directly. `_apply_paystack_entitlement` (`:5521`) has
independent Basic (`:5589-5611`) and Premium (`:5613-5671`) branches, so that
payment is granted. `_plan_from_row` (`:2055`) resolves **paid Premium → active
trial → Basic → Locked**; `premium_started_at` is written by the Premium branch
(`:5683`), so Rule B's "Premium was ever started" is derivable from real data.

The harm: a direct Free→Premium buyer gets 30 days of Premium and then falls to
**Locked** — no Basic entitlement and no trial — and `require_subscription_access`
then refuses file access. The rule also protects the commercial ladder: Premium is
an upgrade, not an entry point.

Production context (read-only, recorded in `STAGE3_DOWNGRADE_FIX_DESIGN.md`): every
production subscription row is `Locked` with `basic_owned = 0`. Rule B therefore
gates Premium for all existing free accounts until they buy Basic — that is the
intended behaviour, not a regression.

---

## 2. Design

### 2.1 The predicate (pure, no database access)

A new pure helper next to `_trial_activation_error`:

```python
def _premium_history_gate_error(row) -> Optional[HTTPException]:
    """Rule B: Premium needs Basic owned, or a trial/premium term ever started."""
```

It returns `_google_error(403, "basic_plan_required", …)` when the row carries no
history, and `None` when it does. Rule B's three allowances, in order:

| History | Column | Why it is allowed |
|---|---|---|
| Basic was bought | `basic_owned = 1` | The ladder was entered |
| A trial ever ran | `trial_started_at IS NOT NULL` | Trial converts to Premium; blocking it would be hostile |
| Premium ever ran | `premium_started_at IS NOT NULL` | Renewal must keep working |

A missing subscription row counts as **no history** (fail closed). `.get()` is used
because a `LEFT JOIN` yields `NULL` columns, not a missing key.

`_plan_from_row` is **not** reused: it reports the *current* effective plan, and an
expired trial or a lapsed Premium term would both read as `Locked` even though the
history that Rule B allows on is present.

### 2.2 The reads (one statement each, no new round-trip)

Each of the four sites currently reads `users`. Widen that read to:

```sql
SELECT users.email, users.email_verified_at,
       subscriptions.basic_owned,
       subscriptions.trial_started_at,
       subscriptions.premium_started_at
FROM users
LEFT JOIN subscriptions ON subscriptions.user_id = users.id
WHERE users.id = %s
```

- `initialize_payment` (`:5410`) — currently `SELECT email_verified_at` only.
- `paystack_webhook` (`:6215`) — currently `SELECT email, email_verified_at`.
- `verify_subscription_payment` (`:6489`) — same shape.
- `reconcile_pending_payment` (`:6779`) — same shape, and this read is **already
  inside the apply transaction**, so the reconcile re-check is in-transaction for
  free.

`initialize_payment` drops the `email` column it does not use; the other three keep
it. This also answers the readiness report's correction: the design's original
"widen the email-gate SELECT" is arithmetically impossible on `users` alone, and a
single `LEFT JOIN` is the smallest honest fix.

### 2.3 The four gates

| Path | Where | Refusal |
|---|---|---|
| `initialize_payment` | after the email gate, **before** `requests.post` | `403` `basic_plan_required` |
| `paystack_webhook` | after the email gate, before the apply transaction | `422` via `_refuse_paid_payment(reason="basic_required")` — Paystack redelivers |
| `verify_subscription_payment` | after the email gate | `403` `basic_plan_required`, recorded `basic_required` |
| `reconcile_pending_payment` | after the email gate, **inside** the apply transaction, before `_apply_paystack_entitlement` | `403` `basic_plan_required`; the pending row stays |

The webhook's `422` is deliberate and matches the existing email gate: Paystack
treats it as an unhandled delivery and retries, so nothing is lost. The verify and
reconcile `403`s are coded, so the client can show "buy Basic first" rather than a
payment failure.

`reconcile_pending_payment` must also accept the new reason, or a withheld payment
could never be cleared:

- the `attempts` `UPDATE` **and** the resolving `DELETE` change
  `reason = 'email_unverified'` → `reason IN ('email_unverified', 'basic_required')`;
- the re-check sits immediately after the email gate, before the `attempts`
  `UPDATE`, so a refused reconcile rolls back without bumping or clearing the row —
  it stays in the owner's review queue, exactly like an unverified-email refusal;
- when the account has since bought Basic, the same call bumps `attempts`, applies
  the payment exactly once (the `UNIQUE` reference is the idempotency guard) and
  clears both reason rows for that reference.

No migration: `paystack_rejected_payments.reason` is free text and the table is
already `UNIQUE (reference, reason)`, so `basic_required` is a new row per
reference, not a schema change.

---

## 3. Why this does not weaken security

- The decision is DB-derived for the authenticated user; no client input is trusted.
- Every existing check keeps its order and its status code: email verification
  still refuses first, ownership still refuses first at verify/reconcile, amounts
  and currency are still re-verified with Paystack.
- Nothing is granted early and nothing is deleted on refusal. A refused payment is
  recorded, the reference stays unapplied, and reconcile re-runs every check.
- The new refusal is fail-closed on a missing row.
- No credential, token, trust domain or relay check is touched.

---

## 4. Risk

- **Revenue:** a free account that wants Premium must first buy Basic. That is the
  intended commercial rule, approved as Rule B.
- **Paid-but-not-served:** a user who pays Premium without history has paid and is
  not served until they buy Basic or are refunded — the same trade-off the email
  gate already documents, handled by the same owner review queue
  (`paystack_rejected_payments`) and the same reconcile endpoint.
- **Silent regression for renewals:** covered by the `premium_started_at` allowance
  and by explicit tests (renewal allowed, trial conversion allowed).

---

## 5. Verification plan (all runnable here)

Extend `test_payment_verification_gate.py`:

1. Premium refused at initialize when there is no history, **and Paystack is never
   called**; coded `403 basic_plan_required`.
2. Premium allowed at initialize with `basic_owned = 1`.
3. Premium allowed after a trial (`trial_started_at` set) and on renewal
   (`premium_started_at` set).
4. Basic purchase unaffected by the new gate.
5. Webhook withholds a no-history Premium payment: `422`, reason `basic_required`,
   entitlement helper not called.
6. Verify endpoint withholds the same way with coded `403`.
7. Reconcile still refuses before Basic is bought, and applies exactly once after.
8. Existing tests stay green.

Command: `venv\Scripts\python.exe -m unittest test_payment_verification_gate -v`.
Result recorded in §8.

---

## 6. Decision D3 — F1 transfer-history retention (delegated)

**Decision: keep the existing bounds; do not implement the day-key rewrite now.**

Evidence re-read in the client checkout at
`Documents/j_cloud_app/my_cloud_app/lib/services/transfer_history_store.dart`:

- `maxRecordsPerMonth = 2000` (`:242`) and `retentionMonths = 12` (`:245`) exist
  and are enforced, contrary to the design's "unverified in this copy".
- `recordTerminal` calls `_pruneAccount` before writing and **drops a record older
  than the cutoff month** (`:515-525`), so a late record cannot reintroduce an
  expired month.
- `_trim` keeps the newest 2000 records per month (`:536-543`).
- `pruneAllAccounts` sweeps every account at app start (`:625+`).
- The Clear-history action the design asked to add already exists
  (`transfers_screen.dart:201`, wired from `settings_tab.dart:29`).

So growth is bounded at 12 months × 2,000 records per account and the "permanent"
reading is already satisfied within a bound. The residual cost is the full
`load()` (`:366`) parsing every retained record for the month view — a real but
secondary performance concern, not a correctness or privacy defect, and fixing it
means changing the storage architecture (file/DB-backed paging), not patching this
one. Rejected for now: the day-key migration, because it is a rewrite of live user
data with a backup/restore risk and no user-visible benefit today. Recorded as a
future optimisation, not an open bug.

---

## 7. Decision D7 — F6 installer-hash mismatch (delegated)

**Decision: record it as a release-process finding; no code change.**

Evidence: the repo's `JCloudServer-Setup.exe` hashes to
`0cd4d01d512d7da7…` and matches the tracked
`JCloudServer-Setup.exe.sha256`; the published page serves SHA-256
`03d63d6236cc13aa…` for version 1.3.2. The two artifacts are different builds.
The harm is limited: a user who verifies the download against the **page** is
correct, and a user who verifies against the **repo copy** is comparing a different
binary. The correct release process is: build → publish → commit the published
artifact (or its hash) so the two agree. Rejected: editing either hash to match;
that would forge a verification value without producing the matching binary.

---

## 8. Implementation record (2026-12-04)

**Changed files:** `online_backend.py` (one pure helper, four widened reads, four
gates, two reconcile filters) and `test_payment_verification_gate.py`
(history-aware fixture plus 16 new tests). No migration, no schema write, no new
dependency, no `EVENT_KINDS` change.

**Run here:**

```
venv\Scripts\python.exe -m unittest test_payment_verification_gate -v
Ran 42 tests in 0.070s

OK
```

The 26 tests that existed before this change still pass, plus 16 new ones: 5 on the
pure predicate, 5 at initialize (refusal before Paystack, Basic entry point, trial
history, renewal, single-statement read), 2 on the webhook, 2 on
`/subscriptions/verify`, 2 on reconcile.

**Adjacent suites re-run** (the helper and the widened read live in the same
module): `test_trial_entitlement` + `test_trial_activation` → `Ran 33 tests — OK`.

**One failure caught and fixed during implementation:** inserting the helper
between `@app.post("/api/v1/subscriptions/initialize")` and `def initialize_payment`
made FastAPI try to use `Optional[HTTPException]` as the route's response model and
refused the import. The helper now sits above the decorator; the run quoted above is
the post-fix run. Recorded here rather than omitted.

**What the run proves:** the coded refusals; that Paystack is never contacted for a
no-history Premium initialize; that all three grant paths withhold and record
`basic_required`; that reconcile re-checks the ladder inside its transaction and
leaves the pending row untouched on refusal; that the reason filters cover both
reasons; and that allowed purchases (Basic from free, trial history, renewal) behave
as before.

**What it does not prove:** the SQL against PostgreSQL (fakes only), Paystack's real
redelivery, the client's handling of `403 basic_plan_required`, or the behaviour of
the deployed backend — this change is not deployed.

**Not done, by instruction:** no commit, push, deployment or production access.

---

## 10. Addendum (2026-12-04) — F4 contract test and the F3 client half

### 10.1 F4 — `test_google_email_contract.py`

No production code changed: `GOOGLE_REAUTH_MAX_AGE_S = 300` and every check in
`_verify_google_id_token` / `verify_email` are untouched.

Six cases, runnable here (tokeninfo faked, DB scripted, `_google_ip_gate` patched
because it is a rate-limit side path that needs a live DB):

| Case | Result pinned |
|---|---|
| `iat` = now − 301 s | `401 google_reauth_required`, no DB access |
| `iat` = now − 300 s exactly | accepted (the rule is `>`, not `>=`) |
| fresh `iat`, matching email | success payload; one committed `COALESCE` update |
| fresh `iat`, different Google email | `403 google_email_mismatch`, no DB access |
| `email_verified: "false"` | `403 google_email_unverified`, no DB access |
| foreign `aud` | `401 google_token_invalid`, no DB access |

Run: `Ran 6 tests — OK` standalone; `Ran 68 tests — OK` together with
`test_payment_verification_gate` and `test_trial_entitlement`.

**Failure caught while writing it:** the suite passed alone but failed with `503`
when another module imported `online_backend` first, because `GOOGLE_WEB_CLIENT_ID`
is read once at import and was empty. The fix patches the module global per case
(`TEST_CLIENT_ID`), so the tests no longer depend on import order. Recorded because
it was a real order-dependence in the harness, not a product bug.

### 10.2 F3 client half

The status payload exposed no history (`basic_owned` / `premium_started_at` are
never sent), so the client could not tell a lapsed trial (Rule B allows Premium)
from a never-subscribed account (must buy Basic). Rather than infer it wrongly, the
server now sends one additive field:

- `_premium_history_allowed` (`online_backend.py:5379`) — the Rule B predicate as a
  boolean, reused by the payment gate.
- `_subscription_status_payload` (`:2307`) adds `can_buy_premium`;
  `get_subscription_status` (`:2410`) fills it from the same row (the SELECT gained
  `premium_started_at`). Additive: no migration, old clients ignore it.

Client (`Documents/j_cloud_app/my_cloud_app`):

- `api_service.dart:504,510,520` — `_subscriptionCanBuyPremium` (fail-open, default
  true), the getter, and `parseCanBuyPremium` (only an explicit `false` hides the
  upgrade). Parsed from the status response at `:3526`; reset on both session-clear
  paths.
- `subscription_screen.dart:61,309` — the screen tracks `_canBuyPremium` from the
  status cache.
- `subscription_screen.dart:395` — a `403 basic_plan_required` shows the server
  message, force-refreshes the status and updates the card.
- `subscription_screen.dart:1002` — when false, the Premium card renders a disabled
  "Unlock Basic first" action plus "Premium is an upgrade…" instead of the buy
  button. Every other upgrade entry point navigates to this screen, so one gate
  covers them.

**Verification:** `dart analyze lib/services/api_service.dart
lib/screens/subscription_screen.dart` → *No issues found!*;
`flutter test test/premium_plan_gate_test.dart` → 4/4 passed;
`test/subscription_verification_result_test.dart` → 4/4 passed.

**Not proven:** no widget test drives the disabled CTA (it needs plan fixtures and
network mocking); no device run; the backend is not deployed, so the live endpoint
today still takes the absent-field fail-open path.

### 10.3 F8 bulk download (client, 2026-12-04)

Option A from the design: no server change, no new endpoint, the existing hardened
single-file download path reused per file.

- `file_browser_screen.dart:211` — `_downloadSelected` checks the same
  `DownloadLocationService.state()` gate as a single download, keeps files only
  (folders are counted and reported as skipped), clears the selection, and awaits
  the batch. The final message replaces the starting snackbar; a partial batch uses
  the error style.
- `file_browser_screen.dart:1325` — "Download selected" added to the existing
  selection app bar, disabled when nothing is selected.
- `transfer_manager.dart:537` — `downloadBulkSequentially` enqueues each file
  through the normal `enqueueDownload` path and waits for that task to settle
  before queueing the next, so the batch is strictly one at a time **and** still
  respects `maxConcurrent` (the first version bypassed `_schedule`; corrected
  before verification). Each file appears in Transfers with progress and cancel,
  and terminal state goes to history. A failed or cancelled file is counted and
  the next one starts.
- `transfer_manager.dart:25,38,89` — `BulkDownloadItem`, `BulkDownloadSummary`
  (`message` lists at most three failed names; `failedItems` keeps the whole item)
  and `buildBulkDownloadPaths`, which turns a duplicate name into " (2)" before the
  extension so a batch cannot overwrite its own earlier download.
- `app_snack_bar.dart` — `show`/`error` accept an optional `SnackBarAction`. A
  batch with failures shows **Retry failed**, which re-runs only
  `summary.failedItems` through the same `_runBulkDownload` path; the failure
  snackbar stays 8 s so the action is reachable.

**Verification:** `dart analyze` on all three files → *No issues found!*; (`dart format` was not applied: this file, like 51 others in the client repo, already contains non-canonical formatting, so the new code follows the surrounding style rather than reformatting the file.)
`flutter test test/bulk_download_test.dart` → 10/10; the adjacent transfer suites
(`transfer_history_store`, `transfer_details_sheet`, `home_folder_actions`) →
35/35 passed; the download-guard suite still passes 3/3 after the snackbar change.

**Not proven:** no widget test taps the new app-bar action (it needs network fakes
for the file list and the download stream); no device run; real bytes have not been
transferred. The known trade-off is documented in the design: sequential is slow
for large selections, and Option B (server zip) was rejected as the default.

**Retry edge case, accepted:** a retry does not re-run the
`DownloadLocationService.state()` gate, because the batch was already admitted once.
If the chosen folder became unusable in the meantime, `_moveToDownloadFolder`
(`transfer_manager.dart:596`) keeps the copy in app storage and says so in the
transfer note instead of failing the download — the file is never lost, only not
where the user first asked. A retry that fails again shows the same summary, so
Retry failed stays available; the snackbar never stacks.

---

## 9. What this working copy cannot establish

- No PostgreSQL: the `LEFT JOIN`, the `UNIQUE` reason row and the reconcile
  transaction are proven only against fakes.
- No Paystack: withdrawal and redelivery are simulated.
- No Flutter client: the "buy Basic first" UI is not built here, and the coded
  `403` is the contract it must consume.
- No deployment, commit or push: the running backend at
  `https://j-cloud-online.fastapicloud.dev` does not carry this change.
