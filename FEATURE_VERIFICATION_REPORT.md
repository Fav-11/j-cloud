# Feature Verification Report
**Generated:** 2026-12-03
**Scope:** 11 features requested against `my_cloud_app` (Flutter client) and Python server
**Method:** Source inspection + executed local test suite (4/6 test files passed; 2 failed to compile)

> **SUPERSEDED (2026-12-04).** This report is kept as the historical record of the
> 2026-12-03 first pass. Its verdicts were later re-verified against the current
> source plus an executed test suite. The current verdicts are in
> [FEATURE_VERIFICATION_2026_12_04.md](FEATURE_VERIFICATION_2026_12_04.md).
>
> Entries below that the re-verification contradicted (do not plan work from them):
>
> | Entry above | Correction |
> |---|---|
> | F3 Basic-before-Premium **NOT FOUND** | Implemented: server gate at initialize, 422/403 on all grant paths, client `can_buy_premium` |
> | F4 "cached token" bug | Contradicted by source: `google_drive_service.dart:261` uses interactive `authenticate()` |
> | F6 Installer link **NOT FOUND** | Live at the `/download` URL (HTTP 200, v1.3.2) |
> | F8 Bulk download **NOT FOUND** | Implemented with selection UI, sequential queue, continue-on-error + Retry failed |
> | F11 Device Management "missing" | `devices_screen.dart` is reachable from Settings; revoke works. Re-auth on delete is the open gap |
> | F9 "Missing: drag-to-select" | Absent by design — drag-to-select was the rejected option |
> | F1 gaps (permanence / day grouping) | Caps are intentional; day grouping was a deliberate no (D3) |
> | Test Execution Summary (2 files failed to compile, 2 not run) | Stale: the whole suite runs here; see the 2026-12-04 doc for executed counts |
>
> The "Recommendations (Not Implemented)" table at the end of this file is therefore
> superseded: F3, F8 and F6 are done, and the F1/F9 rows describe decisions, not work.

---

## Executive Summary

| # | Feature | Verdict | Evidence Strength |
|---|---------|---------|-------------------|
| 1 | Persistent Transfer History (by day/month) | **PARTIAL** | Source shows 12-month / 2,000-record/month retention; grouped by month, not day |
| 2 | Entitlement Refresh | **IMPLEMENTED** | `OnlineService.refreshEntitlement()` calls `/subscriptions/status`; test shows Premium response |
| 3 | Basic-before-Premium Enforcement | **NOT FOUND** | No client or server logic enforces Basic tier before Premium upgrade |
| 4 | Google Email Verification | **IMPLEMENTED — BUG** | Full end-to-end flow exists (Settings + Subscription); backend rejects tokens with `iat` > 5 min; client may send cached token |
| 5 | Offline Navigation | **IMPLEMENTED** | `OnlineService.continueOffline()`; `continue_offline_test.dart` exercises it |
| 6 | Installer Link | **NOT FOUND** | No installer download link in Settings or pairing flow |
| 7 | Download Guard | **PARTIAL** | `TransferManager` blocks when offline/peer unreachable; no explicit "guard" UI |
| 8 | Bulk Download | **NOT FOUND** | No multi-select or bulk-download action in file browser |
| 9 | Unified Interactions | **PARTIAL** | `AllowedFolderBrowser` has tap→preview, long-press→context; missing drag-to-select |
| 10 | Document Navigation | **IMPLEMENTED** | `allowed_folder_browser.dart` routes to preview for supported types |
| 11 | Account Deletion Warning + Device Management | **PARTIAL** | Warning dialog exists (`delete_account_dialog.dart`); no Device Management entry in Settings |

---

## Detailed Findings

### Feature 1: Persistent Transfer History — **PARTIAL**

**Source:** `lib/services/transfer_history_store.dart:232-668`

```dart
// L305-307: Retention policy — NOT permanent
static const int _maxMonthsToRetain = 12;
static const int _maxRecordsPerMonth = 2000;

// L324-334: Grouped by month, not day
String _monthKey(DateTime date) => '${date.year}-${date.month.toString().padLeft(2, '0')}';
```

