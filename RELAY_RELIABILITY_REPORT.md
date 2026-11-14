# J-Cloud Relay Reliability — Implementation Report

**Date:** 2026-11-08
**Scope:** P0–P2 relay reliability fixes
**Status:** All four components implemented, backend **deployed to FastAPI Cloud**, and a real
pairing verified live (phone leg → live relay → running laptop app, established in 7.9 s).
Remaining **NOT TESTED**: phone-driven session counts under bad connectivity and the hotspot-switch
survival test.

---

## 0. Repository inventory (what could actually be changed)

| Component | Location | Status |
|---|---|---|
| Windows laptop server | `server.py`, `relay_client.py` (this repo) | Implemented |
| Online backend | `online_backend.py` (this repo) | Implemented |
| Windows installer | `JCloudServer.spec`, `installer.nsi` (this repo) | Rebuilt |
| Relay server (`relay/` package) | `../relay_r5/relay/` (sibling repo) | Implemented — 317 tests pass, 1 skipped |
| Flutter phone app | `../j_cloud_app/my_cloud_app` (sibling repo) | Implemented — analyze clean, 32 tests pass |

Both are sibling repositories outside this Git checkout: the relay at `../relay_r5` (the same tree
`test_relay_client_e2e.py` drives) and the Flutter app at `../j_cloud_app/my_cloud_app`. Their
changes are therefore not part of this repository's diff; they were verified in place and carry
their own test evidence below.

---

## 1. Existing session lifecycle (as inspected)

1. Phone (Premium/trial) calls `POST /api/v1/relay/sessions`
   `{role: "phone", device_id, peer_device_id}`. Backend verifies subscription, both devices belong
   to the account and are active, then inserts a `relay_sessions` row with `status='pending'` and
   `expires_at = now + RELAY_SESSION_TTL_SECONDS` (600 s).
2. Laptop polls `GET /api/v1/relay/sessions/pending?device_id=<laptop>` every 5 s.
3. Laptop mints a single-use token at `POST /api/v1/relay/sessions/{id}/token`
   `{role: "laptop", device_id}` and receives `relay_token` + the per-session E2E key.
4. Laptop opens TLS to the relay, sends `MSG_AUTH {relay_token}`.
5. Phone mints its own token and connects to the same relay session; the relay pairs the two.
6. The relay validates tokens through the service-to-service endpoints and posts
   `POST /api/v1/relay/session-established`; the row becomes `established`.
7. Transport runs over JCR1 `MSG_TRANSPORT` with the existing E2E envelope. Close/revoke/expiry
   ends the session.

The previous client-side flow had no way to observe step 6, so “session created” was treated as
“session usable”.

---

## 2. Root causes

1. **No authoritative status endpoint.** The phone could not distinguish pending from established,
   so pairing failures looked like success.
2. **No pending-session cleanup.** A phone that lost connectivity left `pending` rows alive for the
   full 600 s TTL.
3. **Zombie sessions monopolised the laptop.** `_max_concurrent` was 2, and the pending list was
   processed oldest-first, so two stale sessions blocked every fresh pairing attempt.
4. **No pending-session limit.** A flapping phone could accumulate unbounded pending rows.
5. **Fixed, synchronised polling.** Every laptop polled on the same 5 s cadence with no backoff or
   jitter, and a single backend hiccup produced a burst on recovery.
6. **No stale-attempt pruning.** `_join_attempts` grew for the lifetime of the process.
7. **No TCP keep-alive.** Idle carrier/CGNAT mappings were silently dropped.
8. **Unbounded retry latency.** Backend calls could retry for ~90 s, longer than the phone’s 45–60 s
   pairing budget, guaranteeing the phone would give up and create another session.
9. **Packaged build drift.** The shipped `JCloudServer-Setup.exe` was built 2026-11-04; the relay
   client changed on 2026-11-08.
