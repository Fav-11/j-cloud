# LAN mode under poor internet — re-investigation, connection-mode review, and owner interview

Status: **Investigated / Designed — awaiting owner confirmation. No code changed
by this pass.** Recorded 2026-12-18 per AGENTS.md §1–§2, `j-skills` and
`fav-engineering`.

Scope of this pass: read-only review of the Windows laptop server (`server.py`,
`relay_client.py`, the server log) and the companion Flutter phone tree
(`C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app`, read only). No
production state, database, migration, deployment, build or commit was touched.

---

## 1. Executive summary

1. **Correction to the previous report.** The earlier claim was about *file
   downloads* needing the online backend. That was too narrow. In the current
   source **every authenticated LAN request** can be delayed or refused by
   calls the laptop makes to the Online Backend:
   - `require_auth` (device-status re-check + refresh-token retry), used by
     `/api/v1/system/info`, `/api/v1/system/power`, folders, devices, uploads
     and almost everything else;
   - `require_subscription_access` (subscription refresh), used by
     `/api/v1/files/browse`, `/api/v1/files/recent`, preview, upload,
     download, rename/delete/copy/move;
   - `consume_online_usage` / `check_online_usage_allowance` (BASIC daily
     meter), used by downloads and uploads.
   So the phone's "laptop unreachable" wasn't a download issue; it was the
   laptop's own request path blocking on the internet while the phone was on
   LAN.

2. **Why LAN is affected by internet.** The LAN transport itself is purely
   local (direct HTTPS to `https://<laptop-ip>:8443`, pinned certificate,
   `/api/v1/health` answers with no online or DB call). But the laptop's
   **authorization and entitlement gates are not offline**: on a LAN request
   they still perform synchronous HTTPS calls to
   `j-cloud-online.fastapicloud.dev`, with timeouts that add up to 10–30 s
   (`require_auth`) and 5–20 s (`require_subscription_access`). The phone's
   idle data-request budget is 15 s (`dataRequestTimeout`) and its health probe
   is 3 s. When the laptop's outbound internet is slow or down, LAN data
   requests time out or return 503; the app then displays "Cannot reach your
   laptop" / "Your laptop is up but cannot reach My Cloud right now" and the
   home status pill turns OFFLINE.

