# Relay download stability — rewritten design

**Date:** 2026-12-07
**Status:** Part 1 implemented in source and unit-tested. NOT in the installed exe yet:
the installed build is instrumentation-only and is waiting for one real failing-download
capture. Part 2 remains design-only.
**Supersedes:** the `FileResponse` → `StreamingResponse` proposal. That proposal is
rejected on source and benchmark evidence; the review is kept in
`DOWNLOAD_STREAMING_FIX_DESIGN.md`.
**Re-verified against the source on 2026-12-07:** see
`RELAY_DOWNLOAD_REVERIFICATION.md`. Corrections applied here: uploads share the
usage path; the subscription cache needs a lock; the resumable fallback must
re-establish relay before retrying Range.

---

## 0. Decision summary

The first design changed a code path that is already correct. `FileResponse` sends
headers before reading the file and streams in 64 KiB chunks; the relay re-chunks at
60 000 bytes regardless. A 128 MiB loopback benchmark showed no first-byte
advantage for `StreamingResponse` (0.056–0.062 s to first chunk for `FileResponse`,
0.054–0.173 s for `StreamingResponse`). Replacing it would remove working Range
support and add a non-ASCII filename failure. **Do not implement it.**

The investigation leaves two credible failure modes for "large relay download
drops and reconnects", and they are distinguishable by the instrumentation already
in the tree:

| Mode | What happens | Evidence |
|---|---|---|
| **A. Pre-header wait** | The phone waits for response headers while the laptop does online checks. If this exceeds 30 s, the phone aborts the stream; the relay leg dies and the app retries. Downloads **and uploads** pay the usage call; browsing/preview do not, so the symptom was noticed on downloads. | Phone head timeout: `relay_service.dart:849-850`; usage call before response: `server.py:9653-9712`; 5 s + 10 s refresh + 5 s retry path: `server.py:5954-5992`, `6907-6935`; subscription cache can add 5 s + 10 s + 5 s: `server.py:5623-5719`. |
| **B. Mid-body session loss** | Headers arrive, the body streams, then the relay closes the session near its lifetime limit (or a transient drop) and the download is lost. | `RELAY_SESSION_TTL_SECONDS = 600` (`online_backend.py:7278`, applied at `:7591`). The 120 s token (`:7281`) is single-use connect-only, not a transfer limit. The laptop logs the close reason at `relay_client.py:1221`. |

**Recommendation:** implement **Part 1 (pre-header budget, server-only)** now. It is
small, keeps the subscription gate before any bytes, and removes the 30 s head-timeout
path. Implement **Part 2 only if the capture shows a mid-body close**: prefer a relay
TTL change (external `relay_r5`); use resumable Range as the in-repo fallback.

---

## 1. Corrected evidence

| Claim from the first design | Reality |
|---|---|
| `FileResponse` uses `sendfile()` and delays the first byte | Starlette 1.6.0 sends `http.response.start` first and reads 64 KiB chunks (`venv/Lib/site-packages/starlette/responses.py:296-398`). Uvicorn 0.52.4 has no `pathsend` support. |
| Download lacks `Accept-Ranges` / `Content-Length` | `FileResponse` sets both, plus ETag/Last-Modified (`responses.py:319`, `337-339`), and implements single/multipart Range (`357-470`). |
| Preview sets `Connection: close` | It does not (`server.py:9922-9941`). The phone proxy forces it on every request (`relay_service.dart:795`, `813`) and strips it from responses (`877-882`). |
| 64 KiB chunks match the mux envelope | The relay client re-chunks at `_MAX_MUX_PAYLOAD = 60_000` (`relay_client.py:270`, `1162`). |
| Token TTL 120 s explains long-transfer loss | That token is connect-only. Session lifetime is 600 s (`online_backend.py:7278`). |
| The app's streamed download uses another endpoint | It uses `/api/v1/files/download` (`api_service.dart:7109`) via the relay proxy base URL (`:2100`). The `/e2e` routes are not referenced by the app. |

`consume_online_usage` runs before headers for downloads (`server.py:9698-9708`) and
uploads (`10225`, `10540`); preview and browsing never call it. The reported symptom
is download-only because that is the flow that was exercised, but the same
pre-header delay can affect uploads.

