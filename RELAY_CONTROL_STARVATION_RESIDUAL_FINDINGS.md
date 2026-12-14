# Relay control latency during bulk transfer — residual-cause findings

Status: **implemented in this working copy (laptop-only); field acceptance pending install authorization.** See §11 for what was implemented and what was actually run.

Scope: explains the 2026-12-11 14:38–14:53 control-latency excursion (p95 up to 11,035 ms, single max 35,749 ms) that occurred *while the mux fairness fix was already running*. §4 records the plan that was proposed; §11 records what was actually implemented and run.


---

## 1. The claim under test

The earlier finding (RELAY_MUX_FAIRNESS_DESIGN.md) attributed control latency to
application queue-ahead: a control envelope queued behind a 60 KB bulk chunk
while one session-wide lock was held across `writer.drain()`. That fix
(`MuxSendScheduler`) is **deployed and was live during this transfer**, so the
question is what is left, not whether that fix worked.

## 2. Confirmed evidence (frozen logs, 2026-12-11)

Source of truth: `laptop_log_post.log` (delta of 1,012 lines, 14:40:59 → 15:53:00)
and `logcat_relay_post.log`. The 60 s `send metrics` lines
(`relay_client.py:1533-1550`) exist **only** in the new scheduler, so their
presence proves the running laptop process is the fixed code.

| Time | control | p95 | max | bytes_ahead_max | bulk | max_queued |
|---|---|---|---|---|---|---|
| 14:35:58 | 11 | 1 ms | 1 ms | 4,013 | 11 | 4,013 |
| 14:38:24 | 17 | 234 ms | 293 ms | 4,013 | 72 | 247,004 |
| 14:39:24 | 27 | 383 ms | 12,366 ms | 4,013 | 450 | 248,590 |
| 14:40:24 | 32 | 8,874 ms | 35,749 ms | 4,013 | 499 | 248,590 |
| 14:41:24 | 36 | 11,035 ms | 35,749 ms | 4,013 | 963 | 248,590 |
| 14:46:24 | 75 | 3,082 ms | 35,749 ms | 4,013 | 3,158 | 248,590 |
| 14:53:24 | 123 | 2,534 ms | 35,749 ms | 4,013 | 3,582 | 248,590 |
| **15:12:07 → 15:55 (new session)** | 13→303 | **1 ms** | **≤4 ms** | 1,378 | 13→303 | ≤1,378 |

Session `8326ed2c-…` ran 14:38:24 → 14:53:38, ending with
`[WinError 121] The semaphore timeout period has expired`.

Two facts in this table carry the whole diagnosis:

- **`bytes_ahead_max` is constant at 4,013 bytes for the entire bad session.**
  Queue-ahead is *not* the residual cause. 4,013 B ≈ 4 control frames — exactly
  the `_CONTROL_BURST_FRAMES = 4` cap at `relay_client.py:351,628`, i.e. the
  only frames ever ahead of a control envelope were other control frames.
- **`control_wait` reached 35.7 s while only ~4 KB was written ahead of it.**
  A control envelope's wait is therefore the duration of the `await
  self._drain()` that was *already in flight* when it was enqueued
  (`relay_client.py:689-690`) — no amount of queue priority can preempt an
  in-flight drain, because the single writer task is parked inside it.

### 2.1 Event-loop starvation — ruled out (measured)

`SlowRequestMiddleware` (`server.py:1253`) logs every `/api/v1` request over 1 s:

- bad window (14:38–14:55): **9** slow requests
- healthy window (15:12–15:55): **18** slow requests

If the relay client's event loop were starved (CPU, AES-GCM, file IO, uvicorn
scans), the bad window would show *more*, not fewer, slow requests. It shows
fewer. The loop was running. Individual slow requests that do exist are ordinary
server cost, not relay starvation: `files/recent` 5,795 ms, `system/power`
9,680 ms, `system/power` 4,577 ms — and `files/download` **516,392 ms
(status=200)**, the 54 MB bulk request taking 8.6 min to produce 54.02 MB ≈
**104 KB/s**. That last line is the throughput measurement that pins the
transport, not the app, as the constraint.

### 2.2 Path stall — corroborated by four independent signals in the same window

- `Relay session ended with error: relay=jcloudrelay.duckdns.org:443
  category=os_error error=[WinError 121]` (14:53:38). WinError 121 is the laptop
  seeing no TCP progress on the relay connection for a full retransmit window.
- `ConnectionResetError(10054, … forcibly closed by the remote host)` on the
  relay poll (14:39:49, 14:53:35).
- `ConnectTimeoutError`, `Read timeout (5 s)`, `Read timeout (15 s)`, and
  `getaddrinfo failed … NameResolutionError` (14:40:23 → 14:54:50): the laptop's
  outbound path to *any* host (backend included) was impaired, not only to the
  relay.
- Phone side (`logcat_relay_post.log`): Wi‑Fi off, `Transports: CELLULAR` only
  (~4.6–5.4 Mbps ≈ 575 KB/s ceiling), and the periodic LAN probe failing every
  ~3 s. The cellular ceiling is 5× the achieved 104 KB/s.

A stalled-then-dying TCP path explains every number: the writer parked in
`drain()` for 11–36 s, then the connection died at 14:53:38.

### 2.3 What the fairness fix did achieve (in-field verification)

The design's acceptance target was "bytes ahead ≤ one bulk frame + write buffer,
control p95 ≤ 300 ms". Bytes-ahead is verified **4,013 B throughout** — better
than the design bound (one 16 KB bulk frame + 64 KiB buffer). The target that
was *not* met is p95, and §2.1–2.2 show why: the remaining waits are socket
backpressure, not queue position.

## 3. Mechanism (why an in-flight drain holds control hostage — as of the pre-fix code)

`MuxSendScheduler._writer_loop` (`relay_client.py:654-691`):

```
item = self._pop()                 # control first, 4-frame burst cap
self._write(item.data)             # write is a buffered memcpy, never blocks
...
if self._buffered() >= self.high_water:   # line 689
    await self._drain()                   # line 690 — BLOCKS until the socket
                                          # accepts down to the low-water mark
