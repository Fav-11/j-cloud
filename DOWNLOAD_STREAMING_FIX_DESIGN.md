# Download streaming fix — design review

> **Superseded.** The rewritten, evidence-based design is
> `RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md`. This document is kept as the review
> and instrumentation record that led to it.

**Date:** 2026-12-07
**Status:** REVIEW ONLY for the streaming change. Measurement-only instrumentation
is implemented and tested (§11); the fix itself is not applied. No rebuild,
reinstall or deployment has been run.
**Scope reviewed:** the proposal to replace `FileResponse` with `StreamingResponse`
in `download_file` (`server.py:9561`) to stop relay downloads disconnecting.

---

## 0. Bottom line

The design targets the correct endpoint, preserves the security checks, and does
not touch the subscription gate. **But its stated root cause does not survive
verification against the installed stack**, so the change as written is very
unlikely to fix the symptom, and it introduces two real regressions.

Three claims in the design are false for this project:

1. `FileResponse` does not use `sendfile()` here and does not delay the first byte.
   Starlette 1.6.0 sends headers first and streams the file in 64 KiB chunks —
   exactly the same chunk size the preview endpoint uses. A local benchmark
   confirms it (first 64 KiB chunk: 56–62 ms via `FileResponse`, 54–173 ms via
   `StreamingResponse`; no reproducible first-byte advantage).
2. The preview endpoint does **not** set `Connection: close`. No `Connection`
   header exists anywhere in the preview or download region (`server.py:9560-9860`).
3. `FileResponse` already sends `Accept-Ranges: bytes`, `Content-Length`,
   `ETag`, and `Last-Modified`, and **already implements single and multipart
   Range requests** (`venv/Lib/site-packages/starlette/responses.py:296-470`).

The design's `Accept-Ranges: bytes` header without Range handling would turn a
working capability (resumable/partial downloads) into a broken promise.
Recommendation: **do not implement as submitted.** Measure the real cause first
(the instrumentation is now in place — §11), then either fix what the capture
shows, or implement the corrected range-aware variant in §6 (same proven preview
pattern, no regressions). The streaming fix itself is still unimplemented.

---

## 1. AGENTS.md §1 — senior-engineer self-interview

### 1.1 What does the finding claim, and is the mechanism right?

Claim: `FileResponse` buffers via `sendfile()`, delays the first byte, and lacks
streaming headers; the preview's `StreamingResponse` yields immediately. That is
the cause of the relay dropping large downloads.

Source check — false in this project:

| Claim | Actual source |
|---|---|
| `FileResponse` uses `sendfile()` | Starlette's `FileResponse` reads with `anyio` in `chunk_size = 64 * 1024` (`starlette/responses.py:296-398`). The `http.response.pathsend` branch exists only if the ASGI server advertises that extension (`:344-345`); uvicorn 0.52.4 contains no `pathsend` support (`grep -rn pathsend venv/Lib/site-packages/uvicorn/` → no matches). |
| First byte is delayed | Headers are sent (`http.response.start`) **before** the file is opened or read (`responses.py:387-398`). Benchmark on loopback: 0.056 s time-to-headers, 0.062 s to first 64 KiB chunk. |
| Download has no `Accept-Ranges` | `FileResponse` sets `accept-ranges: bytes` by default (`responses.py:319`) and supports Range/206 and multipart ranges (`:357-470`). |
| Download has no `Content-Length` | Set from `os.stat` (`responses.py:337-339`). |
| Preview sets `Connection: close` | It does not. Preview headers are `server.py:9820-9841`: Accept-Ranges, Content-Disposition, Cache-Control, X-Content-Type-Options, Content-Length, optional Content-Range. No Connection. |
| Chunk sizes are unpredictable / don't match the mux | `FileResponse` uses exactly 64 KiB (`responses.py:297`), the same as `_PREVIEW_CHUNK` (`server.py:9678`). The relay client re-chunks every stream at 60 000 bytes regardless (`relay_client.py:270`, `:1162`), so the server's chunk size does not control mux frame size at all. |

### 1.2 Who calls this, and what breaks if it changes?

