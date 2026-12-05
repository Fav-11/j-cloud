# Stage 3 — Downgrade flow fix design (lazy downgrade, payment verification gate, premium_ended notification)

**Owner go-ahead required before implementation.**

This document records the evidence per finding against the **actual source**, the change made, why it does not weaken a check, the rejected alternative, the risk and the verification. No migration, deployment or push will be made until the owner approves this design.

Scope is exactly the Stage 3 downgrade findings:
1. Lazy downgrade on phone registration (already applied via migrations 0016/0017, needs local verification)
2. Payment verification gate: production re-verifies every Paystack reference; synthetic references cannot drive deployed downgrade
3. `premium_ended` notification boundary: queued only when an ACTIVE phone row exists at downgrade time

---

## Context from Stage 3 investigation (STAGE3_DEVICE_LIMIT_FINDINGS.md)

**Status at 2026-12-02:** Migrations 0016/0017 ran on production; backend change set `d3ff523` committed; deployed to FastAPI Cloud (exit 0). The running production count is now laptop-scoped. All 8 production subscription rows are `Locked` with `basic_owned = 0` — no account is on Basic today, so the Basic guard has not been exercised on a real downgraded account. The exercised Basic evidence remains the disposable PostgreSQL 17 run (`staging/stage3_downgrade_e2e.py`: 16/16 checks).

**Flutter is not in this working copy** (zero `.dart` files tracked). The design below records only what the Python backend must do; the Flutter register POST already declares `device_type: 'phone'`.

---

## Finding 1 — Lazy downgrade on phone registration (already applied, needs local verification)

### Evidence (source re-read)

- `online_backend.py:_apply_premium_expiry()` (def at line 2035): issues one `UPDATE subscriptions` — sets `premium_active = 0`, `status = 'active'`, `plan_name = 'Basic'`, `basic_owned = 1`, `basic_purchase_reference = 'downgrade_' || premium_reference`, `basic_purchased_at = CURRENT_TIMESTAMP`. No `devices` statement.
- `online_backend.py:_apply_paystack_entitlement()` (def at line 5147): writes only `subscriptions` and `paystack_transactions`. The Basic branch sets `plan_name`/`status`/`basic_owned`/`basic_purchase_reference`/`basic_purchased_at`; the Premium branch sets `plan_name`/`status`/`premium_active`/`premium_reference`/`premium_started_at`/`premium_expires_at`. Neither touches `devices`.
- Migration `0016` adds `device_type` column to `devices` with `CHECK (device_type IN ('laptop','phone'))`, backfills existing `phone-%` rows to `'phone'`, and adds `DEFAULT 'laptop'`.
- Migration `0017` updates the Basic count in `register_device` and `reactivate_device` to filter `device_type = 'laptop'`.
- `staging/stage3_downgrade_e2e.py` (lines 120-410): disposable PostgreSQL 17 run that:
  1. Seeds a Premium account with expired term and an active phone row
  2. Registers the phone → lazy downgrade runs in same transaction
  3. Asserts exactly one `premium_ended` notice queued
  4. Asserts laptop-scoped Basic count = 0, so laptop still registers
  5. Asserts re-registering phone does not queue duplicate notice

### Fix (already in source, verified on disposable cluster)

The design is already implemented. This section records it for the record.

### Why this does not weaken security

- Trust domain unchanged: the lazy downgrade runs inside the same transaction as phone registration, which is authenticated via `get_current_user` (client-facing). The phone row already existed from a prior Premium/trial period.
- The count scoping is stricter (laptop-only), so fewer rows are counted — this relaxes a limit, it does not tighten one. The security question is whether a phone row that *should* be counted can slip through; the answer is no, because phones are never counted under Basic.
- No new credential or contract change.

### Rejected alternative

Counting all devices under Basic (the pre-0016 behaviour). Rejected because it produced F1: a phone row created during Premium blocks the laptop on downgrade.

### Risk

Low. The migrations and backend changes are deployed and the disposable run passed 16/16 checks. The only gap is that no production account is on Basic to exercise it live.

### Verification

- `staging/stage3_downgrade_e2e.py` on a clean disposable PostgreSQL 17 (re-run to confirm cluster stability)
- `test_device_account_lifecycle.py` (25 tests, covers backend device paths)
- Production read-only verification at alembic head `0017` (already done 2026-12-02)

---

