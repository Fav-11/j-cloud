# Large transfers (50 MB+) drop, report "laptop offline", and reconnect in a loop — diagnosis and proposed design

**Date:** 2026-12-12 (rev. 3 — relay VPS audit log obtained and cross-checked; root cause confirmed)
**Status:** investigation complete, **nothing implemented**. Awaiting owner approval (AGENTS.md §2).
**Authorization:** read-only. Inspected the Flutter app, this laptop/server repository, the frozen
2026-12-11 captures in this working copy, the Android manifest, and (with the owner's explicit
permission) the installed laptop log at `%LOCALAPPDATA%\J-Cloud\logs\j_cloud_server.log`. No source,
config, schema, deployment or production state was changed.

**Revision note.** Rev. 1 named the phone's 3-second health probe as the primary cause and treated
the Android-manifest gap (no foreground service) as the likely trigger of the real drops. Two new
pieces of evidence changed both:

1. The owner confirms **the screen was on and the app was in the foreground** during the drops, so
   backgrounding is **excluded** as the trigger.
2. Today's installed laptop log (2026-12-12 09:54–09:56) shows the **laptop itself closing the relay
   session** after three 2-second drain timeouts — the F2 guard from
   `RELAY_CONTROL_STARVATION_RESIDUAL_FINDINGS.md` §11. That guard *is* deployed (my rev. 1
   "F7 — not installed" claim was wrong; it was based only on the 2026-12-11 14:38–15:52 capture,
   which predates the build installed at 17:50).

The phone's false-offline logic is still real and still needs fixing, but it is the **amplifier**,
not the cause. The cause is a self-reinforcing abort loop on the laptop.

---

## 1. Executive summary

The laptop aborts a healthy relay session every few seconds during a large transfer, the phone
correctly sees its tunnel vanish, and the UI then reports the laptop as offline. Transfers restart
from the last byte, deliver ~128 KB, and are aborted again. For a 54 MB file that is **0.24 % per
session**.

Measured today (2026-12-12), same 54.0 MB file
(`c:\users\fav-11\videos\cinematic_master_grain_vignette.mp4`):

| Time | Event |
|---|---|
| 09:55:07.589 | phone opens stream 17 → download begins |
| 09:55:09.682 | `drain stalled >2.0s (buffered=65904, consecutive=1)` |
| 09:55:11.708 | `drain stalled >2.0s (buffered=66431, consecutive=2)` |
| 09:55:13.725 | `drain stalled >2.0s (buffered=82907, consecutive=3)` |
| 09:55:13.726 | **`Relay send scheduler stalled: 3 consecutive drain timeouts of 2.0s; closing session`** |
| 09:55:15.989 | `body finished after 8396.7 ms` — the download was killed mid-body |
| 09:55:44.193 | `Download resumed at byte 131072` — **128 KB total** |
| 09:55:50.259 | second session closed the same way |
| 09:56:09.741 | third session `closed after 2.4 s (peer_eof); bridged 0 bytes` |

**Mechanism.** `drain()` is allowed 2.0 s (`_SESSION_DRAIN_TIMEOUT_MIN`, `relay_client.py:352`),
sized on the assumption that 32 KB/s is the slowest link still "alive"
(`_SESSION_MIN_ACCEPT_BPS`, `:351`). To satisfy a drain, the transport buffer must fall from the
64 KiB high-water mark to the 16 KiB low-water mark (`relay_client.py:1664-1673`) — 48 KiB
acknowledged. A freshly created relay session starts a fresh TCP connection, so it is still in slow
start with a ~10-packet initial window. It cannot move 48 KiB in 2 s. Three consecutive timeouts
(6 s) and the session is aborted.

Each abort forces the phone to build a **new** session, which resets TCP slow start, which
guarantees the next drain also times out. **The guard fires because the session is young, and the
session stays young because the guard fires.** Throughput and stability are the same defect.

