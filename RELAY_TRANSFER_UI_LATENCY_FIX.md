# Relay transfer UI latency — implementation record

Owner request, 2026-12-12: implement the plan in
`RELAY_TRANSFER_UI_LATENCY_FINDINGS.md` for the three observed problems.

Everything below was changed in this working copy only. Nothing was
committed, pushed, deployed, or measured against the relay VPS or a real
laptop/phone pair.

---

## 1. What was implemented

| Finding | Fix | Where |
|---|---|---|
| A — small responses arrive ~34 s late, so every data request times out | The phone no longer calls a merely-queued read "unreachable": the data-request budget widens to 45 s while a transfer is running | `lib/services/api_service.dart:730-744`, `:750-757` |
| B — no progress over relay because the proxy strips `Content-Length` | The laptop's length is carried across the loopback hop via `response.contentLength` | `lib/services/relay_service.dart:887-890`, `:906-948` |
| C — the relay receive path occupies the UI isolate ~60 ms per 16 KB | Payload buffers use one `BytesBuilder` + a consumed-offset cursor instead of `List<int>` + `removeRange`; one `GCMBlockCipher` per session; the per-envelope trace is behind `kDebugMode && RELAY_TRACE` | `lib/services/relay_service.dart:1091-1094`, `:1226-1229`, `:987-1003`, `:1330-1348`; `lib/services/relay_e2e.dart:93-146` |

### 1a. Finding A — the timeout was the wrong diagnosis

The laptop answered stream 31 in 9 ms; the phone's answer was discarded
31 s later as an "unknown stream" because the request had already timed
out. Nothing in the phone could ever see those bytes.

`dataRequestTimeout` now answers 15 s on an idle link and 45 s while a
transfer is in flight, exactly like the existing `healthProbeTimeout`
policy (P0-2) that the health probe already used:

```dart
// api_service.dart:730
static Duration get dataRequestTimeout =>
    hasActiveLaptopTransfer ? _busyDataRequestTimeout : _idleDataRequestTimeout;
```

`beginLaptopTransfer()` / `endLaptopTransfer()` already existed and were
already called by the streamed download and the upload path, so the only
change was to route the data requests through the same getter:

- `fetchFilesResult` (`:7421`), recents (`:7502`), discover/browse
  (`:7846`), `fetchStorageResult` (`:8510`), `fetchSystemInfoResult`
  (`:8612`) — all now `.timeout(dataRequestTimeout)`.

**Why this does not weaken anything.** A dead laptop still fails inside
15 s, because the wide budget is gated on bytes actually being in flight.
The wide budget never relaxes a TLS, auth or relay-secret check; it only
stops the app from reporting "Cannot reach your laptop" while the same
link is demonstrably moving 250-300 KB/s. Both callers are client-facing
(`get_current_user` trust domain); no service-facing check moved.

**Rejected:** raising the fixed timeout to 45 s for everyone. That would
make a genuinely dead laptop take 45 s to report, which is a regression
on the common case, and it would still not restore the progress bar.

**Rejected:** the "real" fix is upstream — receiving fast enough that the
queue does not exist (finding C) and the relay's own buffer. That work is
not doable here: it needs the relay VPS's per-frame timestamps (§4).

### 1b. Finding B — `Content-Length` survives the hop

dart:io refuses a hand-added `Content-Length` response header, so the
header stays in the hop-by-hop strip list, but its value now travels to
the caller through the supported setter:

```dart
// relay_service.dart:887
final headContentLength = contentLengthFromResponseHead(head.headers);
if (headContentLength != null) {
  request.response.contentLength = headContentLength;
}
```

`contentLengthFromResponseHead` (`:927`) returns the length only when the
head carries exactly one parseable, non-negative value; an absent,
malformed or duplicated `Content-Length` stays unknown, so a response the
laptop did not frame gets no invented size. `content-type`,
`accept-ranges` and everything else is still re-emitted verbatim.

The two consequences recorded in the findings are both restored:
`downloadFileStreamed`'s `total = response.contentLength ?? -1`
(`api_service.dart:8148`) is now a real number over relay, so
`onProgress` fires and the Transfers tile has `totalBytes`; and the
`total > 0 && received < total` branch (`:8216`) can now fire, so a
clean EOF short of the real size resumes instead of being reported as a
successful download. The `206` / `content-range` arithmetic was untouched
and already correct — over LAN it worked, and it needed nothing but the
length arriving to work over relay.

### 1c. Finding C — three costs removed from the main isolate

