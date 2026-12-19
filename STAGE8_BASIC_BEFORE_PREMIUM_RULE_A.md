# Stage 8 — Basic-before-Premium (Rule A) design record

Owner decision 2026-12-14, superseding the Rule-B approval recorded in
`STAGE7_FIX_DESIGN.md` / `FEATURE_IMPLEMENTATION_DESIGNS.md` §613.

Policy to implement, in the owner's words:

* a user on free trial can make a **basic** payment but **not** premium
* a user whose account is locked can only make a basic payment (to unlock)
* **only Basic users** can make a premium monthly payment
* a user whose trial has expired must also buy a basic plan before being
  eligible to buy premium

In one sentence: `basic_owned = 1` is the only doorway to Premium.

---

## 1. Findings against the actual source (AGENTS.md §1.1)

The gate is a single predicate, not a scattered set of checks:

| # | Finding | Evidence |
|---|---|---|
| 1 | Premium purchases are gated by `_premium_history_allowed`, which allowed ANY entitlement history — including a trial that ever ran | `online_backend.py:6311-6324` — the OR chain `basic_owned == 1 or trial_started_at is not None or premium_started_at is not None` |
| 2 | The gate helper raises the existing coded refusal | `online_backend.py:6332-6361` — `403 basic_plan_required`, "Buy the Basic plan before upgrading to Premium." |
| 3 | A trial account can therefore buy Premium today; a lapsed trial (Locked) can too | `test_payment_verification_gate.py:381-386` asserted a trial is allowed; `test_trial_entitlement.py:253-268` asserted `can_buy_premium` is True for a lapsed trial |
| 4 | The gate is enforced at four points, all after the email gate | `initialize_payment:6452` (403 before Paystack is contacted), `paystack_webhook:7330` (422 + `paystack_rejected_payments.reason='basic_required'`), `/subscriptions/verify:7660` (403, reference preserved), `/subscriptions/reconcile:7965` (re-checked inside the applying transaction) |
| 5 | The only `premium_active = 1` write is `_apply_paystack_entitlement` | `online_backend.py:6717`, reachable only through the three endpoints above — so changing the predicate changes every path with no other edit |
| 6 | The rule is also published to the phone as advisory UI gating | `get_subscription_status:2469` → `_subscription_status_payload(..., can_buy_premium=...)`:2364-2399 |

No email-link/OTP path, no schema involvement: this is purely the
subscription entitlement ladder. (The separate email-verification
mechanism is the Google-ID-token gate at `online_backend.py:4832`; it is
untouched by this change.)

## 2. Callers and blast radius (AGENTS.md §1.2)

`grep -rn "_premium_history_allowed\|_premium_history_gate_error\|can_buy_premium\|basic_plan_required"` over `online_backend.py` and every
`test_*.py`:

* Server callers: the four gates above plus the status payload. **No
  signature change, no call-site change** — all four pick up the new rule
  automatically.
* Test callers: exactly two files, `test_payment_verification_gate.py`
  and `test_trial_entitlement.py`. No other suite references the symbols.
* The email-verification gate tests use `_user_row(True)` with the default
  `history="basic"` and are unaffected.

## 3. Trust domain (AGENTS.md §1.3)

Client-facing (`Depends(get_current_user)`), unchanged. The check stays
where it was — before money, before entitlement application, and
re-checked inside the transaction that writes. Nothing moves from a
stronger to a weaker domain; no authentication, validation, freshness or
rate-limit check is relaxed, added or reordered.

## 4. The change (AGENTS.md §1.4)

One predicate body plus prose. `online_backend.py:6311-6324` becomes:

```python
return bool(plan_history_row) and (
    plan_history_row.get("basic_owned") == 1
)
```

Docstrings/comments that named the rule were updated to name Rule A and
the owner decision. The `users LEFT JOIN subscriptions` read keeps
selecting `trial_started_at` / `premium_started_at`: it is one statement
shared with the email gate and pinned by
`test_initialize_reads_plan_history_in_one_statement`, so the columns
stayed rather than thin the SQL for no behavioural gain.

**Rejected alternatives:**