**The relay VPS confirms it is a bystander (§3.2a).** Every relay session in the window ends
`reason=peer_eof` — a *peer* closed — and the relay forwarded 98 KiB/s in one session and 31.6 KiB/s
in another. Nothing in the relay's own limits was reached. What the relay does supply is the real
line rate: ≈22 KiB/s on the morning of 2026-12-12. The guard's budget is 48 KiB acked in 2.0 s, i.e.
it requires **24.5 KiB/s** — above the owner's actual throughput. That is why the guard fires.

**The secondary defect** is that the phone renders this as *"Laptop offline"* from a single
3-second health probe (`api_service.dart:2269`), even though the laptop is up and the transfer was
progressing. 156 of 267 probes timed out (58 %) in the 2026-12-11 capture. That is why the symptom
also appears on Quick Tunnel, where `relay_client.py` is not in the path at all.

---

## 2. Evidence base

| Source | What it is | Used for |
|---|---|---|
| `%LOCALAPPDATA%\J-Cloud\logs\j_cloud_server.log` (installed, 3.26 MB, 2026-11-10 → 2026-12-12 11:20) | live laptop server log | **the root cause** (§3.1) |
| relay VPS `jcloud-relay` audit log (`journalctl`, instance `i-0bbbca121c24e799c`, read via SSM with owner approval) | the relay's own byte counts and close reasons | rule the relay in or out; measure forwarded rate (§3.2) |
| `logcat_relay_post.log` (this repo, 285,690 lines) | Android logcat 2026-12-11 14:37–15:52 | phone-side verdicts, probe failure rate, frame timing |
| `laptop_log_post.log` (this repo) | installed laptop log, same window (pre-F2 build) | regression baseline |
| `my_cloud_app/lib/**` | Flutter app | every phone claim |
| `relay_client.py`, `server.py` | laptop half | every laptop claim |
| `android/app/src/main/AndroidManifest.xml` | installed manifest | permissions claim |

Labels: **[Confirmed]** read in source or counted in a capture; **[Likely]** supported, not proven;
**[Unproven]** needs a measurement this working copy cannot make (AGENTS.md §1.7).

---

## 3. Findings

### 3.1 The laptop aborts the session — **root cause** **[Confirmed]**

`relay_client.py`:

- `:351-355` — `_SESSION_MIN_ACCEPT_BPS = 32*1024`, `_SESSION_DRAIN_TIMEOUT_MIN = 2.0`,
  `_SESSION_DRAIN_STALL_LIMIT = 3`.
- `:470-481` — `drain_timeout = max(2.0, high_water / 32 KB/s)` → **2.0 s**.
- `:703-750` — `_bounded_drain()`: on timeout it increments `_drain_stalls`; at 3 it fires the
  stall hook and `raise ConnectionError`.
- `:752-772` — `_fire_stalled` → `stall_close_session` → `transport.abort()` (`:1640-1656`), an
  abort, not a close, so the peer gets RST.
- `:1664-1673` — `set_write_buffer_limits(high=65536, low=16384)`; `drain()` therefore waits for
  48 KiB of the buffer to leave.

Observed 4 aborts (2 per day):

| When | Session | Stalls before abort | Download body duration |
|---|---|---|---|
| 2026-12-11 21:07:35 | `e9d25ff6…` | 3 | 115,971 ms |
| 2026-12-11 21:36:31 | `9ee03315…` | 3 (with counter resets in between) | 132,290 ms |
| 2026-12-12 09:55:13 | `4d5cda50…` | 3 | 8,397 ms |
| 2026-12-12 09:55:50 | `f5f4872f…` | 3 | 7,600 ms |

Each abort is followed by
`Relay session ended with error: … error=0 bytes read on a total of 12 expected bytes` — the reader
dying because the abort closed the socket underneath it.

Note the counter in the 21:36 sequence: `consecutive=1` appears four times between `2` and `3`
(buffered 65,904 → 82,380 → 98,856). Drains **were** succeeding; the link was moving data. The
guard still ended the session.