1. **Copies.** `_framePending` and `_muxPending` are `BytesBuilder` plus
   a consumed offset (`:1091-1094` and `:1226-1229`); `_framePendingBytes()`
   / `_muxPendingBytes()` (`:988`, `:1298`) hand out a `Uint8List.view` of the
   unconsumed bytes and compact the offset back to 0, so the only copy
   is one per socket chunk, not one per frame, and `removeRange` (which
   shifted the remainder one element at a time, and made the receive
   path O(n²) in the bytes in flight) is gone. Frames still straddle
   socket chunks exactly as before — straddling is a property of the
   wire, not of the buffer type.
2. **Cipher.** `RelayE2eCipher.forKey(key)` owns one
   `GCMBlockCipher(AESEngine())` and re-`init`s it per message
   (`relay_e2e.dart:98`, `:143-158`), so the hot path no longer allocates an
   engine per 16 KB chunk. Wire format is unchanged: the golden-vector
   test against the Python implementation still passes.
3. **Prints.** `_relayTrace` / `_relayTracemap` (`relay_service.dart:24`)
   are no-ops unless the build is debug AND
   `--dart-define=RELAY_TRACE=true`. Off by default.

**Rejected:** moving the receive path to a background isolate. It is the
right long-term shape (the UI isolate should not decrypt), but it moves
the E2E key across an isolate boundary and changes every call site of
`_bridgeRequest`; that is a design change, not a fix, and it needs its
own owner sign-off.

---

## 2. Verification — what actually ran here

All commands run in this environment (Flutter 3.47.2, stable):

| Command | Result |
|---|---|
| `flutter test test/relay_transfer_latency_test.dart` | **7 passed** (new suite for findings A + B + C) |
| `flutter analyze lib/services/relay_service.dart lib/services/relay_e2e.dart lib/services/api_service.dart test/relay_transfer_latency_test.dart` | **No issues found** |
| `flutter test test/relay_e2e_cipher_test.dart test/download_resume_test.dart test/liveness_evidence_test.dart test/relay_session_lifecycle_test.dart test/net_timing_probe_test.dart` | **50 passed** |
| `flutter test test/upload_resume_test.dart test/bulk_download_test.dart test/connectivity_service_test.dart test/connection_screen_state_test.dart test/transfers_history_ui_test.dart test/transfer_details_sheet_test.dart` | **56 passed** |

The new suite drives the production buffers with no socket: it is the
laptop, sealing mux envelopes with `RelayE2eCipher` and pushing JCR1
frames into `RelayService` through `@visibleForTesting` seams, in chunk
sizes deliberately chosen so a frame boundary lands inside the head
terminator and inside the body. It asserts

- the laptop's `Content-Length` arrives and `content-length` is still
  hop-by-hop (dropped from the header map, value carried separately);
- body bytes survive tight frame caps and awkward socket chunking
  byte-identically;
- a stream that HALF_CLOSEs without ever sending a head settles its head
  future as a failure rather than leaving the caller waiting;
- the data-request budget is 15 s idle and 45 s while a transfer runs.

The two failures the first run produced were both in the test harness,
not the implementation: the parsed-head map preserves the laptop's header
casing, and one test fed a body with no HTTP head at all. Both are noted
here because "the tests were wrong" must be a recorded fact, not a
silent edit.

## 3. What was NOT verified, and why

- **The 60 ms number has no after-measurement.** All figures in the
  findings come from a debug build on the owner's phone during that
  transfer. The copies removed here are the same ones measured, but no
  repeat capture exists in this environment. The claim is "these copies
  and this per-envelope cipher allocation are gone", not "the relay path
  is now 4× faster".
- **The relay VPS is untouched.** Which buffer holds the bulk of the
  ~32 s (the laptop's socket send buffer, the relay process, the
  relay→phone socket) is still unknown. That needs per-frame enqueue and
  send timestamps on the VPS; they do not exist yet, and this repo does
  not contain the relay server.
- **No end-to-end relay transfer was run.** There is no relay server,
  no laptop and no paired phone here. The timeout widening and the
  length forwarding are verified only at the unit level (buffer/parse
  behaviour and the policy getter), not against a live 56 MB transfer.
- **`RELAY_SERVER_SECRET` / migration constraints:** no schema change, so
  no migration is named and none is applied.
- No commit, push, tag, build or upload.

## 4. What this leaves open

1. Repeat the field capture: same file, same relay, and diff the
   `Received DATA` → `Decrypted` median. That number decides whether the
   45 s budget and the small-response latency can come back down.
2. The relay VPS per-frame timestamps (finding A's unresolved third).
3. A `flutter run --profile` frame trace, instead of log timestamps, for
   the UI-lag claim.
4. Moving the receive path off the UI isolate (§1c, rejected alternative).