# J-Cloud — Email Verification Gates for Trials and Paid Subscriptions

**Status:** implemented and tested on disk. **Not deployed.**
Migration `0011` has **not** been applied to any database, and no backend or
Flutter build has been released. Production rollout is a separate,
explicitly approved owner operation (section 7).

This document is the rollout reference for the change. `TRIAL_ROLLOUT.md`
describes the earlier automatic-trial design and is superseded only in that
one respect: the trial is no longer created at registration.

---

## 1. What now happens

### Trial

| Situation | Behaviour |
| --- | --- |
| New password or Google account | Subscription row created `Locked`/`inactive`, both trial timestamps `NULL`, `trial_eligible = TRUE`. **No trial starts.** |
| Pre-rollout account | `trial_eligible = FALSE` (migration default). Can never claim a trial. |
| Pre-rollout account with an active trial | Untouched: original timestamps and Premium access continue. |
| Expired/consumed trial | Timestamps stay non-`NULL`; activation answers `409`. |
| `POST /api/v1/subscriptions/trial/activate`, unverified | `403`, `{"detail": {"code": "email_verification_required", "message": ...}}`. |
| Verified + eligible + no paid Premium | Seven-day trial written once, `trial_eligible` cleared. |
| Repeat/concurrent activation | `409`; the `UPDATE` re-states every precondition so a losing request writes nothing. |
| Active paid Premium | `409`; the paid term is never altered. |

Trial resolution (`_plan_from_row`), expiry, Basic/Locked downgrade and relay
entitlement are unchanged.

### Paid purchases

| Situation | Behaviour |
| --- | --- |
| `POST /subscriptions/initialize`, unverified | `403` coded `email_verification_required` **before** Paystack is contacted. Applies to Basic and Premium. |
| Purchase, verified | Unchanged: server-controlled price, Paystack initialize. |
| Webhook, confirmed but unverified | Payment preserved in `paystack_rejected_payments` with reason `email_unverified`; entitlement **not** applied; HTTP `422` so Paystack redelivers. No refund. |
| `POST /subscriptions/verify`, confirmed but unverified | Same preservation; `403` coded `email_verification_required`; the reference stays pending. |
| After verification, `POST /subscriptions/reconcile` | Re-queries Paystack, revalidates reference/currency/amount/plan/customer email, requires current verification, applies through `_apply_paystack_entitlement` (`UNIQUE` reference = at most once), clears the review row. Returns `applied: true/false`. |
| Another account's reference | `403`; ownership is proven by metadata `user_id` (when present) **and** Paystack customer email matching the caller's registered email. |
| Paystack outage | `503`; nothing is deleted or downgraded, the pending reference is retryable. |

`/usage`, `consume_usage`, `_plan_from_row`, relay entitlement and device
authorization contain **no** email-verification checks. Verification gates
new trials and new purchases only; it never grants or revokes entitlements by
itself.

---

## 2. Files changed

Backend:

- `online_backend.py`
  - `_insert_subscription_row` replaces `_insert_subscription_with_trial`
    (called from `register_user` and Google first login).
  - `POST /api/v1/subscriptions/trial/activate` + `_trial_activation_error`.
  - `POST /api/v1/subscriptions/reconcile` + `ReconcilePaymentRequest`.
  - Verification gates in `initialize_payment`, `paystack_webhook`,
    `verify_subscription_payment`.
  - `_record_refused_payment` split out of `_refuse_paid_payment`.
  - `trial_eligible` added to the subscription status payload.
- `migrations/versions/0011_trial_eligible.py` (new).
- `test_trial_activation.py` (new).
- `test_payment_verification_gate.py` (new).
- `test_trial_entitlement.py` (two tests updated from the old
  automatic-trial contract to the approved one).

Flutter (`my_cloud_app`):

- `lib/services/api_service.dart` — persists/parses `trial_eligible`.
- `lib/services/online_service.dart`
  - `PaymentVerifyResult.emailVerificationRequired` / `appliedNow`,
    `requiresEmailVerification` / `reconciled` factories;
  - coded-detail parsing in `_onlineFailure`/`_safeDetail`;
  - `activateTrial()` and `reconcilePayment()`.
- `lib/screens/subscription_screen.dart`
  - trial offer card (verify first, then activate);
  - purchase prompt on coded 403, verification, then continue the purchase;
  - pending-payment card shows verification/reconcile instead of "failed";
  - reuses the Settings Google proof; Settings tile itself is unchanged.
- `test/subscription_verification_result_test.dart` (new).

---

## 3. Migration `0011`

`revision = "0011"`, `down_revision = "0010"` (single Alembic head).

```sql
ALTER TABLE public.subscriptions
ADD COLUMN trial_eligible BOOLEAN NOT NULL DEFAULT FALSE;
```

- **No backfill to TRUE.** Existing rows read `FALSE`, so no pre-rollout
  account becomes eligible merely because the migration ran.
- A defensive `UPDATE ... SET trial_eligible = FALSE WHERE trial_started_at IS
  NOT NULL OR trial_expires_at IS NOT NULL` guarantees a row with a trial on
  disk can never be marked eligible (no-op on a healthy database).
- Existing active trials keep their timestamps and entitlement: activation
  requires **both** timestamps to be `NULL`, so an existing trial cannot be
  restarted even if the marker were wrong.