The instrumentation added on 2026-12-07 measures exactly this split (see
`DOWNLOAD_STREAMING_FIX_DESIGN.md` §11):

```
Download usage check [id] for file took N ms (plan=…)
Download timing [id]: response headers after N ms (status=…)
Download timing [id]: body finished after N ms (headers=…, body=…)
Relay closed session <id> after N s (reason); bridged N bytes to phone
```

---

## 2. What the fix must and must not do

**Must:**

- Keep `require_subscription_access` and `consume_online_usage` **before any file
  bytes**. Moving them after headers either sends data before entitlement or turns a
  refusal into a truncated stream.
- Keep `FileResponse` and its Range/206 support. Resume is the useful capability for
  a flaky link, not a liability.
- Make the pre-header path bounded and observable.
- Leave `relay_client.py`, `relay_service.dart`, the preview route and the relay
  token TTL alone unless Part 2 is selected.

**Must not:**

- Cache a positive usage decision (that would bypass the daily limit).
- Extend the subscription cache TTL without refreshing it (stale entitlement).
- Reduce the phone's 30 s timeout (it is already the symptom, not the cause).
- Rewrite the response class (no effect; see §1).

---

## 3. Part 1 — bounded pre-header checks (server-only)

### 3.1 Goal

Make the download pre-header path finish in **≈12 s**, normally under 1 s, with one
deadline covering both the subscription check and the usage call. Treat this as an
approximate bound: `requests`' `timeout=` applies per connect/read operation, not to
total wall-clock time, so a trickling response can exceed it. A refresh that starts
near the deadline can add up to its own 10 s timeout, but the result stays under the
phone's 30 s timer. If the Online Backend is genuinely unavailable, return a clear
coded error **before** 30 s instead of letting the phone tear down the relay stream.
The cache warmer keeps the normal path from touching the deadline at all.

### 3.2 Changes

**1. Keep the subscription cache and access token warm (background).**

There is no periodic refresher today: `get_online_subscription_status` caches for
300 s (`server.py:5638`), and `refresh_subscription_cache` only invalidates on
demand (`5751-5766`). A stale cache can cost 5 s + 10 s + 5 s inside
`require_subscription_access` (cache code at `server.py:5623-5749`, caller at
`5822`), and an expired access token can
cost another 10 s + 5 s inside the usage call.

Add a daemon `OnlineCacheWarmer` started from the `__main__` entrypoint before
`_serve_forever()` (`server.py:13652-13678`), not at module import, so unit tests
that import `server.app` do not spawn it:

- Immediately on start, then every 240 s, if `_online_user_token` exists, call
  `get_online_subscription_status(force=True)` to keep the 300 s cache warm. The
  first tick matters: a download arriving just after boot must not be the request
  that discovers a cold cache.
- Refresh the access token before expiry: decode the JWT `exp` (no signature check
  needed for scheduling) and call `refresh_online_access_token()` when fewer than
  300 s remain; if the token is not a decodable JWT, refresh every 50 min.
- Back off to 15/30 min after failures; never log tokens.
- Reuse the existing `_online_refresh_lock`; the function already tolerates a
  concurrent refresh (`server.py:6907-6919`).
- Serialize subscription refreshes with a module lock or single-flight guard.
  `_subscription_cache` is currently mutated without one (`server.py:5598-5600`,
  `5716`); a periodic writer must not race request-driven fetches.

This removes the two compound 401/stale-cache paths from the request, without
changing any access decision.

**2. Bound the subscription and usage calls with one deadline.**

Extend `get_online_subscription_status(force=False, fail_closed=False, deadline=None)`
(`server.py:5623`) and `consume_online_usage(operation, deadline=None)` (`5900`):

- Before each network call, if `deadline` has passed, stop: the subscription check
  returns its cached value (the same fallback it already uses after a failed fetch);
  usage raises `CodedHTTPException(503, "download_preflight_timeout", …)`.