1. *Keep Rule B and add an "active trial" exception* — still lets a lapsed
   trial buy Premium, which the owner explicitly forbade; two predicates
   instead of one.
2. *A schema change (e.g. a `premium_ever_owned` flag)* — `basic_owned`
   already exists and is written by `_apply_paystack_entitlement:6593-6607`;
   a migration would be owner-applied and would add nothing.
3. *A distinct error code for "trial must buy Basic first"* — unnecessary;
   the existing `basic_plan_required` / `basic_required` contract already
   renders correctly on the phone (see `STAGE7_FIX_DESIGN.md:349`), and a
   new code would force a client change in a repo outside this one.
4. *Renaming `_premium_history_allowed`* — the name is now historical, but
   renaming touches both suites for no behavioural gain.

## 5. End-to-end walk (AGENTS.md §1.5)

1. Trial user taps Upgrade → `initialize_payment` runs the email gate then
   the plan gate → **403 `basic_plan_required` before `requests.post`** —
   `requests_mock.post.assert_not_called()` in the new test proves Paystack
   is never contacted.
2. `get_subscription_status` now reports `can_buy_premium: false` for a
   trial, a lapsed trial and a never-subscribed account; the phone
   disables the upgrade.
3. The user buys Basic → `basic_owned = 1` → the upgrade unlocks, the
   monthly purchase stacks +30 days on an unexpired term.
4. If a user nevertheless pays against the old rule, the webhook answers
   **422** and records `paystack_rejected_payments.reason='basic_required'`
   — the same preservation machinery, unchanged; buying Basic and then
   calling `/subscriptions/reconcile` grants the already-paid Premium.
5. Renewal of a premium-only term bought *before* this change
   (`basic_owned = 0`) is refused — see decision D1.

## 6. Decisions taken

* **D1 — strict Rule A, no renewal exception.** An account holding a paid
  Premium term without Basic cannot renew it; when it lapses the resolver
  returns Locked and the account must buy Basic before Premium again.
  Recorded evidence (`SECURITY_REVIEW_MASTER_ROADMAP.md:715`, dated
  2026-12-02) says all production subscription rows are `Locked` with
  `basic_owned = 0` and expired trials, so no such account exists in
  production today; the only cost is on paper. A
  `or premium_active == 1` renewal exception was offered and rejected as
  the default — it re-opens a second doorway.
* **D2 — nothing else changes.** No new error code, no notification text
  change, no client change, no `trial_*` logic change, no rename.

## 7. What this working copy cannot do (AGENTS.md §1.6)

* No live database. The claim that all 8 production rows are Locked /
  `basic_owned = 0` is recorded evidence from 2026-12-02, **not re-queried
  here**.
* No Paystack, no relay server, no phone, no deployment, no commit.
* No migration is needed or named (`basic_owned` already exists); nothing
  was applied to any database.
* The Flutter client half lives in the companion repo and was not opened;
  it needs no change because the payload it reads becomes the truth.

## 8. Verification (AGENTS.md §1.7)

`python -m unittest test_trial_entitlement test_payment_verification_gate -v`

in this repo — the handlers are called directly with faked DB connections,
so the suites need no database, no network and no FastAPI startup. They
prove: the refusal surfaces at initialize/webhook/verify/reconcile, that
Basic still applies on every path, that `can_buy_premium` follows the new
rule, and that the email-verification gate is unchanged.

Tests updated to the approved rule:

* `test_payment_verification_gate.py`
  * `test_premium_after_a_trial_is_allowed` → **refused** before Paystack
  * `test_premium_renewal_is_allowed` (premium ever ran, `basic_owned = 0`)
    → **refused** before Paystack (D1)
  * `test_premium_renewal_is_applied` (webhook) → **withheld**, 422,
    payment preserved, entitlement not applied (D1)
  * `PremiumHistoryRuleTests.test_a_trial_that_ever_ran_allows_premium` →
    refused; `..._ever_ran_allows_renewal` → refused (D1)
  * new: a premium-only history stays refused **after** the account buys
    Basic on its way up the ladder — the Basic→Premium step asserted
    positive
* `test_trial_entitlement.py`
  * `test_a_lapsed_trial_may_upgrade_to_premium` →
    `can_buy_premium` is now **False** for a lapsed trial (Rule A applied)

