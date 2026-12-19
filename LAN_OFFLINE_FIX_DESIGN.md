# LAN offline access — finalized fix design (awaiting owner approval)

**Date:** 2026-12-18
**Companion review:** `LAN_OFFLINE_AND_CONNECTION_MODES_REVIEW.md`
**Status:** Approved 2026-12-18 — revised with the owner-requested age cap
(7 days) before implementation. No migration, no build, no deployment, no
commit, no production access.

This document finalizes the LAN fix implied by the review using the owner's
answers to the ten design questions (recorded below). Nothing here is
implemented until the owner gives the go-ahead (AGENTS.md §2).

---

## 0. Owner decisions (recorded 2026-12-18)

| # | Question | Owner answer |
|---|----------|--------------|
| 1 | LAN when the Online Backend cannot be reached | **Allow with last-known active** |
| 2 | Laptop server restart while its internet is down | **Persist last-verified state** |
| 3 | LAN request with a cached subscription verdict | **Immediate cached verdict** (do not wait for backend) |
| 4 | LAN downloads/uploads on BASIC | **Keep online-only** (fail closed) |
| 5 | Recovering the laptop's online sign-in when LAN no longer returns 503 | **Status flag + phone renewal** |
| 6 | Phone distinction between laptop unreachable and laptop-up/cloud-unavailable | **Yes, distinct state** |
| 7 | Relay | **Confirmed — keep untouched** (including all latency fixes) |
| 8 | Quick Tunnel | **Confirmed — keep strict** |
| 9 | Automatic selection/fallback and manual Connect-via tiles | **Confirmed — keep as is** |
| 10 | UDP discovery responder on 8765 | **Legacy — leave untouched** |
| 11 | Owner follow-up: maximum age of the persisted last-verified device record | **Cap at 7 days** (`DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS = 7 * 24 * 60 * 60`); an older record no longer grants LAN offline fallback |

---

## 1. Root cause, verified against source and logs

The LAN transport is local, but the laptop's authorization gates were not
offline-capable. On a LAN request to a routed endpoint the laptop makes
synchronous HTTPS calls to `j-cloud-online.fastapicloud.dev`, so a slow or
missing internet connection makes the laptop look unreachable to the phone.

Evidence:

- `require_auth` (`server.py:2442`) verifies the device online unless a cached
  ACTIVE verdict is under `DEVICE_STATUS_GRACE_SECONDS = 120` s old
  (`server.py:2944-2979`). With no online access token it answers 503
  `laptop_signin_unavailable` before even checking the cache
  (`server.py:2517-2540`). When the check does run it uses `timeout=10` and can
  spend a second 10 s after a 401 refresh (`server.py:2577-2620`).
- When the backend cannot be reached, only a *fresh in-memory* cached ACTIVE
  allows LAN/relay (`server.py:2724-2757`; the cache is keyed by device token
  and clears itself after 120 s, `server.py:2957-2979`). Otherwise the request
  is 503 `online_unreachable`.
- `_device_status_cache` is explicitly memory-only (`server.py:2925-2942`);
  a server restart loses it.
- `require_subscription_access` (`server.py:6282`) calls
  `get_online_subscription_status` (`server.py:5814`). Once the 5-minute cache
  expires, or after a restart, the request waits on a single-flight backend
  fetch (5 s request timeout, with 10 s token refresh on 401; only downloads
  and relay get a tighter budget, `server.py:5694-5730`, `6282-6335`).
  On failure it falls back to the cached plan, but the wait itself can exceed
  the phone's request timeout.
- `_subscription_cache` is also memory-only (`server.py:5684-5690`). `LOCKED`
  is returned immediately when `_online_user_token` is missing
  (`server.py:5826-5832`).
- The 2026-12-18 log confirms the consequence: `/files/recent` up to
  14,783 ms (10 s device check + ~5 s subscription wait), `/system/power`
  25,948 ms and 22,897 ms, `/system/info` 503 at 10:08:52. The public
  `/api/v1/health` stayed fast.