- Pass `timeout=min(5, remaining)` to the status GET / consume POST
  (`5954-5963`), and `timeout=min(10, remaining)` to the refresh (`6932-6935`);
  retry only if the budget still allows it (`5970-5992`).
- `deadline=None` (uploads, preview, existing callers) preserves today's behavior
  exactly. Premium still returns immediately; no new backend call.

**3. Set one deadline for the whole download preflight.**

In `require_subscription_access` (`server.py:5822`), before the subscription call:

```python
if request.url.path == "/api/v1/files/download":
    request.state.download_deadline = (
        time.monotonic() + DOWNLOAD_PREFLIGHT_BUDGET_SECONDS  # 12.0
    )
```

Pass `deadline=getattr(request.state, "download_deadline", None)` to the
subscription call, and in `download_file` (`server.py:9653`) reuse the same value for
`consume_online_usage("download", deadline=...)`. One budget covers both phases, so
neither can silently consume the other's time.

**4. Keep the existing instrumentation and log budget exhaustion.**

The timing lines already distinguish `headers` from `usage`; add one warning when
the deadline fires (`Download preflight budget exhausted after …`). This is the
evidence for whether Part 1 actually fixed the observed case.

### 3.3 Why this is the smallest safe change

- No response class change; Range, ETag and non-ASCII filenames keep working.
- No gate move: usage and subscription still run before `FileResponse`.
- No allowance caching: only existing subscription/token caches are refreshed.
- The budget only shortens waits; it cannot grant access.
- One new daemon thread, two optional parameters, one constant.

### 3.4 Security review (Part 1)

| Concern | Assessment |
|---|---|
| Subscription gate | Still first; `require_subscription_access` unchanged in ordering. |
| Usage gate | Still before bytes; `consume_online_usage` still fails closed. |
| Trust domain | Client-facing; no move to a service-facing shortcut. |
| Cache warming | Uses the same authenticated calls; no new secret. If the refresh fails, the old cache is retained and the gate still applies. If the subscription deadline is hit, the cached status is returned — the same fallback the current code uses after a failed fetch, so no new grace is introduced. |
| Background thread | Daemon, started in `__main__`, not import; no access decision is made in it. |
| Budget abuse | A tight deadline can only deny, never allow. |
| Logging | Plan and timings only; no tokens or credentials. |

### 3.5 Rejected alternatives (Part 1)

| Alternative | Why rejected |
|---|---|
| Move usage after headers | Would send bytes before the limit check or truncate a stream on refusal. |
| Cache "allowed" for N seconds | Directly weakens the Basic daily limit and is not needed for latency. |
| Raise the 300 s subscription cache TTL without a refresher | Serves on stale entitlement after cancellation. |
| Reduce the phone's 30 s timeout | Makes the symptom worse; the laptop should answer, not the phone give up sooner. |
| Streaming rewrite | No effect; removes Range (see §1). |

### 3.6 Risks (Part 1)

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Extra backend calls (1 GET/4 min, 1 refresh/~50 min) | Medium | Low | Backoff on failure; skip when no token. |
| Refresh race with another request | Low | Low | Existing refresh lock and "already refreshed" branch. |
| Budget too tight on a slow but working backend | Low | Medium | 12 s is far below the 30 s phone limit; make it env-configurable. |
| Warmer thread lifecycle | Low | Low | Daemon started in `__main__`; no-op in tests. |
| Budget is not a hard timer | Medium | Low | `requests` timeouts are per connect/read; treat ≈12 s as an approximate bound and keep the 30 s phone margin. A watchdog is a separate change if a hard limit is ever needed. |

### 3.7 Verification (Part 1, runnable here)

1. New tests for the deadlines:
   - slow usage 200 → returns/refuses within the budget;
   - 401 usage with an expired deadline → raises `download_preflight_timeout`, does
     not call refresh;
   - 401 usage with budget remaining → refresh + one retry;
   - stale subscription with an expired deadline → returns the cached status, does
     not fetch;
   - stale subscription with budget remaining → fetch/refresh within it;
   - `deadline=None` → current behavior unchanged for both functions.
2. New tests for the warmer's single tick with mocked requests: subscription
   refreshed; token refreshed when `exp` is near; no calls without a token.
