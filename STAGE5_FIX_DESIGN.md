# Stage 5 — Device identity persistence and recovery

This document follows the `STAGE4_FIX_DESIGN.md` pattern required by AGENTS.md §2:
per-finding evidence, design, why it does not weaken security, rejected alternative,
risk, and verification.

---

## 0. Correction notice — three findings withdrawn before implementation

The first version of this design (2026-12-02, earlier the same day) asserted three
findings that the source contradicts. They were re-read at the cited lines before
any code was written, and withdrawn. This is the same failure mode AGENTS.md §1
records for Stage 4: a finding that names the wrong mechanism sends the wrong fix.
Nothing in §0 was implemented, and no code exists for it.

| Withdrawn claim | What the source actually says |
|---|---|
| **W-F1** "`PairedLaptopDeviceId` generates a random UUID in SharedPreferences and is the laptop's persistent identity; replace it with a half-pair derivation `SHA256(laptop_half \|\| commitment)[:16]`." | `paired_laptop_device_id.dart:33-71` generates no UUID and is not the laptop's identity. It stores an **opaque string the laptop returned** (`relay_service.dart:495` reads it; `api_service.dart:4912` and `:5427` write it). The laptop's own identity is `DEVICE_ID_FILE` (`server.py:2580`, `.device_id`), minted as `laptop-<8 hex>` by `get_or_create_device_id()` (`server.py:5745`) and recovered by `reconcile_pairing_identity()` (`server.py:5677`). There is no `laptop_half` producer anywhere in the laptop code, and `PhoneDeviceIdentity` holds no public key to bind to. Implementing W-F1 would break every pairing path and six Flutter test files. |
| **W-F2** "The server recovery endpoints `/api/v1/recovery/request`, `/challenge`, `/complete` are missing; add them with a `recovery_attempts` table (`phone_pubkey_old`, `challenge_nonce`, `laptop_commitment`)." | The recovery API already exists and is a different contract: ten routes at `online_backend.py:8453` (`POST /api/v1/recovery/attempts`), `:8573` (`current`), `:8604` (`resume`), `:8695` (`claim`), `:8783`/`:8956`/`:9079`/`:9250` (step `intent`/`perform`/`complete`/`verify`), `:9338` (`cancel`), `:9384` (`summary`). The client for them is `jcloud_pairing_recovery.py`. Adding the proposed three routes would duplicate the protocol under a second name. |
| **W-F2 (schema)** "Migration `0014_recovery_attempts.py` already exists with a `recovery_attempts` table." | `0014` creates schema **`jcloud_recovery`** with four tables — `attempts`, `attempt_steps`, `step_keys`, `resume_tickets` — keyed by `laptop_device_id`, `pairing_session_id`, `phone_secret_hash`, `state`, `expires_at`. None of the proposed columns (`phone_pubkey_old`, `challenge_nonce`, `laptop_commitment`) exist, and the proposed `CREATE TABLE recovery_attempts` would collide with an applied migration. |
| **W-F3** "The recovery suites only mock the server and cannot verify anything." | `test_recovery_migration_contract.py:78-89` asserts the exact ten live routes, and `SECURITY_REVIEW_MASTER_ROADMAP.md:1221` records an executed staging run of the flow (phone `resume` 200 → laptop `claim` → steps 1-5 → expiry at `attempts/current`). Those suites are real contract tests; the defect they hit was a real one, fixed in `ca8f76d`. |

Line numbers for the withdrawn claims were also wrong: `DEVICE_ID_FILE` /
`PAIRING_STATE_FILE` are at `server.py:2580` / `:2600`, not `127-128`, and
`reconcile_pairing_identity` is at `:5677`, not `10820`.

**Scope actually implemented below: one finding, S5-1.**

---

## 1. Finding S5-1 — a corrupted laptop device id is trusted instead of reconciled

**Claim**: `get_or_create_device_id()` returns any non-empty `.device_id` value
without checking it is a device identity, so a corrupted file is presented to the
online backend as this laptop's id. The safe behaviour already exists one function
away, on the renewal path only.

**Evidence**:

- `server.py:5745-5779` — `get_or_create_device_id()` reads the file and returns
  the value if it is merely truthy:

  ```python
  existing = _read_secret(DEVICE_ID_FILE)
  if existing:
      return existing
  ```

  The reconciliation branch below it is therefore unreachable for a corrupted
  file, because a corrupted file is truthy.
- `server.py:5781-5797` — `get_persisted_device_id()`, used by the renewal and
  status paths, requires `existing.startswith("laptop-")` and returns `None`
  otherwise. The two functions disagree about the same bytes.
- `test_local_renewal.py:261-270` — `test_06_corrupted_device_identity_fails_safely`
  proves the renewal path fails closed (404) for
  `"garbage-not-laptop-prefix"`. That test passes today **because it exercises
  `get_persisted_device_id`, not `get_or_create_device_id`.**