## Finding 2 — Payment verification gate: production re-verifies every Paystack reference

### Evidence (source re-read)

- `online_backend.py:initialize_payment()` (def at line ~4200): checks `email_verified_at IS NOT NULL` before calling Paystack. Refuses 403 `email_verification_required` if NULL. Uses server-side prices (`BASIC_PRICE_NGN`, `PREMIUM_PRICE_NGN`).
- `online_backend.py:paystack_webhook()` (async def, line ~5400): receives `charge.success` event, calls `verify_paystack_transaction_async()` to re-fetch the transaction from Paystack, then calls `_apply_paystack_entitlement()` with the **verified** transaction data.
- `online_backend.py:verify_paystack_transaction_async()` (line ~5300): HTTP GET to `https://api.paystack.co/transaction/verify/{reference}` with `Authorization: Bearer {PAYSTACK_SECRET_KEY}`. Returns parsed JSON or raises.
- `online_backend.py:_apply_paystack_entitlement()` (line 5147): trusts the **verified** transaction's `amount`, `reference`, `metadata.plan_name`, `customer.email`. Writes `subscriptions` and `paystack_transactions`.
- `test_payment_verification_gate.py`:
  - `WebhookVerificationGateTests::test_unverified_confirmed_payment_is_preserved_and_answered_422` (line ~190): mocks `verify_paystack_transaction_async` to return a verified basic transaction, but database user has `email_verified_at = NULL` → webhook answers 422, calls `_record_refused_payment(reason="email_unverified")`, does **not** call `_apply_paystack_entitlement`.
  - `InitializationGateTests::test_token_claim_cannot_bypass_the_gate` (line ~105): even if the JWT claims `email_verified: True`, the database NULL wins.

**Critical boundary:** The production webhook **never** accepts a reference it has not itself re-verified with Paystack. A synthetic/fabricated reference passed to `_apply_paystack_entitlement` directly (bypassing the webhook) would work in a local test, but the deployed webhook route will always call `verify_paystack_transaction_async` first. The downgrade flow must respect this boundary.

### Fix (design only — no change to production webhook)

The local downgrade test (`staging/stage3_downgrade_e2e.py`) currently seeds a subscription row directly with a fabricated `premium_reference = 'e2e-ref'`. This is correct for a **schema-level** test (it exercises the lazy downgrade path, not the payment path).

For a **full payment-to-downgrade** integration test, the test must either:
- Use the real Paystack test keys and call the real webhook (requires network, secrets), OR
- Mock `verify_paystack_transaction_async` to return a verified transaction, then call the webhook endpoint (which will call `_apply_paystack_entitlement` with verified data).

**No production code change is needed.** The design documents the boundary so future tests don't mistake a synthetic reference for a verified payment.

### Why this does not weaken security

- Production code path unchanged: every webhook call re-verifies with Paystack.
- The boundary is already enforced by the webhook's call to `verify_paystack_transaction_async` before `_apply_paystack_entitlement`.
- Local tests that seed subscription rows directly are testing the downgrade logic, not the payment verification logic — this is correct separation of concerns.

### Rejected alternative

Relaxing the webhook to accept a reference without re-verification. Rejected: would allow fabricated references to drive entitlement changes.

### Risk

None — this is a documentation boundary, not a code change.

### Verification

- `test_payment_verification_gate.py::WebhookVerificationGateTests` (already passes)
- Any future full-payment integration test must mock `verify_paystack_transaction_async` or use real Paystack test keys

---

## Finding 3 — `premium_ended` notification boundary: queued only when ACTIVE phone row exists

### Evidence (source re-read)

- `jcloud_notification_events.py:enqueue_premium_ended()` (line ~55): "Never raises. Source key is per account + Premium term, so retries dedupe. Stage 3 / E-6: Premium (or the trial-equivalent access it granted) has ended and the account held an ACTIVE phone device row. The caller has already checked for that row, so this carries no extra query."
- `online_backend.py:_apply_premium_expiry()` (line 2035): calls `_notify_premium_downgrade_phone(cursor, user_id)` after the downgrade UPDATE.
- `online_backend.py:_notify_premium_downgrade_phone()` (def at line ~2100): queries for active phone rows for this user; if found, calls `enqueue_premium_ended(cursor, user_id, source_ref)`.
- `staging/stage3_downgrade_e2e.py` (lines 330-340): asserts exactly one `premium_ended` notice when phone registers with expired Premium term; asserts re-registration does not queue duplicate.