- `ApiService.downloadFileStreamed` (`api_service.dart:7109`) and legacy
  `downloadFile` (`:7057`) call `GET /api/v1/files/download`; over relay,
  `_baseUrl` is the phone's local relay proxy (`api_service.dart:2100`), so this
  plain endpoint is the one in the reported path. Confirmed: no Dart code calls
  `/api/v1/files/download/e2e`.
- Relay bridge: phone proxy → mux DATA (60 000 B plaintext, +29 B E2E overhead) →
  `relay_client.pump_local_to_phone` → `127.0.0.1:8000` → uvicorn.
- **Tests:** no test calls the plain `/api/v1/files/download` endpoint today.
  `grep -n "files/download" test_*.py` matches only the E2E paths
  (`test_stream_e2e.py`, `test_stream_e2e_routes.py`). The endpoint is untested,
  which is why the design needs a new suite (§9).

### 1.3 Which trust domain?

Client-facing: `require_subscription_access` (`server.py:5731`), which itself
depends on `require_auth`. Relay requests carry `X-JCloud-Relay: 1`
(injected at `relay_client.py:1272-1281`), so the cached-subscription branch is
used, not the forced remote check. The proposed change leaves this untouched —
good. It must stay untouched.

### 1.4 Smallest change that removes the harm?

Unknown, because the harm has not been shown to originate in this endpoint.
The smallest change that *does not weaken anything* is no change until the real
blocking point is measured (§5). If parity with preview is still wanted, the
smallest safe change is to run the **existing** `_iter_file_range` plus
`_parse_byte_range` from the download endpoint (§6) — no new iterator, no header
lies, Range preserved.

### 1.5 Does it work end to end?

Walk the submitted sequence:

1. Phone builds `GET /api/v1/files/download?file_path=…`, proxy forces
   `Connection: close` on the request (`relay_service.dart:790-815`).
2. Request crosses the relay; laptop injects `X-JCloud-Relay: 1` and opens a
   local TCP connection.
3. Local server runs auth → path gate → `consume_online_usage` → returns the file.
4. `FileResponse` sends status + headers, then 64 KiB body messages.
5. Relay client reads 60 000 B at a time, E2E-encrypts (+29 B), sends mux DATA.
6. Phone proxy parses the status/headers, **drops `content-length` and
   `connection`** (`_hopHeaders`, `relay_service.dart:877-882`), streams the body
   to the app, and the app writes to disk.

Both response classes produce byte-identical app-visible output for this client.
The only server-side header that differs materially is Range support, which the
app does not use for downloads. There is no step where `FileResponse` waits
longer than `StreamingResponse`.

### 1.6 What can this working copy not verify?

- The relay server (`../relay_r5`) is outside this workspace; its session-expiry
  and close-reason behavior cannot be read here.
- The production Online Backend's latency cannot be measured from here.
- The real phone app and real relay are not available in this environment.

### 1.7 What verifies it, and can that run here?

A new TestClient suite (pattern of `test_stream_e2e_routes.py`) can run here with
no network, no DB server and no FastAPI startup. It can prove response type,
headers, byte-exact body, Range behavior, gate order and usage counting. It
**cannot** prove the relay no longer reconnects; that needs the manual relay test
in §9 and the owner's device.

---

## 2. Claim-by-claim verification

| # | Design claim | Verified? | Evidence |
|---|---|---|---|
| 1 | Download returns `FileResponse` | ✅ | `server.py:9610` |
| 2 | Preview returns `StreamingResponse` with a 64 KiB generator | ✅ | `server.py:9749-9759`, `9849` |
| 3 | `FileResponse` uses `sendfile()` / buffers first byte | ❌ | `starlette/responses.py:296-398`; uvicorn has no pathsend; benchmark §0 |
| 4 | Download lacks `Accept-Ranges` | ❌ | `responses.py:322` |
| 5 | Preview sets `Connection: close` | ❌ | `server.py:9820-9841`; no `Connection` in 9560-9860 |
| 6 | Relay reads 60 000 B / E2E adds 29 B | ✅ | `relay_client.py:270`, `1162`; E2E = 1+12+16 |
| 7 | Phone waits 30 s for response head | ✅ | `relay_service.dart:849-850` |
| 8 | `RELAY_TOKEN_TTL_SECONDS = 120` | ✅, but **connect-only** | `online_backend.py:7281`; token is single-use at AUTH, not a session lifetime |
| 9 | 64 KiB chunks matter to the mux | ❌ | Relay re-chunks at 60 000 B (`relay_client.py:1162`) |
| 10 | The change fixes the reconnect symptom | ❌ (unproven, contradicts source) | §0, §5 |

