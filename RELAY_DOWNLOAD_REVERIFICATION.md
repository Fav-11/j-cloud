# Relay download — re-verification before implementation

**Date:** 2026-12-07
**Status:** VERIFICATION ONLY. No behavior code changed.
**Purpose:** re-check the original relay/download problem against the current source,
then compare the result with `RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md` before any
implementation is approved.

---

## 0. Bottom line

The original root cause (`FileResponse` buffering / delayed first byte) is still
wrong. Re-verification confirms the relay path and the two candidate blockers, but
finds **three corrections that matter before implementing the design**:

1. **"Only downloads pay the usage call" is inaccurate.** Uploads call
   `consume_online_usage("upload")` too (`server.py:10225`, `10540`). Preview and
   browsing do not. The pre-header latency mode can affect uploads; the reported
   symptom is just where it was noticed.
2. **"Relay reconnects automatically" is real, but not the relay client rejoining.**
   An established relay transport loss calls `RelayService._teardownSocket()` →
   `_shutdown()`: the local proxy is closed, the session is deleted and every
   in-flight stream is failed (`relay_service.dart:1401-1460`). Recovery comes from
   `ConnectivityService`'s 45 s verifier → `ApiService.resolveActiveUrl()` →
   `_fetchRemoteAddress()`, which tries relay first and creates a **new** session
   (`connectivity_service.dart:87`, `472-523`; `api_service.dart:1080-1133`). The
   in-flight download is not resumed; `TransferManager` marks it failed
   (`transfer_manager.dart:463-525`). That is why downloads "stall, then the app
   reconnects after a while" while browsing recovers.
3. **The design's Part 2 B2 is insufficient as written.** A Range retry inside
   `downloadFileStreamed` would run against the dead local proxy `_baseUrl`. It must
   first re-establish relay (`RelayService.ensureRelayBaseUrl()` /
   `ApiService.resolveActiveUrl()`), wait for a new proxy URL, and then retry Range.
   Otherwise the retry fails until the 45 s verifier happens to recover the app.

The design's **Part 1** (pre-header budget) is supported by the source, with a
required cache lock and a more honest timeout statement. **Part 2 B1** (relay TTL)
remains the cleaner fix for mid-body loss. The actual production blocker still needs
the one captured log; Part 1 is safe either way.

---

## 1. Original statement being re-checked

> When downloading files over the relay connection, the connection drops and
> reconnects repeatedly ("to and fro"), causing the app to lag and downloads to fail
> or stall. Relay connects initially, the download starts, the app lags, the
> connection drops, the relay reconnects after a while. File browsing works; only
> downloads are affected.

The first proposed cause was `FileResponse` using `sendfile()`/buffering versus the
preview's `StreamingResponse`. That is disproven: Starlette 1.6.0 sends headers
first and streams 64 KiB chunks; the preliminary benchmark showed no first-byte
advantage. See `DOWNLOAD_STREAMING_FIX_DESIGN.md` §0-§1.

---

## 2. Re-verified end-to-end chain

1. **The phone really uses the relay proxy for this download.**
   `_tryRelay()` stores the local proxy URL in `_baseUrl`
   (`api_service.dart:2091-2102`), and `downloadFileStreamed` requests
   `$_baseUrl/api/v1/files/download` (`api_service.dart:7109-7140`). The plain route
   is `server.py:9653`. The `/e2e` route is not referenced by the app.

2. **Pre-header work on the laptop.**
   `require_subscription_access` runs first (cached for 300 s;
   `server.py:5623-5749`, `5822`), then the path gate and
   `consume_online_usage("download")` (`server.py:9698-9708`). Only after that does
   `FileResponse` send headers (`server.py:9712`).

3. **The phone's head timeout is 30 s.**
   The local proxy waits 30 s for the response head (`relay_service.dart:849-850`);
   the app's `client.send` also times out at 30 s (`api_service.dart:7140`). A
   pre-header wait longer than that aborts the request.

4. **The usage path can be slow.**
   For BASIC, `consume_online_usage` does a 5 s POST (`server.py:5954-5963`); on 401
   it can refresh (10 s; `6907-6935`) and retry (5 s; `5983-5992`). A stale
   subscription cache can add 5 s + 10 s + 5 s (`5623-5719`). Uploads pay the same
   usage path; preview and browsing do not.