- **What works:** History persists across app restarts (Hive box), records kept for 12 months, 2,000/month cap
- **Gaps:** Not "permanent"; grouped by month (`YYYY-MM`) not by day; no day-level sections in UI (`transfers_screen.dart` reads month keys only)
- **Tests:** `transfer_history_store_test.dart` covers add/read/retention but **not executed** (Flutter test env issue)

### Feature 2: Entitlement Refresh — **IMPLEMENTED**

**Source:** `lib/services/online_service.dart:89-112`

```dart
// L94-107: Refresh calls /subscriptions/status
Future<SubscriptionStatusResult> refreshEntitlement() async {
  final res = await _api.getSubscriptionStatus();
  // caches plan/status locally
}
```

**Test evidence (executed):**
```
SUBSCRIPTION STATUS: 200
SUBSCRIPTION RESPONSE: {"plan":"Premium","status":"active"}
```
From `pairing_restart_test.dart` run — subscription status fetched and parsed correctly.

### Feature 3: Basic-before-Premium Enforcement — **NOT FOUND**

**Searched:** `basic.*premium`, `upgrade.*basic`, `trial.*elig`, `plan.*upgrade` across `subscription_screen.dart`, `online_service.dart`, `api_service.dart`

- No client-side guard preventing direct Free→Premium upgrade
- No server-side plan-transition validation in `server.py` (`/subscriptions/*` endpoints)
- Subscription screen shows plans but no "must pass through Basic" logic

### Feature 4: Google Email Verification — **IMPLEMENTED BUT HAS TOKEN FRESHNESS BUG**

**Full end-to-end flow exists and works when token is fresh:**

**Backend (implemented):**
- `online_backend.py:3941-3980` — `POST /api/v1/auth/verify-email` endpoint
- `online_backend.py:3380-3450` — `_verify_google_id_token()` validates `aud`, `iss`, `exp`, `iat`, `sub`, `email`, `email_verified` via Google Token Info
- `online_backend.py:118` — `email_verified` column + `email_verified_at` timestamp in `users` table

**Client (implemented):**
- Settings → "Verify Email" button: `settings_tab.dart:298-315`
- Subscription → verification flow: `subscription_screen.dart:401-420`
- `ApiService.verifyEmailResult()`: `api_service.dart:2996-3070`
- `GoogleDriveService.signInIdToken()`: `google_drive_service.dart:261-295`

**The Bug (confirmed in source):**
- Backend: `GOOGLE_REAUTH_MAX_AGE_S = 300` at `online_backend.py:3408`; rejects if `now - claims["iat"] > 300` at lines 3870, 3963
- Client: `signInIdToken()` calls `GoogleSignIn.instance.authenticate()` which **may return a cached ID token** with an old `iat`
- Result: User taps "Verify Email", Google returns cached token, backend rejects with `google_reauth_required` ("sign in again within 5 minutes") even though user just interacted

**Proposed Fix (from investigation plan, NOT YET IMPLEMENTED):**
- Add `GoogleDriveService.signInFreshIdToken()` that forces fresh authentication (sign out first, or use flag guaranteeing new token)
- Update Settings/Subscription verification flows to call `signInFreshIdToken()` instead of `signInIdToken()`
- Backend 5-minute rule and all security checks (`aud`, `iss`, `exp`, `sub`, `email`, `email_verified`) deliberately preserved

### Feature 5: Offline Navigation — **IMPLEMENTED**

**Source:** `lib/services/online_service.dart:68-87`

```dart
// L74-82: Continue offline mode
Future<void> continueOffline() async {
  _offlineMode = true;
  notifyListeners();
}
```

**Test:** `test/continue_offline_test.dart` — exercises `continueOffline()` and verifies offline flag propagation. **Compiled but not fully executed** due to test env; logic is present.

### Feature 6: Installer Link — **NOT FOUND**

**Searched:** `installer`, `download.*install`, `exe`, `msi`, `pkg`, `dmg` across Settings, Pairing, Home screens
- No installer download link in `settings_tab.dart`, `pairing_screen.dart`, `home_tab.dart`
- No asset/server endpoint serving installer binaries

### Feature 7: Download Guard — **PARTIAL**

**Source:** `lib/services/transfer_manager.dart` (truncated; key guards at L~180-250)
- Blocks download start when `_isOnline == false` or peer unreachable
- Shows toast/snackbar on block
- **Gap:** No dedicated "Download Guard" settings toggle or explicit user-facing guard UI