```

`high_water` is 64 KiB, set twice: as the scheduler default and again via
`transport.set_write_buffer_limits(high=64 KiB, low=16 KiB)`
(`relay_client.py:1519-1529`), with the comment "64 KiB at the measured 287 KB/s
is the difference between a 1.7 s wait and a ~0.2 s one".

That reasoning holds while the socket keeps accepting. It fails when the socket
accepts *nothing*: `drain()` is unbounded, so the writer stays parked, and every
control envelope enqueued during the park waits the full park duration —
precisely the observed 11 s p95 / 35.7 s max with ~4 KB ahead. The 64 KiB
already inside the socket is also, from the peer's view, the first data it must
pull down before the control frame is even reached.

**Consequence:** a control frame (the phone's 260-byte status poll response, an
ABORT, a HALF_CLOSE) has no bound tighter than "whatever the socket is doing
right now". On this network that bound was 35.7 s, i.e. the phone's control poll
RTT is hostage to the bulk link.

## 4. Proposed fix as written (superseded by §11 — see §11 for what shipped)

Three parts, ordered by benefit/cost. All are laptop-side, `relay_client.py`
only. No wire change, no relay/VPS change, no phone change, no new credential.

### F1 (proposed). A bulk-induced `drain()` must never park a control frame (core)

Restructure the drain gate in `_writer_loop` so the drain is taken only when the
frame just written is bulk *and* no control envelope is waiting:

```python
# after write + bookkeeping
pending_control = bool(self._control)
is_bulk = not item.control
if is_bulk and not pending_control and self._buffered() >= self.high_water:
    await self._drain()
```

Effect: `drain()` is only ever in flight while the queue's head is bulk. A
control envelope therefore waits at most the tail of one already-started
drain (≤64 KiB / live socket rate) and, on a fully stalled socket, still gets
written into the transport buffer ahead of any later bulk frame. Worst-case
*app-side* control wait becomes bounded by `high_water` bytes rather than by
"the park duration", which is the property F1 buys.

### F2 (proposed). Bound the drain wait, and treat a timeout as a stall, not a hang

```python
drain_timeout = max(2.0, self.high_water / max(self._min_accept_bps, 1.0))
try:
    await asyncio.wait_for(self._drain(), timeout=drain_timeout)
except asyncio.TimeoutError:
    self.metrics.drain_timeouts += 1
    logger.warning("Relay session %s: send drain stalled >%.1fs (buffered=%d)",
                   session_id, drain_timeout, self._buffered())
    if self.metrics.drain_timeouts >= N:
        raise  # close the session; the phone creates a new one