3. `test_download_timing.py` still passes; add a case where the usage mock sleeps
   past the budget and assert a 503 arrives before 30 s.
4. Existing relay/stream suites (48 + the real-relay test) still pass.
5. Cannot run here: production Online Backend latency, the phone, the relay.

### 3.8 Expected outcome

| Today | After Part 1 |
|---|---|
| Warm path: ~1 s | ~1 s |
| 401 usage: up to 20 s | Warm token makes this rare; usage budget caps it at ~12 s |
| Stale subscription + 401 usage: up to 40 s | Warm cache and token make the steady state ~1 s; a cold start is bounded by the same ≈12 s deadline (plus at most a late 10 s refresh timeout), still under the phone's 30 s |
| Phone hits 30 s, relay stream dies, app retries | Phone gets headers or a coded error; no phantom reconnect in the steady state |

Part 1 does **not** make a genuinely unreachable backend serve downloads. It makes
the failure fast and explicit, and removes the false "relay is broken" signal.

---

## 4. Part 2 — mid-transfer session loss (capture-gated)

### 4.1 Trigger

Only design/implement this if the capture shows:

- `response headers after` is small (well under 2 s), **and**
- `body finished` / the close line lands near 600 s, **and**
- `Relay closed session <id> after ~600 s (…)` follows.

That is the relay's session lifetime, not the response class. After an established
relay loss, the phone proxy is shut down and every pending stream fails
(`relay_service.dart:1401-1460`); `ConnectivityService` reconnects after up to ~45 s
(`connectivity_service.dart:87`, `472-523`), but the failed download is not resumed
(`transfer_manager.dart:463-525`).

### 4.2 Option B1 — relay session lifetime (preferred, external)

The root fix belongs in the relay (`../relay_r5`, outside this workspace):

- Make the session TTL idle-based rather than absolute, or extend it while a mux
  stream is actively carrying DATA.
- Keep a hard cap (e.g. 30 min) and send an explicit close reason such as
  `session_expired` so the laptop log is unambiguous.
- No phone or server change is needed for this option.

This cannot be implemented in this checkout; it needs the relay repository and its
own tests. The design records the required contract; the owner decides whether to
take it there.

### 4.3 Option B2 — resumable Range continuation (in-repo fallback)

If B1 is not available, make the app survive a mid-body close instead of restarting
from zero.

**Server (`server.py`, `download_file`):**

- On a 200 response, issue `X-JCloud-Download-Token`: HMAC-SHA256 over
  `user id | canonical path | size | mtime_ns | expiry | nonce`, using a
  process-local secret generated at startup. Tokens are invalid after a restart,
  which is acceptable (the client restarts the transfer).
- On a request with `Range: bytes=<n>-` and `n > 0`, require and validate the token,
  bind it to the same user/path/size/ETag, and **skip** `consume_online_usage` —
  the initial request already consumed the allowance.
- Return a fresh token on the 206 and keep a bounded in-memory set (prune expired,
  cap entries). A missing/invalid token on a ranged request gets
  `403 download_session_invalid`; the client restarts from zero and pays one new
  allowance.
- Keep `FileResponse`; it already computes 206/`Content-Range` correctly.

**Phone (`api_service.dart`, `downloadFileStreamed`):**

- Track `received` and the token.
- After a relay drop the local proxy is gone: **first** await
  `RelayService.ensureRelayBaseUrl()` (or `ApiService.resolveActiveUrl()`), then use
  the new base URL. The 45 s `ConnectivityService` verifier is too slow to rely on,
  and the proxy port can change; a retry against the old `_baseUrl` hits a closed
  port. This re-establishment is the part the first draft missed.
- Then retry with `Range: bytes=<received>-` and the token, append to the sink, and
  continue.
- If the server answers 200 (ignored Range or file changed), truncate and restart
  once; if 403, restart once without the token.
- Cap attempts (e.g. 5) with backoff; verify the final size/Content-Length.

**Usage accounting:** exactly one Basic allowance per logical download. The token is
the proof; no continuation consumes again. A token is single-transfer, expires
(15 min), and is revoked when the full size has been served.

