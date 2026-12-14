# Relay transfer UI: files starvation, missing progress, jank

Findings from the 2026-12-12 relay transfer of `cinematic_master_grain_vignette.mp4`
(56,660,008 B, relay mode, one session, completed byte-exact in 186.6 s ≈ 303 KB/s).

Three owner observations, investigated against source and against the logs captured on both
sides during that exact transfer:

1. Files tab reports "Cannot reach your laptop" while a transfer runs, and nothing is fetched.
2. The Transfers tab shows no live progress over relay (it does over LAN).
3. The app lags during a relay transfer.

Status: **investigation and report only. No code was changed.**

> Follow-up, 2026-12-12: the owner asked for implementation.
> `RELAY_TRANSFER_UI_LATENCY_FIX.md` records what was changed,
> what was verified here and what still needs the relay VPS.

---

## 0. Evidence base

| Source | What it is |
|---|---|
| `%LOCALAPPDATA%\J-Cloud\logs\j_cloud_server.log` | installed server log, 13:23–13:57 |
| `phone_logcat.txt` (32 MB, phone repo) | `adb logcat -v time`, 13:24–13:57, app pid 3629 then 16861 |
| phone repo source | `lib/services/relay_service.dart`, `lib/services/relay_e2e.dart`, `lib/services/api_service.dart`, `lib/screens/transfers_screen.dart` |