## 9. Risk, rollback, limits (AGENTS.md §3)

* **Commercial:** trial users must buy Basic to unlock Premium — that is
  the intended behaviour change. A user who already paid Premium under the
  old rule is covered by the existing `PAID BUT REFUSED` log/refund path
  (`online_backend.py:7266-7276`) and by reconcile once Basic is owned.
* **Rollback:** the change is one function body plus prose; reverting that
  body restores Rule B exactly. No data, schema or contract is changed.
* **Recorded limits:** the suites' result is in this document's §10; a
  live Paystack round-trip, a production row inspection, and a device run
  were **not** performed and are not claimed.

## 10. Evidence actually produced in this working copy

* Source reads of every line cited above in `online_backend.py`,
  `test_payment_verification_gate.py`, `test_trial_entitlement.py`.
* `ast.parse` of both test files and of `online_backend.py` before running
  the suites.
* The unittest run recorded in §10-bis below (exact command and tail of the
  output), executed in this environment.

## 10-bis. The run produced in this working copy (2026-12-14)

Command, run in this repository, exit status **0**. The full transcript was
captured to `STAGE8_TEST_RUN_LOG.txt`:

```
cd "/c/Users/FAV-11/Documents/j-cloud project" && \
  python -m unittest test_trial_entitlement test_payment_verification_gate -v
```

Result, verbatim from the end of that run:

```
Ran 65 tests in 0.244s

OK
```

65 test lines, 65 `ok`, zero `FAILED`, zero `ERROR`. The suite imports
`online_backend`/`server` directly and calls the handlers with faked
connections, so it needed no database, no network and no FastAPI startup —
it ran and passed in this environment.

What that run proves, and what it does not:

* Proved: the Basic-only rule is enforced at initialize, webhook, verify and
  reconcile (each Premium refusal is asserted before Paystack is contacted or
  with the payment preserved); Basic still applies on every path;
  `can_buy_premium` is now `False` for a trial, a lapsed trial and a
  never-subscribed account and `True` for a Basic owner and for the
  Basic→Premium ladder step; the email-verification gate is unchanged
  (its 403/422 behaviour is re-asserted in the same run).
* Not proved: no live Paystack round-trip, no production row inspection, no
  phone run, no deployment — those remain outside this working copy.
* `python -c "import ast; ast.parse(...)"` over `online_backend.py` and both
  test files printed `all parse` before the suites were run.

One limitation on the run itself: `test_trial_activation` and a module named
`test_paystack_webhook` were probed by name; the latter does not exist in
this repo (`ModuleNotFoundError`), so the two gates above are the whole
coverage of this change. No other suite references the symbols listed in §2.
## 10-ter. The probe, full-suite and phone-half runs (2026-12-14, later)

### a. One real Premium purchase attempt, end to end

Command, run in this repository at the time:

```
python .tooling/probe_premium_initialize_gate.py
```

That script no longer exists. It was promoted into the permanent suite
`test_premium_initialize_gate.py` (§10-quater), which asserts the same nine
expectations and is discovered by `python -m unittest test_*.py`; the probe and
its log were removed from `.tooling/` once the suite was green. It was a probe,
not a test suite, and it replaced only two things: the database
(`backend.get_db`, an in-process fake that answers the three queries this route
path issues) and `requests.post` (a recorder that answers as a successful
Paystack initialize). Everything else is the real code — routing, JWT
authentication, the email-verification gate and the Rule A plan-history gate —
driven through the real ASGI app by FastAPI's `TestClient`, the same pattern
`test_download_resume.py` and `test_local_renewal.py` already use. The first
version of the probe drove a bound uvicorn port with `httpx`, which is not
installed in this environment (only the unrelated `httpx2` package is), so it
was converted to `TestClient` (no port, no network hop) rather than installing a
new dependency.

Verbatim result (exit status 0; re-run several times, identical each time):