---

## 3. What the submitted design gets right

- Targets the endpoint the app actually uses over relay.
- Keeps the gate order: `is_path_allowed` → `_canonical_path` → existence check →
  `consume_online_usage` (`server.py:9572-9606`).
- Calls `consume_online_usage` before streaming, so a refused download is refused
  before any bytes leave.
- Leaves `relay_client.py`, `relay_service.dart`, the preview endpoint and the
  subscription gate alone.
- `Cache-Control: private, no-store` on a private file is appropriate.

---

## 4. Defects in the design as written

### 4.1 Range/resume regression — high

`FileResponse` currently answers `Range:` with 206 and the exact byte slice
(`responses.py:341-470`). The proposed generator ignores `Range` and returns the
whole file with 200, while advertising `Accept-Ranges: bytes`. Consequences:

- A resumed download (the natural reaction to a flaky relay) silently restarts
  from byte 0, or a client that trusts the header appends the wrong bytes.
- Any download manager using ranges gets a 200 instead of a 206.

Since the reported symptom is interrupted large downloads, removing resume is the
opposite of helpful. If this change ships, it must parse `Range` — and the code to
do that already exists (`_parse_byte_range`, `server.py:9699-9761`).

### 4.2 Filename header breaks non-ASCII names — high

The proposed header is an f-string:

```python
"Content-Disposition": f'attachment; filename="{filename}"'
```

Starlette encodes response headers as latin-1. A filename such as `résumé.pdf`
still encodes, but `отчёт.pdf`, `文件.pdf` or a name containing `"` raises
`UnicodeEncodeError` while building the response, i.e. a 500 for files that
download fine today. `FileResponse` handles this with `quote()` and
`filename*=utf-8''…` (`responses.py:320-326`); preview does the same with
`quote()` (`server.py:9822`). The replacement must reuse one of those.

### 4.3 Duplicate iterator — low

`_iter_file_download(path)` is exactly `_iter_file_range(path, 0, os.path.getsize(path))`.
Adding a second iterator for the same job is dead weight and a second place to
fix chunk/close bugs. Reuse `_iter_file_range`.

### 4.4 `Connection: close` is redundant, not a fix — informational

The phone proxy already forces `Connection: close` onto **every** bridged request
(`relay_service.dart:790-815`) and strips it from the response before the app sees
it (`_hopHeaders`, `:893-898`). The local TCP connection is per-stream anyway
(`relay_client.py:1215-1235`). The header is harmless but cannot be what fixes
the symptom.

### 4.5 HEAD behavior — low

`FileResponse` answers HEAD without reading the body (`responses.py:343`, `389-390`).
Starlette adds HEAD to a GET route, so the proposed endpoint would run the
generator and read the entire file for a HEAD request; uvicorn may discard it, but
the I/O happens. Not fatal, but a needless regression.

### 4.6 ETag / Last-Modified lost — low

`FileResponse` sends them (`responses.py:337-339`); conditional requests and
client caches lose their validation hooks. The app does not use them today, but
there is no benefit to dropping them.

### 4.7 It does not address the reported symptom — critical

See §5. The submission changes a code path that is already streaming correctly,
while the only download-specific pre-header work is the online usage call.

---

## 5. What the evidence points to instead

These are the candidates that actually differ between "browsing/preview works" and
"large download drops", in order of likelihood. None is fixed by swapping
`FileResponse` for `StreamingResponse`.

### 5.1 The usage check runs before the first byte — and only for downloads

`download_file` calls `consume_online_usage("download")` (`server.py:9606`)
**before** returning the response. For a BASIC account that function performs a
synchronous `requests.post(..., timeout=5)` to the Online Backend
(`server.py:5863-5901`); on 401 it refreshes the token (another up-to-10 s call,
`server.py:6841-6844`) and retries (another 5 s). `require_subscription_access`
can also refresh the subscription (5 s + 10 s + 5 s) when its 5-minute cache is
stale (`server.py:5563-5591`).