As implemented the store holds at most 256 entries (`DOWNLOAD_RESUME_MAX_ENTRIES`)
and prunes revoked/expired nonces after each insert, so an unbounded retry loop
cannot grow it.

**Security (B2):** token is HMAC-signed, bound to user + canonical path + size +
mtime, expires, and never bypasses `is_path_allowed` (every request still runs the
path gate). No new credential or DB table; the token store is in memory and bounded.

> Implemented as described in §6 — with two details the interview added: the
> `Range` that counts as a resume is only an open-ended `bytes=<n>-` with `n > 0`
> (a bounded range stays a seek and pays the ordinary path), and the token is
> rotated on every continuation so a long transfer never reuses one nonce.

**Risks (B2):** token replay within the TTL (limit continuations and total bytes);
file changed mid-transfer (ETag/size mismatch → restart); phone complexity; more
tests. This is why B1 is preferred.

### 4.4 Option B3 — silent restart from zero

Rejected. It wastes bandwidth, burns Basic allowances, and can never finish a file
that takes longer than the session TTL.

---

## 5. Decision gate

The instrumentation is built into the currently installed exe. After one failing
download, read:

```
%LOCALAPPDATA%\J-Cloud\logs\j_cloud_server.log
```

| Capture | Diagnosis | Action |
|---|---|---|
| `response headers after` ≥ ~30 000 ms | Mode A; the phone's head timer fired | **Part 1**. If the matching usage line dominates, the usage call is confirmed; if not, add the subscription deadline follow-up. |
| Headers < 2 000 ms; body ends ~600 s; `Relay closed session …` | Mode B; session lifetime | **Part 2 B1** (preferred) or B2. |
| Headers < 2 000 ms; body short; no close line | Phone/proxy or network leg | Investigate `relay_service.dart` / `pump_local_to_phone`; neither Part 1 nor B2 is the right first move. |
| `pump_local_to_phone stream N: connection error` before the close | Local socket/phone leg died | Same as above; note the stream id and timing. |

Part 1 is safe to implement before the capture because it changes no access
decision and only bounds waits. Part 2 waits for the evidence.

### 5.1 Historical capture (2026-12-06 13:47) — mid-body, not pre-header

No new instrumented download has been captured. The installed exe has logged only
the 401 instrumentation probe (`09:02:52`), and there has been no relay session or
`File downloaded` line since it started at `09:02`. The nearest real failing
transfer in the same log is from the previous build and is still diagnostic:

```
13:39:25.613  Joining relay session bfe7bb79-...
13:47:11.002  Relay stream 74: new local connection to 127.0.0.1:8000
13:47:11.026  File downloaded: c:\users\fav-11\videos\cinematic_whatsapp.mp4
13:50:03.213  Relay session bfe7bb79-... ended
13:50:03.213  pump_local_to_phone stream 74: connection error: [WinError 64]
              The specified network name is no longer available
13:50:03.217  Relay session ended with error: ... category=connection_aborted
```

- **Pre-header delay is ruled out for this event.** The relay connection to the
  local server opened at `13:47:11.002` and the endpoint logged `File downloaded`
  24 ms later. Whatever the subscription and usage checks cost, headers were not
  waiting 30 s.
- **The loss was mid-body.** Stream 74 stayed open for 172.2 s and died when the
  whole relay session aborted, not when the phone's head timer fired.
- **The session was 637.6 s old** (`13:39:25.613` to `13:50:03.213`), close to the
  backend's 600 s session record TTL, so expiry is plausible. But the laptop also
  logged backend `ReadTimeout`/`ConnectionError` at `13:49:00`–`13:50:03`, and the
  close was an abort with no `Relay closed session (...)` control frame. A
  transient network drop is at least as likely as an orderly relay expiry.

This event therefore supports **Part 2**, not Part 1. It does not by itself choose
B1 (relay TTL) over B2 (resumable Range): an orderly `Relay closed session ...
(expired)` needs B1, while a `connection_aborted` with no close frame (what this
capture shows, twice, with backend `ReadTimeout`/`ConnectionError` in the same
window) needs B2. **B2 is the only one implementable in this workspace**, and it
also covers the B1 case, because a resumed `Range` request after a reconnect pays
no second allowance and finishes the file. The gate is therefore closed as
*B2 implemented server-side; B1 remains an external follow-up*.