```
[PASS] anonymous Premium is refused by authentication first: status=401 body={"detail":"Not authenticated"}
[PASS] authentication refusal never reaches the plan gate or Paystack: code=None paystack_calls=[]
[PASS] trial account Premium attempt is refused with basic_plan_required: status=403 body={'detail': {'code': 'basic_plan_required', 'message': 'Buy the Basic plan before upgrading to Premium.'}}
[PASS] Paystack was NOT contacted for that Premium attempt: paystack_calls=[]
[PASS] the same trial account can still buy Basic: status=200 body={'authorization_url': 'https://checkout.paystack.test/probe', 'access_code': 'probe_access_code', 'reference': 'probe_reference', 'plan_name': 'basic', 'amount_kobo': 49900}
[PASS] Basic reached Paystack exactly once: paystack_calls=[{'url': 'https://api.paystack.co/transaction/initialize', 'json': {'email': 'probe@example.com', 'amount': 49900, 'metadata': {'user_id': 7, 'plan_name': 'basic'}}}]
[PASS] a Basic owner's Premium upgrade still proceeds: status=200 body={... 'plan_name': 'premium', 'amount_kobo': 99900}
[PASS] that Premium upgrade reached Paystack once with the Premium amount: paystack_calls=[{'url': 'https://api.paystack.co/transaction/initialize', 'json': {'email': 'probe@example.com', 'amount': 99900, 'metadata': {'user_id': 7, 'plan_name': 'premium'}}}]
[PASS] an unverified account is still refused by the email gate: status=403 body={'detail': {'code': 'email_verification_required', 'message': 'Verify your email address before purchasing a subscription.'}}

9/9 expectations held.
```

What this adds beyond §10-bis: the whole HTTP path in one request. The trial
account's Premium tap receives a **403 whose `detail.code` is
`basic_plan_required`**, and the Paystack recorder list is **empty** for that
attempt — so Paystack is not contacted before the refusal. Basic is not gated
by Rule A and still reaches Paystack with the Basic amount (49 900 kobo =
NGN 499.00); a Basic owner's Premium reaches Paystack with the Premium amount
(99 900 kobo = NGN 999.00); authentication still runs before any plan gate;
the email gate still refuses an unverified account first.

Not proved by it: no live Paystack account, no production database row, no
deployment, no device — those remain outside this working copy.

### b. Whole-repo suite

Command: `python -m unittest discover -s . -p "test_*.py"`, run three times,
identical result each time:

```
Ran 590 tests in 190.340s
OK
Ran 590 tests in 185.366s
OK
Ran 590 tests in 126.299s
OK
```

Exit status 0 all three runs: 590 tests, zero `FAILED`, zero `ERROR`. No
other suite regressed from the Rule A change.

### c. Companion Flutter repo (phone half) — read-only check

`can_buy_premium` is already rendered correctly by the client; no change was
needed and none was made there. Evidence in
`C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app`:

* `lib/services/api_service.dart:658` — `parseCanBuyPremium(value) => value != false`:
  only an explicit `false` hides the upgrade; a missing field (older backend)
  stays fail-open. The status payload feeds it at
  `lib/services/api_service.dart:4386`.
* `lib/screens/subscription_screen.dart:1002` — when `_canBuyPremium` is false
  the Premium card shows a **disabled** "Unlock Basic first" action button
  (`_buildActionButton(onPressed: null)`, which nulls the `ElevatedButton`'s
  `onPressed`) plus the line "Premium is an upgrade. Buy Basic first, then
  upgrade at any time.", instead of the buy button.
* Refreshed from the status payload on load
  (`lib/screens/subscription_screen.dart:309`) and after each payment attempt
  (`:409`).

Commands run in that repo (exit 0): `flutter test test/premium_plan_gate_test.dart`
→ `00:00 +4: All tests passed!` (absent field stays visible, explicit `false`
hides, explicit `true` stays visible, the value before any status read is
fail-open). `flutter analyze lib/screens/subscription_screen.dart lib/services/api_service.dart`
→ `1 issue found`, a pre-existing `avoid_print` info at
`lib/services/api_service.dart:2337` unrelated to this change. `git status --short`
in that repo is empty — no file there was modified.

Not proved by it: a device or emulator run showing the disabled button; no
device was available in this environment.

## 10-quater. Promotion to a permanent regression suite (2026-12-14, latest)

