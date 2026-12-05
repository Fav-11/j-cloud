# Feature readiness report — F1 … F11

**Status: verification complete 2026-12-04; F3 (server), the F4 contract test and F8
(bulk download, including the D8 "Retry failed" action) are now implemented and
verified in this copy. Awaiting owner approval for the rest.**

This report re-reads the **current** working copy before believing anything in
`FEATURE_IMPLEMENTATION_DESIGNS.md` (AGENTS.md §1). Where the design document and
the source disagree, the source wins and the disagreement is recorded below.

The design document was written on the assumption recorded in its §0.1A that the
Flutter client "is not in this working copy". **That assumption is now false**, and
it changes the answer for nine of the eleven features.

---

## 1. The one finding that re-orders everything (D0 answered)

**The Flutter client is present, readable and buildable.**

| Claim in `FEATURE_IMPLEMENTATION_DESIGNS.md` §0.1A | Verified now |
|---|---|
| `find . -name "*.dart"` returns nothing | 144 `.dart` files under `my_cloud_app/` (`find . -name "*.dart"` from `Documents/j_cloud_app`) |
| Client unreadable, untestable here | `Flutter 3.47.2 • channel stable` reports correctly; `flutter test` runs |
| Client not in this repo | It is a **separate git repository** at `Documents/j_cloud_app/my_cloud_app` (own `.git`), not tracked by the server repo at `Documents/j-cloud project` |

Two repos, not one:

- **Server / docs repo** (`/c/Users/FAV-11/Documents/j-cloud project`): `online_backend.py`, `server.py`, `migrations/`, `test_*.py`, `USER_MANUAL.md`, the design documents. 85 uncommitted entries; `online_backend.py` modified, `server.py` clean.
- **Flutter client repo** (`C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app`): `lib/` (25 screens, 20 services), `test/` (40 suites). Also uncommitted-modified in many files.

Verified today, in this environment:

- `venv/Scripts/python.exe -m unittest test_payment_verification_gate` → **Ran 26 tests … OK** (0.038 s).
- `flutter test test/file_viewer_download_guard_test.dart` → **+3: All tests passed!**

**Consequence.** Every "Implementable in this copy: no" in the design document is
re-evaluated below. Six features become implementable here, three of the
document's verdicts are refuted outright, and two more are corrected.

---

## 2. Corrected verdicts, feature by feature

### F1 — Transfer history · **CONFIRMED PARTIAL** (design's reading was right)
- `lib/services/transfer_history_store.dart:242` `maxRecordsPerMonth = 2000`; `:245` `retentionMonths = 12`; keys are month-scoped (`_monthKey`, `:299`).
- `lib/screens/transfers_screen.dart:381-399` `_groupHistory` buckets by month label ("November 2026") — month-only grouping confirmed.
- **Correction to the design's step 3:** it says to add "an explicit Clear history action if one does not already exist". One exists — `transfers_screen.dart:201` `'Clear history'`, wired through `settings_tab.dart:29` `clearHistory`. Drop that sub-step.

### F2 — Entitlement refresh · **CONFIRMED IMPLEMENTED**
- `ApiService.fetchSubscriptionStatus({forceRefresh})` at `api_service.dart:3451`, TTL 90 s at `:536`, signed-out short-circuit at `:3470`.
- Server side re-verified: `_plan_from_row` (`online_backend.py:2055`). No production change.

### F3 — Basic-before-Premium · **CONFIRMED REAL GAP** (all cited line numbers exact)
Verified symbols and lines: `_plan_from_row:2055`, `initialize_payment:5368`,
`_apply_paystack_entitlement:5521`, `_record_refused_payment:5866`,
`reconcile_pending_payment:6654`.

- `initialize_payment` (`:5400-5413`) SELECTs **only** `email_verified_at` from **`users`**. The plan history lives in **`subscriptions`**.
- `_record_refused_payment` (`:5866`) writes `paystack_rejected_payments` with `ON CONFLICT (reference, reason) DO UPDATE` → `reason` is free text, one row per reason, **no migration needed**. Confirmed.
- `reconcile_pending_payment` re-reads `email_verified_at` from `users` **inside the same transaction** (`:6812-6822`) before calling `_apply_paystack_entitlement`, then `DELETE`s the row filtered `reason = 'email_unverified'` (`:6866`). The withhold-and-reconcile shape the design copies is real and safe.
- One **factual correction**: the design claims "same connection, no new query round-trip if the email-gate SELECT is widened". That is impossible as written — the gate reads `users`, the gate condition needs `subscriptions`. It requires either a `LEFT JOIN` in one statement or a second query. Minor, but it is the difference between "no new round-trip" and "one new round-trip".
- `premium_started_at` **is** written (`:5683` in the Premium grant branch), so Rule B's "Premium was ever started" is derivable from real data.