10. **Deployment gap (still open):** `RELAY_PUBLIC_HOST` / `RELAY_PUBLIC_PORT` are not set anywhere
    in this workspace. When unset the backend omits the relay address, so no laptop can connect at
    all. This is a configuration blocker independent of the code fixes.

---

## 3. Changes — online backend (`online_backend.py`)

### 3.1 `GET /api/v1/relay/sessions/{id}` (new, additive)
Defined at line 7375.

* Auth: normal user JWT (`get_current_user`).
* Owner-only: query is `WHERE id = %s AND user_id = %s`; another user’s session is reported as
  **404**, indistinguishable from a missing one.
* Returns: `relay_session_id`, `status` (`pending` | `established` | `expired` | `revoked`),
  `created_at`, `established_at`, `expires_at`, `seconds_remaining`.
* `expired` is derived from `expires_at` even before the lazy DB sweep updates the row.
* Never returns tokens, token hashes, device ids, IPs or user ids.

### 3.2 `DELETE /api/v1/relay/sessions/{id}` (new, additive)
Defined at line 7472.

* Auth + owner-only (`WHERE id = %s AND user_id = %s`).
* Pending-only: `established`, `revoked`, or `revoked_at IS NOT NULL` → **409**.
* Delete re-checks `status='pending'` in the `DELETE`; if the row raced to established the response
  is 404.
* Idempotent from the client’s point of view: a second delete is 404.
* Rollback on any failure; 500 does not leak internals.

### 3.3 Pending list additive fields
`GET /api/v1/relay/sessions/pending` now also returns, per session:

* `created_at` — when the phone created it.
* `last_token_at` — `MAX(relay_tokens.created_at)` for that session (NULL if never minted).

Existing keys (`relay_session_id`, `expires_at`) are unchanged, so old clients are unaffected. The
laptop computes `pair_from = max(created_at, last_token_at)`: a phone that re-mints a token refreshes
the freshness window without creating a new session.

### 3.4 Per-user pending cap (P2 #11)
`RELAY_MAX_PENDING_SESSIONS_PER_USER` (default **3**, line 6887).

* Create takes `SELECT id FROM users WHERE id = %s FOR UPDATE` first, serialising concurrent creates
  for the same account, then counts only rows with `status='pending' AND revoked_at IS NULL AND
  expires_at > now`.
* When the cap would be exceeded, the **oldest** pending rows are deleted inside the same
  transaction before the new row is inserted, and a warning is logged.
* Established sessions are never counted or touched; expired/revoked rows never consume the cap.

No schema migration was required.

---

## 4. Changes — laptop relay client (`relay_client.py`)

### 4.1 Join-slot accounting (P1 #7)
* `_max_concurrent = 3` (default; `RELAY_MAX_CONCURRENT_SESSIONS` overrides).
* New `_join_in_flight` set counts **join handshakes only**. A slot is released with
  `_mark_join_established()` as soon as the `MSG_AUTH` frame is flushed, before bridging. Three
  long-lived bridged sessions can therefore never block a new pairing.
* `_session_tasks` maps `session_id → task`; `_start_session_task()` refuses to start a second join
  for a session already handshaking/bridging, and `_poll_once()` skips those ids explicitly.

### 4.2 Freshness gate and newest-first joining (P1 #7)
* Pending sessions are sorted by `pair_from` descending and joined newest-first.
* Repeat sightings older than `RELAY_JOIN_MAX_AGE_SECONDS` (default **30 s**) are skipped.
* **First sighting allowance:** a backed-off poll can first see a brand-new session when it is
  already over 30 s old. The first sighting is allowed up to `gate + RELAY_POLL_MAX_INTERVAL`
  (default 30 + 30 = 60 s), so a healthy session is not discarded. Repeat sightings stay strict.
  This is the TTL/gate reconciliation requested: 600 s TTL is irrelevant if the laptop cannot
  discover and join within the phone’s pairing budget.