3. **Morning log evidence (2026-12-18).**
   - `00:15:08` the laptop's **online refresh token was revoked** (`401 -
     {"detail":"Refresh token has been revoked."}`, log line 36972) and deleted
     (36973). From then until 10:08 the laptop had no online sign-in at all
     (`No online refresh token available` every ~30 s for the relay poller).
   - `10:08:52` first phone request of the morning: `GET /api/v1/system/info`
     → 503 (37504–37507) because the access token had expired and the refresh
     token was gone.
   - `10:08:57–10:09:00` the phone's `POST /api/v1/auth/local-renewal`
     recovered the laptop's online sign-in (rotated refresh token, access token
     refreshed, local session renewed; 7546 ms; 37508–37515).
   - `10:09:31` `GET /api/v1/system/power` took **25,948 ms** (37522).
   - `11:06–11:36` the laptop's internet to the Online Backend collapsed:
     relay poll `ReadTimeout` / `RemoteDisconnected` / `SSLEOFError` /
     `ConnectionResetError(10054)`; token refresh `Read timed out (10 s)`;
     subscription checks `Read timed out (5 s)` /
     `ConnectTimeoutError(5 s)`; `files/recent` up to **14,783 ms** (37563),
     `system/power` 5–23 s. A brief refresh succeeded at `11:09:27` and
     `12:09:30`.
   - DNS failures (`getaddrinfo failed`) occurred earlier that night and
     morning (02:30, 03:00, 06:14, 09:38, 09:49).
   - The pattern "disconnects after a while, then reconnects" matches this
     connectivity: requests hang past the phone's 15 s budget, then a brief
     success restores the UI.

4. **Separate recurring event: revoked laptop refresh token.** The same
   `401 Refresh token has been revoked` appears on Nov 19, Dec 5, Dec 10
   (twice), Dec 11 (twice), Dec 12 and Dec 18 (log lines 12590, 26047, 27462,
   28330, 29635, 32901, 36972). On Dec 6, Dec 10, Dec 11 and Dec 18 the phone's
   `local-renewal` recovered the laptop afterwards. This is a distinct issue
   from poor internet and needs the Online Backend logs to explain (not
   available in this working copy).

5. **Proposed direction (not implemented).** Make the LAN trust branch
   offline-tolerant without weakening remote access:
   - LAN (and only LAN, not Quick Tunnel, and leaving relay's already-reviewed
     branch untouched) may rely on the last locally verified ACTIVE device
     state and cached subscription verdict when the Online Backend cannot be
     reached, instead of blocking or failing closed after the 120 s cache;
   - keep explicit non-active/404/401 revocation verdicts immediate;
   - keep Quick Tunnel strict and keep the relay contract (and its UI-latency
     fixes) exactly as is;
   - decide the BASIC usage-meter policy and the laptop online-sign-in
     recovery hook with the owner (interview below).

---

## 2. What the log shows, in detail

Log file: `C:\Users\FAV-11\AppData\Local\J-Cloud\logs\j_cloud_server.log`
(line numbers as of this read).

| Time (2026-12-18) | Log line | Event |
|---|---|---|
| 00:15:08 | 36972–36974 | Online refresh token revoked (401), deleted; cache warmer token refresh failed |
| 00:17–10:08 | repeated | `No online refresh token available.` (relay poll every ~30 s) |
| 02:30 / 03:00 / 06:14 / 09:38 / 09:49 | 37284, 37402, 37463, 37466 | DNS `getaddrinfo failed` for the online backend |
| 10:04:10 | 37491–37494 | Access token expired during subscription refresh; no refresh token |
| 10:08:52 | 37504–37507 | `GET /api/v1/system/info` → 503 after 1645 ms (device status check, expired token, refresh unavailable) |
| 10:08:57–10:08:59 | 37508–37513 | Refresh token saved/rotated, user token saved, access token refreshed — "Recovered laptop online sign-in during local renewal." |
| 10:09:00 | 37514–37515 | Local session renewed (user_id=6); `local-renewal` 7546 ms |
| 10:09:31 | 37522 | `system/power` 25,948 ms (status 200) |
| 10:18:01, 10:34:41 | 37524, 37529 | Relay poll ReadTimeout |
| 10:09–11:03 | 37523–37547 | `system/power` slow every ~5 min (5–11 s); `files/recent` 2–5 s; `system/info` 1–3 s |
| 11:06:39 | 37552 | Token refresh `Read timed out (10 s)` |
| 11:08:55 | 37561 | Subscription check unavailable (`ConnectionResetError 10054`) |
| 11:08:58 | 37563 | `files/recent` **14,783 ms** (status 200) |
| 11:09:27 | 37566–37568 | Refresh succeeded briefly |
| 11:11–11:36 | 37571–37631 | Relay poll failures, subscription check timeouts (5 s read / connect), token refresh timeouts; `system/power` 5–23 s; `files/recent` 2–10 s |
| 12:09:30 | 37648–37650 | Refresh succeeded again |

The relay poll failures show the laptop's outbound connection to
`j-cloud-online.fastapicloud.dev:443` is the failing link. LAN requests still
arrive (same server log `Slow request` lines) and the public `/api/v1/health`
probe almost never logs slow (only 2 occurrences since Dec 6, neither on
Dec 18), so the phone's watchdog health probe was fine; the failures the user
saw are from the authenticated/entitlement-gated endpoints.

---

## 3. Why LAN mode depends on internet — the three laptop gates

### 3.1 `require_auth` — online device-status check on every fresh-unverified request

`server.py:2442`.

- Looks up the local session token and local `DeviceModel.is_active`.
- `if not _online_user_token:` → **503 `laptop_signin_unavailable`**
  (`server.py:2522-2537`) — this check happens **before** any cached grace, so
  a LAN request fails even if a fresh cached ACTIVE verdict exists.
- `is_relay_request = bool(X-JCloud-Relay)` (`:2562`);
  `skip_online_status_check` is true only when a cached ACTIVE verdict for this
  device is **< 120 s old** (`DEVICE_STATUS_GRACE_SECONDS = 120` at `:2937`,
  `_cached_device_status` at `:2957-2979` pops expired entries) and the request
  is LAN (not remote Cloudflare) or relay (`:2564-2571`).
- Otherwise calls `GET {ONLINE_BACKEND_URL}/api/v1/devices/{device_id}/status`
  with `timeout=10` (`:~2583`); on 401 it calls
  `refresh_online_access_token()` (10 s timeout, may retry) and retries the
  GET (10 s) — worst case ~30 s.
- On `requests.RequestException`, it allows LAN/relay only if the cache is
  *still fresh*; otherwise **fail closed 503 `online_unreachable`**
  (`:~2717-2759`).
- Explicit non-active/404 responses revoke locally and answer 401
  (`:~2624-2704`).
- Remote Quick Tunnel requests never get grace and fail closed on any
  inability to verify.

Result on LAN during poor internet: after the 120 s cache ages out, one request
pays 10–30 s (or returns 503). Log examples: `system/power` 25,948 ms and
22,897 ms; `system/info` 1,645 ms at 503.

### 3.2 `require_subscription_access` — online subscription refresh

`server.py:6282`.

- Called by `browse` (`:9855`), `recent` (`:10212`), `download` (`:10503`),
  `preview` (`:10796`), upload sessions and uploads (`:11085`, `:11173`,
  `:11215`, `:11377`, `:11779`, `:11983`, `:12045`), rename/delete/copy/move
  (`:12182`, `:12287`, `:12544`, `:12643`); `create-folder` uses
  `require_premium_access` (`:12372`).
- Calls `get_online_subscription_status(deadline=check_deadline)`
  (`:5814-...`):
  - no online token → LOCKED (`:5827`);
  - cache valid `< 300 s` → return immediately (`:5857`);
  - after a failed attempt, reuse cache for `SUBSCRIPTION_FETCH_RETRY_SECONDS`
    = 30 s (`:5724`, `:5865-5878`);
  - single-flight global lock (`:5885-5895`); fetch timeout `min(deadline, 5)`
    s; on 401 refreshes token (10 s) and retries (5 s);
  - on failure returns the cached verdict — LAN does not fail closed here,
    but it can wait on the lock/network.
- Only the download route sets a shared 12 s budget
  (`DOWNLOAD_PREFLIGHT_BUDGET_SECONDS = 12.0`, `:5694`, `:6297-6303`). Relay
  requests with a verdict get a 2 s decision budget
  (`RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS = 2.0`, `:5730`, `:6313-6320`).
  **LAN gets no short budget** — it waits unbounded for the lock/network.
- Remote non-relay (Quick Tunnel) forces a fresh fetch, fail closed, PREMIUM
  only (`:6325-6349`).

Combined with §3.1, a `files/recent` request can pay 10 s device check + 5 s
subscription refresh ≈ 15 s — exactly the phone's idle timeout (log 11:08:58:
14,783 ms).

### 3.3 `consume_online_usage` / `check_online_usage_allowance` — BASIC daily meter

`server.py:6390-6622`, `:6624-...`.

- Called by `download_file` (`:10503` route; consume at `:10617`), uploads
  (`:11339`, `:11634`, `:11949`; pre-check at `:11141`, `:11489`, `:11814`),
  E2E download (`:12003`), export (`:13848`, pre-check `:13953`).
- PREMIUM: unlimited, no call (`:6448-6456`).
- BASIC: POST `/api/v1/usage/consume` (up to 5 s, or the download's 12 s shared
  budget), with 401 refresh retry; on `RequestException`:
  - if the deadline expired → 503 `download_preflight_timeout`;
  - otherwise **503 `online_unreachable`** — deliberately fail closed "so
    Basic users cannot bypass the daily limit if the Online Backend is down"
    (`:6525-6548`).
- `check_online_usage_allowance` does GET `/api/v1/usage/status` (5 s) and
  raises 503 `usage_check_unavailable` on failure.

So for BASIC, actual file **downloads and uploads** require internet by design
today. Browsing/preview/recent do not call usage.

### 3.4 Background online traffic

- `OnlineCacheWarmer` (`server.py:6117-6225`) refreshes the access token near
  expiry and forces a subscription refresh every 240 s (900 s / 1800 s backoff
  after failures). When the backend is down it logs and backs off; it cannot
  keep the cache fresh.
- The relay client polls `/api/v1/relay/sessions/pending` every 5 s (backoff
  30 s, 15 s timeout × 2 attempts) — that's why the log is full of relay poll
  warnings while the internet is poor. This is background and does not block
  LAN requests.
- Presence/revocation loops (`_check_revocation_events`, presence heartbeat)
  are likewise background.

### 3.5 Phone side: what turns server slowness into "laptop unreachable"

- Health probe `/api/v1/health` is public, no DB, no online call
  (`server.py:5293-5319`). The phone probes it every 45 s
  (`connectivity_service.dart:_verifyInterval`) with `healthProbeTimeout` =
  3 s idle / 12 s while a transfer runs (`api_service.dart:727-757`, `:1667-1674`,
  `:2582-2685`). This probe stays healthy during a backend outage.
- Data requests use `dataRequestTimeout` = **15 s idle / 45 s while transfer**
  (`api_service.dart:767-776`) on `fetchFilesResult` (`:7629`),
  `fetchFilesPagedResult` (`:7710`), `fetchRecentFilesResult` (`:8054`),
  `fetchStorageResult` (`:8718`), `fetchSystemInfoResult` (`:8820`),
  `fetchAllowedFoldersResult` (`:4885`). A timeout becomes
  `FailureKind.unreachable` → message **"Cannot reach your laptop"**
  (`api_result.dart:258-261`). A 503 becomes `FailureKind.unavailable` →
  **"Your laptop is up but cannot reach My Cloud right now."**
  (`api_result.dart:273-276`).
- Home tab refreshes `/api/v1/system/info` every 45 s (`home_tab.dart:32`,
  `:73`). `_statusFor` maps any failure except `unauthorized`/`forbidden`/
  `planLimit` to `ServerStatus.unreachable` → red **OFFLINE** pill
  (`home_tab.dart:302-349`); a failed first load shows
  `_SystemInfoErrorCard` with the failure message (`home_tab.dart:741-743`,
  `:1803`). `_statusFor` does not distinguish 503 `unavailable` from a dead
  laptop.
- If the 45 s health probe ever fails and no laptop payload was seen in the
  last 30 s (`livenessEvidenceWindow`, `shouldHoldOffOfflineVerdict`,
  `api_service.dart:723-750`, `connectivity_service.dart:_verifyCheaply`), the
  phone runs `resolveActiveUrl()` (`api_service.dart:1998-2319`):
  saved LAN health ×2 → LAN sweep → remote branch (needs
  `fetchSubscriptionStatus()` to say PREMIUM → relay → Quick Tunnel) →
  `_setConnectionMode('offline')` → ConnectionSnackbar **"Laptop offline —
  Your laptop is unreachable."** (`connection_snackbar.dart:248-255`); screens
  short-circuit data fetching while offline (`home_tab.dart:178-199`).
- On a 503 from `/api/v1/system/info`, `hasValidLocalSession`
  (`api_service.dart:1517-1635`) calls `renewLocalSession()` →
  `POST /api/v1/auth/local-renewal` (15 s), which is the path that recovered
  the laptop's online sign-in at 10:08:57. That endpoint itself needs the
  Online Backend (`/api/v1/auth/device-session`), so it only works while
  internet is reachable (`server.py:5323-5579`).

---

## 4. Connection modes as-built (phone + laptop)

### 4.1 LAN (`local`)

- **Selection**: `resolveActiveUrl` step 1 tries the saved LAN URL
  `https://<ip>:8443` with `_checkHealth` (one retry); step 2 runs
  `discoverLaptop()` which scans the phone's IPv4 `/24` hosts `.200–.220` on
  HTTPS port 8443 with a 2 s health timeout and pinned cert
  (`api_service.dart:1792-1935`, `LaptopTrust.lanPort = 8443`,
  `laptop_trust.dart:39`). Manual "LAN" tile uses `_tryLan` (same steps).