`buffered` pins at `65904` (= 65,536 + 368) across all four aborts, on both days. That is the
signature of a transport buffer sitting at its high-water mark and unable to fall to low-water
inside 2 s — i.e. an ack-rate limit, not a dead path.

### 3.2 Each abort resets TCP, so the next session aborts too **[Likely — arithmetic + observation]**

- `_teardownSocket` → `_shutdown` (`relay_service.dart:1430,1455`) closes the loopback proxy, so the
  phone's retry builds a **new** backend session, token, TLS connection and proxy port (observed:
  `37657 → 34049 → 41793` in one session lifetime).
- A fresh TCP connection starts in slow start. 128 KB per session is what a ~10-packet initial
  window yields over a few RTTs.
- Therefore the drain target (48 KiB in ≤ 2 s) is unreachable at the start of every session, and
  reachable only if the session survives long enough to grow its window.

### 3.2a The relay is not the cause, and it tells us the real line rate **[Confirmed]**

Relay audit lines (UTC; the laptop is UTC+1) for every session in the window:

| Session | Relay duration | laptop→phone bytes | Effective rate | Close reason |
|---|---|---|---|---|
| `e9d25ff6…` (12-11) | 633.3 s | 20,490,634 | **31.6 KiB/s** | `peer_eof` |
| `9ee03315…` (12-11) | 316.9 s | 31,819,514 | **98.0 KiB/s** | `peer_eof` |
| `4d5cda50…` (12-12) | 105.9 s | 142,881 | 1.35 KiB/s avg; **≈17–22 KiB/s** during the 8 s download | `peer_eof` |
| `f5f4872f…` (12-12) | 18.2 s | 564 | — (dead on arrival) | `peer_eof` |
| `8ebe0f3e…` (12-12) | 0.0 s | 0 | — | `peer_eof` |

Three conclusions:

1. **The relay never killed a session.** Every end is `reason=peer_eof` — one of the *peers* closed. The
   relay's own limits (28,800 s / 900 s idle) were never reached.
2. **The relay is not the throughput ceiling.** It forwarded 98 KiB/s in one session and 31.6 KiB/s in
   another. The 1.35 KiB/s session is slow because the *phone leg* was slow that morning.
3. **The user's real link rate sits exactly on the guard's threshold.** The guard needs 48 KiB acked
   in 2.0 s = **24.5 KiB/s**. Observed: ≈22 KiB/s today, 31.6 KiB/s and 98 KiB/s on 12-11. So on this
   connection the guard is not a safety net at all — it is a coin-flip that fails whenever the mobile
   link dips below ~25 KiB/s, which is most of the time.

That is the whole defect in one sentence: **a 2-second drain budget derived from an assumed 32 KB/s
floor is below the owner's real mobile throughput, so the guard aborts a session that is working.**

### 3.3 The phone calls it "offline" while data is flowing **[Confirmed]**

- `connectivity_service.dart:87` verify interval 45 s; `:468 → 472 → 489 → 501`.
- `api_service.dart:1452 quickReachabilityProbe` → `:2242 _checkHealth` → **3 s timeout at `:2269`**.
- One failure escalates to a full `resolveActiveUrl()`; `:1956`/`:2006` set
  `_connectionMode = 'offline'`.
- `connection_snackbar.dart:165,218` renders **"Laptop offline"**;
  `home_tab.dart:171`, `allowed_folder_browser.dart:61`, `settings_tab.dart:199` short-circuit every
  request while offline — the owner's "files are no longer fetched until reconnection".
- No transfer awareness exists anywhere in `ConnectivityService` (grepped `activeTransfer`,
  `isTransferring`, `suspendVerify`, `deferResolution`: no matches).
- Measured 2026-12-11: **267 probes, 156 timeouts (58 %)**; relay **stream 13 downloaded for 34
  minutes through the windows where the app declared the laptop offline** at 14:38:29, 14:39:48,
  14:40:06, 14:40:27, 14:41:02.