```

Rationale: this session's outcome was a 35.7 s stall followed by a connection
death 14 minutes later. Converting a silent stall into a bounded, logged,
explicit session close makes the failure visible and recovers on the existing
reconnect path instead of leaving control polls to time out one by one.
`drain()` timing out is non-fatal in asyncio — the transport keeps the bytes and
keeps trying — and the existing byte caps (`_STREAM_MAX_QUEUED` 256 KiB,
`_SESSION_MAX_QUEUED` 1 MiB) still bound memory.

### F3 (proposed, not done). Lower high_water to 32 KiB

Directly divides the bytes a control frame can sit behind in the socket. Costs
one extra syscall per 32 KiB (≈1 per 2 bulk frames), which is immaterial at
104 KB/s. Do this only if F1+F2 do not meet the ≤300 ms target, because it
slightly reduces sustained throughput.

## 5. Why this does not weaken security

- No change to `e2e_encrypt` / `e2e_decrypt`, the `X-JCloud-Relay: 1` marker
  injection, `MSG_AUTH`, token handling, entitlement or relay-session checks.
- The scheduler is purely egress *ordering*; reordering control ahead of bulk
  cannot forge, replay or escalate anything, and per-stream FIFO
  (`relay_client.py:564-586`, HALF_CLOSE enqueued in-stream) is untouched.
- F2 adds a failure mode (session close) that already exists today
  (`WinError 121` teardown) — it only makes it earlier and logged.
- Fails in the safe direction: no data is dropped, only the session ends and
  the phone re-pairs, which is the current behaviour.

## 6. Rejected alternatives

| Option | Why rejected for this finding |
|---|---|
| Dual relay session for bulk | Zero interference and 2× window, but needs backend slot accounting, a second pairing path and phone routing. This excursion is a path stall, not a contention problem — a second session would stall identically. (Still the right escalation for *throughput*.) |
| QUIC / HTTP/3 data plane | UDP/443, relay rewrite, no mature Dart QUIC client; does not fix a stalled path either. |
| "Prioritise control frames" only | Already done and verified (bytes_ahead_max = 4,013 B). Re-proposing it would be answering the question the data already answered. |
| Raise `max_queued` / bigger queue | Hides backpressure and grows memory; the queue was bounded and behaved correctly (248,590 B < 256 KiB stream cap). |
| TCP_NODELAY on the relay socket | asyncio already sets it for `create_connection`; Nagle is not in the 11–36 s path. |
| Phone-side / relay-side change | Unmeasured. The laptop's egress half alone accounts for the max wait; changing the unmeasured half first would be a guess. |

## 7. Risks

- F1 reduces bulk throughput slightly (drain taken at 64 KiB regardless; only
  the *ordering* of the gate changes — expected effect on throughput ≈ 0).
- F2's `drain_timeouts >= N` threshold needs a real value; setting it too low
  tears down healthy sessions on a genuinely slow-but-alive link. Propose
  N = 3 consecutive stalls before close, plus the existing `metrics` visibility.
- `min_accept_bps` is unknown until measured; propose deriving it from the
  session's own recent bulk bytes/sec so it self-tunes instead of hard-coding
  104 KB/s.

## 8. Verification plan (superseded by §11 — what was actually run)

Preserved below as the pre-implementation plan; the actual outcome is in §11.

### Originally proposed (pre-implementation)

Tests in this repo need no database, no network and no FastAPI startup.

- `test_relay_mux_fairness.py` — **ran here, 8 passed in 21.1 s**. Covers the
  current scheduler on a deterministic fake link (64 KiB/drain, no wall clock).
  It would need two new cases: (a) a `drain()` that never returns must not add
  to a control envelope's wait (F1), (b) a bounded drain timeout raises after
  N stalls (F2). Both are expressible on the existing fake link.
- `test_relay_client_e2e.py`, `test_download_timing.py`, `test_upload_resume.py`
  — real relay + mock backend, local; re-run after the change to catch
  regression, unchanged wire format.
- **Cannot be run here:** the in-field acceptance measurement. That needs the
  install authorization (rebuild → install → real phone transfer over the
  relay on a cellular path), which the relay SKILL forbids without explicit
  owner authorization. State the limit rather than assume it.
- Acceptance target when it *can* be run: the 260-byte poll response during a
  50 MB relay transfer lands ≤ 300 ms p95, and `metrics` reports a new
  `drain_timeouts` counter that stays at 0 on a healthy link.

## 9. Limits of this working copy

- No relay-server (VPS) access, no production data, no phone-app build, no
  install step. The relay/VPS half of the RTT is **unmeasured** — only the
  laptop→relay egress half has instrumentation.
- The laptop↔backend errors and the relay `WinError 121` are observed from the
  laptop side only; whether the stall originated on the laptop's uplink, the
  carrier path or the VPS cannot be determined from these logs.
- Earlier historical memory of a withdrawn `deleted_at`-style claim
  (STAGE4 §0) is the reason the mechanism here is quoted from the live source
  rather than from memory; every line number above was re-read from
  `relay_client.py` / `server.py` at the cited location.

## 10. Outstanding questions for the owner

1. Is F1+F2 acceptable in principle (no new credential, no install needed to
   test locally, but DOES need an install for field acceptance)?
2. Is there budget to add the phone-side control RTT sample so the relay→phone
   leg is attributable, or keep scope laptop-only?
3. Should the session teardown on N consecutive drain stalls be automatic, or
   log-only until it has been observed on a real transfer?

## 11. Implementation result (2026-12-11)

Implemented in `relay_client.py` only (plus `test_relay_mux_fairness.py`). No
wire-format change, no relay/VPS change, no phone change, no migration, no
install, no production action.

### F1 — the drain is never in flight while control waits

The gate in `_writer_loop` is now:

```python
if (self._buffered() >= self.high_water
        and self._buffered() < self.no_drain_limit
        and self._control):
    continue        # write the pending control frame first