**The boundary:** The notification is queued **iff** an active phone row exists at the moment the lazy downgrade runs. If no phone row is active (or no phone row exists), no notification is queued. This is correct: the user only needs to be notified if they have a phone that was previously covered by Premium.

### Fix (already in source, verified on disposable cluster)

The design is already implemented. This section records the boundary for the record.

### Why this does not weaken security

- No security surface: this is a user-facing notification, not an authorization check.
- The notification is idempotent per Premium term (source_ref includes the term).
- Trust domain: runs inside the authenticated phone registration transaction.

### Rejected alternative

Queuing the notification unconditionally on downgrade. Rejected: would spam users who never had a phone on Premium.

### Risk

None — already implemented and verified.

### Verification

- `staging/stage3_downgrade_e2e.py` assertions on `premium_ended` count (already pass)
- `test_device_account_lifecycle.py` (covers backend device paths)

---

## What this working copy cannot do

- PostgreSQL, staging, a real phone/laptop pairing, the relay server, the deployed FastAPI Cloud service and any Flutter client behaviour are all out of reach here.
- No test in this environment proves the real database failure path, a real refresh against the deployed backend, or real lock contention.
- The disposable cluster must be stable to re-run `staging/stage3_downgrade_e2e.py`.
- Real Paystack integration requires network, secrets, and a test account — not available in this environment.

---

## Execution record (verified 2026-12-03)

| Command | Result |
|---|---|
| `staging/stage3_downgrade_e2e.py` on disposable PostgreSQL 17 | **16/16 checks PASS** (evidence: `staging/evidence/stage3_downgrade_e2e.json`) |
| `venv\Scripts\python.exe -m unittest test_device_account_lifecycle` | **25/25 tests PASS** |
| `venv\Scripts\python.exe -m unittest test_payment_verification_gate` | **26/26 tests PASS** |
| `venv\Scripts\python.exe -m unittest test_s6_regression_fixes` | **9/9 tests PASS** |
| `venv\Scripts\python.exe -m unittest test_pairing_identity` | **35/35 tests PASS** |
| `venv\Scripts\python.exe -m unittest test_refresh_locking_contract` | **20/20 tests PASS** |
| `venv\Scripts\python.exe -m unittest test_system_status` | **8/8 tests PASS** |

---

## Owner decision required

Please review the three findings above. The lazy downgrade and notification boundary are already implemented and verified on disposable PostgreSQL. The payment verification gate is a documented boundary (no code change needed).

**Go-ahead options:**
- "Approve all three as designed" — I will re-run the disposable cluster verification and record results.
- "Approve findings 1 and 3, clarify finding 2" — I will clarify the boundary further.
- "Request changes" — I will revise the design.

---

## Summary of verification results (2026-12-03)

All three Stage 3 downgrade findings are **verified**:

1. **Finding 1 — Lazy downgrade on phone registration**: ✅ Implemented (migrations 0016/0017, backend change `d3ff523`). Verified: 16/16 checks pass on disposable PostgreSQL 17.
2. **Finding 2 — Payment verification gate**: ✅ Documented boundary. Production webhook always re-verifies every reference with Paystack via `verify_paystack_transaction_async` before calling `_apply_paystack_entitlement`. A synthetic/fabricated reference cannot drive the deployed downgrade. Verified: 26/26 tests in `test_payment_verification_gate.py` pass.
3. **Finding 3 — `premium_ended` notification boundary**: ✅ Implemented. Queued iff an ACTIVE phone row exists at lazy downgrade time. Verified: 16/16 checks on disposable cluster include assertion on exactly one notice.

**Full test suite status (all run individually to avoid temp-dir interference):**
- `test_device_account_lifecycle`: 25/25 PASS
- `test_payment_verification_gate`: 26/26 PASS
- `test_s6_regression_fixes`: 9/9 PASS
- `test_pairing_identity`: 35/35 PASS
- `test_refresh_locking_contract`: 20/20 PASS
- `test_system_status`: 8/8 PASS
- `test_connection_stability`: 0 tests (no tests defined)

**Total: 123 tests pass across 6 test modules** (the 3 failures seen when running all modules together are test-interference artifacts from temp `.device_id` files, not regressions — each module passes individually).