- **Laptop side**: same FastAPI app served on `0.0.0.0:8000` (HTTP) and
  `0.0.0.0:8443` (HTTPS with `lan_tls/laptop_cert.pem`), single process, one
  shared anyio threadpool; `timeout_keep_alive=90`
  (`server.py:14989-15045`). A UDP discovery listener on 8765
  (`server.py:14863-14897`) exists, but the current phone code never sends
  `MY_CLOUD_DISCOVER` (grep found no reference in `lib/`) — legacy/unused by
  this phone build.
- **Trust**: pinned self-signed TLS certificate on port 8443; local session
  bearer token issued at pairing; `require_auth` gating as in §3.1.
- **Online dependencies today**: `require_auth` device check (§3.1),
  `require_subscription_access` (§3.2), BASIC usage (§3.3). `/api/v1/health`
  and `/api/v1/system/status` are public/local-only and make no online call.
- **Transport**: direct local HTTPS; no relay or tunnel in the data path.

### 4.2 Relay (`remote`, method relay)

- **Phone**: automatic resolver only tries remote after saved-LAN health and
  LAN sweep fail; requires a paired laptop token (`_remoteTransportAllowed`),
  refreshes subscription online and requires PREMIUM
  (`api_service.dart:2170-2240`); `_relayRemoteAddress` calls
  `RelayService.ensureRelayBaseUrl()` (backend session create + local loopback
  proxy + E2E cipher); probes health through the local proxy.