if self._buffered() >= self.high_water:
    await self._bounded_drain()
```

`no_drain_limit = high_water * 4` (256 KiB, `_SESSION_CONTROL_HEADROOM`). Two
deliberate deviations from the sketch in §4, both for a reason the sketch did
not cover:

- The gate keys on **pending control** (queue state) rather than on
  `item.control` of the frame just written — a frame already handed to the
  transport cannot be un-written, so the property F1 buys is about what the
  writer does *next*, and `continue` achieves exactly that.
- The ceiling exists because with the gate, a bulk frame no longer waits for a
  drain while control is busy, so the transport buffer needs a hard cap of its
  own. Beyond it we drain — and that drain is bounded by F2.

Per-stream FIFO ordering is untouched; the sticky per-stream bulk
classification from the mux stage still prevents a small tail frame from
overtaking bulk DATA of the *same* stream.

### F2 — bounded drain, stall counter, owner hook

`_bounded_drain()` wraps `drain()` in
`asyncio.wait_for(..., timeout=self.drain_timeout)`, where
`drain_timeout = max(_SESSION_DRAIN_TIMEOUT_MIN, high_water /
_SESSION_MIN_ACCEPT_BPS)` = **2.0 s** at 64 KiB over the 32 KB/s floor
(`relay_client.py:474-480`). On timeout it increments `metrics.drain_timeouts`
and a consecutive counter, logs a warning carrying `buffered=` and
`consecutive=`, and resets the streak on the next successful drain. After
`stall_limit` (default **3**, `_SESSION_DRAIN_STALL_LIMIT`) consecutive stalls
it calls the new `_fire_stalled(reason)` hook and raises
`ConnectionError(reason)`, which the writer loop turns into a closed
scheduler.

The owner hook is wired at `relay_client.py:1644` (`stall_close_session`): it
logs the session id and the reason and calls `transport.abort()`, **not**
`close()` — `close()` waits for the buffered writes to flush, and on a stalled
path they never do, which is the hang F2 exists to remove. The phone re-pairs
on the existing reconnect path.

A timeout is not data-fatal: asyncio keeps the bytes and keeps trying, and
memory stays bounded by `_STREAM_MAX_QUEUED` (256 KiB) / `_SESSION_MAX_QUEUED`
(1 MiB).

### F3 — not done (proposed, not implemented)

`high_water` stays 64 KiB. Lower it only if a field measurement still misses
the ≤ 300 ms p95 target, as §4 says.

### Observability

`MuxSendMetrics` gained `drain_calls`, `drain_timeouts`, `drain_stalls_max` and
`control_samples`. The 60 s per-session log line now ends
`drains=%d stalls=%d` (`relay_client.py:1692,1713`), so §8's acceptance
criterion — a stall counter that stays at 0 on a healthy link — is observable
in the same log line the field already reads.

### Verification actually run in this environment

No database, no network client of the project's own, no FastAPI startup, no
relay server process:

| Suite | Result |
|---|---|
| `test_relay_mux_fairness` | **9 tests, OK** (≈5–9 s) |
| `test_relay_client_e2e` | **1 test, OK** (real relay + mock backend, local) |
| `test_download_timing` | **3 tests, OK** |
| `test_upload_resume` | **18 tests, OK** |
| `python -m py_compile relay_client.py` | **OK** |

Combined run of the four suites: **31 tests, OK**.

The two new cases pin the two halves:

- `test_control_frame_wait_is_bounded_when_the_link_stalls` (F1): on a link
  whose `drain()` never returns, the control frame still reaches the wire and
  its measured wait stays within `drain_timeout * 4`. It waits for the drain to
  actually time out before asserting, so "the stall really happened" is part
  of the test, not an assumption.
- `test_stalled_drain_closes_the_session_after_the_limit` (F2): 3 consecutive
  timeouts close the scheduler, `drain_stalls_max` reaches the limit, and the
  reason string reaches the owner hook exactly once.

Not green first time, and recorded here because a silent re-run would be a
false claim: the first run failed twice — the writer called a hook that did not
exist (`_fire_stalled`, now added at `relay_client.py:755`) and the F1 case
asserted on `drain_timeouts` before the bounded drain had timed out. Both were
fixed before the green run above.

### Could not be run here (limits, stated rather than assumed)

- The in-field acceptance measurement. That needs the install authorization
  (rebuild → install → real phone transfer over the relay on a cellular path),
  which the relay SKILL forbids without explicit owner authorization.
- The relay/VPS leg of the RTT, and the phone side — unmeasured, as in §9.