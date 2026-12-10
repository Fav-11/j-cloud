# Relay upload stability — does the download problem hit uploads, and does B2 transfer?

Status: **report only — no implementation, awaiting owner approval** (per AGENTS.md §2).
Date: 2026-12-08. Companion to `RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md` (B1/B2, downloads).

## 1. Finding 1 — yes, the relay mid-session drop truncates uploads

The relay problem is direction-symmetric at the transport layer, so an in-flight
upload dies exactly like an in-flight download when the relay closes the session.

Evidence (server repo unless noted):

- `relay_client.py` `_bridge_session` runs **one session with per-stream pumps in
  both directions**. When the relay closes/revokes/expires the session
  (`relay_client.py:1215-1226`, log line `Relay closed session %s after %.1f s`),
  every stream is closed — including the phone→laptop request-body pump, not just
  the laptop→phone response pump (`bytes_to_phone` at :1186 is only the logged
  counter). `MUX_ABORT` (:1308) closes the stream the same way. So a long upload
  whose session expires mid-body is cut off mid-body.
- Phone side (`my_cloud_app/lib/services/api_service.dart`): the upload pump
  `_pumpUploadBody` (~:5790-5820) has a 90 s **per-chunk stall watchdog** — a dead
  relay leg is detected and the request fails. The only retry the phone knows is
  the 401 token-renewal path, which **rebuilds the whole multipart body from byte
  0** (`uploadFile` :4350, `uploadFileTyped` :5826, both POST
  `/api/v1/files/upload` via `http.StreamedRequest`). There is no offset, no
  resume, no `Range`. The phone never uses the E2E framed upload path (no
  `stream_e2e` references anywhere in `lib/`).
- Server, plaintext upload (`server.py:10650-10940`, `@app.post("/api/v1/files/upload")`):
  a truncated body ends the read loop early or raises; either way the `finally`
  removes the `.part-<uuid>-<name>` temp file, `os.replace` only runs after the
  full body arrived, and `consume_online_usage("upload")` runs **only after the
  commit** (:10911). Result: 500 to the phone, no partial file at the destination,
  **no quota consumed**.
- Server, E2E framed upload (`server.py:11052+`, `@app.post(stream_e2e.UPLOAD_PATH)`):
  `reader.close()` raises `FramingError` when the closing frame never arrived
  (truncated upload refused, 400), temp removed in `finally`, quota again only
  after `os.replace` commits.

### Impact asymmetry vs downloads (important)

- Download drop: usage is charged **before** the body streams, so a mid-body drop
  burned the allowance → B2's resume token had to make re-continuation free.
- Upload drop: usage is charged **after** the commit, and a truncated upload is
  never committed → **a drop costs no quota and leaves no corrupt file**. The harm
  is reliability only: the transfer fails, the phone restarts from zero, and a
  large file over a relay whose session TTL is shorter than the transfer may
  never complete.