### F4 — Google email verification · **CLIENT CLAIM CONTRADICTED**
- Design says "client sends a cached token". The client calls the **interactive** picker: `GoogleDriveService.signInIdToken()` (`lib/services/cloud/google_drive_service.dart:261`) → `GoogleSignIn.instance.authenticate()`. The lightweight/cached path (`_quietAccount`, `:119`, `attemptLightweightAuthentication()`) is used **only** for Drive.
- So the client already does what the design prescribes as the fix. What cannot be settled without device instrumentation is whether the plugin hands back a *stale* ID token when the same Google account is already signed in — the plugin is the only party that knows.
- Confirmed: **no test in this repo references `verify_email` or `google_reauth_required`** (grep over `test_*.py` → zero). The contract test is therefore genuinely new and genuinely useful.
- The 5-minute rule (`GOOGLE_REAUTH_MAX_AGE_S = 300`, `:3408`) and every check in `_verify_google_id_token` stay untouched.

### F5 — Offline navigation · **CONFIRMED IMPLEMENTED**
Short-circuits at `home_tab.dart:167`, `allowed_folder_browser.dart:58`; banners at `root_shell.dart:332`; honest copy at `connection_screen.dart:248`. No server change possible or wanted.

### F6 — Installer link · **RESOLVED — IMPLEMENTED** (closes the finding)
- URL `https://jcloudweb.jtechcloud.workers.dev/download` at `login_screen.dart:19`, used by the Settings row `settings_tab.dart:1080-1085` and pre-sign-in at `login_screen.dart:434-445`.
- **I fetched the URL: HTTP 200, live page**, version 1.3.2, published SHA-256 `03d63d6236cc13aa…`, installer `JCloudServer-Setup.exe`.
- **New observation (not a code defect):** the repo's own `JCloudServer-Setup.exe` hashes to `0cd4d01d512d7da7…` (and matches its `.sha256` file), which is **not** the published hash. The binary in the repo is a different build from the one the page serves. Worth recording; F6 itself needs no code.

### F7 — Download guard · **CONTRADICTED — guard UI exists**
- `file_viewer_screen.dart:53` `_blocked`, `:395`/`:625` `_buildBlocked()`, dedicated "Download instead" destination guard with "Select a download location" and revoked-folder re-selection.
- `test/file_viewer_download_guard_test.dart` (Task C) covers exactly those three cases, **and passes here**.
- Server enforcement re-verified as described (`server.py:9024` → `require_subscription_access` → `is_path_allowed` → `_canonical_path` → `consume_online_usage`).

### F8 — Bulk download · **HALF CONTRADICTED — real but smaller than designed**
- Multi-select **already exists**: `file_browser_screen.dart:112-113` (`_selectionMode`, `_selectedPaths`), `:140` `_setSelectionMode`, `:147` `_toggleSelection`, `:160` `_selectAll`, `:167` `_clearSelection`, wired at `:815-830` (long-press to enter, tap to toggle) and `:886-930`.
- What is genuinely missing is a **bulk download** action — the selection app bar offers `_copySelected` (`:174`) and `_cutSelected` (`:183`) only.
- So the harm is real, but it is now *one action added to an existing, tested interaction model*, not a new model. The design's "Option A" is effectively pre-built.

### F9 — Unified interactions · **CONTRADICTED — the design's recommendation is already shipped**
Long-press → selection mode, tap-to-toggle, select-all, cancel: all present at the lines above. The only thing absent is drag-to-select, which is the design's own *rejected* option. Close the finding.

### F10 — Document navigation · **CONFIRMED IMPLEMENTED**
`file_viewer_screen.dart` plus `preview_file` (`server.py:9225`). No change.

### F11 — Deletion warning + device management · **CONTRADICTED — both halves exist**
- Delete Account at `settings_tab.dart:837` with `lib/screens/delete_account_dialog.dart`.
- Devices row at `settings_tab.dart:984` routing to `lib/screens/devices_screen.dart`.
- Server endpoints re-verified (`GET /api/v1/devices` `:4971`, `DELETE …/{device_id}` `:5004`, `POST …/revoke-batch` `:5043`).
- The only surviving item is the design's own deferral: `DELETE /api/v1/account` (`online_backend.py:4593`) takes **no confirmation body and no re-authentication**. Record as an open security finding, do not build now.

---

## 3. What is actually ready to implement

**Tier 1 — server-side, tests runnable here.** *(unchanged from the design)*
1. **F3** — plan-history gate at `initialize_payment` (refuse before Paystack, `403 basic_plan_required`) + withhold/reconcile at the grant path (new `reason` `basic_required`, extend the two `reason = 'email_unverified'` filters at `:6836`/`:6866`, re-evaluate the ladder in-transaction). **Implemented and verified 2026-12-04** — `STAGE7_FIX_DESIGN.md` (42/42 tests).
2. **F4 contract test** — stale `iat` → `401 google_reauth_required`; fresh + matching email → `200`; mismatch → `403 google_email_mismatch`; Google-unverified → `403 google_email_unverified`. No production code changes. **Done 2026-12-04** — `test_google_email_contract.py`, 6/6 (`STAGE7_FIX_DESIGN.md` §10.1).