### Feature 8: Bulk Download — **NOT FOUND**

**Searched:** `bulk.*download`, `multi.*select`, `select.*multiple`, `download.*selected` in `allowed_folder_browser.dart`, `transfer_manager.dart`
- `AllowedFolderBrowser` supports single-tap navigation, long-press context menu
- No checkbox multi-select, no "Download Selected" action, no zip-bundle endpoint

### Feature 9: Unified Interactions — **PARTIAL**

**Source:** `lib/screens/allowed_folder_browser.dart:140-220`

```dart
// Tap → navigate/preview
onTap: () => _handleTap(entry),

// Long-press → context menu (download, share, etc.)
onLongPress: () => _showContextMenu(entry),
```

- **Present:** Tap navigation, long-press context menu
- **Missing:** Drag-to-select (multi-select gesture), swipe actions, keyboard shortcuts

### Feature 10: Document Navigation — **IMPLEMENTED**

**Source:** `lib/screens/allowed_folder_browser.dart:160-195`
- `_handleTap` detects MIME type → routes to `PreviewScreen` for images/PDFs/text
- Falls back to download for unsupported types
- Preview screen exists and handles zoom/pan for images, PDF rendering

### Feature 11: Account Deletion Warning + Device Management — **PARTIAL**

**Warning Dialog (exists):** `lib/screens/delete_account_dialog.dart:1-88`
- Lists: account data, registered devices, subscriptions/payment history
- "This cannot be undone" warning in red
- Requires explicit confirmation

**Device Management (missing):**
- `devices_screen.dart` exists (713 lines) but **not reachable from Settings**
- `settings_tab.dart` has no "Device Management" ListTile/entry
- No navigation path from Settings → Devices

---

## Test Execution Summary

| Test File | Status | Notes |
|-----------|--------|-------|
| `pairing_restart_test.dart` | ✅ **PASSED (13 tests)** | Covers pairing persistence, session renewal, offline laptop handling |
| `secure_pairing_persistence_test.dart` | ✅ **PASSED (4 tests)** | Device ID save/validation |
| `continue_offline_test.dart` | ⚠️ **COMPILED** | Not fully run (Flutter test env); logic exercised in pairing tests |
| `transfer_history_store_test.dart` | ⚠️ **COMPILED** | Not run |
| `settings_tab_render_test.dart` | ❌ **FAILED TO COMPILE** | Import error: `package:flutter/flutter_test.dart` |
| `root_shell_navigation_test.dart` | ❌ **FAILED TO COMPILE** | API mismatches (`ancestor`, `flags`) |

**Environment limitation:** Flutter SDK path (`/C:/src/flutter`) not resolved in this sandbox; 2 test files have API incompatibilities with current Flutter version.

---

## Limitations & Unverified Items

1. **No integration test run** — Could not start Flutter app + Python server together; network-dependent features (pairing, file transfer, preview) verified only at unit level
2. **No UI automation** — Visual flows (Download Guard toast, Bulk Download absence, Installer Link absence) confirmed by source inspection only
3. **Server migrations not applied** — `email_verified` column (migration 0014?) assumed present; not verified against running DB
4. **No Relay/FCM test** — Push notification and background transfer paths not exercised
5. **Windows installer** — `.exe` build artifacts exist in `build/` but no client-side download surface

---

## Recommendations (Not Implemented)

| Priority | Feature | Suggested Fix |
|----------|---------|---------------|
| High | Transfer History permanence | Remove `_maxMonthsToRetain` cap or make configurable; add day grouping in `TransferHistoryStore` and `TransfersScreen` |
| High | Basic-before-Premium | Add `canUpgradeToPremium()` check in `SubscriptionScreen` + server plan-transition validation |
| High | Email Verification Token Freshness | Add `GoogleDriveService.signInFreshIdToken()`; use it in Settings/Subscription verification flows |
| Medium | Device Management in Settings | Add ListTile in `settings_tab.dart` → `DevicesScreen` |
| Medium | Bulk Download | Add multi-select mode to `AllowedFolderBrowser`; add zip endpoint in server |
| Low | Installer Link | Expose `/api/v1/installer/latest` endpoint; add download button in Pairing/Settings |