### 5.2 2026-12-10 capture — Part 1 and the TTL are both ruled out

One real failing 50 MB download was captured in the installed app's log. The
close was mid-body with `Relay closed session ... (relay_shutdown)` after
bridging 6–10 MB, while `response headers after 49.7 ms` rules out the pre-header
path and the relay's own limits (8 h duration, 900 s idle, fail-safe entitlement
and revocation pollers) cannot produce that reason.

The mechanism is a cancelled frame read in the relay pump, not the 600 s session
record TTL: `asyncio.wait_for` cancels `read_frame()` every check tick, and a
cancel between the 12-byte header and the payload loses the header. See
`RELAY_TRANSFER_STABILITY_FINDINGS.md` §2–§3 for the evidence and §5 for the fix.
B2 (resumable Range) remains correct and is now paired with the root fix; the
600 s TTL is not implicated.

---

## 6. B2 as implemented — server side (this checkout)

**Owner authorisation for the server half was given by the request to implement
Part 2 B2; the design, the interview evidence, the rejected alternative, the risk
and the verification are recorded here as AGENTS.md §2 requires. The phone half
was not written, because that app is outside this project folder — see §8 item 2.**

Implemented on 2026-12-07 after re-reading the live source, not from the design
alone.

### 6.1 Interview evidence (file:line)