This is the amplifier: it converts each real 6-second abort into a 10–45 s outage plus a wrong
diagnosis on screen.

### 3.4 The stale LAN probe burns 3 s of every tick **[Confirmed]**

`api_service.dart:1466 probeSavedLanAddress()` → `:1489 _checkHealth(_localAddress!)`, same 3 s cap,
runs before the live transport is probed (`connectivity_service.dart:489`). The 2026-12-11 capture
shows `https://172.26.72.210:8443/api/v1/health` attempted 155 times, always failing.

### 3.5 Backgrounding is **excluded** **[Confirmed by owner]**

The owner confirms the screen was on with the app in the foreground. The unauthorised
`errno 103` abort at 2026-12-11 14:37:06 is therefore not process suspension — most likely a
carrier/CGNAT rebind or a VPS-side reset, since the laptop had bridged only 11.7 KB of that
session. This is now a **secondary** question; the abort loop in §3.1 reproduces it deterministically.

There is still **no** `FOREGROUND_SERVICE` / `WAKE_LOCK` in the manifest and no wakelock package in
`pubspec.yaml`. That is no longer the cause, but it remains a real robustness gap for screen-off and
cross-app use, and is listed as P2 rather than P0.

### 3.6 Quick Tunnel is **not** explained by §3.1 **[Open]**

