# Feature verification — all 11, 2026-12-04

**Scope:** re-check every feature (F1–F11) against the code as it exists **now**, after
the F3 server/client work and the F8 bulk download landed. Source-level evidence plus
the checks that were actually executed here. This document does not rewrite the older
reports; it records the current verdicts and what closed or still holds each one.

Legend: **PASS** = implemented and consistent with its design; **PARTIAL** = a named
part is deliberately absent or open; **FAIL** = contradicted by the source.

| # | Feature | Verdict | What decides it |
|---|---|---|---|
| F1 | Persistent transfer history | **PARTIAL (by design)** | Month grouping and 12-month / 2,000-per-month caps exist and are enforced; day-key grouping was not built (D3 decision) |
| F2 | Entitlement refresh | **PASS** | 90 s client TTL, `forceRefresh` bypass, server lazy Premium expiry |
| F3 | Basic-before-Premium | **PASS (source + tests; not deployed)** | Gate at initialize, all three grant paths withhold, reconcile re-checks in-transaction, client `can_buy_premium` gate |
| F4 | Google email verification | **PASS (server) / device question open** | 5-minute rule and codes unchanged and pinned by a new contract test; the client already uses interactive sign-in |
| F5 | Offline navigation | **PASS** | Offline short-circuits and honest banners/copy in the client |
| F6 | Installer link | **PASS (link live; hash mismatch recorded)** | Page answers 200, version 1.3.2; repo binary still differs from the published one (D7) |
| F7 | Download guard | **PASS** | UI guard + server chain; 3/3 guard tests pass |
| F8 | Bulk download | **PASS (source + tests; not built)** | "Download selected", strictly sequential queue, continue-on-error summary, Retry failed; 10/10 tests |
| F9 | Unified interactions | **PASS** | Long-press selection, tap toggle, select-all, cancel (drag-to-select was the design's rejected option) |
| F10 | Document navigation | **PASS** | `preview_file` route and the details sheet opens the viewer |
| F11 | Deletion warning + devices | **PARTIAL (reauth open)** | Warning dialog and device revoke exist; `DELETE /api/v1/account` still takes no re-authentication |

---

## Evidence, feature by feature

### F1 — transfer history
`transfer_history_store.dart:242` `maxRecordsPerMonth = 2000`; `:245`
`retentionMonths = 12`; `:311` `_cutoffMonth`; `:496` a record older than the cutoff
is not written; `:520` `_trim` keeps the newest 2,000; `:621` `pruneAllAccounts` sweeps
at app start. `transfers_screen.dart:381` groups by month label
(`'${_fullMonths[local.month - 1]} ${local.year}'`), and `:201` has "Clear history",
wired through `settings_tab.dart:29,37`. The "by day" half of the original report is
absent by decision (D3): the day-key rewrite is a data migration with no user-visible
benefit today. **Partial, intentionally.**

### F2 — entitlement refresh
`api_service.dart:551` `subscriptionStatusTtl = Duration(seconds: 90)`; `:3469`
`forceRefresh` bypasses the cache; `:3526` parses the fresh payload. Server side
`get_subscription_status` (`online_backend.py:2338`) resolves paid Premium → trial →
Basic → Locked and persists a lazy Premium expiry on the same connection. Calls that
must be fresh (`root_shell.dart:188`, the plan screen) pass `forceRefresh: true`.
**PASS.**

### F3 — Basic-before-Premium
Server: `_premium_history_allowed` (`online_backend.py:5379`) and the coded gate at
initialize (before Paystack); the webhook answers 422 with reason `basic_required`;
`/verify` answers coded 403 and records it; reconcile re-checks the ladder inside its
apply transaction and its attempt/delete filters accept both reasons. Status now
publishes `can_buy_premium` (`:2307`, filled at `:2410`).
Client: `api_service.dart:504,510,520,3526` parses the hint; `subscription_screen.dart:61,309`
tracks it; `:395` handles the 403 and refreshes; `:1002` renders the disabled
"Unlock Basic first" card. **PASS at source and in tests; the backend carrying it is
not deployed, so the live endpoint still fail-opens on the absent field.**

### F4 — Google email verification
`GOOGLE_REAUTH_MAX_AGE_S = 300` (`online_backend.py:3408`); `_verify_google_id_token`
(`:3449`) checks `aud`, `iss`, `exp`/`iat` skew, `sub`, `email`, and raises
`403 google_email_unverified`; `verify_email` (`:3942`) raises
`401 google_reauth_required` past 300 s and `403 google_email_mismatch` on a different
account, then writes with `COALESCE`.
`test_google_email_contract.py` pins all four outcomes plus the exact 300 s boundary
and the `aud` check — **6/6 alone, 68/68 with the payment and trial suites**.
Client: `google_drive_service.dart:261` uses
`GoogleSignIn.instance.authenticate()` (interactive), and both verification entry
points call it (`settings_tab.dart:266,309`, `subscription_screen.dart:443`). The
design's "client sends a cached token" claim is contradicted by the source. The only
open question is whether the plugin itself returns a stale ID token for an
already-signed-in account; that needs device instrumentation, not a code change.
**PASS on the server contract; one device question remains.**

### F5 — offline navigation
`home_tab.dart:167` and `allowed_folder_browser.dart:58` short-circuit requests that
cannot succeed offline; `root_shell.dart:332` shows the banner driven by
`connectionRestored`/`isOffline`; `connection_screen.dart:248` says "Your laptop is
offline or not on this network." **PASS.**

### F6 — installer link
`login_screen.dart:20` and the Settings row (`settings_tab.dart:1098`) point at
`https://jcloudweb.jtechcloud.workers.dev/download`. Fetched today: **HTTP 200**,
version **1.3.2**, published SHA-256
`03d63d6236cc13aa0be7236aee81d10199ffcb51f8e2142c5e3b64b29269884b`. The repo's
`JCloudServer-Setup.exe` still hashes to `0cd4d01d…` and matches its own `.sha256`,
so the repo copy is a different build from the published one — recorded as D7
(release-process finding, no code change). **Link PASS.**

### F7 — download guard
`file_viewer_screen.dart:53` `_blocked`, `:395` routes to `_buildBlocked()`, `:625`
renders the destination guard. Server: `download_file` (`server.py:9024`) requires
`require_subscription_access`, checks `is_path_allowed`, canonicalises with
`_canonical_path`, then consumes usage. `flutter test
test/file_viewer_download_guard_test.dart` → **3/3 passed** (no folder, revoked
permission, usable folder). **PASS.**

### F8 — bulk download
`file_browser_screen.dart:211` `_downloadSelected` (same destination gate, files only,
folders reported as skipped); `:1325` the "Download selected" action in the existing
selection app bar; `transfer_manager.dart:537` `downloadBulkSequentially` waits for
each `enqueueDownload` task to settle before queueing the next, so it is strictly
sequential and still respects `maxConcurrent`; `:25,38,89` the item/summary/path
types, with duplicate names disambiguated. The summary keeps the failed items whole,
so the snackbar's **Retry failed** action (`app_snack_bar.dart` gained an optional
`SnackBarAction`) re-runs only those files through the same path. `flutter test
test/bulk_download_test.dart` → **10/10**; adjacent transfer suites → **35/35**;
download-guard suite still **3/3**. **PASS at source and in tests; not in a build.**

