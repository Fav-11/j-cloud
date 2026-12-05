# Pairing compatibility rollout note

Scope: the 2B-1R pairing retry-policy correction — the server's 409
classification contract (Package A) and the phone's intake of that contract
(Package B) — plus the E-3 client-version compatibility window that governs
which installed clients may keep pairing.

Status: **pre-deployment draft**. Nothing here is deployed. No production
migration, push or release is authorized by this note.

## 1. What changes for users

The laptop now answers an initial-pairing conflict with a stable response
**code** instead of a bare HTTP 409, and the phone classifies by that code
before it looks at the status number:

| Laptop outcome | HTTP | Code | What the phone shows |
|---|---:|---|---|
| Another pairing step is still running | 409 | `pairing_in_progress` | Busy: "Another pairing step is still running. Wait a moment, then open this screen again." The code field and "Start again" are hidden; only "Not now" is offered. |
| Laptop already active on another account | 409 | `device_registered_to_other_account` | A named conflict. Never presented as a removed laptop. |
| Session ended or expired | 400 | `pairing_session_ended` | Start a new pairing on the phone |
| Wrong check code | 400 | `pairing_code_invalid` | Ordinary wrong code |
| Too many wrong codes from this phone | 429 | `pairing_locked` | Wait for the lockout |
| Laptop made a new code | 429 | `pairing_code_changed` | Read the new code on the laptop |
| Recovery refusal family | as before | `recovery_*` | Unchanged Decision 25 / Recovery Step 3 meanings |
| Online backend unreachable | 503 | `online_unreachable` | Unchanged |

Two hard rules apply to every row:

1. **No automatic retry.** The phone never issues a second request because
   of an HTTP response (Decision 29). One user action produces exactly one
   request.
2. **No invented removal.** A 409 no longer implies that the laptop removed
   the phone. Reactivation is offered only on truthful removal evidence
   (E-2/E-5 Option A).

## 2. Affected installed clients (E-3 compatibility window)

**Every installed client that predates this change collapses any initial
HTTP 409 to the reactivation prompt, including `pairing_in_progress`.** Those
builds have no `pairing_in_progress` state at all. For a user on an old
build, a busy laptop still looks like a removed laptop, so the old prompt is
what they will see until they update. This limitation is inherent to the old
client, not to the server, and it is not fixed by deploying the server
contract alone.

The authorized end state is **E-3 Option A** (a recovery-capable client is
required for every new pairing), reached through **Option C**: an explicit
minimum-version/feature gate plus a time-limited compatibility window, where
a window is required.

Determination rules for the two window parameters, recorded instead of guessed:

- **Minimum recovery-capable version.** Not determinable from current source,
  and must stay unset until it is. It is the first `pubspec.yaml` `version:`
  value whose build actually sends `client_version` in the `recovery` object
  of `/api/v1/system/pair`, recorded when that release is cut. The current
  `1.0.0+1` does **not** qualify: the Flutter pairing payload today sends only
  `attempt_secret`, `phone_device_id` and optionally `replace_attempt_id`.
  `server.py:1483` already forwards `recovery.get("client_version")`, and
  `jcloud_pairing_recovery.py` parses, truncates to 64 characters and forwards
  it — but nothing compares it. Publishing a number before a build sends the
  field would gate on a value no client provides.
- **Window duration.** Cannot be a number of days measured from migration
  deployment, because no released build is recovery-capable. A window measured
  from schema deployment would have to cover 100% of installed clients, so
  turning on a hard gate when migration 0014 deploys would not be a
  compatibility measure — it would be an immediate cutoff. The window is
  therefore set when the first recovery-capable build is released, and its
  duration is an owner input.

## 3. Cross-version matrix

| Client | Laptop | Behaviour |
|---|---|---|
| Recovery-capable (sends codes-aware pairing) | New laptop with codes | Full correction. Busy is busy; removal is removal. |
| Recovery-capable | Older laptop without codes | Generic honest fallback. The client must not guess removal from a bare 409. |
| Pre-recovery client | New laptop with codes | **Still collapses any 409 to reactivation.** Documented limitation of the old build; fixed only by updating the phone. |
| Pre-recovery client | Older laptop | Unchanged from today. |