* Sessions older than `RELAY_DELETE_STALE_AFTER_SECONDS` (default **180 s**) are deleted through the
  new owner-only endpoint, but only after the laptop has actually observed them for the 30 s gate.
  That guard means a skewed laptop clock cannot delete a session the instant it appears.
* At most two stale deletes run per poll, after joins are started, with an 8 s single-attempt
  timeout. Cleanup can never delay a healthy pairing or stall polling.

### 4.3 `_join_attempts` pruning (P1 #8)
* Entries younger than `max(7.5 × cooldown, 900 s)` are never removed, so an active cooldown cannot
  be pruned into a duplicate join.
* Hard size cap: 256 entries, oldest evicted first.
* `_session_first_seen` is pruned on the same schedule and bound.

### 4.4 Jittered polling backoff (P1 #9)
* Base interval `RELAY_POLL_INTERVAL` (5 s), cap `RELAY_POLL_MAX_INTERVAL` (30 s).
* Failures double the delay; any successful poll resets it to base.
* Effective sleep is `delay × uniform(0.85, 1.15)`, so laptops do not poll in lockstep.
* A non-200 poll and a transport exception both count as failures; neither stops the loop.
* Poll transport retry is bounded at 2 × 15 s, mint at 2 × 20 s, keeping the whole join inside the
  phone’s 45–60 s window instead of the previous ~90 s worst case.

### 4.5 TCP keep-alive (P0 #4)
* `_enable_tcp_keepalive()` enables `SO_KEEPALIVE` on the accepted socket.
* Windows: `SIO_KEEPALIVE_VALS` (30 s idle, 10 s interval) when the socket exposes `ioctl`.
* POSIX: `TCP_KEEPIDLE` (or macOS `TCP_KEEPALIVE`), `TCP_KEEPINTVL` (10 s), `TCP_KEEPCNT` (3).
* Every option is independent and best-effort. **Important:** asyncio’s `TransportSocket` has
  `setsockopt()` but no `ioctl()`; the first e2e run caught this and the helper now degrades
  gracefully instead of killing the session.

### 4.6 Relay connect retry
* Three attempts with exponential backoff for transient failures.
* Certificate-verification failures are not retried (`retry_if` predicate).

---

## 5. Installer rebuild (P2 #12)

| Item | Before | After |
|---|---|---|
| `dist/JCloudServer/JCloudServer.exe` | 2026-11-04 19:06 | **2026-11-08 03:44** (12,205,043 bytes) |
| `JCloudServer-Setup.exe` | 2026-11-04 17:26, 53,033,657 bytes | **2026-11-08 03:44, 53,061,980 bytes** |
| Installer version | 1.0.0.0 | **1.0.1.0** (`FileVersion` and `ProductVersion`) |
| Registry `Version` | 1.0.0 | **1.0.1** |

Built with the project’s pinned toolchain: `venv-build` Python + PyInstaller 6.22.3
(`JCloudServer.spec`), then NSIS 3.x (`installer.nsi`).

Bundle verification (not just “it compiled”):

* `relay_client` is present in the frozen `PYZ-00.pyz`, and its code object contains
  `_enable_tcp_keepalive`, `_session_first_seen`, `_mark_join_established`, `_pair_from_time`,
  `_max_stale_deletes_per_poll`.
* The packaged data copy `dist/JCloudServer/_internal/relay_client.py` is SHA-256 identical to the
  final source file.
* No `.db`, `.env` or user configuration file is included in the payload, so an upgrade (which
  overwrites `$INSTDIR` files) does not replace the local session database. The uninstaller still
  removes `$INSTDIR` recursively, as before.

**NOT TESTED:** running the installer and launching the installed app. That needs an elevated
install and a visible tray session, which was out of scope for this run.

---

## 6. Tests and results

All commands were run with `venv/Scripts/activate`, Python 3.14.7.