- Guard block aborts if `public.subscriptions` is missing or the column
  already exists.
- No payment column, index, RLS or grant is touched.
- `downgrade()` drops the column.

**Ordering:** apply the migration *before* deploying backend code that writes
`trial_eligible`. Code that runs before the migration would fail on the
missing column for new registrations, so do not reverse this order.

---

## 4. API contract added

| Method | Path | Body | Success |
| --- | --- | --- | --- |
| `POST` | `/api/v1/subscriptions/trial/activate` | `{}` (ignored) | `200` with `plan`, `is_trial`, `trial_started_at`, `trial_expires_at`, `trial_days_remaining` |
| `POST` | `/api/v1/subscriptions/reconcile` | `{"reference": "..."}` | `200` `{status, applied, plan, subscription_status}` |

Coded error (`403`): `{"detail": {"code": "email_verification_required", "message": "..."}}`.
Neither endpoint accepts a plan, price, user id or eligibility flag from the
client.

---

## 5. Tests run (local, no production services)

Backend (SQLite not used; pure-logic fakes, no network):

```
venv\Scripts\python.exe -m unittest discover -s . -p "test_*.py" -v
```

Result: **67 tests, all pass** (includes 15 trial-activation tests,
26 payment-gate/reconciliation tests, and the existing relay/trial suites).

Flutter:

```
cd my_cloud_app
flutter analyze lib/screens/subscription_screen.dart lib/services/online_service.dart lib/services/api_service.dart
flutter test
```

Result: analyzer clean; **44 tests pass** (40 existing + 4 new result-contract
tests).

Alembic graph check (no database connection):

```
venv\Scripts\python.exe -m alembic heads     # -> 0011 (head)
venv\Scripts\python.exe -m alembic history
```

### Migration execution limitation

Migration `0011` was **not executed against a live PostgreSQL**. This machine
has PostgreSQL 17 **client** binaries but no server: `initdb` fails because
`share/postgres.bki` is absent, no local server is listening on 5432, and no
Docker or bundled-server wheel is available for the platform. The migration
was therefore verified by compile, static review, guard conventions and the
offline Alembic revision graph only. The owner must run `preview` and then
`upgrade` (section 7) before deploying.

Paystack behaviour is exercised with fake HTTP/DB doubles; no real charge was
made. That is deliberate — no production payment could be created for a test.

---

## 6. UI behaviour

- **Eligible, unverified:** "Verify your email to activate your 7-day Premium
  trial." → existing Google proof → `/auth/me`, subscription and eligibility
  reloaded → trial activation → authoritative result shown.
- **Verified, eligible:** "Activate 7-day trial" → endpoint → reload.
- **Purchase (either plan), unverified:** dialog explains the requirement;
  "Verify email" runs the same proof and then **continues the original
  purchase**. Paystack is never opened before the backend authorizes it.
- **Pending confirmed payment:** the card says the payment was received and
  needs verification; it does **not** say the payment failed. After
  verification, "Apply payment" calls reconciliation and shows the backend's
  answer.
- **Settings tile:** unchanged, still available, same flow.

---

## 7. Owner rollout commands

Run from `C:\Users\FAV-11\Documents\j-cloud project`.

1. Tests (no production access):

```powershell
.\venv\Scripts\python.exe -m unittest discover -s . -p "test_*.py" -v
cd C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app
flutter analyze
flutter test
cd C:\Users\FAV-11\Documents\j-cloud project
```

2. Inspect the migration **without connecting**:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 preview -Range 0010:0011
```

3. Back up and apply (the script asks for `YES`; it takes a backup first):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 current
powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 upgrade
powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 verify
```

4. Only after the migration is confirmed, deploy the backend code, then build
   and distribute the Flutter app.

**Ship the app and backend close together.** Once the backend is live, a new
account created by an OLD app build gets `Locked` with an eligible marker but
no automatic trial (the old build never calls the activation endpoint), and an
old build's purchase attempt receives the coded `403` and shows its generic
failure message. Existing trials and paid entitlements are unaffected. The new
build is what surfaces the trial offer and the verification prompt, so treat
the two releases as one change window rather than leaving old clients running
indefinitely.

5. Rollback of the schema (only if required, and only with a fresh backup):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 downgrade-one
```

Rolling the column back while the new backend is live breaks new
registrations, so roll the backend back first.

Never run migrations at application startup; `online_backend.py` does not.

---

## 8. Known limitations

- The migration was not executed against PostgreSQL here (section 5); its
  first real execution will be the owner's `upgrade`.
- Reconciliation needs the Paystack reference. The app persists it before
  opening Paystack, and restores it after a restart, so the paying device can
  always reconcile. A payment made on another device (or with the reference
  lost) remains visible to owner review in `paystack_rejected_payments` and
  can be granted manually; the user is notified that the payment needs
  attention.
- The webhook answers `422` for `email_unverified`, so Paystack redelivers.
  Reconciliation does not depend on that redelivery, but if Paystack retries
  after the account verifies, the same idempotent path applies the payment
  once; a later reconcile then reports `applied: false`.
- Concurrent `initialize` calls are still bounded only by the existing rate
  limits; this change adds no new rate limiter.