## 4. Sequence to follow (authorized Option C)

1. Deploy migration 0014 and the laptop recovery-aware path, keeping the
   legacy no-recovery path accepted. Do not enable a hard gate here.
2. Ship the recovery-capable client that sends `client_version` in the
   `recovery` object of `/api/v1/system/pair`.
3. Record the minimum version from that release, then enable the gate for
   new pairings and start the compatibility window.

Step 1 is a deployment action and is not authorized by the roadmap. Steps 2
and 3 are release actions and are not authorized either. Do not reorder them:
a gate enabled before step 2 locks out every installed client.

## 5. Related rollout notes to keep in sync

- **Package C (laptop-wide pairing interlock: implemented locally 2026-11-27,
  deployed to one laptop 2026-12-01).** The laptop now refuses a competing
  `/pair/start`, `/pair`, `/pair/resume` and `/pair/reveal` with the same
  coded busy outcome while a pairing transaction holds the process-local lock,
  and refuses a second phone's session while a live session exists. Until a
  laptop other than the owner's own runs that build, a second phone can still
  open its own independent session on any older install; older clients may not
  understand the new busy outcome, so this note also covers them. The
  2026-12-01 install covers one machine, is not a release, and performs none of
  the rollout steps below.
- **Package E (Recovery Step 6 credential synchronization, implemented and
  locally verified 2026-11-29; deployed to one laptop 2026-12-01).** The accepted E-4 Option B
  availability limitation applies wherever recovery is described: **a lost 200
  response to `/api/v1/auth/refresh` is not recoverable.** The backend has
  already rotated and revoked the presented token when the response is lost, so
  the laptop still holds a spent token; its next refresh is refused as reuse
  (401), the refresh family is revoked, the laptop deletes the token and the
  user must pair again or renew locally. There is no replay cache, no retention
  of rotation outcomes, and no exactly-once claim. This is an accepted
  limitation, not a defect to be fixed inside a recovery package.
- **Unsigned installer limitations** (`UNSIGNED_INSTALLER_LIMITATIONS.md`)
  govern how a new laptop build reaches users and are unchanged by this note.

## 6. Verification status of this change

- Server contract: locally unit-tested (Package A). Deployed to this laptop
  2026-12-01 (installed, started, and answering on :8000/:8443 with an
  authenticated 401); not released, and no other machine runs it.
- Phone intake: locally widget/unit-tested (Package B), and verified on a
  physical device on 2026-11-27 (Redmi 2409BRN2CA, Android 16): the device
  run logged `PAIR STATUS: 409`, asserted the busy screen on the phone,
  captured its screenshot, and finished `All tests passed!` with exit 0. **2026-12-01:** Package B is installed on that device — the pulled-back `base.apk` hashes to `9ae9a93b…` (219,477,319 bytes) and matches the build, with `lastUpdateTime` 2026-12-01 00:05:22 — and the installed build also carries the phone-side expiry prompt, the scrollable pairing layout and the 120 s Resume timeout. Installed is not device-verified: none of those has been observed on-device, and no live pairing has been run against the deployed laptop.
- Laptop interlock: implemented and locally tested (Package C, Decision 32
  Option B), and deployed to this laptop on 2026-12-01. The deployment check
  records one server process running both uvicorn servers with `reload=False`.
  Deployed is not device-verified: no pairing and no second-device overlap test
  was run against that build. **2026-12-03:** the owner discarded the
  second-device overlap test, so its absence is no longer an open obligation —
  but it also never became evidence, and the local interlock tests stay the only
  proof (`STAGE2_BRANCH_CLOSEOUT.md` §5.1).
- Laptop refresh consistency (Package E, E-4 Option B): locally contract-tested
  on 2026-11-29 in `test_refresh_locking_contract.py` — one HTTP attempt per
  call, concurrent callers sharing one rotation, a transient failure keeping the
  unspent token, and a lost success ending in a reuse refusal that deletes the
  token. PostgreSQL-level lost-response behaviour was not exercised; Package D's
  staging evidence remains the only route to that claim.
- No PostgreSQL staging, no migration execution, no live pairing on the
  deployed build, no production operation, no release, push or store upload.