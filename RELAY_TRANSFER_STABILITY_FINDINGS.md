# Relay transfer stability — findings and fix

**Date:** 2026-12-10
**Status:** Root cause fixed and regression-tested in `../relay_r5` source,
**deployed to the production VPS on 2026-12-10 22:13 UTC** (§8.1) and verified
there. Phone half implemented and tested. **Not yet shipped to a phone:** the
Flutter app needs a rebuild.
**Corrects the mechanism, not the goal, of:** `RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md`
§4 (Part 2). That document attributed the mid-body loss to the 600 s session
record TTL or a transient network drop. The capture in §2 below closes its
decision gate, and the actual mechanism is a cancelled frame read inside the
relay's pump.

---

## 0. Summary

Small JSON requests work over the relay; a 50 MB upload or download drops the
session mid-body, the phone re-pairs, and the transfer exhausts its retry
budget and appears stuck. The relay, not the laptop, ends the session: it closes
with the wire reason `relay_shutdown`, which this relay only emits for `eof` or
`error`.

The cause is in `relay/transport.py`. The pump wrapped `read_frame()` in
`asyncio.wait_for(..., timeout=read_timeout)`. That timeout **cancels** the
read. `read_frame()` consumes the 12-byte header first and then awaits the
payload, so a cancellation between the two discards the header. The next parse
starts at byte 0 of the payload, raises `FrameError("Bad magic bytes")`, and the
relay tears down a perfectly healthy session.

The fix holds the in-flight read as a task across timeout ticks instead of
cancelling it, and splits the close reasons so this is unambiguous next time.
The phone half raises the resume budget (progress-based, not a flat 5) and adds
a body-stall watchdog so a half-open leg resumes instead of hanging.

---

## 1. The finding, with evidence

1. **The mechanism named is the relay's frame pump.** `relay/transport.py:119`
   holds the read as `pending_read`; before the fix it was
   `await asyncio.wait_for(read_frame(src_reader), timeout=read_timeout)`
   (`_CHECK_INTERVAL = 5.0`, `:46`).
2. **The read is not cancellation-safe.** `relay/frame.py:92` consumes the
   header (`readexactly(HEADER_LEN)`), then `:128` reads the payload. A cancel
   between them loses the header; `StreamReader.readexactly` cannot restore it.
3. **What the relay does with the desync.** The next `read_frame` parses payload
   ciphertext as a header, raises `FrameError("Bad magic bytes")`, which the
   pump caught as `eof` and mapped to the wire close code `relay_shutdown`
   (old `transport.py:265-271`). Both peers receive `MSG_CLOSE`.
4. **Who is affected.** `read_frame` is called from `relay/transport.py:131`
   (both pump directions) and `relay/connection.py:212` (auth phase). Only the
   transport pump holds a session open across frames, so only it can desync a
   live transfer. The auth phase closes the connection on timeout anyway.
5. **Trust domain.** The relay is service-facing infrastructure. The fix
   changes no authentication, entitlement, revocation or routing decision; it
   only stops a timeout from destroying a healthy session.
6. **Smallest change that removes the harm.** Keep the read task alive across a
   timeout tick (`asyncio.wait` does not cancel). The larger rejected options
   are in §5.3.

---

## 2. Capture from the installed app (2026-12-10)

Source: `%LOCALAPPDATA%\J-Cloud\logs\j_cloud_server.log` (laptop, production relay).

| Time | Session age | Bytes bridged | Reason |
|---|---|---|---|
| 09:14:39 | 157.9 s | 9,313,887 | `relay_shutdown` |
| 09:20:30 | 319.6 s | 9,943,945 | `relay_shutdown` |
| 09:21:43 | 56.7 s | 6,032,565 | `relay_shutdown` |
| 19:00:24 | 3.3 s | 0 | `relay_shutdown` (browsing only) |

All four are the 50 MB video transfer (`most grateful … coza tuesday service …
21-07-2026_.mp4`). What the log proves:

- **Not the pre-header path.** `Download timing [ca934266]: response headers
  after 49.7 ms (status=200)`. Part 1 (`RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md`
  §3) is not implicated.
- **Not the relay's own limits.** The relay allows 28,800 s per session and
  900 s idle; the entitlement and revocation pollers fail safe and only close
  on a positive answer. `relay_shutdown` is outside that set.
- **Not the laptop's local socket.** The laptop received a `MSG_CLOSE` frame and
  logged no local socket error before it; the `[WinError 64]` lines that follow
  are the local pump failing *after* the relay closed.
- **Resume already worked.** `09:20:51 Download resumed at byte 971968 for …`
  `(usage already charged)` — the B2 server half and the phone's `Range` retry
  are doing their job.
- **Short, small sessions are fine.** The 19:00 session bridged 0 bytes and
  ended normally; file listings and status calls are single small frames.

**Limit of this evidence:** `relay_shutdown` is the relay's catch-all for
`eof`/`error`, so the laptop log alone cannot separate "relay desync" from "the
phone's leg died". The desync is proven in source and is reproduced by the new
unit test; the close-reason split in §5.1 makes the two distinguishable in the
relay's own audit log (`reason=peer_eof` vs `reason=protocol_error`).

---

## 3. Why only large transfers

A transfer runs in mux frames up to 60,000 bytes of plaintext
(`relay_client.py:270`, `relay_service.dart:53-59`). A 50 MB body is roughly 870
frames; a file listing is one sub-millisecond frame.

The cancellation only loses the header when the payload read is still pending at
the 5 s tick — that is, when a frame is partially received for more than five
seconds. On a saturated mobile link that happens routinely over several minutes
of transfer, and once is enough. That is why the symptom is "large files and
sometimes mid-size, never the file list", and why the sessions above died after
6–10 MB rather than at a fixed lifetime.

---

## 4. Why it ended stuck rather than recovering

- `downloadFileStreamed` allowed **5 attempts** (old `api_service.dart:7805`).
  At 6–10 MB per session a 50 MB file needs 6–9.
- `_uploadFileResumable` allowed **5 attempts** for anything under 512 MB (old
  `:6212-6213`).
- There was **no body-stall deadline**: a half-open relay leg leaves
  `response.stream` waiting forever — the literal hang.
- Each retry ran the full `resolveActiveUrl()` (LAN sweep + pairing) instead of
  re-establishing the relay directly.
- Uploads were buffered whole in the phone proxy (`relay_service.dart:816`,
  `_readBody` at `:884`), needing ~2× the file size in RAM and only starting the
  upload after the last byte was read.

---

## 5. Design as implemented

### 5.1 Relay (`../relay_r5`, deployed to production 2026-12-10)

- `relay/transport.py:119-154` — the pump holds `pending_read` as a task and
  waits on it with `asyncio.wait(..., timeout=read_timeout)`. A timeout
  (`:151`) leaves the read **running**; the next tick waits on the same task, so
  a partially received frame keeps its header. The task is cancelled only in the
  pump's `finally`, when the session is ending anyway.
- `relay/transport.py:160-167` — a failed read reports `protocol_error` for a
  `FrameError` and `peer_eof` for `IncompleteReadError`/`ConnectionError`/
  `OSError`; both are logged at DEBUG without payload bytes.
- `relay/transport.py:186-213` — handshake-window violations and unexpected
  frame types report `protocol_error`; write failures report `peer_eof`.
- `relay/transport.py:315` — the wire close code passes `peer_eof` and
  `protocol_error` through instead of collapsing them into `relay_shutdown`.
- `relay/transport.py:289-292` — the `eof` sentinel is reported as `peer_eof`.
- `relay/tests/test_r8_transport.py` — new regression tests:
  `test_frame_split_across_a_check_tick_is_still_relayed` (fails on the old
  code), `test_peer_eof_reports_peer_eof`,
  `test_malformed_frame_reports_protocol_error`.
