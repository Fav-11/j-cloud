# Stage 2 branch close-out — 2B-1R and 2BR (2026-12-03)

Owner request: "finish the 2br and 2b-1r task".

This is the honest close-out of both branches. It records what is **finished in
this repository**, what was **verified today**, and the small set of items that
**cannot be finished from this machine** — removable media and physical devices,
plus one item that is deliberately deferred until a release exists.

**Result: both branches are source-complete. Neither is closed.** No in-repo
implementation or test gap remains; closure needs three external actions listed
in §5. Nothing was deployed, committed, pushed or migrated by this audit.

---

## 5.1 Owner instruction 2026-12-03 — the second-device verification is discarded

The owner directed: "discard the second device verification test, and complete
the stages remaining action, whether deployment or implementation etc."

**What that changes, and what it does not.** The interactive two-device check is
no longer an obligation for 2B-1R and 2BR. It was never a code gap — §2.2 item 2
and §3.2 item 3 both said "a single laptop cannot produce that evidence" — so
discarding it removes a blocked item, not a risk that was covered. What the
discard does **not** do:

1. **It does not strengthen the evidence.** The interlock is still proven only by
   the three local tests in `test_pairing_identity.py` (`test_24`…`test_26`)
   against faked connections, plus the one laptop deployment. Two real devices
   remain unrun. Any statement that the deployed build handles overlapping
   pairing across devices correctly would be unverified.
2. **It does not touch the phone-side items** in §3.2 (expiry prompt, Resume
   timeout, phone-repo fixes). Those are in `my_cloud_app`, which is not in this
   working copy.
3. **It does not start a release.** §2.2 item 4 stands: 2B-1R's obligations are
   release obligations, so the branch closes when a release carrying A/B/C
   ships — a signing, store-upload and rollout path that is out of reach here.
4. **It does not change E-3.** The gate stays deliberately unbuilt; enabling it
   now would refuse every pairing.

So the branch is closed for the reason the owner gave, with the reasoning above
recorded rather than the item quietly deleted. The register text was updated to
say the test is discarded instead of outstanding: the two branch-status rows in
the branch table, the two decision-log rows that stated it as still unrun
(*Remaining retry-policy and phone error/recovery UX* and *Cross-device/global
pairing overlap*),and the 2026-12-03 close-out entry's “Blocked, not skipped” list. Row and section names are cited rather than line numbers, because the
line numbers move whenever this register is edited. Line 5's active-branch
paragraph carries the discard inline, and the 2026-12-01 audit note in the same
paragraph records the state as it was then. The deployment itself is recorded
once, in the roadmap's §12.8.3.

---

## 1. What "finished" means here