- **Laptop**: `relay_client.py` started in `_serve_all` (`server.py:14950`,
  `local_port=8000`). Polls `GET /api/v1/relay/sessions/pending?device_id=…`
  every 5 s (default, backoff to 30 s on failures, 15 s timeout ×2 attempts,
  `relay_client.py:1353-1368`, `:1955`); mints a single-use laptop token
  `POST /api/v1/relay/sessions/<id>/token` (role laptop, device_id) plus E2E
  session key (`:1301-1345`); connects TLS to the relay, `MSG_AUTH`, then
  multiplexes streams (JCR1 DATA/HALF_CLOSE/ABORT) to 127.0.0.1:8000 and
  injects `X-JCloud-Relay: 1` on the first DATA chunk (`relay_client.py:25-27`,
  `:1839-1870`).
- **Trust/entitlement on relayed requests**: `is_remote_cloudflare_request`
  classifies loopback + `X-JCloud-Relay` as remote, but `require_auth` treats
  `is_relay_request` as local for the **cached ACTIVE grace** (`server.py:2562-2571`,
  `:2740-2748`). `require_subscription_access` gives relay requests with a
  verdict `RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS = 2.0` and keeps the
  unbounded wait when there is no verdict (`server.py:6313-6320`); remote
  fail-closed is skipped for relay (`:6325`, `:6288`). The laptop still runs
  auth, subscription, path, and BASIC usage gates on every stream.
- **Relay UI-latency fix already in the tree** (must not be disturbed):
  phone `dataRequestTimeout` 15 s idle / 45 s busy
  (`api_service.dart:730-776` and fetch call sites), `Content-Length`
  forwarding (`relay_service.dart:887-890`, `:906-948`), BytesBuilder/offset
  drain buffers (`:987-1003`, `:1091-1094`, `:1226-1229`), single cipher
  (`relay_e2e.dart:87-158`), traced prints gated; laptop
  `MuxSendScheduler` (`relay_client.py:449+`), non-fatal `drain_timeout`
  (`:733-740`), TCP keepalive (`:202`, `:1570`), write-buffer limits
  (`:1645-1650`); see `RELAY_TRANSFER_UI_LATENCY_FIX.md` and
  `RELAY_CONTROL_STARVATION_RESIDUAL_FINDINGS.md` §11,
  `RELAY_LARGE_TRANSFER_DISCONNECT_DIAGNOSIS.md` §6 P0-1.