Preview never calls the usage endpoint. Browsing does not either. So:

- Healthy backend: a few hundred ms — invisible.
- Cold/slow backend: up to ~20 s just for usage, plus up to ~20 s for the
  subscription refresh. The phone aborts at **30 s** (`relay_service.dart:849-850`)
  and the Dart client also times out `client.send` at 30 s
  (`api_service.dart:7140`). The user sees: download starts → pause → app gives
  up → relay stream dies → retry. "To and fro."

This is the only download-specific server-side difference that matches the
symptom shape. It is testable: log the elapsed time of `consume_online_usage` and
the time from request start to `http.response.start` for one failing download.
If headers take ~30 s, the fix is in the usage path (e.g. a bounded, non-blocking
pre-check), **not** in the response class — and moving the usage call after the
headers would weaken the gate, so it must not be done casually.

### 5.2 Relay session lifetime is 600 s, not 120 s

The design cites `RELAY_TOKEN_TTL_SECONDS = 120` (`online_backend.py:7281`) and
then says not to change it. That token is single-use and only proves identity at
AUTH; it is not the session's lifetime. The session itself expires after
`RELAY_SESSION_TTL_SECONDS = 600` (`online_backend.py:7278`, inserted at `:7590`).
A large file over a slow link can cross 10 minutes; the relay then closes the
session (`relay_client.py:1207-1216`) and the client rejoins — a reconnect that no
server response class can prevent. This is out of scope for the proposed change
and would need a relay/phone-side design (renewal or resumable transfer), not a
`StreamingResponse`.

### 5.3 Phone-side write path

The phone proxy flushes after every chunk (`relay_service.dart:865`) and the
app writes each chunk to disk on the UI isolate (`api_service.dart:7181`).
That can explain "app lags" independently of the laptop. Preview streams shorter,
range-bounded bodies, so it is less exposed. Not fixable in `server.py`.

### 5.4 Not inspectable here

The relay server (`relay_r5`) is outside this workspace. Its close reasons and any
per-session duration/idle policy cannot be confirmed from this checkout. The
laptop log does print the close reason (`Relay closed session (%s)`,
`relay_client.py:1214`), so a failing-download log would settle 5.2 quickly.

---

## 6. Corrected change, if the streaming refactor is still wanted

This keeps the proven preview pattern and avoids every defect in §4. It is still
"the preview endpoint's implementation", not a new approach:

```python
@app.get("/api/v1/files/download")
def download_file(
    request: Request,                       # new: needed for Range
    file_path: str = Query(...),
    current_user: UserModel = Depends(require_subscription_access),
    db: Session = Depends(get_db),
):
    if not is_path_allowed(file_path, db):
        ... 403 (unchanged) ...

    file_path = _canonical_path(file_path)      # same order as today
    if not os.path.exists(file_path) or os.path.isdir(file_path):
        ... 404 (unchanged) ...

    consume_online_usage("download")            # still before any bytes

    size = os.path.getsize(file_path)
    byte_range = _parse_byte_range(request.headers.get("range"), size)

    from urllib.parse import quote
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": "attachment; filename*=UTF-8''"
        + quote(os.path.basename(file_path)),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }

    if byte_range is None:
        start, end, status_code = 0, size - 1, 200
    else:
        start, end = byte_range
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    length = max(end - start + 1, 0)
    headers["Content-Length"] = str(length)

    logger.info("File downloaded: %s (%d bytes)", file_path, size)

    return StreamingResponse(
        _iter_file_range(file_path, start, length),
        status_code=status_code,
        media_type="application/octet-stream",
        headers=headers,
    )
```

Notes:

- No `_iter_file_download`; `_iter_file_range` already does this and can seek.
- No `Connection: close`; the phone already forces it and strips it.
- `Content-Disposition` uses the same UTF-8 encoding preview uses.
- Range support is preserved rather than falsely advertised.
- HEAD still runs the generator; if that matters, keep `FileResponse` or add an
  explicit `request.method == "HEAD"` early return like preview does.
- If ETag/Last-Modified matter later, add them from `os.stat`, not from a new
  abstraction.

**But** §5 says this is still likely a no-op for the reported symptom. It is a
safe parity cleanup, not a fix.