- Separate trigger: at 00:15:08 the laptop's online refresh token was revoked
  (`401 Refresh token has been revoked`, log line 36972) and deleted
  (`server.py:7489-7519`). At 10:08:52 the first morning request got 503 and
  the phone's `POST /api/v1/auth/local-renewal` recovered the laptop sign-in
  at 10:08:57–10:09:00. The token file being empty is why the first request
  got `laptop_signin_unavailable`.
- Phone side: `defaultMessageFor` maps `unreachable` to “Cannot reach your
  laptop” and `unavailable` (503) to “Your laptop is up but cannot reach My
  Cloud right now.” (`lib/models/api_result.dart`); the Home tab maps any
  failed `/system/info` (including 503) to `ServerStatus.unreachable` /
  OFFLINE (`lib/screens/home_tab.dart:290-335`). The existing renewal trigger
  fires only on a 5xx from `/system/info` (`lib/services/api_service.dart:1573-1589`).

---

## 2. Confirmed connection architecture (must not change)

These are the as-built behaviours confirmed by the owner; implementation
must leave them intact:

- **LAN:** saved host → subnet health sweep (`.200–.220` on `/24`, pinned TLS
  8443) → `/api/v1/health` probe; manual Connect-via tiles try only the selected
  method.
- **Relay:** auto-selected only after LAN fails; paired phone + Premium checked
  online; laptop polls every 5 s; relayed requests (`X-JCloud-Relay`) receive
  the existing cached-active grace and `RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS
  = 2.0`; laptop still enforces auth/subscription/usage; recent latency fixes
  remain (phone 15 s/45 s data timeouts, Content-Length forwarding, buffer/
  cipher/print fixes, laptop `MuxSendScheduler`, TCP keepalive, non-fatal drain
  timeout). **No relay file, relay constant, or relay branch behaviour changes.**
- **Quick Tunnel:** cloudflared → `127.0.0.1:8000`, classified remote via
  loopback + Cloudflare headers; every request verifies device online (no
  grace) and forces a fresh fail-closed subscription check, Premium only.
  **Strict behaviour unchanged.**
- **Automatic selection/fallback:** 45 s cheap `/api/v1/health` probe; failed
  probe escalates to full resolve only when there is no laptop payload in the
  last 30 s (otherwise “Reconnecting…”). **Unchanged.**
- **UDP discovery:** listener stays, phone does not use it. **Untouched.**
- **BASIC usage:** `consume_online_usage` (`server.py:6390`) and
  `check_online_usage_allowance` (`server.py:6624`) remain online-only and
  fail closed. **Unchanged.**

Guardrail for every change below: new logic applies only when
`is_remote_cloudflare_request(request)` is false **and**
`X-JCloud-Relay` is absent. Remote and relay branches keep their current code
paths and outputs.

---

## 3. Final design

### 3.1 Server — device status offline fallback and persistence (`require_auth`)

**New state file.** `DEVICE_LAST_VERIFIED_FILE = os.path.join(USER_DATA_DIR,
".device_last_verified")`, stored with the existing protected-secret helper
(`_write_secret`, DPAPI on Windows, same pattern as `.pairing_state` at
`server.py:3062`, `3190-3274`). JSON:
`{"device_token": <str>, "status": "active", "verified_at": <epoch float>,
"online_user_id": <int | null>}`. The online id comes from
`load_pairing_record()` (`server.py:3236-3274`).

**Write/clear rules.**
- `_cache_device_status(device_token, "active")` (existing symbol at
  `server.py:2944`) keeps its in-memory 120 s cache behaviour and additionally
  persists the last-verified ACTIVE record (failure to persist is logged, never
  fails the request). It only ever stores `"active"` verdicts, never
  non-active verdicts or tokens.
- `_clear_device_status` (`server.py:2981`) removes the in-memory entry and
  the persisted record when its `device_token` matches (and clears the failure
  backoff). Existing callers: explicit 404/non-active verdict
  (`server.py:2637`, `2683`) and `_handle_revocation` (`server.py:13662`) —
  so confirmed revocation/account deletion still makes the laptop fail closed.
