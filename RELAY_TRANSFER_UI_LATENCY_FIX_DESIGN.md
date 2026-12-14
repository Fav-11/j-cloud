# Relay transfer UI latency — fix design (phone half)

Implements the ordered candidate fixes in
[RELAY_TRANSFER_UI_LATENCY_FINDINGS.md](RELAY_TRANSFER_UI_LATENCY_FINDINGS.md) §5
(Findings A, B, C). Recorded before implementation per AGENTS.md §2. The owner's
message of 2026-12-12 ("implement the plan in RELAY_TRANSFER_UI_LATENCY_FINDINGS.md
concerning the three observed problems") is the implementation authorization for
exactly this document's scope.

All three observations live in the **phone (Flutter) half** —
`C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app` (relative from this repo:
`../j_cloud_app/my_cloud_app`). The findings doc says so, and the mechanism
check below confirms each cited symbol in the phone source. No server-side change
is in scope for this pass: §5 items 5 (transport re-measurement) and the relay
VPS queue-depth measurement are explicitly deferred.

## 1. Mechanism check — what the findings named, and what is already true

Re-verified against the current phone working tree (uncommitted, pre-existing work):

| Finding | Cited mechanism | Current state of that code |
|---|---|---|
| A | `api_service.dart:7382` `fetchFilesResult` 15 s timeout; `FailureKind.unreachable` text | Confirmed: `fetchFilesResult` (.timeout 15 s) and the sibling laptop reads (folders, storage, system info, recents) |
| A | `relay_service.dart` `_bridgeRequest` 30 s head wait; `_pendingStreams.remove` in `finally` | Confirmed (lines 850/874) |
| A | phone mux control priority, writer p95 ≈ 1.7 s | Confirmed in laptop telemetry; not in this scope |
| B | `relay_service.dart:881-887` `_hopHeaders` contains `content-length`; response re-emit loop drops it | Confirmed — **still present**, single use site (line 859) |
| B | `api_service.dart` `total = response.contentLength ?? -1` → progress bar / truncation check disabled over relay | Confirmed (lines ~8105-8115, ~8156-8193) |
| C | `relay_e2e.dart:75-82` new cipher per envelope | **Already fixed in the working tree**: `RelayE2eCipher.forKey` holds one `GCMBlockCipher` and re-inits per message; `relay_service.dart` uses it at 390/903/1087. Covered by `test/relay_e2e_cipher_test.dart` |
| C | `relay_service.dart:938-960` / `:1055-1075` `addAll` → `Uint8List.fromList(sublist)` → `removeRange` copies | Confirmed — **still present** |
| C | three unconditional `debugPrint` per envelope | Confirmed — **still present** (hot-path lines 1075-1100, plus `_StreamCompleter` 1550/1592) |

## 2. Who calls this, and what breaks if it changes

- `_hopHeaders` (response re-emit filter): one use site, `_bridgeRequest` line 859.
  Request-side framing is handled separately in the same function (request
  `content-length` is recomputed from the actual body, `Connection: close` is
  forced) — that path is unchanged, so removing `content-length` from the response
  filter cannot let a stale request length through.
- `RelayE2e`/`RelayE2eCipher`: `relay_service.dart` state field only; tests
  `relay_e2e_cipher_test.dart` pin the wire format against the Python golden
  vectors. Unchanged by this pass.
- `_framePending`/`_muxPending`: touched only by `_pumpIncoming`, `_drainFrames`,
  `_drainMux`, and the three teardown sites (1436-1479). Callers unchanged.
- `dataRequestTimeout` (new): replaces the literal `Duration(seconds: 15)` on the
  laptop reads named in Finding A — `fetchFilesResult`, `fetchFilesPagedResult`,
  `fetchAllowedFoldersResult`, `fetchStorageResult`, `fetchSystemInfoResult`,
  `fetchRecentFilesResult`. Account/online endpoints, the 10 s notification
  connection probe, export-job calls, and upload/download streaming keep their
  existing budgets.
- No test references `_hopHeaders` or the drain buffers directly
  (`grep -rn "_hopHeaders\|_framePending\|_muxPending" test/` → no matches).

## 3. Trust domain

The relay proxy re-emits the laptop's response to the phone's **own loopback**
HttpServer; the only client is the phone itself, and the tunnel stays
end-to-end encrypted (`RelayE2eCipher`). `Content-Length` is an end-to-end framing
attribute of the laptop's response, not a transport instruction for the relay;
forwarding it keeps the hop-by-hop rule (strip `transfer-encoding`,
`connection`, `keep-alive`) intact while restoring the size the caller must see.
No authentication, entitlement or device-authorization check moves between
domains; the drain/buffer change is memory layout only.

## 4. Smallest change per finding, and the rejected alternatives

**B — forward `Content-Length` (smallest).** Remove `content-length` from
`_hopHeaders` (it stays dropped for requests, which was already a separate code
path), and in the response loop set it through the response's `contentLength`
property so the local server emits exactly one header and frames the body with
it. Consequence: the progress bar, byte counters, `onTotalBytes`, and the
truncation check (`total > 0 && received < total` → retry) all become live over
relay, and a short clean EOF now fails loudly instead of reporting success.
Rejected alternatives: (a) keep stripping and have the app ask the laptop for the
size over a second request — doubles small requests on the same congested queue;
(b) teach `downloadFileStreamed` to trust chunked EOFs — that is the correctness
hole, not a fix.

**C-1 — stop copying payloads.** Both accumulators become a `BytesBuilder` plus
a consumed window/offset, frames and envelopes are sliced with
`Uint8List.sublistView` (no copy), and unconsumed bytes are compacted once per
socket callback instead of `removeRange`-shifting the whole buffer per frame.
Rejected alternative: growable `Uint8List` with a start index only — same copy
count but more bespoke memory code; the builder + window is one byte of
difference in steady state and much smaller to review.

**C-3 — gate the per-chunk prints.** One flag `RelayService.relayTrace`; each
hot-path `debugPrint` becomes `if (kDebugMode && relayTrace) ...`. The string
interpolation (the measured cost) disappears when off; diagnostics are
unchanged when the owner flips the flag. Rejected alternative: downgrade to a
counter — loses the ability to diagnose a live transfer, which is exactly what
produced this findings doc.

**A — widen the data budget while a transfer runs.** New
`dataRequestTimeout`: 15 s idle (unchanged), 45 s while
`hasActiveLaptopTransfer` (the same transfer-scoped policy P0-2 already applied
to `healthProbeTimeout`: 3 s → 12 s). 45 s exceeds the worst measured delivery
(36.9 s) with margin for the same queue depth at a larger file. Rejected
alternative: raising the idle budget globally — a genuinely dead laptop would
take three times longer to report, which punishes the common case for the
rare one.

## 5. Does it work end to end?

1. Laptop answers `/api/v1/files/browse` with `Content-Length: 2841` and closes.
2. `relay_client.py` frames it; relay forwards; phone `_drainFrames` slices the
   payload with a view; `_drainMux` reassembles envelopes with no per-frame copy;
   `RelayE2eCipher.decrypt` returns the plaintext with one cipher re-init.
3. `_bridgeRequest` sets `request.response.contentLength = 2841`; the local
   HttpServer frames the body with that header and the phone's `HttpClient`
   sees `response.contentLength == 2841`.
4. `fetchFilesResult` applies `dataRequestTimeout` (45 s while a transfer runs),
   so a response delayed behind bulk DATA still lands; `downloadFileStreamed`
   gets `total > 0`, reports progress, and a truncated body now retries instead
   of reporting success.

## 6. What this working copy cannot do

- No device run: the phone's per-envelope cost after these changes is not
  measured here (C-1/C-3 are source-level removals of copies/prints, not
  measured speedups).
- The relay VPS queue depth (Finding A's "not established") is untouched; if the
  45 s budget is still insufficient the VPS per-frame timestamps remain the next
  measurement.
- Release AOT behaviour is unverified (all numbers in the findings are debug).

## 7. Seams under test

- **Loopback proxy through a fake relay**: a local WebSocket relay that mints a
  session, carries one JCR1 transport frame with an E2E-encrypted HTTP response
  containing `Content-Length`, and asserts the phone's own `HttpClient` sees a
  non-chunked body of exactly that length (Finding B end to end, through the
  header filter and the drain path).
- **Mux straddle integrity**: feed a DATA+HALF_CLOSE response split across
  several socket chunks in odd sizes and assert byte-exact body and correct
  header set (catches C-1 window/offset bugs).
- **`dataRequestTimeout` policy**: idle 15 s; while `beginLaptopTransfer()` is
  active 45 s; `endLaptopTransfer()` restores idle (Finding A part).

## 8. Verification plan

- `flutter analyze` on the changed files.
- `flutter test test/relay_e2e_cipher_test.dart test/relay_session_lifecycle_test.dart`
  plus the new test file(s) and `test/download_resume_test.dart` (it covers the
  streamed-download retry/completion logic the B fix re-enables).
- A debug-build per-chunk re-measurement with `relayTrace` on, on the device,
  is the follow-up that would confirm C in numbers — not runnable here.