---

## 7. Security review

| Concern | Assessment |
|---|---|
| Subscription gate | Untouched. `require_subscription_access` still runs first; relay uses the cached branch via `X-JCloud-Relay`. |
| Path gate order | Untouched: `is_path_allowed` (sandbox root → allowed-folder row → canonical compare) → `_canonical_path` → existence. Same as today and same as preview. |
| TOCTOU | The design adds no new window; the existing check-then-canonicalize order is preserved exactly. |
| Usage accounting | Still called before streaming; a refused/over-limit download sends no bytes. |
| Range handling (corrected variant) | Uses the canonical path and the existing parser; a bad range yields the same 416 as preview. No path information is added to headers beyond `Content-Range` for that file. |
| Header injection | The corrected variant quotes the filename; the submitted variant's raw f-string could echo quotes/control characters into a header. |
| New attack surface | None: same route, same dependencies, no new credentials or endpoints. |

No migration is involved. No trust domain moves from client-facing to
service-facing or vice versa.

---

## 8. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Change does not fix reconnects | High (source says the path already streams) | High (user-visible bug persists, time spent) | Measure header latency and relay close reason first (§5) |
| Range/resume breaks | High if submitted as-is | Medium | Corrected variant (§6) |
| Non-ASCII filenames 500 | High if submitted as-is | Medium | Use `quote`/`filename*` |
| Double iterator drifts | Medium | Low | Reuse `_iter_file_range` |
| Extra I/O on HEAD | Low | Low | Keep `FileResponse` or early-return HEAD |
| Relay session expiry >600 s still cuts long transfers | Medium | High | Separate relay/phone design; not this change |

---

## 9. Verification plan

### 9.1 Can run here (no network, no DB server, no app startup)

New `test_download_streaming.py`, modelled on `test_stream_e2e_routes.py`
(temp SQLite, temp sandbox root, `dependency_overrides` for
`require_subscription_access`, patched `consume_online_usage`, `TestClient`):

1. 200 for a file spanning several chunks; body byte-exact; `Content-Length`
   equals size; `Content-Disposition` is `attachment`; `Accept-Ranges: bytes`.
2. `Range: bytes=10-19` → 206, `Content-Range: bytes 10-19/<size>`, exactly ten
   bytes (corrected variant).
3. Range past the end → 416 with `Content-Range: bytes */<size>`.
4. Outside the sandbox root / outside allowed folders → 403, no `FileResponse`/
   generator created.
5. Missing file and directory → 404.
6. Non-ASCII filename → response builds (no `UnicodeEncodeError`).
7. `consume_online_usage` called exactly once, before the body is streamed.
8. HEAD → no body read (if the route keeps HEAD meaningful).

Run:

```
venv/Scripts/python.exe -m pytest test_download_streaming.py -q
```

Also re-run the existing relay suites to prove no bridge regression:

```
venv/Scripts/python.exe -m pytest test_relay_client_e2e.py test_relay_e2e_cipher.py test_relay_session_lifecycle.py -q
```

### 9.2 Cannot run here

- Real phone ↔ relay ↔ laptop transfer; requires the owner's device and the
  relay service.
- Production Online Backend latency; requires a paired Basic account and network.
- Relay session expiry behavior; `relay_r5` is outside this checkout.

### 9.3 Manual acceptance

1. Pair the phone over relay; download a file larger than 100 MB.
2. Record laptop log timestamps for the request start, `consume_online_usage`
   completion, `File downloaded`, and any `Relay closed session (...)`.
3. Confirm the phone's 30 s head timeout is not hit, and that the session does not
   close mid-transfer.
4. Repeat with a resumed/partial download if Range is implemented.

If the log shows headers arriving promptly and the session closing at ~600 s, the
response class is exonerated and the fix belongs in session renewal, not here.

---

## 10. Recommendation and decision requested

**Do not implement the submitted design as-is.** It changes a path that already
streams correctly, advertises Range without implementing it, and can 500 on
non-ASCII filenames.

Three options, in preference order:

1. **Measure first (recommended).** Add temporary, low-risk timing around
   `consume_online_usage` and the first response byte, plus capture the relay
   close reason from one failing download. Then fix the actual blocker. This
   follows AGENTS.md §3 (no unverified fix) and avoids shipping a placebo.