### F9 — unified interactions
`file_browser_screen.dart:163` select-all, `:919`/`:1018` tap-to-toggle, `:924`/`:1023`
long-press to enter selection, `:1322` the selection app bar. Drag-to-select is absent
— that was the design's own rejected option. **PASS.**

### F10 — document navigation
`preview_file` exists (`server.py:9225`), and the file details sheet opens
`FileViewerScreen` (`file_details_sheet.dart:126`) for supported documents.
**PASS.**

### F11 — deletion warning + device management
`settings_tab.dart:837` Delete Account; `delete_account_dialog.dart:33,101` lists what
is removed and says "This cannot be undone"; `settings_tab.dart:967,984` the Devices
row; `devices_screen.dart` distinguishes the phone from laptops and revokes by device.
Server endpoints exist (`online_backend.py:4983,5017,5056`). **The open finding
stands:** `DELETE /api/v1/account` (`online_backend.py:4605`) takes only
`get_current_user` — no confirmation body, no re-authentication. Recorded, not built.
**PARTIAL.**

---

## What was executed for this verdict

- `venv\Scripts\python.exe -m unittest test_trial_entitlement test_payment_verification_gate test_google_email_contract` → **68 tests, OK**.
- `dart analyze lib/services/transfer_manager.dart lib/screens/file_browser_screen.dart` (and earlier the two F3 client files) → **No issues found!**
- `dart analyze lib` → **No issues found!** (`dart analyze lib test` reports 10 pre-existing
  warnings/infos in test files this pass did not touch: `net_timing_probe`,
  `relay_laptop_device_id(_selection)`, `secure_pairing_*`, `recovery_interrupted_pairing`).
- `flutter test test/file_viewer_download_guard_test.dart` → **3/3**.
- `flutter test test/bulk_download_test.dart` → **10/10**.
- `flutter test test/transfer_history_store_test.dart test/transfer_details_sheet_test.dart test/home_folder_actions_test.dart` → **35/35**.
- `flutter test test/premium_plan_gate_test.dart` and
  `test/subscription_verification_result_test.dart` → **4/4 each**.
- Fetched the installer page (HTTP 200, version and digest above).

## What this verdict does not establish

- No deployment: the live FastAPI Cloud backend predates F3 (it has no
  `basic_plan_required`, `basic_required`, or `can_buy_premium`), and the client
  changes are not in an installed build.
- No PostgreSQL, Paystack, Google tokeninfo or relay server was exercised; those are
  faked in the suites.
- No device or emulator run: the F4 stale-token question, the F3 locked Premium card,
  and real bulk-download bytes remain unobserved on hardware.
- Production data was not read for this pass.
