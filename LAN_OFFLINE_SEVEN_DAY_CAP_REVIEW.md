# Review of the 7-day cap (`DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS`)

**Date:** 2026-12-18
**Subject:** the age cap added by owner decision 11 of `LAN_OFFLINE_FIX_DESIGN.md`
§3.1 — "Cap at 7 days; an older record no longer grants LAN offline fallback".
**Question asked:** does the chosen day limit have a repercussion in user experience,
or does it weaken the security of the project?
**Status:** investigation only. No code changed by this review. Per AGENTS.md §2,
any change proposed in §4 below is reported for the owner's go-ahead first.

---

## 1. What the cap actually is, verified against source

| Item | Evidence |
|---|---|
| Constant | `DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS = 7 * 24 * 60 * 60` — `server.py:3099` |
| State file | `.device_last_verified` (DPAPI via `_write_secret`) — `server.py:3117` |
| Read rule | `_last_verified_device_active()` — `server.py:3195-3257` |
| Write rule | `_persist_last_verified_device()` only from `_cache_device_status()` — `server.py:3155-3170`, called solely at `server.py:2844-2847` under `if online_status == "active" and verified_online:` |
| Only real verification refreshes it | comment + condition at `server.py:2834-2847`; a cache skip (`server.py:2600-2607`) or an offline fallback never writes |
| Clearing | explicit 404 (`server.py:2733-2745`), non-active verdict (`server.py:2800-2835`), refresh refusal 401/403 (`server.py:2694-2701`), `_handle_revocation` (`server.py:14100`) |
| Log when expired | `server.py:3235-3243` (info level) |

**Verified behaviour (run in this working copy):**

```
venv/Scripts/python.exe -m pytest test_lan_offline.py -q           -> 24 passed
venv/Scripts/python.exe -m pytest test_require_auth_failures.py -q -> 9 passed
```

The suite covers the cap directly: `test_expired_persisted_record_refuses_lan_fallback`
(a record at `cap + 1` s returns 503 `laptop_signin_unavailable`) and
`test_fresh_cache_skip_does_not_extend_persisted_timestamp` (a fresh in-memory
verdict does not push `verified_at` forward, so the cap cannot be reset offline).
Both pass here. The `PytestUnhandledThreadExceptionWarning` about
`DISCOVERY_PORT` bind is pre-existing test-environment noise, unrelated.

---

## 2. Is 7 days dead code, or a real bound?

It is a **real** bound, and it is the **only** bound on the offline window.

- The local session token lives `SESSION_LIFETIME = 30` days (`server.py:2421`).
  7 days binds well inside it, so the cap closes offline LAN access long before
  the session token itself would expire.
- Nothing else can extend it: `local_renewal` (`server.py:5646-5903`) recovers the
  laptop's refresh/access token and mints a new local session, but it never calls
  `_cache_device_status`, so a renewal cannot reset the clock.
- **The persisted subscription verdict has no age cap.** `_load_persisted_subscription_cache()`
  (`server.py:6170-6210`) validates plan, status, `checked_at > 0` and the account
  binding — but never the age of `checked_at`. For LAN, `require_subscription_access`
  returns that verdict immediately (§3.2 of the design).

**Consequence:** the 7 days is what bounds *both* gates together. `require_auth`
refuses first, so `require_subscription_access` is never reached past day 7; if the
device cap were raised or removed while the subscription cache stays uncapped,
offline LAN browsing would become unbounded (limited only by the 30-day session
token). Any future proposal to lengthen the cap must add an age cap to the
persisted subscription record in the same change.

---

## 3. Does it weaken security?

**No. It is a bounded loosening of an already strictly-bounded grace, with every
explicit negative verdict still authoritative.**

- Before this change, offline LAN tolerance was `DEVICE_STATUS_GRACE_SECONDS = 120`
  seconds of in-memory cache (`server.py:3095`), which a restart lost entirely. The
  design moves that to at most 7 days of *persisted* verdict. That is a 5040×
  loosening of a previously tiny window — which is why the cap exists at all — but
  it is bounded, logged, and self-closing.
- A device revoked online while the laptop is offline keeps LAN for at most 7 days
  (the documented residual risk in the design §4). It cannot be extended by
  renewing, by re-pairing (account binding is re-checked on read, `server.py:3245-3255`),
  or by clock games: a future-dated `verified_at` is rejected (`age < 0`,
  `server.py:3231-3233`).