2. **Corrected parity refactor.** Implement §6 (preview's range-aware streaming,
   UTF-8 filename, no duplicate iterator). Low risk, preserves behavior, but
   likely does not change the symptom by itself.
3. **Submitted design exactly.** Not recommended; see §4 for the regressions.

No behavior change or migration is needed for any option. The measurement
instrumentation for option 1 is implemented and tested (§11); the fix awaits the
captured log and the owner's decision on the remaining options.

---

## 11. Measurement instrumentation implemented (2026-12-07)

**Status:** implemented and tested in this checkout; **not yet in the installed
build** (a rebuild is required and has not been run).

### 11.1 What was added (logging only)

| File | Change |
|---|---|
| `server.py:858` | `DownloadTimingMiddleware`, a pure ASGI pass-through for `/api/v1/files/download`. Logs a request id, time to `http.response.start`, and total body time. It does not read, buffer or re-frame the body; every other path is untouched. |
| `server.py:9653` | `download_file` times `consume_online_usage("download")` and logs the elapsed ms plus the plan, tagged with the same request id. |
| `relay_client.py:1105` | `_bridge_session` receives `session_id` and logs it with the bridge duration, the relay's close reason, and the plaintext bytes sent to the phone on `MSG_CLOSE`/`MSG_REJECT`. |
| `test_download_timing.py` | Three tests: request-id correlation, unchanged `FileResponse` headers/body and `Range: bytes=10-19` → 206, and elapsed-time measurement. |

No behavior, status code, header, gate, usage call or timeout changed.

### 11.2 Local evidence

A 32 MiB download through `TestClient` with a simulated 200 ms usage call logged:

```
Download usage check [9b5ace1c] for large.bin took 221.8 ms (plan=BASIC)
Download timing [9b5ace1c]: response headers after 250.4 ms (status=200)
Download timing [9b5ace1c]: body finished after 1214.2 ms
  (headers=250.4 ms, body=963.9 ms, status=200)
```

Test runs in this checkout:

- `pytest test_download_timing.py -q` → **3 passed**
- `pytest test_relay_e2e_cipher.py test_relay_session_lifecycle.py test_stream_e2e_routes.py -q` → **48 passed**
- `pytest test_relay_client_e2e.py -q` (real relay from `../relay_r5`, mock backend) → **1 passed**

These prove the instrumentation works and does not break the bridge. They do not
prove anything about the production relay, the phone, or the Online Backend
latency; those need the capture below.

### 11.3 Capture procedure

The installed `JCloudServer.exe` does not contain this instrumentation until it
is rebuilt and reinstalled. Once it is:

1. Reproduce one failing download (>100 MB) over the relay.
2. Read `%LOCALAPPDATA%\J-Cloud\logs\j_cloud_server.log` and extract:

```
grep -E "Download timing|Download usage check|File downloaded|Relay closed session|pump_local_to_phone stream" \
  "%LOCALAPPDATA%\J-Cloud\logs\j_cloud_server.log"
```

3. Send that output back. Interpretation:

| Observation | Meaning |
|---|---|
| `response headers after` ≥ ~30 000 ms | The phone's 30 s head timeout fired. Compare with the matching `Download usage check` ms: if usage dominates, the Online Backend call is the blocker; if usage is small, the subscription check or another pre-endpoint step is. |
| Headers fast, body ends near 600 s and `Relay closed session ... (expired/…)` follows | The 600 s relay session TTL cut the transfer; the response class is irrelevant. |
| Headers fast, body short, no `Relay closed session` line | The phone/proxy side or the network tore the stream down, not the laptop response. |
| Close reason string | Whatever the relay sent; it is logged verbatim in the parentheses. |
| `pump_local_to_phone stream N: connection error` | The local socket or phone leg died mid-stream; note whether it precedes the close line. |

The request id (`[xxxxxxxx]`) correlates the usage line with the header/body lines
even when several downloads overlap.

### 11.4 What is still not done

- No rebuild, reinstall or deployment of the instrumented code.
- No production/phone capture yet.
- No fix applied: the streaming refactor remains unimplemented (§6/§10).
