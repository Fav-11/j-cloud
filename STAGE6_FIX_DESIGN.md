# Stage 6 — S6-1 … S6-3 fix design

Owner go-ahead: "Fix S6-1, S6-2 and S6-3 as designed in the Stage 6 review, with
regression tests for each." This document records the evidence per finding
against the **actual source** (re-read at the lines cited by
[STAGE6_REGRESSION_REVIEW.md](STAGE6_REGRESSION_REVIEW.md) §5), the change made,
why it does not weaken a check, the rejected alternative, the risk and the
verification. No migration, deployment or push was made; the fixes, their tests and
this document are committed together with the Stage 4 code they extend.

Scope is exactly the three findings. Nothing else in the Stage 6 review is
touched, and no other behaviour is changed.

---

## S6-1 — a successful refresh with no token in the body is treated as revocation

### Evidence (source re-read)

- [server.py:6273](server.py#L6273) resets `_last_refresh_failure = None` at the
  top of `_refresh_online_access_token_locked`, under `_online_refresh_lock`.
- The 200-with-no-`token` return: a `logger.warning(...)` then `return False`
  **without recording any failure** — so the reset above stands.
- [server.py:10931-10936](server.py#L10931-L10936): `refresh_status = None` when
  `_last_refresh_failure is None`, then
  `if refresh_status is None or refresh_status in (401, 403)` → `_handle_revocation`
  (signs the laptop out, wipes both online tokens, disables the local device).
- Executed during the review (`server.py` in-process, `requests.post` faked):
  `refresh returned: False`, `_last_refresh_failure: None`,
  `=> revocation branch taken: True`. That is a *clean revocation* caused by a
  backend or proxy contract failure — the same end state as a real revocation,
  and the laptop cannot re-pair without the phone.
- Who calls `refresh_online_access_token`: the revocation check's 401 branch
  ([server.py:10910-10962](server.py#L10910-L10962)) and the require_auth /
  online-call paths. Changing the 200-with-no-token branch only affects that
  decision; nothing else reads `_last_refresh_failure[0]` except the 429 wait at
  [server.py:5893](server.py#L5893) (`== 429`), which the new `-1` sentinel does
  not touch.

### Fix

1. On the 200-with-no-token return, record `_last_refresh_failure = (-1, 0)`
   before `return False`, with a comment saying why. `-1` is a sentinel that is
   neither a real HTTP status nor `0` (transport failure), so it can never be
   mistaken for either.
2. The revocation branch now requires a *positive* permanent signal:
   `refresh_status in (401, 403)` (the online account refused the refresh) **or**
   `refresh_status is None and not _online_refresh_token` (there was no stored
   refresh token to present, so no refresh could ever succeed — the dead flow
   S4-2 deliberately closed).

### Why this does not weaken security

- Trust domain unchanged: this is the laptop's local revocation detector, and the
  decision input is still the *backend's own answer*. The fix removes an
  inference ("no failure recorded" ⇒ "the grant is gone") that the backend never
  actually made; it does not stop trusting the backend, it stops trusting a
  non-answer.
- The two genuinely permanent cases still revoke immediately (401/403 status, and
  no refresh token at all). A 404/403 revocation-check answer is untouched.
- The laptop stays signed in only while it holds a live access token; if the
  access token expires under a permanent refusal, refresh now fails again with
  401/403 and revocation happens then. The worst case is one extra refresh
  attempt per access-token lifetime on a malformed-200 backend.
- Fail-closed direction is preserved: a revoked account that also returns
  malformed 200s is caught by the next 401 (revoked refresh token) or by the
  `/revocation-check` 404 path.

### Rejected alternative

Dropping the `refresh_status is None` case entirely. That restores S4-2's dead
flow for a laptop with no stored refresh token at all: it could never satisfy the
online check, so every LAN request would take the 503 grace path forever instead
of deactivating. Rejected for that reason.

### Risk

Low. Only the revocation-branch predicate changes, and only for values that
previously produced a *wrong* revocation. The 429-lockout and unreachable paths
are untouched (`(0,0)` still means transport failure, 429 still waits).

### Verification

`test_s6_regression_fixes.py`:
- 200-with-no-token → `refresh_online_access_token()` False, `_last_refresh_failure
  == (-1, 0)`, and calling the revocation-check 401 branch does **not** revoke
  (device stays active, tokens kept).
- no refresh token at all → still revokes (the preserved case).
- 401 on refresh → still revokes.
- transport failure `(0,0)` → still does not revoke.

---

## S6-2 — `revoke_devices_batch` raises `UnboundLocalError` where it promises 503

### Evidence (source re-read)

- [online_backend.py:5071](online_backend.py#L5071): `_locked_user, owned =
  _lock_devices_for_mutation(cursor, user_id, request.device_ids)` is the only
  assignment of `owned`, and it sits **inside** the `try`.
- The `except Exception` handler ([online_backend.py:5116](online_backend.py#L5116)-ish)
  logs `list(owned)` and raises `HTTPException(503)`. If `_lock_user_key_share`
  or the `SELECT ... FOR UPDATE` inside the helper raises (a database failure —
  the common failure mode, per the review), `owned` is unbound when the handler
  runs, so the log line raises `UnboundLocalError` and the caller gets a 500
  instead of the documented 503.
- Executed during the review: `raised: UnboundLocalError -> no status_code`,
  expected `HTTPException(status_code == 503)`.
- Callers: only the HTTP route (`POST /api/v1/devices/revoke-batch`). No other
  function reads `owned`.
- The 404/401 paths (`_lock_devices_for_mutation` raising `HTTPException`) are
  re-raised by the dedicated `except HTTPException` clause and never reach the
  `list(owned)` log line, so they are unaffected by this change.

### Fix

`owned: dict = {}` initialised before the `with get_db() as conn:` (i.e. before
the `try`). No behaviour change on any success or HTTPException path; the
`except Exception` handler can now actually log and answer 503.

### Why this does not weaken security

Nothing about authentication, ownership or the lock order changes. The batch
still goes through `get_current_user` (client-facing trust domain) and
`_lock_devices_for_mutation`, which enforces "every named device belongs to the
caller or 404 for the whole call". The change only restores the endpoint's
promised failure envelope.

### Rejected alternative

Catching `UnboundLocalError` in the handler. It hides the real error and still
loses the 503 contract, and it would have to be caught in the same block that
logs `owned`.

### Risk

None identified. `owned` is empty only on paths that then raise.

### Verification

`test_s6_regression_fixes.py`: call `backend.revoke_devices_batch` with a
connection whose `cursor.execute` raises for the lock query; assert
`HTTPException(503)` (not `UnboundLocalError`) and that `rollback()` was called.

---

## S6-3 — the local and backend predicates disagree on device ids

### Evidence (source re-read)

- [server.py:5745](server.py#L5745) `_is_device_identity`: `isinstance(value, str)`
  AND `value.startswith("laptop-")` AND `len(value) > len("laptop-")`. That is it.
- [online_backend.py:132](online_backend.py#L132) `_normalize_device_id`: after
  `str(value or "").strip()`, requires `1 <= len(candidate) <=
  MAX_DEVICE_ID_LENGTH` (64, [online_backend.py:129](online_backend.py#L129)),
  `prefix in ALLOWED_DEVICE_TYPES`, non-empty suffix, `suffix.isascii()` and
  `suffix.isalnum()` — otherwise `HTTPException(400)`.
- Measured gaps (both functions called directly in one process, per the review):
  `laptop-a_b`, `laptop-a.b` and a 66-char `laptop-aaa…` are accepted locally and
  answered 400 by the backend. An id in that gap is trusted locally forever
  (never reconciled, never re-minted) and refused forever (every registration
  400s), with no self-repair path.
- Consumers of `_is_device_identity`: [server.py:5775](server.py#L5775)
  (`get_or_create_device_id`), [:5791](server.py#L5791)
  (`reconcile_pairing_identity`), [:5823](server.py#L5823) — all three simply
  choose between "trust this value" and "fall through to reconciliation/re-mint".
  A stricter predicate never removes an id the laptop needs; it converts a
  wedged id into a re-minted one, which is what already happens for
  `garbage-…`.
- Every id in the suites (`laptop-stable`, `laptop-abc12345`,
  `laptop-known0001`, `laptop-recovered1`, `phone-1a2b3c4d`, …) and every minting
  path (`secrets.token_hex(4)` → 8 lowercase hex; phones mint `phone-<base36>` in
  `relay_service.dart`) is ASCII alphanumeric and far below 64 chars, so the
  tightened rule matches what the backend accepts exactly.

### Fix

Mirror the backend's rule inside `_is_device_identity`: prefix `laptop-`,
non-empty suffix, `suffix.isascii()`, `suffix.isalnum()`, and
`len(value) <= 64`. The bound is restated as a module constant
`_DEVICE_ID_MAX_LENGTH = 64` in `server.py` with a comment pointing at
`MAX_DEVICE_ID_LENGTH` (server.py does not import the online backend — confirmed
by reading its imports).

### Why this does not weaken security

- The laptop's id is **not** parsed as an integer anywhere in this repo. The
  laptop-side paths that consume it are the local device registry and the LAN
  `/pairs/lookup` wire field; and the *online* backend already runs the full
  validation with a 400 before any `devices` row is written. So an id this strict
  is not usable as an injection vector that the old lax rule was somehow
  protecting against — the lax rule only let unvalidated values reach
  *reconciliation*, not the database.
- It moves the local predicate towards the stricter of the two domains (the
  backend's), never away from it.

### Rejected alternative

Relaxing the backend to accept anything the laptop accepts. That would reopen
S5-2 (any string becoming a `devices` row) — the backend gate is the one that
protects the table. Rejected.

### Risk

Low. Only a *plausible-but-invalid* stored id changes behaviour, and its new
behaviour (re-mint via reconciliation) is the same one already taken for a
clearly corrupt id.

### Verification

`test_s6_regression_fixes.py`: for each of `laptop-a_b`, `laptop-a.b`, a 66-char
id, `laptop-` (empty suffix) and `laptop-ünïcode`, assert the local predicate and
the backend's `_normalize_device_id` agree (both reject); for `laptop-abc12345`
and `laptop-` + 8 hex, assert both accept. Plus a behavioural test that
`get_or_create_device_id` returns a fresh minted id (not the corrupt value) and
that reconciliation is what supplies it.

---

## What this working copy cannot do

PostgreSQL, staging, a real phone/laptop pairing, the relay server, the deployed
FastAPI Cloud service and any Flutter client behaviour are all out of reach
here — every check above uses fakes and runs in this environment. The S6-2 503
path in particular is verified against a faked connection, not a real database
failure.

---

## Execution record (2026-12-03)

All three source fixes are committed together with the Stage 4 code they extend;
nothing was pushed, deployed or migrated.

| Command | Result |
|---|---|
| `venv\Scripts\python.exe -m unittest test_s6_regression_fixes` | **OK — Ran 9 tests** |
| `venv\Scripts\python.exe -m unittest test_pairing_identity` | **OK — Ran 35 tests** (S6-3 predicate consumers) |
| `venv\Scripts\python.exe -m unittest test_device_account_lifecycle` | **OK — Ran 25 tests** (backend device paths) |

What the 9 new tests actually drive:

- **S6-1** (4 tests): a mocked `requests.post` returning 200 with no `token` →
  `refresh_online_access_token()` is False, `_last_refresh_failure == (-1, 0)`,
  and the faked 401 revocation check calls `_handle_revocation` **zero** times
  with both tokens still set; no stored refresh token → revoke; a 401 refresh
  answer → revoke; `RequestException` → `(0, 0)` and no revoke.
- **S6-2** (2 tests): a faked connection whose first `cursor.execute` raises
  `RuntimeError` → `HTTPException(503)` with `rollback()` called and no commit
  (previously `UnboundLocalError`); the 404 ownership refusal still propagates
  unchanged.
- **S6-3** (3 tests): `_is_device_identity` and `_normalize_device_id` both
  reject `laptop-a_b`, `laptop-a.b`, a 66-character id, `laptop-` and
  `laptop-ünïcode`, and both accept two valid ids; with each rejected value
  written to a temporary `.device_id`, `get_or_create_device_id()` returns a
  fresh id the backend accepts instead of trusting the stored one.

The suites were run in separate processes because each import starts the
discovery listener and a database pool. No test in this environment proves the
real database failure path, a real refresh against the deployed backend, or real
lock contention; the S6-2 path is verified against a faked connection only.