Transfer window used for every count below: **13:39:55 → 13:46:00** (download start to the
laptop's own network loss), streaming over relay stream 23.

---

## 1. Finding A — small responses arrive ~34 s late, so every data request times out

### What the logs show

| Measure | Value |
|---|---|
| Laptop streams opened in the window | **42** |
| Laptop HALF_CLOSE sent | **42** |
| Phone HALF_CLOSE received | **19** |
| Phone envelopes discarded as `unknown stream` | **46** (≈ 23 streams × DATA+HALF_CLOSE) |
| Delivery delay of those 46, from the laptop's own EOF timestamp | **min 31.1 s, median 34.3 s, max 36.9 s** |
| Of those, exceeding the app's 15 s request timeout | **46 of 46** |

The laptop did not stall. Example: stream 31 opened at `13:40:48.171` and was fully answered
(`EOF, sent 260 bytes, sending HALF_CLOSE`) at `13:40:48.180` — **9 ms**. The phone discarded
that same response at `13:41:19.371`, **31 s later**, by which time it had already aborted.

App-side consequence, straight out of the capture:

```
13:40:48.250  Fetch system info error  -> TimeoutException after 0:00:15.000000
13:40:58.930  Fetch allowed folders error -> TimeoutException after 0:00:15.000000
13:41:17.964  Fetch allowed folders error -> TimeoutException after 0:00:15.000000
13:41:33.257  Fetch system info error  -> TimeoutException after 0:00:15.000000
13:41:50.485  Fetch storage error      -> TimeoutException after 0:00:15.000000
13:41:50.485  RECENTS ERROR            -> TimeoutException after 0:00:15.000000
```

### Where the 15 s and the error text come from

- `lib/services/api_service.dart:7382` `fetchFilesResult` — `.timeout(const Duration(seconds: 15))`.
  The same 15 s budget is used by `getSystemInfo`, `getAllowedFolders`, `getStorageInfo`, recents.
- A `TimeoutException` becomes `FailureKind.unreachable`, whose laptop-scoped text is
  **"Cannot reach your laptop"** (`lib/models/api_result.dart:256-262`).

So the message is accurate about the *symptom* and wrong about the *cause*: the laptop was up and
answering in milliseconds; its answer was still in flight.

### Why it is 34 s

The laptop's own telemetry already localises most of it away from the server:

```
13:45:34 Relay session 231fd3e4 … send metrics: control=65 p95=1686 ms max=1795 ms
         bytes_ahead_max=4013 bulk=3524 max_queued=247811 drains=864 stalls=29
```

- The laptop's mux grants priority to control frames, and the *queue wait inside the writer* is
  `p95 = 1686 ms`. That accounts for at most ~1.7 s of the 34 s.
- The remaining ~32 s is downstream of the writer: bytes already handed to the socket (Windows
  send buffer) plus the relay's own forwarding buffers ahead of the small frame. `flush()`
  returning does not mean delivered, so `bytes_ahead_max` measures only what is still in the mux
  queue, not what is already in the pipe.
- The queue exists because production (~250–300 KB/s) exceeds what the phone's receive path
  consumes (Finding C: 16 KB per 60 ms ≈ 273 KB/s). Backpressure keeps the pipe full and every
  small frame waits behind it.

The relay's `_bridgeRequest` waits up to **30 s** for the response head
(`relay_service.dart:851-853`) and the app gives up at **15 s**, which is why the phone removes the
stream (`finally { _pendingStreams.remove(streamId); }`, `relay_service.dart:870`) *before* the
answer lands — the "unknown stream" line is the late answer being thrown away.

### Not established

Which buffer holds the bulk of the ~32 s: the laptop's socket send buffer, the relay process, or
the relay→phone socket. Both available logs stop at the writer's queue. Deciding this needs the
relay server's per-frame enqueue/send timestamps (VPS side, not read in this investigation).

---

## 2. Finding B — no progress over relay because the proxy strips `Content-Length`

### Mechanism (source)

`RelayService` re-emits the laptop's response to the phone's local HTTP client, and
`content-length` is treated as hop-by-hop and dropped:

```dart
// relay_service.dart:881-887
static const _hopHeaders = {
  'connection', 'transfer-encoding', 'keep-alive', 'content-length',
};

// relay_service.dart:854-858
head.headers.forEach((name, values) {
  if (_hopHeaders.contains(name.toLowerCase())) return;   // <-- Content-Length discarded
  ...
```

The local response is therefore chunked, so in `ApiService.downloadFileStreamed`:

```dart
total = response.contentLength ?? -1;        // -1 over relay, real size over LAN
...
if (onProgress != null && total > 0) {       // never true over relay
  onProgress(received / total);
}
```

and the Transfers tile renders `LinearProgressIndicator(value: task.progress)` with
`task.totalBytes > 0` gating the byte counters (`transfers_screen.dart:559` and `:572`). With
`totalBytes` at 0/unknown the bar sits empty and the counters fall back to the status line — which
is exactly the difference the owner saw between LAN and relay.

### Second consequence, and it is a correctness one

With `total` unknown, a clean EOF is trusted as completion:

```
// api_service.dart:8047-8054
if (total > 0 && received >= total) { onProgress(1.0); return file; }
if (total > 0 && received < total) { recordFailure(); continue; }   // never reached
// Total unknown (chunked): trust the clean EOF.
onProgress(1.0); return file;
```

Over relay, a response that ends cleanly *short of the real size* would be reported as a
successful download, and `Range`-based resume cannot be used, because resume needs the total and
the `content-range` arithmetic only runs on a `206`. This transfer happened to complete exactly
(56,660,008 B on the device, per MediaStore), but nothing in the phone verified that.

---

## 3. Finding C — the relay receive path occupies the UI isolate ~60 ms per 16 KB envelope

### Measured

Bracketing the two `debugPrint` calls that surround `RelayE2e.decrypt` in `_drainMux` gives the
synchronous cost per envelope (n = 3501 envelopes of stream 23):

| Measure | Value |
|---|---|
| `Received DATA` → `Decrypted` (decrypt + copies + print) | **median 60 ms, p90 62 ms, max 199 ms** |
| `Decrypted` → next `Received DATA` (idle between chunks) | median 12 ms, p90 21 ms |
| Total in-loop time | **212.6 s** across the transfer |
| Debug lines emitted by the relay path | **10,633** (~3 per envelope) |

60 ms of 72 ms cycle = the main isolate is busy ~83% of the transfer, on the thread that also runs
every widget build, every timer, and every other HTTP request. That is observation 3.

### The three costs in that 60 ms

1. **A fresh cipher per envelope.** `RelayE2e.decrypt` (`relay_e2e.dart:75-82`) constructs a new
   `GCMBlockCipher(AESEngine())` + `AEADParameters` for every 16 KB chunk, then runs pure-Dart
   AES-GCM (GHASH) over it — 1024 GF(2^128) multiplications per chunk.
2. **Payload copied through boxed `List<int>` buffers, three times.**
   `_drainFrames` (`relay_service.dart:938-960`) and `_drainMux` (`:1055-1075`) both do
   `addAll(chunk)` → `Uint8List.fromList(x.sublist(a, b))` → `removeRange(0, n)`. Every one of
   those is a full copy, and `removeRange` shifts the rest of the buffer one element at a time.
   For a 16 KB payload that is 16,384 tagged entries per copy.
3. **Three `debugPrint` per envelope**, unconditional, not behind `kDebugMode`
   (`:1081`, `:1089`, `:1551`).

### Caveat, stated plainly

This is a **debug** build (JIT). Release AOT will be materially faster, and the 60 ms must not be
presented as a release number. But even a 4× improvement leaves ~15 ms/chunk ≈ 1.1 MB/s ceiling on
the relay path, while the same device did **6.3 MB/s** on the LAN path at 13:51:33 (58,458,160 B in
9.29 s) — where none of this code runs, because LAN talks to the laptop directly.

That comparison also rules out "the phone is just slow at file I/O": the same isolate sustained
385 chunks/s on LAN. The 60 ms is specific to the relay mux + E2E decrypt path.

---

## 4. How the three findings connect

```
phone relay path costs ~60 ms per 16 KB  ──►  receive ceiling ≈ 273 KB/s
                                              │
                                    backpressure keeps the pipe full
                                              │
              small responses queue behind ~8.5 MB of bulk  ──►  34 s delivery
                                              │
                        app's 15 s data timeout fires first  ──►  "Cannot reach your laptop"
                        (Files tab, recents, folders, storage)
                                              │
                     main isolate 83% busy  ──►  lag, late timers, late probes
```

Finding A is the symptom the owner noticed; Finding C is what makes the queue deep; Finding B is
independent and purely a header-forwarding omission, but it also removes the phone's only
byte-count check on relay downloads.

Note this also explains why the P0-2 hold-offs kept firing every 45 s: the *health probe* is just
one more small request competing with the same queue.

---

## 5. Candidate fixes (1, 2, 4 and 6 implemented 2026-12-12; 3 was already true)

> Implemented in the phone working tree, uncommitted. Item 3 (`relay_e2e.dart` cipher
> hoist) was already done in that tree before this pass, so only 1, 2, 4 and 6 changed.
> Record: `RELAY_TRANSFER_UI_LATENCY_FIX.md`. Approved design:
> `RELAY_TRANSFER_UI_LATENCY_FIX_DESIGN.md`. Item 5 (transport re-measurement, relay
> VPS queue depth) is still open.

Ordered by evidence strength, smallest first:

1. **Forward `Content-Length`** (remove it from `_hopHeaders` for responses, keep stripping it for
   requests). Restores the progress bar, the byte counters, and the truncated-body check. Small,
   local, testable with a loopback proxy test.
2. **Stop copying payloads through `List<int>`.** Replace `_framePending`/`_muxPending` with a
   `BytesBuilder` + consumed-offset cursor, or read directly from a rolling `Uint8List` with a
   start index, and slice with `Uint8List.sublistView`. Removes ~4 full copies per envelope and
   the per-element `removeRange`.
3. **Hoist the cipher.** One `GCMBlockCipher` per session with `init(true/false, params)` per
   message, rather than a new cipher+engine per chunk.
4. **Gate the per-chunk `debugPrint`s** behind a single `kDebugMode && relayTrace` flag (they are
   already 10,633 lines for one 56 MB transfer).
5. **Only then** reconsider the transport: if 1–4 raise the receive ceiling well above the
   relay's delivery rate, the 34 s queue should collapse on its own. If it does not, the next
   measurement is the relay VPS's own queue depth, which needs per-frame timestamps added there.
6. Optional, and separate: raise the data-request timeout while a transfer is active (the same
   policy P0-2 applied to the health probe), so a busy link does not present as an unreachable
   laptop even if latency remains.

## 6. What was not verified

- Release (AOT) cost per envelope. All timing above is from the debug build the owner is running.
- The relay VPS's buffer depth and per-frame latency; not read in this investigation.
- Whether `Content-Length` restoration alone would let resume work end-to-end over relay; the
  `206`/`content-range` path needs a dedicated test.
- UI frame timings (`flutter run --profile` + DevTools) — the 60 ms is main-isolate work measured
  from log timestamps, not a frame-time trace.