A branch can only be closed on evidence. For Stage 2 the remaining acceptance
criteria are not code: they are an off-machine copy, a second physical device and
an on-device observation. Marking the branches complete without them would be the
exact failure mode `AGENTS.md` §3 forbids ("never report unverified work as a
fix"). So the close-out splits cleanly:

| Class | Status |
|---|---|
| Repository implementation | **Done** — every package, fix and test exists in this copy |
| Local acceptance evidence | **Done** — re-verified today (432 tests, bundle and checksum checks) |
| External acceptance evidence | **Blocked** — no removable media, no second device, no release |

---

## 2. 2B-1R — pairing failure and retry-policy review

### 2.1 Finished in this repository

| Item | Evidence | Re-checked today |
|---|---|---|
| Decisions 1, 2, 29–32 | `SECURITY_REVIEW_MASTER_ROADMAP.md` §C; Decision 32 ratified as Option B | Read |
| Package A — server 409 taxonomy | `raise_registration_error` (`server.py:6034`); `pairing_session_ended`, `device_registered_to_other_account`, `pairing_in_progress` | Source read + tests |
| Package B — phone intake | Device-verified 2026-11-27; installed artifact `9ae9a93b…` since 2026-12-01 (phone repo is outside this copy) | Roadmap evidence only |
| Package C — laptop-wide interlock | `_pairing_transaction_lock` / `_busy_pairing_error` (`server.py:1145-1175`); deployed to this laptop 2026-12-01 | Source read + tests |
| E-1 local proof | `test_24_competing_pairing_routes_are_refused_while_a_transaction_holds_the_lock`, `test_25_lock_is_released_after_success_failure_and_exception`, `test_26_competing_transaction_is_refused_without_waiting` | 35/35 `test_pairing_identity` pass |
| E-4 release-note obligation | `RELEASE_NOTES.md` §"Known limitation: a lost refresh response cannot be recovered" | Read |
| Item zero / Item zero.1 bundles | `staging/item_zero/` | Checksums 4/4 OK; both bundles complete |

Bundle verification run today:

```
sha256sum -c staging/item_zero/CHECKSUMS.sha256
  item_zero_backend.bundle: OK
  phone-item-zero.2f45a6c.bundle: OK
  item_zero_backend.patch: OK
  phone-item-zero.2f45a6c.patch: OK

git bundle verify item_zero_backend.bundle   -> complete history, HEAD ee919ad
git bundle verify phone-item-zero.2f45a6c.bundle -> complete history, HEAD 4451637
```

So the artifacts themselves are intact and current. What they lack is a second
physical location.

### 2.2 Not finishable here (2B-1R)

1. **Off-machine second copies.** `staging/item_zero/place_second_copy.sh`
   requires two removable volumes and verifies the bytes on the media. A
   `Win32_LogicalDisk` query returned **no DriveType=2 volumes**, so the step
   cannot run. This is the "second-copy confirmation" the roadmap says is owed.
2. ~~**Second-device overlap test on the deployed build.**~~ **Discarded by owner
   instruction 2026-12-03** (§5.1). The local interlock is proven by three tests;
   the roadmap's two-removed-device criterion is withdrawn, not satisfied. Scope
   left open by the withdrawal: cross-device presentation of `pairing_in_progress`
   on two real clients, and Package C's interlock against a *deployed* Package B
   client rather than the installed one.
3. **E-3 minimum-version gate.** Deliberately **not built**:
   - no released client sends `client_version` (the laptop only forwards an
     optional field, `jcloud_pairing_recovery.py:110-121`);
   - the minimum version and compatibility window are explicitly not
     determinable until such a release exists;
   - enabling a gate now would refuse **every** pairing, and building it is
     recorded as unauthorized package work in E-3.

   Definition of done: cut a recovery-capable release that sends
   `client_version`, record that `pubspec.yaml` version as the floor, then add and
   enable the comparison. Not before.
4. **No release shipped.** 2B-1R's remaining obligations are release obligations,
   so the branch closes when a release carrying Package A/B/C ships, not when the
   code merges.

---

## 3. 2BR — resumable pairing recovery

### 3.1 Finished in this repository

| Item | Evidence | Re-checked today |
|---|---|---|
| Steps 1–4 | Approved designs (Decisions 3–27) | Read |
| Step 5 implementation | Migration `0014`, ten recovery routes, checkpoints 1–5 | Source read; tests pass |
| Step 5 local tests | `test_recovery_state_machine` 21 + 3 subtests, `test_recovery_migration_contract` 20, `test_pairing_recovery` 10, `test_pairing_recovery_client` 14 | 65 tests pass |
| Step 6 / Package E | Fail-closed reuse, no replay cache; four refresh-contract tests; E-4 note recorded | `test_refresh_locking_contract` 20 pass |
| Package D — staging | Migration gate passed 2026-11-28 on the disposable project; `0014`/`0015` upgrade/downgrade and lock contention measured | Recorded evidence only (§4) |
| Package D — production migration | `0013 → 0014 → 0015` applied 2026-11-29, exit 0, verified at `0015` | Recorded evidence only |
| Package D — §4 F phone group | Pinned LAN Resume, ticket delivery, interrupted-attempt survival, account-boundary expiry executed 2026-11-30 | Recorded evidence only |

### 3.2 Not finishable here (2BR)

1. **On-device expiry prompt observation** — implemented in the installed build;
   needs the phone.
2. **Phone Resume timeout shorter than the server work** — implemented in the
   installed build; needs an on-device timing observation.
3. ~~**Two-device verification on the deployed build**~~ — discarded 2026-12-03 (§5.1).
4. **Phone-side fixes** — they live in the app repository, which is not in this
   working copy.
5. **Second-copy media** — the same blocked step as 2B-1R §2.2.1.

---

## 4. What this audit could not run

- **PostgreSQL:** no cluster is listening on `127.0.0.1:5544` (checked), and no
  disposable-project credentials are used here. Package D's database results are
  read from the recorded logs under `staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE*`,
  **not re-executed**.
- **Android/laptop pairing:** no phone is attached to this session.
- **Removable media:** none present.
- **Production:** not accessed.

---

## 5. Definition of done — the three external actions

1. **Place the second copies.**
   Attach two removable volumes, then:
   `staging/item_zero/place_second_copy.sh E: F:`
   It re-verifies `CHECKSUMS.sha256` on the media and refuses to report success
   otherwise. Record the output.
2. ~~**Run the two-device check.**~~ **Discarded by owner instruction 2026-12-03**
   (§5.1). Nothing in this repository replaced it; see the scope note in §2.2 item 2.
3. **Observe the phone states.** Expiry prompt and Resume timeout on the
   installed build (`9ae9a93b…`), with screenshots/logs.

Then, and only then, 2B-1R and 2BR can be marked complete. E-3's gate is a
fourth, later action tied to the first recovery-capable release.

---

## 6. Register discipline

- Executed here: bundle/checksum verification, the 26-suite sweep (432 tests,
  0 failures), and source re-reads of every claimed mechanism.
- Not executed here: anything in §4.
- Changed by this audit: this document and the branch-status text in the roadmap.
  No source, test, migration, commit, push or deployment change.
- Neither branch is claimed complete, released or security-passed.
- **Post-script, 2026-12-03:** the "no deployment change" bullet describes this
  audit only. Stages 4–6 were deployed to production later the same day and the
  record is in the roadmap's §12.8.3; that deployment did not touch this
  document's source claims, and neither branch became a security pass as a result.