`relay_client.py` is not in the Quick Tunnel path; cloudflared is. Today's log contains no tunnel
activity, so the Quick Tunnel drops have **no capture here**. The only mechanism shared with the
relay path is §3.3 (the phone's 3 s probe and its offline verdict), which is enough to produce the
identical *visible* symptom. Whether the Quick Tunnel *transport* also drops is unresolved and
requires a capture with Quick Tunnel selected — see §8.

---

## 4. Explanations checked and rejected

| Hypothesis | Verdict | Evidence |
|---|---|---|
| Relay frame-pump read cancellation | already fixed and deployed | close reasons are now `peer_eof`; clean framing for 34 min on one stream |
| Laptop egress head-of-line blocking | fixed; measuring clean | `control p95 = 1–4 ms`, `bytes_ahead_max = 1098–4013` |
| Laptop event loop starved by file I/O | contradicted | `download_file` is `def` (threadpool, `server.py:10389`); `SlowRequestMiddleware` logged *fewer* slow requests in the bad window |
| Relay server TTL / idle timeout | excluded | 28,800 s / 900 s limits |
| E2E decrypt failure | excluded | zero `E2E decrypt FAILED` lines |
| Android backgrounding | **excluded** by owner | screen on, app foreground |
| Relay server aborts the socket | not supported | the laptop logs its **own** `closing session`, then a local reader error |
| Phone health probe alone | amplifier, not cause | stream 13 kept transferring through the "offline" windows |

---

## 5. Causal chain

```
50 MB download starts
  │
  ├─ laptop: buffer reaches 64 KiB ─► drain() must fall to 16 KiB (48 KiB acked)
  │        fresh TCP session is in slow start ─► not acked within 2.0 s
  │        3 consecutive timeouts (6 s) ─► scheduler aborts the session (RST)
  │                                              │
  │        phone: tunnel gone ─► _teardownSocket ─► _shutdown (delete session, close proxy)
  │                                              │
  │        probe on dead proxy ─► 3 s timeout ─► resolve ─► "Laptop offline"
  │                                              │
  │        retry: new session, new port, resume at byte N (N ≈ 128 KB)
  │                                              │
  └────────────── fresh TCP ─► slow start ─► next drain times out ────┘
                                    (repeat; 54 MB needs ~433 sessions)
```

---

## 6. Recommended design

Ordered by evidence strength and harm removed. **Each step is independently shippable.**### P0-1 — Stop aborting a session on a drain timeout (laptop) — **IMPLEMENTED 2026-12-12**

The direct fix; no wire change, no phone change, no relay change. See §12 for what shipped.

- `drain_timeout` stays bounded (F1 needs it), but its expiry is **non-fatal**: counted
  (`metrics.drain_timeouts`, `metrics.drain_stalls_max`), logged, and the writer carries on.
- The scheduler **never closes the session**. The planned "close after 60 s of zero progress" was
  dropped during implementation because no cheap progress signal could separate "slow" from
  "dead": `_written` advances on a dead link too (the writer keeps filling the transport buffer),
  and buffer-size trends oscillate on a slow link as much as on a dead one. A heuristic that is
  wrong in the "slow" direction is exactly the bug being fixed, so the guard is removed instead of
  re-tuned. A link that is genuinely gone is detected by TCP keep-alive on the read side
  (`_enable_tcp_keepalive`, 30 s idle / 10 s interval / 3 probes) and by the phone's own recovery
  path.
- Every memory bound is unchanged (`_STREAM_MAX_QUEUED` 256 KiB, `_SESSION_MAX_QUEUED` 1 MiB).

**Expected effect:** sessions survive past slow start; throughput should rise and the abort loop
  disappears. This is the hypothesis P0-1 is *for*, and it must be measured, not assumed.

### P0-2 — Liveness by evidence, never "offline" during an active transfer (phone)

- Add `lastLaptopPayloadAt` (set on any successful laptop response **and** on transfer progress) and
  `consecutiveProbeFailures` to `ApiService`.
- `_verifyCheaply()`: 12 s probe timeout while a transfer is active (3 s otherwise); escalate only
  after **3 consecutive** failures **and** `now − lastLaptopPayloadAt > 30 s`; never escalate while
  progress was observed in the last 30 s; skip the stale-LAN probe (§3.4) during transfers.
- `resolveActiveUrl()` must not set `'offline'` while `lastLaptopPayloadAt` is fresh; keep the mode
  and report `reconnecting`.
- `ConnectionSnackbar` keeps its established design (red, curved, floating, manual dismiss) and gains
  a **"Reconnecting…"** state that is never rendered as "Laptop offline" during a live transfer.

### P0-3 — Make a real reconnect cheap (phone)

- `_teardownSocket` (`relay_service.dart:1430`) after establishment should attempt **one same-session
  re-auth** (the reuse policy already exists for `pairing_timeout`/`pairing_failed`, `:1019-1034`)
  before `_shutdown()`. One token mint instead of session create + 2.5–4 s ack polling, and the
  proxy port is preserved so in-flight retries keep a valid base URL.
- Single-flight transport establishment between `ConnectivityService.recheck`,
  `_fetchRemoteAddress` (`api_service.dart:1120`) and `_reestablishRelayBaseUrl` (`:7818`). The
  0-byte sessions that lasted 395 s / 813 s (`laptop_log_post.log:28769,28788`) are that race.

### P1 — Quick Tunnel: obtain a capture before changing anything

Feature-flag-free diagnosis: reproduce with Quick Tunnel selected, capture the phone logcat and the
laptop log for the same window. The phone-side fix in P0-2 will already stop the false "offline"
there; whether the tunnel transport itself drops needs evidence, not another patch.

### P2 — Foreground service (phone, Android)

No longer the cause, still correct for screen-off/lock-screen and cross-app transfers:
`FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, a `<service foregroundServiceType="dataSync">`,
progress notification via the already-present `flutter_local_notifications: 19.5.0`, and a partial
wake lock for the duration. Deferred because P0-1 explains the reported case.

### P3 — Throughput, only after P0-1 is measured

- Add `bytes_to_phone`, `bytes_from_phone`, `bps`, `max_gap_ms` to the existing 60 s metrics line
  (`relay_client.py:1655-1673`).
- Reduce phone hot-path logging: three `debugPrint`s per 16 KB frame (`relay_service.dart:1081`,
  `:1089`, `:1551`) → one aggregated line per 10 s. 3,461 frames produced ~10,400 synchronous logcat
  writes on that one stream.
- Only then evaluate the drain window (64 KiB high / 16 KiB low, twice in the path — laptop and
  relay, `relay/transport.py:210-211`). Any constant change must be justified by the deterministic
  harness, not intuition.

---

## 7. Security impact

None of the above changes an access decision.

- No change to `e2e_encrypt`/`e2e_decrypt`, the `X-JCloud-Relay: 1` marker, `MSG_AUTH`, tokens,
  entitlement, revocation, pairing identity, or the wire framing.
- P0-1 removes a **forced close**; a genuinely malformed frame still closes the session.
- P0-2 delays a *UI verdict* only; `lastLaptopPayloadAt` is derived from authenticated responses and
  never grants access.
- P0-3 reuses the existing single-use token mint; it does not extend a session TTL, and the backend
  remains the authority for entitlement.

---

## 8. Verification plan

**Runnable here** (no DB, no network, no FastAPI startup):

| Suite | Covers |
|---|---|
| `test_relay_mux_fairness.py` | P0-1: a link whose `drain()` always times out but which keeps accepting bytes must **not** close the session; a link with zero progress for the window must close exactly once |
| `test_connection_stability.py` | session lifecycle |
| `test_relay_client_e2e.py` | real relay + mock backend, wire format unchanged |
| `test_download_timing.py`, `test_upload_resume.py` | resume/usage paths |
| `flutter analyze` + `flutter test` | `connection_screen_state_test`, `continue_offline_test`, `widget_test`, plus new P0-2 cases |

**Cannot run here:** a real 54 MB phone transfer (needs a device build); the relay VPS audit log;
a Quick Tunnel capture.

**Acceptance criteria:**

1. A 54 MB relay download with the screen on completes in one session, with `stalls=` non-zero and
   **zero** `closing session` lines.
2. No `Download resumed at byte …` for the same file within a single transfer.
3. The phone never renders "Laptop offline" while transfer bytes are arriving.
4. After P0-2, probe-failure rate during a bulk transfer < 5 % (from 58 %), and the snackbar shows
   "Reconnecting…" at most once per genuine drop.

---

## 9. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Removing the abort lets a wedged socket hold the session | writer parked, memory bounded but stalled | keep the abort on **zero progress for 60 s**; keep the memory caps; keep the read-side keepalive |
| Longer probes mask a genuinely dead laptop | UI up to 30 s slow | 3-failure gate plus the 30 s evidence window |
| Same-session re-auth hits an expired session | retry loop | one attempt, then the existing full `_shutdown` |
| P0-1 alone does not restore throughput | slowness remains | P3 measurement; do not change constants before it |

---

## 10. Open questions

1. **Quick Tunnel capture.** No Quick Tunnel event exists in today's log. Needed to attribute that
   half (the P0-2 fix covers the visible symptom regardless).
2. ~~Relay VPS audit log.~~ **Obtained** (rev. 3, §3.2a). The relay never closed a session; all ends
   are `peer_eof`, and the relay forwarded up to 98 KiB/s. This closed the last open question about
   the relay path.
3. **What the user was doing at 09:56–11:20.** The log shows the relay poller degrade
   (`ReadTimeout`/`ConnectTimeout` to the backend at 10:04–10:05) and no further download attempt.
   Was that the failure the owner saw, or did they stop trying?

---

## 11. Approval requested

Nothing has been edited. Proposed order, one reviewable step each:

1. **P0-1 (laptop)** — time-based stall guard, red/green test in `test_relay_mux_fairness.py`.
   Smallest change, removes the root cause. Verifiable here.
2. **P0-2 (phone)** — evidence-based liveness + "Reconnecting…". Verifiable here.
3. **P0-3 (phone)** — same-session re-auth + single-flight. Verifiable here.
4. **P1** — Quick Tunnel capture, then a targeted fix if the transport is implicated.
5. **P2/P3** — foreground service; throughput measurement.

---

## 12. Implementation result — P0-1 (2026-12-12)

Scope: `relay_client.py` and `test_relay_mux_fairness.py` only. No wire-format change, no relay
(VPS) change, no phone change, no migration, no deployment, no install.

### What changed

- `MuxSendScheduler._bounded_drain` — a `drain()` timeout increments `drain_timeouts` /
  `drain_stalls_max`, logs one warning, and **returns**. It no longer raises `ConnectionError`.
- `_SESSION_DRAIN_STALL_LIMIT` removed. A drain timeout is backpressure; the `2.0 s` bound still
  keeps the single writer from parking, which is all F1 ever needed from it.
- `on_stalled` / `_fire_stalled` / `_bridge_session`'s `stall_close_session` removed: the scheduler
  no longer owns session teardown.
- New in `_writer_loop`: when the queue is empty but the transport is **at or above `high_water`**,
  the writer keeps draining instead of sleeping. Gated on `high_water`, never on `> 0`, because
  `StreamWriter.drain()` returns without suspending below the limit and an unconditional call would
  spin the event loop (caught during implementation; it produced 0.1–0.19 s of unyielding writer
  work in the debug harness).

### Why the planned "60 s of zero progress" threshold was dropped

Recorded because the design said it and the code does not do it. Two attempts were measured against
the harness and both failed to separate a slow link from a dead one:

1. Progress = "an envelope was written". A dead link's writer still fills the transport buffer, so
   `_written` keeps advancing until the queues cap — the dead-link case never reaches the threshold
   in the test.
2. Progress = "the buffer fell below its previous low". A 48–64 KiB oscillating buffer on a slow
   link produces no new low for long stretches — the *slow* case would be closed.

Since the false-close is the defect, the guard is removed rather than re-tuned. Detection of a
genuinely dead link stays with the read side's TCP keep-alive and the phone.

### Tests

Red first, and red for the right reason: with the old rule,
`test_slow_but_moving_link_is_not_closed_as_dead` failed with
`ConnectionError: Relay send scheduler is closed` thrown out of `send_data` — the field failure
reproduced in the harness.

| Suite | Result |
|---|---|
| `test_relay_mux_fairness` | **10 tests, OK** (includes the two new cases) |
| `test_relay_client_e2e` | **OK** (real local relay + mock backend) |
| `test_relay_session_lifecycle`, `test_relay_join_policy` | **OK** |
| `test_connection_stability`, `test_download_timing`, `test_download_resume`, `test_upload_resume` | **OK** |
| combined run above | **94 tests, OK in 21.5 s** |
| `python -m py_compile relay_client.py` | **OK** |

New coverage:

- `test_slow_but_moving_link_is_not_closed_as_dead` — a link that accepts bytes but never completes
  a drain inside the budget must stay open and must still deliver all 200 queued frames.
- `test_dead_link_does_not_close_or_park_the_session` — a link that accepts nothing produces
  repeated bounded timeouts, keeps the session open, and still lets a control frame reach the wire.

### Not run here (stated, not claimed)

- A real 54 MB phone transfer and the field throughput number. That needs the installer rebuild plus
  a device run, which is not authorised.
- The Quick Tunnel half (§3.6): unaffected by this change, still needs its own capture.

### Working-copy note

`git diff` in this checkout also shows pre-existing uncommitted work in `server.py`,
`test_s6_regression_fixes.py` and two `STAGE6_*` documents from earlier sessions. This change did not
touch those files and nothing was staged or committed.

## 13. Implementation result — P0-2, phone liveness (2026-12-12)

Companion half of P0-1. P0-1 removed the *laptop* leg's self-inflicted aborts; P0-2 removes the
*phone* leg's self-inflicted "laptop offline" verdict during a live transfer.

### The mechanism this fixes (source-confirmed, not inferred)

1. `ConnectivityService._verifyCheaply` runs every 45 s while connected and calls
   `ApiService.quickReachabilityProbe()` (`connectivity_service.dart:501`).
2. That probe was `_checkHealth(baseUrl)` with a hard-coded **3 s** timeout (the call site is now
   `api_service.dart:1543`, the probe `:2358`). During a 50 MB transfer the link is busy; a 3 s
   health request on the same socket pool/proxy routinely loses that race.
3. A failed probe escalates to a full `resolveActiveUrl()`: saved-address health, LAN sweep,
   subscription fetch, remote health — all on the same busy link.
4. Every path ends at `_connectionMode = 'offline'` (the terminal remote branch, now guarded at
   `api_service.dart:2108`),
   so `isOffline` turns true while the transfer is still moving bytes. `ConnectionSnackbar`
   shows **Laptop offline**, tabs stop fetching, and the app oscillates
   offline → reconnect → offline for the rest of the transfer. That is exactly the field
   report, in both Relay and Quick Tunnel (both modes end in the same verdict).

### Design (smallest change that removes the harm)

Two rules, one owner (`ApiService`):

- **Probe budget follows load.** `healthProbeTimeout` = 12 s while a laptop transfer is in
  flight, 3 s otherwise. `quickReachabilityProbe` passes it to `_checkHealth`.
- **A probe timeout is not a verdict.** `hasFreshLaptopEvidence` is true when the laptop sent
  anything accepted within `livenessEvidenceWindow` (30 s): a health 200/401, a download chunk,
  an upload session/probe/PUT response. While that holds, the terminal offline verdict in
  `resolveActiveUrl` and the escalation in `_verifyCheaply` are both withheld, and the new
  `reconnecting` notifier becomes true instead.

30 s is deliberately larger than the widest probe budget (12 s × the probe/retry sequence), so a
probe can never expire the evidence it is allowed to rest on. Outside the window nothing changes:
a laptop silent for 30 s that also fails its probe is still declared offline, which is the
correct answer for a laptop that was switched off.

`ConnectionSnackbar` gained a fourth banner, priority Laptop Offline → **Reconnecting** → Online
Unreachable → Pair Prompt, amber (not red), dismissible, auto-clearing when the flag clears. It can
only appear while `isOffline` is false by construction, so it never masks a real loss.

Sign-out clears the flag and the evidence (`api_service.dart` reset block), so a stale amber
capsule cannot outlive the session and hide the pair prompt.

### What this deliberately does not do

- It does not widen the *socket* timeouts of the transfer itself, and does not touch the relay
  client — that was P0-1.
- It does not suppress the offline verdict on optimistic grounds: transfer-in-flight alone widens
  the probe (12 s) but never withholds the verdict. Only received payload does.

### Verification (run here)

`test/liveness_evidence_test.dart` (new, 10 tests) — **all pass**. Written red first; the red run
failed with `Member not found: 'reconnecting'` / `setConnectionModeForTesting`, i.e. the seams did
not exist yet, then went green with the implementation.

| check | result |
|---|---|
| `test/liveness_evidence_test.dart` | **10 tests, OK** |
| `flutter test` (whole phone suite) | **452 tests, OK in 3:08** |
| `flutter analyze` on the three edited files | **No issues found** |
| `test/connectivity_service_test.dart`, `test/continue_offline_test.dart` re-run after the sign-out reset | **20 tests, OK** |

Covered: fresh vs stale evidence, no-evidence default, `noteLaptopPayload` clearing the flag,
3 s vs 12 s probe budget, balanced (never negative) transfer counting, and the banner showing
Reconnecting when connected, Laptop offline when genuinely offline, and disappearing when cleared.

### Not run (stated, not claimed)

- A real 50 MB phone transfer against a rebuilt laptop build. Needs the installer rebuild and a
  device run.
- Whether the visible oscillation disappears end-to-end: P0-1 must be in the installed build for
  that, since a laptop that aborts the session still forces a genuine reconnect.

### Working-copy note

Phone-repo changes are `lib/services/api_service.dart`, `lib/services/connectivity_service.dart`,
`lib/widgets/connection_snackbar.dart`, plus the new `test/liveness_evidence_test.dart`. Nothing
staged or committed.