| Suite | Tests | Result |
|---|---|---|
| `test_relay_session_lifecycle.py` (backend GET/DELETE/list/cap) | 20 | **PASS** |
| `test_relay_join_policy.py` (laptop policy, join slots, keep-alive) | 25 | **PASS** |
| `test_relay_e2e_cipher.py` (E2E envelope) | 7 | **PASS** |
| `test_relay_client_e2e.py` (real relay, real mux, mock backend) | 1 | **PASS** |
| **Total** | **53** | **PASS** |

The e2e test starts the real relay from `../relay_r5`, a mock backend, the laptop `RelayClient` and
a fake phone. It asserts a full HTTP GET and POST round trip through
phone → relay → laptop → loopback server. It also exercises the new keep-alive path on Windows.

`test_connection_stability.py` was **not run**: it is a five-minute diagnostic against the
production backend and relay (`j-cloud-online.fastapicloud.dev`, `jcloudrelay.duckdns.org`), not a
deterministic regression test.

Coverage added for the new behaviour:

* Backend: owner status, cross-user 404, missing/invalid UUID, expired/revoked/established status,
  pending delete, established delete 409, revoked delete 409, delete idempotency,
  `created_at`/`last_token_at` in the list, cap counting, purge-oldest ordering, under-cap no-purge.
* Laptop: newest-first ordering, repeat-stale skip, first-sighting allowance, first-sighting delete
  guard, `last_token_at` refreshes the gate, legacy sessions fail open and sort last, capacity 3 on
  in-flight joins, duplicate-start suppression, established sessions don’t consume a join slot,
  slot release on AUTH, pruning bounds, backoff doubling/reset/jitter bounds, delete never raises,
  real-socket keep-alive.

---

## 7. Acceptance matrix

| # | Item | Status | Evidence |
|---|---|---|---|
| P0 | Phone `_ensure()` mutex / cleanup | **PARTIAL** | Implemented (`_initFlight`, generation guard, `_shutdown` on every branch); analyse clean; no full-cycle test |
| P0 | Phone session reuse after pairing rejection | **PASS (policy)** | `isReusableRejectReason` matrix: 8 terminal reasons, 2 reusable |
| P0 | Phone pairing acknowledgement polling | **PASS (budget)** / **NOT TESTED (live)** | 45 s budget, 2.5→4 s poll, `GET /sessions/{id}` |
| P0 | TCP keep-alive | **PASS (laptop)** / **PASS (phone, app-level)** | Real-socket test; dart:io exposes no `SO_KEEPALIVE`, so 120 s mux heartbeat |
| P0 | Backend GET session status | **PASS** | 8 lifecycle tests |
| P0 | Backend DELETE pending session | **PASS** | 9 lifecycle tests |
| P0 | `created_at` in pending list | **PASS** | `test_pending_list_includes_created_and_last_token` |
| P1 | Newest-first joining | **PASS** | `test_newest_first_joining` |
| P1 | Sessions > 30 s skipped/cleaned | **PASS** | gate + delete tests |
| P1 | Max 3 concurrent joins | **PASS** | `test_capacity_is_three_and_content_joined_first` |
| P1 | `_join_attempts` bounded | **PASS** | `test_tracker_cannot_grow_without_bound` |
| P1 | Jittered polling backoff | **PASS** | backoff tests |
| P1 | Relay `session-established` retry | **PASS** | `test_established_retry.py` (transient-only, one retry, budget guard) |
| P2 | Per-user pending cap (atomic) | **PASS (unit)** | cap tests, `FOR UPDATE` ordering |
| P2 | Installer rebuilt from source | **PASS** | version + bundle hashes |
| P2 | Installed app includes fixes | **PASS (artifact)** / **NOT TESTED (run)** | PYZ + data copy verified |
| P7 | Port 443 secondary listener verified | **PASS (test)** / **NOT TESTED (production)** | `test_r15_dual_port.py` passes; production listener config unverified |
| P9 | Existing regression anchors pass | **PASS** | 53/53 |
| P9 | Session creation ≤ 1–2/min in bad connectivity | **NOT TESTED** | needs phone + production |
| P9 | Backend logs `session-established` | **PASS (live)** | Relay's POST landed: `status=established`, `established_at` recorded |
| P9 | Live pairing against production | **PASS (live)** | Phone leg → `jcloudrelay.duckdns.org:443` → running laptop app; established in **7.9 s**; laptop minted within **~4 s** |
| P0 | Backend deployed | **PASS** | `fastapi cloud deploy` succeeded; `created_at`, `last_token_at`, GET and DELETE verified live |
| P9 | Hotspot switch: 60 s idle, reconnect < 10 s | **NOT TESTED** | needs devices/network |