The §10-ter(a) probe is now the repository suite **`test_premium_initialize_gate.py`**
(`PremiumInitializeGateTests`, 9 tests). It follows the conventions the other
payment suites use: `os.environ.setdefault` import-time configuration only, a
no-op `psycopg_pool.ConnectionPool` so `online_backend` can be imported without a
live PostgreSQL, fake cursor/connection objects, and FastAPI's `TestClient`
against the real ASGI app with only the database and `requests.post` replaced.
No new dependency was needed (`fastapi` 0.141.1 / `starlette` 1.6.0 /
`pydantic` 2.13.5 are already installed). The probe script and its
`.tooling/probe_premium_initialize_gate.log` were deleted once the suite was
green; nothing else in `.tooling/` was touched.

| Test | What it pins |
|---|---|
| `test_anonymous_premium_is_refused_by_authentication_first` | authentication runs before any plan gate (401) |
| `test_authentication_refusal_never_reaches_the_plan_gate_or_paystack` | no Paystack call on the 401 path |
| `test_trial_account_premium_attempt_is_refused` | 403 `basic_plan_required` for a trial-only account |
| `test_trial_premium_refusal_never_contacts_paystack` | the Paystack recorder list is empty for that refusal |
| `test_trial_account_can_still_buy_basic` | Basic is not gated by Rule A |
| `test_basic_purchase_reaches_paystack_once` | Basic reaches Paystack exactly once, 49 900 kobo |
| `test_basic_owner_premium_upgrade_proceeds` | a Basic owner's Premium proceeds, 99 900 kobo |
| `test_basic_owner_premium_reaches_paystack_with_the_premium_amount` | the Premium amount is what Paystack receives |
| `test_unverified_account_is_still_refused_by_the_email_gate` | the email gate still precedes the plan gate |

### a. Green

```
cd "/c/Users/FAV-11/Documents/j-cloud project" && \
  python -m unittest test_premium_initialize_gate
```

```
Ran 9 tests in 0.480s

OK
```

Exit status **0**. Re-run after the mutation check and the restore below:
`Ran 9 tests in 0.870s`, `OK`, exit **0**.

### b. Mutation check — the suite fails without the gate

The gate call in `initialize_payment` (`online_backend.py:6468`) was replaced
with `history_error = None` — Rule A disabled, every other line untouched — and
the suite re-run:

```
FAIL: test_trial_account_premium_attempt_is_refused
AssertionError: 200 != 403

FAIL: test_trial_premium_refusal_never_contacts_paystack
AssertionError: Lists differ: [{'url': 'https://api.paystack.co/transaction/initialize',
'json': {'amount': 99900, ...}}] != []

Ran 9 tests

FAILED (failures=2)
```

Exit status **1**. Exactly the two tests that pin the gate fail, and the failure
message is the one that matters: with Rule A disabled a trial account's Premium
attempt reaches Paystack for 99 900 kobo. The other seven still pass, so the
suite is not failing wholesale — it fails on the rule it exists to pin.

The mutation was reverted immediately and the restore verified byte-for-byte:
`grep -c MUTATION-CHECK online_backend.py` → `0`, `md5sum online_backend.py` →
`934403d78a9db31c794a271ae53fd04f`, identical to the pre-mutation checksum. The
suite was then re-run green (§a). No line from this check survives in the
working tree.

### c. Affected suites, re-run after the promotion

```
cd "/c/Users/FAV-11/Documents/j-cloud project" && \
  python -m unittest test_premium_initialize_gate test_trial_entitlement \
    test_payment_verification_gate
```

```
Ran 74 tests in 0.486s

OK
```

Exit status **0** (the §10-bis pair alone: `Ran 65 tests`, `OK`, exit 0).

Whole repository, `python -m unittest discover -s . -p "test_*.py"`:

```
Ran 599 tests in 171.565s

OK
```

599 is the same 590 as before the promotion plus this suite's 9 — no other suite
regressed.

### d. What this does not prove

Same limits as §10-ter: no live Paystack account, no production database row, no
device or emulator run of the disabled Premium button, no deployment. The
mutation check proves the suite constrains the gate in source; it does not prove
the gate against a real payment. Nothing was committed, pushed, tagged, deployed
or built, and no migration is needed or named.