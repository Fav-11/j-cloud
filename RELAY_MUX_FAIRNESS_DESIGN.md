# Relay mux fairness — design (approved 2026-12-11)

Status: **approved for implementation** (laptop + server scope). No wire-format
change, no relay (VPS) change, no phone change, no install.

## 1. Finding

During the 2026-12-11 11:00 relay download, the laptop log shows the same
260-byte response (the phone's status poll) taking:

| Condition | Samples | Median | Max |
|---|---|---|---|
| No bulk transfer | 6 | 17 ms | 151 ms |
| During the bulk transfer | 8 | 784 ms | 1,754 ms |

Same endpoint, same payload, same session, same network. A 46x median
inflation caused only by the presence of a bulk stream.

## 2. Mechanism (source evidence)

`relay_client.py:1118-1133` — `send_envelopes` acquires one session-wide
`send_lock` **and holds it across `await writer.drain()`**. `drain()` returns
only when the SSL/TCP write buffer falls below the transport high-water mark,
which at the observed 287 KB/s is hundreds of milliseconds.

`relay_client.py:270,1167` — `pump_local_to_phone` reads exactly 60,000 bytes
and calls `send_envelopes` once per chunk, so the lock is taken once per
60 KB. A control response queues behind the holder's drain, and its own
`drain()` is measured against a buffer the bulk stream keeps refilling.

`relay_client.py:1201,1296-1297` — the relay read loop also writes to local
sockets and drains inline, so while a chunk drains the laptop cannot read the
phone's next request.

Consequence: application-level head-of-line blocking on a single connection,
with no priority class and no bounded per-stream queue.

## 3. Design

```
reader task  -> decrypt -> per-stream ingest queue -> per-stream local writer
local socket -> pump[sid] -> encrypt -> per-stream egress queue
                                       -> ONE writer task:
                                            control queue first (<=4 KB frames)
                                            else one 16 KB bulk frame per stream (RR)
                                            drain only when buffered >= 64 KiB
```

Rules:

1. **One writer owns the relay socket.** No lock exists, so none can be held
   across `drain()`.
2. **Control class is strict-priority** (envelopes <= 4 KB: poll responses,
   request heads, ABORT), capped at 4 consecutive frames so bulk cannot
   starve. Bulk is round-robin, one frame per stream per turn.
3. **Write-buffer high-water 64 KiB, low 16 KiB.** Worst-case control wait is
   one bulk frame plus the kernel buffer, not a whole 60 KB chunk sequence.
4. **Bulk plaintext frames 16 KB** (was 60 KB). Envelope/MUX/JCR1 formats are
   unchanged; the phone parses by length, so no phone update is needed.
   Overhead rises from 0.08% to 0.29%.
5. **HALF_CLOSE stays in the stream's own FIFO** (ordering is semantic);
   **ABORT is control-class** and purges that stream's queue.
6. **Bounded memory**: 256 KiB per stream, 1 MiB per session. A full queue
   stops the pump, which stops reading the local socket, which propagates
   TCP backpressure into uvicorn. Ingest overflow aborts only that stream.
7. **Unchanged security**: `e2e_encrypt`/`e2e_decrypt` and the
   `X-JCloud-Relay: 1` first-DATA marker injection are preserved verbatim.
   No authentication, token, entitlement or crypto change.

## 4. Rejected alternatives

| Option | Why rejected now |
|---|---|
| Dual relay session for bulk | Zero interference and 2x window, but needs backend slot accounting, a second pairing path and phone routing. Held as escalation if measured control p95 stays > 300 ms. |
| QUIC data plane | Needs UDP/443, a rewritten relay, and a mature Dart QUIC client (none exists). Deferred with a capability seam, not attempted. |
| WebRTC / TURN | Moves the entitlement enforcement point and adds NAT traversal. A project, not a patch. |
| HTTP/2 over JCR1 | Makes the relay HTTP-aware and needs an immature Dart h2 client for almost no gain over a fair scheduler. |
| Larger send window for throughput | Out of scope: the approved objective is responsiveness, not transfer speed. |

## 5. Risks

- Scheduler reorders bytes within a stream -> prevented by per-stream FIFO.
- HALF_CLOSE overtakes DATA -> prevented by enqueuing it in-stream.
- Unbounded memory -> prevented by the hard byte caps and stream abort.
- Bulk starvation under sustained control traffic -> prevented by the 4-frame
  control burst limit.
- Regression of E2E or the relay marker -> both code paths untouched; the
  existing end-to-end harness covers them.

## 6. Implementation result (2026-12-11)

Implemented exactly as scoped, with one defect found by the new tests and
fixed before green:

- **`relay_client.py`**: `MuxSendScheduler` (single writer, control fast
  lane, 16 KB bulk frames, bounded queues, sticky per-stream bulk
  classification, ABORT backlog drop), `MuxSendMetrics`, reader/ingest
  decoupling, and a 60 s per-session metrics log.
- **`server.py`**: `SlowRequestMiddleware` (logs `/api/v1` requests over
  1 s with method, path, duration, status) and a 60 s single-flight
  recent-files cache (`_scan_recent_files` + `_recent_files_cached`).
- **Defect found:** a response tail smaller than 4 KiB was classified into
  the control lane and could overtake earlier bulk DATA of the *same*
  stream. The end-to-end harness lost 157 bytes of a 4 MiB body. Fixed by
  making the classification sticky per stream; `test_small_tail_cannot_
  overtake_bulk_data` pins it.

Not done (out of scope): phone app, relay server, throughput tuning.

## 7. Verification

- `test_relay_mux_fairness.py`: deterministic fake link (64 KiB per drain,
  no real time), 50 MB bulk stream plus concurrent 260-byte control
  responses. Asserts control bytes-ahead <= one bulk frame + high-water,
  per-stream order, HALF_CLOSE ordering, bounded queueing, and that a
  legacy serialisation model fails the same bound.
- `test_relay_client_e2e.py` (real relay + mock backend, local) unchanged.
- `test_download_timing.py`, `test_upload_resume.py` for server changes.
- Real-world acceptance (after explicit install authorization): the 260-byte
  poll during a 50 MB transfer lands <= 300 ms instead of 784 ms-1.75 s.