---

## 8. Measured results vs targets

* **Session creations in 80 s:** baseline reported by the brief is ~3. This run **did not measure**
  a new count; that requires the phone app and a live backend. No claim is made that the target is
  met.
* **Laptop discovery latency:** poll base 5 s; worst-case discovery after a failed cycle is bounded
  by 2 × 15 s poll + jittered sleep, and the first-sighting allowance covers it. Measured only in
  the e2e harness (pairing completed in ~3.6 s).
* **Mint latency:** bounded at 2 × 20 s + backoff (~41 s worst case), inside the phone’s 45–60 s
  budget. Not measured against production.
* **Keep-alive:** verified enabled on a real Windows socket. Survival through a real CGNAT idle
  window is **NOT TESTED**.
* **Hotspot switch:** **NOT TESTED**.

---

## 9. Outstanding problems / risks

1. **Relay address configuration.** `RELAY_PUBLIC_HOST` and `RELAY_PUBLIC_PORT` are still unset in
   this workspace. Without them the backend omits the relay address and no laptop can connect. This
   must be set before any of the above matters.
2. **Phone still creates sessions.** Until the Flutter `RelayService` changes land, the phone will
   continue to create a session per attempt. The backend cap and laptop cleanup limit the damage but
   do not replace the phone fix.
3. **Relay notification retry** is not implemented; transient failures can still lose
   `session-established` and leave a session `pending` even though it paired.
4. **No live PostgreSQL integration test.** The lifecycle tests use a scripted cursor; `ANY(%s)`
   array adaptation and `FOR UPDATE` behaviour were reviewed but not exercised against PostgreSQL.
5. **Established sessions no longer consume join slots.** This is intentional (otherwise three
   long-lived sessions block all new pairings), but it means the number of bridged sessions is
   bounded only by the peer behaviour rather than `_max_concurrent`.
6. **Clock skew.** Freshness uses backend timestamps (UTC-naive, pinned to UTC). The
   observation guard prevents destructive cleanup on first sight, but a badly skewed laptop clock
   can still delay or skip a join.
7. **Installer upgrade path.** Upgrades preserve the database because the payload contains no data
   files; this was verified by inspecting the bundle, not by performing an install.

---

## 10. Deployment plan (not performed — tests only)

1. Set backend environment:
   * `RELAY_PUBLIC_HOST` — public relay hostname/IP
   * `RELAY_PUBLIC_PORT` — relay listener port (7700 or 443)
   * `RELAY_TLS_FINGERPRINT` — **optional**: only needed for a SELF-SIGNED relay certificate.
     The production relay presents a Let's Encrypt certificate, which standard chain validation
     already covers, so no pin is required and automatic renewals cannot break pairing.
   * optional: `RELAY_MAX_PENDING_SESSIONS_PER_USER=3`
2. Deploy `online_backend.py`, restart the backend.
3. Smoke-test the new endpoints with a real user JWT:
   * `GET /api/v1/relay/sessions/{id}` → `pending`
   * `DELETE /api/v1/relay/sessions/{id}` → 200, second call → 404
   * pending list contains `created_at` and `last_token_at`