- `reset`/re-pair paths that change ownership are already covered by
  `require_auth`'s active-pairing check (`server.py:2790-2820`) and by
  `_handle_revocation`; the persisted record is additionally validated against
  the current pairing's `online_user_id` on read (if both ids are present they
  must match; a mismatch rejects the record).

**Read rule.** `_last_verified_device_active(device_token) -> bool` reads the
protected file, requires `status == "active"`, a matching `device_token`, the
account binding above, and `verified_at` no older than
`DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS = 7 * 24 * 60 * 60` (the owner-requested
age cap, decision 11). A record at or beyond the cap is treated as absent
(and may be dropped); any missing/corrupt/unreadable/mismatched/expired record
returns False (fail closed). After the cap expires, a LAN request falls back to
the existing 503 (`laptop_signin_unavailable` / `online_unreachable`) until
the laptop can verify ACTIVE online once more.

**`require_auth` new LAN behaviour.** Compute once after the existing local
device/session checks:
`is_relay = bool(request.headers.get("X-JCloud-Relay"))`,
`is_remote = is_remote_cloudflare_request(request)`,
`is_lan = not is_remote and not is_relay`.

1. **Existing fresh cached ACTIVE skip stays** (`server.py:2561-2573`): a
   fresh (<120 s) in-memory ACTIVE still skips the online call for LAN/relay
   exactly as today. No new behaviour for remote or relay.
2. **Bounded LAN verification:** only for `is_lan`, the online status GET uses
   a short bounded timeout (`(2, 4)` s connect/read instead of `10` s) and a
   LAN token-refresh during this check is bounded
   (`refresh_online_access_token(timeout=4)` instead of unbounded/10 s).
   Remote/relay keep the existing timeouts. Successful ACTIVE stores cache +
   persisted record and resets the failure backoff.
3. **LAN unavailable/fallback outcomes** (all require
   `_last_verified_device_active(device_token)`; otherwise the existing 503 /
   fail-closed response is returned):
   - no online access token (`server.py:2517-2540`, currently always 503
     `laptop_signin_unavailable`);
   - `requests.RequestException` on the status call;
   - a token refresh that cannot get a definitive answer (transport failure,
     5xx, timeout — **not** a confirmed 401/403 refusal);
   - a status GET returning 5xx (backend unavailable), but **not** a
     definitive 4xx/non-active verdict.
   On these, LAN is allowed and the request continues through the normal
   session-user lookup and active-pairing check at `server.py:2772-2820`
   (it must not early-return past the superseded-account check). The request
   is marked `request.state.online_signin = "unavailable"` for §3.3.
4. **Failure backoff:** after a LAN fallback decision, record a per-device
   `DEVICE_STATUS_OFFLINE_RETRY_SECONDS = 30.0` retry window. While it is
   active and the persisted ACTIVE record is valid, later LAN requests skip
   the online status call entirely and use the last-known active verdict
   (marked `online_signin = "unavailable"`). After the window, the next LAN
   request tries the backend again. This prevents every request during an
   outage from paying the verification timeout.
5. **Explicit verdicts stay authoritative:** 404 (`server.py:2631-2643`),
   any non-active `status` (`server.py:2670-2700`), and a token refresh
   returning 401/403 still clear cache + persisted record, deactivate the
   local device/sessions, and fail closed exactly as today. Remote and relay
   requests never use the persisted fallback, backoff, or LAN mark; their
   responses are unchanged.

**Why persist:** with the record on disk, a laptop server restart while the
internet is down can still answer LAN requests from the last verified ACTIVE
verdict, as the owner chose in question 2.

### 3.2 Server — subscription cached verdict is immediate for LAN; persisted

**New state file.** `SUBSCRIPTION_CACHE_FILE = os.path.join(USER_DATA_DIR,
".subscription_cache")`, protected JSON `{"plan": ..., "status": ...,
"checked_at": <epoch>, "online_user_id": <int | null>}`.