- Explicit verdicts are never overridden by the fallback: 404, any non-active
  status, and a 401/403 refresh refusal clear the record, deactivate the device,
  delete its sessions and fail closed (`server.py:2733-2745`, `2800-2835`).
- The record holds no tokens — device token, status, timestamp, account id.
- Remote (Quick Tunnel) and relay requests never consult the record; the six read
  sites are all guarded by `is_lan_request` (`server.py:2542`, `2613`, `2678`,
  `2756`, `2871`).

---

## 4. User-experience repercussions — two, both survivable

### 4.1 After the cap the Home tab mis-signals a reachable laptop as unreachable

When the cap expires the laptop answers 503 `laptop_signin_unavailable` (no token,
`server.py:2557-2566`) or `online_unreachable` (transport failure,
`server.py:2922-2932`). On the phone that is `FailureKind.unavailable`, whose own
doc comment says "The laptop is up but a dependency is not"
(`lib/models/api_result.dart:48-51`) and whose message is
"Your laptop is up but cannot reach My Cloud right now."
(`api_result.dart:274-275`).

But `home_tab._statusFor` (`lib/screens/home_tab.dart:305-314`) has no case for
`unavailable`; it falls to `default:` → `ServerStatus.unreachable` → the red
**OFFLINE** pill, and `_buildWakeButton()` is rendered exactly when the status is
`unreachable` (`home_tab.dart:648-651`). So on day 8 the user sees "Cannot reach
your laptop" plus a **Wake laptop** button for a laptop that is on and answering on
LAN over the same connection the phone is using.

This is the precise failure the design's §3.4 was written to remove ("It is not
`unreachable`/OFFLINE, so the wake button is not shown"), reintroduced by the cap
for the post-cap case only. The 200 + `online_signin: unavailable` path added in §3.4
does show the correct warning pill, so the product is inconsistent with itself
between day 7 and day 8.

Scope of the harm: it is confined to the Home tab status pill and the wake button.
Every other screen shows the accurate message, and the 503 detail itself tells the
user to check the laptop's internet connection. The laptop's `/api/v1/health` still
answers 200, so the connection row and discovery keep working.

### 4.2 A silent cliff with no warning before it

`verified_at` advances only on a real online verification, so a laptop that stays
powered on but loses internet ages out at exactly 7 days and then 503s. There is no
"your offline window ends in N days" signal anywhere — the only trace is an
info-level log line on the laptop at expiry (`server.py:3235-3243`). Recovery is
automatic once the laptop reaches the internet again (the warmer re-verifies and
the record is refreshed), and it is accelerated by the phone's existing 5xx renewal
trigger (`lib/services/api_service.dart:1573-1590`) whenever the phone has internet
and an online token. But the user is never told the window is closing, and the
recovery depends on the phone's own online token being present.

---

## 5. Proposed smallest fix (owner go-ahead required — nothing implemented)

**Recommended (smallest, ~6 lines, phone-only):** map the laptop-up 503 to the
degraded status the LAN fix already introduced. In
`home_tab._statusFor` (`lib/screens/home_tab.dart:307-314`) add
`case FailureKind.unavailable:` → `ServerStatus.cloudOffline`, leaving
`unreachable`/`serverError` as they are. A 503 proves the laptop answered, so the
red pill and the Wake button are wrong there by definition; `cloudOffline` is
warning-coloured and already hides the wake button. It also makes the Home pill
agree with `defaultMessageFor`, and no server file changes.

**Rejected (larger):** a distinct server code for "verdict aged out"
(e.g. `device_verification_expired`) plus a phone case with a "Sign in again"
action and a near-cap warning. It is more informative, but it is a new 503 site, a
new client contract, and new tests on both sides for a state the user reaches only
after a week without internet, and whose recovery is already automatic.

**Explicitly not proposed:** changing the 7-day value. Raising it without capping
the persisted subscription verdict (§2) would make offline LAN unbounded; lowering
it shortens the offline window the owner approved in decision 11.

---

## 6. Limits of this review

- Source-level evidence plus the two suites named in §1, run in this working copy.
  No laptop, phone, internet outage or production data was exercised.
- `local_renewal`'s post-cap recovery was reasoned from
  `server.py:5646-5903` + `api_service.dart:1573-1590`, not executed end to end.
- The laptop delegates plan and expiry decisions to the online backend
  (`get_online_subscription_status`, `server.py:6361`); that backend is outside
  this repository and was not consulted.