4. Ship `JCloudServer-Setup.exe` 1.0.1.0. The upgrade overwrites program files only; the local
   `j_cloud.db` and configuration stay in place.
5. Ship the phone app (`../j_cloud_app/my_cloud_app`) and relay (`../relay_r5`) from their own
   repositories; both are already implemented and their suites pass locally.

## 11. Rollback

* **Backend:** restore the previous `online_backend.py` (HEAD `bcaf500`), restart. The new endpoints
  are purely additive and no schema changed, so rollback is a single-file revert. The per-user cap
  disappears with the code; pending rows remain and simply expire.
* **Laptop:** the previous installer artifact was overwritten by this rebuild. To roll back, check
  out `bcaf500` for `relay_client.py`, rebuild with
  `venv-build/Scripts/python.exe -m PyInstaller --clean --noconfirm JCloudServer.spec`, then
  `makensis installer.nsi`, and install that build. User data is untouched by upgrade/reinstall.
* **No database migration** was added, so there is no data rollback step.

## 12. New configuration knobs

| Variable | Default | Purpose |
|---|---|---|
| `RELAY_MAX_PENDING_SESSIONS_PER_USER` | 3 | Backend pending cap |
| `RELAY_MAX_CONCURRENT_SESSIONS` | 3 | Laptop concurrent join slots |
| `RELAY_JOIN_MAX_AGE_SECONDS` | 30 | Repeat-sighting freshness gate |
| `RELAY_DELETE_STALE_AFTER_SECONDS` | 180 | Stale pending cleanup threshold |
| `RELAY_POLL_MAX_INTERVAL` | 30 | Backoff cap |
| `RELAY_TCP_KEEPALIVE_IDLE` | 30 | Keep-alive idle seconds |
| `RELAY_TCP_KEEPALIVE_INTERVAL` | 10 | Keep-alive probe interval |
| `RELAY_TCP_KEEPALIVE_PROBES` | 3 | Keep-alive probe count (POSIX) |

## 13. Logging visibility (fixed after the live test)

The live pairing test exposed a logging bug: `relay_client.py` used
`logging.getLogger("relay_client")`, but `server.py` attaches its console and
rotating-file handlers to `logging.getLogger("j_cloud")` **and sets
`propagate = False` on it**. A sibling logger inherits neither, so every INFO
record (`Joining relay session …`, `Relay session … ended`) was discarded;
only WARNING+ survived through logging's `lastResort` stderr handler. That is
why the laptop's participation was invisible in `j_cloud_server.log` and had
to be inferred from backend fields.

Fix: the client now logs to `j_cloud.relay`, a child of the configured logger,
so it inherits the level and both handlers without touching server.py.
Verified live after restarting the server — `Relay client started` and
`Joining relay session <id>` now appear in `j_cloud_server.log`. Two
regression tests pin the parent/child relationship and assert an INFO record
actually reaches a handler attached to `j_cloud`.

Same latent bug, not fixed here (out of scope): `jcloud_notification_events.py`
logs to `jcloud.notifications`, which is also unreachable from `j_cloud`.

## 14. Files changed

* `online_backend.py` — GET/DELETE session endpoints, pending-list fields, per-user cap.
* `relay_client.py` — join slots, freshness gate + cleanup, pruning, jittered backoff, keep-alive,
  bounded retries, connect retry, and a logger under `j_cloud` so relay activity reaches the log.
* `.fastapicloudignore` — keeps `dist/`, `build/`, the 53 MB installer and logs out of deploys.
* `installer.nsi` — version 1.0.1.0.
* `test_relay_session_lifecycle.py` — new backend lifecycle tests (untracked).
* `test_relay_join_policy.py` — new laptop policy tests (untracked).
* `RELAY_RELIABILITY_REPORT.md` — this report.

No protocol, encryption, authentication, Cloudflare fallback or port 7700/7701 configuration was
changed.