5. **An established relay loss is terminal for the in-flight stream.**
   `_teardownSocket()` fails every pending stream with `relay tunnel closed`, then,
   because `_sessionEstablished` is true, calls `_shutdown()`
   (`relay_service.dart:1401-1424`). `_shutdown()` closes the local proxy server,
   clears the relay address/session, and deletes the backend session
   (`1426-1460`). The download's `await for` ends in an exception; no retry exists in
   `ApiService.downloadFileStreamed` or `TransferManager._runDownload`
   (`transfer_manager.dart:463-525`).

6. **Recovery is the app's connection verifier, not a relay-stream resume.**
   `ConnectivityService` probes every 45 s (`connectivity_service.dart:87`,
   `459-470`). A failed probe escalates to `recheck()` →
   `ApiService.resolveActiveUrl()` (`connectivity_service.dart:472-523`,
   `370-385`). The resolver tries LAN, then `_fetchRemoteAddress()`
   (`api_service.dart:1704-1945`), which tries
   `RelayService.ensureRelayBaseUrl()` **first** and only then the Cloudflare tunnel
   (`api_service.dart:1080-1133`). That is the "relay reconnects after a while":
   up to ~45 s plus the resolution time, with a new session, and only after the
   failed download is already over.

7. **The session lifetime is 600 s; the 120 s token is not the transfer limit.**
   `RELAY_SESSION_TTL_SECONDS = 600` is written at session creation
   (`online_backend.py:7278`, `7591`); `RELAY_TOKEN_TTL_SECONDS = 120` is the
   single-use connect token (`:7281`). The phone stores `expires_at` but only uses
   it during pairing (`relay_service.dart:353-370`); after the session is
   established, it keeps a 120 s keepalive that sends an empty ABORT
   (`relay_service.dart:152`, `1337-1356`). Whether that keepalive extends the
   relay's TTL is enforced by `relay_r5` and cannot be checked here.

8. **"App lags" has a phone-side candidate independent of the relay.**
   `downloadFileStreamed` writes every chunk and reports progress per chunk
   (`api_service.dart:7181`), and `TransferManager` emits state per progress update
   (`transfer_manager.dart:474-520`). For a large file that is thousands of
   callbacks on the app isolate. This is not proven to be the lag, but it is not the
   laptop response either.

---

## 3. Confirmed vs corrected

| Original/design statement | Re-verification |
|---|---|
| Relay connects and the download uses the plain endpoint | **Confirmed** (`api_service.dart:7109`, `server.py:9653`). |
| Browsing/preview work because they skip the usage call | **Confirmed**: preview/browsing never call `consume_online_usage`. |
| "Only downloads are affected" | **Corrected**: uploads call the usage path too (`server.py:10225`, `10540`). The latency mode is download-and-upload; the report is download-only because that is what was exercised. |
| `FileResponse` buffers and delays the first byte | **Rejected** (previous review; Starlette 1.6.0, benchmark). |
| Relay reconnects automatically after a while | **Confirmed, mechanism corrected**: `ConnectivityService` 45 s verifier → `resolveActiveUrl` → relay-first `_fetchRemoteAddress`; a new session, not the relay client rejoining the old one. The failed download is not resumed. |
| Session TTL 600 s cuts long transfers | **Plausible, external**: backend writes a 600 s expiry; `relay_r5` enforcement is outside this checkout. The phone does not proactively re-auth after establishment. |
| 30 s phone head timeout | **Confirmed** (`relay_service.dart:849-850`, `api_service.dart:7140`). |
| Design Part 1 addresses the pre-header blocker | **Supported**, with corrections below. |
| Design Part 2 B2 can retry Range in `downloadFileStreamed` | **Insufficient as written**: the proxy is gone; re-establish relay/base URL first. |

---

## 4. Corrections required in the design

### 4.1 Usage wording

Replace "only downloads pay the usage call" with "downloads and uploads call it;
preview and browsing do not." The pre-header mode applies to uploads as well.

### 4.2 Cache warmer needs a lock / single-flight

`_subscription_cache` is a plain global (`server.py:5598-5600`) mutated without a
lock (`5716`) and read from request threads. `refresh_online_access_token` has
`_online_refresh_lock` (`6904-6919`), but subscription refresh does not. A new
periodic writer increases the chance of duplicate fetches and cache flapping. Add a
`threading.Lock` (or a single-flight guard) around the subscription fetch, and skip
a tick if a request-driven fetch is already running.

### 4.3 Part 2 B2 must re-establish the relay first

After `_shutdown()`, `_baseUrl` points at a closed local proxy. A Range retry needs:

1. Detect the failed relay stream and that `_baseUrl` is the relay proxy.
2. Await `RelayService.ensureRelayBaseUrl()` or `ApiService.resolveActiveUrl()`;
   the resolver tries relay first and may legitimately choose LAN or tunnel.
3. Use the **new** base URL (the proxy port can change) and only then send the Range
   request, with backoff and a retry cap.
4. Keep the download-continuation token/usage-accounting design from §4.3 of the
   design, otherwise a resume becomes a second Basic allowance.

Without step 2, the fallback is dead on arrival after a real relay drop. This makes
B2 a larger phone change than the design currently implies; B1 remains preferable.

### 4.4 Timeout semantics

`requests`' `timeout=` is per connect/read operation, not a total wall-clock
deadline. A server that trickles bytes can exceed it. The ≈12 s budget is a target
enforced between calls, not a hard timer; state it as approximate and keep the 30 s
phone margin in mind. If a hard bound is required, a watchdog is a separate change.

### 4.5 The dead proxy is also why a user retry can look like "to and fro"

When the relay drops, the transfer fails; 45 s later the verifier reconnects and the
next user retry works, then hits the same 600 s/limit again. That matches the
reported "reconnects, then fails again" pattern without any single component
"reconnecting repeatedly" on its own.

---

## 5. Comparison with the design

| Design element | Re-verification result |
|---|---|
| Part 1: warm subscription/token caches | **Supported**; token refresh already has a lock, subscription needs one. It removes the 401/stale-cache compound path. |
| Part 1: shared ≈12 s deadline on subscription + usage | **Supported**; keep it as an approximate bound, not a hard timer. Gate stays before bytes. |
| Part 1: no usage caching, no gate move | **Correct and required**; moving the usage check after headers would send bytes before entitlement. |
| Part 2 B1: relay session lifetime / idle TTL | **Preferred**; matches the 600 s backend expiry and avoids phone complexity. External to this checkout. |
| Part 2 B2: resumable Range + token | **Concept valid**, but must add relay re-establishment before retry; otherwise it retries a closed proxy. Usage token still needed. |
| Decision gate (headers vs body) | **Valid**; the instrumentation distinguishes Mode A from Mode B. |
| "Only downloads affected" | **Needs correction** (uploads too). |
| "Relay reconnects automatically" | **Needs correction** (45 s verifier, new session, failed download not resumed). |

---

## 6. What remains unverified

- Whether `relay_r5` enforces the 600 s expiry as an absolute limit and whether the
  120 s ABORT keepalive extends it. The relay is outside this workspace.
- The production Online Backend's latency and whether the 401/stale-cache path is
  actually what the user hits.
- The phone-side cause of the perceived lag (per-chunk progress/disk writes
  suspected, not measured).
- The one captured log that would choose Part 1 vs Part 2 in production. The
  instrumentation exists in source but not in the installed build.

---

## 7. Recommendation before implementation

1. **Do not implement Part 2 B2 as written.** It needs the re-establishment step and
   the usage-continuation token; B1 is the cleaner fix if the capture shows a
   mid-body close.
2. **Part 1 is safe to implement**, but amend it first: add the subscription-cache
   lock/single-flight, correct the uploads wording, and state the timeout as
   approximate.
3. **Best sequence:** rebuild/install the instrumented build, capture one failing
   download, then choose Part 1 vs B1/B2. If you want to start now, Part 1 does not
   conflict with either Part 2 option.
4. No behavior code has been changed in this step. No migration is involved.

---

## 8. Sources re-read for this report

- `server.py`: download route/usage (`9653-9712`), usage function (`5900-5992`),
  subscription cache (`5598-5749`), auth dependency (`5822`), refresh
  (`6904-6935`), upload callers (`10225`, `10540`), e2e download (`10594`).
- `relay_client.py`: session join/close (`1023-1045`, `1214-1226`), no rejoin.
- `relay_service.dart`: teardown/shutdown (`1401-1460`), pairing TTL
  (`353-370`), keepalive (`152`, `1337-1356`), head timeout (`849-850`), hop
  headers (`877-882`).
- `connectivity_service.dart`: verify interval (`87`), verify/escalation
  (`459-523`), recheck (`370-385`).
- `api_service.dart`: relay base URL (`2091-2102`), `_fetchRemoteAddress`
  (`1080-1133`), resolver (`1704-1945`), streamed download (`7109-7181`).
- `transfer_manager.dart`: download run/no retry (`463-525`).
- `online_backend.py`: 600 s session TTL (`7278`, `7591`), 120 s token TTL
  (`7281`).