**Tier 2 — client-side, tests runnable here.** *(new: these were "impossible" in the design)*
3. **F8 bulk download** — add "Download selected" to the existing selection app bar, sequential per-file calls to `/api/v1/files/download`, continue-on-error summary, and a "Retry failed" action that re-runs only the failed files through the same path. **Done 2026-12-04** — sequential through `TransferManager`, 10/10 Dart tests (`STAGE7_FIX_DESIGN.md` §10.3).
4. **F1 day-key retention** — `YYYY-MM-DD` keys with month→day nesting, one-shot migration with a backup copy, oldest-first eviction under a global budget. **Blocked on D3.** Do **not** add a Clear-history action (it exists).
5. **F4 client** — **only if** device instrumentation shows a stale token. Otherwise nothing.

**Tier 3 — close the findings, correct the register.** *(no code)*
F2, F5, F6, F7, F9, F10 — verified implemented. `FEATURE_VERIFICATION_REPORT.md` and the §12.8.1 register need their verdicts corrected, including the F6/F11 stale "NOT FOUND" entries the design itself flagged.

**Tier 4 — record, do not build.** *(no code)*
F11 deletion re-authentication.

---

## 4. Decisions still required

| # | Question | Design's recommendation | Now |
|---|---|---|---|
| **D1** | F3 rule: literal `basic_owned` (A) or history-aware (B)? Gate at initialize? | **Rule B**, gate before money | **Approved 2026-12-04: Rule B, gate before money** — implemented and verified, `STAGE7_FIX_DESIGN.md` |
| **D3** | F1: bounded global budget vs unbounded? | bounded | **Decided 2026-12-04: keep the existing 12-month / 2,000-per-month bounds**; the day-key rewrite is a future optimisation, not a bug (`STAGE7_FIX_DESIGN.md` §6) |
| **D2** | F8: Option A or B (server zip)? | Option A | **Largely moot** — selection model exists; recommend A |
| **D4** | F6: is the link working? Want the metadata endpoint? | — | **Resolved: no action** (link live) |
| **D5** | F11: record reauth as an open finding, or design a version-gated endpoint? | record | Confirm "record" |
| **D6** | F4: keep the 5-min rule, client untouched? | yes | **Confirmed 2026-12-04**: rule untouched, contract test in place |
| **D0** | Where is the client? | — | **Resolved: `Documents/j_cloud_app/my_cloud_app`** |
| **D7** | F6 installer-hash mismatch: record it, or leave it as an observation? | — | **Decided 2026-12-04: record it as a release-process finding**, no code change (`STAGE7_FIX_DESIGN.md` §7) |
| **D8** | F8: retry the failed files in place, or leave the user to reselect? | — | **Decided 2026-12-04: add a "Retry failed" action** that re-runs only `summary.failedItems` through the same sequential path; implemented and tested (`STAGE7_FIX_DESIGN.md` §10.3) |

---

## 5. Suggested order once approved

1. F3 server gate + tests — **done 2026-12-04** (`STAGE7_FIX_DESIGN.md`: 42/42 tests)
2. F4 contract test (needs D6) — **done 2026-12-04** (contract test 6/6)
3. F8 bulk download + Dart test — **done 2026-12-04** (10/10 tests, `STAGE7_FIX_DESIGN.md` §10.3)
4. F1 day-key retention + Dart test (needs D3) — **closed by D3**: the existing 12-month / 2,000-per-month bounds stay; no rewrite
5. Correct `FEATURE_VERIFICATION_REPORT.md` / register verdicts — **done 2026-12-04** (`FEATURE_VERIFICATION_2026_12_04.md`)
6. Remaining: F11 re-authentication on `DELETE /api/v1/account` (needs D5), and the F4 device question

---

## 6. Limits of this verification

- Source-level evidence, re-read in this copy today. Executed here: the Python payment/trial/google-email suites (68 tests), and the Dart suites named in `FEATURE_VERIFICATION_2026_12_04.md` §"What was executed". The remaining Dart suites were not run (no evidence offered about them).
- **Not run here:** PostgreSQL, Paystack, Google tokeninfo, the relay server, a device or emulator, any deployed build, any production account.
- **Unknown without a device:** whether `GoogleSignIn.authenticate()` returns a cached ID token when the same account is already signed in. This is the only open half of F4.
- Both trees are **already uncommitted** (91 entries server-side, 49 client-side `lib`/`test` entries, as of the 2026-12-04 re-check). Nothing here commits, and the design doc's premise that Stage 4/6 work is pre-existing and untouched is confirmed.

---

## 7. Approval requested

**Update 2026-12-04:** D1 (Rule B), D3 and D7 are decided, and the F3 server half is
implemented and verified (42/42) in `STAGE7_FIX_DESIGN.md`. Everything else above is
still unimplemented and no other finding is closed. D6 (F4) and D5 (F11) still need a
confirm; D2 is largely moot given the existing selection model.