- **Online dependency**: essential — relay session create/poll/token/E2E key/
  entitlement all go through the Online Backend. Poor internet breaks relay
  discovery itself (the poll failures in today's log).

### 4.3 Quick Tunnel (`remote`, method quickTunnel)

- **Laptop**: `cloudflared tunnel --url http://127.0.0.1:8000`
  (`server.py:3811-3849`, started in `_serve_forever`/`_start_tunnel`); tunnel
  URL is registered with the Online Backend (`register_with_online_backend`).
  Requests arrive from cloudflared over **loopback** with Cloudflare headers
  (`CF-Ray` / `CF-Connecting-IP`), which `is_remote_cloudflare_request`
  (`server.py:2824-2905`) classifies as remote; E2E chunk framing via
  `TunnelE2EMiddleware` (`X-JCloud-E2E`).
- **Trust/entitlement**: strictly remote — `require_auth` always verifies
  device online with no grace (`server.py:2564-2571`, `:2717-2759`), and
  `require_subscription_access` forces a fresh online check, fail closed,
  PREMIUM only (`server.py:6325-6349`).
- **Phone**: automatic resolver fetches tunnel URL + E2E key via the Online
  Backend and tries it only when relay did not answer and no transfer is active
  (`api_service.dart:2210-2240`); manual Quick Tunnel tile calls only the
  tunnel (`_tryQuickTunnel`, `:2475-2515`).
- **Online dependency**: essential.

### 4.4 Selection, monitoring, and manual overrides

- Preference on the phone: LAN → relay → Quick Tunnel (matches `j-skills`
  §1.1). `resolveActiveUrl` (`api_service.dart:1998-2319`) implements this for
  the automatic path; manual `selectConnectionMethod` (`:2336-2399`) tries
  exactly the chosen tile's method (`_tryLan`/`_tryRelay`/`_tryQuickTunnel`).
- Periodic verify every 45 s (`connectivity_service.dart`): cheap
  `/api/v1/health` probe; when currently remote, also probes the saved LAN
  address to switch back (`probeSavedLanAddress`, `api_service.dart:1684-1730`);
  a failed probe escalates to full resolve only when there is no laptop
  evidence in the last 30 s; otherwise `reconnecting` banner. Offline retry
  timer backoff 5/10/20/40/60 s during offline only.
- Periodic revocation check every ~315 s (`checkRevocation` → online
  `/api/v1/devices/{id}/revocation-check`, `api_service.dart:4656-4745`).
- Phone connection type labels: `'local'` → LAN; `'remote'` + method →
  RELAY / QUICK TUNNEL (`api_service.dart:1066-1086`).

### 4.5 Gate matrix (which LAN endpoint touches the online backend)

| Endpoint | Gate | Online call today | LAN fail-closed? |
|---|---|---|---|
| `GET /api/v1/health` | public | none | n/a |
| `GET /api/v1/system/status` | public | none | n/a |
| `GET /api/v1/system/info`, `/system/power` | `require_auth` | device status (120 s cache) | 503 when cache stale/unreachable |
| `GET /api/v1/files/browse`, `/files/recent` | `require_subscription_access` → `require_auth` | subscription (300 s cache) + device status | waits; 503 if device gate fails |
| `GET /api/v1/files/preview` | `require_subscription_access` → `require_auth` | same | waits; 503 if device gate fails |
| `GET /api/v1/files/download` | `require_subscription_access` + `consume_online_usage("download")` | subscription (12 s shared budget) + device status + BASIC `POST /api/v1/usage/consume` | BASIC: 503 `online_unreachable` / `download_preflight_timeout` |
| `POST /api/v1/files/upload` (and upload/session, e2e) | `require_subscription_access` + `check_online_usage_allowance` / `consume_online_usage("upload")` | same | BASIC: 503 |
| folder/rename/delete/copy/move | `require_subscription_access` (create-folder `require_premium_access`) | subscription + device status | waits; 503 if device gate fails |

---

## 5. Self-interview (AGENTS.md §1)

### 5.1 What does the finding claim, and is the mechanism named correctly?

Confirmed in source, line-by-line above:

- LAN requests hit `require_auth` (`server.py:2442`) which, with a device-bound
  session, calls the online device-status endpoint (`:2522-2759`) and has only
  a 120 s cached-ACTIVE skip (`:2937`, `:2957-2979`) — and even that skip is
  never reached when `_online_user_token` is missing.
- `require_subscription_access` (`:6282`) blocks on
  `get_online_subscription_status` (`:5814`) for LAN with no short budget
  (only download has 12 s; only relay gets 2 s).
- BASIC downloads/uploads call the online usage endpoint and fail closed
  (`:6390`, `:6624`).
- The phone's 15 s data-request timeout (`api_service.dart:767-776`), 8 s
  `hasValidLocalSession` timeout (`:1529`), and home `_statusFor`
  (`home_tab.dart:302-318`) turn these into "Cannot reach your laptop" /
  OFFLINE.
- Corrected previous report: it is not downloads only; all gated LAN endpoints
  are affected, and the phone does not need to be in `'remote'` mode.

### 5.2 Who calls this, and what breaks if its signature or behaviour changes?

- `require_auth`: every authenticated route (system, files, folders, devices,
  exports, power, restart, ...). Changing it affects all LAN requests and any
  tests using `TestClient` as LAN/remote/relay (`test_require_auth_failures.py`).
- `require_subscription_access`: browse/recent/download/preview/upload/e2e/
  rename/delete/copy/move (see §3.2). `get_online_subscription_status` callers
  also: `require_premium_access` (`:6370`), `consume_online_usage`,
  `OnlineCacheWarmer`, `refresh_subscription_cache`.
- `consume_online_usage` / `check_online_usage_allowance`: download route,
  upload routes/sessions, E2E routes, exports.
- Existing tests that pin today's contracts:
  - `test_require_auth_failures.py`: missing token / missing refresh token /
    backend 5xx / backend unreachable with a LAN client and **no cached
    verdict** must answer retryable 503 (`online_error` /
    `laptop_signin_unavailable` / `online_unreachable`); explicit revocation
    and 404 must 401 + deactivate; fresh cached ACTIVE on LAN/relay skips the
    online call (`m_get.assert_not_called()`); remote never gets grace.
  - `test_quick_tunnel_subscription_decisions.py`: failed-fetch 30 s window,
    burst single-flight, relay 2 s budget with verdict, unbounded wait with no
    verdict, remote fail-closed LOCKED, `force=True` bypass, and
    `test_non_relay_routes_keep_the_unbounded_default` (passes `deadline=None`
    for a non-relay request).
  - `test_download_preflight.py`: download route sets one 12 s deadline;
    `test_other_routes_keep_the_unbounded_default`; spent deadline no socket;
    single-flight; account-change discard; warmer.
  - `test_local_renewal.py`, `test_refresh_locking_contract.py`,
    `test_pairing_identity.py`, `test_pairing_recovery.py`,
    `test_relay_mux_fairness.py`, `test_relay_join_policy.py`,
    `test_relay_client_e2e.py`, `test_download_resume.py`,
    `test_upload_resume.py`, `test_trial_entitlement.py`,
    `test_trial_activation.py`, `test_s6_regression_fixes.py`,
    `test_download_timing.py`, `test_stream_e2e_routes.py`,
    `test_tunnel_e2e.py`, `test_recent_files_cache.py`.
- A LAN-only offline grace can preserve the existing "no cached verdict →
  503" tests if it grants only when a prior ACTIVE verdict exists; the two
  "other routes keep the unbounded default" tests would need deliberate
  updates if LAN gets a budget/decision difference.

### 5.3 Which trust domain is this code in?

`require_auth` and `require_subscription_access` are the laptop's
client-facing gate (local session token + online backend authority). The
online backend remains the authority for revocation, account deletion,
subscription and usage. Any offline grace would only defer an online
revocation check for **local LAN** traffic; it must not move a check from a
stronger domain to a weaker one, must never weaken remote (Quick Tunnel) fail
closed, and must not change relay's contract. The trade-off (a device revoked
online while the laptop has no internet remains usable on LAN until the next
successful online check) is a security decision the owner must make.