- The design doc already knew uploads share the *pre-header* wait problem
  (`RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md:32,54-56`: "Downloads and uploads pay the
  usage call … the pre-header delay can affect uploads"), but Part 2 (B1/B2) was
  scoped to downloads only.

## 2. Finding 2 — the B2 design does not transfer directly; parts of it do

- **Not transferable:** B2's core mechanism is `Range: bytes=n-` on a GET —
  response-side. A request body has no Range, and the phone's multipart upload
  cannot be resumed with an offset header (multipart framing includes headers).
- **Transferable as-is:** the token machinery — HMAC token bound to
  user + target path + size, TTL, one-time rotation on each continuation,
  revoke-on-commit, bounded in-memory store, fail-closed — and the phone-side
  resume loop pattern (track bytes sent, re-resolve the base URL after a drop,
  retry with an offset, cap attempts, log "resumed at byte N").
- **The natural upload-side mechanism already half-exists in-repo:** the E2E
  frame protocol carries a strictly +1 `chunk_index` per data frame plus a final
  closing frame, and `download_file_e2e` already accepts `start_chunk`
  (`server.py:11091`). The upload twin (`server.py:11052`) has no resume parameter
  today: every attempt opens a fresh `.part-<uuid>` and expects chunk 0.

## 3. Options

| Option | What | Cost | Verdict |
|---|---|---|---|
| **U0 — rely on B1 only** | B1 (relay session lifetime, external `../relay_r5`) removes the mid-session drop at the source for **both** directions. Uploads are already fail-safe (no quota loss, no corruption), so no in-repo upload change is strictly required. | external repo change | Sufficient alone if B1 lands; zero server/phone work here |
| **U1 — upload resume mirroring B2 (recommended if B1 is not enough)** | Server: issue an upload-resume token (same HMAC/bounded-store machinery as the download token) bound to user + canonical target path + size; accept `start_chunk=N` + token on the E2E upload path, open the **existing** `.part-` file in append mode, FrameReader resumes expecting chunk N, closing frame commits via `os.replace`, token revoked on commit, quota consumed exactly once at commit. Plaintext multipart path stays restart-from-zero (or large uploads move to the E2E path). Phone: resume loop on top of `uploadFileTyped` — track `sent`, re-resolve base URL, re-POST with `start_chunk`, cap attempts, 401 handling unchanged. | server + phone (companion app) changes, new tests | Mirrors B2; fixes large-upload-never-completes even if the relay still drops sessions |
| **U2 — tus-style dedicated resumable-upload endpoints** | New session/chunk API surface separate from the E2E path. | larger contract change, new endpoints, migration-free but bigger review surface | Rejected: more API surface than U1 needs |

### Security notes for U1 (must hold, same as B2)

- Token bound to user + canonical target path + declared size; resume re-runs
  allowed-folder / canonical-path / reserved-name / **no-overwrite (409)** checks.
- Temp file keyed by an unguessable token id, not by filename; bounded store;
  rotate on each continuation; revoke on commit; fail closed when the store is
  full or the token is unknown/expired → client restarts from zero.
- Quota still consumed exactly once, only after the final commit.
- No check moves from a stronger trust domain to a weaker one: the resume
  endpoint keeps `require_subscription_access` and the relay marker.

## 4. Verification plan (runnable here, same style as `test_download_resume.py`)

- Server unit tests with a faked request stream: truncated feed → 400/500 and no
  committed file; resume from chunk N → append to existing temp → commit once;
  `consume_online_usage` called exactly once; token rotation/revoke/unknown-token
  → refuse; overwrite target → 409 preserved.
- Phone-side test with a fake `http.Client`: drop mid-body → retry with
  `start_chunk` → completes; attempts capped.
- Live capture (owner-run): large upload over the relay with a killed session →
  laptop log shows resumed upload, usage charged once.

## 5. Limits of this working copy

No relay server access, no production data, no phone emulator — the relay-side
half (B1) and the live capture cannot be exercised here. The phone half lives in
the companion Flutter repo and would only be touched on approval.

**Awaiting owner decision: U0 (B1 only), U1 (upload resume), or U2.**

---

## 6. Senior-engineer self-interview (AGENTS.md §1) and recommendation — 2026-12-08

### Q1. What does each option actually claim, and is the mechanism named correctly?

- **U0 (relay B1, idle-based session TTL in `../relay_r5`).** Mechanism confirmed:
  the relay session TTL is **absolute ~600 s** (`relay_client.py:964` comment;
  `RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md` §4.1/§5 capture table: "body ends
  ~600 s"). Every new HTTP request gets a fresh session, but one request cannot
  outlive 600 s. With `DEFAULT_MAX_UPLOAD_MB = 2048` (`server.py:218`), an upload
  over the relay needs ≤ 2 GB / 600 s ≈ 3.4 MB/s (~27 Mbps) to finish inside one
  session; on a slower link **the upload can never complete today**, because every
  retry restarts from byte 0. U0 fixes the root cause for both directions, but it
  is external to this workspace — not implementable or verifiable here.
- **U1 (in-repo upload resume).** Two sub-variants were examined against source:
  - *U1-E2E:* resume via `start_chunk` on `stream_e2e.UPLOAD_PATH`
    (`stream_e2e.py:63`, frames carry `chunk_index` strictly +1 from 0 plus a
    closing frame). Server-side this is small, but the **phone never speaks the
    framed AEAD file protocol** (no `stream_e2e` usage in `lib/`); porting frame
    encryption to Flutter is a large, crypto-heavy change.
  - *U1-plain:* resume on the existing plaintext `/api/v1/files/upload` route the
    phone already uses (`api_service.dart:5826`, `uploadFileTyped`). Request bodies
    have no `Range`, so resume needs an explicit offset. Correctness constraint
    found in interview: the phone's `sent` counter is an *upper* bound on what the
    laptop durably wrote (bytes in flight when the session died are lost), so the
    phone must not pick the offset — **the server must report its durable temp-file
    size first** (a lightweight status probe with the token →
    `X-JCloud-Upload-Offset`), then the phone continues from that byte. Without
    the probe, resume could skip never-written bytes and commit a corrupt file.
- **U2 (tus-style dedicated session endpoints).** Mechanism sound but it is a new
  API family (create/head/PATCH-style chunks) — strictly more contract surface
  than U1-plain, whose probe + offset upload is the same idea shrunk onto the
  existing route.

### Q2. Who calls what, and what breaks if behaviour changes?

- U0: no in-repo caller changes; zero regression risk here, but nothing in this
  repo gets more robust.
- U1-plain: server change contained in `upload_file` (`server.py:10650`) plus a
  small status probe; phone change contained in `uploadFileTyped`/`_pumpUploadBody`
  (`api_service.dart:5826`, ~5790). Grep shows no other callers of the upload route
  in-repo besides tests; the phone's 401-renewal retry path is untouched. Test
  pattern already exists (`test_download_resume.py`, 15 tests).
- U1-E2E: new Flutter crypto/frame code — highest regression risk.
- U2: new endpoints + new client flow.

### Q3. Trust domain?

All options keep `require_subscription_access` and the `X-JCloud-Relay: 1` marker
injection (`relay_client.py:1284-1294`). The upload-resume token stays in the same
process-local, HMAC, bounded-store design as the download token (B2, §6 of the
download design). Resume re-runs allowed-folder / canonical-path / reserved-name /
409-no-overwrite checks; the temp file is keyed by token id, not filename. No check
moves to a weaker domain.

### Q4. Smallest change that removes the harm?

The harm is: uploads needing > 600 s over the relay never finish, and each manual
retry re-sends everything (today's only failure message is "Could not reach your
laptop. Please try again.", `api_service.dart:5974`). U0 removes it only when the
external relay change lands. U1-plain removes it in-repo with the least new
surface: optional resume headers + one status probe on the existing route, phone
resume loop mirroring `downloadFileStreamed` (`api_service.dart:7123`,
maxAttempts/backoff, re-resolve base URL via `RelayService.ensureRelayBaseUrl()`).
U1-E2E and U2 are larger for no extra harm removed.

### Q5. End-to-end walk (U1-plain)

Phone starts multipart POST → relay session → server writes `.part-<tokenid>-…`
→ at ~600 s the relay closes the session → phone's 90 s stall watchdog (or stream
close) aborts → phone re-resolves the base URL → sends status probe with token →
server answers `X-JCloud-Upload-Offset: <durable temp size>` (validating token
against user+canonical path+size; 403 `upload_session_invalid` if unknown/expired →
restart from zero) → phone re-POSTs the remaining bytes from that offset with the
token → server appends to the existing temp, closing condition = declared size
reached → `os.replace` commits → `consume_online_usage("upload")` fires **once**,
after commit (as today) → token revoked. Attempts capped (like the download's 5,
but scaled with file size since each attempt gets a fresh 600 s window); only
after the cap does the user see today's "try again" message. Progress callback
continues from the resumed offset, so the UX looks like one uninterrupted upload.

### Q6. What can this working copy not do?

No relay repo (`../relay_r5`), so U0/B1 cannot be implemented or tested here; no
phone emulator for a live capture; production data untouched. Server and phone
unit tests with faked streams/clients are runnable here.

### Q7. What verifies it?

`test_download_resume.py`-style suite for uploads: truncated feed → no commit, no
quota; probe returns durable offset; resume from N appends and commits once;
`consume_online_usage` called exactly once; token rotation/revoke/unknown →
403/restart; 409 overwrite preserved; allowed-path checks re-run on resume. Phone:
fake `http.Client` drop-mid-body → probe → continue → completes; attempts capped.

### UX verdict

`downloadFileStreamed` already gives users a seamless resumed download (progress
never resets). Uploads are the only transfer where a relay drop forces a visible
from-zero restart of up to 2 GB. U1-plain brings uploads to parity with
downloads using the pattern the app already has.

### Recommendation

**U1-plain** (in-repo upload resume on the existing plaintext route, with a
server-reported durable-offset probe), **plus U0/B1 kept as the external root fix**
— the same split the project already chose for downloads (B1 preferred externally,
B2 implemented in-repo). Rejected: U1-E2E (large Flutter crypto change for no extra
benefit over U1-plain), U2 (new API family, larger than needed), U0-only (leaves
>600 s relay uploads permanently broken until an external change lands).

**Not implemented yet — awaiting owner approval.**

---

## 7. Implementation status — server half (2026-12-08)

Approved U1-plain is implemented in this checkout (working tree, not committed).

**Code (`server.py`, immediately before the `Upload File` section):**

- Token store mirroring the download one: `UPLOAD_RESUME_TTL_SECONDS = 900`,
  `UPLOAD_RESUME_MAX_ENTRIES = 256`, process-local HMAC secret, lock, and
  `_upload_resume_sessions` keyed by nonce. Issued/looked-up/rotated/dropped by
  `_issue_upload_resume_token` / `_lookup_upload_resume_token` /
  `_rotate_upload_resume_token` / `_drop_upload_resume_session`.
- `POST /api/v1/files/upload/session` — validates exactly like the plaintext
  upload (allowed folder, canonical path, reserved name, no-overwrite 409,
  declared size ≤ `MAX_UPLOAD_BYTES`, allowance pre-check), creates the hidden
  `.part-<uuid>-<name>` temp (dotfiles are already hidden from listings,
  `server.py:9844`), returns `{token, offset: 0, size, path}`.
- `GET /api/v1/files/upload/session` — the durable-offset probe: validates the
  token, re-runs the path gate, answers `{offset: <temp size>, size}` and
  rotates the token. **The server's temp size is the only trusted offset**;
  no client-supplied offset is accepted anywhere.
- `PUT /api/v1/files/upload/session` — appends raw body bytes to the temp
  (server-chosen offset), refuses over-declared bodies (413), commits with
  `os.replace` only when the temp equals the declared size, then charges
  `consume_online_usage("upload")` exactly once with the same lenient 429
  handling as the plaintext upload, and drops the session. A body that ends
  early leaves the temp in place and returns `{offset, complete: false}` with a
  rotated token; a dead connection leaves the temp and the next probe resumes.
- The existing `POST /api/v1/files/upload` multipart route is untouched
  (one-shot, unchanged contract), and the E2E framed upload path is untouched.

**Verification run in this environment:**

- `python -m unittest test_upload_resume -v` → **18 passed** (new suite:
  create/probe/append, partial-then-resume commit with a single usage call,
  short-body no-commit, zero-byte file, forged/missing/replayed/cross-user/
  expired tokens, 409 race, 413 overflow, post-commit token death, bounded
  store, rotation binding).
- Regression: `test_download_resume` + `test_download_preflight` → 28 passed;
  `test_stream_e2e_routes` + `test_stream_e2e` → 21 passed.

**Phone half (companion Flutter repo, `my_cloud_app`) — implemented 2026-12-08:**

- `lib/services/api_service.dart`: `uploadFileTyped` routes files ≥ 8 MB
  (`_resumableUploadThresholdBytes`) to `_uploadFileResumable`, which opens a
  session (`POST /api/v1/files/upload/session`), streams raw bytes with
  `X-JCloud-Upload-Token`, and after a drop silently re-resolves the base URL,
  probes the laptop's durable offset (`GET` the session), and continues from it.
  Attempts are capped (5 base, +1 per 512 MB, max 20) with backoff; a 403
  `upload_session_invalid` restarts from zero exactly once; progress reports
  `(offset + pumped) / total`, so the bar never resets. Small files keep the
  one-shot multipart request. `_pumpUploadBody` gained `initialSent` for the
  continuous progress; cancellation still wins over resume.
- `test/upload_resume_test.dart`: runs against a real local HttpServer — dropped
  PUT → probe → resume from the durable offset with the rotated token; invalid
  session → one clean restart; small file → one-shot path unchanged.
- Verification: `flutter analyze lib/services/api_service.dart` → no issues;
  `flutter test test/upload_resume_test.dart` → 3 passed;
  `flutter test test/download_resume_test.dart` → 6 passed (regression).

**Not done here:**

- No commit, no installer rebuild, no live capture. U0/B1 remains the external
  relay root fix. The server repo's changes and the phone repo's changes are both
  uncommitted working-tree work.
