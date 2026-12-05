# Package C plan — laptop-wide single pairing transaction

Status: **plan only. Nothing is implemented.** This document describes
what would be built if the owner ratifies it, and the separate
implementation approval is then given. It does not authorize a code
change, a test change or a deployment.

Companion to `SECURITY_REVIEW_MASTER_ROADMAP.md` §"Package C" (which
stays the controlling record of its *not-approved* status) and to
`PAIRING_COMPATIBILITY_ROLLOUT.md` (E-3 client compatibility window).
Contract vocabulary comes from the phone-side README section
`my_cloud_app/README.md` "Pairing response contract (Package B / 2B-1R)".

Line references are to the current tree; recheck them before editing.

## 1. Problem statement

Today the laptop keeps exactly one check-code pairing *session*
(`server._pair_session`, `server.py:1134`), but nothing serializes the
work done *against* a session, and nothing stops a second phone from
establishing its own session:

- `pair_start` (`server.py:7254`) unconditionally replaces the live
  session under `_pair_session_lock` and merely logs "an older request
  was replaced" (`server.py:7285-7289`). A second phone's
  `/api/v1/system/pair/start` therefore kills the first phone's session
  mid-flow; the first phone only learns later, as a
  `pairing_session_ended` on `/pair`.
- The claim set inside `check_pairing_session_attempt`
  (`server.py:1343-1365`, `session["in_progress"]`) and the
  `_pairing_session_transaction` decorator (`server.py:1427-1463`)
  serialize requests **for one session id**. They say nothing about a
  different session or about the other pairing routes.
- `pair_resume` (`server.py:7793`) mutates account authority, local
  account rows and local sessions with no pairing-lock of any kind.
- `test_19_new_session_claim_is_not_globally_blocked`
  (`test_pairing_identity.py:771-788`) asserts this independence as
  intended behaviour today.