### 5.4 What is the smallest change that removes the harm?

Provisional minimum (server-only, no phone change unless the owner chooses
otherwise):

1. **`require_auth`, LAN only**: keep a last-known-ACTIVE device verdict
   (already `_cache_device_status`) usable beyond the 120 s "fresh skip"
   window when the online check cannot complete (network error, timeout, no
   online token). Do not block a LAN request on the 10–30 s online round trip
   while such a verdict exists; re-verify with a short budget or background and
   update/clear on success or explicit non-active. Move the
   `not _online_user_token` 503 so a previously-verified LAN device is not
   rejected solely for a missing/expired online token. Keep:
   - no prior ACTIVE verdict → 503 fail closed (current tests unchanged);
   - explicit 401/403/404/non-active → revoke/401 immediately;
   - relay branch and remote/Quick Tunnel strictness unchanged.
2. **`require_subscription_access`, LAN only**: when a cached subscription
   verdict exists, do not wait on the online fetch for LAN requests; use the
   cached verdict and let the warmer/background refresh update it (or use a
   short decision budget). Keep download 12 s budget; keep relay's 2 s
   budget/unbounded-without-verdict; keep Quick Tunnel force-fresh fail-closed.
3. **Usage (BASIC)**: leave unchanged unless the owner decides otherwise —
   it is a product policy ("fail closed so Basic users cannot bypass the daily
   limit").
4. **Recovery hook**: if LAN no longer returns 503 when the laptop lacks an
   online token, the phone's `local-renewal` trigger disappears. Either signal
   "online sign-in missing" in a way the phone can act on when it has
   internet (phone change), or keep a recovery path the owner chooses.

Rejected alternatives for now:
- Raising the phone's `dataRequestTimeout` — that is the relay UI-latency
  contract and would still mislabel the laptop; not a fix for LAN.
- Skipping auth/subscription gates for LAN entirely — weakens security and
  breaks explicit revocation handling.
- Removing the online usage check for BASIC without a policy decision —
  silently changes a commercial rule.

### 5.5 Does the proposed design work end to end?

Walk for `GET /api/v1/files/browse` from a LAN phone during a backend outage:

1. LAN TLS request reaches `:8443`, `require_auth` sees device-bound local
   session, local device active, prior ACTIVE verdict exists → skip/limit the
   online check, answer 200 for auth.
2. `require_subscription_access` sees cached BASIC/active verdict → returns
   immediately → browse list returns in local filesystem time (ms).
3. Phone displays files; home `/system/info` returns fast 200 instead of
   503/timeout → status remains online.
4. BASIC download still hits `consume_online_usage`: with the API unreachable
   it returns 503 `online_unreachable` unless the owner changes policy; the
   phone shows "Your laptop is up but cannot reach My Cloud right now" (not
   "laptop unreachable").
5. Quick Tunnel request still hits strict `require_auth`/subscription and
   fails closed; relay path is unchanged and still gets its cached grace and
   2 s budget.
6. When internet returns, a subsequent request re-verifies and updates or
   revokes the local state.

Assumption to verify before implementation: whether a persisted last-known
verdict is required across laptop restarts while offline (owner decision Q2),
and how an online sign-in recovery is triggered when LAN no longer 503s
(owner decision Q5).

### 5.6 What can this working copy not do?

- No phone device, no Online Backend, no relay server, no production data.
- No backend logs, so the recurring `Refresh token has been revoked` events
  cannot be explained here.
- Cannot verify actual UI strings on a device or live LAN latency; only source
  reading and hermetic unit tests are possible in this environment.

### 5.7 What verifies it, and can that verification run here?

- Server hermetic `unittest` suites need no DB/network/FastAPI startup (run
  with `venv/Scripts/python.exe -m unittest ...`): `test_require_auth_failures`,
  `test_quick_tunnel_subscription_decisions`, `test_download_preflight`,
  `test_local_renewal`, `test_refresh_locking_contract`, `test_pairing_identity`,
  `test_pairing_recovery`, `test_relay_mux_fairness`, `test_relay_join_policy`,
  `test_relay_client_e2e`, `test_download_resume`, `test_upload_resume`,
  `test_trial_entitlement`, `test_s6_regression_fixes`, `test_download_timing`,
  `test_stream_e2e_routes`, `test_tunnel_e2e`, `test_recent_files_cache`.
- New server tests to add with the approved fix: LAN + prior ACTIVE + missing
  online token allows; LAN + expired fresh-grace + backend unreachable allows
  from last-known active; LAN no prior verdict still 503; remote and relay
  contracts unchanged; explicit revocation still 401; LAN subscription returns
  cached without blocking when verdict exists.
- Phone-side change (if approved) would need `flutter analyze` and the
  existing phone suites that cover connection/probe/relay timeout behavior,
  including `test/relay_transfer_latency_test.dart` and
  `test/connectivity_service_test.dart`, `test/connection_screen_state_test.dart`.

---

## 6. Regression guardrails: what must NOT change with the fix

1. **Phone relay UI-latency fixes**: `dataRequestTimeout` 15 s idle / 45 s
   active; Content-Length forwarding; BytesBuilder/offset buffers; single E2E
   cipher; trace gating. Do not widen/narrow idle budgets as part of the LAN
   fix; keep relay service code untouched unless separately approved.
2. **Laptop relay path**: `relay_client.py` `MuxSendScheduler` control
   priority/burst, non-fatal drain timeout, TCP keepalive, write-buffer limits,
   poll intervals/backoff; `X-JCloud-Relay` marker injection and relay
   classification behavior in `require_auth`/`require_subscription_access`.
3. **Relay subscription contract** pinned by
   `test_quick_tunnel_subscription_decisions.py`: failed-attempt window 30 s,
   2 s relay budget with verdict, unbounded wait without verdict, remote
   fail-closed, `force=True` bypass.
4. **Quick Tunnel strictness**: remote no grace, fresh fail-closed PREMIUM
   subscription, tunnel E2E framing.
5. **No schema/migration**: none of the candidate designs needs one (unless
   persisting last-known device active state is chosen — still local state
   file, not a DB migration; to be stated if chosen).

---

## 7. Owner interview — confirm the architecture and choose the LAN policy

Questions are also asked in chat; answers set the design. Recommended options
are marked; none is implemented yet.

1. **LAN auth during an online outage** — Today `require_auth` re-checks
   online every >120 s and fails closed 503 if unreachable/no token
   (`server.py:2522-2759`). What should LAN do?
   - (Recommended) Allow LAN using last-known-ACTIVE pairing until the online
     backend answers again; keep immediate revocation on explicit verdicts.
   - Bounded grace (e.g., 24 h) then fail closed.
   - Keep current 120 s fail-closed.
2. **LAN offline validity across a laptop restart** — if the laptop restarts
   while offline, should the last verified active state still allow LAN?
   - (Recommended) Persist last-verified active state locally.
   - In-memory only: after restart, require one successful online check before
     LAN works.
   - Rely only on the local pairing record/device `is_active` with no expiry.
3. **LAN subscription refresh** — `require_subscription_access` can block
   5–20 s refreshing after the 5-minute cache expires, then falls back to
   cached for LAN. Should LAN wait?
   - (Recommended) Return cached verdict immediately for LAN; refresh in the
     background/warmer; keep remote/relay as is.
   - Short budget (2 s) then cached, like relay.
   - Keep current wait-then-fallback.
4. **BASIC usage meter offline** — downloads/uploads call
   `/api/v1/usage/consume` and fail closed 503 (`server.py:6390-6622`). Should
   LAN downloads/uploads work with no internet?
   - (Recommended) Keep the BASIC usage gate online-only; browsing/preview/
     recent work offline, downloads/uploads stay internet-dependent (preserves
     product policy).
   - Allow LAN downloads/uploads during outage without charging (changes
     policy; limit bypassed during outages).
   - Meter locally and reconcile when online (new local ledger; more work).
5. **Laptop online sign-in recovery** — the laptop's refresh token was revoked
   at 00:15 and the phone's `local-renewal` recovered it at 10:08:57; that
   recovery path needs internet and is currently triggered by a 503. If LAN
   stops returning 503 while offline, how should recovery work?
   - (Recommended) Laptop exposes a non-blocking "online sign-in missing"
     status; phone triggers local-renewal when it has internet (small phone
     change).
   - Keep answering 503 on a specific probe so the phone triggers recovery.
   - Manual recovery only (connection screen / re-pair while online).
6. **Phone status wording/state** — the home status maps any failed
   `/system/info` (including 503 online_unreachable) to OFFLINE/"Cannot reach
   your laptop" (`home_tab.dart:302-318`). Should the phone distinguish a
   laptop that is up but cannot reach the online service?
   - (Recommended) Yes — map 503/online codes to a distinct "laptop up, online
     unavailable" state; only mark unreachable on health failure/timeout.
   - No, leave phone UI as is; server fix is enough.
   - Yes, and stop LAN→remote fallback when LAN health is good.
7. **Relay confirmation** — as-built: auto-selected only after LAN fails;
   requires paired phone + Premium (online); laptop polls backend every 5 s;
   relayed requests get cached-active grace + 2 s subscription budget; laptop
   still enforces auth/subscription/usage; recent latency fixes remain. Confirm
   relay keeps exactly this behavior?
   - (Recommended) Confirmed — keep relay path and latency fixes untouched.
   - Needs changes (describe).
8. **Quick Tunnel confirmation** — as-built: cloudflared tunnel to
   `127.0.0.1:8000`; arrives over loopback with Cloudflare headers → remote;
   every request verifies device online with no grace and forces fresh
   subscription check, Premium only; phone obtains tunnel URL + E2E key from
   online backend; auto fallback only when no transfer active. Keep this strict?
   - (Recommended) Confirmed — keep strict.
   - Needs changes (describe).
9. **Path selection/fallback confirmation** — automatic order saved LAN →
   LAN sweep (`.200–.220`, pinned 8443) → relay → Quick Tunnel; 45 s cheap
   `/health` probe; failure escalates to full resolve only without laptop
   evidence in last 30 s (`reconnecting` otherwise); manual Connect-via tiles
   try only the chosen method. Confirm this selection and fallback design?
   - (Recommended) Confirmed — keep as is.
   - Needs changes (describe).
10. **Laptop UDP discovery** — `server.py` listens for `MY_CLOUD_DISCOVER` on
    UDP 8765 and answers `MY_CLOUD_SERVER|ip|8443`, but the current phone code
    never sends it (uses the subnet health sweep instead). Is UDP discovery
    legacy to leave alone, or intended to be used?
    - (Recommended) Legacy — leave untouched.
    - Intended — phone should use it (describe).

Decision needed before implementation: confirm/correct the answers to 1–10.
After that, the fix design (§5.4 refined by these answers) will be written
here with exact diffs planned and tests, then implemented only on the owner's
go-ahead.

---

## 8. Status

- **Investigated** — log timeline, source mechanism, connection-mode map.
- **Owner interview answered** — all ten architecture/policy answers recorded
  in `LAN_OFFLINE_FIX_DESIGN.md` §0.
- **Designed (final, awaiting go-ahead)** — `LAN_OFFLINE_FIX_DESIGN.md`;
  **not implemented**.
- **No production account, database, migration, deployment, build, commit or
  push.**