1. **The mechanism named is the download route.** `download_file` is
   `@app.get("/api/v1/files/download")` at [server.py:10258](server.py#L10258);
   `_canonical_path` is [server.py:9402](server.py#L9402) and the endpoint really
   does re-canonicalise after `is_path_allowed` ([server.py:10300](server.py#L10300)),
   so the resume binding must use that canonical value, not the query string.
2. **Who charges the allowance.** `consume_online_usage("download", ...)` is
   [server.py:6224](server.py#L6224) and is called once per download request from
   the endpoint's else-branch. No other caller in `server.py` charges downloads, so
   skipping it on a validated continuation charges nothing twice — and cannot be
   bypassed, because reaching the continuation branch requires a valid token.
3. **Callers of the response contract.** `FileResponse` is unchanged; it already
   answers 206/`Content-Range` (starlette `responses.py:296`). Grep for the new
   header name finds only server-side code and `test_download_resume.py` — no
   phone or relay code reads it in this checkout, so nothing outside the endpoint
   is affected.
4. **Trust domain.** The route sits behind `require_subscription_access`
   (`get_current_user` trust domain). The resume check is *additive*: a ranged
   request still runs `is_path_allowed`, still requires an authenticated user, and
   gains one more check rather than losing one. No service-facing secret
   (`_require_relay_secret`) is involved, and nothing moves to a weaker domain.
5. **Smallest change that removes the harm.** Freeze the file identity in the
   token (user + canonical path + size + mtime_ns) and let a validated token prove
   the allowance was paid. The larger rejected option — charging per byte or
   storing transfer state in the database — needs a migration (owner-applied) and
   changes the usage contract for every client.
6. **What this working copy cannot do.** The relay server (`relay_r5`) is outside
   this checkout, so B1 (idle-based session TTL) is not implementable here. The
   phone app lives in a separate checkout (`../j_cloud_app/my_cloud_app`), so the
   `Range` retry it must send is described below but is **not implemented here**.
   No production data, backend or phone was used.
7. **What verifies it.** `test_download_resume.py` — it imports `server` and calls
   the endpoint directly with faked auth, a mocked path gate and a mocked usage
   call, so it needs no database, no network and no app startup.

### 6.2 Code

- [server.py:10049-10250](server.py#L10049-L10250): constants, the process-local
  `secrets.token_bytes(32)` HMAC secret, the bounded/nonce-keyed store, and
  `_issue_download_resume_token` / `_lookup_download_resume_token` /
  `_rotate_download_resume_token` / `_revoke_download_resume_token` /
  `_download_continuation_start`.
- [server.py:10258-10402](server.py#L10258-L10402): `download_file` now branches on
  `_download_continuation_start(request.headers.get("range"))`:
  - no open-ended `bytes=<n>-` with `n > 0` → the existing path, `consume_online_usage`
    is called exactly once and a token is issued on the 200;
  - continuation → the token is validated (shape, HMAC over the identity including
    the expiry text, expiry, not revoked, and the stored record matches
    user/path/size/mtime_ns), usage is **not** called, the nonce is rotated, a fresh
    token is returned on the 206, and the bytes the client already holds are never
    re-sent by `FileResponse`.
- Fail-closed cases: missing/forged/expired/spent/mismatched token, or a
  continuation at or past `file size` → `403 download_session_invalid` or `416`,
  and the token is spent so a replay cannot be honoured.

### 6.3 Not implemented here — the phone half

End-to-end resume needs the client to send the retry. In the Flutter checkout the
missing pieces are `downloadFileStreamed` (`api_service.dart:7109`), the phone
proxy teardown in `relay_service.dart`, and the download task in
`transfer_manager.dart`. Because that app is outside this project folder, it was
left untouched and is listed as the next step in §8.

---

## 7. Verification summary

**Implemented and run here on 2026-12-07:**

- Instrumentation-only build: `build_desktop.ps1` (SMOKE TEST PASSED), `makensis`,
  and `install_build.py` verified the installed exe hash. A 401 to the download route
  produced `Download timing [...]` in the installed build's log, proving the
  middleware is live.
- Part 1: `test_download_preflight.py` (deadline exhaustion, fail-closed cached
  fallback, coded 503, Premium no-network path, one shared route deadline, non-download
  `deadline=None`, single-flight refresh including the fail-closed waiter, discarding a
  fetch that spans a re-pair, warmer token/backoff behavior) and
  `test_download_timing.py` pass: **16 passed**.
- Part 2 / B2 (server): `test_download_resume.py` — **15 passed**. It covers
  the paid transfer issuing one token and charging one allowance, a 206 continuation
  at a mid-body byte with the correct `Content-Range`, the resumed body concatenating
  to exactly the original bytes, no second `consume_online_usage` call across repeated
  continuations, token rotation on each continuation, and fail-closed 403/416 for a
  forged, expired, replayed, revoked, wrong-user, wrong-path, wrong-size,
  wrong-mtime and out-of-bounds token.
- The affected relay/stream/auth set
  (`test_download_preflight`, `test_download_timing`, `test_stream_e2e_routes`,
  `test_require_auth_failures`, `test_stream_e2e`, `test_relay_client_e2e`,
  `test_tunnel_e2e`, `test_download_resume`): **74 passed**. (The earlier
  "90 passed" predates `test_download_resume`; the same command with the new suite
  is 74.)
- The only warning was a UDP 8765 bind clash caused by the installed app already
  running while the tests imported `server`; it is not a test failure.

**Not runnable here:**

- Production Online Backend latency; the real phone; the relay's 600 s expiry
  (`relay_r5` is outside the workspace).
- A real download over the relay against Part 1. The installed exe does **not**
  contain Part 1, deliberately: the capture must describe the unfixed behavior.
- Any claim that the production symptom is gone until the owner captures a real
  download after Part 1 is installed.

No schema change or migration is involved in either part.

---

## 8. Current handoff

1. **Rebuild and install** this source (it carries both Part 1 and the B2 server
   side) and capture one failing large download again; a *successful* resumed
   download will log `Download resumed at byte N for <path> (usage already charged)`.
2. **Implement the phone half** (`../j_cloud_app/my_cloud_app`, §6.3): track
   `received` and the token, re-establish the relay base URL after a drop, then
   retry with `Range: bytes=<received>-` plus `X-JCloud-Download-Token` and append to
   the sink. Without it the server half is inert, because only the phone can request
   a continuation.
3. **B1 (relay TTL) remains an external follow-up** in `../relay_r5`: make the
   session TTL idle-based and close with an explicit `session_expired` reason. It
   removes the drop at the source; B2 makes the drop survivable.
4. Nothing is claimed fixed in production until the owner captures a real download
   that survives a drop.
