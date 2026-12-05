# Stage 7 — RootShell offline indicator never appeared

Recorded 2026-12-04. AGENTS.md §1/§2/§3: evidence with file:line, smallest
change, rejected alternative, and what was actually run.

## §1.1 What the finding claims, and is the mechanism named correctly?

Claim: with `RootShell` mounted and no laptop paired (the app's default
state), the persistent "laptop offline" indicator never appeared.

- `ApiService._connectionMode = 'offline'` — `lib/services/api_service.dart:594`,
  so `ApiService.isOffline` (`api_service.dart:818`) is **true from the
  first frame**, not after some later transition.
- `ConnectionSnackbar._visible` starts null and is written only by
  `_onConnectionChanged()` / `_onOnlineUnreachableChanged()` /
  `_sync()` (`lib/widgets/connection_snackbar.dart:104-186`).
- Those two handlers are **only** ever invoked as `ValueNotifier`
  listeners. A `ValueNotifier` notifies on *change* only. Both
  `connectionRestored` and `onlineUnreachable` are constructed
  `false` (`api_service.dart:562,566`) and nothing changes them during
  the test, so no listener ever fires and `_visible` stays null.

The widget's own comment claimed "a listener that fires for the first
time after mount picks up an already-offline laptop with no initState
probe". That is the mechanism error: there is no first-time callback.

Observed failure (run in this environment):

```
Expected: exactly one matching candidate
  Actual: _TextContainingWidgetFinder:<Found 0 widgets with text containing Laptop offline: []>
```

at `test/stage1_ui_test.dart:83`.

## §1.2 Who calls this, and what breaks if its behaviour changes?

Callers: `RootShell.build` — `lib/screens/root_shell.dart:204`. Single
call site. Tests referencing the indicators:
`stage1_ui_test.dart`, `continue_offline_test.dart`,
`root_shell_navigation_test.dart`.

## §1.3 Trust domain

Local-only UI. No credentials, no server. The change adds no
authentication surface.

## §1.4 Smallest change, and the rejected larger one

Applied: seed both notifiers explicitly in `initState` after adding the
listeners (`connection_snackbar.dart:114-115`, the seeded
`_onConnectionChanged()` / `_onOnlineUnreachableChanged()` calls, with the
explanatory comment at 108-113). The seeded calls take the
same code path as a real transition, hit the existing
`_lastConnectionRestored == null` "first observation" branch, so they
**cannot** clear a dismissal latch, and then call the unchanged `_sync()`.

Rejected: making `_visible` a getter over `_desired()` (dropping the
cached field). That is a wider refactor of the same file's transition
logic for no behavioural gain and it makes `_dismiss`'s `_visible = null`
assignment unsound.

## §1.5 Does it work end to end?

`RootShell` pumps → `ConnectionSnackbar.initState` runs
`_onConnectionChanged()` → `restored = false`, `first = true` → no
dismissal clearing → `_sync()` → `_desired()` → `ApiService.isOffline`
is true, `_dismissedLaptop` is false → `_BannerKind.laptopOffline` →
`setState` → `build` returns the `FloatingSnackbar` titled
'Laptop offline'. The online/pair prompts follow the same path with
their current values, so nothing else changes on the first frame.

## §1.6 What this working copy cannot do

No device, no live laptop, no relay. Only unit-level widget tests run
here.

## §1.7 What verifies it, and was it run here?

`test/stage1_ui_test.dart` (the widget expectation), plus
`continue_offline_test.dart`, `root_shell_navigation_test.dart`,
`transfer_history_store_test.dart`, `settings_tab_render_test.dart` and
`flutter analyze` over `lib/` and `test/`. All executed here; results
reported in the reply.

## §3 Residual risk

Dismissal-and-return is preserved, not tested by the seeded path: a
real `false -> true -> false` cycle on `connectionRestored` still clears
`_dismissedLaptop`. No new test covers that cycle; noted rather than
claimed.