**Write/load/clear.**
- Every successful subscription fetch (`server.py:6028-6062`) writes the
  updated cache record (best-effort protected write; failure logged only).
  Bound to the current pairing's `online_user_id` the same way as §3.1.
- `on_startup` (`server.py:8405-8430`), after the existing token loads, calls
  `_load_persisted_subscription_cache()`: loads the record only when the
  stored account id matches the current pairing's `online_user_id` (or when
  no binding is present on either side for legacy installs). A record for a
  different account is ignored. This restores the last known verdict after a
  restart while offline.
- `reset_subscription_cache()` (`server.py:5782`) clears the persisted record
  too (re-pair to another account); `_handle_revocation` (`server.py:13662`)
  clears it as well (defense in depth; revocation already disables the
  device/sessions).

**Immediate cached verdict in `require_subscription_access` (`server.py:6282`).**
- For LAN only (`not is_remote and not is_relay`) when
  `_subscription_verdict_available()` is true (a cached verdict has
  `checked_at > 0`; in-memory or loaded from disk), return that cached
  `{plan, status}` immediately — no backend call, no lock wait, even if the
  5-minute freshness window has expired and even when `_online_user_token` is
  missing (the offline-token case from 00:15). Existing callers that pass a
  deadline on the download route keep the `request.state.download_deadline`
  contract when no verdict exists yet.
- If no cached verdict exists (fresh pairing / first ever run), keep the
  existing behaviour (`get_online_subscription_status(deadline=...)` with the
  existing single-flight and retry backoff). This preserves
  `test_download_preflight.py`'s existing contracts.
- **Relay path is untouched:** `is_relay_request` keeps its current
  `RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS = 2.0` deadline behaviour and
  `get_online_subscription_status` call path.
- **Remote/Quick Tunnel path is untouched:** the strict
  `force=True, fail_closed=True` fresh check at `server.py:6326-6345` still
  runs and still forces Premium; with no token `get_online_subscription_status`
  returns LOCKED before any cache is consulted (`server.py:5826-5832`).
- The background `OnlineCacheWarmer` (`server.py:6100-6195`) remains the
  refresh path for LAN verdict freshness (every 240 s while online, with its
  existing 30 s failed-attempt backoff and warmer backoff). LAN request
  handling no longer blocks on a refresh; a failed refresh still reuses the
  cached verdict as today.
- **Downloads/uploads stay online-only** per question 4:
  `consume_online_usage` / `check_online_usage_allowance` are not changed;
  BASIC still asks the backend and fails closed with its existing coded 503.
  A LAN request therefore may browse/list/preview offline but cannot consume a
  BASIC daily allowance without internet.

### 3.3 Server — status flag on `/system/info`

Add a field to `GET /api/v1/system/info` (`server.py:14147-14245`):
`"online_signin": "ok" | "unavailable"`.

- `require_auth` sets `request.state.online_signin = "unavailable"` only for
  the LAN fallback/backoff entries in §3.1 (and `"ok"` when verified or using
  the fresh cached ACTIVE with a present token). `get_system_info` gains the
  `request: Request` parameter and returns
  `getattr(request.state, "online_signin", "ok")`.
- The public `/api/v1/health` (`server.py:5294-5320`) is **not** changed; it
  stays account-free and public. The authenticated `/system/info` is where the
  phone learns the laptop is up but its online sign-in is unavailable.
- This is the flag the phone uses for both the distinct UI state (question 6)
  and background sign-in recovery (question 5), replacing the current
  reliable-only-on-503 trigger.

### 3.4 Phone — distinct state and background renewal

- **Model:** `SystemInfo` (`lib/models/system_info.dart:183-238`) gains
  `onlineSignin` (parsed from `online_signin`, default `'ok'`) so the typed
  API keeps the flag.