- The other thirteen call sites use `get_or_create_device_id()` and do **not**
  have that protection: `server.py:3600` (restart notice), `:5877`
  (reactivate — does handle `""` with 503 `laptop_identity_missing`), `:6056`
  (registration), `:7529`, `:10770`, `:10829`, `:10861`, `:12063`, `:12281`
  (relay), and `:1720` / `:4205` via the persisted accessor.
- Backend side: `register_device` (`online_backend.py:4643`) logs and stores the
  `device_id` it receives. It does not reject a malformed value, so a corrupted
  local identity can create a device row keyed by garbage — consuming a Basic
  laptop slot with an id that no reconciliation can ever match.
- Call sites already treat `""` as a handled outcome: `:3600` returns early,
  `:5877` raises 503 `laptop_identity_missing`, `:6056` sets
  `_last_registration_failure = "laptop_identity_missing"`. The empty string is
  the established "identity not confirmable" contract (`test_pairing_identity.py:355`).

**What breaks if its behaviour changes**: nothing that relied on garbage. The only
observable change is that a corrupted file no longer short-circuits. Callers that
already handle `""` now receive it instead of a value the backend would reject or
store. No signature changes.

**Who calls it** (grep `get_or_create_device_id|get_persisted_device_id`): 24
matches, listed above; covered by `test_pairing_identity.py`,
`test_local_renewal.py`, `test_server_restart.py`, `test_system_status.py`.

**Trust domain**: local-only laptop code plus client-facing backend calls under
`get_current_user`. This change adds a local precondition; it moves no check to a
weaker domain.

---

## 2. Design — smallest change that removes the harm

One predicate, applied in both accessors:

1. Add `_is_device_identity(value) -> bool` returning `isinstance(value, str)`
   plus a `laptop-` prefix plus a **non-empty suffix**. The prefix is the
   predicate `get_persisted_device_id()` already applied inline, so no identity
   valid today becomes invalid. The suffix requirement was added after
   verification: a bare `laptop-` is corruption, and letting the laptop keep
   presenting it would mean the server's S5-2 check rejects registration
   forever instead of reconciling. The charset is deliberately not checked
   locally; the backend decides what may be stored, and legacy ids must stay
   readable here.
2. `get_or_create_device_id()` trusts the persisted value only when
   `_is_device_identity(existing)`. When the file is present but corrupt, log one
   warning and fall through to the existing `reconcile_pairing_identity()`
   branch, which recovers the real token from unambiguous local DB state.
3. If reconciliation cannot establish an identity and pairing evidence exists,
   the existing refusal returns `""` (unchanged).
4. If there is no pairing evidence at all, the existing mint path creates a fresh
   `laptop-<8 hex>` id (unchanged) — a corrupt file is not a usable identity, and
   this matches `test_03_unpaired_install_still_mints`.
5. `get_persisted_device_id()` uses the same predicate. Behaviour identical.

**Rejected larger option for S5-1**: validating the id server-side in
`register_device` instead of repairing the laptop. Rejected as the *first* fix
because it turns a silent local corruption into a hard failure without a repair
path; the laptop should not send garbage in the first place. It was implemented
separately afterwards as defence in depth — see §6, S5-2.

**Rejected option**: tightening `_is_device_identity` to `laptop-` + 8 lowercase
hex. Rejected: live identities and the existing suites use non-hex suffixes
(`laptop-recovered1`, `laptop-known0001`, `laptop-abc12345`), so tightening would
declare valid identities corrupt and force re-pairing.

---

## 3. Why this does not weaken security

- It only ever **withholds** a value from being used as an identity; it never
  accepts a value the current code rejects.
- Recovery still comes only from `reconcile_pairing_identity()`, which requires
  exactly one active device row with an unexpired local session and refuses to
  guess among several (`server.py:5677-5743`).
- No credential, token or secret is added, logged or moved. The warning logs the
  file path, never its contents.
- `RELAY_SERVER_SECRET` and every relay/recovery endpoint are untouched.

---

## 4. Risk

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| A pre-existing install holds a legacy id that does not start with `laptop-` | Low — all minting is `laptop-<hex>` at `server.py:5776`, and both suites already use that prefix | That install reconciles or refuses instead of sending a backend-rejected id | Reconciliation restores it when local state proves it; otherwise registration reports `laptop_identity_missing` instead of storing garbage |
| Corrupt file plus ambiguous local evidence | Low | `""` returned, pairing blocked until re-pair | Same outcome as the renewal path today (404), now consistent across callers |

---

## 5. Verification

Runs here, no database, no network, no server startup (fake connections, per
AGENTS.md §7):

```bash
python -m unittest test_pairing_identity -v
python -m unittest test_local_renewal -v
```

New regression tests in `test_pairing_identity.py`,
`test_corrupted_device_identity_is_reconciled_not_returned` and
`test_corrupted_identity_without_evidence_mints_a_valid_id`, each run once for
`garbage-not-laptop-prefix` and once for a bare `laptop-`:

- corrupt `.device_id` + exactly one live pairing → the real `laptop-…` token is
  returned and written back; the corrupt value is never returned;
- corrupt `.device_id` + no pairing evidence → a fresh `laptop-…` id is minted;
  the corrupt value is never returned.

**Both fixes were mutation-checked.** Against a temp copy with the old local
predicate restored, both identity tests fail (four failing subcases); with
`_normalize_device_id` reduced to `return candidate`, both id-validation tests
fail with `HTTPException not raised`. The repository was untouched by those
runs and the temp copy was removed.

**What is in the repository and what is only local**: `test_pairing_identity.py`
and `test_device_account_lifecycle.py` are tracked, so their regression tests are
reproducible from this commit alone — the staged tree was extracted on its own
(`git checkout-index`) and those two modules were run there, without the Stage 4
working-tree edits. `test_local_renewal.py`, `test_system_status.py`,
`test_server_restart.py` and `test_relay_session_lifecycle.py` are untracked local
suites (like ten other `test_*.py` files in this checkout); they were run here and
passed, but a reader of this commit cannot run them until they are committed, so
they are cited as local evidence only.

**Not runnable here**: PostgreSQL, staging, a Chinese/Windows DPAPI round-trip on
another machine, a real phone/laptop pairing. Migration status is unchanged by
this fix — no migration is needed, so `verify_bundle_vs_head.py` is unaffected.

**Follow-up now implemented**: server-side `device_id` format validation in
`register_device` (§6, S5-2).

---

## 6. Finding S5-2 — the backend stored any string as a device identity

**Claim**: `POST /api/v1/devices/register` wrote whatever `device_id` it was
sent into `devices.device_id` (`TEXT UNIQUE NOT NULL`, `online_backend.py:920`),
so even with the laptop repaired a malformed id from any client could create a
row — and, for a laptop, consume the Basic one-laptop slot — under an id no
reconciliation can match.

**Evidence**: `DeviceRegister` declares `device_id: str` with no constraint
(`online_backend.py:1446-1455`); `register_device` (`:4643`) validated only
the client-declared `device_type` before the upsert. Neither known client sends
anything else: laptops mint `laptop-<8 hex>` (`server.py`
`get_or_create_device_id`), phones `phone-<base36>` (`relay_service.dart:566`).

**Who calls it**: the laptop's `register_with_online_backend`
(`server.py:6056`) and the phone's `_ensurePhoneDeviceId`. Covered by
`test_device_account_lifecycle.py` (fake cursor, no DB).

**Trust domain**: client-facing, `get_current_user`. The new check is a local
input precondition in the same domain; it moves no authorization.

**Design**: `_normalize_device_id()` beside `_normalize_device_type()`. Accepts
only `laptop-` or `phone-` followed by 1+ ASCII alphanumeric characters, total
length ≤ 64; otherwise 400 with a plain detail. Called before `get_db()`, so a
rejected request performs no database work. The prefix is **not** required to
match `device_type`, because the class is decided by that separately validated
field and no client sends a mismatched pair — requiring the match would add
breakage without adding a check.

**Why this does not weaken security**: it only refuses inputs that currently
produce a device row. Every id either client can mint still passes, and no
existing row is touched. `_normalize_device_type` and the Basic limit logic are
unchanged.

**Rejected alternative**: rejecting on `device_type`/prefix mismatch. Rejected:
strictly more breakage for no authorization benefit.

**Verification**: three new tests in `test_device_account_lifecycle.py` — a
corrupted id returns 400 with an empty SQL log (no connection opened), a table
of malformed ids (empty suffix, empty prefix, spaces, over-length,
underscores, a database URL) each returns 400, and `phone-1a2b3c4d` still
registers and commits. `test_device_account_lifecycle` **25 passed**;
`test_recovery_state_machine` + `test_relay_session_lifecycle` **41 passed**.

---

## 7. Register discipline

- W-F1, W-F2, W-F2-schema, W-F3: **withdrawn before implementation**; no code
  written. Evidence in §0.
- S5-1: closed by the change to `get_or_create_device_id()` /
  `get_persisted_device_id()` plus two regression tests in
  `test_pairing_identity.py` (35 passed; both new tests fail against the old
  predicate).
- S5-2: closed by `_normalize_device_id()` in `register_device` plus three
  regression tests in `test_device_account_lifecycle.py` (25 passed; all three
  fail against an unvalidated id).
- Committed as one commit, `fix(identity): …`, carrying only the Stage 5 hunks:
  the Stage 4 working-tree edits in `server.py` and `online_backend.py` stay
  uncommitted.
- Stage 5 remains an investigation under the master roadmap
  (`SECURITY_REVIEW_MASTER_ROADMAP.md:67-71`); this document does not mark the
  stage complete.