Consequence: two phones can be inside state-changing pairing work at the
same time, and one of them can be silently discarded mid-request. The
first request's cleanup can also run against a session it no longer owns
(`test_19`'s "late cleanup" case), which is exactly the class of overlap
Package C exists to remove.

## 2. Objective

Make state-changing pairing work on one laptop strictly **serial**:

one pairing transaction executes at a time; a competing request is
refused with an explicit busy outcome; nothing is queued; no request
ever inherits another's session, account or phone identity.

## 3. Design (Decision 32 Option B, as recorded in the roadmap)

### 3.1 Primitive

A single process-local `threading.Lock`, modelled on the existing
`_pair_session_lock` (`server.py:1136`):

```python
_pairing_transaction_lock = threading.Lock()
```

Acquired **non-blocking** (`lock.acquire(blocking=False)`), held for the
whole state-changing operation, released in a `finally`. A caller that
fails to acquire gets the busy outcome immediately — no queue, no wait,
no retry.

Rationale: process-local, no new dependency, no database row, no
distributed lock, and it dies with the process (a crash releases it). It
is the smallest change that removes the overlap.

### 3.2 Where the lock is taken

| Route | Handler | Laptop-wide lock taken? |
|---|---|---|
| `POST /api/v1/system/pair/start` | `server.py:7254` | yes — session establishment is state-changing (it discards a live session today) |
| `POST /api/v1/system/pair/reveal` | `server.py:7303` | **open decision, see §7** |
| `POST /api/v1/system/pair` | `server.py:7338` | yes — the main transaction |
| `POST /api/v1/system/pair/resume` | `server.py:7793` | yes — mutates account and local state |

The existing per-session claim (`check_pairing_session_attempt`,
`_pairing_session_transaction`) is **kept underneath** the new lock. The
lock serializes across sessions and routes; the claim still decides
whether *this* session may proceed. Neither replaces the other.

### 3.3 Scope of the transaction — the one real design choice

Two defensible scopes exist, and the difference decides whether the
stated goal ("two phones cannot start independent sessions") is met:

- **A — in-flight only.** The lock is held only while a request handler
  runs. Phone B's `/pair/start` succeeds the moment phone A's `/pair`
  returns. This is the roadmap's literal wording ("while another pairing
  transaction is executing"), but it still lets B replace A's live
  session a second later. Minimal, but weaker.
- **B — session lifetime.** The lock is also treated as *the* permission
  to hold a live pairing session: `/pair/start` is refused while a live,
  unexpired session exists or a transaction is executing; the lock is
  released when the session ends (claimed-and-ended, expired, or
  cleared). `/pair` and `/pair/resume` behave as in A.

**Plan position: B**, because it is the only scope that actually stops a
second phone from starting an independent session, and it reuses the
existing `pairing_in_progress` outcome that the phone already renders as
a busy state (Package B) instead of inventing a new one. Under B, the
existing "an older request was replaced" branch of `pair_start`
(`server.py:7285-7289`) and `test_19`
(`test_pairing_identity.py:771-788`) both change meaning, which is why
they are listed under §8 rather than edited here.

### 3.4 The busy outcome

Reuse, do not invent:

- `HTTP 409`, `code="pairing_in_progress"`,
  `X-JCloud-Error: pairing_in_progress` (the envelope shape already
  produced by `_pair_session_ended_error`-style `CodedHTTPException` at
  `server.py:1360-1363`).
- `detail` stays the existing busy sentence so the phone's
  "Another pairing step is still running. Wait a moment, then open this
  screen again." branch is triggered by code, not by text.
- One response per refused request, no `Retry-After` scheduling, no
  queue. The phone shows the busy state; the user retries by opening the
  screen again.

### 3.5 What must never change

- **No authorization effect.** The lock is not an identity check. It
  must never let a refused caller reuse the holder's session, account,
  phone identity or device token.
- **Per-source lockouts stay per source.** `_raise_if_source_locked`
  (`server.py:1254`) and `_pairing_code_wrong` are unchanged; a busy
  outcome is not a lockout and adds no wrong-code count.
- **No auto-retry.** Decision 29 holds: a busy response produces no
  replay of any route.
- **No recovery change.** Account authority, the one-pending-attempt
  guard and the Resume path keep their own semantics. `/pair/resume`
  becomes a competing-pairing caller like the others, nothing more.
- **Timeouts, not success.** A stalled online call still fails as a
  failure (existing 503/`online_unreachable` paths); the lock must not
  be able to convert a stall into success.

## 4. Files that would change

| File | Change |
|---|---|
| `server.py` (near `server.py:1134-1136`) | `_pairing_transaction_lock` plus a small context manager / helper that acquires non-blockingly and returns the busy `CodedHTTPException` on contention |
| `server.py:7254` `pair_start` | take the lock; scope-B refusal while a live session exists |
| `server.py:7338` `pair_device` | take the lock around the existing `_pairing_session_transaction` body (outside the decorator, so the claim stays inside) |
| `server.py:7793` `pair_resume` | take the lock around the claim-and-run body |
| `server.py` (reveal, if §7 agrees) | take the lock for the code-setting critical section |
| `test_pairing_identity.py` | new concurrency tests (§8) |
| `test_pairing_identity.py:771-788` (`test_19`) | **only with ratification** — under scope B this expectation inverts; the test is the documented record of today's independence |
| `my_cloud_app/` (phone) | none — the busy presentation already exists (Package B) |

No migration, no schema change, no online-backend change, no installer
change. Desktop tray/UI copy unchanged (the busy state has no new user-
visible string).

## 5. Deployment assumption (must stay true)

The interlock is process-local. It guarantees serialization inside **one
server process only**. If the laptop server ever runs with multiple
worker processes or across hosts, the guarantee does not extend to them
and Package C needs a different primitive (a database advisory lock, for
example) — that is out of scope here.

The plan therefore includes, as a required artefact, a one-line recorded
deployment check confirming the shipped laptop runs a single server
process (single uvicorn/gunicorn worker, no multi-process autoreload),
captured in `SECURITY_REVIEW_MASTER_ROADMAP.md` before implementation
is approved. Multi-worker deployment is a precondition for revisiting
this design, not a change to make here.

## 6. Failure handling

| Failure | Behaviour |
|---|---|
| Lock held by another request | Immediate 409 `pairing_in_progress`, no side effects, no queue |
| Holder raises | `finally` releases; the caller's own outcome (e.g. registration conflict) is unchanged |
| Holder's request dies mid-flight (client disconnect) | Lock released by `finally`; the session's `in_progress` claim is cleaned by the existing decorator |
| Process crash | Lock released with the process; a pending account attempt stays recoverable only through the approved Resume path |
| Lock held too long (e.g. stalled online call) | Existing per-call timeouts bound the holder's duration; the waiter is never queued. No minimum guaranteed wait time is claimed. |

## 7. Open decisions for the owner (not made by this plan)

1. **Scope: A or B** (§3.3). Plan recommends **B**. A is smaller but
   does not meet the stated objective.
2. **`/pair/reveal`** — include in the lock, or leave it inside the
   session lock it already uses? Plan recommends including it: it sets
   the check code, i.e. it is state-changing.
3. **Busy `detail` text** — keep the existing sentence verbatim, or add
   "another phone"/"another pairing" wording that survives translation
   and stays truthful? Recommend verbatim; new text means a new
   compatibility surface.

No implementation starts until 1–3 are answered and recorded.

## 8. Tests that would be written (not run, not written)

All in `test_pairing_identity.py`, reusing the existing
`_seed_pair_session` / `_pair_payload` / `_mock_pairing_downstream`
helpers and the pause-release pattern of `test_15`
(`test_pairing_identity.py:613-689`):

1. **One `/pair` executes while competitors are refused.** Pause the
   holder inside registration (as `test_15` does); concurrently issue
   `/pair`, `/pair/start` and `/pair/resume`. Assert: all competitors
   get 409 `pairing_in_progress` (+ `X-JCloud-Error`), register/session/
   issue call counts stay at exactly one, `server._pair_session` is
   unchanged, no device/user row changes.
2. **Release on success.** After the holder returns 200, a later
   explicit pairing flow proceeds normally.
3. **Release on controlled failure.** After a holder that raises
   `CodedHTTPException` (registration conflict), the lock is observable
   as free and the failure outcome is unchanged.
4. **Release on unexpected exception.** Holder raises
   `RuntimeError`; the exception propagates, the lock is still free, and
   the laptop still serves later requests.
5. **`/pair/resume` is excluded while held.** Concurrent resume during a
   held `/pair` gets the busy outcome with no account-side claim
   (`AccountRecoveryClient.claim` not called — same assertion style as
   `test_15`'s `assert_not_called` checks).
6. **Scope B only:** `/pair/start` while a live unexpired session exists
   → busy, and the live session's id/code survive.
7. **Documented single-process deployment check** (§5), recorded in the
   roadmap, not as a test.

`test_19_new_session_claim_is_not_globally_blocked`
(`test_pairing_identity.py:771-788`) is the recorded behaviour this
package intentionally changes; it is rewritten or removed **only** after
the owner ratifies §3.3.

Regression suites that must still pass: the rest of
`test_pairing_identity.py`, `test_pairing_recovery.py`,
`test_pairing_recovery_client.py`, `test_local_renewal.py`,
`test_require_auth_failures.py`.

## 9. Compatibility

- **New laptop, old phone:** unaffected. An old phone that never sees
  the busy outcome is unaffected by a laptop that refuses a competitor.
- **Old laptop, new phone:** unaffected; no new client behaviour.
- **Both new:** the second phone sees the busy state the phone already
  implements. The compatibility risk is the reverse one — an *old phone
  build* receiving this new busy 409 still collapses any 409 to the
  reactivation prompt. That gap is E-3, already documented in
  `PAIRING_COMPATIBILITY_ROLLOUT.md` and `my_cloud_app/README.md`
  "Known limitations"; on approval, that note and the README bullet
  ("A second phone can still open its own independent pairing session
  until Package C ships") are updated together with the server change.

## 10. Acceptance criteria

1. No two state-changing pairing operations overlap on one laptop
   process in the tested deployment (test 1, 5, 6).
2. Lock release is observed after success, controlled failure and
   exception (tests 2–4).
3. Refused competitors produce zero side effects — no register, no
   session issue, no account claim, no row change (test 1, 5).
4. Account recovery authority, one-pending-attempt guard, per-source
   lockout and Decision 29 no-auto-retry are unchanged (existing suites).
5. Single-process deployment assumption documented (§5).
6. Owner ratification of §3.3 scope and §7 decisions recorded.

## 11. Rollback

Revert the server-side interlock and restore the prior session-replacement
behaviour in `pair_start`; restore `test_19`'s original expectation.
Recovery/account data is never deleted as a rollback measure. No phone
rollback is needed — the phone change is already shipped as the busy
presentation.

Rollback restores the two-phone independence this package removes, i.e.
the pre-existing defect returns; that is the price of a clean revert and
it should be recorded when a rollback happens.

## 12. Approval

Owner ratification of §3.3 and §7, then a separate implementation
approval. Until both exist, this remains a plan and no code, test or
document referenced here is changed because of it.