- **Status:** `ServerStatus` (`lib/widgets/server_status_badge.dart:12-26`)
  gains a degraded state (e.g. `cloudOffline`: laptop reachable, My Cloud
  online sign-in unavailable). `home_tab._statusFor`
  (`lib/screens/home_tab.dart:290-335`) returns it when the `/system/info`
  call succeeded and `online_signin == 'unavailable'`; its pill uses warning
  color and a distinct label (“BAD NETWORK CONNECTION” / equivalent short label). It
  is **not** `unreachable`/OFFLINE, so the wake button is not shown and the
  connection type row still shows the live LAN connection. `server_status_badge.dart`
  gets the same case.
- **Recovery:** `ApiService` observes `online_signin == 'unavailable'` on a
  successful `/system/info` (`fetchSystemInfoResult`, `api_service.dart:8811`;
  and `hasValidLocalSession`, `:1517`) and, when the phone has an online
  token, schedules existing `renewLocalSession()` (`api_service.dart:4445`)
  off the critical UI path. It is deduplicated by the existing
  `_localRenewalInFlight` (`:4437`) and throttled (e.g. 60 s) so a long
  offline period does not hammer the LAN endpoint. Temporary renewal failure
  leaves the degraded state; success makes the next `/system/info` return
  `online_signin: "ok"`. A permanent renewal verdict from this passive path
  does not delete the working local pairing/token (the laptop still answered
  200 on LAN); it is logged/surfaced as an online-sign-in issue.
- **Existing 5xx renewal trigger** stays as is for genuine 5xx responses.
- No changes to connection mode selection, relay transport, Quick Tunnel, or
  download UI beyond what consumes this new status value.

---

## 4. Rejected alternatives, security and risk

| Alternative | Why rejected |
|---|---|
| Shorten the online check timeout only | Still fails LAN with 503 when internet is down; violates owner decision 1/2; also affects relay latency. |
| Allow LAN with no evidence after token loss | Would grant a laptop that never verified active (or was revoked) access; rejected. Persisted ACTIVE record bound to device + account is the minimum. |
| Background-refresh only subscription without immediate cached read | Request still blocks behind a lock/refresh; phone timeouts remain; violates decision 3. |
| Remove authentication/online checks for LAN entirely | Weakens trust domain; explicit revocations and cross-account rules must still work when online is reachable. Rejected. |
| Persist only device status and not subscription | After a restart offline, file screens would still get LOCKED 403; the owner's restart + LAN intent requires both persisted verdicts. Included in this design. |
| Change relay or Quick Tunnel to share these paths | Owner explicitly confirmed both untouched; relay latency fixes are fragile and Quick Tunnel is intended strict. |

**Trust-domain notes (AGENTS.md §1.3).**
- LAN stays in the client-facing `require_auth` + pairing/session domain; we are
  not moving any check to a weaker domain. Remote and relay branch conditions
  are explicitly excluded. Quick Tunnel remains strict.
- The persisted ACTIVE record contains no tokens, only device token, status,
  timestamp and online account id; it is DPAPI-protected like `.pairing_state`.
-**Residual risk bounded by the owner's 7-day cap:** a device revoked online
while the laptop is offline cannot be told until internet returns; LAN access
continues with the last verified verdict until an explicit online verdict,
local revocation, account change, `_handle_revocation`, or the 7-day age cap
(`DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS`) ends the fallback. After 7 days
without a successful ACTIVE verification, LAN fails closed until the laptop
can verify online once.
- The persisted subscription verdict similarly keeps the last known plan/status
  for LAN while offline until the warmer can refresh; remote/relay still fail
  closed or use their existing budgets, and BASIC usage stays backend-only.
- Explicit 401/403 refresh refusals, 404 and non-active verdicts are never
  overridden by the new fallback.

---

## 5. Files to change (planned, not yet changed)