- Existing assertions updated to the new contract: `test_r8_transport.py`
  (unexpected frame → `protocol_error`), `test_r14_improvements.py` (handshake
  violations → `protocol_error`), `test_phase3.py` (malformed mid-session frame
  closes with `protocol_error`), `test_r13_audit.py` (`peer_eof`).

### 5.2 Phone (`../j_cloud_app/my_cloud_app`)

- `api_service.dart:7806` — `downloadStallTimeout` (45 s, `@visibleForTesting`)
  applied at `:8007`: no chunk for 45 s aborts the attempt and resumes by
  `Range`, instead of waiting forever.
- `api_service.dart:7862-7890` — progress-based budget for downloads: up to 60
  attempts, but an attempt that advanced the offset is free; five consecutive
  no-progress attempts exhaust it.
- `api_service.dart:6215-6230` — the same progress-based budget for resumable
  uploads (the laptop's durable offset is the progress signal).
- `api_service.dart:7815` — `_reestablishRelayBaseUrl()`: in remote mode it asks
  `RelayService.ensureRelayBaseUrl()` directly, which reuses a live session or
  creates a new one without the LAN sweep; anything else falls back to
  `resolveActiveUrl()`.
- `relay_service.dart:821-843` — the proxy streams the request body into the mux
  as it arrives (head first, so the laptop's `X-JCloud-Relay` marker injection
  still works), with `socket.flush()` per chunk for backpressure. The
  whole-body buffer remains only as the fallback for a request with no
  `Content-Length`.
- `relay_service.dart:893` — `_sendPlain()` chunks plaintext at
  `_maxDataPlaintext`, exactly as before.

### 5.3 Rejected alternatives

| Alternative | Why rejected |
|---|---|
| Raise `_CHECK_INTERVAL` from 5 s to 60 s | Makes the desync rarer, not impossible, and delays idle/revocation checks. |
| Remove the read timeout entirely | The watcher does **not** enforce `session_idle_timeout` (only max-duration and revocation), so a half-open session would never close. |
| Make `read_frame()` itself resumable | Bigger surface change to a parser also used by the auth phase; the pump-local task is smaller and leaves `frame.py` untouched. |
| Rely on phone retries alone | The relay would still kill every large transfer; retries only convert a failure into many failures. |
| Cache or extend the 600 s session record TTL | Not the cause; the record TTL is connect/auth-scoped and the relay's own limits are 8 h / 900 s idle. |

---

## 6. Security review

- No access decision changes. `local_port` bridging, `is_path_allowed`, the
  `X-JCloud-Relay` marker, entitlement, revocation and auth are untouched.
- The relay fix only *reduces* forced closes; a genuinely malformed frame still
  closes the session, now with `protocol_error`.
- Streaming the upload body keeps the relay marker: the head is sent in its own
  first DATA envelope, so the laptop's split-at-the-request-line injection still
  classifies the request as remote (Premium/export gates unchanged).
- The new close reasons are diagnostic strings; the phone treats every
  `MSG_CLOSE` as terminal exactly as before.
- No new secret, credential, table or migration. `relay/connection.py` in
  `relay_r5` has unrelated uncommitted work that was not touched.

---

## 7. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| A stalled frame now holds a pump slot until it completes or the session limit fires | Low | Low | The watcher still enforces max-duration and revocation; idle is still checked at each tick. |
| New close reasons surprise an old client | Very low | Low | Every client already treats `MSG_CLOSE` as terminal and only logs the reason. |
| Upload streaming changes proxy buffering semantics | Low | Medium | `Content-Length` is forwarded from the request; a request without one keeps the old buffering path. |
| Progress-based budget loops longer on a pathological server | Low | Low | Hard cap of 60 attempts and 5 consecutive no-progress attempts. |

---

## 8. Verification (run in this environment)

- **Relay regression, red → green.** The new slow-frame test failed on the old
  pump (`TimeoutError`: the split frame never reached the laptop) and passes
  after the fix.
- **Relay suite:** `python -m unittest discover -s relay/tests -t .` —
  **321 tests, OK (1 skipped)**.
- **Backend real-relay e2e:** `venv/Scripts/python.exe -m unittest
  test_relay_client_e2e` — **OK**. Extended with a 4 MiB multi-frame GET
  (`/api/v1/files/large`) that asserts the full body crosses the real relay.
- **Phone:** `flutter analyze lib` — no issues. `flutter test` — **442 tests,
  all passed**, including:
  - progress resets the download budget (200 KB body, 20 KB per attempt, >5
    sessions, file completes);
  - no-progress cap (5 attempts, then `onFailure`);
  - stalled body is abandoned at the watchdog and resumed with `Range`;
  - a large upload survives more than five dropped PUTs (old flat cap of 5
    could not finish it).

### 8.1 Production deployment (2026-12-10 22:13 UTC)

Single-file deploy of `relay/transport.py` only, through SSM
(`relay_r5/deploy_transport_fix.py`). The checkout's unrelated uncommitted work
(`relay/connection.py` retry, dual-port tests) was deliberately **not** shipped.

| Item | Value |
|---|---|
| Local file sha256 | `23106e778c0e650751ae5e701fb0f1500014f2d4bcbf5d6423905b83e9367ec0` |
| Deployed file sha256 | `23106e778c0e650751ae5e701fb0f1500014f2d4bcbf5d6423905b83e9367ec0` (match) |
| Previous file | `11c0718f0c4d03914590c58e9dfc822a680740483dd74d3f3d7b3299f7c8164b` |
| Backup on VPS | `/opt/jcloud-relay/relay/transport.py.bak.20261210-221302` |
| Pre-deploy state | service active, listeners 7700 + 443, health ok, **0 active sessions** |
| Restart | clean, `NRestarts=0`, both listeners bound by the new PID 290813 |
| Health after | `{"status":"ok","listeners":[7700,443],"active_sessions":0,…}` |

Post-deploy checks, all run from this working copy:

- `deploy/staging-smoke.py --host jcloudrelay.duckdns.org --ports 7700,443` —
  **both ports pass** TLS 1.3 handshake, hostname enforcement, JCR1 auth reject
  (`auth_failed`) and untrusted-cert rejection; cert valid to 2027-01-26.
- `deploy/transfer_check.py --size-mb 64` — 64 MiB **up and down** in one
  session, ~1,100 frames per direction (far more than the 6–10 MB at which the
  old relay died), sha256 identical both ways, 14.5 MiB/s, RSS growth 8.9 MiB.

**Not run:** a real phone on mobile data after the fix, and a real 50 MB
app-level transfer. The phone's streaming-proxy path has no unit test (it needs
a live relay session); it is covered by `flutter analyze` only in this
environment. The relay audit log will now name the cause if a drop recurs.

---

## 9. What this working copy cannot do

- The VPS now runs the fixed `transport.py` (§8.1). Rollback is one command:
  `cp -a /opt/jcloud-relay/relay/transport.py.bak.20261210-221302
  /opt/jcloud-relay/relay/transport.py && systemctl restart jcloud-relay`.
- The **phone app** needs a rebuild to ship the resume/watchdog and streaming
  changes; until then a relay drop still runs the old retry budget on the device.
- No production data, backend or migration was touched. The deploy changed one
  file and restarted one service.

---

## 10. Handoff

1. ~~Deploy `../relay_r5`.~~ **Done 2026-12-10 22:13 UTC** (§8.1). Confirm in the
   relay audit log that a large transfer ends with `reason=peer_close`/
   `idle_timeout` rather than `peer_eof` mid-body.
2. Rebuild and install the phone app.
3. Re-run the 50 MB download and upload over the relay. Expected: the session
   survives the whole transfer; if the network genuinely drops, the transfer
   resumes and finishes instead of failing after five attempts.
4. If a drop still occurs, the relay audit log now names the cause
   (`peer_eof` vs `protocol_error`), which the old `relay_shutdown` could not.