Laptop server (this repo):
- `server.py`:
  - state-file constants + protected record helpers for last-verified device
    and subscription cache;
  - `_cache_device_status` / `_clear_device_status` / new read + backoff
    helpers (`server.py:2944-2989`), `DEVICE_STATUS_OFFLINE_RETRY_SECONDS`,
    `DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS = 7 days`, bounded LAN status
    timeout/refresh;
  - `require_auth` LAN fallback paths (`server.py:2442-2820`) without changing
    remote/relay outputs;
  - `require_subscription_access` immediate cached verdict for LAN
    (`server.py:6282-6335`), persistence write on successful fetch
    (`server.py:6028-6062`), clear in `reset_subscription_cache`
    (`server.py:5782`) and `_handle_revocation` (`server.py:13662`);
  - `on_startup` persisted cache load (`server.py:8405-8430`);
  - `get_system_info` `online_signin` field + `request` parameter
    (`server.py:14147`).
- Tests:
  - update `test_require_auth_failures.py` isolation for the new state file
    and add offline-fallback/backoff/persistence/remote-and-relay-excluded
    cases;
  - update/add `test_download_preflight.py` or a new `test_lan_offline.py` for
    immediate cached subscription, persistence/load/clear, and `/system/info`
    flag;
  - run existing `test_quick_tunnel_subscription_decisions.py`, relay-related
    suites and `test_connection_stability.py` to prove untouched paths.

Phone (`C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app`, only when
approved per AGENTS.md §3b):
- `lib/models/system_info.dart` — `onlineSignin`;
- `lib/services/api_service.dart` — flag observation + throttled background
  `renewLocalSession()` on degraded `/system/info`;
- `lib/screens/home_tab.dart` — distinct degraded status/pill, not OFFLINE;
- `lib/widgets/server_status_badge.dart` — new enum case/label/color;
- phone tests (e.g. `test/local_renewal_test.dart`,
  `test/connection_state_consistency_test.dart` plus new status/renewal
  cases).

**Schema/migration:** none. All new state is local protected files under
`USER_DATA_DIR`; no tables/columns, no migration, `verify_bundle_vs_head.py`
unchanged. No new dependency.

---

## 6. Verification plan (can run here)

Commands are available in this workspace (no database server, no network, no
FastAPI startup needed for the unit suites):

- `python -m unittest test_require_auth_failures test_download_preflight -v`
  — new and existing auth/subscription contracts.
- `python -m unittest test_quick_tunnel_subscription_decisions test_connection_stability -v`
  — confirm strict Quick Tunnel and connection stability suites still pass.
- A focused new LAN offline test module (e.g. `test_lan_offline.py`) with
  mocks asserting:
  - LAN + no token + persisted ACTIVE → 200 with `online_signin:
    "unavailable"`; remote/relay with same state → existing 503/LOCKED;
  - LAN + `ConnectionError` / 5xx from status → allowed with last-known
    active; 404/revoked still 401 and clears persisted record;
  - LAN backoff prevents repeated status calls within the window;
  - simulated restart (clear in-memory cache) + persisted record → LAN
    allowed offline; a persisted record older than 7 days → LAN fallback
    refused (existing 503);
  - `_clear_device_status` / revocation / account mismatch removes the
    persisted record;
  - stale cached subscription + LAN list request → no `requests.get`,
    immediate cached plan; remote still forces fail-closed fetch; relay keeps
    its 2 s budget path;
  - persisted subscription written on fetch, cleared on account reset;
  - `/system/info` returns `online_signin` both ways.
- Phone (when phone edits are approved): `flutter test
  test/local_renewal_test.dart test/connection_state_consistency_test.dart`
  plus any added degraded-state/renewal tests, if Flutter is installed in
  this environment; otherwise record that as not run.

**Cannot verify here:** a real phone + Windows LAN + internet-down/restored
end-to-end run, the Online Backend's logs explaining the recurring refresh
token revocations (Nov 19, Dec 5, Dec 10 ×2, Dec 11 ×2, Dec 12, Dec 18), and
any production/deployed service behaviour. Those are external and are not
simulated by the unit suites.

---

## 7. Approval record

The owner approved implementation on 2026-12-18, after the investigation in
`ONLINE_REFRESH_TOKEN_REVOCATION_FINDINGS.md` and the 7-day age cap decision
above. Implementation results and test evidence are recorded in the execution
section appended below once the verification has actually run.
