# J-CLOUD SECURITY REVIEW — MASTER ROADMAP AND BRANCH TRACKER

**Last updated:** 2026-11-30  
**Master stage:** Stage 2 — Pairing transaction safety and credential consistency  
**Active branches:** 2B-1R (design decisions complete; implementation and independent verification authorized by the owner on 2026-11-30, not yet performed) and 2BR (Recovery Step 5 local implementation; Checkpoints 1–5 complete locally; deployment-blocking verification outstanding) **2026-12-01:** the laptop build that carries Package A's contract, Package C's interlock and Package E's verified refresh behavior is installed and running on this machine (`DESKTOP-D20BPCT`). That is one laptop deployment: no release, push, tag, store upload or rollout step was executed. **2026-12-01 (later):** a branch-gate audit closed 2B-1R's release-notes gate (`RELEASE_NOTES.md`), confirmed both Item zero bundles are current, found Package B already installed on the phone with the three phone-app fixes inside the installed build, and left only the physical second copy and the interactive two-device verification outstanding.  
**Owner authorization 2026-11-30:** every implementation and verification block outstanding on both active branches is granted; see the dated authorization block under "Implementation readiness". Deployment, production migration, production access, production accounts or traffic, commit, push, tag, release, signing change and store upload remain unauthorized, and Stages 3–6 remain unauthorized.
**Implementation authorized by this document:** Recovery Step 5 local implementation and testing only, under the approved checkpoints; no deployment, production migration, commit, or push. The 2026-11-25 design closeout authorizes documentation only, not implementation.

This is the single continuity reference for the six-stage security review. Read it before beginning any security-review stage, branch, interview, implementation, or follow-up. Branch completion never implies completion of its parent master stage.

## Evidence and reconstruction notice

No existing project document containing the original six-stage security roadmap was found. The documents inspected were `TRIAL_AUDIT.md`, `TRIAL_ROLLOUT.md` (tracked documentation inventory), `EMAIL_VERIFICATION_ROLLOUT.md`, `RELAY_PORT443_MIGRATION_REPORT.md`, `RELAY_PORT443_PHASE01_REPORT.md`, `RELAY_RELIABILITY_REPORT.md`, `MIGRATIONS.txt`, and the tracked-documentation inventory. Their stage/phase labels concern trial or relay work, not this master security review.

Therefore:

- The six master stages below are **reconstructed from the user-supplied roadmap**, not represented as wording recovered verbatim from a project file.
- Stage and branch completion marked **reported** comes from prior AI/user-supplied reports. It is not independently verified test evidence.
- Source behavior described as **verified in the 2B-1R review** was directly inspected in `server.py`, `online_backend.py`, and the Flutter pairing flow during that read-only review. Tests were not rerun for this documentation task.
- Existing trial, relay, migration, account-deletion, or identity-related code/documentation does not by itself prove Master Stages 3, 4, or 5 complete.

## A. Original master roadmap

### Stage 1 — Revoked-device transfer authorization

**Status: Completed — reported, not independently verified.**

Investigate and address unauthorized transfer of a revoked or inactive device between accounts, pairing authorization weaknesses, device-session invalidation, unrelated-session preservation, and failure handling when pairing-state persistence fails.

Do not reopen or modify casually. New evidence and explicit approval are required before expanding another branch into Stage 1.

### Stage 2 — Pairing transaction safety and credential consistency

**Status: Active — multiple branches unfinished.**

Investigate reliability, security, concurrency, recovery, and consistency of the laptop pairing transaction, including:

- Pairing workflow and online device registration.
- Online credential issuance and rotation.
- Local ownership changes and local session creation.
- Failure handling and concurrent pairing requests.
- Token-refresh synchronization.
- Safe recovery from partial completion.

Stage 2 remains active until its approved branches and unresolved findings are reconciled. Passing one branch does not complete Stage 2.

### Stage 3 — Basic-plan device-limit enforcement

**Status: Active — investigation complete 2026-12-01; the owner decided E-6 the same session (Option A plus C's notification); the remediation is now written in source (2026-12-01) but is NOT applied, NOT tested against a real PostgreSQL instance and NOT verified against a real account.**

Investigate whether Basic-plan limits are enforced correctly, device types are counted as intended, phones and laptops are incorrectly counted against the same limit, and enforcement is consistent across relevant endpoints.

**2026-12-01 — investigation complete, source-level only.** Written up in `STAGE3_DEVICE_LIMIT_FINDINGS.md`. Answers to the stage's own questions: the count is correct and consistently enforced across every path that can activate a device (`register_device`, `reactivate_device`), but the rule it enforces is "at most one active `devices` row per account", not "at most one active laptop" — `devices` has no type/role column anywhere in the schema, and the count query has no type filter. The phone does create a `devices` row (`my_cloud_app/lib/services/relay_service.dart:_ensurePhoneDeviceId`), so phones and laptops share the limit. A paid Basic account holds no phone row today only because relay setup is Premium/trial-gated; a row created during Premium or trial survives into Basic because `_apply_paystack_entitlement` writes only subscription columns and never touches `devices`. Consequence: such an account's laptop is refused 403 on registration and reactivation with the message "Basic plan supports one active laptop only. Remove your old laptop…", and the row the user must remove is the phone's, named by an unpredictable `phone-<base36>` id. **No source change was made, no PostgreSQL instance, staging database, real account or deployed build was exercised, and no Stage 3 finding may be reported as fixed** until the owner decides the device-type rule under E-6. Stage 2 branches are unaffected by this entry.

### Stage 4 — Relay revocation and account-deletion lifecycle

**Status: Not started under this master security review.**

Investigate relay authorization, relay session/token revocation, account deletion, device removal, and whether deleted accounts leave relay access or related authorization state behind.

Prior relay transport/reliability reports are related background, not completion evidence for this stage.

### Stage 5 — Device identity persistence and recovery

**Status: Not started under this master security review.**

Investigate laptop identity persistence, missing or corrupted identity information, session expiration, device reactivation, identity recovery behavior, and safe recovery without compromising account ownership or device security.

### Stage 6 — Final security regression and integration review

**Status: Not started. Final stage; must not be skipped.**

After the preceding stages and approved branches are complete, review:

- Cross-stage interactions and regression testing.
- Authentication and authorization boundaries.
- Account deletion and revocation.
- Device identity and ownership.
- Pairing and credential consistency.
- Relay security.
- Subscription/device-limit enforcement.
- Partial failures and recovery.
- Outstanding risks.
- Implemented fixes against the original findings.

## B. Branch tree and statuses

```text
MASTER SECURITY ROADMAP
├─ Stage 1 — Revoked-device transfer authorization
│  └─ Investigation and remediation
│     Status: Completed — reported, not independently verified
│
├─ Stage 2 — Pairing transaction safety and credential consistency [ACTIVE]
│  ├─ 2A — Read-only pairing transaction investigation
│  │  Status: Completed — reported, not independently verified
│  │
│  ├─ 2B-1 — Concurrent same-session pairing protection
│  │  Status: Completed — reported, not independently verified
│  │
│  ├─ 2B-1R — Pairing failure and retry-policy review
│  │  Status: Design decisions complete; implementation and independent verification authorized 2026-11-30 and not yet performed; branch not complete
│  │  ├─ Decision 1: Safe early retry — decided
│  │  ├─ Decision 2: Preferred partial-failure direction — selected resumable recovery
│  │  ├─ Decision 29: No automatic same-code retry after HTTP responses — decided; Topics 1 and 4 closed
│  │  ├─ Decision 30: Flutter does not recognize pairing_in_progress — factual finding
│  │  ├─ Decision 31: Initial-pairing 409 classification and in-progress presentation — technically selected; Topics 2 and 5 closed
│  │  └─ Decision 32: Laptop-wide single pairing transaction — recommended; owner ratification required
│  │
│  └─ 2BR — Resumable pairing recovery design [OPENED BY DECISION 2]
│     Status: Recovery Steps 1–4 approved; Steps 5 and 6 locally implemented; deployment-blocking verification outstanding
│     ├─ Recovery Step 1 — Define recovery behavior [COMPLETE — USER-APPROVED DESIGN]
│     ├─ Recovery Step 2 — Recovery persistence [COMPLETE — USER-APPROVED DESIGN, DECISIONS 10–13]
│     ├─ Recovery Step 3 — Invalid/untrusted recovery information [COMPLETE — USER-APPROVED DESIGN, DECISIONS 15–18]
│     ├─ Recovery Step 4 — Architecture and security boundaries [COMPLETE — USER-APPROVED, DECISIONS 20–26]
│     ├─ Recovery Step 5 — Implementation and testing [LOCALLY COMPLETE AT CHECKPOINTS 1–5; IMPLEMENTATION AND VERIFICATION AUTHORIZED 2026-11-30, NOT YET PERFORMED; DEPLOYMENT-BLOCKING VERIFICATION UNEXECUTED; NO DEPLOYMENT AUTHORIZED]
│     └─ Recovery Step 6 — Credential synchronization [LOCALLY COMPLETE — PACKAGE E, E-4 OPTION B; VERIFICATION AUTHORIZED 2026-11-30, NOT YET PERFORMED; NO DEPLOYMENT AUTHORIZED]
│
├─ Stage 3 — Basic-plan device-limit enforcement [ACTIVE — INVESTIGATION COMPLETE 2026-12-01; E-6 DECIDED BY THE OWNER 2026-12-01 (OPTION A + C'S NOTIFICATION); REMEDIATION WRITTEN IN SOURCE 2026-12-01 — MIGRATIONS 0016 AND 0017 WRITTEN BUT NOT APPLIED, COUNT SCOPED TO LAPTOPS, TYPE EXPOSED, NOTIFICATION ADDED; NO POSTGRESQL, STAGING OR PRODUCTION VERIFICATION, NO DEPLOYMENT, NO COMMIT; F1, F1-B, F2 AND F3 REMAIN OPEN AND MAY NOT BE REPORTED AS FIXED]
├─ Stage 4 — Relay revocation and account-deletion lifecycle [NOT STARTED]
├─ Stage 5 — Device identity persistence and recovery [NOT STARTED]
└─ Stage 6 — Final security regression and integration review [NOT STARTED]
```

### Stage 1 reported remediation

Reported protections:

- Default-deny account transfer behavior.
- Internal authorization for legitimate full pairing.
- Client-supplied JSON cannot forge transfer authorization.
- Device-scoped session invalidation during authorized transfer.
- Unrelated device sessions remain preserved.
- Pairing-state persistence failure prevents a new local session.
- Active foreign-device ownership remains protected.

Focused and broader tests were reported passing. This task did not rerun them.

### Branch 2A reported investigation

Reported complete and read-only. It covered pairing-session lifecycle, concurrency/replay, pairing/token-refresh races, global credential handling, token persistence, backend device-session creation, refresh rotation, partial failure, lost-response/idempotency gaps, and test coverage. No implementation was performed by that investigation.

### Branch 2B-1 reported implementation

Reported behavior:

- Atomic per-session claim.
- Same-session competitor receives HTTP 409 `pairing_in_progress` and cannot enter the transaction.
- Exception-safe and session-ID-scoped claim cleanup.
- Expiry enforcement.
- Successful pairing consumes the session.
- Deterministic controlled concurrency tests.

Reported results, not independently verified here:

- `test_pairing_identity.py`: 19 passed.
- Related required suites: 49 passed.
- Broader isolated tests: 184 passed.
- Reported unique total: 238 passed.

### Branch 2B-1R — retry-policy review

**Status: Design decisions complete; implementation and independent verification outstanding. Branch not complete.**

**SUPERSEDED 2026-11-30 — this design-only status no longer describes the authorization position.** The owner granted every implementation and verification block on this branch (see "Owner authorization 2026-11-30 — implementation and verification on both active Stage 2 branches" under Implementation readiness). The status above is retained as history; implementation and independent verification of the selected corrections are now authorized but not performed, so the branch is still not complete.

The read-only source review is complete. Decision 1 is made. Decision 2 selected resumable recovery as the preferred long-term direction and opened 2BR. Decisions 29–31 close all five retry-policy topics at design level. Decision 32 records the laptop-wide overlap recommendation, but it requires owner ratification and is not implemented.

Topic status:

- **CLOSED — Decision 29:** no automatic same-code retry after an HTTP response. Decision 1's positive-proof boundary remains for any user-initiated consideration.
- **CLOSED — Decision 31:** the phone's initial-pairing `pairing_in_progress` presentation and the code-driven 409 taxonomy.
- **CLOSED — Decision 7 and Decision 31:** partial completion is never presented as success or rollback and a busy pairing is not a completion claim.
- **CLOSED — Decision 29:** final same-code retry rules, without broadening the prohibition to every possible user-initiated same-code consideration.
- **CLOSED — Decisions 30–31:** the missing `pairing_in_progress` recognition and stale-code UI disposition are recorded with source evidence and a selected correction.

Do not ask the user to repeat Decisions 1 or 2. The branch stays open until the selected corrections are implemented and independently verified under separate authorization.

### Branch 2BR — resumable pairing recovery design

**Status: Recovery Steps 1–4 are user-approved designs. Step 4 was approved by Decision 27, including that offline cancellation cannot be reported as successful and that a stale local copy must never offer or authorize Resume. Decision 27 also adds three binding plan requirements: idempotency cannot guarantee exactly-once execution across systems, laptop cancellation needs genuine authorization, and the authority boundaries must be preserved. Step 5 is authorized only to prepare a written implementation plan. Step 4 summary: account-authoritative state with a display-only laptop copy (Decision 20), an attempt-scoped phone secret (Decision 21), intent plus verified-completion records with an explicit unknown state (Decision 22), unknown resolution by verifying the intended result (Decision 23), a bounded credential-free account record (Decision 24), one active Resume plus step-scoped keys (Decision 25), and cancellation from the phone or the laptop (Decision 26). Step 3 approval included clarifications that online registration alone never proves pairing complete and that the local clock never has final authority over expiry. No implementation is approved.**

Goal: avoid blindly restarting or repeating a partially completed pairing transaction. Recovery should identify positively verified completed operations and continue only from a safe point.

1. **Recovery Step 1 — Define recovery behavior — COMPLETE, user-approved design.** Explicit phone Resume is required (Decision 3), limited to the original phone and same account (Decision 4). **Not now** preserves recovery; **Cancel pairing** ends recoverability without implying rollback (Decision 5). Limited read-only status checks may run automatically, but state-changing operations require another explicit Resume (Decision 6). The phone uses a minimal unfinished-pairing message (Decision 7). The laptop waits quietly without further work and shows a simple waiting status when its server interface is opened (Decision 8).
2. **Recovery Step 2 — Recovery persistence — COMPLETE, USER-APPROVED DESIGN (Decision 14).** Restart durability is decided: an interrupted attempt must survive server and Windows restarts, must never resume automatically, and must remain in the quiet waiting state until the original phone chooses Resume (Decision 10). Its lifetime is decided: roughly one day measured from the moment pairing was interrupted, never extended by restarts or retries (Decision 11). Only one waiting attempt may exist per laptop, and a new pairing replaces it only when that new attempt actually begins state-changing pairing work, with a plain warning and user confirmation (Decision 12). When an attempt ends by cancellation, expiry, completion, or replacement, its remembered information is erased promptly; expiry is also enforced whenever the information is read, and a failed deletion makes the record unusable rather than still valid (Decision 13). Storage mechanism, exact contents, and protection method are explicitly not decided and belong to later steps. Step 2 was approved as a design by Decision 14; implementation remains unapproved.
3. **Recovery Step 3 — Invalid or untrusted recovery information — COMPLETE, USER-APPROVED DESIGN (Decision 19).** Behaviour is decided for corrupted, incomplete, inconsistent, expired, or untrusted information. No storage mechanism or protection method is preselected. Decision 15 fixes the policy for unreadable or incomplete information: treat it as unusable, explain plainly, offer a fresh pairing, never salvage, and keep a diagnostic note. Decision 16 refuses readable records that name a different account or a device identity that does not match this laptop, explaining briefly and offering a fresh pairing rather than adopting the attempt. Decision 17 treats the online account as authoritative for online facts: continue only from confirmed progress, stop and require a fresh pairing when the account contradicts the remembered attempt, and never re-register automatically. Decision 18 makes the online account the authority for the attempt's age, with the local clock used only to avoid offering obviously stale recovery and never to override the account.
4. **Recovery Step 4 — Recovery architecture and security boundaries — COMPLETE, USER-APPROVED DESIGN (Decision 27).** Decides the placement of recovery logic and authority, account/device/attempt binding, expiry validation, per-operation progress verification, authorization, duplicate-operation prevention, integrity, cleanup, and reconciliation. No storage or architecture was preselected. Two clarifications bound this step: an online registration confirmation never proves the whole pairing completed, and the local clock never has final authority over expiry. Decision 20 places authority in the account with a display-only local copy. Decision 21 requires a dedicated attempt-scoped recovery secret held by the original phone and verified by the account. Decision 22 fixes per-operation progress confirmation as intent-before, verified-completion-after records, with "started but unconfirmed" treated as unknown. Decision 23 resolves an unknown step by verifying its intended result, acting only on proof and stopping when the result cannot be determined. The account-side record is bounded by Decision 24. Duplicate-operation prevention is decided by Decision 25 (one active Resume plus step-scoped keys), and cancellation is allowed from the original phone or a deliberate confirmed action at the laptop (Decision 26). Step 4 was approved as a design by Decision 27.
5. **Recovery Step 5 — Implementation and testing — PLAN READY FOR FINAL APPROVAL; NO CODE AUTHORIZED.** `RECOVERY_IMPLEMENTATION_PLAN.md` records the read-only investigation and the proposed implementation: new migration 0014, account endpoints, laptop recording and display changes, phone changes, tests, compatibility and regression risks, and explicit answers to Decision 27's three requirements. The 2026-11-21 revision records the approved phone-generated secret (Decision 21 amendment), corrects the step catalogue to the order the code actually executes, replaces the original six-step recovery model with per-operation intent/verification and exact compensation, and adds migration, testing, and rollout reviews. Decision 28 records Option A: the phone resumes over the local network through a pinned TLS connection. The plan adds a phone-side pending certificate pin established during the original check-code pairing (not trust-on-first-use), a LAN-only laptop resume endpoint, pinned read-only rediscovery, and exact row-ID correlation for refresh-token and local-session compensation. It does not propose a standalone refresh-session endpoint or a remote Resume transport. Implementation begins only after explicit final plan approval.
6. **Recovery Step 6 — Credential synchronization.** Address pairing/refresh synchronization and credential consistency in the context of the approved recovery design.

These six recovery steps are branch-level steps, not replacements for master Stages 1–6.

## C. User decision log

### Decision 1 — Safe early retry

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2B-1R.
- **Question:** When may a failed pairing attempt reuse the same code?
- **Options considered:** (A) fresh code after every failure; (B) same-code retry only for positively confirmed safe early failures; (C) same-code retry after every failure until expiry.
- **User choice:** **Option B.**
- **Approved boundary:** Same-code retry is allowed only for failures positively confirmed to occur before relevant device, ownership, credential, or local-session changes.
- **Consequences accepted:** Early confirmed failures can be less inconvenient, while unsafe replay remains prohibited.
- **Mandatory constraints:** Never infer safety merely from an error type/status. Timeouts, ambiguous network errors, and failures after a potentially successful operation are not safe early failures. Uncertainty requires conservative treatment.
- **Implementation status:** Not approved or started by this decision alone.

### Decision 2 — Preferred direction after partial pairing failure

- **Date:** 2026-11-21 (recorded from the user-supplied continuation history).
- **Master stage / branches:** Stage 2 / 2B-1R, opening 2BR.
- **Question:** What is the preferred long-term direction when online registration may have succeeded but pairing did not finish?
- **Options considered:** (A) require a fresh pairing session; (B) resume from the exact safely verified completion point; (C) repeat the entire transaction with the same code.
- **User choice:** **Option B — resumable recovery**, after questioning why it was not initially recommended.
- **Consequences accepted:** Explore a design that avoids blind restart and repeated harmful operations by tracking positively verified progress.
- **Limits of this decision:** It opens the recovery-design branch. It does not finalize every 2B-1R retry rule, choose persistence/storage/architecture, or approve implementation.
- **Next related decision:** Recovery Step 1, without abandoning the remaining 2B-1R interview.

### Decision 3 — Explicit user initiation of recovery

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 1.
- **Question:** When an interrupted pairing is positively confirmed safe to resume, what should start the remaining work?
- **Options considered:** (A) resume automatically when detected; (B) show an explicit phone **Resume pairing** button and wait; (C) require confirmation on both phone and laptop.
- **User choice:** **Option B — explicit Resume pairing on the phone.** Pairing must not continue automatically; the user controls when it resumes.
- **Consequences accepted:** One deliberate user action is required. If the user does not return and choose Resume, the interrupted attempt remains unfinished. The app must clearly distinguish resuming from starting again.
- **Mandatory constraints:** No further pairing work merely because recoverable state was detected. Resumption must continue only from positively verified progress, not blindly replay the transaction. This selects phone initiation rather than routine dual phone/laptop confirmation; account/device/attempt authorization remains a separate design boundary.
- **Implementation status:** Not approved or started. Recovery Step 1 remains in progress.

### Decision 4 — Only the original phone may resume

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 1.
- **Question:** May any phone signed into the same account resume an interrupted pairing, or only the phone that started it?
- **Options considered:** (A) any phone with the same account sign-in; (B) only the original phone signed into the same account.
- **User choice:** **Option B — only the original phone, signed into the same account, may resume.**
- **Consequences accepted:** Another phone cannot inherit the pending attempt using only the account sign-in. If the original phone is lost, replaced, or loses its app identity, recovery is unavailable and a fresh fully verified pairing is needed.
- **Mandatory constraints:** Bind recovery to the original phone, account, laptop, and attempt. A different account can never take over recovery. Preserve the phone identity across ordinary app updates; the detailed proof mechanism and expiry remain for later design.
- **Implementation status:** Not approved or started. Recovery Step 1 remains in progress.

### Decision 5 — Separate “Not now” from “Cancel pairing”

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 1.
- **Question:** What should happen when the user leaves a recoverable pairing without choosing Resume?
- **Options considered:** (A) provide both **Not now** and **Cancel pairing**; (B) always preserve the attempt when leaving with no explicit cancel; (C) cancel automatically whenever the user leaves.
- **User choice:** **Option A — provide both Not now and Cancel pairing.**
- **Consequences accepted:** **Not now** preserves the recovery opportunity for later without further pairing work. **Cancel pairing** deliberately ends the ability to resume that attempt. The two choices must be explained clearly.
- **Mandatory constraints:** Leaving or closing the screen is not cancellation. Cancellation does not claim to undo already completed online/local changes; cleanup or reconciliation remains a later design concern. Recovery-time limits are not decided here.
- **Implementation status:** Not approved or started. Recovery Step 1 remains in progress.

### Decision 6 — Automatic status checks only

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 1.
- **Question:** After the user taps Resume and the connection fails again, what may J-Cloud retry automatically?
- **Options considered:** (A) stop all activity and require another explicit tap before checking; (B) allow limited read-only status checks but require explicit Resume before any state-changing operation; (C) automatically retry the remaining pairing operation.
- **User choice:** **Option B — limited automatic status checks, with another explicit Resume required before repeating any operation that changes state.**
- **Consequences accepted:** J-Cloud may check whether an interrupted step completed without asking each time. Actual registration, credential, ownership, session deletion, or session creation work cannot be repeated automatically.
- **Mandatory constraints:** Status checks must be read-only and tied to the original attempt. A confirmed success must not be repeated. An incomplete operation requires another explicit Resume; an uncertain outcome must never trigger an automatic state-changing retry. Exact check limits and mechanisms remain for later design.
- **Implementation status:** Not approved or started. Recovery Step 1 remains in progress.

### Decision 7 — Minimal recovery message

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 1.
- **Question:** What should the phone tell the user while recovery is waiting?
- **Options considered:** (A) a minimal message that pairing did not finish with a Resume action; (B) a short everyday explanation of partial completion and recovery states; (C) a detailed technical checklist.
- **User choice:** **Option A — minimal messaging.**
- **Consequences accepted:** The normal screen stays short and does not explain which setup steps may already have completed. The user receives less diagnostic context in exchange for simplicity.
- **Mandatory constraints:** Use an unfinished-pairing message such as “Pairing didn’t finish. Tap Resume pairing to continue.” Do not claim success, rollback, or that no earlier changes occurred. No detailed technical checklist is required on the normal recovery screen.
- **Implementation status:** Not approved or started. Recovery Step 1 remains in progress.

### Decision 8 — Laptop waits quietly

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 1.
- **Question:** What should the laptop do while waiting for the authorized phone to resume?
- **Options considered:** (A) wait quietly with a simple status when the server interface is opened; (B) show one non-blocking notification; (C) keep a visible prompt open until recovery ends.
- **User choice:** **Option A — wait quietly, with a simple status available when the laptop server is opened.**
- **Consequences accepted:** The laptop user may not notice the pending recovery unless they inspect the server interface. No new notification or persistent prompt is required.
- **Mandatory constraints:** No further pairing work while waiting. Do not require routine laptop confirmation. The old code prompt must not imply active progress. A status such as “Pairing interrupted — waiting for phone” may be shown on inspection. Restart persistence is not decided here.
- **Implementation status:** Not approved or started. Recovery Step 1 decisions are complete and await user review.

### Decision 9 — Step 1 approved; Step 2 authorized

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, transition from Recovery Step 1 to Step 2.
- **Question:** Does the Recovery Step 1 behavior summary accurately reflect the user's decisions, and may the Step 2 persistence interview begin?
- **Options considered:** Approve Step 1 and advance, or hold/revise the behavior design.
- **User choice:** **Approve the Step 1 behavior design and authorize Recovery Step 2.**
- **Consequences accepted:** Decisions 3–8 remain as recorded. Only Step 1 is marked complete; no parent stage or branch is thereby completed.
- **Mandatory constraints:** Preserve all decisions and roadmap history. Step 2 is design-only. Do not proceed to Step 3 until Step 2 is completed, summarized, and approved. No application, tests, production systems, or implementation changes.
- **Implementation status:** Not approved or started.

### Decision 10 — Unfinished pairing survives restarts

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 2 (persistence).
- **Question:** Should an interrupted, safely resumable pairing attempt survive a laptop server restart, or be forgotten when the laptop restarts?
- **Options considered:** (A) forget the attempt on restart, forcing a fresh pairing; (B) the laptop remembers the unfinished attempt across server and Windows restarts; (C) store nothing new and infer what happened from existing records after a restart.
- **User choice:** **Option B — the laptop must remember an interrupted pairing across server and Windows restarts.**
- **Consequences accepted:** A restart must not destroy the ability to recover from a partially completed pairing. Recovery remains available after restart, so the laptop keeps information about the unfinished attempt between restarts. Because the laptop can distinguish "never paired" from "partly paired" after a restart, the approved quiet waiting status remains meaningful across restarts.
- **Mandatory constraints:** A restart must never cause automatic resumption. The laptop stays in the quiet waiting state until the original phone explicitly chooses **Resume pairing**. Recovery information must be protected and must have a controlled lifetime. Durability does not create permission to repeat registration, credential, ownership, session deletion, or session creation work.
- **Explicitly not decided here:** Storage mechanism, exact stored contents, expiry period, and protection method. These belong to this step's remaining questions and to later steps (invalid/untrusted recovery state, architecture and security boundaries).
- **Implementation status:** Not approved or started.

### Decision 11 — Roughly one-day recovery lifetime

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 2 (persistence).
- **Question:** How long should an interrupted pairing remain resumable before a fresh pairing is required?
- **Options considered:** (A) under an hour; (B) roughly one day; (C) roughly one week; (D) no automatic expiry until cancel or successful pairing.
- **User choice:** **Option B — a moderate lifetime of roughly one day**, measured from the moment pairing was interrupted, never extended by restarts or retries.
- **Consequences accepted:** Recovery remains meaningful across ordinary interruptions, overnight restarts, and next-day returns, while unfinished pairing information still has a genuine limit. After the limit, the phone may no longer offer Resume and a fresh pairing is required. Attempts abandoned longer than a day cease to be recoverable without an explicit user decision to start over.
- **Mandatory constraints:** The lifetime clock starts when pairing is interrupted. Restarts, reopening the phone app, and repeated failed Resume attempts must not extend it. Only a genuinely new pairing attempt may create a new recovery window. Expiry must not be presented as rollback and must not by itself imply that partial changes were undone. A live limit does not replace verifying the current account/device situation before continuing.
- **Explicitly not decided here:** Exact duration value, storage mechanism, stored contents, protection method, and cleanup mechanics.
- **Implementation status:** Not approved or started.

### Decision 12 — One waiting attempt; a real new pairing replaces it

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 2 (persistence).
- **Question:** What should become of a remembered interrupted pairing when the user starts a new pairing attempt?
- **Options considered:** (A) one waiting attempt per laptop, replaced only when a new pairing actually begins, with a plain warning and confirmation; (B) allow the old attempt and a new pairing to coexist; (C) block new pairing until the waiting attempt is resolved or expires.
- **User choice:** **Option A — one waiting attempt per laptop, replaced only when a new pairing actually begins, with a plain warning and confirmation.**
- **Consequences accepted:** At most one remembered attempt may exist for a laptop, so the laptop never holds two competing descriptions of its unfinished business. Opening the pairing-code screen, or a new attempt that fails before any state-changing pairing work, must leave the older recovery intact. When a new pairing genuinely begins, the older attempt stops being resumable; this is a deliberate replacement, comparable to cancel, and must be communicated rather than silent.
- **Mandatory constraints:** Replacement requires a plain warning and user confirmation before the new attempt proceeds past the point where it would destroy the older recovery. Replacement does not claim that earlier partial changes were undone. The same rule prevents two phones or two attempts from competing. Exact warning wording and the precise technical boundary marking "actually begins" remain later design details.
- **Explicitly not decided here:** Storage mechanism, exact stored contents, protection method, disposal timing, warning wording, and the technical detection point for a new attempt beginning.
- **Implementation status:** Not approved or started.

### Decision 13 — Prompt erasure when an attempt ends

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 2 (persistence).
- **Question:** What should happen to the remembered recovery information when an attempt ends by cancellation, expiry, completion, or replacement?
- **Options considered:** (A) erase promptly when the attempt ends, with expiry enforced at read time and failed deletion treated as unusable; (B) mark it ended but retain it until the one-day limit; (C) retain ended records until a manual reset or the next pairing.
- **User choice:** **Option A — erase it promptly when the attempt ends**, with expiry also enforced whenever the information is read, and a failed deletion treated as "unusable" rather than "still valid."
- **Consequences accepted:** No dormant or resumable record survives the end of an attempt. A separate ordinary log entry may record that an attempt ended, but nothing resumable remains. If deletion fails, the record must not be offered for Resume. The one-day limit is checked on every read, not only by background cleanup, so a failed cleanup cannot leave an expired attempt usable.
- **Mandatory constraints:** Prompt erasure applies to cancellation, expiry, successful completion, and replacement by a new pairing. Erasure must not be presented as rollback of earlier changes. Failed deletion, unreadable records, or interrupted cleanup must lead to unusable status rather than continued validity. Handling of invalid or untrusted information in general remains Recovery Step 3.
- **Explicitly not decided here:** Storage mechanism, exact stored contents, protection method, cleanup mechanics, and log content.
- **Implementation status:** Not approved or started. Recovery Step 2 decisions await user review and approval.

### Decision 15 — Damaged or incomplete recovery information is unusable, never salvaged

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 3.
- **Question:** What should happen when the remembered recovery information is unreadable, partial, or damaged?
- **Options considered:** (A) quietly forget it and offer a fresh pairing as if nothing was pending; (B) treat it as unusable, say so plainly, offer a fresh pairing, and keep a local diagnostic note; (C) salvage intact fragments and resume from the last plausible point; (D) treat damage as possible tampering and block until an explicit reset or acknowledgement.
- **User choice:** **Option B.**
- **Consequences accepted:** No resume attempt may be built from damaged or partial information. The user is told plainly that the interrupted pairing cannot be continued and is offered a fresh pairing. A local diagnostic note may record that a recovery record was unreadable, but no damaged record is kept usable and no state-changing work is replayed. The user may lose a resumable attempt even when the damage was trivial.
- **Mandatory constraints:** Never infer completion from readable fragments. Do not present the situation as rollback, as success, or as though nothing was pending, consistent with Decision 7. A failed or partial read must never be treated as valid. Stronger tamper-specific responses are not adopted now because the design cannot yet distinguish corruption from interference; if a later integrity decision provides positive evidence of tampering, that may be revisited with the user.
- **Explicitly not decided here:** Storage mechanism, exact contents, protection method, warning wording, log content, and handling of readable-but-inapplicable or conflicting records.
- **Implementation status:** Not approved or started.

### Decision 16 — Mismatched recovery records are refused, not adopted

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 3.
- **Question:** What should happen when the remembered recovery information is readable but names a different account or a device identity that does not match this laptop?
- **Options considered:** (A) refuse as not applicable, explain briefly, and offer a fresh pairing; (B) ignore the mismatch and resume when the phone is signed into the same account; (C) offer to adopt the attempt onto this machine after confirmation.
- **User choice:** **Option A — refuse mismatched records, explain briefly, and offer a fresh pairing.**
- **Consequences accepted:** A copied or restored J-Cloud data folder, a replacement laptop, or a later account change cannot continue an earlier pending attempt; a fresh pairing is required. No adoption or rebinding path is created. The refusal must be explained briefly without implying rollback or that nothing was pending.
- **Mandatory constraints:** Recovery remains bound to the original phone, account, laptop, and attempt (Decision 4). A confirmation dialog is not accepted as evidence of legitimate ownership. This decision covers mismatches the laptop can detect; a fully copied data folder that includes the device identity may be indistinguishable from the original, and that limitation must be stated rather than hidden (for treatment in Step 4).
- **Explicitly not decided here:** Detection mechanism, identity source, protection method, log content, and how an undetectable full-folder copy will be handled.
- **Implementation status:** Not approved or started.

### Decision 17 — The online account is authoritative for online facts

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 3.
- **Question:** When the remembered attempt is readable and applicable but the online account's view disagrees with it, which source should decide?
- **Options considered:** (A) the account is authoritative for online facts, continuing only from confirmed progress and stopping on contradiction without automatic re-registration; (B) local memory decides what to skip or repeat; (C) any disagreement ends recovery and requires a fresh pairing; (D) ask the user to choose whenever they disagree.
- **User choice:** **Option A.**
- **Consequences accepted:** The lost-answer case remains recoverable: if the account confirms the device is registered to this account and laptop, that step is treated as complete and only the remaining verified work continues on explicit Resume. If the account shows no matching device, a different owner, or a deleted account, recovery stops, is explained, and a fresh pairing is required. Online registration is never repeated automatically. When the account cannot be reached, the phone waits in a checking state rather than guessing.
- **Mandatory constraints:** Local memory records what was attempted and must not be treated as proof of online state. Read-only verification only; no state-changing work may be inferred as safe. Stopping must not be presented as success or rollback. This decision depends on the online side exposing reliable read-only state, which later design and verification must confirm.
- **Explicitly not decided here:** The read-only check interface, exact wording, retry cadence while waiting, and how contradictions are logged.
- **Implementation status:** Not approved or started.

### Decision 18 — The online account judges attempt age

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 3.
- **Question:** How should the one-day lifetime be judged when the laptop's clock is wrong or has been changed?
- **Options considered:** (A) trust the laptop clock, rejecting only impossible timestamps; (B) the online account judges the attempt's age, with the local clock used only to avoid offering obviously stale recovery; (C) ignore age entirely; (D) ask the user whenever timestamps look odd.
- **User choice:** **Option B.**
- **Consequences accepted:** A forged or broken laptop clock cannot extend or destroy a valid recovery, because the decisive time source is the account. If the account confirms the attempt is still within its window, recovery may proceed. If the account says the attempt is too old, recovery stops and a fresh pairing is required. If the account cannot be reached, the phone waits rather than guessing. If the account has no record of the attempt, it cannot be judged fresh, consistent with Decision 17.
- **Mandatory constraints:** The local clock must never override the account, and must not be used to declare a record expired when the account says otherwise; it may only prevent offering recovery that is obviously stale. The account's confirmation is read-only and grants no permission to repeat state-changing work. This decision constrains the later architecture: the online side must be able to state when an attempt began (or whether it is still fresh).
- **Explicitly not decided here:** How the account records or reports attempt age, check interface, local staleness thresholds, wording, and behavior when the account's own data is inconsistent.
- **Implementation status:** Not approved or started. Recovery Step 3 decisions await user review and approval.

### Decision 19 — Step 3 approved with clarifications; Step 4 authorized

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, transition from Recovery Step 3 to Recovery Step 4.
- **Question:** Does the Recovery Step 3 summary accurately reflect the user's decisions, and may the Step 4 design-only interview begin?
- **Options considered:** Approve Step 3 with clarifications and advance, or hold/revise it.
- **User choice:** **Approve Recovery Step 3, including Decisions 15–18, with two clarifications, and authorize Recovery Step 4 as a design-only interview.**
- **Clarification 1 (progress granularity):** Confirmation that a device is registered online must not be treated as proof that the entire pairing transaction completed. J-Cloud must establish the exact interrupted attempt and identify which individual operations genuinely succeeded; Resume continues only the remaining verified work.
- **Clarification 2 (expiry authority):** The laptop's local clock must never have final authority over recovery expiry. Even when the local clock suggests the attempt has expired, the online account's authoritative time decides whether it remains valid.
- **Consequences accepted:** Decisions 15–18 stand as clarified; the two clarifications are binding constraints on Step 4. No parent stage or branch is completed by this approval. Earlier decisions are not reopened, and any genuine conflict must be explained and raised before change.
- **Mandatory constraints:** Preserve Decisions 3–18. Step 4 is design-only, one question at a time, plain language, with user authority over security behavior and system responsibilities. No code, tests, schemas, commits, pushes, deployments, or production operations.
- **Implementation status:** Not approved or started.

### Decision 20 — Account-authoritative attempt, display-only laptop copy

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 4 (architecture and security boundaries).
- **Question:** Where should the authoritative memory of an interrupted pairing live, and may the laptop's copy decide anything?
- **Options considered:** (A) the account alone, with no local record; (B) the laptop as authority with the account consulted for facts; (C) the account authoritative with a non-authoritative local display copy.
- **User choice:** **Option C — the account is authoritative, and the laptop keeps only a non-authoritative display copy.**
- **Consequences accepted:** The account alone may declare an attempt valid, complete, expired, or contradictory, and alone holds the per-operation progress needed by Decision 19's clarification. The laptop's local copy may show the waiting status and indicate that something was pending, but can never authorize resuming, override the account, or decide expiry. A tampered local copy grants nothing. A wiped or replaced laptop does not lose the authoritative record, which remains with the account for its approved lifetime.
- **Mandatory constraints:** Authority and display must remain clearly separated in the design. The local copy is not evidence of success and must not be presented as such. Account-side storage must hold only what recovery requires and must be erased per Decision 13. Implementation requires later separately approved backend, database-schema, and client work; nothing is authorized now.
- **Explicitly not decided here:** What the account stores and for how long beyond the approved lifetime, how the phone and laptop prove identity, how per-operation progress is confirmed and protected, duplicate-operation prevention, and cleanup mechanism.
- **Implementation status:** Not approved or started.

### Decision 21 — Attempt-scoped recovery secret proves the original phone

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 4.
- **Question:** How should J-Cloud recognize that the phone asking to resume is genuinely the original phone?
- **Options considered:** (A) account sign-in alone; (B) match the phone's existing app identity value; (C) a dedicated recovery secret issued to the phone for this attempt and verified by the account; (D) require laptop-side confirmation as well.
- **User choice:** **Option C.**
- **Consequences accepted:** Resume requires proof of possession, not merely a claimed identity or an account sign-in. The secret is bound to one attempt, one account, one laptop, and is worthless after the attempt ends or expires. A cleared app install or reinstalled app loses the secret, so recovery becomes unavailable and a fresh pairing is required, consistent with Decision 4. No laptop-side confirmation is added.
- **Mandatory constraints:** The secret must be stored only on the phone, presented only over the authenticated channel, and never treated as sufficient on its own: the account must also match the signed-in account, the recorded phone reference, and the attempt. It must not grant any capability beyond resuming that attempt, and it must be discarded with the attempt. Secure phone storage is a real later implementation requirement.
- **Explicitly not decided here:** Secret format, storage technology, transport details, rotation, how the phone first obtains it during pairing, and how the laptop's own identity is proven to the account.
- **Implementation status:** Not approved or started.

**Amendment — 2026-11-21 (user-approved): the phone generates the secret.** The original decision text above is preserved. The user explicitly approved the phone-generated-secret design proposed in Section 2 of the first implementation plan. The approved design is:

- The original phone generates a strong, cryptographically random recovery secret.
- The phone stores it in appropriate secure storage **before** sending the initial pairing request.
- It is transmitted to the online backend over HTTPS/TLS as part of the pairing process.
- The backend stores only a suitable verifier/hash, never the plaintext secret.
- It is strictly bound to the specific attempt, account, and laptop.
- Another phone cannot resume by signing into the same account or by knowing the attempt id.
- It cannot be reused after the attempt ends.
- If the phone loses its app data, is reinstalled, or loses the secret, recovery is unavailable and a fresh pairing is required.

Binding safeguards added by the amendment:

1. A cryptographically secure random-number generator must produce the secret.
2. It must be stored using Android secure storage appropriate for sensitive credentials.
3. Neither the secret nor its verifier may appear in application logs, server logs, error messages, diagnostics, or analytics.
4. The verifier must not itself be usable as the original secret or as a substitute proof of possession.
5. Replay and cross-attempt reuse must be prevented.
6. Saving the secret on the phone while the initial pairing request never reaches the backend must be handled without losing or duplicating the attempt.
7. An interrupted request must not generate a replacement secret that creates a competing recovery identity.

**Effect on this decision:** "How the phone first obtains the secret" is now settled (the phone generates it). The other explicitly-undecided items above remain undecided. Implementation is still not authorized.

### Decision 22 — Intent and verified completion records per operation

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 4.
- **Question:** How should J-Cloud know which individual pairing operations genuinely succeeded?
- **Options considered:** (A) the laptop reports completion after each step and the account trusts it; (B) no checkpoints, deriving progress from present state at Resume; (C) record intent before each state-changing step and verified completion after, treating "started but unconfirmed" as unknown.
- **User choice:** **Option C.**
- **Consequences accepted:** Every state-changing step has an explicit intent record before it begins and a completion record afterwards. Progress has three states: not started, confirmed complete, and started-but-unknown. Unknown is never treated as done and never blindly repeated; it must be checked before continuing. Online steps can carry checkable evidence; local steps are recorded as the laptop's attested report and treated with that limitation. Pairing gains small extra writes, and the design depends on a stable list of steps meaningful across app versions.
- **Mandatory constraints:** A missing or lost answer produces "unknown," not success. A step may only be treated as complete when its completion is positively supported. Confirmation must remain read-only until an explicit Resume authorizes any state-changing continuation, consistent with Decision 6. A self-report may never by itself authorize skipping a step whose result could affect security outcomes.
- **Explicitly not decided here:** How an unknown step is resolved, evidence formats, the step list, storage contents, duplicate-operation prevention, and cleanup.
- **Implementation status:** Not approved or started.

### Decision 23 — Unknown steps are resolved by verifying the intended result

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 4.
- **Question:** What should happen when a recorded step is "started but unconfirmed"?
- **Options considered:** (A) assume it did not happen and repeat it; (B) assume it happened and skip it; (C) verify that step's intended result and act only on what is proven, stopping when it cannot be determined; (D) treat any unknown step as the end of recovery.
- **User choice:** **Option C.**
- **Consequences accepted:** If the intended result is clearly achieved, the step is marked complete and recovery continues. If it is clearly not achieved, the step may be performed once under the user's explicit Resume, with duplicate protection. If the result cannot be determined or evidence conflicts, recovery stops, is explained plainly, and a fresh pairing is required. Some ambiguous situations will therefore lose recovery.
- **Mandatory constraints:** Each step must define what a verified result looks like. Never treat unknown as absent (which would justify repetition) or as done (which would justify skipping). Checking remains read-only until the explicit Resume authorizes the single permitted attempt. Absence of an observable artifact is only evidence when the step's true goal is that end state, not when the artifact could have failed to exist for unrelated reasons.
- **Explicitly not decided here:** The per-step verification tests, evidence formats, step list, storage contents, duplicate protection mechanism, and wording.
- **Implementation status:** Not approved or started.

### Decision 24 — Bounded account-side attempt record

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 4.
- **Question:** What should the account keep about an interrupted attempt?
- **Options considered:** (A) identifiers and times only, rebuilding progress at Resume; (B) everything, including the phone secret and copies of issued credentials; (C) a bounded record of identities, times, per-step states, evidence references, and a verifier for the phone secret, with no credentials, tokens, or copy of the secret.
- **User choice:** **Option C.**
- **Consequences accepted:** The account stores the account, laptop reference, phone reference, attempt start and expiry, the fixed step list with each step's state, references needed to check results, and a verifier that can recognize the phone's secret without reproducing it. It stores no credentials, tokens, passwords, or copy of the secret. Verification consults the systems that own each fact rather than relying on copied values. The whole record is erased under Decision 13.
- **Mandatory constraints:** Keeping additional sensitive material out of the attempt record is a binding design rule, including during later implementation. Evidence references must not double as credentials. The verifier must support checking possession without revealing the secret. Ordinary logs remain separate and must not contain recoverable secrets.
- **Explicitly not decided here:** Exact field set and names, verifier algorithm, evidence formats, database schema, and duplicate-operation prevention.
- **Implementation status:** Not approved or started.

### Decision 25 — One active Resume plus per-step keys

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 4.
- **Question:** How should J-Cloud prevent duplicate or simultaneous Resume attempts from repeating the same operation?
- **Options considered:** (A) rely on the app's button state; (B) one active Resume per attempt; (C) a numbered key per step whose repeat returns the earlier outcome; (D) both one active Resume and per-step keys.
- **User choice:** **Option D.**
- **Consequences accepted:** Only one Resume may be in flight for an attempt, and a second concurrent request is told recovery is already running rather than doing work. Each state-changing step carries a key scoped to the attempt and step; presenting the same key again returns the earlier recorded outcome instead of performing the work twice. This applies across app restarts, dropped responses, and retries. The phone must present "already in progress" as an ordinary state, not an error requiring reactivation.
- **Mandatory constraints:** Every state-changing operation must honor its key; one endpoint that ignores it breaks the guarantee. Keys must be scoped to a single attempt and step and expire with the attempt so they can never authorize later work. Only outcomes may be stored, not credentials. Refusing a second concurrent Resume must not be mistaken for a terminal failure, addressing the verified 409-handling defect.
- **Explicitly not decided here:** Key format, outcome storage details, wording of the in-progress state, and implementation.
- **Implementation status:** Not approved or started.

### Decision 26 — Cancellation from the phone or the laptop

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 4.
- **Question:** Who should be allowed to cancel or end a waiting interrupted attempt?
- **Options considered:** (A) only the original phone with its secret; (B) the original phone, or a deliberate confirmed action at the laptop's own interface; (C) phone, laptop, or any signed-in account surface; (D) no manual cancellation, only replacement or expiry.
- **User choice:** **Option B.**
- **Consequences accepted:** The laptop's server interface, which already shows the waiting status, may cancel the attempt after a plain confirmation; the account remains the authority and records the cancellation, and the laptop's display copy clears promptly. This provides the exit path when the original phone is lost or broken, consistent with Decision 4. Anyone with access to the unlocked laptop can end someone's pending recovery; this is accepted as a denial of recovery only, never a grant of access.
- **Mandatory constraints:** Cancellation grants no access, changes no ownership, and is never presented as rollback. It must be recorded by the account, not decided by the laptop's display copy. Wording must distinguish cancellation from "Not now" and from completing pairing. A remote account-settings cancellation path is not adopted.
- **Explicitly not decided here:** Confirmation wording, offline behavior when the account cannot be reached at the moment of cancellation, and logging.
- **Implementation status:** Not approved or started. Recovery Step 4 decisions await user review and approval.

### Decision 27 — Step 4 approved; Step 5 planning only, with three binding requirements

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, transition from Recovery Step 4 to Step 5 planning.
- **Question:** Does the Recovery Step 4 design accurately reflect the user's decisions, and may implementation planning begin?
- **Options considered:** Approve Step 4 and begin planning, or hold/revise it.
- **User choice:** **Approve Recovery Step 4 including Decisions 20–26, accept both stated consequences, and authorize Step 5 only to prepare a detailed written implementation plan for approval.**
- **Consequence 1 accepted:** Cancellation while offline cannot be reported as successful; the laptop must explain that a connection is required and the attempt remains pending until the account confirms cancellation.
- **Consequence 2 accepted:** A stale local display copy must never independently offer or authorize Resume; the account must confirm current validity first.
- **Requirement 1 (idempotency limits):** The plan must not assume an idempotency key guarantees exactly-once execution across different systems. It must explain handling of lost responses, ambiguous outcomes, external service operations, and reconciliation without blindly repeating state-changing work.
- **Requirement 2 (laptop cancellation authority):** The plan must explain how a person at the laptop's server interface is authorized to cancel account-side recovery state. Merely opening the local interface must not confer that authority. Cancellation must never grant pairing access or a path to take over the interrupted attempt.
- **Requirement 3 (authority boundaries):** The account remains authoritative; the laptop copy remains non-authoritative; the original phone must prove possession of its attempt-scoped secret; unknown operations are never assumed complete or blindly repeated.
- **Mandatory constraints:** Planning is read-only. Do not modify source, schemas, migrations, tests, configuration, or production systems; do not implement, commit, push, deploy, or perform production operations. Preserve all pre-existing modified and untracked work, and avoid unnecessary refactoring or replacing existing architecture. Stop after presenting the plan and wait for explicit approval.
- **Implementation status:** Not authorized. Only plan preparation is authorized.

### Decision 28 — Same-network Resume transport

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, Recovery Step 5 implementation design.
- **Question:** How should the original phone deliver the recovery authorization to the original laptop after an interrupted pairing, an app restart, or a network change?
- **Options considered:** (A) the phone reconnects directly to the laptop over the local network using the pinned TLS identity; (B) remote Resume through the laptop's existing public tunnel; (C) no Resume unless the original local session is still alive, otherwise require a fresh pairing.
- **User choice:** **Option A — Same-network Resume.**
- **Consequences accepted:** The original phone resumes by reconnecting directly to the original laptop over the local network. It delivers the recovery authorization to that laptop through the authenticated local connection. The online account remains the authority for attempts, validity, expiry, and per-step completion. The local connection is only a transport; it does not independently authorize recovery. No new public recovery endpoint or remote Resume transport is introduced. If the original laptop cannot be reached locally, Resume waits and performs no state-changing operation.
- **Clarification of “public”:** In this decision, “public recovery endpoint” means a **laptop** endpoint reachable through the public tunnel or relay. The account-side recovery API already described in the Step 5 plan remains the only internet-facing surface; Option A adds a LAN-only laptop resume endpoint and no remote Resume path.
- **Mandatory constraints:** The phone must prove it is talking to the original laptop before sending anything state-changing. It must not trust a fingerprint merely because a laptop or the network supplies it, and it must not use trust-on-first-use during Resume. The phone-side trusted certificate identity must be established during the original check-code pairing and stored separately from the confirmed paired-laptop pin until pairing succeeds. Certificate mismatch stops recovery safely. Discovery must be read-only and must not create pairing sessions or trigger pairing operations. The laptop's resume endpoint must reject tunnel/remote requests. The account authority and the decision that unknown steps are never assumed complete remain unchanged.
- **Explicitly not decided here:** Exact UI wording, scan timing/concurrency, and the precise phone storage key names. These are technical details for the approved design.
- **Implementation status:** Not approved or started. The plan is ready for final review; selecting Option A did not approve implementation.

### Decision 14 — Step 2 approved; Step 3 authorized

- **Date:** 2026-11-21.
- **Master stage / branch:** Stage 2 / 2BR, transition from Recovery Step 2 to Recovery Step 3.
- **Question:** Does the Recovery Step 2 persistence summary accurately reflect the user's decisions, and may the Step 3 design-only interview begin?
- **Options considered:** Approve Step 2 and advance, or hold/revise the persistence design.
- **User choice:** **Approve the Recovery Step 2 persistence design, including Decisions 10–13, as summarized, and authorize Recovery Step 3 as a design-only interview.**
- **Consequences accepted:** Decisions 10–13 stand as approved. Only Step 2 is marked complete; no parent stage or branch is thereby completed. Step 3 must not reopen approved decisions unless a genuine conflict is found, in which case the conflict must be explained and the user asked before anything changes.
- **Mandatory constraints:** Preserve approved Recovery Step 1 and Step 2 decisions. Step 3 is design-only, one question at a time, with plain-language options and recommendations; the user makes the final decision. No code, tests, commits, pushes, deployments, or production operations.
- **Implementation status:** Not approved or started.

### Decision 29 — No automatic same-code retry after an HTTP response

- **Date:** 2026-11-25.
- **Master stage / branch:** Stage 2 / 2B-1R.
- **Question:** Given that an initial HTTP 409 cannot provide the proof required for automatic same-code retry, should J-Cloud prohibit automatic same-code retry after HTTP responses, or pause the retry-policy interview pending separate disposition of the 409 defect?
- **Options considered:** (A) no automatic same-code retry after any HTTP response, with user-initiated paths only; (B) pause the same-code retry-policy questions pending separate disposition of the 409 defect.
- **User choice:** **Option A — permanent, not interim.** Do not automatically retry pairing with the same code after any HTTP response. Only an explicit user action may choose the next pairing path. Any user-initiated same-code retry remains subject to Decision 1's positive-proof requirement. The limited automatic read-only status checks approved by Decision 6 are unchanged.
- **Reason for permanence:** A 409 cannot satisfy Decision 1's positive-proof requirement regardless of the 409-classification defect. One possible cause of `pairing_in_progress` is this phone's own still-open abandoned session: the verified finding records that starting a new session does not cancel an older transaction already running. The response itself therefore can never prove that the attempt changed nothing.
- **Consequences accepted:** There is no hands-free same-code retry after an HTTP response; the user must choose what to do next. This closes the remaining automatic-retry topic and final same-code retry-rules topic (Topics 1 and 4) without reopening or changing Decisions 1–28.
- **Verified Flutter evidence:** The literal `pairing_in_progress` appears nowhere in the Flutter client's `lib` directory. The phone therefore does not know that state; this is not merely a branch that selects the wrong message. In the initial-pairing path, after recovery-prefixed responses have been handled separately, every remaining HTTP 409 collapses to `lastPairNeedsReactivation = res.statusCode == 409 && !reactivate` in `lib/services/api_service.dart` (lines 4828–4848), without distinguishing `pairing_in_progress` from removed-laptop reactivation.
- **Concrete user-visible harm:** On a `pairing_in_progress` response, `lib/screens/pairing_screen.dart` follows the removed-laptop path and displays “This laptop was removed from your account. Reactivate it and pair it with this phone?” (lines 182–185 and 317–325). If the user declines, it states “Pairing cancelled. This laptop is still removed from your account.” (lines 189–198). That statement is false when the actual response was `pairing_in_progress`.
- **Remaining interview scope:** Topics 2 and 5 are the only open 2B-1R topics and are the same initial-pairing question: what the phone should do and show when it receives `pairing_in_progress`. Decision 25 already settles the separate recovery case: a second concurrent Resume must read as “already in progress,” not as a failure, and is not reopened.
- **Implementation status:** Design-only. This decision does not authorize or implement a defect fix, code change, test, schema, migration, configuration change, commit, push, deployment, or production operation.

### Decision 30 — Finding: the Flutter client does not recognize `pairing_in_progress`

- **Date:** 2026-11-25.
- **Master stage / branch:** Stage 2 / 2B-1R.
- **Classification:** FACTUAL SOURCE FINDING, not a product decision and not owner ratification.
- **Finding:** The exact string `pairing_in_progress` appears nowhere in the Flutter client's Dart, Kotlin or Java source. The phone does not recognize this state as a distinct response condition. This is not merely an incorrect conditional branch; the response state is unknown to the client.
- **Verified server behaviour:** The laptop raises HTTP 409 with stable code `pairing_in_progress` when the current check-code session's `in_progress` claim is already set (`server.py:1357-1362`). Coded exceptions include both `code` and `detail` in the body and set `X-JCloud-Error` (`server.py:764-772`).
- **Verified client behaviour:** The pairing response parser can read a top-level `code` or `X-JCloud-Error` (`my_cloud_app/lib/services/api_service.dart:4337-4349`). `finishSecurePairing()` handles `recovery_` codes separately, then sets `lastPairNeedsReactivation = res.statusCode == 409 && !reactivate` for every remaining 409 (`my_cloud_app/lib/services/api_service.dart:4828-4848`). The pairing screen treats that flag as proof that the laptop was removed (`my_cloud_app/lib/screens/pairing_screen.dart:182-201`) and its confirmation dialog says “This laptop was removed from your account” (`my_cloud_app/lib/screens/pairing_screen.dart:317-325`).
- **Search limitation and result:** A repository-wide read-only search of the Flutter source for the literal string, including Dart, Kotlin and Java files and excluding `.bak` files, returned no match. A Shell `grep` over the whole tree timed out because it entered generated/build content; the code-search result covers the relevant project source and is the evidence used here. No runtime behaviour is claimed beyond that source search.
- **Practical consequence:** Every initial non-recovery HTTP 409 is forced into the same removed-laptop meaning before the screen is built. Actual `pairing_in_progress`, recovery-prefixed refusals, and any other 409 are therefore not distinguishable by the phone's initial-pairing path. If the user declines reactivation, the screen states that the laptop is still removed, which is false when the real cause was an in-progress pairing.
- **Bearing on Decision 29:** This finding explains why an initial 409 cannot support the positive proof required by Decision 1 for automatic same-code retry. It does not itself decide the correct 409 taxonomy or presentation; Decision 31 does that.
- **Implementation status:** NOT IMPLEMENTED as a correction. The code is unchanged. This finding authorizes no code, test, schema, migration, configuration, commit, push, deployment or production operation.
- **Owner ratification:** Not applicable to the factual finding.

### Decision 31 — Initial-pairing 409 classification and in-progress presentation

- **Date:** 2026-11-25.
- **Master stage / branch:** Stage 2 / 2B-1R, Topics 2 and 5.
- **Question:** What should the phone do and show when an initial pairing operation receives `pairing_in_progress`, and how should the verified 409-handling defect be corrected without reopening Decision 25's separate concurrent-Resume case?
- **Options considered:** (A) treat only the explicit `pairing_in_progress` code as an honest busy state; stop submission without Reactivate or automatic retry, and offer only a safe exit while the account may later expose a recoverable attempt; (B) offer the user a confirmed fresh pairing immediately; (C) retain the current removed-laptop reactivation prompt for every initial 409.
- **Selected option:** **Option A — technically selected.** The phone must not claim that the laptop was removed, ready, unchanged, or successfully paired. It must not offer Reactivate for this response, and it must not repeat `/pair` automatically. The old code must stop being offered as a current active submission; the user may leave with **Not now**. A later user-initiated read-only recovery check may reveal an existing unfinished attempt and the already-approved Resume action, but nothing may start automatically.
- **Exact initial-pairing presentation:** “Your laptop is still completing a pairing request. Wait before trying again.” The screen must distinguish this from success, failure, cancellation, rollback and a removed laptop. It may display the server's safe detail but must not add a claim that the user's earlier operation, another phone's operation, or no operation caused the state. **Not now** is the only normal exit. No **Reactivate**, **Pair laptop**, **Try again** or **Start again** action is offered from this state. If the user later reopens pairing, the existing read-only `checkPendingRecovery()` path may expose **Resume pairing**; it must not issue a state-changing call merely on screen load.
- **Canonical response rules:** Behaviour is selected by the stable response code, never by HTTP 409 alone. `pairing_in_progress` means only “this pairing session is already being completed”; `recovery_*` responses retain their existing Decision 25 and Recovery Step 3 meanings; `pairing_session_ended` and `pairing_locked` retain their existing restart/wait meanings; an unknown or uncoded 409 must produce an honest generic stop, not reactivation, cancellation of account state, or automatic replay. Codes must be read before any status-based fallback (`my_cloud_app/lib/services/api_service.dart:4830-4848`).
- **Removed-device conflict found during review:** The current laptop marks *every* registration 409 as `removed` (`server.py:5752-5756`) and then emits an uncoded 409 saying the laptop was removed (`server.py:5899-5906`). The online backend uses 409 for a laptop actively registered to another account (`online_backend.py:4576-4584`). The current removed-device reactivation prompt is therefore not supported by the actual registration response. The design correction must give this conflict a distinct, stable code (proposed `device_registered_to_other_account`) and must never infer removal from bare 409. The existing reactivation endpoint is not removed or redesigned by this decision; whether a revoked laptop may auto-reclaim through ordinary registration is a separately escalated trust-boundary question in the Implementation readiness section.
- **Stale-code UI correction:** After `pairing_in_progress`, hide the code-entry action and clear the typed code, but do not claim the server-side attempt ended. After an explicitly coded `pairing_session_ended`, clear the in-memory session and show a fresh-start instruction. An unrecognized code/status must preserve the draft and make no automatic state-changing request. The current behavior that treats every HTTP 400 as a restart (`my_cloud_app/lib/services/api_service.dart:4843-4848`) is too broad and must be narrowed to known codes.
- **Source evidence:** Server code source and response envelope: `server.py:764-772`, `server.py:1312-1316`, `server.py:1343-1391`, `server.py:5752-5756`, `server.py:5899-5906`; online registration conflict: `online_backend.py:4576-4584`; phone parsing and collapse: `my_cloud_app/lib/services/api_service.dart:4337-4349`, `my_cloud_app/lib/services/api_service.dart:4828-4848`; screen consequence: `my_cloud_app/lib/screens/pairing_screen.dart:182-201`, `my_cloud_app/lib/screens/pairing_screen.dart:317-325`.
- **Consequences accepted:** A user whose earlier request is still running may have to wait or leave rather than getting an immediate retry. The phone cannot truthfully say whether the busy session belongs to this phone or another operation, so the message names neither. A fresh pairing may become necessary if no recoverable attempt exists, but the app will not assert that prematurely. The removed-laptop reactivation appearance is lost for a bare 409; that is correct because the actual condition is not proven.
- **Mandatory constraints:** No automatic same-code retry after an HTTP response (Decision 29). No Reactivate action without a dedicated server code that proves the condition. No claim of success, rollback, unchanged state, readiness, or safe fresh pairing. No cancellation of account-side recovery state. Preserve Decision 25's separate concurrent-Resume behavior. Preserve Decisions 1–28 and all recovery authority rules.
- **Residual risk:** A stuck or very long-running pairing transaction can present as busy until it ends or expires. The phone still cannot distinguish its own abandoned request from another operation on the same session. The response code and message prevent a false ownership attribution but do not resolve the operation.
- **Classification:** TECHNICALLY RESOLVED. No owner ratification is required for this client contract and presentation because it applies existing approved honesty, recovery-authority and no-automatic-retry rules; implementation remains separately unauthorized.
- **Branch effect:** Topics 2 and 5 are CLOSED. The 2B-1R branch is not marked complete: the correction is not implemented or independently verified.
- **Implementation status:** NOT IMPLEMENTED. No code, test, schema, migration, configuration, commit, push, deployment or production operation is authorized by this decision.
- **Acceptance criteria:** Focused client tests must prove that (1) `pairing_in_progress` never sets reactivation and never produces the removed-laptop text; (2) no automatic second `/pair` request occurs; (3) recovery-prefixed and session-ended codes retain their existing distinct handling; (4) an unknown 409 makes no state-changing retry and no false state claim; (5) the code input/action is no longer offered after the busy result. Server contract tests must prove the explicit `pairing_in_progress` code and must reject any bare-409-to-removed mapping. The server-contract tests executed under Package A and the client tests executed under Package B (both 2026-11-25) meet criteria (1), (3), (4) and (5), and the client tests' one-request assertions meet (2); the visual/manual review of criterion (1)'s exact message remains outstanding.

### Decision 32 — One active pairing transaction per laptop (recommended)

- **Date:** 2026-11-25.
- **Master stage / branch:** Stage 2 / 2B-1R and the 2BR boundary.
- **Question:** Should the laptop permit two pairing sessions or devices to execute state-changing pairing transactions simultaneously, or serialize all pairing transactions laptop-wide?
- **Options considered:** (A) retain the current session-scoped claim, where a new `/pair/start` replaces the current session even while an older transaction is executing; (B) add a laptop-wide non-blocking transaction interlock so every `/pair` and `/pair/resume` is exclusive, and reject a new `/pair/start` while an unexpired transaction is active; (C) try to cancel or roll back the older transaction before permitting the new one.
- **Selected option:** **Option B — recommended; owner ratification required before implementation.** The laptop would hold one process-local pairing-transaction lock for the whole state-changing `/pair` and `/pair/resume` operation. `/pair/start` and a competing `/pair`/`/pair/resume` would fail immediately with the explicit `pairing_in_progress` outcome rather than wait, replace or cancel the active session. No new session is created while the lock is held. After the active request ends, a new explicit user action may begin another pairing, subject to Decision 12 and the account's pending-attempt rule.
- **Why this is needed:** `pair_start()` currently replaces `_pair_session` whenever a request arrives (`server.py:7226-7263`), and the claim is only per session (`server.py:1357-1366`). The existing test `test_19_new_session_claim_is_not_globally_blocked` explicitly asserts that two session claims can both be active (`test_pairing_identity.py:735-749`). A new session therefore does not cancel an older transaction already executing. Recovery-aware flows have an additional account-side one-pending-attempt guard (`online_backend.py:8039-8072`), but a no-recovery or older request can still overlap. This leaves a cross-device/global overlap gap.
- **Rejected alternatives:** Option A preserves the known overlap and cannot prove that two requests are not mutating registration, ownership, refresh-token and local-session state together. Option C cannot safely cancel work already committed in another process or system; claiming rollback would violate Decisions 5, 13 and 27.
- **Consequences accepted:** A second phone or second pairing screen receives a truthful busy response and must wait; it cannot replace or cancel the first operation. A crashed or wedged transaction can block new pairing until the request ends or the server restarts. After restart the lock is gone, but the account recovery record remains authoritative and Resume must still prove the attempt. No automatic retry may follow the busy response.
- **Mandatory constraints:** The lock covers all state-changing pairing work and the local Resume endpoint; discovery, `/pair/start` status generation, and read-only health checks must not mutate pairing state. It must not wait indefinitely while holding resources or create a request queue. It must not be used to claim distributed mutual exclusion: the current laptop is a single application process, and deployment with multiple worker processes would invalidate the guarantee. Account-side pending-attempt enforcement remains necessary. Nothing in this decision authorizes changing the existing 2B-1 test expectation without the owner's ratification.
- **Source evidence:** `server.py:1312-1316`, `server.py:1343-1391`, `server.py:1421-1456`, `server.py:7226-7272`; account-side one-pending-attempt guard `online_backend.py:8039-8072`; current non-global test expectation `test_pairing_identity.py:735-749`.
- **Residual risk:** If the server runs multiple processes, a process-local lock is insufficient; this decision is conditional on the single-process deployment assumption. A long database/network operation can hold the lock for its timeout window and deny new pairing attempts during that time.
- **Classification:** RECOMMENDED — OWNER RATIFICATION REQUIRED. It changes the established 2B-1 behavior from session-scoped to laptop-wide exclusivity and requires changing a current test expectation; that is a trust/concurrency boundary, not a routine implementation detail. No requirement is approved until the owner ratifies it.
- **Implementation status:** NOT IMPLEMENTED and NOT AUTHORIZED. The current source continues to permit the described overlap. No code, test, schema, migration, configuration, commit, push, deployment or production operation is authorized.
- **Acceptance criteria if ratified:** A controlled concurrency test must show that a second `/pair`, `/pair/start` or `/pair/resume` receives the explicit busy outcome without any mutation while the first transaction is active; after the first finishes, a new user-initiated flow can proceed; no automatic retry occurs; recovery and legacy compatibility are unchanged; and a documented single-process deployment constraint is satisfied.

## D. Findings and evidence

### Verified by direct source inspection during 2B-1R

- Correct-code validation claims the session atomically; the lock does not cover network/database work.
- The removed-device response can release a claim for same-session reactivation retry. Other pairing failures/unexpected exceptions currently consume the session.
- The phone often leaves the old code available after the laptop consumed it, producing a later `pairing_session_ended` response and confusing extra steps.
- The Flutter client treats every initial HTTP 409 as needing reactivation, including `pairing_in_progress`; this is a verified handling defect.
- Starting a new session does not cancel an older transaction already running.
- Online registration precedes local ownership/session completion.
- Local user creation and device-scoped old-session deletion can be committed before later failures.
- Pairing-state save failure prevents the new local session but does not roll back earlier effects.
- Online device-session creation revokes previous laptop refresh sessions and creates a new token in separate steps; partial failure is possible.
- Local ownership transfer/reactivation commits before local phone-session issuance.
- A lost success response can leave completed server-side pairing while the phone lacks the returned local token.
- A timeout or network exception is not proof that no operation committed.

These were source findings; no live pairing or production access was performed.

### Verified during the 2026-11-21 Recovery Step 5 plan revision

- `save_online_refresh_token` catches every exception and only logs it, so pairing can continue and report success while no refresh token was persisted. A recovery step that records completion must therefore verify the stored token, not assume the write happened.
- The actual side-effect order differs from the first plan's catalogue: online registration → local user creation → old local device-session deletion → pairing-record save → online refresh-session creation → refresh-token save → local device ownership transfer → local phone-session creation. The first plan placed refresh-session creation before the pairing-record save and omitted the separate token-save step; the revised plan corrects this.
- `create_device_session` revokes all previous refresh sessions for the device in one committed transaction, then creates the new token in a second, separate transaction. A failure between them leaves the laptop with no valid online refresh session.
- `issue_session` always inserts a new local session row; it does not reuse an existing session, so a lost success response leaves an orphan local session whose token was never delivered.
- `refresh_tokens` stores `user_id`, `device_id`, `token_hash`, `created_at`, `expires_at`, and `revoked`. These fields are sufficient to answer whether a live refresh session exists for a device without reading or returning the token. They are not sufficient, by themselves, to prove that the laptop actually holds that token.
- On the phone, `LaptopTrust.savePin` runs only after a successful `/pair`. On the next launch, a saved local address is discarded unless a pin exists. An interrupted pairing therefore has no durable pinned laptop connection, which is the transport question recorded as unresolved below.

### Verified during the 2026-11-21 final technical challenge

- **No shared refresh-token synchronization exists.** `create_device_session` revokes old tokens in one committed transaction and calls `create_refresh_token` in a second transaction. `/auth/refresh` selects and rotates without `FOR UPDATE`. `revoke_device` and `delete_account` do not take a shared token/device lock. `reactivate` uses a device-row `FOR UPDATE`; `register_device` uses a user advisory lock. No cleanup worker, scheduler, or other function inserts or revokes laptop refresh tokens.
- **The attempt-row lock cannot close the race.** Under PostgreSQL's default `READ COMMITTED`, another route can insert a token for the same account/device after recovery reads its snapshot and before recovery commits. The plan's previous exact-row check alone could therefore revoke a row while a newer legitimate token exists.
- **`/auth/phone-refresh` uses `phone_sessions`, not `refresh_tokens`.** It is not a laptop refresh-token writer and is outside the laptop-token mutex; it is separately relevant to account deletion's user-first/child-row lock order, as recorded below. Local renewal on the laptop calls `/auth/device-session`, which is in the laptop-token scope.
- **The plan's assumed `/24` was unsupported.** Dart's `NetworkInterface.list` exposes addresses but no prefix length, and the app does not include a prefix-reporting package. `MainActivity` already exposes a `MethodChannel`, and `ACCESS_NETWORK_STATE` is declared. A small native method using `java.net.NetworkInterface.getInterfaceAddresses()` can return real IPv4 prefix lengths without a new dependency or runtime permission; this is platform API capability, not a device-tested result.
- **The current discovery code is not sufficient.** `discoverLaptop` refuses without a confirmed pin and searches only `.200`–`.220`; a stale or different address cannot be recovered. The plan adds a separate pinned locator, not a change that pretends the existing sweep is adequate.
- **The existing `refresh_tokens` schema cannot prove laptop possession.** It stores the hash and row metadata, so the plan's step 6 read-back commitment remains necessary. The schema also has no constraint that would prevent two active rows; the plan does not claim one-active enforcement, and recovery stops on any unrevoked id outside its snapshot.

### Verified during the 2026-11-21 lock-order and exact-prefix clarification

- `POST /api/v1/devices/register` → `register_device` currently takes `pg_advisory_xact_lock(user_id)`, checks the plan/Basic limit, and performs `INSERT ... ON CONFLICT (device_id) DO UPDATE`. It does not explicitly lock the user row. The upsert permits only a revoked-device reclaim or an active same-owner update; an active foreign device produces rowcount 0 and HTTP 409.
- `POST /api/v1/auth/device-session` → `create_device_session` currently takes no device/user lock and commits revocation before `create_refresh_token` creates the replacement in a second transaction.
- `POST /api/v1/auth/refresh` → `refresh_access_token` currently takes no laptop-token/device `FOR UPDATE` lock before rotation.
- `DELETE /api/v1/devices/{device_id}` → `revoke_device` currently takes no explicit user/device lock before device/token/relay updates.
- `POST /api/v1/devices/{device_id}/reactivate` → `reactivate_device` currently takes device `FOR UPDATE` but no user-row lock first.
- `DELETE /api/v1/account` → `delete_account` currently selects device ids without `FOR UPDATE` or an order, then updates devices, refresh tokens, relay sessions, and revocation/notification records before deleting the user. The proposed user-first and ascending-device order is not implemented.
- Source schema gives `devices.user_id` and `refresh_tokens.user_id` foreign keys to `users(id) ON DELETE CASCADE`. Child insertion can therefore require user `FOR KEY SHARE` while account deletion requires a conflicting user lock and later cascades through children. This supports the inferred lock-inversion risk; no deadlock was reproduced and no live database was touched.
- `POST /api/v1/auth/phone-refresh` → `phone_refresh` currently takes `phone_sessions ... FOR UPDATE` and later inserts a phone-session row with a user foreign key. This is a concrete additional child-writer boundary for the proposed user-first rule, not evidence that laptop refresh routes already share locking.
- The plan's exact discovery behavior is now unambiguous: actual prefix per interface; `/31` probes only the non-phone endpoint; `/32` contributes no subnet probes; a real prefix shorter than `/22` is not scanned; no `/24` fallback. These are proposed behaviors, not device-tested results.
- **Final-approval preflight schema correction:** the backend and migrations use `public.devices` (normally referenced simply as `devices`), not `jcloud_auth.devices`. The operative plan's two qualifier references were corrected. This is a documentation correction, not a change to the proposed lock order or schema design.

### Reported, not independently verified in this documentation task

- Stage 1 remediation and passing focused/broader regressions.
- Branch 2A investigation completion and findings.
- Branch 2B-1 implementation and its 19/49/184/238 test results.

### Implemented fixes reported

- Stage 1 revoked-device transfer authorization protections.
- Stage 2B-1 same-session in-flight protection.

Their presence may be source-inspected in relevant reviews, but completion remains reported until the final evidence review or an explicitly scoped independent verification.

### Remaining/deferred Stage 2 findings — none marked resolved

- Pairing versus online token-refresh synchronization.
- Shared access/refresh credential races.
- Request-local account-token binding.
- Credential/token persistence failures beyond the Stage 1 pairing-state correction.
- Online backend device-session transaction atomicity — planned resolution: one transaction with user `FOR KEY SHARE` followed by device `FOR UPDATE`; not implemented.
- Online refresh-token rotation transaction atomicity/concurrency — planned resolution: user `FOR KEY SHARE` → device `FOR UPDATE` → token `FOR UPDATE`; not implemented.
- Lost-success-response retries and idempotency (safe repetition without duplicate effects).
- Partial-failure reconciliation and distributed recovery.
- Recovery-state integrity, authorization, progress validation, and cleanup (to be designed in 2BR).
- Remaining retry-policy and phone error/recovery UX decisions.
- Cross-device/global pairing overlap is not proven solved by same-session-only protection.
- **Resume transport — decided by Decision 28:** the phone resumes over the local network using a pinned TLS connection. The current app saves a pin only after successful pairing, so the plan adds a separate phone-side pending pin established after the check-code commitment is verified. It is not a confirmed pin, is never used for normal connections, and is promoted only on success. The laptop's resume endpoint must reject tunnel/remote sources.
- **Laptop cancellation credentials:** the laptop may not hold a usable online credential at the moment cancellation is attempted (for example, if the refresh-session step is unknown and no token was stored). Cancellation must then report that it cannot be completed, never a false success. This limitation is documented but not yet designed in detail.
- **Refresh-session verification form:** the fact is necessary for recovery; the revised plan checks it inside the recovery service and does not add a standalone public endpoint. No approval item remains unless a general-purpose device session-status endpoint is separately requested.
- **Phone-side pending pin:** the current app has no slot for a pin that is trusted but not yet confirmed; the plan adds one. If it cannot be saved, pairing must not start. This is a new failure mode and must be tested.
- **Discovery coverage:** the existing LAN sweep only covers `.200`–`.220` and refuses to scan without a confirmed pin. Option A therefore needs a dedicated pinned discovery. The revised plan uses native `java.net.NetworkInterface.getInterfaceAddresses()` to obtain each usable interface's real IPv4 prefix length, then scans within strict bounds and accepts only the certificate matching the pending pin. `/31` probes only the other endpoint; `/32` produces no subnet scan; a real prefix shorter than `/22` produces no subnet scan and no `/24` fallback. A different subnet, VPN, client isolation, an oversized network, an IPv6-only network, or an OEM build that hides prefixes remains unsupported and Resume waits. The saved pending address may still be tried once independently with pinned TLS.
- **Refresh-token race with recovery:** the attempt-row lock does not stop another route from inserting a token after recovery's snapshot and before its commit. The current backend has no shared token/device lock; `create_device_session` revokes and inserts in separate commits, `/auth/refresh` has no `FOR UPDATE`, and revoke/account-deletion take no shared lock. The plan resolves this with user `FOR KEY SHARE` → device `FOR UPDATE` → attempt `FOR UPDATE` → token rows and a one-transaction device-session. This is planned, not implemented.
- **User-row/device-row lock inversion:** registration/token insertion can need the user foreign-key lock after touching child rows, while account deletion takes a user lock and later cascades through those children. The plan requires user-first ordering for every affected writer and ascending `device_id` order for deletion's multi-device locks. It also identifies `phone_refresh`'s existing `phone_sessions FOR UPDATE` as a required boundary case. Deadlock freedom is proposed, not implemented or PostgreSQL-verified.
- **Deadlock/lock-timeout handling:** proposed recovery behavior is rollback, coded unconfirmed/`unknown`, no success claim, and no automatic replay. A five-second transaction-local recovery lock timeout is proposed, not implemented. Commit ambiguity remains unknown and requires exact-evidence verification.
- **Lost refresh response after a rotation:** `/auth/refresh` still treats a retry of a revoked token as reuse and revokes its family. A lost response can therefore leave the laptop without the replacement it never received. This is existing behavior outside recovery's exact-row compensation; recovery's new token uses a new family (or none) and is not reachable by an old-family revocation.
- **Lock order is cooperative:** every future refresh-token/device-status writer must use the required helper and preserve user → device → attempt → token order. The plan requires an AST/SQL contract, lock-probe/concurrency tests, and code review. A recovery-only table lock is recorded as a possible backstop but not assumed. Other `users`-FK child writers must also be enumerated before claiming whole-backend deadlock freedom.
- **Android interface enumeration not device-tested:** `java.net.NetworkInterface.getInterfaceAddresses()` is a standard API and needs no runtime permission, but OEM behavior and real-device prefix values have not been tested. If enumeration fails, Resume waits rather than guessing `/24`.

## E. Current position and exact next step

- **Current master stage:** Stage 2 remains the active implementation stage; its 2B-1R and 2BR branches are open exactly as recorded below. **2026-12-01, at the owner's direction: Stage 3 has now been investigated** (see §A Stage 3, E-6 and §12.7). Stage 3 produced no source change and no Stage 2 item was altered.
- **Parent of all current work:** Pairing transaction safety and credential consistency.
- **Original branch:** 2B-1R retry-policy review. Decisions 29–31 close all five design topics, and Decision 32/E-1 is ratified by the owner as Option B. Both halves of the selected correction are implemented and locally tested — the server contract (Package A) and the Flutter intake (Package B) — so the branch is implementation-complete at the source level: both durability commits are executed, Package B is device-verified, and Package C's interlock is implemented locally. Package C's interlock is implemented locally and **deployed to this laptop on 2026-12-01** (§G). The branch remains open only for the second-copy confirmation (off-machine media, still owed) and the E-4 lost-response limitation being carried into release notes.
- **Opened branch:** 2BR resumable pairing recovery.
- **Current design position:** The 2026-11-25 closeout records Decision 30 (Flutter does not recognize `pairing_in_progress`), Decision 31 (code-driven initial-pairing 409 behavior and Topics 2/5 closure), and Decision 32 (laptop-wide single-transaction interlock, ratified as Option B). The implementation-readiness section is the consolidated design output; it records the owner's 2026-11-25 authorizations and Package A's implementation results, and grants no authority beyond them. Recovery Steps 1–4 are user-approved designs (Decisions 3–27). Recovery Step 5's written implementation plan is recorded in `RECOVERY_IMPLEMENTATION_PLAN.md`; the plan was approved for staged local implementation and testing on 2026-11-21, and Checkpoints 1–5 are locally complete. The plan records the Decision 21 amendment (phone-generated secret with seven safeguards), Decision 28 (Option A same-network Resume), the corrected step order, exact-artifact compensation using row IDs rather than timestamp windows, the phone-side pending certificate pin, LAN-only pinned rediscovery, migration/testing/rollout reviews, and the internal refresh-session verification assessment. The final lock-order review specifies registration advisory → user `FOR KEY SHARE` → device upsert, device-scoped user `FOR KEY SHARE` → device `FOR UPDATE` → attempt `FOR UPDATE` → token rows, and account-deletion user `FOR UPDATE` → ascending device rows → tokens/relay/notifications → user deletion. It also defines rollback/`unknown`/no-auto-replay on deadlock or lock timeout and requires an AST locking contract plus PostgreSQL staging tests. Discovery now probes only the peer on `/31`, performs no `/32` subnet scan, uses actual prefixes everywhere, and performs no scan or `/24` fallback when the real prefix is shorter than `/22`. Clarifications from Decision 19 still require per-operation progress verification and online authority over expiry. Recovery Step 5 was explicitly approved for staged local implementation and testing on 2026-11-21. Deployment, production migration, push, and any commit outside the two authorized Item zero commits remain unauthorized. Checkpoints 1–5 are complete at the local gate after executed tests and change inspection. PostgreSQL staging, migration execution, and physical Android/laptop checks remain unexecuted deployment-blocking verification.
- **Decisions made:** Safe early retry (Decision 1); resumable recovery (Decision 2); Recovery Step 1 behavior (Decisions 3–8); Step 1 approval and authorization to begin Step 2 (Decision 9); restart durability without automatic resumption (Decision 10); roughly one-day recovery lifetime not extended by restarts or retries (Decision 11); single waiting attempt with confirmed replacement (Decision 12); prompt erasure when an attempt ends (Decision 13); Step 2 approval and Step 3 authorization (Decision 14); damaged or incomplete recovery information is unusable, never salvaged (Decision 15); mismatched records refused rather than adopted (Decision 16); online account authoritative for online facts with no automatic re-registration (Decision 17); online account judges attempt age (Decision 18); Step 3 approval with progress-granularity and clock-authority clarifications (Decision 19); account-authoritative attempt with display-only local copy (Decision 20); attempt-scoped recovery secret for the original phone (Decision 21); intent-before and verified-completion-after progress records with unknown as a distinct state (Decision 22); unknown steps resolved by verifying the intended result (Decision 23); bounded account-side record with no credentials or secret copy (Decision 24); one active Resume plus step-scoped keys (Decision 25); cancellation from the phone or the laptop (Decision 26); Step 4 approval with accepted consequences and three plan requirements (Decision 27); same-network Resume transport with a pinned local connection (Decision 28); no automatic same-code retry after any HTTP response, permanent (Decision 29); Flutter has no `pairing_in_progress` state (Decision 30); code-first initial-pairing 409 taxonomy with Topics 2 and 5 closed (Decision 31); Decision 32 ratified as E-1 Option B, the laptop-wide non-blocking pairing interlock; E-2 Option A, ordinary revoked-row reclaim with the false 409-to-removed presentation removed; E-3 the recommendation as written, Option A as the end state with Option C as the authorized rollout transition and both parameters recorded as determination rules; E-4 Option B, fail-closed refresh reuse detection with no replay cache; E-5 Option A, no registration-specific removal code and Reactivate only on truthful removal; Package A implementation authorized, performed and locally tested; Package B implementation authorized by the owner, performed and locally tested on 2026-11-25; Item zero and Item zero.1 commit authorizations recorded without executing either commit.
- **Resolved on 2026-11-25:** Decision 32's laptop-wide pairing interlock (E-1 Option B, ratified); the revoked-device reactivation trust boundary (E-2 and E-5, both Option A); supported pre-recovery-client compatibility (E-3, Option A as the end state and Option C as the authorized transition); the lost-refresh-response policy and Recovery Step 6 scope (E-4 Option B, Package E); and Package A's implementation authorization. Package B's implementation authorization is likewise resolved (2026-11-25). Recovery Steps 1–4, the Decision 21 amendment, Decision 28, and the staged implementation scope remain settled. The refresh-session check is internal to the recovery service; no standalone endpoint is proposed. The user-first locking and exact-prefix rules are technical safety resolutions recorded in the plan, not changes to approved behavior.
- **Still open:** Package B's deployment approval is **GRANTED 2026-11-30** and the install is **executed**: the device runs artifact `9ae9a93b…` (219,477,319 bytes, built 2026-11-30 23:57:44, installed 2026-12-01 00:05:22). The earlier MIUI block (`INSTALL_FAILED_USER_RESTRICTED`) was superseded, and the 12:31 artifact `521a2631…` recorded here was overwritten by the 23:57 rebuild and is **not** what was installed (§G, 2026-12-01 later). Package C's deployment was **executed on this laptop on 2026-12-01** (§G), so Packages A, C and E are now running on one machine; Package B's phone install is **executed** (2026-12-01 00:05, artifact `9ae9a93b…`, with the three phone-app fixes inside it); Package D's device work and the deployed two-device verification beyond this machine remain open, and no release has shipped. Package D's staging and device access is scoped in §12.3; setup steps A–C are executed, the migration gate passed on 2026-11-28 under decision D7 on the disposable project, migration `0014`/`0015` upgrade-downgrade and the lock-contention checks are measured, and the §4 F phone group is executed (2026-11-30): pinned LAN Resume with ticket delivery, interrupted-attempt survival, and expiry at the account boundary all pass; the on-device expiry prompt and the phone's Resume timeout are implemented in that installed build and await on-device observation. The second-copy confirmation for both Item zero change sets is still outstanding; the commits themselves are executed (`1dba72f` and `2f45a6c`). **2026-11-29:** Package E is implemented and locally verified — four new laptop refresh-contract tests (single attempt per call, one rotation for concurrent callers, transient failure keeping the unspent token, and a lost success ending in reuse refusal with the token deleted) pass in `test_refresh_locking_contract.py` (committed `50b2838`, 2026-11-30, together with `MIGRATIONS.txt` and §17.9), and the accepted E-4 limitation is recorded in `PAIRING_COMPATIBILITY_ROLLOUT.md` §5 and `RECOVERY_IMPLEMENTATION_PLAN.md` §17.9. No replay cache or credential retention was added. E-3's numeric minimum client version and compatibility-window duration remain undeterminable until a recovery-capable build ships `client_version`. **Production migration applied 2026-11-29:** read-before-migrate reported 0013 with no `jcloud_recovery` schema and pg_net present; `jcloud_migrate.ps1 upgrade` took backup `jcloud_2026-11-29_2109.dump` and applied 0013 → 0014 → 0015 in one run (exit 0). Post-state verified read-only at 0015, with all four `jcloud_recovery` tables RLS-on and zero anon/authenticated grants, and `relay_sessions`/`relay_tokens` now RLS-on. Only the laptop and client deployment remains outstanding for this item.
- **Out of scope now:** Deployment, production migration, production access, real pairing against live accounts as a substitute for authorized verification, persistent identity/session changes, and pushes. The two Item zero commits are executed; Package C is authorized and implemented locally; Packages D and E remain unauthorized. Local application/test work for Checkpoints 1–4 is complete; Checkpoint 5 is limited to local verification, change inspection, and evidence updates. **2026-11-30 exception, Package B only:** the owner granted Package B's deployment approval; a debug APK was built locally and the source install attempted on the device and nothing further; **2026-12-01 exception, this laptop only:** the owner directed that the laptop build be installed and deployed, and it was — the 2026-12-01 build of `JCloudServer-Setup.exe` (53,255,297 bytes, SHA-256 `0cd4d01d…`) is installed on `DESKTOP-D20BPCT` and verified running; that exception covers this one machine and authorizes no release, push, tag, store upload, production migration, production access or persistent identity/session change. Deployment of Packages A, C, D and E anywhere else, and every other deployment, remain out of scope, as do production migration, production access, persistent identity/session changes and pushes.

**Exact next step:** Place the second copies off-machine — both bundles and patches are produced in `staging/item_zero/` for Item zero `1dba72f` and Item zero.1 `2f45a6c` with SHA-256 entries in `CHECKSUMS.sha256`, so neither copy is stale — the backend bundle was refreshed on 2026-11-30 to HEAD `ee919ad` (SHA-256 `79ef713f…`) and the phone bundle was refreshed on 2026-12-01 (later) to the phone HEAD `4451637` (SHA-256 `c88c5608…`), 0 commits behind. What remains is separate media and a `sha256sum -c CHECKSUMS.sha256` verification. The laptop build that carries Package A's contract, Package C's interlock and Package E's verified refresh behavior **was installed and deployed on this machine on 2026-12-01** (§G). Package B's device test is complete (2026-11-27), its deployment approval was **granted 2026-11-30**, and the install is now **executed**: the phone has run artifact `9ae9a93b…` since 2026-12-01 00:05, and that build already contains the three phone-app fixes (§G, 2026-12-01 later). No rebuild is needed; one would not reproduce those bytes anyway, because the phone SDK has moved from Flutter 3.39.2 to 3.47.2. No other package is cleared to deploy anywhere else. Package D's §4 F phone group is executed on the attached device; the remaining Package D items are phone-app fixes (Resume timeout shorter than the server work; the pairing screen and its phone identity on this build) and they live in the app repository. Package E's implementation is complete at the local gate; its acceptance criteria require the E-4 limitation in release notes, which is now recorded. The 24-hour attempt lifetime default is confirmed in code and only a `JCLOUD_ENV=staging` process may shorten it. Production migration 0014/0015 is applied and verified (backup `jcloud_2026-11-29_2109.dump`) and the laptop deployment step is executed (2026-12-01, §G); the physical second-copy placement and the interactive two-device verification remain. No push is authorized by this roadmap.

## F. Roadmap control rules

Before any new security-review work:

1. Read this document.
2. Identify the master stage, active branch, and parent stage.
3. Review prior decisions, reported/verified evidence, and unresolved findings.
4. Confirm the next step belongs to the roadmap and does not abandon another unfinished branch.
5. Explain the current position and next step in plain language.
6. Obtain approval before changing the original roadmap or implementation scope.

After each interview, design approval, implementation, investigation, or test cycle:

1. Append change history; do not silently rewrite history.
2. Record decisions, consequences, constraints, results, and evidence quality.
3. Update branch status while preserving unfinished questions.
4. Identify—but do not automatically start—the next step.
5. Never mark a parent master stage complete merely because a branch passes.

Meaningful product/design/security decisions require a plain-English, one-question-at-a-time interview with realistic options, consequences, and a recommendation. Minor non-material implementation details may be decided technically and documented.

## G. Change history

### 2026-11-21 — Initial master tracker created

- **What changed:** Created this single roadmap after finding no existing six-stage security-roadmap document. Recorded all six master stages, the Stage 2 branch tree, Decisions 1–2, recovery Steps 1–6, unresolved findings, and the exact next step.
- **Stages/branches affected:** Roadmap-wide documentation; no master stage or branch was completed, reopened, removed, or reordered.
- **Why:** Preserve the original roadmap while the retry-policy review and resumable-recovery branch both remain unfinished.
- **Decisions/tasks:** Recorded prior user Decisions 1 and 2; no new product decision was made during documentation.
- **Completion reporter:** Stage 1, 2A, and 2B-1 completion/test evidence is from prior AI/user-supplied reports. It was not independently verified by test execution in this task.
- **Independent inspection:** Existing documentation was inspected for roadmap evidence. The 2B-1R source findings had been directly inspected earlier in the current review. No tests, live pairing, builds, deployments, production operations, or application/test edits were performed for this tracker.

### 2026-11-21 — Recovery Step 1 initiation decided

- **What changed:** Recorded Decision 3 requiring an explicit phone **Resume pairing** action and prohibiting automatic continuation. Updated the current position and next interview question.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 1 remains in progress. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve the user's choice to control when interrupted pairing resumes.
- **Decision/task:** User selected Option B from the Recovery Step 1 initiation interview. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer in the current interview. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Recovery authorization restricted to the original phone

- **What changed:** Recorded Decision 4 limiting recovery to the original phone signed into the same account and updated the next Recovery Step 1 question.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 1 remains in progress. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Prevent another phone from claiming an interrupted pairing using only the account sign-in.
- **Decision/task:** User selected original-phone-only recovery. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Recovery leaving and cancellation behavior decided

- **What changed:** Recorded Decision 5 providing separate **Not now** and **Cancel pairing** actions and updated the next Recovery Step 1 question.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 1 remains in progress. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve recovery after an ordinary exit while giving the user deliberate control to end the attempt.
- **Decision/task:** User selected Option A: provide both Not now and Cancel pairing. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Recovery retry boundary decided

- **What changed:** Recorded Decision 6 allowing limited automatic read-only status checks while requiring explicit Resume before any state-changing retry. Updated the next Recovery Step 1 question.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 1 remains in progress. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Discover whether an interrupted operation succeeded without blindly repeating it or removing user control.
- **Decision/task:** User selected status-only automatic checks. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Minimal recovery messaging selected

- **What changed:** Recorded Decision 7 choosing a minimal unfinished-pairing message with Resume and updated the final Recovery Step 1 question.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 1 remains in progress. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve the user's preference for a short phone message without detailed partial-progress information.
- **Decision/task:** User selected Option A: minimal messaging. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Recovery Step 1 behavior decisions completed

- **What changed:** Recorded Decision 8 for quiet laptop waiting with on-inspection status. Marked only Recovery Step 1 decisions complete and set Step 2 to pending user approval.
- **Stages/branches affected:** Stage 2 / 2BR remains active. Step 1 is not implementation-complete; Step 2 has not started. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve the completed behavior choices while requiring user review before advancing.
- **Decision/task:** User selected quiet laptop waiting. No implementation or Step 2 interview was approved by that choice alone.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Recovery Step 1 approved; Step 2 interview opened

- **What changed:** Recorded Decision 9 approving only the Step 1 behavior design and authorizing the Step 2 persistence interview. Updated branch and current-position statuses.
- **Stages/branches affected:** Stage 2 / 2BR Step 1 is complete as a design; Step 2 is active. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve the user's explicit approval while preventing implementation or premature progression to Step 3.
- **Decision/task:** User approved Step 1 and authorized Step 2. No implementation was approved.
- **Evidence:** Approval recorded directly from the user's response. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Restart durability decided for interrupted pairing

- **What changed:** Recorded Decision 10 requiring an interrupted pairing to survive laptop server and Windows restarts while forbidding automatic resumption, and moved the Step 2 interview to the controlled-lifetime question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 2; Step 2 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve recovery from a partial pairing across ordinary restarts without granting any automatic retry or wide-open retention.
- **Decision/task:** User selected Option B: durable remembrance with quiet waiting and explicit phone Resume. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — One-day recovery lifetime decided

- **What changed:** Recorded Decision 11 setting a roughly one-day recovery lifetime measured from interruption, never extended by restarts or retries, and moved the Step 2 interview to the remaining retention question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 2; Step 2 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Keep resumable recovery usable across ordinary interruptions while ensuring unfinished information still expires.
- **Decision/task:** User selected Option B: roughly one day. Only this roadmap was edited; no implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. No code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Single waiting attempt and confirmed replacement decided

- **What changed:** Recorded Decision 12 limiting a laptop to one remembered interrupted attempt and requiring a plain warning plus confirmation before a genuinely new pairing replaces it. Moved the Step 2 interview to the disposal question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 2; Step 2 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Prevent a remembered recovery from competing with a newer pairing, while ensuring a harmless early failure cannot destroy a recoverable attempt.
- **Decision/task:** User selected Option A. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Prompt erasure and read-time expiry decided; Step 2 decisions complete

- **What changed:** Recorded Decision 13 requiring prompt erasure of remembered recovery information when an attempt ends, read-time expiry enforcement, and treating failed deletion as unusable. Marked Recovery Step 2 persistence decisions complete and awaiting user review.
- **Stages/branches affected:** Stage 2 / 2BR remains active. Step 2 is not approved or implementation-complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Close the persistence interview without leaving stale recovery records that could later be offered for Resume.
- **Decision/task:** User selected Option A. No implementation was approved and Step 3 was not started.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Step 2 approved; Step 3 interview opened

- **What changed:** Recorded Decision 14 approving the Recovery Step 2 persistence design (Decisions 10–13) and authorizing Recovery Step 3 as a design-only interview. Marked Step 2 complete and Step 3 active.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 3; Step 3 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve the user's explicit approval while preventing implementation or premature progression to Step 4.
- **Decision/task:** User approved Step 2 and authorized Step 3. No implementation was approved.
- **Evidence:** Approval recorded directly from the user's response. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Damaged recovery information policy decided

- **What changed:** Recorded Decision 15 treating unreadable or incomplete recovery information as unusable with a plain explanation, fresh pairing, and a diagnostic note, never salvage. Moved Step 3 to the readable-but-inapplicable question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 3; Step 3 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Uphold the positively-verified-progress rule where the information is least trustworthy, without over-alarming users over ordinary corruption.
- **Decision/task:** User selected Option B. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Mismatched recovery records refused

- **What changed:** Recorded Decision 16 refusing readable recovery records that name a different account or a non-matching device identity, with a brief explanation and a fresh pairing offered instead of adoption. Moved Step 3 to the conflicting-online-state question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 3; Step 3 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Keep recovery bound to the original laptop, account, phone, and attempt, and avoid treating a copied or restored data folder as legitimate pairing authority.
- **Decision/task:** User selected Option A. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Online account made authoritative for online facts

- **What changed:** Recorded Decision 17 making the online account authoritative for online facts, continuing only from confirmed progress, stopping on contradiction, and never re-registering automatically. Moved Step 3 to the clock-trust question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 3; Step 3 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Keep the lost-answer case recoverable while preventing stale local beliefs from driving repeated online changes.
- **Decision/task:** User selected Option A. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Account-based attempt age decided; Step 3 decisions complete

- **What changed:** Recorded Decision 18 making the online account the authority for the attempt's age, with the local clock used only to avoid offering obviously stale recovery. Marked Recovery Step 3 decisions complete and awaiting user review.
- **Stages/branches affected:** Stage 2 / 2BR remains active. Step 3 is not approved or implementation-complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Prevent a forged or broken laptop clock from extending or destroying recovery while keeping the one-day limit meaningful.
- **Decision/task:** User selected Option B. No implementation was approved and Step 4 was not started.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, live state, or production systems were changed.

### 2026-11-21 — Step 3 approved with clarifications; Step 4 opened

- **What changed:** Recorded Decision 19 approving Recovery Step 3 (Decisions 15–18) with two clarifications that bind Step 4: online registration alone never proves the pairing transaction complete, and the local clock never has final authority over expiry. Marked Step 3 complete and Step 4 active.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 4; Step 4 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve the user's explicit approval and record the progress-granularity and time-authority constraints before architecture is discussed.
- **Decision/task:** User approved Step 3 with clarifications and authorized Step 4 as a design-only interview. No implementation was approved.
- **Evidence:** Approval and clarifications recorded directly from the user's response. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Account made authoritative with display-only local copy

- **What changed:** Recorded Decision 20 placing authoritative attempt state, per-step progress, and validity decisions in the online account while the laptop keeps only a non-authoritative display copy. Moved Step 4 to the identity-proof question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 4; Step 4 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Give the account sole authority over attempt validity and progress while preserving the approved offline waiting status without letting a local file authorize recovery.
- **Decision/task:** User selected Option C. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Attempt-scoped phone recovery secret decided

- **What changed:** Recorded Decision 21 requiring a dedicated attempt-scoped recovery secret held by the original phone and verified by the account, rejecting account-sign-in-only, identity-string-only, and laptop-confirmation approaches. Moved Step 4 to the progress-confirmation question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 4; Step 4 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Require proof of possession for the original phone without adding laptop interaction, while granting nothing beyond resuming that one attempt.
- **Decision/task:** User selected Option C. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Per-operation progress recording decided

- **What changed:** Recorded Decision 22 requiring an intent record before each state-changing step and a verified-completion record afterwards, with "started but unconfirmed" treated as unknown rather than done or absent. Moved Step 4 to the unknown-step resolution question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 4; Step 4 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Satisfy the per-operation progress granularity required by Decision 19 while ensuring a lost answer never becomes false success.
- **Decision/task:** User selected Option C. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Unknown-step resolution decided

- **What changed:** Recorded Decision 23 resolving "started but unconfirmed" steps by verifying the intended result, acting only on proof and stopping when the result cannot be determined. Moved Step 4 to the account-side contents question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 4; Step 4 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Prevent an unknown outcome from becoming either blind repetition or false success.
- **Decision/task:** User selected Option C. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Account-side record bounded

- **What changed:** Recorded Decision 24 limiting the account-side attempt record to identities, times, per-step states, evidence references, and a verifier for the phone secret, excluding credentials, tokens, and any copy of the secret. Moved Step 4 to duplicate-operation prevention.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 4; Step 4 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Provide exactly the evidence recovery needs without concentrating secrets the design does not require the account to hold.
- **Decision/task:** User selected Option C. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Duplicate-execution prevention decided

- **What changed:** Recorded Decision 25 requiring one active Resume per attempt plus a step-scoped key whose repeated presentation returns the earlier outcome. Moved Step 4 to the cancellation-authority question.
- **Stages/branches affected:** Stage 2 / 2BR remains active at Recovery Step 4; Step 4 is not complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Make duplicate effects structurally impossible across double taps, retries, lost responses, and app restarts.
- **Decision/task:** User selected Option D. No implementation was approved.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Cancellation authority decided; Step 4 decisions complete

- **What changed:** Recorded Decision 26 allowing cancellation from the original phone or from the laptop's own interface with a plain confirmation, with the account recording the cancellation. Marked Recovery Step 4 decisions complete and awaiting user review.
- **Stages/branches affected:** Stage 2 / 2BR remains active. Step 4 is not approved or implementation-complete. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Provide an exit path when the original phone is unavailable, while keeping cancellation a recovery-ending action that grants no access.
- **Decision/task:** User selected Option B. No implementation was approved and Step 5 was not started.
- **Evidence:** Decision recorded directly from the user's answer. Only this roadmap was edited; no code, tests, credentials, schemas, live state, or production systems were changed.

### 2026-11-21 — Step 4 approved; Step 5 limited to implementation planning

- **What changed:** Recorded Decision 27 approving Recovery Step 4 (Decisions 20–26), accepting both stated consequences, and authorizing Step 5 only to prepare a written implementation plan. Added three binding requirements: idempotency limits across systems, genuine authorization for laptop-initiated cancellation, and preservation of the authority boundaries.
- **Stages/branches affected:** Stage 2 / 2BR moves to Recovery Step 5 planning; Step 5 is not approved for implementation. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Freeze the approved architecture and constrain planning work before any code is touched.
- **Decision/task:** User approved Step 4 and authorized planning only. No code, schema, migration, test, or configuration change is authorized.
- **Evidence:** Approval, consequences, and requirements recorded directly from the user's response. Only this roadmap was edited; no source, tests, schemas, credentials, live state, or production systems were changed.

### 2026-11-21 — Recovery Step 5 implementation plan prepared

- **What changed:** Completed the read-only investigation and wrote `RECOVERY_IMPLEMENTATION_PLAN.md`, covering the verified current behavior, migration 0014, account endpoints, laptop and phone changes, tests, compatibility, regression risks, and explicit handling of Decision 27's three requirements.
- **Stages/branches affected:** Stage 2 / 2BR remains at Recovery Step 5, plan stage only. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Satisfy the user's requirement for a detailed, reviewable plan naming affected files, functions, endpoints, tables, and tests before any implementation.
- **Decision/task:** No new product decision was made. Two flagged items await approval: a phone-generated secret instead of a server-issued one, and a new read-only refresh-session status endpoint. No code, schema, migration, test, or configuration changed.
- **Evidence:** Read-only inspection of `server.py`, `online_backend.py`, migrations through 0013, the Flutter pairing flow and dependencies, and the existing test harness. No tests were run, because no behavior changed. Only the roadmap and the new plan document were written.

### 2026-11-21 — Decision 21 amended; Recovery Step 5 plan revised; one transport decision opened

- **What changed:** Recorded the user's explicit approval of the phone-generated recovery secret as an amendment to Decision 21, preserving the original decision text and adding the seven binding safeguards. Revised `RECOVERY_IMPLEMENTATION_PLAN.md` to: correct the recovery step catalogue to the verified execution order; split online refresh-session creation from local token storage; replace the original six-step model with per-operation intent, independent verification, and exact-artifact compensation; add a six-question assessment of the refresh-session status check; review migration 0014, testing categories, and the rollout matrix. Updated the header, branch tree, Step 5 entry, findings, and current position.
- **Stages/branches affected:** Stage 2 / 2BR remains at Recovery Step 5, plan stage only; Steps 1–4 remain approved and unchanged. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Freeze the user's approved secret-generation change, remove planning inaccuracies that would have produced a wrong recovery order, and make duplicate/ambiguous outcomes explicit before any code is authorized.
- **Decision/task:** The user approved the phone-generated secret and its safeguards. No other product decision was made. One architecture decision is now recorded as open: how the original phone reaches the laptop to deliver a resume ticket after an app restart or network change. The revised plan recommends same-network Resume and does not add a standalone refresh-session endpoint.
- **New verified findings:** `save_online_refresh_token` swallows every write failure; the real side-effect order differs from the first plan's catalogue; `create_device_session` commits revocation and token creation separately; `issue_session` always creates a new local row; `refresh_tokens` can answer “live session exists” but not “the laptop holds it”; the phone saves a pin only after successful pairing and discards a saved address without one.
- **Evidence:** Read-only inspection of `server.py` (`pair_device`, `save_active_pairing`, `request_online_refresh_token`, `save_online_refresh_token`, `issue_session`, `_pairing_session_transaction`), `online_backend.py` (`register_device`, `create_device_session`, `create_refresh_token`, `refresh_tokens` schema, `list_devices`, `revoke_device`), migration `0013`, and the Flutter `api_service.dart` / `laptop_trust.dart` pairing and pin paths. No tests were run because no behavior changed. Only `SECURITY_REVIEW_MASTER_ROADMAP.md` and `RECOVERY_IMPLEMENTATION_PLAN.md` were modified; no source, test, schema, migration, configuration, credential, or production system was touched.

### 2026-11-21 — Option A recorded; discovery, pinning, and exact compensation resolved

- **What changed:** Recorded Decision 28 selecting same-network Resume over a pinned local TLS connection, with the account remaining authoritative and no remote/public Resume transport. Revised `RECOVERY_IMPLEMENTATION_PLAN.md` to add a phone-side pending certificate pin established during the original check-code pairing (not trust-on-first-use), a read-only pinned locator for stale addresses and multiple J-Cloud laptops, a LAN-only laptop resume endpoint, and exact row-ID correlation for refresh-token and local-session compensation. Removed the account-stored certificate fingerprint and all timestamp-window attribution. Updated the roadmap header, branch tree, Step 5 entry, findings, and current position.
- **Stages/branches affected:** Stage 2 / 2BR remains at Recovery Step 5, plan stage only; Steps 1–4 and Decisions 1–27 remain unchanged. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Option A was selected. The existing pairing process proves the laptop certificate during the check-code exchange but saves the pin only after success, so an interrupted pairing has no durable trusted identity. Timestamp windows also could not prove which refresh token belonged to the recovery operation.
- **Decision/task:** The user selected Option A. The plan now records the pending pin, pinned rediscovery, LAN-only resume, and exact artifact IDs. No implementation was approved; selecting Option A is not plan approval.
- **New verified findings:** the laptop certificate is persistent and its SHA-256 is bound into the pairing commitment and code; the phone saves a pin only on successful `/pair`; discovery currently scans only `.200`–`.220` and refuses without a confirmed pin; `create_refresh_token` has no `RETURNING id`, so recovery needs a transactional perform path; the account already has `is_remote_cloudflare_request` to reject tunnel/relay callers.
- **Evidence:** Read-only inspection of `server.py` (LAN certificate creation, commitment/code derivation, `is_remote_cloudflare_request`, pair flow) and the Flutter `api_service.dart` / `laptop_trust.dart` discovery, commitment, pinning, and save paths. No tests were run because no behavior changed. Only the two planning documents were modified; no source, test, schema, migration, configuration, credential, or production system was touched.

### 2026-11-21 — Refresh-token race and real subnet discovery resolved in the Step 5 plan

- **What changed:** Recorded the final technical challenge's resolutions in `RECOVERY_IMPLEMENTATION_PLAN.md`: a shared per-device `jcloud_auth.devices` row lock for every laptop refresh-token and device-status mutation (with a one-transaction `create_device_session`), the four lost-response cases and their exact-row compensation conditions, and a native interface prefix-length discovery strategy with strict bounds. Updated the roadmap header, verified findings, remaining-finding notes, current position, and exact next step. No new product decision was made.
- **Stages/branches affected:** Stage 2 / 2BR remains at Recovery Step 5, plan stage only; Steps 1–4 and Decisions 1–28 remain unchanged. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Locking the recovery-attempt row does not stop another backend route from inserting a refresh token after recovery's snapshot and before its commit. The plan's assumed `/24` was also unsupported: Dart cannot read interface prefix lengths, and the current discovery sweep covers only `.200`–`.220`. Both issues could have produced a false safety claim or an unrecoverable Resume.
- **Decision/task:** No new user decision. The selected mechanisms are technical safety resolutions: the existing device row is the exact shared lock object; native `java.net.NetworkInterface.getInterfaceAddresses()` supplies real IPv4 prefix lengths; scanning is bounded to 1,024 probes per interface and 2,048 total, with the phone's own `/24` only on networks larger than `/22`. The plan is still awaiting the user's separate final approval; no implementation is authorized.
- **New verified findings:** no shared token synchronization exists today; `create_device_session` commits revocation and insertion separately; `/auth/refresh` has no `FOR UPDATE`; `revoke_device` and `delete_account` take no shared lock; `reactivate` uses a device-row lock and `register_device` a user advisory lock; `/auth/phone-refresh` uses a separate `phone_sessions` table; no cleanup worker mutates laptop refresh tokens; `MainActivity` already has a MethodChannel and `ACCESS_NETWORK_STATE` is declared.
- **Evidence:** Read-only inspection of `online_backend.py` (`create_device_session`, `create_refresh_token`, `/auth/device-session`, `/auth/refresh`, `_revoke_family`, `revoke_device`, `delete_account`, `reactivate`, `register_device`, `refresh_tokens` schema), `MainActivity.kt`, the Android manifest, and the Flutter network/discovery paths. The `java.net.NetworkInterface` capability is a platform API fact, not a real-device test. No tests were run because no behavior changed. Only `SECURITY_REVIEW_MASTER_ROADMAP.md` and `RECOVERY_IMPLEMENTATION_PLAN.md` were modified; no source, test, schema, migration, configuration, credential, or production system was touched.

### 2026-11-21 — Complete lock order and exact `/31`–`/32` discovery clarified

- **What changed:** Revised `RECOVERY_IMPLEMENTATION_PLAN.md` Sections 3.4, 5, 7.2–7.6, 13–16 with a complete user-first lock order, exact affected functions/endpoints, nonexistent-device registration handling, deadlock/timeout rollback and unknown-state behavior, AST/SQL locking-contract requirements, PostgreSQL staging checks, and exact `/31`, `/32`, and oversized-subnet behavior. Updated the roadmap header, branch status, verified findings, remaining risks, current position, and exact next step.
- **Stages/branches affected:** Stage 2 / 2BR remains at Recovery Step 5, plan stage only; Steps 1–4 and Decisions 1–28 remain unchanged. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** A device-row lock alone could still permit a user-row/child-row circular wait with account deletion, and the earlier `/31` wording could have caused the phone to probe itself. The previous proposed partial `/24` scan on oversized networks was also a guessed fallback and has been removed from the current design.
- **Decision/task:** No new user/product decision. Proposed registration order: user advisory → user `FOR KEY SHARE` → device upsert. Device-scoped order: user `FOR KEY SHARE` → device `FOR UPDATE` → attempt `FOR UPDATE` when applicable → token rows. Account deletion: user `FOR UPDATE` → ascending `device_id` device locks → refresh tokens → relay/notification records → user deletion. Deadlock/lock timeout means rollback and unconfirmed/unknown, never success or automatic replay. A five-second transaction-local recovery lock timeout is proposed, not implemented.
- **New verified findings:** exact current locking/upsert behavior in `register_device`, `create_device_session`, `refresh_access_token`, `revoke_device`, `reactivate_device`, `delete_account`, and `phone_refresh`; `devices` and `refresh_tokens` have `ON DELETE CASCADE` user foreign keys; `phone_refresh` locks `phone_sessions` before a user-FK insert. These support an inferred lock-inversion risk, not a reproduced deadlock. No current code implements the proposed complete order.
- **Evidence:** Read-only source inspection of `online_backend.py` and review of the two planning documents. No tests, live database access, implementation, commits, pushes, deployments, or production operations were performed. Only the two planning documents were changed; all pre-existing modified and untracked work was left untouched.

### 2026-11-21 — Final-approval preflight schema qualifier correction

- **What changed:** Corrected the operative implementation plan's lock target from `jcloud_auth.devices` to `public.devices`, matching the actual backend and migrations. Added this note rather than rewriting the earlier history entry that used the incorrect qualifier.
- **Stages/branches affected:** Stage 2 / 2BR remains at Recovery Step 5, final-approval interview only. All approved decisions and master-stage statuses are unchanged.
- **Why:** Prevent an implementation from qualifying the device lock with a schema that the project does not use.
- **Decision/task:** No product or security decision; documentation-only technical correction.
- **Evidence:** Direct read-only source and migration inspection. No application code, tests, schemas, migrations, configuration, production system, commit, push, or deployment was changed.

### 2026-11-21 — Final approval-gate clarifications recorded; implementation still not approved

- **What changed:** Added Recovery Step 5 plan Section 17 and related testing/preflight language. Recorded the owner's six interview choices: staged implementation, required existing authentication/device changes, no less-secure recovery fallbacks, honest partial outcomes with exact cleanup, local-only testing, and stopping at failed checkpoints. Added three binding clarifications: focused phone-refresh/account-deletion/revocation writer inspection with no unnecessary phone-auth redesign; 0014 upgrade/downgrade execution only on disposable local databases after documenting the exact removed objects/data; and mandatory inspected, executed, reported, retested checkpoint completion criteria.
- **Stages/branches affected:** Stage 2 / 2BR remains at Recovery Step 5, final approval gate presented and awaiting explicit final approval. Steps 1–4 and Decisions 1–28 are unchanged. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Ensure implementation cannot broaden phone authentication changes, destroy valuable data during downgrade testing, or declare checkpoints complete from unexecuted or unavailable tests.
- **Decision/task:** Clarification requirements for the existing approval gate, not new product decisions and not implementation approval. Downgrade removes only `jcloud_recovery.resume_tickets`, `step_keys`, `attempt_steps`, `attempts`, and then the empty guarded schema; no pre-existing user/account/device/session/relay/notification/subscription/payment data. Unavailable tests must be reported and cannot be treated as passes.
- **Evidence:** Documentation edits only to `RECOVERY_IMPLEMENTATION_PLAN.md` and this roadmap. No application code, tests, migration files, schemas, configuration, dependencies, credentials, live database, production system, commit, push, or deployment was changed.

### 2026-11-21 — Recovery Step 5 local implementation explicitly approved

- **What changed:** The owner explicitly approved the final Recovery Step 5 implementation scope at the approval gate, including all saved clarifications. Authorization is limited to staged local implementation and testing; deployment, production migration, commits, and pushes remain prohibited. Updated the plan and roadmap status; Checkpoint 1 is active.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 5 moves from final approval gate to local implementation Checkpoint 1. Steps 1–4 and Decisions 1–28 remain unchanged. Stage 2B-1R remains paused and unfinished; all master-stage statuses are unchanged.
- **Why:** Preserve the exact authorization boundary and mandatory checkpoint gates before backend edits begin.
- **Decision/task:** Explicit final implementation approval from the owner's quoted instruction. Checkpoint 1 must complete its writer inventory, inspections, executed focused tests, and issue resolution before dependent stages. Unavailable tests are not passes.
- **Evidence:** Approval recorded directly from the owner's response. Only the two planning documents were updated to record it; no application code, test, migration, database, configuration, dependency, production system, commit, push, or deployment was changed by this status update.

### 2026-11-21 — Checkpoint 1 blocked by additional push-writer lock inversion

- **What changed:** The mandatory read-only writer inventory found that `jcloud_push_b1.py` locks `public.phone_sessions` before paths that insert account-owned push registration/test rows. Those inserts need the user foreign-key lock, while account deletion holds the user lock and later cascades through those child rows. This is the same class of circular wait the approved Checkpoint 1 design must prevent. The file was not named in the final approved scope, so implementation is blocked pending the owner's explicit additional-file decision.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 5 remains in Checkpoint 1, blocked before application-code edits. Checkpoints 2–5 have not started. All previous decisions and master-stage statuses are unchanged.
- **Why:** Preserve the approval boundary and do not silently expand scope or claim account-deletion lock safety while a concrete inverse writer remains.
- **Decision/task:** Owner must choose between a minimal additional-file correction—user `FOR KEY SHARE` before the existing phone-session lock, with the already-planned AST/SQL contract coverage—or pausing implementation. No phone/push authentication redesign is proposed. Other inspected relay, payment, phone-token-creation, and laptop-presence paths were documented as already user-first or lacking the inverse sequence.
- **Evidence:** Direct read-only inspection of `jcloud_push_b1.py`, `online_backend.py`, and migrations 0003/0004/0007/0013. No deadlock was reproduced and no live database was accessed. Only the two planning documents were updated; no application code, tests, migration, configuration, dependency, production system, commit, push, or deployment was changed.


### 2026-11-22 — Push-writer scope approved; Checkpoint 1 locally complete

- **What changed:** The owner selected Option A, approving only the minimal `jcloud_push_b1.py` user-first correction and its existing locking-contract coverage. Implemented the Checkpoint 1 shared user/device lock order, one-transaction laptop device-session replacement, locked refresh re-reads, rollback on failures, and phone/push user-first boundaries. Added `test_refresh_locking_contract.py` and updated the lifecycle database double without weakening its assertions.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 5 Checkpoint 1 is complete at the local gate; Checkpoint 2 is next. Steps 1–4, Decisions 1–28, Stage 2B-1R, and all other master-stage statuses are unchanged.
- **Why:** Close the identified token insertion and user-FK lock-inversion races while preserving existing authentication, ownership, plan-limit, and reuse-family behavior.
- **Decision/task:** Explicit owner approval for the additional file only; no new product decision. Local authorization remains limited to Recovery Step 5 implementation/testing with no deployment, production migration, commit, or push.
- **Evidence:** 62 focused tests passed across four commands (14 locking, 5 device/account lifecycle, 9 auth-failure, 14 local-renewal, and 20 relay-lifecycle). Edited backend modules compile. Server-import test runs logged `WinError 10048` for the already-occupied discovery UDP port without failing those tests. No PostgreSQL database was accessed; real contention, FK/deadlock behavior, RLS, and migration execution remain unverified and are not claimed as passing.

### 2026-11-22 — Checkpoint 2 locally complete: migration 0014 and account recovery service

- **What changed:** Added migration `0014_recovery_attempts.py` with the four approved recovery tables, RLS/revokes, uniqueness and expiry constraints, and a guarded downgrade. Added the ten account-side recovery endpoints to `online_backend.py`, covering attempt creation/idempotency/replacement, phone Resume, single-use ticket claim, step intent/perform/complete/verify, cancellation, and display-only summary. The refresh-session perform path uses user `FOR KEY SHARE` → device `FOR UPDATE` → attempt `FOR UPDATE` → exact token rows, a transaction-local 5-second lock timeout, exact-id revocation, and no automatic replay. A new generation retains the original snapshot plus the prior exact token id, so a newer session stops as `recovery_superseded` without revocation. Verification is `READ ONLY`. Evidence is a strict per-step allowlist; no secret, ticket, work value, or token is stored or logged.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 5 Checkpoint 2 is complete at the local gate; Checkpoint 3 (laptop recovery) is next. Steps 1–4, Decisions 1–28, Stage 2B-1R, and all other master-stage statuses are unchanged.
- **Why:** Implement the account-authoritative state, expiry, correlation, and compensation behavior needed before any laptop or phone work can be built safely.
- **Decision/task:** Follow the approved plan without adding a new public route or transport. No new product decision was required. Local authorization remains limited to Recovery Step 5 implementation/testing with no deployment, production migration, commit, or push.
- **Evidence:** 10 state-machine tests and 13 SQL/AST contract tests passed; the existing 13 locking-contract tests and 28 device/account/auth regressions also passed (51 total across the two commands). Python compilation passed. Migration upgrade/downgrade, real lock contention, deadlock/lock-timeout behavior, foreign-key locking, isolation, and RLS were not executed and remain required PostgreSQL staging checks. No production system, database, commit, push, or deployment was touched.

### 2026-11-22 — Checkpoint 3 locally complete: laptop recovery path

- **What changed:** Added `jcloud_pairing_recovery.py` with the fixed step catalogue, strict optional-recovery-object validation, and a single-attempt account client. Wired the `/pair` transaction to create the attempt before side effects, record `intent` → perform → `complete` for every existing step, stop on unknown attempt-creation outcomes while allowing only a definitive 404/501 downgrade, check refresh-token persistence, and preserve exact ids for compensation. The attempt survives pairing-session cleanup; the DPAPI display copy is display-only; `system_status` and the tray expose waiting/cancel states. Added the LAN-only, pinned `POST /api/v1/system/pair/resume` endpoint, which accepts no code and claims the ticket using the laptop's own persisted device id plus the phone-supplied account token.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 5 Checkpoint 3 is complete at the local gate; Checkpoint 4 (phone/Android) is next. Steps 1–4, Decisions 1–28, Stage 2B-1R, and all other master-stage statuses are unchanged.
- **Why:** Give the laptop an honest, non-retrying recovery actor whose authority still comes entirely from the account and the phone's explicit Resume.
- **Decision/task:** Followed the approved plan; no new product decision. The resume request takes the laptop device id from the laptop's persisted identity instead of trusting a phone-supplied value. Local authorization remains limited to Recovery Step 5 implementation/testing with no deployment, production migration, commit, or push.
- **Evidence:** 53 tests passed across four commands (`test_pairing_recovery_client` 9, `test_pairing_recovery` 5, `test_pairing_identity` 25, `test_local_renewal` 14). Python compilation passed. Real LAN TLS, ticket delivery, a physical phone, PostgreSQL, and an actual interrupted pairing were not executed and are not claimed as passes.

### 2026-11-22 — Checkpoint 4 locally complete: phone/Android recovery path

- **What changed:** Added native IPv4 interface enumeration (address plus real prefix length, no runtime permission), pure bounded scan planning with `/31` peer-only and `/32` no-scan behavior and no `/24` fallback, the account-bound secure-storage recovery draft with the pending pin written before `/pair`, and a read-only pinned locator that only calls `GET /api/v1/health`. The phone sends the recovery object, distinguishes the recovery refusal codes, shows only explicit Resume/Cancel controls, and performs a read-only pending lookup after launch or Not now. No automatic Resume or state-changing discovery was added.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 5 Checkpoint 4 is complete at the local gate; Checkpoint 5 (final local verification/evidence) is next. Steps 1–4, Decisions 1–28, Stage 2B-1R, and all other master-stage statuses are unchanged.
- **Why:** Give the original phone a safe, read-only way to find the original laptop by its pinned identity and to resume only after an explicit user action.
- **Decision/task:** Followed the approved plan; no new product decision. The saved pending address is tried first as a separate pinned probe; discovery never guesses a prefix, never accepts a health reply without the pinned TLS handshake, and never calls pairing endpoints.
- **Evidence:** `flutter analyze lib` reported no issues. 68 Dart tests passed across seven pairing/recovery suites, and the seven backend modules passed 87 tests with Python compilation clean. Native MethodChannel enumeration, OEM prefix values, real secure storage, pinned TLS, a real LAN scan, physical devices, a live account, ticket delivery, and PostgreSQL remain unexecuted deployment-blocking checks, not passes.

### 2026-11-22 — Checkpoint 5 locally complete: final verification and evidence

- **What changed:** Re-ran the approved local verification after the last phone edit and inspected the complete change set. No implementation scope was expanded and no application behavior changed during this checkpoint.
- **Stages/branches affected:** Stage 2 / 2BR Recovery Step 5 Checkpoints 1–5 are complete at the local gate; deployment-blocking verification remains outstanding. Steps 1–4, Decisions 1–28, Stage 2B-1R, and all other master-stage statuses are unchanged.
- **Why:** Establish that the staged local work compiles, passes its focused and regression suites, and is honestly documented before any separate deployment or staging decision.
- **Decision/task:** No new product decision. Local implementation is complete; PostgreSQL staging, disposable-database migration execution, physical-device checks, deployment, production migration, commit, and push are not authorized and were not performed.
- **Evidence:** `py_compile` passed for the four edited backend modules. 130 tests passed across the ten approved Python modules, and 68 Dart tests passed across seven pairing/recovery suites; `flutter analyze lib` reported no issues. Change inspection found backend edits limited to `server.py`, `online_backend.py`, and the approved `jcloud_push_b1.py` correction, plus the named new recovery modules/tests/migration; phone edits are limited to the recovery-related `MainActivity.kt`, `api_service.dart`, `pairing_screen.dart`, and `root_shell.dart` plus three new services/models and one test. No migration, schema, configuration, dependency, production system, commit, push, or deployment was touched. Real PostgreSQL locking/RLS/migration behavior, native Android enumeration, secure storage, pinned TLS, LAN discovery, ticket delivery, and physical-device pairing remain unverified and are not claimed as passes.

### 2026-11-23 — R6 planning-document approval recorded (R6-PLAN-APPROVAL-001)

- **What changed:** Recorded planning-document approval `R6-PLAN-APPROVAL-001`. The owner approved **J-Cloud R6 Plan v2.7 (W-1)** as the planning baseline only, accepting the consolidated plan, its test catalogues (R1-01–R1-18, R2-01–R2-20, R3-01–R3-18, R4-01–R4-25, R5-01–R5-20, X-01–X-10, G6-01–G6-41, G7N-01–G7N-22, G7A-01–G7A-27 with G7A-20a–e, and G4-INV-01–G4-INV-07), authorization boundaries A1–A14, evidence requirements, the pre-execution dependency register PX-01–PX-08, the gate sequence `P0 → G0 → G1 → G2 → G3/G4/G5/G6 → G7-N → G7-A → G8 → G9`, non-waivable blockers B-01–B-17, and the W-1 wording correction to the §9.1 P0 authorization entry.
- **Approval scope:** Planning-document approval only. It creates, implies, and schedules no execution; it authorizes no gate and no activity.
- **Exclusions:** This approval does not authorize R6 execution or the start of any gate; implementation, repair, refactoring or modification of R1–R5 or any other component; source or filesystem inspection, workspace access or repository operations; tests, scripts, builds, SQL, migrations or commands; database, relay, device, staging or production access; deployment, release or publication; roadmap, checkpoint, status or register mutation beyond this A2 recording; gate acceptance (GAD); or any claim that a security property is verified.
- **Preserved statuses:** R1–R5 remain NOT IMPLEMENTED / NOT TESTED. R6-P0 remains FAIL (no complete R1–R5 closure receipts). R6 execution remains NOT STARTED / BLOCKED, as do G0–G9. G4 restart protection (M1/M2) remains BLOCKED under PX-06; the G5 credential-state mapping remains UNKNOWN / BLOCKED under PX-07; G6 pre-execution dependencies PX-01, PX-02 and PX-03 remain OPEN; PX-04 (G7-N) and PX-05 (G7-A) remain OPEN; Decisions 1–20 bindings remain UNKNOWN under PX-08; critical blocker B-10 remains OPEN; production access remains prohibited; no security pass is claimed.
- **Unresolved dependencies:** PX-01–PX-08 and U-1–U-11 remain exactly as recorded in the approved plan. Nothing is resolved, waived or downgraded by this approval, and the plan's STOP conditions remain in force.
- **Change control:** R6 Plan v2.7 (W-1) is the approved planning baseline; earlier drafts are superseded planning history. Any change to a case ID, expected result, gate prerequisite, authorization boundary, blocker, dependency or status requires a new document version and separate owner approval. Silent edits are not permitted.
- **Why:** Persist the owner's planning-document approval so the approved baseline is traceable, without converting a plan approval into execution authorization or altering any implementation, verification or checkpoint status.
- **Decision/task:** A2 administrative recording only. No new product or security decision was made; no dependency or blocker was decided, resolved or waived.
- **Evidence:** A2 authorization limited to persisting `R6-PLAN-APPROVAL-001` into this roadmap. This section was appended; no existing roadmap entry, status or checkpoint was modified. The authorization named the target as `SECURITY_REVIEW_ROADMAP`; `SECURITY_REVIEW_MASTER_ROADMAP.md` is the project's only security-review roadmap document and was treated as that target, with no new file created. No source code was inspected, no tests or commands were run, no database or environment was accessed, no correction was implemented, and nothing was deployed. A3 was not authorized and was not used.

### 2026-11-23 — PX-08 Option B document-control selection recorded

- **What changed:** Recorded the owner's selection of PX-08 Option B. The current `SECURITY_REVIEW_MASTER_ROADMAP.md`, including the 2026-11-23 `R6-PLAN-APPROVAL-001` append, is the controlling record for Decisions 1–28.
- **Historical provenance:** `4a11ba7f4956ddc11cd7c60599b28365eaaceac7abbba6bf2559b4c43b3cce6e` is preserved solely as the historical SHA-256 hash of the pre-approval roadmap snapshot. It is not the hash of the amended roadmap and was not used as proof that the post-approval snapshot was unchanged.
- **Controlling pre-PX-08-record snapshot SHA-256:** `ac1e444401573873ffa3e8e902286e98b3284e5aeefb8b5f61de24d260840924`. This hash identifies the exact bytes of the complete 1,003-line roadmap containing `R6-PLAN-APPROVAL-001` at lines 993–1003, immediately before this PX-08 entry was appended and excluding this entry.
- **PX-08 status:** **OPEN — Option B selected; Decisions 1–20 mapping outstanding.** PX-08 cannot be fully closed until Decisions 1–20 have been transcribed into the decision-to-topic mapping and independently verified under separate authorization. This action did not transcribe or verify those decisions.
- **R6 planning baseline:** J-Cloud R6 Plan v2.7 (W-1) remains the immutable, approved planning baseline. This administrative action does not amend it.
- **Scope and preserved statuses:** A2 append-only administrative recording only. No existing decision, requirement, gate criterion, dependency, blocker, operational status, or checkpoint was changed. R1–R5 remain NOT IMPLEMENTED / NOT TESTED; R6-P0 remains FAIL; R6 execution and G0–G9 remain NOT STARTED / BLOCKED; B-10 remains OPEN; production access remains PROHIBITED; no security pass is claimed.
- **Evidence and baseline limitation:** Pre-edit checks confirmed the intended master roadmap, 1,003 lines, and the expected approval record at lines 993–1003, consistent with the available conversation evidence. No independently recorded SHA-256 for the complete post-approval, pre-PX-08-record snapshot had previously been supplied. The new pre-edit hash above records that snapshot prospectively; it is not retrospective proof that no earlier change occurred. No source code, unrelated workspace file, database, environment, device, deployment, or Git state was accessed or changed.

### 2026-11-25 — Permanent no-automatic-after-response rule decided; Topics 1 and 4 closed

- **What changed:** Appended Decision 29 making Option A permanent: no automatic same-code pairing retry after any HTTP response. Recorded the owner's rationale that `pairing_in_progress` cannot prove no changes occurred, including when it refers to this phone's own still-open abandoned session. Recorded fresh read-only Flutter evidence that the literal state is unknown to the phone, all remaining initial non-recovery 409 responses collapse to reactivation, and the pairing screen falsely says the laptop was removed and remains removed when the user declines.
- **Stages/branches affected:** Stage 2 / 2B-1R Topics 1 and 4 are closed by Decision 29. Topics 2 and 5 remain open as one initial-pairing question. The branch remains unfinished; no master-stage or branch status was changed. Recovery Step 5, Decision 25's recovery-specific in-progress behavior, PX-08, and all other approvals, blockers, dependencies, and statuses are unchanged.
- **Why:** Prevent an HTTP response that cannot establish safe early failure from triggering automatic repetition, and preserve the concrete false-user-message evidence needed for the remaining initial-pairing design question.
- **Decision/task:** The owner selected Option A permanently rather than as an interim rule. No implementation or defect correction was authorized or performed. The next interview question concerns only initial-pairing `pairing_in_progress`; the settled concurrent-Resume case is not reopened.
- **Evidence:** Read-only inspection of `my_cloud_app/lib/services/api_service.dart` lines 4828–4848 and 5153–5155, `my_cloud_app/lib/screens/pairing_screen.dart` lines 182–201 and 317–325, and a literal search of the Flutter `lib` directory for `pairing_in_progress`. No application code, tests, schemas, migrations, configuration, database, environment, device, deployment, commit, or push was changed or executed. Only this roadmap received the new decision and this append-only history entry.

### 2026-11-25 — Stage 2 design closeout prepared; pairing 409 finding and remaining decisions recorded

- **What changed:** Added Decision 30 (the Flutter client does not recognize `pairing_in_progress`), Decision 31 (code-driven initial-pairing 409 handling, honest busy presentation and stale-code disposition; Topics 2 and 5 closed), and Decision 32 (recommended laptop-wide single pairing transaction, owner ratification required). Added the consolidated Implementation readiness section with dependency-ordered packages, acceptance criteria, the Stage 2 issue register, and explicit escalation/verification limits. Reconciled the header, branch tree, branch-topic status and current-position wording with previously recorded local implementation and this design closeout.
- **Stages/branches affected:** Stage 2 / 2B-1R has all five retry-policy topics closed at design level but remains implementation- and verification-incomplete. Stage 2 / 2BR remains at Recovery Step 5 local completion with deployment-blocking verification outstanding; Step 6 remains not started. No unrelated master-stage, R6, PX or Recovery Step status was changed.
- **Why:** Remove the false equivalence between HTTP 409 and removed-laptop reactivation, define the honest initial-pairing busy state, expose the remaining concurrency trust decision, and give a later implementer an evidence-bounded sequence without claiming deployment readiness.
- **Decision/task:** Decisions 30 and 31 are a factual finding and a technically selected client/server design respectively. Decision 32 is a recommendation requiring owner ratification. No implementation, source correction, test execution, schema work, migration, deployment, production operation, commit or push was authorized or performed.
- **Evidence:** Read-only inspection of `server.py`, `online_backend.py`, `migrations/versions/0014_recovery_attempts.py`, `jcloud_pairing_recovery.py`, `my_cloud_app/lib/services/api_service.dart`, `my_cloud_app/lib/services/pairing_recovery.dart`, `my_cloud_app/lib/screens/pairing_screen.dart`, and the named pairing/recovery tests. No test was run. Only this roadmap was edited.

### 2026-11-25 — Recovery persistence prerequisite and removed-laptop condition escalation

- **What changed:** Added Implementation readiness item zero recording the uncommitted Recovery Step 5 persistence risk, and E-5 asking whether a removed-laptop condition exists and whether Reactivate may be displayed. Both are **Implementation status: NOT IMPLEMENTED / not authorized**. No existing decision, escalation, finding, status, PX-08 entry or package authorization was changed; no implementation or commit was performed.

### 2026-11-25 — E-5 corrected for the existing request-guard revocation path

- **What changed:** Amended E-5 to record that the laptop's `require_auth` request guard consumes both a 404 and a non-active `devices.status` as revocation, disables the local device, deletes its local sessions, and returns the exact 401 revocation detail. Added the non-200 handling, pre-/post-pairing reachability boundary, and the two distinct Flutter presentation paths. Narrowed the owner question to pairing-registration coding and Reactivate eligibility, and recorded that a new `device_removed` 409 would duplicate the guard's existing revocation concept. Option A remains recommended with a corrected rationale. Item zero, E-2, Decision 32 and every other entry are unchanged.
- **Stages/branches affected:** No stage, branch, package, escalation disposition or authorization boundary changed. E-5 and E-2 remain owner matters; no implementation is authorized.
- **Why:** The prior E-5 wording could be read as saying that nothing consumes `revoked`. Current source proves that the existing-session request guard already performs server-truthful revocation enforcement, independently of the false registration-409 translation.
- **Decision/task:** Documentation correction only. The Option A recommendation survives because it avoids a duplicate registration-time removal concept and prevents Reactivate on unrelated 409 responses, not because removal is absent. No code, tests, migrations, configuration, commit, push or deployment was authorized or performed.
- **Evidence:** Read-only inspection of `server.py` `require_auth` and the pairing-route signatures; `my_cloud_app/lib/services/api_service.dart` `_pairErrorMessage`, `finishSecurePairing`, `hasValidLocalSession` and `_handleUnauthorized`; `my_cloud_app/lib/screens/pairing_screen.dart` `_pairLaptop` and `PairDeviceScreen.build`; and `my_cloud_app/lib/main.dart` `onUnauthorized`. Exact references are recorded in E-5. No test or live-device behavior was claimed.

### 2026-11-25 — Item zero.1 phone-side persistence prerequisite added

- **What changed:** Added Item zero.1 immediately after Item zero's commit requirement. It records that the laptop/backend repository contains no tracked Flutter/Android source and that a commit there cannot preserve the Checkpoint 1–5 phone work. Item zero's existing text, E-5, E-2, Decision 32 and every package are unchanged.
- **Stages/branches affected:** No stage, branch, package, escalation, decision or authorization boundary changed. Packages A–E remain unauthorized.
- **Why:** Close the cross-repository persistence gap: satisfying the laptop/backend commit prerequisite alone could leave the phone-side half of Recovery Steps 1–5 just as exposed.
- **Decision/task:** Documentation-only prerequisite. Before Packages A–E are authorized or started, the Flutter/Android tree must be confirmed version-controlled with no uncommitted recovery work and a second copy must be confirmed. This document authorizes no commit in either repository; no implementation, tests, migrations, configuration, commit, push or deployment was performed.

### 2026-11-25 — Owner authorizes Decision 32 and escalations E-1–E-5

- **What changed:** The owner authorized the recommended option for every outstanding escalation: Decision 32/E-1 Option B, E-2 Option A, E-3 the recommendation as written (Option A as the end state, Option C as the rollout transition), E-4 Option B, and E-5 Option A. Each entry in §12.2 now carries a dated authorization block recording what was authorized, the accepted trade-offs, and what still requires separate approval. The E-1 note that its test change needed approval is now satisfied; that test change is explicitly permitted. Item zero, Item zero.1, E-5's implementation status, and every package's approval field are unchanged.
- **Stages/branches affected:** No stage, branch, package, implementation authorization or deployment boundary changed. Decision 32 moves from unratified recommendation to ratified decision. Packages A–E remain unauthorized. This entry authorizes no commit, push, deploy or production action.
- **Why:** Every escalation existed because the choice changed an accepted boundary — an interlock that rejects a competing pairing transaction, reclaim of a revoked device row, which installed clients may keep pairing, whether lost refresh responses are cached, and whether the registration path gets its own removal signal. Those are owner calls, and the owner has now answered each with the recommended option, so the decision questions are closed.
- **Decision/task:** Design decisions only. Ratification closes the questions; it does not start work. Package C is no longer blocked by an owner decision but still needs separate implementation approval, its controlled concurrency tests and a single-process deployment note; E-3 still needs its compatibility-window duration and minimum client version set at rollout; E-5 and E-2 are answered jointly. No code, tests, migrations, configuration, commit, push or deployment was performed or authorized.
- **Evidence:** Owner instruction authorizing the recommended options for Decision 32/E-1 through E-5, applied to §12.2 entries at lines 1176–1224. Read-only inspection only. No source file, test, migration, deployment or live device was touched.

### 2026-11-25 — E-3 rollout parameters recorded; minimum client version not yet determinable

- **What changed:** E-3's two rollout parameters are now recorded in §12.2 as determination rules instead of open placeholders. The minimum recovery-capable client version is recorded as not determinable from current source, with `1.0.0+1` explicitly disqualified and the rule that determines it. The compatibility window is recorded as starting at the release of the first recovery-capable build rather than at migration 0014 deployment, with its duration left to the owner at that release. No decision, escalation, package or authorization boundary changed.
- **Stages/branches affected:** No stage, branch, package, implementation authorization or deployment boundary changed. E-3's authorized Option C is unchanged and is still a transition to Option A. Packages A–E remain unauthorized. This entry authorizes no commit, push, deploy or production action.
- **Why:** Both values had been left as "set at rollout" without recording what determines them. Setting them by inspection shows they cannot both be numbers today: the gate needs a `client_version` field the Flutter client never sends, and because the recovery-capable flow is untracked and unreleased, no released build qualifies — so a window anchored to schema deployment would reject every installed phone. Recording the rules stops a future implementer from writing a minimum version that no request can satisfy.
- **Decision/task:** Documentation-only. The parameters are recorded as rules plus evidence; the numeric duration remains an owner input at the first recovery-capable release. No source file, test, migration, configuration, commit, push or deployment was performed or authorized.
- **Evidence:** Read-only inspection of the Flutter repository at `my_cloud_app`: `pubspec.yaml:19` `version: 1.0.0+1`; `android/app/build.gradle.kts:59-60` (`flutter.versionName`/`flutter.versionCode`); `lib/services/api_service.dart:4740-4745` recovery payload with no `client_version`; zero `client_version`/`clientVersion` matches repository-wide; `git log -1` `8f2b772` 2026-11-14; the four recovery files untracked per `git ls-files --error-unmatch`; `api_service.dart` and `main.dart` modified per `git status --porcelain`. Laptop/account side: `jcloud_pairing_recovery.py:83`, `94`, `145`, `154-155`; `server.py:1483`; `online_backend.py:7951`; `test_pairing_recovery_client.py:32-36`. No runtime reachability, install share, release cadence or live device behavior is claimed.

### 2026-11-25 — Package E defined, Item zero commits authorized, Package A implemented, Package D access scoped

- **What changed:** Defined Package E (Recovery Step 6 credential synchronization) in §12.3 from the authorized E-4 Option B, with no replay cache and no implementation authorization. Recorded one-commit authorizations for Item zero (this laptop/backend repository) and Item zero.1 (the separate Flutter/Android repository), including their content boundaries and the still-outstanding second-copy confirmation. Authorized and implemented Package A: the online backend now emits a coded `device_registered_to_other_account` 409, and the laptop no longer classifies any registration 409 as removal, no longer sets reactivation-required from it, no longer reactivates from a pairing registration refusal, always ends the session claim on failure, and emits `pairing_code_invalid` for a wrong check code. Worked out the concrete PostgreSQL and physical-device access Package D needs, including the finding that this machine has PostgreSQL 17 client tools only and cannot initialize a local server.
- **Stages/branches affected:** Stage 2 / 2B-1R now has its server-side response contract implemented and locally tested; the Flutter half (Package B) remains unimplemented, so branch 2B-1R is still not complete. Stage 2 / 2BR remains at Recovery Step 5 local completion; Step 6 now has a defined scope (Package E) but no implementation. No master-stage, R6, PX-08 or Recovery Step 1–5 status changed.
- **Why:** The owner authorized E-4 Option B, the two durability commits, Package A and the Package D access question on 2026-11-25. Package E is defined because "Step 6" had no scope, cost or authorization boundary; the commits are authorized because the recovery work existed only in an uncommitted working tree; Package A is implemented because bare status codes were driving a false removal claim; Package D is scoped because its remaining checks cannot be executed on this machine as configured.
- **Decision/task:** Package A implementation and its two test files are authorized and complete at the local unit-test level only. Item zero and Item zero.1 are authorizations to commit, not commits: no `git add`, commit or push was performed in either repository. Package E and Package D remain unauthorized for implementation and verification. No migration was executed, no deployment occurred, and no PostgreSQL or physical-device claim is made.
- **Evidence:** `server.py` `_registration_code`, `_record_registration_failure`, `raise_registration_error`, `_pairing_session_transaction`, `pair_device` and `check_pairing_session_attempt`; `online_backend.py` `CodedHTTPException`, `coded_http_exception_handler` and `register_device`; `test_pairing_identity.py` (23 passed) and `test_device_account_lifecycle.py` (6 passed), plus `test_pairing_recovery`, `test_pairing_recovery_client`, `test_recovery_state_machine` and `test_refresh_locking_contract` (44 passed). Package D evidence: `psql`/`pg_isready` 17.11 with no data directory and no listener on 5432, `share/postgres.bki` absent, no Docker; migration 0014 requires `public.users`, rejects an existing `jcloud_recovery`, and revokes from `PUBLIC,anon,authenticated`. No production database, device, deployment or live backend was touched.

### 2026-11-25 — Current position reconciled with the 2026-11-25 authorizations and Package A

- **What changed:** Rewrote §E's branch position, decisions list, open-items list, out-of-scope list and exact next step so they reflect Decisions 29–32, the E-1–E-5 authorizations, Package A's implementation and local test results, the Item zero/Item zero.1 commit authorizations, and Package E's definition. Updated the two §12.6 register rows that still described the 409/retry corrections as unimplemented, and corrected the readiness-section preamble so it no longer claimed the section authorizes nothing while containing dated authorization blocks.
- **Stages/branches affected:** No stage, branch, package or authorization boundary changed. 2B-1R remains open pending Package B; 2BR is unchanged at Recovery Step 5 local completion with Step 6 scoped but not started. No source, test, schema, migration, configuration, commit, push, deployment or production action was performed.
- **Why:** §E still described Decision 32 as unratified, the lost-refresh policy as undecided and "review of this closeout" as the next step — all superseded on 2026-11-25. Its "commits and pushes are out of scope" and "no commit is authorized" statements also contradicted the new Item zero authorizations.
- **Decision/task:** Documentation-only reconciliation. The exact next step is now the two authorized Item zero commits and the second-copy confirmation, followed by separate Package B approval.
- **Evidence:** The dated authorization blocks in §12.2, Item zero/Item zero.1 and §12.3; the Package A test results recorded there; read-only document inspection only.

### 2026-11-25 — Package B implemented: truthful busy state and no 409-to-removed mapping

- **What changed:** The owner directed Package B implementation in this session. The Flutter client now classifies initial-pairing responses by their stable code rather than by HTTP status: `pairing_in_progress` produces a dedicated honest busy state; `device_registered_to_other_account` names the conflict without claiming removal; an unknown or uncoded 409 produces an honest generic stop with no state claim; restart is narrowed to the known terminal codes. `lastPairNeedsReactivation` is deleted outright, so no pairing response can reach the reactivation prompt again. The busy screen hides the code field and the stale "Start again" action and offers only a safe exit. Recorded the implementation in §12.3's Package B block and reconciled §E, §12.5 and the §12.6 register rows.
- **Stages/branches affected:** Stage 2 / 2B-1R now has both halves of the selected correction implemented and locally tested — the server contract (Package A) and the Flutter intake (Package B). The branch stays open: the durability gate and Package B's device-test/deployment approval are outstanding, and the previously installed build still misdisplays a busy 409. Stage 2 / 2BR and all master stages are unchanged. No laptop, backend, schema, migration, configuration, commit, push, deployment or production action was performed.
- **Why:** Every initial non-recovery 409 collapsed to `lastPairNeedsReactivation`, so an honest `pairing_in_progress` busy was presented as a removed laptop with a reactivation prompt — the verified defect behind Decision 31. The owner's request was to make the busy state truthful and to stop that mapping.
- **Decision/task:** Package B implementation is complete at the local widget/unit-test level only. No automatic retry was added: exactly one request is issued per user action (Decision 29). The recovery Resume path is unchanged. No deployment, physical-device test, visual review or production action is authorized or claimed.
- **Evidence:** `my_cloud_app/lib/services/api_service.dart` (`lastPairInProgress`, `finishSecurePairing`, `startSecurePairing`, `_pairErrorCode`); `my_cloud_app/lib/screens/pairing_screen.dart` (`_startPairing`, `_pairLaptop`, busy build branch); `test/package_b_pairing_outcomes_test.dart` (6 passed); `test/local_renewal_test.dart` (45 passed); `test/pairing_restart_test.dart`, `test/secure_pairing_laptop_identity_test.dart`, `test/pairing_recovery_test.dart` (26 passed); `dart analyze` clean on all four files. The Flutter working tree contains unrelated pre-existing modifications; only the pairing response-classification/UI hunks and the new test belong to this package.


### 2026-11-27 — Durability gate executed, Package B device-verified, Package C implemented locally

- **What changed:** Executed both authorized Item zero commits. This repository: `1dba72f`, 11 files, limited to the recovery change set named in Item zero plus the inseparable Package A source hunks and this roadmap. Phone repository: `2f45a6c`, 8 files, limited to the recovery files; `api_service.dart` and `pairing_screen.dart` necessarily also carry Package B's busy-outcome hunks and `root_shell.dart` an unrelated offline banner because those hunks sit inside the same functions and separating them would have produced files that no longer compile — recorded in the commit message rather than dropped. Verified Package B on the physical device. Ratified Package C's two open choices (reveal included in the lock; existing busy sentence verbatim) and implemented Decision 32 Option B in `server.py` with concurrency tests.
- **Stages/branches affected:** Stage 2 / 2B-1R. Source-level work for Packages A, B and C is complete; nothing is deployed. Stage 2 / 2BR and the master stages are unchanged. No push, migration, deployment or production action.
- **Why:** The roadmap's exact next step made the two commits a gate before Packages C–E, and the owner asked to start the next package. Package B's device test had been outstanding since 2026-11-25; the busy state is now evidenced on real hardware rather than only in widget tests.
- **Decision/task:** Package C is implemented at the local-test level only. Package D still needs the scoped staging/PostgreSQL and device access; Package E still has no implementation authorization. The second-copy confirmation remains the owner's action and is not created by either commit.- **Evidence:** `device_verify_run16.log` — `PAIR STATUS: 409`, `DEVICE SCREENSHOT: /data/user/0/com.jcloud.mycloud/cache/package_b_busy_real_device.png`, `00

### 2026-11-27 — Package D staging setup executed through the migration gate; the chain stops at 0004

- **What changed:** With the owner's grant of staging access for setup steps A–C, a disposable PostgreSQL **17.11-4** cluster was created from the portable archive (the installed tree at `C:\Program Files\PostgreSQL\17` still cannot initialize one), initialized under `staging/pgdata`, started on loopback `127.0.0.1:5544` with no TLS, and given the roles migration 0014 names (`anon`, `authenticated`) plus the non-superuser login role `jcloud_app` for RLS evidence. `venv-backend` now carries psycopg, psycopg-pool and alembic. `online_backend.init_db()` was replayed against loopback so Alembic's 0002 pre-check had its base tables (14 `public` tables plus `alembic_version`, all owned by `jcloud_owner`), and `alembic upgrade head` was executed. It attempted only `0003 -> 0004`, exited **1** with `Stopped: expected scheduler/crypto/Vault dependencies missing`, and left the version at **0003**. Two records were corrected: the earlier claim that this machine could not initialize a PostgreSQL server is now false, and an evidence line that read `exit=0` for the upgrade was the exit status of a `tail` in the pipeline, not of Alembic.
- **Stages/branches affected:** Stage 2 / 2BR. Package D's executable verification is now one decision further along: its staging server exists and the migration chain has been executed as far as it can go on plain PostgreSQL. No stage status, package boundary, deployment boundary or implementation authorization changed. This entry authorizes no production migration, deployment or device action.
- **Why:** The owner granted staging access and asked for the Package D setup steps to be run through the migration gate. Running them surfaced a fact no inspection could: migration `0004` cannot run on plain PostgreSQL 17 because it needs pg_net's `net.http_post`, a Supabase-style `extensions` schema and `vault.decrypted_secrets`. The plan's own rule is that a failure in C stops the package, so work stopped there rather than patching the migration inside the verification package.
- **Decision/task:** The three choices for the gate are recorded in `PACKAGE_D_STAGING_PLAN.md` §11 (G1 stop as recorded, G2 a disposable Supabase-shaped database supplied by the owner, G3 reproduce the Supabase objects locally — not recommended). None is chosen here. Steps D–F have not started. One related item stays open: an earlier production read in this repository listed a `jcloud_recovery` schema, and if that is still true, 0014's own guard would also refuse against production; that read was not repeated under a staging-only grant.
- **Evidence:** `staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE.txt` (server state, roles, RLS and privilege state) and `staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE.upgrade.txt` (full upgrade failure, `alembic exit code: 1`, `Running upgrade 0003 -> 0004`, `current after failure: 0003`); `staging/psycopg_install.log`; `pg_isready` on `127.0.0.1:5544`; `test_recovery_migration_contract` → 19 tests passing (text-only; proves nothing about execution). Everything lives under the ignored `staging/` directory; no credential is committed.
:20 +1: All tests passed!`, `EXIT=0` on a Redmi 2409BRN2CA (Android 16). `server.py` `_pairing_transaction_lock`, `_pairing_transaction`, `_serialized_pairing`, `pair_start`, `pair_reveal`, `pair_device`, `pair_resume`; `test_pairing_identity.py` `test_19b`, `test_19c`, `test_24`–`test_26`. Suites: 28 / 10 / 10 / 14 / 9 passed. `PAIRING_COMPATIBILITY_ROLLOUT.md` §5–§6 and the phone README known-limitations bullet updated to match.

### 2026-11-28 — Package D gate passed on a disposable Supabase project; migration 0015 closes the relay-table lock-down gap

- **What changed:** Under decision D7 (G2) the owner supplied a disposable hosted Supabase project ("pckg D test", ref `mszeufsvabxhluouezjn`, eu-central-1) and the whole §C gate sequence was run on it: `staging/bootstrap_schema.py` replayed `init_db()` (exit 0), the database was stamped `0001`, `alembic upgrade head` applied `0004`–`0014` (exit 0) after the project's `pg_net` was enabled by hand, `alembic downgrade 0013` removed only the four `jcloud_recovery` tables and the schema (exit 0), and `alembic upgrade head` restored them. The gate passes; the 2026-11-27 entry's "the chain stops at 0004" is superseded for this disposable project. The run also surfaced a real lock-down gap: `relay_sessions` and `relay_tokens` are created by `init_db()` and appear in no migration, so `0002` never covered them, and both were left with RLS off and full `anon`/`authenticated` privileges. New migration `0015_lock_down_relay_data_api.py` closes it, applying `0002`'s four steps to those two tables and to the `relay_tokens_id_seq` sequence.
- **Stages/branches affected:** Stage 2 / 2BR. No stage status, package boundary, deployment boundary or implementation authorization changed. No production migration, deployment or device action; the live project (`hkwtsssmlxkaeiurxocv`) was never connected to.
- **Why:** The plan's own rule is that a failure in C stops the package, and the gate was blocked only because plain PostgreSQL 17 lacks the Supabase objects `0004` checks. The owner chose a real Supabase-shaped database over a local reproduction so the evidence is about the system production resembles. The relay finding was measured rather than hypothesized, and a measured Data-API exposure on tables holding live session data is not something to leave recorded and unaddressed.
- **Decision/task:** The migration gate no longer blocks Package D; steps D–F still wait on the owner's D2–D6 decisions (phone dart-define, synthetic accounts, staging TTL override, second server data dir). `0015` is uncommitted and has not been run against production. Teardown of the throwaway project is a separate owner decision (§9).
- **Evidence:** `staging/PACKAGE_D_EXECUTION_LOG_EVIDENCE.gate.txt`; `staging/evidence/` (`gate_bootstrap.txt`, `gate_upgrade_head.txt`, `data_api_roles.txt`, `rls_per_table.txt`, `relay_0015_upgrade.txt`, `relay_0015_after.txt`, `relay_0015_downgrade.txt`, `relay_0015_after_downgrade.txt`, `relay_0015_final.txt`); `alembic heads` → single head `0015`; `test_recovery_migration_contract` → 19 tests passing (text-only; proves nothing about execution). The guard matrix was re-run and refuses both live routes with or without the remote opt-in.

### 2026-11-28 — Package D pairing scenarios executed against staging; cross-account refusal and busy checks pass, and a failed pairing is found to retain the refused account's token

- **What changed:** Started the laptop server from `staging/run_laptop_staging.py` on loopback `127.0.0.1:8200` against the disposable staging backend, with its own data directory and LAN key/certificate and with `lifespan="off"` (no tunnel, tray or auto-start task). The phone was simulated with the exact signed check-code sequence (`pair/start` → `pair/reveal` → commitment check → derived 6-digit code → `pair`), with separate phones distinguished by `CF-Connecting-IP`. Six assertions passed: account A pairs the laptop (200, `local_token`); account B is refused 409 `device_registered_to_other_account`; a different phone is refused 409 `pairing_in_progress` while a session is live; and the owning phone may restart its own session (200, new id). The online database afterwards held exactly one active device and one refresh token, both for account A; account B had neither. The laptop database held exactly one local user (`pkgd_alpha`), one active device and one session.
- **Stages/branches affected:** Stage 2 / 2BR. Package D's pairing scenarios are executed at the staging level. No stage status, package boundary, deployment boundary or implementation authorization changed. No production host, account or migration was touched.
- **Why:** The owner asked for the Package D pairing scenarios to be run with the two synthetic accounts, including the cross-account refusal and the busy checks, after the gate and the sterile accounts were ready.
- **Decision/task:** **New open finding — a refused pairing keeps the refused account's token.** `pair_device()` calls `save_online_user_token(active_online_token)` at `server.py:7491` *before* `register_with_online_backend()` can refuse the pairing. Measured after account B was refused: the saved online token carried `user_id=2 / pkgd.beta@example.com` while the pairing state still read `{"local_user_id": 1, "online_user_id": 1}`. The mismatch survives a restart. B received no device and no refresh token, so no cross-account pairing succeeded, but a failed pairing should leave no credential behind. Not fixed here: the run was verification, and the fix needs its own change and tests.
- **Evidence:** `staging/evidence/pkgd_pairing_scenarios.txt` and `.json` (scenario results), `staging/evidence/pkgd_pairing_state.txt` (saved token claims versus pairing state), `staging/laptop_staging.log` (the 409 lines and the registration refusal), `staging/evidence/pkgd_accounts_verified.txt` and `pkgd_login_check.txt` (the accounts), and `staging/run_laptop_staging.py` + `staging/run_pkgd_pairing.py`. All under the gitignored `staging/` tree; no password, token or secret is printed.

### 2026-11-28 — Refused pairing no longer retains the refused account's token

- **What changed:** Moved the online access-token commit in `pair_device()` from before registration to the first point at which the laptop is definitely paired to that account — after registration succeeds and the pairing record is written (and, under recovery, verified). Every downstream step already takes the token as an explicit argument, so nothing needed it earlier. Added three tests to `test_pairing_identity.py` (27–29) that deliberately do not mock `save_online_user_token`: a refused cross-account pairing keeps the paired account's token in memory and on disk and leaves the pairing record alone; a refused pairing on an unpaired laptop creates no token file; a successful pairing still commits the new token.
- **Stages/branches affected:** Stage 2 / 2BR. Source-level fix and local tests only. No migration, deployment, production action or authorization change.
- **Why:** The staging run measured account B's token on disk after B's pairing was refused with 409 `device_registered_to_other_account`, while the pairing record still named account A — the laptop paired to A but authenticating as B, surviving a restart because the token is on disk.
- **Decision/task:** The finding in the previous entry is closed. Re-verified end-to-end on staging after restarting the laptop server on the fixed code: all six scenario assertions passed and the saved token then carried `user_id=1 / pkgd.alpha@example.com`, matching the pairing record. Nothing is committed; the change is uncommitted working-tree work like the rest of the package.
- **Evidence:** `test_pairing_identity` → 31 tests passing (including 27–29); `test_pairing_recovery` 10, `test_pairing_recovery_client` 10, `test_device_account_lifecycle` 6, `test_recovery_state_machine` 10, `test_secret_storage` 10. `staging/evidence/pkgd_pairing_state.txt` (before: `user_id=2`) versus `staging/evidence/pkgd_pairing_state_after_fix.txt` (after: `user_id=1`), and `staging/evidence/pkgd_pairing_scenarios_after_fix.txt` (all six assertions).

### 2026-11-28 — Package D device scenarios executed; a recovery SQL defect blocks and is fixed

- **What changed:** Ran the remaining device scenarios on staging with a second laptop instance (its own data directory, `127.0.0.1:8201`). **One-pending-attempt (8/8):** a first attempt was created; a second for the same laptop without `replace_attempt_id` was refused 409 `recovery_attempt_pending`; the replacement by id was accepted; `attempts/current` returned the replacement; resume from a different phone was refused 403 `recovery_phone_mismatch`; the owning phone resumed it (200, ticket); cancel left no rows. **Device limit (3/3):** with the account on Basic, a second laptop was refused 403 with the plan-limit message, and the active-device list was unchanged. Found and fixed a blocker: `SET LOCAL lock_timeout = %s` is a syntax error at or near `$1`, so every recovery handler returned 503 on a real database; it now uses `SELECT set_config('lock_timeout', %s, true)`, with a contract test guarding it.
- **Stages/branches affected:** Stage 2 / 2BR. Verification plus one localized backend fix and one test. No migration, deployment or production action.
- **Why:** The device checks were the remaining Package D scenarios after the pairing checks, and running them is what exposed the recovery SQL defect — the text-only contract tests could not catch SQL that had never been executed.
- **Decision/task:** Package D's pairing and device scenario groups are executed at the staging level. Still outstanding: LAN Resume over pinned TLS on hardware, physical-device checks, and the relay path (503 until `RELAY_SERVER_SECRET` is set). The recovery SQL fix is uncommitted.
  - **2026-11-28 (later, same day):** the three defects that only a real database exposed were fixed and committed as `c7e5a10` — `0015_lock_down_relay_data_api`, the `pair_device` token commit point, and the `set_config` lock timeout — so the `set_config` part of "the recovery SQL fix" is committed and this line is superseded.
- **Evidence:** `staging/evidence/pkgd_device_recovery.txt` and `.json` (8 assertions), `staging/evidence/pkgd_device_limit.txt` and `.json` (3 assertions), `staging/laptop2_staging.log`, `staging/online_backend_staging.log` (the `SyntaxError`, then the 200s after the fix), `test_recovery_migration_contract` → 20 tests passing. Staging state afterwards: one active device (`laptop-8eca90f2`), no recovery attempts, subscription restored to Locked/inactive.

### 2026-11-30 — §4 F phone group executed; an abandoned Resume ticket is found to block every retry

- **What changed:** Ran the three §4 F phone checks on `ZPSW8LAULVFEEAO7` against the staging backend bound to `0.0.0.0:9123` and the laptop on `https://10.205.177.210:8443`, with `JCLOUD_ENV=staging JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS=60` for expiry. **Pinned LAN Resume:** the phone's `POST /recovery/attempts/80aadd4c…/resume` returned 200, the laptop claimed the ticket and completed steps 1–5; the step 6 intent returned 401 because the laptop's access token had expired an hour after issue, and the phone showed "Could not reach your laptop" while the server kept working. An immediate retry returned 409 `recovery_already_running`: nothing set `resume_tickets.ended_at`, so an abandoned ticket held the one-active-ticket index. Fixed `online_backend.py` to retire the abandoned ticket before inserting the new one, with three regression tests (`test_recovery_state_machine` 21/21); that fix and its tests are committed as `ca8f76d` on 2026-11-30. The next Resume completed steps 5–9 and erased the attempt. **Interrupted-attempt survival:** killed the backend the instant the row appeared (`7cac7bfa…`); the attempt stayed pending with its 60 s window intact through the restart and the app kept its failure screen across force-stop and relaunch. **Expiry:** `attempts/current` returned `{"state":"none"}`, resume returned 410 `Recovery attempt has expired.`, and `probe_recovery_expiry.py` created a new attempt (200, `created:true`) with the expired row retired and `ATTEMPTS ROWS: 0` afterwards.
- **Stages/branches affected:** Stage 2 / 2BR. Verification plus one localized backend fix and three tests. No migration, deployment, or production action. When this entry was written no commit had been requested, so the fix sat uncommitted in the working tree; it and its three tests were committed on 2026-11-30 as `ca8f76d`, together with the §4 F results in the Package D documents.
- **Why:** The §4 F group was the last Package D verification item, and running it exposed a Resume retry blocker that no local test could reach: the ticket the plan says is retired at the end of its work window was never retired anywhere in the code.
- **Decision/task:** §4 F is executed at the account/LAN boundary. Still unproven on the device: the absence of a Resume prompt after expiry — this build's connect rows do not open the pairing screen, its landscape layout clips the bottom actions by 66 px, and the app used `phone_device_id=7e7a5b5a…` for its lookup while the interrupted row carries `60684bed…`. The phone-side Resume timeout also abandons a Resume the server completes about six seconds later. Both are app-repository items. **2026-12-01 (later):** both are implemented in the build already installed on the device — it carries the expiry prompt, the scrollable layout and the 120 s Resume timeout — so the prompt can now be checked on-device; it has not been observed yet.
- **Evidence:** `staging/backend_f5.log` (resume 200, steps 1–5, step-6 401, retry 409), `staging/backend_f6.log` (steps 5–9 all 200), `staging/backend_f7.log` (the app's `attempts/current` lookups), `staging/backend_f9.log`/`backend_f10.log` (restarted stack), `staging/evidence/f_12…f_21` (resume on the phone), `f_25…f_51` (interrupt, relaunch, expiry and the build's layout/nav defects), and `probe_recovery_expiry.py` output (`state:none`, 410, new attempt 200, no rows left). `test_recovery_state_machine` → 21/21.

### 2026-11-28 — Lock contention measured on staging; D2 and D4 implemented and the three Package D fixes committed

- **What changed:** Ran `staging/run_pkgd_lock_contention.py` against the disposable project and the staging backend. **17/17 checks:** a per-session 500 ms `set_config('lock_timeout', …)` raised SQLSTATE 55P03 in 0.65–0.86 s; with only the account row locked (`users`, `RowShareLock`, confirmed from `pg_locks`), `POST /recovery/attempts` waited 6.6–8.8 s against the 5 s bound, returned 503 `recovery_unknown`, left no row, and returned 200 once the blocker released; two simultaneous creates produced one 200 and one 409 `recovery_attempt_pending` with exactly one pending row; opposite lock order produced 40P01 in 1.7–2.1 s with one survivor and no locks left behind. Implemented the two owner decisions: **D2**, `--dart-define=JCLOUD_ONLINE_BASE_URL` in the Flutter `ApiService` (ignored in release mode, validated, applied on the LAN paths, not persisted, and it overrides a stale saved address); **D4**, `JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS` honoured only when `JCLOUD_ENV=staging`, with the insert binding the interval. Committed the three Package D defects as `c7e5a10` (0015 relay lock-down, `pair_device` token commit point, `set_config` lock timeout) and D4 as `e144b8f`.
- **Stages/branches affected:** Stage 2 / 2BR. Verification plus implementation of D2 and D4. No deployment, production migration or production action; the migration gate is unchanged at the single head `0015` and has still never been run against production.
- **Why:** Roadmap items 10 and 13 require real contention, and the phone-side expiry check cannot wait 24 hours; both decisions existed only as recommendations until now.
- **Decision/task:** The contention and lock-timeout evidence is collected and the Package D fixes are committed with attribution. Remaining Package D work is the phone steps in §4 F of the plan (pinned LAN Resume over TLS, interrupted-attempt survival, phone-side expiry), which now have the D2 build and the D4 override they need. **Operational note:** holding the paired account's row for the full bound made the laptop and relay pollers queue until the backend's 10-connection pool timed out; the run holds account B for the timeout case and the relay client was stopped for the duration. The backend was restarted on `127.0.0.1:9123` and the relay client left stopped.
- **Evidence:** `staging/evidence/pkgd_lock_contention.json` and `.txt` (17/17, with per-check timings); `staging/run_pkgd_lock_contention.py`; `staging/online_backend_staging_restart.log`; `test_recovery_state_machine` → 16/16 (six new TTL tests); `test_recovery_migration_contract` → 20 passing; staging TTL measurement 180 s in the response and 176 s in the database; `flutter analyze` on `api_service.dart` and `push_notification_service.dart` → no issues. `test_recovery_state_machine` had been left failing by the uncommitted `set_config` change (its fake cursor rejected the new statement); the cursor was updated in the same commit rather than reverting the fix.

### 2026-11-30 — Package B deployment approved; not executed

- **What changed:** The owner granted Package B's deployment approval, closing the one approval that package still owed. No source, build, commit, push, signing or device action was taken by this entry — it records the authorization only.
- **Stages/branches affected:** Stage 2 / 2B-1R. Package B moves from “implemented and device-tested, deployment not approved” to “deployment approved, not executed”. Packages A, C, D and E are unaffected: Package C's implementation authorization, Package D's verification authorization and Package E's implementation authorization are unchanged, and Packages A–C are still not deployed. No deployment boundary for any other package, and no production action, changed. **Superseded 2026-12-01, this laptop only:** the owner directed the laptop build be installed and deployed, and it was (§G); that entry covers `DESKTOP-D20BPCT` alone and changed no other package's boundary.
- **Why:** Package B's only remaining gate was its own deployment approval. Its implementation was authorized on 2026-11-25 and locally tested the same day (6 widget tests, plus 45 and 26 supporting tests); it was verified on the physical device on 2026-11-27; and it was committed as part of `2f45a6c`.
- **Decision/task:** This approval covers **Package B's scope only** — the Flutter/Android build carrying code-first 409 classification (`lastPairInProgress`, `finishSecurePairing`, `startSecurePairing`), the pairing-screen busy branch and their tests in `my_cloud_app`, installed from source on the phone. Per §12.3 a debug or profile build installed from source is sufficient and **no store build is required**; that section's exclusion of a store release and a signing change still stands, and the roadmap-wide rule that **no push is authorized** is unchanged. It authorizes no deployment of Package A, C, D or E, no production migration or other production action, and no git push, tag or upload.
- **Two limits recorded before execution:** (1) Package B corrects the client's *intake* of a busy 409, but the laptop only *produces* that 409 once Package C's interlock is deployed, and Package C is not. Until C ships, an installed Package B client cannot receive `pairing_in_progress` from a second device's `/pair` attempt, so the corrected presentation is not observable in the cross-device case; a deployed claim must not state that cross-device overlap is solved. (2) The phone commit `2f45a6c` carries Package B's busy hunks inside the same functions as the recovery change set, so this release necessarily also ships the recovery-capable client — while E-3's ordering still needs a build that sends `client_version` before any compatibility gate can be evaluated, and that field remains unauthorized.
- **Exclusions:** No source, test, build, commit, push, signing change, store upload, production migration or device installation was performed. This entry changes no code, and no boundary other than Package B's deployment approval.


### 2026-11-30 — Package B build prepared on the phone; device install blocked by a MIUI user restriction

- **What changed:** Built the Package B Flutter/Android APK and attempted the source install the approval authorizes. The build succeeded; the install did not. Nothing was pushed, tagged, committed or uploaded.
- **Stages/branches affected:** Stage 2 / 2B-1R. Package B moves from “deployment approved, not executed” to “deployment approved, build prepared, device install blocked on a device setting”. No boundary changed: this is the first execution step under the 2026-11-30 approval and it reaches no further than Package B’s own install.
- **Build:** `flutter build apk --debug` in the phone repo (Flutter 3.39.2, revision d3b14c8769), exit 0 after 355.5 s. Output: `build/app/outputs/flutter-apk/app-debug.apk`, 219,477,319 bytes, SHA-256 `521a263176e29d52ae9adaf9c101216b07b7fc6a0c61fdc1d340c250f705ce9c`, written 2026-11-30 12:31. Per §12.3 a debug build installed from source is sufficient and no store build is required. Log: `build_package_b_deploy.log` in the backend project.
- **Build source state (owner’s decision):** the owner directed building from the working tree they are working in rather than a clean checkout, so the APK carries both Package B and the uncommitted in-flight work. Provenance recorded so the artifact is traceable: phone HEAD `d166b448a548aac3744553184ebee27e4317ebaf`; tracked worktree diff 21 files, +1,679 /−482, 113,125 bytes, SHA-256 `3b10e327baceaecabaea5937ae045e296f985ee9743e24c14b5a2c2083658e9e`; untracked file list SHA-256 `c49d811c194343ad023627f8776e227ea10b3b643587051805e5e5669e21e634`. This tree state was measured before the build was started and has not changed since, so the artifact is reproducible only while the working tree stays as it is.
- **Install blocked:** `adb install -r` on device `ZPSW8LAULVFEEAO7` (Xiaomi 2409BRN2CA, MIUI V816, Android 16) failed with `INSTALL_FAILED_USER_RESTRICTED: Install canceled by user`. This is a device-side security setting, not an APK or signing fault, and it was left in force rather than worked around. The existing install is unchanged (`com.jcloud.mycloud`, versionName 1.0.0, lastUpdateTime 2026-11-28 19:49:08). The gate is Developer options → “Install via USB”, and on MIUI “USB debugging (Security settings)”, which requires a signed-in Mi account. No deletion, remote bind, or platform-tool bypass was attempted.
- **Why:** Package B’s deployment approval was granted on 2026-11-30 and this is its first and only execution step. The build is recorded with full provenance because the next attempt depends on the same working tree staying untouched.
- **Decision/task:** Remaining for Package B: enable the device install setting, then re-run `adb install -r` on the same APK. No rebuild is needed unless the working tree changes, in which case the provenance hashes above become stale and a new artifact must be recorded.
- **The two limits recorded on approval still stand:** Package C’s interlock is not deployed, so an installed Package B client still cannot receive `pairing_in_progress` from a second device’s `/pair` attempt; and this release necessarily also ships the recovery-capable client, with E-3’s `client_version` ordering still unauthorized.
- **Exclusions:** No commit, push, tag, signing change, store upload, production migration, backup or other production action. No source was modified in either repository; the phone working tree and the backend working tree are byte-for-byte as they were before this entry.
- **Correction to this entry’s own working method:** an index query used `git add -A` to compute a full-tree diff and its `git reset` did not run when the command timed out, leaving the phone index staged. It was restored with `git reset -q` (index only, working tree untouched) and re-verified: nothing staged, tracked diff still 21 files +1,679 /−482. Two earlier figures are corrected by that re-measurement: the untracked count is 144 by `git ls-files --others --exclude-standard` (not 57, which came from a filtered command), and the full-tree diff hash including untracked files could not be captured within the timeout, so only the tracked diff and the untracked file-list hash are recorded above.


### 2026-11-30 — Package B stays on the debug APK; the release build was started and deliberately stopped

- **What changed:** The owner directed that the Flutter project be worked on with the debug APK for now and that the release APK not be built. The release build had already been started (Gradle `assembleRelease`); it was stopped before it produced an artifact and no `app-release.apk` was written — the one still on disk is the pre-existing 70,923,771-byte file from 2026-11-15. The debug APK built earlier the same day is untouched and remains the working artifact. No commit, push, tag, signing change, store upload, production migration or device action was taken.
- **Stages/branches affected:** Stage 2 / 2B-1R. Package B remains at the state recorded in the previous entry — deployment approved, debug APK prepared, device install blocked on a MIUI user restriction. No boundary changed.
- **Why:** The owner chose the debug path, so a signed release artifact is neither needed nor desired at this point; §12.3 already records that a debug or profile build installed from source is sufficient for Package B and that no store build is required.
- **Quality gates run on the debug source tree (all pass):** `flutter analyze` → 21 issues, exit 1, comprising 0 errors, 6 warnings and 15 infos, **every one of them in `test/` or `tool/` and none in `lib/`**; the six warnings are unused imports (4), a duplicate import, an unused local variable and an unreferenced element, and the 15 infos are `avoid_print` and `curly_braces_in_flow_control_structures` in probes and throwaway tooling. Shipped code is clean. `flutter test` across all 38 test files → **338 tests, all passed**, exit 0. Logs: `flutter_analyze.log`, `flutter_test.log`, `build_package_b_release.log` in the backend project.
- **Decision/task:** The working artifact is `build/app/outputs/flutter-apk/app-debug.apk`, 219,477,319 bytes, SHA-256 `521a263176e29d52ae9adaf9c101216b07b7fc6a0c61fdc1d340c250f705ce9c`, built 2026-11-30 12:31 from phone HEAD `d166b448` with the tracked worktree diff 21 files +1,679 /−482 (SHA-256 `3b10e327baceaeca…`) and the untracked file list SHA-256 `c49d811c…`. The install retry was attempted once more and failed identically with `INSTALL_FAILED_USER_RESTRICTED: Install canceled by user`, confirming the phone's MIUI setting has not yet been changed. No rebuild is required for the retry while the working tree is unchanged.
- **Release-signing note, recorded not acted on:** the project is already capable of a signed release — `android/key.properties` exists (untracked and git-ignored, as it should be) and points at `C:/Users/FAV-11/keys/jcloud-upload.jks` (2,758 bytes, present). `version: 1.0.0+1` and a 3-commit unpushed branch are unchanged. None of this was touched, and no release build, version bump, commit or push was performed.
- **Exclusions:** No source change in either repository. Phone state re-verified: nothing staged, 21 modified tracked files, HEAD `d166b44`. Backend state re-verified: HEAD `ee919ad`, this roadmap modified and uncommitted (+52/−7 before this entry).
- **The two limits recorded when Package B's deployment was approved still stand:** Package C's interlock is not deployed, so an installed Package B client cannot yet receive `pairing_in_progress` from a second device; and this release necessarily also ships the recovery-capable client, with E-3's `client_version` ordering still unauthorized.

### 2026-11-30 — Owner grants every implementation and verification block on both active Stage 2 branches

- **What changed:** Recorded the owner's grant of every owner-approval block standing in the way of implementation or verification on 2B-1R and 2BR (Recovery Steps 5 and 6), as a dated authorization block under "Implementation readiness" and as status notes in the document header, the branch tree and §12.5. The full text, scope and boundaries live in that block; this entry records that the grant was received, not that any of it was performed.
- **Stages/branches affected:** Stage 2 / 2B-1R and 2BR. Neither branch changed state: 2B-1R remains not implementation-complete and not independently verified, and 2BR's Steps 5 and 6 remain locally complete with deployment-blocking verification unexecuted. Stage 2 itself remains open, and Stages 3–6 remain not started and unauthorized. No branch was completed, reopened, removed or reordered.
- **Why:** the owner asked to unblock, in one grant, the implementation and verification items that were each waiting on a separate owner decision, so the outstanding work on both Stage 2 branches can be executed and its evidence recorded instead of being re-requested item by item.
- **Decisions/tasks authorized, and their limits:** 2B-1R — implement and independently verify the selected retry-policy correction (Decisions 29–31, the `pairing_in_progress` intake and the code-first 409 taxonomy) in the Flutter/Android repository, on both the laptop/server and phone halves, with executed evidence rather than another read-only inspection. 2BR Recovery Step 5 — implementation, local testing and the §12.4 deployment-blocking verification (PostgreSQL staging, migration `0014` upgrade/downgrade on a disposable database, lock contention and deadlock behaviour, RLS and transaction behaviour, physical Android/laptop checks). 2BR Recovery Step 6 (Package E) — any remaining verification inside its existing Option B boundary: no replay cache, no credential retention, no exactly-once claim. Explicitly outside this grant and unchanged: deployment of every package (Package B's separate 2026-11-30 deployment approval remains the only one and remains unexecuted), production migration and production access, production accounts or traffic, `git push`, tag, release, signing change, store upload, persistent identity/session changes, and any move to Stage 3, 4, 5 or 6.
- **Completion reporter:** not applicable — authorization recorded only, no work performed.- **Independent inspection:** read-only inspection of this roadmap. No source file, test, build, deployment, production operation, commit or push was performed, and no branch status was advanced on the strength of the authorization. The phone and backend repositories are unchanged: phone HEAD `d166b44` with nothing staged; backend HEAD `ee919ad` with this roadmap modified and uncommitted.

### 2026-11-30 — 2BR Step 5 database verification executed: migration 0014 round-trip, RLS/transaction evidence and lock contention

- **What changed:** Executed the database half of the §12.4 deployment-blocking verification under the owner's 2026-11-30 grant: a fresh migration `0014` upgrade/downgrade round-trip on the disposable throwaway Supabase project, RLS and transaction-behaviour checks on both that project and the disposable loopback cluster, a fresh lock-contention/lock-timeout/deadlock run of `staging/run_pkgd_lock_contention.py` against the same disposable project and the staging online backend, and the local recovery test suites. No source file was changed in either repository. Artifacts, all under the Git-ignored `staging/`: `evidence/roundtrip_rerun_2026-11-30.txt`, `evidence/rls_rerun_2026-11-30.txt`, `evidence/gate_rerun_2026-11-30.txt`, `evidence/lock_contention_run_2026-11-30.txt`, the runner `verify_0014_roundtrip_2026-11-30.sh`, and the 2026-11-28 contention record preserved before the re-run as `evidence/pkgd_lock_contention.2026-11-28.{json,txt}`.
- **Stages/branches affected:** Stage 2 / 2BR, Recovery Step 5. Step 5 remains locally complete and still not verified in the target operational environment; this entry adds executed database evidence to §12.4's five database rows and converts none of them into a security pass. Stage 2 stays open and Stages 3–6 stay not started and unauthorized. No boundary changed.
- **Why:** §12.4 lists the migration round-trip, real lock/deadlock behaviour and RLS/transaction behaviour as items that "remain outstanding unless fresh authoritative evidence establishes otherwise". The 2026-11-28 runs were recorded by the implementing agent; these are independent, dated re-executions performed under the owner's 2026-11-30 grant.
- **Migration round-trip (disposable throwaway Supabase project, PostgreSQL 17.12):** `alembic downgrade 0013` exit **0** — `jcloud_recovery` reduced to zero objects, relay tables back to `rls=false`, public tables 15 with 13 under RLS, current = 0013. `alembic upgrade head` exit **0** — the four `jcloud_recovery` tables restored (`attempts`, `attempt_steps`, `step_keys`, `resume_tickets`), relay tables `rls=true`, public 15 of 15 under RLS, current = 0015 (head). The pair ran a second time with the same result — exit 0 in both directions — and the final state matches the state before the run.
- **Loopback cluster gate re-run:** `alembic upgrade head` against the disposable cluster (`127.0.0.1:5544`, `jcloud_staging`, PostgreSQL 17.11) exit **1** at `0004` with `Stopped: expected scheduler/crypto/Vault dependencies missing`, current `0003` before and after — the same gate, reproduced. So `0014` is unreachable on that cluster and the executed round-trip evidence is the throwaway Supabase-shaped project's.
- **RLS/transaction evidence:** on the throwaway project, per-table RLS and object inventories captured before and after each step. On the loopback cluster (revision 0003): 15 public tables, 13 with RLS, `relay_sessions` and `relay_tokens` with RLS **off** — the gap `0015` closes, which is not applied there; zero policies defined; zero grants to `anon`/`authenticated` on any public table; `jcloud_recovery` absent; and a negative control confirming the non-superuser `jcloud_app` role has `row_security=on` yet is refused with `permission denied for table users`. `anon` and `authenticated` exist and are nologin, as migration `0014`'s `_secure` helper requires.
- **Local suites executed:** `python -m unittest test_pairing_recovery test_pairing_recovery_client test_recovery_state_machine test_refresh_locking_contract test_recovery_migration_contract` → 84 tests, OK, in 27.4 s (desktop `venv`; `venv-backend` has no httpx and cannot import `fastapi.testclient`). Local source-level tests only; they discharge no §12.4 row.
- **Lock contention, lock timeout and deadlock — executed twice, 2026-11-28 and 2026-11-30.** `staging/run_pkgd_lock_contention.py` was re-run against the same disposable throwaway Supabase project (PostgreSQL **17.12** as `postgres`) with the staging online backend started on `127.0.0.1:9123` and the relay client stopped, so account B's row could be held for the full bound without the pollers draining the backend pool. Exit status captured directly from the process, not from a downstream filter; the run printed `ALL_PASS` and **17 of 17 checks passed, 0 failed**. Before the re-run the 2026-11-28 record was copied aside as `evidence/pkgd_lock_contention.2026-11-28.{json,txt}`, so both dates are preserved. The two runs agree on every outcome and differ only in timing: per-session `lock_timeout` raised `55P03` in 0.65 s (2026-11-28) and 0.656 s; with only the `users` account row locked, `POST /recovery/attempts` waited 6.577 s / 6.512 s against the 5 s bound and returned **503 `recovery_unknown`**, leaving no attempt row, then returned **200** once the blocker released and the cancelled attempt left no row; two simultaneous creates yielded **200 + 409 `recovery_attempt_pending`** with exactly one pending row and none after cleanup; opposite lock order produced **40P01** in 2.115 s / 1.672 s with one surviving writer and no locks left behind. This corroborates the 2026-11-28 record by reproducing it, and it is still evidence from a disposable project behind a loopback backend — not the target operational environment.
- **Method correction:** none required — every exit code above was captured directly from the command (`*_EXIT=`), not from a downstream pipeline stage, so the earlier `exit=0`-from-`tail` class of error is not repeated.
- **Not executed, recorded as such:** the physical Android/laptop checks (native network-interface enumeration, secure storage, pinned TLS discovery, LAN Resume and ticket delivery, interrupted-pairing recovery) were not run, because the device install remains suspended pending the MIUI "Install via USB" / "USB debugging (Security settings)" setting and the 2026-11-30 debug APK stays uninstalled. Nothing in production was touched; no commit, push, tag, release, signing change, store upload, live-project migration or other production operation was performed.
- **Exclusions:** backend HEAD `ee919ad` and phone HEAD `d166b44` unchanged; the backend working tree still shows only the documentation files already recorded.

# Implementation readiness

**Status of this section:** consolidated readiness record. It distinguishes what is decided, authorized, implemented and still unverified, and it authorizes nothing beyond the explicit dated authorization blocks it contains. No deployment, production migration or production action is authorized by this section.

## Owner authorization 2026-11-30 — implementation and verification on both active Stage 2 branches

**2026-11-30 — Owner authorization recorded by the owner's grant: every outstanding implementation and verification block on Stage 2 / 2B-1R and Stage 2 / 2BR.**

The owner granted, in one statement, every owner-approval block standing between the current state and executed implementation or verification on the two active Stage 2 branches. This block records that grant and its boundaries. It performs none of the authorized work, completes none of it, and claims no result.

- **Authorized — 2B-1R:** implement and independently verify the selected retry-policy correction — the Flutter intake of `pairing_in_progress` and the code-first initial-pairing 409 taxonomy (Decisions 29–31 and the correction selected at the 2026-11-25 closeout) — in the separate Flutter/Android repository, covering both halves (the laptop/server contract and the phone presentation). Independent verification requires executed evidence: local tests, builds and the source-level checks the branch still lacks. A further read-only source review is not verification for this purpose, and the branch is not marked complete on one.
- **Authorized — 2BR Recovery Step 5:** perform the implementation and testing work remaining inside the Checkpoint 1–5 scope, and execute the deployment-blocking verification listed in §12.4 — PostgreSQL staging, migration `0014` upgrade and downgrade on a disposable database, real database lock contention and deadlock behaviour, RLS and transaction behaviour, and the physical Android/laptop checks.
- **Authorized — 2BR Recovery Step 6 (Package E):** any verification still outstanding inside its existing boundary. Package E's local verification was executed on 2026-11-29; this grant adds no implementation authority to it, and its boundary is unchanged — no replay cache, no credential retention, no exactly-once claim.
- **Explicitly not authorized by this grant, unchanged in every respect:** deployment of any package — Package B's separate 2026-11-30 deployment approval remains the only deployment authorization and remains unexecuted; production migration, production database access, production accounts or production traffic; any `git push`, tag, release, signing change or store upload; any change to persistent identity or session behavior; and any move to Stage 3, 4, 5 or 6. The roadmap's standing rule that no push is authorized is untouched by this grant.
- **Repository scope:** laptop/backend work only in this repository; phone/Flutter work only in `C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app`. Working-tree changes in either tree that are unrelated to the authorized scope stay excluded, exactly as the Item zero and Item zero.1 authorizations require.
- **Recording effect only.** No `git add`, commit, push, build, deployment, production operation or test was run by recording this grant, and no branch status may be advanced on its strength: a branch moves only when the authorized work is performed and its evidence recorded in the change history.
### 2026-12-01 (later, second) — Phone fixes committed; the unverified-workspace gap on the phone side is closed

- **What changed:** the owner directed that the phone-side Resume timeout, expiry prompt and identity fixes be committed so they exist in version control rather than only inside the installed APK. Committed as `4451637` on the phone repository's `main`, two files, +137/−8: `lib/services/api_service.dart` (+126/−8) and `lib/screens/pairing_screen.dart` (+19).
- **What the commit contains:** the Resume request bound raised from 30 s to 120 s with the E-4 rationale; `_pairResumeUnknownError` and the `TimeoutException` branch that reports an unknown outcome instead of "could not reach your laptop"; `lastPairRecoveryExpired`, the stale-draft discard in `checkPendingRecovery` and the pairing-screen "gone for good" message; the recovery-draft retention that keeps the phone's `phone_device_id` matching the account's pending row (the `7e7a5b5a…`/`60684bed…` mismatch); the recovery call bound raised from 10 s to 30 s; and the ticket-request timeout reported as `FailureKind.unknown`.
- **Scope control:** exactly those two files were staged. The other 21 modified tracked files and 145 untracked entries in the phone worktree are untouched and uncommitted, and were not staged at any point. `lib/services/pairing_recovery.dart` is clean, so `readDraft` (used by the new code) exists at HEAD and the commit is self-contained; `lib/services/phone_device_identity.dart` was already tracked.
- **Verification of the committed content:** `flutter analyze lib` → "No issues found!" (137.6 s) and 50 tests across six pairing/recovery suites passed, both run on this exact content before the commit.
- **Bundle refreshed:** the phone HEAD moved off `d166b44`, so `staging/item_zero/phone-item-zero.2f45a6c.bundle` was rebuilt to `4451637` (`git bundle verify` → complete history; `2f45a6c` remains an ancestor). New SHA-256 `c88c560802a50f124d6dda8f931d122a4d534be2520d3ab31acfdf0a723ebdcd`; `CHECKSUMS.sha256` and the staging README were updated, and `sha256sum -c` passes.
- **Not changed:** no push, tag or release. The installed APK was not rebuilt — the commit's content is byte-for-byte what the installed build already contains, so no reinstall is implied.
- **Effect on branch status:** neither branch closes. 2B-1R still owes only the physical second-copy placement (the owner waived it for this pass); 2BR still owes the interactive two-device verification and target-environment database evidence.

### 2026-12-01 (later) — Branch-gate audit: release notes written, bundles current, Package B install found already executed, phone fixes confirmed on the device

- **What changed:** audited every gate that keeps 2B-1R and 2BR open and executed everything that does not require the owner's hands or physical media. No source change, no commit, no push and no release.
- **Item zero bundles — current, not stale.** `sha256sum -c CHECKSUMS.sha256` passes on all four artifacts; `git bundle verify` reports a complete history for each; the backend bundle tip `ee919ad` equals this repository's HEAD and the phone tip `d166b44` equaled the phone repository HEAD at the time of the check (`git -C <phone repo> rev-list --count d166b44..HEAD` → 0). **Superseded later the same day:** the owner directed the phone fixes be committed, which advanced the phone HEAD to `4451637`; the phone bundle was then rebuilt to that tip (SHA-256 `c88c5608…`) so the off-machine copy carries the fixes.
- **Second copy — still not placed, and why.** This machine has no removable media: `Win32_LogicalDisk` reports only `C:` (fixed) and `D:` (an empty CD-ROM). Added `staging/item_zero/place_second_copy.sh`, which refuses to run without two distinct removable volumes, refuses `C:`, copies the complete artifact set to each media, and then verifies **on the media** with `sha256sum -c` and `git bundle verify`. Tested: `bash -n` clean; with no media it exits 2 having copied nothing; with `C:` it exits 1. The copy-and-verify path was exercised against two media-equivalent directories and both copies verified byte-identical to the source. Physical placement is still the owner's action.
- **E-4 release notes — written.** `RELEASE_NOTES.md` now carries the lost-refresh-response limitation as a user-facing "Known limitation", together with the busy/removal correction, the old-client limitation, the install notes and an explicit verified/not-verified split. This closes 2B-1R's release-notes gate. The file is a draft because no release exists.
- **Package B install — found already executed; the roadmap was stale.** The installed `base.apk` on `ZPSW8LAULVFEEAO7` pulls back as SHA-256 `9ae9a93b6eefb27fded8db376a03e2affb1168d6a37c3aa516c038f945880830` (219,477,319 bytes), identical to `build/app/outputs/flutter-apk/app-debug.apk`, and `dumpsys package` records `lastUpdateTime=2026-12-01 00:05:22`. The phone has therefore run Package B since 2026-12-01; it is not blocked by the MIUI setting. The artifact recorded in this roadmap (`521a2631…`, built 12:31) is **not** what was installed: a second debug build at 23:57:44 replaced it, and the 12:31 artifact no longer exists on disk.
- **Provenance for the installed build.** HEAD `d166b44` + tracked worktree diff 23 files, +1,864/−505, 127,500 bytes, SHA-256 `b50bac827ec78bc0a2fb3cf5b9487abd8e68b79f61893230270ff00e901d9213`; untracked list 145 entries, SHA-256 `7db08130c78a0874009a151a41dc43c65c9bc6e425af4ce4cb419d80b1051fd2`. That this is the built tree is evidenced by no tracked file and no untracked `.dart` file being newer than the APK. The earlier fingerprint (21 files, +1,679/−482, `3b10e327…`) is superseded. Toolchain note: the build was made with Flutter 3.39.2; the installed SDK is now 3.47.2, so a rebuild would not reproduce these bytes.
- **Phone-app items — all three implemented in that same tree, therefore already on the device.** The Resume timeout is 120 s, not 30 s, with the E-4 rationale in `api_service.dart`; `pairing_screen.dart` adds the "gone for good" expiry message behind `_recoveryEnded` and wraps the screen in a `SingleChildScrollView`; `root_shell.dart` opens `PairDeviceScreen` from the connect row; phone identity now comes from a single `phoneId` source instead of the mismatched `7e7a5b5a…`/`60684bed…` pair.
- **Checks executed on that tree:** `flutter analyze lib` → "No issues found!" (137.6 s); `flutter test` on `package_b_pairing_outcomes`, `pairing_recovery`, `pairing_restart`, `recovery_interrupted_pairing`, `phone_device_identity` and `secure_pairing_laptop_identity` → 50 tests, all passed.
- **Not verified:** none of the three fixes has been observed on-device, and no live pairing, Resume, discovery or ticket delivery has been run against the deployed laptop. Implemented-and-installed is not device-verified.
- **Effect on branch status:** neither branch closes. 2B-1R now owes only the physical second-copy placement. 2BR no longer owes the phone-app code or the Package B install, and owes the interactive two-device verification plus target-environment database evidence.
- **Exclusions:** no commit, push, tag, release, store upload, production migration or production access. The phone worktree is the owner's uncommitted work and was left uncommitted.

### 2026-12-01 — Laptop build deployed and verified running on this machine (the laptop-deployment item both branches owed)

- **What changed:** The owner directed that the laptop build be installed and deployed, and it was. The 2026-12-01 00:12 build of `JCloudServer-Setup.exe` (53,255,297 bytes, SHA-256 `0cd4d01d512d7da71d0cb4b0464c010192f5426ddc8f5e50a11c3f438bd9c618`) was installed in place over the previous 2026-11-29 build on `DESKTOP-D20BPCT`, at `%LOCALAPPDATA%\Programs\J-Cloud`.
- **Install result:** the silent install completed; `HKCU\Software\J-Cloud` records `Version 1.0.1` and the install directory; `Uninstall.exe`, the Start Menu and Desktop shortcuts, and the Add/Remove Programs entry were written. All 139 files of `dist/JCloudServer` were copied byte-identically (the hash manifest diff is empty apart from the generated `Uninstall.exe` and the server's own `lan_tls/laptop_cert.pem` and `lan_tls/laptop_key.pem`), and the installed `JCloudServer.exe` hash `06bed644…` equals the build's. The user data directory `%LOCALAPPDATA%\J-Cloud` (`j_cloud.db`, `.online_user_token`, `.online_refresh_token`, `.pairing_state`, `lan_tls`) was untouched — the upgrade preserved it, as the installer is written to.
- **Run verification:** the installed server started and logged `J-Cloud Server starting — version 0.7.0`, verified the Windows Firewall rules for the new executable path, restored the saved online tokens, opened a Cloudflare quick tunnel, registered device `laptop-afa2e6ff` with the online backend, and logged `Laptop check-in: ok`. It listened on `0.0.0.0:8000` and `0.0.0.0:8443`; both answered a request with HTTP 401 `Missing or malformed Authorization header`, the expected authenticated response. The server was then stopped and the orphaned `cloudflared.exe` it had spawned was terminated; 8000 and 8443 are free again.
- **Effect on branch status:** this is the laptop-deployment item that 2B-1R (Package C) and 2BR (Recovery Step 5/6) both had outstanding, and it is now executed — for this machine only. It is not a release: no tag, push, store upload, production migration, production access or rollout step was performed.
- **Not verified by this deployment:** no pairing, Resume, discovery or ticket delivery was run against the deployed build, so Package C's interlock and Recovery Step 5's behaviour are deployed but not device-verified on it. 2B-1R stays open for the off-machine second copy and the E-4 release notes; 2BR stays open for its phone-app items (Resume timeout shorter than the server work; the pairing screen and its phone identity on this build) and Package B's blocked install. Neither branch is marked complete.
- **Artifact correction:** `JCloudServer-Setup.exe.sha256` (untracked) recorded the 2026-11-29 build's hash; it now records the 2026-12-01 installer and `sha256sum -c` passes.
- **Recorded limitation, unchanged:** `dist/JCloudServer/JCloudServer.exe.sha256` uses an uppercase hash with CRLF endings, so `sha256sum -c` cannot read it on this platform.
- **Install-method note:** under Git Bash the installer ran silently only once argument conversion was disabled (`MSYS_NO_PATHCONV=1`); with the default conversion the `/S` switch is rewritten and the full wizard is presented instead, which is what stalled the first attempt at its 420-second limit. The repository's `install_test.cmd` path is unaffected.
- **Stages/branches affected:** Stage 2 / 2B-1R and Stage 2 / 2BR — the shared laptop-deployment item is executed on this machine; no master stage, branch or decision was completed, reopened, removed or reordered.

### 2026-12-01 — Stage 3 investigated to completion at the owner's direction; findings written up, none implemented

- **What changed:** the owner directed that Stage 3 (Basic-plan device-limit enforcement) continue. Read-only source investigation of the whole limit path in both repositories, plus the local test suites named below. **No source change, no commit, no push, no build, no deployment, no migration and no production access.** The 2026-11-30 authorization grant's "any move to Stage 3, 4, 5 or 6" exclusion is superseded for Stage 3 only, by this owner direction; every other exclusion in that grant stands.
- **Stage 3 status is now:** investigation complete, findings escalated to the owner as **E-6** (§12.2), disposition register added as **§12.7**, full write-up in `STAGE3_DEVICE_LIMIT_FINDINGS.md`. Stage 3 is **not** complete and no finding in it is resolved.
- **Headline finding — the limit is per-account device count, not per-laptop (F1, High).** The phone creates a `devices` row (`relay_service.dart:_ensurePhoneDeviceId`, def at line 548 — verified 2026-12-01 against the app sources at `Documents/j_cloud_app/my_cloud_app/lib`, which are not part of this working copy; see §12.7) and `register_device` (def `online_backend.py:4456`) counts every active row for the account with no type filter; `devices` has no type/role column anywhere. A paid Basic account has no phone row today only because relay is Premium/trial-gated (`_relay_user_is_premium`, def `online_backend.py:6677`; the setup refusals are 403 `"A Premium subscription is required for relay sessions."` at `online_backend.py:6826-6832` and `7358-7364`, and an already-paired session is refused 401 `"Relay is not entitled."` at `7548-7551`). A row created during Premium or trial **survives** into Basic because `_apply_paystack_entitlement` (def `online_backend.py:5147`) and `_apply_premium_expiry` (def 2035) write subscription columns only and never touch `devices`. On that state the laptop is refused 403 on registration and reactivation and told to "Remove your old laptop" (`server.py:5828`, `5970`, `12044-12052`; `online_backend.py:4909-4914`) — the row it must remove is the phone's, named by an unpredictable `phone-<base36>` id that no list or message reveals.
- **Second finding — the device list is labelled as laptops and contains the phone (F3, Medium, live on Premium).** `subscription_screen.dart` (lines 1374/1384/1391) and `devices_screen.dart` (`LucideIcons.laptop` per row at 247, a `tooltip: 'Revoke'` `IconButton` at 358, `'Revoke laptop?'` at 113, empty state at 470 — all verified 2026-12-01 against the app sources, see §12.7) show the phone row under "Paired Devices"/"your laptops" with a remove action; `list_devices()` (def `online_backend.py:4709`) returns no role; `relay_service.dart:538`'s 'the phone is not a "device" in the online backend yet' comment is contradicted by the code beneath it.
- **Consistency confirmed (F4, Low — not a defect).** `register_device` (def 4456), `reactivate_device` (def 4800) and `revoke_device` (def 4742) all respect the count; `list_devices`, `count_devices` and `/api/v1/plans` (`laptop_limit: 1` Basic at 2475, `null` Premium at 2486, route at 2462) are read-only and self-consistent; and no endpoint other than register/reactivate writes `status='active'` in source, so there is no bypass.
- **Remediation needs an owner decision, so it was not made (F2, Medium).** Any type-aware fix needs either a migration adding device type with a backfill, an explicit documented `phone-%` rule, or downgrade-time revocation. All three are authorized-change territory; none is chosen here, which is why E-6 exists.
- **Cross-checks:** cross-account protection is intact and unrelated to the limit (409 on an active foreign row, `register_device`), so Stage 1 needs no reopening.
- **Verification actually run:** `venv/Scripts/python.exe -m unittest test_device_account_lifecycle test_refresh_locking_contract -v` → **31 tests, OK** (19.7 s); `venv/Scripts/python.exe -m unittest test_device_account_lifecycle -v` → **12 tests, OK** (0.049 s). Local contract tests only — registration advisory-then-upsert order, phone and laptop refresh lock ordering, rotation and reuse, and the lifecycle suites including `BasicReactivationLimitTests` and `BasicDeviceTypeScopeTests`. **Not** PostgreSQL, not staging, not production, not a deployed build. An earlier revision of this entry recorded "28 tests"; the correct counts are above (the earlier figure came from a run before the three `BasicDeviceTypeScopeTests` were added in 2026-12-01).
- **Effect on stage and branch status:** Stage 3 moved from "Not started" to "Active — investigation complete, findings escalated". Stage 2 / 2B-1R and 2BR are untouched by this entry: their open items are unchanged, and no Stage 2 finding, decision, package or authorization was reopened, altered or completed.- **Exclusions:** no migration, no production database access, no source change, no commit, no push, no tag, no build, no deployment, and no claim that any Stage 3 finding is fixed.

### 2026-12-01 (later, same day) — Stage 3 E-6 remediation written in source; written is not applied, and nothing is verified against a database

- **What changed:** the owner's E-6 selection (Option A plus C's notification) is now implemented as a working-tree change set: migrations `migrations/versions/0016_device_type.py` and `migrations/versions/0017_widen_outbox_event_kinds.py`, changes to `online_backend.py` (`_normalize_device_type`, the `DeviceRegister.device_type` field, the type-scoped Basic count in `register_device` and `reactivate_device`, the write in the register upsert, `device_type` in `list_devices`, and `_notify_premium_downgrade_phone` reached from `_apply_premium_expiry`), the `premium_ended` kind added to `EVENT_KINDS` in `jcloud_notification_contracts.py` and emitted by `jcloud_notification_events.py`, MIGRATIONS.txt, and this roadmap plus `STAGE3_DEVICE_LIMIT_FINDINGS.md`. Deliberately untouched, per MIGRATIONS.txt's rule that no CREATE/ALTER belongs in startup code: `_init_db_schema`'s `CREATE TABLE IF NOT EXISTS devices` still defines its original eight columns, so a fresh deployment gets the column from `0016` exactly as a migrated one does, and the two paths cannot drift apart. **No migration was applied, no PostgreSQL instance or staging database was used, no account was exercised, no build, no deployment, no commit and no push.**
- **Design decisions taken inside the owner's selection, recorded because they were not specified by it:** the type is client-declared at registration and re-validated server-side, so an unknown value is a 400 rather than a silent fallback to the less-restricted class; older clients that omit the field default to `'laptop'`, the stricter reading; `0016`'s backfill infers `'phone'` from the `phone-` prefix exactly once, so this is the last migration that infers a row's type; and the notification fires only while an ACTIVE phone row still exists, which keeps it truthful for accounts that never had a phone. The phone remains gated at the relay/session layer, so scoping the limit changes nothing about relay entitlement.
- **Executed evidence (local, source-level only):** `python -m pytest test_device_account_lifecycle.py test_refresh_locking_contract.py -q` → **39 passed**; `test_server_restart.py` → 14 passed; `test_startup_notification.py` → 3 passed; `test_trial_activation.py` → 15 passed; `test_trial_entitlement.py` → 18 passed. `test_device_account_lifecycle.py` now carries the new `BasicDeviceTypeScopeTests` class covering count scoping, type persistence, reactivation, unknown-type rejection and the phone premium-ended notification. As recorded before, these suites must be run in their own process individually: several of them each start a discovery-listener thread and a database pool on import, so unrelated suites combined in one `pytest` process error during setup.
- **What this does not establish:** the migrations have never been executed — no `upgrade`/`downgrade` was run against any database, `0016`'s guard queries, CHECK constraint and backfill are unexercised on a real PostgreSQL instance, and the outbox's widened kind CHECK in `0017` is likewise unapplied. The remaining Flutter half (`relay_service.dart` sending `device_type: "phone"`) is outside this working copy and unverified here, so until it lands, a phone row registered after `0016` is applied is typed `'laptop'` and would again occupy the laptop slot.
- **Effect on stage and branch status:** Stage 3 is still active and still open; F1, F1-B, F2 and F3 are not closed and none may be reported as fixed until the migration is applied and the behaviour is verified against a real database and a real downgraded account. Stage 2 / 2B-1R and 2BR are untouched by this entry and nothing in them was reopened, altered or completed.
- **Exclusions:** no applied migration, no database access of any kind, no staging, no production access, no build, no deployment, no commit, no push, no tag, and no claim that any Stage 3 finding is fixed.

### 2026-12-01 (later, same day) — Stage 3 re-verified and corrected: three executable tests added, drifted citations fixed, no fix chosen

- **What changed:** the Stage 3 investigation was completed in the direction the owner opened (Basic-plan device-limit enforcement), and the record was then made executable and citation-accurate. This is an evidence and documentation pass. **No source change to `online_backend.py`, `server.py` or the Flutter client; no migration; no production access.**
- **Executable evidence added — `BasicDeviceTypeScopeTests` in `test_device_account_lifecycle.py` (lines 468-576).** Three tests, all passing, which convert F1's two inferred claims into checks:
  - `test_basic_limit_counts_a_phone_row_as_a_laptop` (line 495) — `register_device` returns 403 `"Basic plan supports one active laptop only."` when the only other active row is a phone row, and the emitted count SQL carries no type predicate. Pins that the count is type-blind in behaviour, not just in reading.
  - `test_premium_lapse_resolves_the_effective_plan_to_basic` (line 531) — `_plan_from_row` resolves a lapsed Premium row with `basic_owned` to `plan:"Basic"`.
  - `test_premium_lapse_write_never_touches_devices` (line 554) — `_apply_premium_expiry` issues one `UPDATE subscriptions` and no statement mentions `devices`.
- **Why these and not a fix:** each pins current behaviour only. None of them is a remediation, and none may be read as closing F1. F1's remediation still requires the E-6 decision.
- **Corrections made to the record (no finding changed).** The Stage 3 citations had drifted from re-reading the functions. Corrected in `STAGE3_DEVICE_LIMIT_FINDINGS.md`, §12.2 (E-6), §12.7 and this history: `register_device` is def at `online_backend.py:4456` (not 4458-4574); `reactivate_device` is def at 4800 with the cap at 4909-4914 (not 4798/4815-4817); `revoke_device` is def at 4742 (not 4736-4772); `_apply_paystack_entitlement` is def at 5147 ("lines 3288-3390" is Google token verification); the lazy downgrade writer is `_apply_premium_expiry` def at 2035; `register_with_online_backend` is def at `server.py:6033` ("line 992" was a mid-file line, and the function also runs from `server.py:7988`); `_record_registration_failure` is def at 5828 and `raise_registration_error` def at 5970; the phone-side helper is `relay_service.dart:_ensurePhoneDeviceId` def at line 548 with the register POST at 571-578, and `_ensureLocked` is def at 247 — verified 2026-12-01 against the app sources at `Documents/j_cloud_app/my_cloud_app/lib` (they are not part of this working copy, which tracks no `.dart` files); the 403 `"Your Basic plan already has an active laptop. Revoke the other laptop first."` block is at `server.py:12044-12052` (not 12043-12051). Two unsupported claims were removed rather than repaired: `_relayPremiumHeader` does not exist in the app, and the string "Relay is available on Premium and trial." appears nowhere in either repository — and the relay-entitlement claim itself was wrong as written: `_relay_user_is_premium` (def `online_backend.py:6677`) is called at 6825, 7357 and 7547, but only the first two raise the 403 `"A Premium subscription is required for relay sessions."` (6826-6832 and 7358-7364); the call at 7547 refuses an already-paired session with 401 `"Relay is not entitled."` (7548-7551). The `devices` schema claim was also corrected: `CREATE TABLE IF NOT EXISTS devices` at `online_backend.py:876-892` defines eight columns (`id`, `user_id`, `device_id`, `device_name`, `local_ip`, `tunnel_url`, `status`, `last_seen`), so "exactly five columns" in `STAGE3_DEVICE_LIMIT_FINDINGS.md` was wrong while the no-role/type point stands. None of these corrections changes a finding's status.
- **Test-count correction:** the earlier "28 tests" figure was from the run before those three tests existed. Re-run: `venv/Scripts/python.exe -m unittest test_device_account_lifecycle test_refresh_locking_contract -v` → **31 tests, OK** (19.7 s); `venv/Scripts/python.exe -m unittest test_device_account_lifecycle -v` → **12 tests, OK** (0.049 s). Re-run again the same day with pytest after the citations above were re-verified: `python -m pytest test_device_account_lifecycle.py` → **12 passed**, `python -m pytest test_refresh_locking_contract.py` → **19 passed** (`BasicDeviceTypeScopeTests` contributes 3 of the 12). Both local-only.
- **Effect on stage and branch status:** Stage 3's status is unchanged from the earlier entry today — active, investigation complete, findings escalated as E-6, owner decision outstanding. Stage 2 / 2B-1R and 2BR are untouched by this entry: their open items are unchanged and nothing in them was reopened, altered or completed. No Stage 3 finding is resolved by any of the above.

### 2026-12-01 (later, same day) — E-6 answered by the owner; the device-type rule is now fixed, the remediation is not written

- **What changed:** the owner chose **Option A plus C's notification** in answer to E-6. Option A keeps the Basic one-laptop limit counting only laptops, by having the phone register with an explicit device type (a persisted type/role on the row) instead of an inferred `phone-`-prefixed `device_id`; C adds that a user is notified when a phone row is counted against, or removed by, the Basic limit as Premium ends.
- **What this decision does not do:** it does not implement anything. No migration has been run, no `device_type`/role column or backfill exists, the Basic count is still every `devices` row, `count_devices`/`list_devices` still expose no type, and no notification exists. **F1, F1-B, F2 and F3 remain open**, and none may be reported as fixed until the migration, the count scoping, the type exposure and the notification exist and have been verified.
- **Owner decisions that are still owner-level after A + C:** the backfill's treatment of existing `phone-*` rows, and the exact wording of the downgrade-time notification. Neither is decided by this selection.
- **Not authorized by this selection:** any migration, any change to `online_backend.py`, `server.py` or the Flutter client, and any change to what `/api/v1/devices` or the Basic limit message says.
- **Evidence re-verified against the app sources:** with the owner's authorization the Flutter sources at `C:\Users\FAV-11\Documents\j_cloud_app` were read on 2026-12-01. `relay_service.dart`'s `_ensurePhoneDeviceId` is at line 548 (def statement; body 548-592) and its register POST at 571-578; `_ensureLocked`'s definition is at line 247; `subscription_screen.dart`'s laptop wording is at 1374/1384/1391; `devices_screen.dart`'s row icon, revoke tooltip, confirmation string and empty state are at 247/358/113/470. Two citations were themselves wrong and are now corrected — an interim note here briefly claimed 547 and 1396, which the files do not support: both are 548 and 1391 as above. `relay_service.dart:538`'s comment is quoted exactly as 'the phone is not a "device" in the online backend yet'. The app sources are outside this project folder and are not tracked here, so they remain unverifiable from the repository alone.
- **Effect on stage and branch status:** Stage 3 is still active and still open; A + C only fixes the intended rule. Stage 2 / 2B-1R and 2BR are untouched by this entry: their open items are unchanged and nothing in them was reopened, altered or completed. No Stage 3 finding is resolved by the decision.
- **Exclusions:** no migration, no production database access, no source change, no commit, no push, no tag, no build, no deployment, and no claim that any Stage 3 finding is fixed.

## Item zero - Commit the unverified Recovery Step 5 change set (prerequisite to every package)

**2026-11-25 — Implementation status: commit AUTHORIZED; the commit was not executed by this document update.**

- **Finding:** Recovery Steps 1–5 exist only as uncommitted working-tree changes; no commit contains this recovery change set. The latest repository commit is `a87e4f7`, dated **2026-11-14** (`fix: preserve protected credentials on storage failure`).
- **SUPERSEDED 2026-11-30 — the finding above no longer describes the repository.** The recovery change set is committed: `git log -1` is `ee919ad` (2026-11-30); `git log --oneline --diff-filter=A -- jcloud_pairing_recovery.py migrations/versions/0014_recovery_attempts.py` reports `1dba72f`, dated 2026-11-27, "chore: preserve the unverified resumable pairing recovery change set"; and every distinct file named in the table below is tracked with a clean working tree. See the closure record under this heading.
- **Evidence:** Read-only `git status --porcelain`, `git log`, and committed-versus-working `grep` counts using case-insensitive `recovery` unless a more specific marker is shown:

  | File | HEAD count | Working-tree count |
  |---|---:|---:|
  | `server.py` | 5 | 212 |
  | `server.py`, marker `pairing_recovery` | 0 | 71 |
  | `online_backend.py` | 0 | 229 |
  | `online_backend.py`, marker `jcloud_recovery` | 0 | 28 |
  | `jcloud_pairing_recovery.py` | untracked; absent from HEAD | 29 |
  | `migrations/versions/0014_recovery_attempts.py` | untracked; absent from HEAD | 32 |
  | `RECOVERY_IMPLEMENTATION_PLAN.md` | untracked; absent from HEAD | 96 |
  | `test_pairing_recovery.py` | untracked; absent from HEAD | 24 |
  | `test_pairing_recovery_client.py` | untracked; absent from HEAD | 30 |
  | `test_recovery_migration_contract.py` | untracked; absent from HEAD | 58 |
  | `test_recovery_state_machine.py` | untracked; absent from HEAD | 73 |
  | `test_refresh_locking_contract.py` | untracked; absent from HEAD | 1 |

  Migration 0014 has **zero commits touching it** across the inspected repository history. The five pre-existing `recovery` references in committed `server.py` concern sign-in/startup recovery, not this pairing-recovery change set.
- **Consequence:** A lost checkout, `git checkout -- .`, or disk failure could destroy Checkpoints 1–5 with no Git recovery path; no independent second copy was verified by this audit.
- **Required action:** Before authorizing or starting Packages A–E, separately authorize and commit the reviewed change set and confirm that a second copy exists.

**2026-11-25 — Owner authorization recorded: one laptop/backend commit of the reviewed Recovery Step 5 change set.**

- **Authorized:** Exactly one commit in this repository containing the reviewed Recovery Steps 1–5 change set, so the locally complete implementation stops existing only in the working tree. The authorization covers preparing and creating that commit; it does not cover a push, tag, release, deployment, migration execution or production action.
- **Content boundary:** The commit is limited to the recovery change set: `server.py`, `online_backend.py`, `jcloud_pairing_recovery.py`, `migrations/versions/0014_recovery_attempts.py`, `RECOVERY_IMPLEMENTATION_PLAN.md`, this roadmap, and the recovery/pairing test files named in the table above. Unrelated working-tree changes and artifacts are excluded: `UNSIGNED_INSTALLER_LIMITATIONS.md`, `build_desktop.ps1`, `jcloud_push_b1.py`, `.tooling/`, `build/`, `dist/`, `JCloudServer-Setup.exe*`, `*.log`, `debug_*.py`, `inspect_prod_db.py`, `run_test_20.py`, `diag_dns.ps1`, `online_backend_diff.txt`, `physics-scheme-of-work-ss1-ss3.md`, and the untracked `=6.0,` file.
- **Package A overlap:** The 2026-11-25 Package A hunks also touch `server.py`, `online_backend.py`, `test_pairing_identity.py` and `test_device_account_lifecycle.py`. The two source files can be separated by hunk-level staging. The two test files are untracked and have no committed prior version, so they are simply left out of the Item zero commit; their Package A extensions remain uncommitted under that separate authorization. If the source hunks cannot be separated cleanly, make one commit and record that it contains both authorized change sets — never drop either.
- **Commit expectation:** One commit whose message identifies the resumable pairing recovery change set and its unverified status. The message must not claim deployment, independent verification or a security pass.
- **Not executed here:** No `git add`, commit or push was performed by this roadmap update. Recording the authorization stages nothing.
- **Still outstanding:** The second-copy confirmation was not provided and is not created by the commit. A commit is one durable copy in one repository; it does not establish an independent backup.
- **Gate remaining after authorization:** Packages C–E remain unauthorized. Package A's and Package B's separate authorizations, implementations and local test results are recorded in §12.3.

**2026-11-30 — Item zero CLOSED at the durability gate (roadmap item 8).**

- **Executed commit:** `1dba72f`, 2026-11-27, `chore: preserve the unverified resumable pairing recovery change set`. The commit's message preserves the change set's unverified status and claims no deployment, independent verification or security pass, as the authorization required.
- **Current verified state:** `git log -1` → `ee919ad` (2026-11-30, "docs: record the ticket-retirement fix and Package E tests as committed"); `git rev-list --count HEAD` → **91**. All ten distinct files in the table above are reported tracked by `git ls-files --error-unmatch`, and `git status --porcelain` returns no entry for any of them. The table's "zero commits touching it" claim for migration 0014 is likewise superseded: 0014 arrives in `1dba72f` and is recorded in `MIGRATIONS.txt:27` as the `jcloud_recovery` schema (attempts, attempt_steps, step_keys, resume_tickets), with its production application on 2026-11-29 recorded at `MIGRATIONS.txt:32`.
- **What is now durable:** the Checkpoints 1–5 change set, migration 0014, `RECOVERY_IMPLEMENTATION_PLAN.md` and the five recovery test files named above all exist in Git history. A lost checkout, a `git checkout -- .` or disk failure no longer destroys them without a Git recovery path.
- **What is NOT durable — new integrity finding, recorded and not fixed.** `test_local_renewal.py` (14 tests: `test_01` … `test_14`, cited elsewhere in this roadmap as passing evidence) is still **untracked**: `git ls-files --error-unmatch test_local_renewal.py` fails and `git status --porcelain` reports `?? test_local_renewal.py`. It is absent from `1dba72f` and from both second-copy artifacts. One working-tree change to it — the concurrency fix to `test_12_concurrent_renewals_safe` that hoists the request mock outside the thread barrier — exists only in that untracked file. Recommended action: add it in the next authorized commit, or state explicitly that the 14-test evidence rests on an uncommitted file.
- **Second copy — produced; the staleness caveat recorded here on 2026-11-28 is CLOSED.** Under roadmap item 3 the implementing agent created, in the Git-ignored `staging/item_zero/`: `item_zero_backend.bundle`, `item_zero_backend.patch` (the `1dba72f` change set alone), `item_zero_backend.paths.txt` (the 11 files of `1dba72f`) and SHA-256 entries in `CHECKSUMS.sha256`. **2026-11-30 — refreshed to the then-current HEAD.** The bundle was rebuilt with `git bundle create … --all` so its tip is now `ee919ad` (2026-11-30) rather than `bab6d35` (2026-11-28); `git bundle verify` reports "The bundle records a complete history", `git merge-base --is-ancestor 1dba72f ee919ad` exits 0, and `sha256sum -c CHECKSUMS.sha256` passes on all four artifacts. The eight commits the earlier note counted as missing — `a0b19b3`, `5b7fd2e`, `d7a4b67`, `8ddb78a`, `8a4b2ee`, `ca8f76d`, `50b2838`, `ee919ad` — are therefore inside the bundle, so restoring it yields a repository carrying the Package E refresh-contract tests, the abandoned-ticket retirement fix, the push-B1 user-row lock ordering and the laptop pairing interlock. The change-set patch and `.paths.txt` were not regenerated and did not need to be: they describe `1dba72f`, which is unchanged. **Residual limitation:** a bundle carries committed history only, so the working-tree edits made to `PACKAGE_D_STAGING_PLAN.md` and `SECURITY_REVIEW_MASTER_ROADMAP.md` on 2026-11-30, and the still-untracked `test_local_renewal.py` recorded above, are not in it — this second copy substitutes for neither a commit nor the off-machine placement still owed.
- **Off-machine copy still owed by the owner.** `staging/` is Git-ignored, so nothing in it protects against loss of this machine. The owner must place one bundle per repository on separate media and verify identity with `sha256sum -c CHECKSUMS.sha256`.
- **Gate consequence:** Item zero no longer blocks Packages A–E.

### Item zero.1 - The phone-side change set is not in this repository

**2026-11-25 — Implementation status: phone-side commit AUTHORIZED; the commit was not executed by this document update.**

- **Finding:** This laptop/backend repository tracks **0 `.dart` files and 0 `.kt` files**, and has neither `lib/` nor `my_cloud_app/`. A commit here therefore protects none of the Checkpoint 1–5 phone work.
- **Recorded phone scope:** Checkpoint 5 records edits to recovery-related `MainActivity.kt`, `api_service.dart`, `pairing_screen.dart`, and `root_shell.dart`, plus three new services/models and one test; that entry does not name the latter four files (roadmap lines 1045–1059). The separate phone worktree currently shows those new files as untracked `lib/services/pairing_recovery.dart`, `lib/services/network_prefix_service.dart`, `lib/models/recovery_models.dart`, and `test/pairing_recovery_test.dart`.
- **Location and version control:** The Flutter client is at `C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app`, which is a separate Git repository. It is version-controlled, but its recovery work is uncommitted; its latest commit is `8f2b772` dated 2026-11-14. **A second copy could not be determined from this inspection.**
- **Consequence:** Item zero's laptop/backend commit prerequisite could be satisfied while the phone-side half of Steps 1–5 remains as exposed as before.
- **Required action:** Before authorizing or starting Packages A–E, confirm that the Flutter/Android tree is version-controlled with **no uncommitted recovery work**, and confirm that a second copy exists.

**2026-11-25 — Owner authorization recorded: one commit in the separate Flutter/Android repository for the phone-side Recovery Steps 1–5 work.**

- **Authorized:** Exactly one commit in `C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app` containing the phone-side Checkpoint 1–5 recovery change set: the recovery-related `.kt` and `.dart` modifications recorded at Checkpoint 5, plus the untracked `lib/services/pairing_recovery.dart`, `lib/services/network_prefix_service.dart`, `lib/models/recovery_models.dart` and `test/pairing_recovery_test.dart`.
- **Review requirement:** That repository's full status must be reviewed with `git diff` and `git status` immediately before the commit, because this roadmap cannot see changes made after the recorded inspection. Unrelated phone worktree changes are excluded.
- **Exclusions:** No `git push`, tag, release build, signing change, store upload or device deployment. No Step 6 credential-synchronization work is included.
- **Not executed here:** No `git add`, commit or push was performed in the phone repository by this roadmap update.
- **Still outstanding:** The second-copy confirmation was not provided. A commit in the phone repository is one durable copy, not an independent backup.
- **Gate remaining after authorization:** Packages C–E remain unauthorized; Package B's separate authorization, implementation and local test results are recorded in §12.3. Package B's Flutter work is a separate change set and must not be folded into this Item zero.1 commit.

**2026-11-30 — Item zero.1 CLOSED at the durability gate (roadmap item 8).**

- **Executed commit:** `2f45a6c` in the phone repository `C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app` — "chore: preserve the unverified phone-side pairing recovery change set". Its parent `1ababb4` is the Package D2 implementation; the bundle tip `d166b44` (2026-11-28) records the dart-define runtime test. Provenance was read from the second-copy record in `staging/item_zero/README.md`, which documents the phone-side `git log -1 2f45a6c` and the clean `git bundle verify` of 2026-11-28; the phone repository itself was re-read on 2026-11-30 to confirm its current tip.
- **Current verified state:** the phone repository's HEAD is `d166b44`, **0 commits behind the recorded bundle tip** (`git -C <phone repo> rev-list --count d166b44..HEAD` → 0), so the phone second-copy bundle is not stale.
- **The "untracked" evidence above is superseded.** `git ls-files --error-unmatch lib/services/pairing_recovery.dart lib/services/network_prefix_service.dart lib/models/recovery_models.dart test/pairing_recovery_test.dart` no longer reports "did not match any file(s) known to git", and `git status` no longer shows them as untracked or modified. The recorded phone tip is now `d166b44`, not `8f2b772`.
- **Committed phone scope (8 files, 2129 insertions, 188 deletions):** new `lib/services/pairing_recovery.dart` (+315), `lib/services/network_prefix_service.dart` (+240), `lib/models/recovery_models.dart` (+65), `test/pairing_recovery_test.dart` (+212), and edits to `lib/services/api_service.dart` (+992), `lib/screens/pairing_screen.dart` (+296), `lib/screens/root_shell.dart` (+125) and `MainActivity.kt` (+72).
- **Second copy — produced and current.** `staging/item_zero/phone-item-zero.2f45a6c.bundle` (full history to `d166b44`), `phone-item-zero.2f45a6c.patch` (the `2f45a6c` change set alone), `phone-item-zero.2f45a6c.paths.txt`, and SHA-256 entries in `CHECKSUMS.sha256`. No off-machine placement has been made, and any phone commit after 2026-11-28 would not be in the bundle.
- **Still owed by the owner:** place each bundle on separate media and verify with `sha256sum -c CHECKSUMS.sha256`.
  - **2026-11-30 — backend bundle refreshed.** `staging/item_zero/item_zero_backend.bundle` was rebuilt from HEAD `ee919ad` (2026-11-30), closing the 8-commit gap recorded above the previous tip `bab6d35`; `git bundle verify` reports a complete history and `1dba72f` is still an ancestor of the new tip. `CHECKSUMS.sha256` now carries `79ef713fc5df7775fe116e20820ce0e8b951d958bb3a4feb45f1fb455fd28db9 *item_zero_backend.bundle`. The change-set patch and `.paths.txt` did not change: `1dba72f` is the same change set. The bundle still cannot contain uncommitted worktree edits, so the roadmap and `PACKAGE_D_STAGING_PLAN.md` edits made on 2026-11-30 are not in it.
- **Gate consequence:** Item zero.1 no longer blocks Packages A–E.

- **Evidence boundary:** Everything in §§12.1–12.6 described as "implemented in source" or "locally complete" rested on an uncommitted working tree **as of 2026-11-25**. That boundary is now lifted for the recovery change sets: both are committed (`1dba72f`, `2f45a6c`). Files still outside version control — `test_local_renewal.py` and the working-tree artifacts the authorization excluded — remain unverified-durable.

## 12.1 Closed decisions

| Decision or topic | One-line outcome | Why closed | Evidence |
|---|---|---|---|
| **2B-1R Topic 1** | No automatic same-code retry after any HTTP response. | Owner selected Option A permanently; an HTTP response cannot provide Decision 1's positive proof that no relevant state changed. | Decision 29; `server.py:1357-1362`; `server.py:1420-1455`. |
| **2B-1R Topic 4** | Final same-code retry rules are closed without prohibiting every user-initiated consideration permitted by Decision 1. | Decision 29 closes the automatic-response-triggered path and preserves Decision 1's boundary. | Decision 29; Decision 1 at `SECURITY_REVIEW_MASTER_ROADMAP.md:188-198`. |
| **Decision 30 / finding** | The Flutter client has no `pairing_in_progress` state and collapses initial non-recovery 409 responses to reactivation. | Direct read-only source inspection and repository-wide source search; this is a factual finding, not a security pass. | `server.py:764-772`, `server.py:1357-1362`; `my_cloud_app/lib/services/api_service.dart:4337-4349`, `4828-4848`; `my_cloud_app/lib/screens/pairing_screen.dart:182-201`, `317-325`. |
| **2B-1R Topic 2** | Initial `pairing_in_progress` is presented as an honest busy state; no Reactivate, no automatic retry and no false state claim. | Decision 31 selects the only response consistent with Decisions 1, 7 and 29 and the actual server state. | Decision 31; `my_cloud_app/lib/screens/pairing_screen.dart:182-201`; `server.py:1357-1362`. |
| **2B-1R Topic 5** | The 409-handling and stale-code defects are dispositioned by a code-first taxonomy and a small client/server correction. | Decision 31 identifies the actual response vocabulary and rejects the bare-409-to-removed mapping. | Decision 31; `server.py:5752-5756`, `5899-5906`; `online_backend.py:4576-4584`; `my_cloud_app/lib/services/api_service.dart:4840-4848`. |
| **2B-1R Topic 3** | Partial completion is not success or rollback; recovery uses an explicit minimal unfinished-pairing message. | Already settled by Decision 7 and reinforced by Decisions 5, 13, 15–18 and 31; no new decision was needed. | Decision 7; Decision 31. |
| **Recovery Step 5 local work** | Checkpoints 1–5 are locally complete at the recorded local gate. | Recorded executed local test evidence; this is not staging, deployment or independent security verification. | Roadmap entries dated 2026-11-22; `RECOVERY_IMPLEMENTATION_PLAN.md`. |

Decision 32 is now listed under E-1 and is **ratified by the owner on 2026-11-25 as Option B**. No interlock source behavior has changed; Package A's separate response-contract change is recorded in §12.3.

## 12.2 Escalated to owner

### E-1 — Laptop-wide pairing transaction interlock (Decision 32)

- **Decision required:** May the laptop reject every competing state-changing pairing transaction laptop-wide, including a new `/pair/start`, instead of protecting only one session?
- **Options:** (A) preserve the current session-only claim; (B) adopt the laptop-wide non-blocking interlock and change the existing `test_19_new_session_claim_is_not_globally_blocked` expectation; (C) attempt cancellation of an older transaction.
- **Recommendation:** Option B. It is the only option that can prevent overlapping registration, ownership, token and local-session work without claiming impossible rollback.
- **Why this is owner-level:** It changes the established 2B-1 concurrency boundary and creates an explicit availability trade-off: a second phone must wait while the first transaction runs. Current source deliberately allows two session claims (`test_pairing_identity.py:735-749`). This is not a routine coding choice, and changing that test without approval would silently alter an accepted behavior.

**2026-11-25 — Owner authorization recorded: Option B (Decision 32 ratified).**

- **Authorized:** The laptop-wide non-blocking pairing interlock. Competing `/pair/start`, `/pair` and `/pair/resume` are rejected with the explicit busy outcome while a transaction holds the lock; requests are not queued.
- **Test change this authorization permits:** The existing `test_19_new_session_claim_is_not_globally_blocked` expectation may be replaced. That expectation encoded the independent-session-claim behaviour this decision rejects, so this entry is the approval whose absence the note above describes. The replacement must assert laptop-wide rejection with no side effects, and lock release on success, controlled failure and exception.
- **Accepted trade-off:** A second phone waits while the first pairing transaction runs.
- **Boundary:** This ratifies the decision only. Package C still requires its own separate implementation approval, its controlled concurrency tests, and the documented single-process deployment assumption.
- **Gate remaining after ratification:** Package C is no longer blocked by an owner decision, but it still needs separate implementation approval, its controlled concurrency tests and the documented single-process deployment assumption. The current session-scoped code remains active until then; no overlap fix may be claimed.

### E-2 — Revoked-device reactivation and bare 409 meaning

- **Decision required:** What should ordinary registration do with a previously revoked device, and which condition, if any, may display the removed-laptop Reactivate prompt?
- **Options:** (A) preserve the current ordinary-upsert reclaim of a revoked device; (B) require the explicit confirmation/reactivation path before a revoked device becomes active again; (C) allow reclaim only by the same account and require a fresh pairing for a different account.
- **Current evidence:** The online upsert permits a revoked row to be updated and set active regardless of owner (`online_backend.py:4540-4584`), while the laptop treats every registration 409 as `removed` (`server.py:5752-5756`, `5899-5906`). The online backend's actual 409 is an active device belonging to another account (`online_backend.py:4576-4584`). These statements cannot all be true.
- **Recommendation:** Option A for this closeout, with the false 409-to-removed presentation removed as selected by Decision 31. A valid check-code pairing already proves local possession; reopening the broader device-lifecycle trust boundary belongs to the Stage 1/Stage 3 review unless the owner rules otherwise. No reactivation design is approved here.

**2026-11-25 — Owner authorization recorded: Option A.**

- **Authorized:** Ordinary device registration may continue to reclaim a `revoked` row and return it to `active` through the existing upsert, on a valid check-code pairing.
- **Also authorized:** Removing the false registration-409-to-removed presentation, as already selected by Decision 31.
- **Boundary:** No reactivation design is approved by this entry and no broader device-lifecycle redesign is opened. Packages A and B still need separate implementation approvals before the 409 translation changes. E-2 and E-5 are answered together on 2026-11-25.
- **Gate remaining after authorization:** Reactivate may be presented only on an explicitly coded, verified removal condition. Under E-5's authorized Option A no registration-specific removal code is to be added, so no Reactivate display survives on an unrelated registration 409. Packages A and B still require separate implementation approvals.

### E-3 — Supported pre-recovery pairing clients and credential persistence

- **Decision required:** After the recovery schema is deployed, may an older phone continue pairing without the `recovery` object even though the no-recovery laptop path does not verify that the refresh token was stored?
- **Options:** (A) require a recovery-capable client for every new pairing; (B) preserve an unbounded legacy path with no verified persistence guarantee; (C) introduce an explicit minimum-version/feature gate and a time-limited compatibility window.
- **Current evidence:** The recovery-aware path checks the saved refresh token and readback (`server.py:7650-7674`), but the no-recovery path still calls `save_online_refresh_token(refresh_token)` without checking its boolean result (`server.py:7675-7676`; the helper itself returns `False` on failure at `server.py:3079-3087`). The current Flutter pairing flow always constructs the recovery object (`my_cloud_app/lib/services/api_service.dart:4735-4745`), but the backend still accepts absence.
- **Recommendation:** Option C if a compatibility window is required; otherwise Option A. This is a compatibility/business policy question, not a technical implementation detail, because it determines which installed clients may continue to pair.

**2026-11-25 — Owner authorization recorded: the recommendation as written — Option C where a compatibility window is required, otherwise Option A.**

- **Authorized:** Option A is the end state for every new pairing. Option C is the authorized route to that end state when installed clients must keep pairing through a rollout; the two are not alternatives in this authorization, C is the transition to A.
- **Parameter recorded 2026-11-25 — minimum recovery-capable client version: NOT DETERMINABLE from current source, and `1.0.0+1` does not qualify.**
  - The gate needs a version in the request. `server.py:1483` already forwards `recovery.get("client_version")`, but the Flutter pairing payload sends only `attempt_secret`, `phone_device_id` and optionally `replace_attempt_id` (`my_cloud_app/lib/services/api_service.dart:4740-4745`). A case-insensitive search of the whole Flutter repository for `client_version`/`clientVersion` returns **zero** matches. Without the field the laptop compares against `None` for every client, so no gate can tell a capable client from a legacy one.
  - The app has one version source only: `pubspec.yaml` `version: 1.0.0+1`, propagated to Android through `flutter.versionName`/`flutter.versionCode` (`my_cloud_app/android/app/build.gradle.kts:59-60`). There is no separate client-version constant.
  - `1.0.0+1` does **not** qualify because the recovery-capable flow is unreleased: Flutter HEAD is `8f2b772` (2026-11-14); `lib/services/pairing_recovery.dart`, `lib/services/network_prefix_service.dart`, `lib/models/recovery_models.dart` and `test/pairing_recovery_test.dart` are **untracked** (`git ls-files --error-unmatch` reports "did not match any file(s) known to git"); `lib/services/api_service.dart` and `lib/main.dart` are modified. No released build is recovery-capable. *(Superseded 2026-11-30: that working-tree state was committed two days later as `2f45a6c` (2026-11-27, "chore: preserve the unverified phone-side pairing recovery change set"), so the four files are now tracked and the phone tip is `d166b44` (2026-11-28), not `8f2b772` — but a commit is not a release, so the conclusion that no *released* build is recovery-capable is unchanged.)*
  - **Determination rule:** the minimum version is the first `pubspec.yaml` `version:` value whose build sends `client_version` in the `recovery` object of `/api/v1/system/pair`, recorded when that release is cut. Recording a minimum version before then would name a version whose payload no implementation can identify.
  - `client_version` is parsed, optional and forwarded but never compared: `payload.get("client_version")`, `(version or "")[:64] or None`, `client_version: str | None = None`, `if client_version: body["client_version"] = client_version` (`jcloud_pairing_recovery.py:83`, `94`, `145`, `154-155`); account side `client_version: Optional[str] = None` (`online_backend.py:7951`). No floor comparison exists in either repository.

- **Parameter recorded 2026-11-25 — compatibility-window start and duration: start is fixed, duration is not set.**
  - **Start:** the release of the first recovery-capable build, **not** the deployment of migration 0014. Anchoring the window to schema deployment would start the clock with zero recovery-capable clients in the field.
  - **Duration:** not set. It needs an update-propagation input this audit does not have — how fast installed clients move to a new release, and whether a back-port release will be shipped to the existing base. The window therefore runs from the first recovery-capable release until that build reaches an install share the owner accepts; the numeric duration is set by the owner at that release from actual install data.
  - Consequence of the authorized Option C: because no released build is recovery-capable, a window measured from schema deployment would have to cover 100% of installed clients. Enabling a hard gate at migration-0014 deployment time is not a compatibility window but a forced migration with no capable build to move to.
  - Implementable sequence under the authorized Option C: (1) deploy migration 0014 and the laptop recovery-aware path with the legacy no-recovery path still accepted; (2) ship the recovery-capable client that sends `client_version`; (3) only then enable the gate. Gate-enable is a separate, later step. The window is the interval inside step 3, and no interval exists before step 2 has shipped.
- **Boundary:** No change to the no-recovery path is authorized here. The unchecked `save_online_refresh_token` boolean return stays as it is until a package is approved.
- **Gate remaining after authorization:** A universal "credential persistence verified" claim is now permitted for the recovery-aware path only. Changing or removing the unchecked legacy `save_online_refresh_token` return still requires a package implementation approval; the recovery-aware implementation was already not blocked. The Option C minimum-version comparison is itself unbuilt: no code in either repository compares `client_version` to a floor, so building it is package implementation work and is not authorized by this ratification.

### E-4 — Lost laptop refresh-response policy and Recovery Step 6

- **Decision required:** Should J-Cloud add a one-time replay/recovery cache for a refresh response that was committed but lost on the network, or preserve the current fail-closed reuse detection and accept that the laptop may need a fresh pairing/local renewal?
- **Options:** (A) add a short-lived encrypted rotation-outcome replay facility; (B) preserve current fail-closed family revocation and require re-pairing/local renewal after a lost response; (C) defer the choice to Recovery Step 6.
- **Current evidence:** `/auth/refresh` revokes the used row and issues a replacement inside the device/token locks (`online_backend.py:3828-3898`), but a retry of a spent token is treated as reuse and can revoke the family. The schema stores only hashes, so it cannot reproduce the lost plaintext replacement. This is outside pairing's exact-row compensation.
- **Recommendation:** Option B for a later Step 6 decision. It preserves the security property and avoids a new credential-retention design; the availability consequence is an accepted limitation to be recorded, not silently fixed.

**2026-11-25 — Owner authorization recorded: Option B.**

- **Authorized:** Preserve the current fail-closed refresh reuse detection and family revocation. No replay/recovery cache for a refresh response that was committed but lost on the network. After a lost response the laptop may require a fresh pairing or local renewal.
- **Accepted limitation:** The availability consequence is an accepted, recorded limitation. It must not be silently fixed by later work and is not treated as a security defect to be closed.
- **Boundary:** No Step 6 implementation is authorized by this entry. Package E still requires separate implementation approval.
- **Gate remaining after authorization:** Any Step 6 implementation and any claim that lost refresh responses are recovered remain unauthorized. No pairing-recovery work is affected.

### E-5 — Does a removed-laptop condition exist at all?

**2026-11-25 — Implementation status: NOT IMPLEMENTED / not authorized.**

- **Finding:** In the device-registration path that drives pairing Reactivate, no current server response means "this laptop was removed from this account." `register_device` permits `active` and `revoked` device states, but its upsert updates a conflicting row when `devices.status = 'revoked'` and sets it back to `active` (`online_backend.py:4426-4429`, `4540-4551`). Its only registration 409 is instead "already registered to another active account" (`online_backend.py:4575-4584`). The laptop translates every registration 409 into `removed`, sets reactivation-required state, and emits the removed-laptop message itself (`server.py:5752-5756`, `5899-5906`, `6064-6073`).
- **Separate status signal, not a removal response in pairing registration:** `devices.status` is constrained to `active` or `revoked` (`online_backend.py:850-855`, `1320-1328`), and `get_device_status` returns that raw value (`online_backend.py:3907-3944`). The previous sentence's "not a removal response" conclusion bounds the **pairing-registration path only**; it must not be read as saying that nothing consumes `revoked`.
- **The request guard already consumes revocation:** `require_auth` calls `GET /api/v1/devices/{device_id}/status` for a device-bound local session (`server.py:1916-1920`, `1963-1968`, `2060-2064`), retrying once after an online 401 if token refresh succeeds (`server.py:2070-2099`). A 404 clears the cached status, sets `device.is_active = False`, deletes every local `SessionModel` row for that device, commits those changes, and returns **401** with detail **"This device has been revoked. Please pair the laptop again."** (`server.py:2105-2122`). A 200 whose `status` is anything other than `active` performs the same cache clearing, local-device disablement, device-session deletion and commit, then returns the same **401** and detail (`server.py:2140-2141`, `2146-2180`). Any other non-200 leaves those device/session mutations undone and raises **503**, code `online_error`, detail **"My Cloud online couldn't confirm this phone right now. Try again in a moment."** (`server.py:2124-2138`). If the initial online 401 cannot be refreshed, the guard instead raises **503**, code `laptop_signin_unavailable`, detail **"This laptop couldn't renew its My Cloud sign-in right now. Your phone pairing is intact; check the laptop's internet connection and try again."** (`server.py:2070-2093`).
- **Reachability:** The guard runs for protected requests carrying an existing device-bound session, both before a replacement/new pairing is completed and during ordinary post-pairing use; protected examples include manual device registration and system information (`server.py:6333-6337`, `11241-11243`). The initial `/pair/start`, `/pair`, and `/pair/resume` handlers do **not** declare `Depends(require_auth)`, so this guard is not itself part of those initial-pairing handlers (`server.py:7226-7228`, `7309-7315`, `7776-7781`).
- **Actual Flutter presentation:** If a `/pair` response itself carries that 401 detail, `finishSecurePairing` assigns `_pairErrorMessage(res)` to `lastPairError`; `_pairErrorMessage` preserves a non-empty string `detail`, and a 401 sets neither the 409 Reactivate flag nor the 400 restart flag (`my_cloud_app/lib/services/api_service.dart:4205-4227`, `4644-4652`, `4828-4848`). `_pairLaptop` therefore displays **"This device has been revoked. Please pair the laptop again."** as the red, centered `_error` text, without opening Reactivate (`my_cloud_app/lib/screens/pairing_screen.dart:182-204`, `219-234`, `473-481`). Separately, when the guard's 401 arises on an existing-session protected request, `hasValidLocalSession` enters `_handleUnauthorized`; only a permanent renewal failure clears the local token, secure-stored token and image cache and invokes `onUnauthorized` (`my_cloud_app/lib/services/api_service.dart:1055-1082`, `2354-2388`). `main.dart` then opens `PairDeviceScreen` with the orange reason **"Your laptop no longer recognises this phone. Pair again to access your files."**, not the server's original detail (`my_cloud_app/lib/main.dart:55-77`; `my_cloud_app/lib/screens/pairing_screen.dart:18-24`, `424-443`). A temporary renewal failure does not open that pairing screen.
- **Consequence:** The removed-laptop Reactivate prompt currently fires in the active-foreign-account conflict—the case where that explanation is wrong. If Packages A and B remove the bare-409 translation as designed, this registration-driven reactivation route goes dark because no truthfully coded registration-removal condition remains. That does **not** disable or duplicate away the request guard's existing 401 revocation enforcement.
- **Owner questions:** (i) This is not an either-or question about whether removal exists: the request guard already provides a working, server-truthful removed/revoked operation. The genuinely open question is narrower—does the pairing-registration path need its own truthful removal code in addition to that guard? (ii) May Reactivate ever be displayed on a registration 409 that does not mean removal, and if so under what separately truthful condition?

- **Options:** (A) Preserve revocation as the existing authorization/lifecycle operation; never offer Reactivate for an unrelated registration conflict, and resolve revoked-row reclaim under E-2 without adding a registration-specific removal signal. (B) Define a same-account revoked-device registration refusal with a stable, reachable code and offer Reactivate only for that condition; this requires a corresponding registration/lifecycle design. (C) Preserve the bare-409-to-removed behavior, which current source evidence contradicts.
- **Option A consequence:** Adding a server 409 `device_removed` would not create the removal concept; it would duplicate the guard's existing 401 revocation semantics. The signals would differ in operation and timing, not in the underlying account fact: the guard's 401 enforces revocation on an existing-session protected request and performs local disablement/session deletion, while a registration 409 would classify a pairing-time registration refusal before a new session is issued and would not itself prove those guard side effects. The current registration 409 instead means active-foreign-account conflict (`online_backend.py:4575-4584`).
- **Recommendation:** **Option A remains recommended, with a corrected reason.** Removal is not absent: the request guard already implements it. Option A avoids duplicating that concept with a new pairing-registration 409 and keeps Reactivate off unrelated 409 responses. Choose Option B only if a separately truthful pairing-time registration refusal and explicit reactivation boundary are needed in addition to guard enforcement, and disposition that choice together with E-2. Option C is not supportable.

**2026-11-25 — Owner authorization recorded: Option A.**

- **Authorized:** Revocation remains the existing authorization/lifecycle operation, enforced by the request guard's existing 401. No new `device_removed` registration code is to be added, and Reactivate is not to be offered for an unrelated registration conflict.
- **Answers to the two owner questions above:** (i) No — the pairing-registration path does not need its own removal code in addition to the guard. (ii) No — Reactivate may not be displayed on a registration 409 that does not truthfully mean removal; the only truthful presentation is the guard's existing revocation message.
- **Boundary:** These answers are derived from the authorized Option A rather than separately adjudicated, and are recorded here so the question does not reopen during Package A/B review. E-5 and E-2 are answered together on 2026-11-25.
- **Relationship to E-2:** E-2's existing revoked-row reclaim question remains valid, but its answer is conditional on E-5. E-5 and E-2 must be dispositioned together; E-2 is unchanged.
- **Audit boundary:** The original E-5 review read `register_device`, `get_device_status`, `revoke_device`, `reactivate_device`, the device-status schema/constraint, and the laptop's `register_with_online_backend`, `_record_registration_failure`, `raise_registration_error`, and `reactivate_removed_laptop`. This amendment additionally read `require_auth`, the initial pairing-route signatures, Flutter `_pairErrorMessage`, `finishSecurePairing`, `_pairLaptop`, `PairDeviceScreen.build`, `hasValidLocalSession`, `_handleUnauthorized`, and `main.dart`'s `onUnauthorized` callback. It did not read the internals of `refresh_online_access_token` or `renewLocalSession`, every protected endpoint, the full `pair_device` body, a deployed backend, a database, or live device behavior. No runtime reachability frequency or visual rendering is claimed beyond the cited source paths.

### E-6 — Which device type owns the Basic one-laptop limit, and what happens to a phone row when Premium ends

- **Decision required:** Does the Basic "one laptop" limit count every active `devices` row (current behavior), and what should happen to a phone's `devices` row when an account stops being Premium?
- **Current evidence (Stage 3 investigation, 2026-12-01, source-level only):**
  - `devices` has no type/role column, and `register_device` (`online_backend.py:4456-4575`, def at 4456) counts `SELECT COUNT(*) FROM devices WHERE user_id=%s AND device_id != %s AND status='active'` under a user advisory lock (`_lock_registration_user`, def at 1532). The count therefore covers phones and laptops identically.
  - The phone does hold a row — verified 2026-12-01 against the app sources (see §12.7): `relay_service.dart:_ensurePhoneDeviceId()` (def at line 548, body 548-592) POSTs `/api/v1/devices/register` with `phone-<base36><seed>` and `device_name: 'My Cloud phone'` (lines 571-578), reached through `_ensureLocked()` (def at line 247).
  - Paid Basic accounts have no phone row today because `_relay_user_is_premium()` (def `online_backend.py:6677`) gates relay setup; the setup refusals are 403 `"A Premium subscription is required for relay sessions."` at `online_backend.py:6826-6832` and `7358-7364` (the third call, at 7547, refuses an already-paired session with 401 `"Relay is not entitled."` at `7548-7551`).
  - `_apply_paystack_entitlement()` (def at `online_backend.py:5147`, body 5163-5334) writes only the `subscriptions` and `paystack_transactions` rows — the Basic branch sets `plan_name`/`status`/`basic_owned`/`basic_purchase_reference`/`basic_purchased_at` and the Premium branch sets `plan_name`/`status`/`premium_active`/`premium_reference`/`premium_started_at`/`premium_expires_at`. Neither writes `devices`. (An earlier revision of this escalation cited "lines 3288-3390", which is Google token verification and not this function; the correct location is 5147 onward, and the write that actually lands a Premium→Basic downgrade is the lazy `_apply_premium_expiry()` at `online_backend.py:2035`, whose UPDATE touches `subscriptions` only.)
  - Result: a Basic account that was previously Premium or on trial holds 2 active rows, so `register_with_online_backend()` (def `server.py:6033`, called at `server.py:7544`, `7988` and `12034`) is refused 403, `_record_registration_failure` (def `server.py:5828`) sets `kind="limit"`, and `raise_registration_error` (def `server.py:5970`, message at 5983) tells the user to "Remove your old laptop from your account". `reactivate_device` (def `online_backend.py:4800`) raises the same 403 at lines 4909-4914 after the count query at 4888-4912, and `server.py:12044-12052` surfaces it as "Revoke the other laptop first."
  - `list_devices()` (`online_backend.py:4709`) returns no role, so neither the user nor the laptop app can identify which row is the phone; the remove action offered at `server.py:12044-12052` targets `DELETE /api/v1/devices/{device_id}` with that unpredictable id.
  - The phone row is nevertheless user-visible as a laptop: `subscription_screen.dart` (verified; heading "Paired Devices" at line 1374, "Could not load your laptops…" at 1384, "No laptops registered…" at 1391) and `devices_screen.dart` (`LucideIcons.laptop` per row at 247, a `tooltip: 'Revoke'` `IconButton` at 358, `'Revoke laptop?'` at 113, empty state at 470) label the list "Paired Devices"/"your laptops" and offer a remove action per row. `relay_service.dart:538`'s comment 'the phone is not a "device" in the online backend yet' is contradicted by the code beneath it.
  - Enforcement is otherwise consistent and no bypass exists: `register_device` (def 4456), `reactivate_device` (def 4800) and `revoke_device` (def 4742) all respect the count, and no endpoint other than register/reactivate writes `status='active'` in source. `list_devices`/`count_devices`/`/api/v1/plans` (`online_backend.py:2462-2499`) are read-only and self-consistent (`laptop_limit: 1` Basic at 2475, `null` Premium at 2486).
- **Options:**
  - (A) Keep one active device row per account as the rule, and make it observable: give devices a persisted type/role, scope the Basic count to laptops, and expose the type in `list_devices`/`count_devices`. Requires a migration and a backfill.
  - (B) Keep one active row per account and enforce it honestly: leave the count type-blind but correct the messages, so the user is told that a phone paired through Premium is counted and is shown its real device name.
  - (C) Keep the rule and make the state self-healing: revoke (or notify about) the phone's `devices` row when Premium ends, so a downgraded account returns to one active row.
- **Recommendation:** A together with C's notification, then A alone as the end state. Counting a phone against a laptop limit is not defensible as a product rule, and the current wording actively misdirects the user toward deleting the wrong device. C without A fixes only the accounts that downgrade. B is a partial mitigation, not a fix, and should be adopted as the immediate safety change only if A is deferred.
- **Owner decision (2026-12-01): A together with C's notification.** The owner selected the recommended option: give `devices` a persisted type/role, scope the Basic count to laptops, expose the type in `list_devices`/`count_devices`, and notify the user when a phone row is counted against or removed by the Basic limit when Premium ends. That supersedes the earlier "no agent-selected rule" position: the rule is now the owner's, so F1 and F2 may be remediated under it, and the Roadmap's prohibition on a migration and on source change for this finding is lifted for this decision only.
- **Implementation status (2026-12-01, source-level only — see the new history entry at the end of this log for the executed evidence and limits):** the change set now exists in the working copy. Migration `0016` adds `devices.device_type TEXT NOT NULL DEFAULT 'laptop'` with `CHECK (device_type IN ('laptop','phone'))`, backfills `device_id LIKE 'phone-%'` rows to `'phone'`, re-asserts row level security and removes the anon/authenticated grants; migration `0017` widens the notification outbox's kind CHECK to allow `'premium_ended'`. In `online_backend.py`: `_normalize_device_type()` accepts only the two known classes and rejects anything else with 400, `DeviceRegister` declares `device_type` (default `'laptop'`), `register_device` writes and refreshes the column under the existing user advisory lock and the Basic count in both `register_device` and `reactivate_device` is scoped to `device_type = 'laptop'`, and `list_devices` returns the type. For C's notification, `_apply_premium_expiry` calls `_notify_premium_downgrade_phone()`, which queues exactly one `premium_ended` event and only while the account still holds an ACTIVE phone row. Neither migration has been applied to any database, including staging; no deployment, commit or push has been made; and the Flutter registration call site is untouched, so nothing in this repository yet makes a *new* phone row declare `'phone'`.
- **What the decision does not authorize by itself:** the migration is not applied and has never been tested against a real PostgreSQL instance; the Basic-limit and device-list messages are unchanged; and no Stage 3 finding is closed. F1, F1-B, F2 and F3 stay open until the change set above is applied and verified against a real database and a real downgraded account. Implementation order and review of that change set are recorded separately under §12.3.
- **Still owner-level for the remaining pieces:** the backfill's treatment of existing `phone-*` rows (implemented as the `phone-%` prefix rule in `0016`), what the downgrade-time notification says (implemented as the generic `premium_ended` kind, no wording shipped to any client), and the Flutter half of Option A — `relay_service.dart:_ensurePhoneDeviceId` is outside this working copy and its register POST does not yet send a `device_type`, so rows created after `0016` is applied are still typed `'laptop'` until that client change lands.

## 12.3 Implementation order

Package A is authorized and implemented (2026-11-25, block below). No other step below is authorized by this section. The order exists so the owner can review a safe sequence and so a later implementer does not repeat this design review.

Order: **A (server contract) → B (Flutter consumption) → C (global interlock, ratified as Option B) → D (executable verification) → E (Step 6, scoped by E-4 Option B)**. A and B may be developed in parallel only if the server code is treated as the contract source; B must not be deployed before the server that emits the new codes. C must precede any claim that cross-device overlap is solved. D must precede any deployment or production-migration claim. E is now defined under E-4 Option B (below) and has no implementation authorization.

### Package A — Pairing response contract and stale-code server correction

1. **Objective:** Make initial-pairing outcomes machine-readable and stop treating bare 409 or bare 400 as removed-device/reactivation evidence.
2. **Selected design:** Decision 31's code-first taxonomy; explicit `pairing_in_progress`; a distinct registration-conflict code; no bare-409 reactivation mapping.
3. **Relevant decisions:** Decisions 1, 7, 29, 30 and 31; Decision 25 remains untouched for Resume.
4. **Likely source files/functions:** `server.py` `_pairing_session_transaction`, `check_pairing_session_attempt`, `pair_start`, `pair_reveal`, `raise_registration_error`, `_record_registration_failure`; `online_backend.py` `register_device` error response. Exact function names are proposals for read-only inspection, not an implementation patch.
5. **Database/migration effects:** None. Do not add or execute a migration for this package.
6. **Backend changes:** Return stable codes in the CodedHTTPException envelope; distinguish active-foreign-device conflict from removal; do not replace or cancel an active session.
7. **Laptop changes:** Treat only explicit removal evidence as removal; preserve the existing endpoint and auth behavior; leave recovery authority unchanged.
8. **Flutter/Android changes:** None in this package; Package B consumes the contract.
9. **Authentication/authorization impact:** None intended; account-token checks, device ownership checks and recovery secret verification remain unchanged.
10. **Concurrency/transaction impact:** No new database transaction. Preserve the existing session claim and one-pending-attempt guard. Decision 32 is separate.
11. **Failure handling:** Unknown codes must fall back to an honest non-reactivation error; a timeout must never become success or removal; no automatic replay.
12. **Compatibility:** Keep HTTP status values for existing clients where possible, but old clients that ignore codes will retain their old false reactivation behavior until updated. No server response may claim that a bare 409 proves removal.
13. **Tests required (executed 2026-11-25):** Extend `test_pairing_identity.py` and any existing pairing contract tests for: explicit busy code; recovery-prefix passthrough; active-foreign registration conflict; no `removed` classification from arbitrary 409; no success/rollback text. Results are recorded below.
14. **Acceptance criteria:** Every special initial-pairing state has a stable code; bare 409 cannot trigger Reactivate; the active session is not replaced by the error path; existing success/failure behavior remains; source-level tests pass under a future authorized run. The local tests below meet these criteria for the server contract; no deployed or client claim follows.
15. **Rollback strategy:** Revert only the package's localized response/classification hunks and tests; no data migration to reverse; keep the prior status behavior documented.
16. **Dependencies:** Decision 31; no dependency on Decision 32 or Step 6. Package B starts only after this contract is reviewed.
17. **Approval:** Authorized 2026-11-25 (block below). Implemented and locally tested; no deployment.

**2026-11-25 — Owner authorization recorded and Package A implemented: pairing response contract.**

- **Authorized:** The code-first initial-pairing taxonomy in this package, the distinct registration-conflict code, removal of the bare-409-to-removed mapping, and the stale-code server corrections. Scope is `server.py`, `online_backend.py` and the affected tests. No migration, deployment or production action.
- **Implemented — `online_backend.py`:** `register_device` raises a coded `device_registered_to_other_account` (409) through a new local `CodedHTTPException` and `coded_http_exception_handler`, which returns `{"detail", "code"}` plus `X-JCloud-Error`. The HTTP status, detail text and transaction rollback are unchanged; the handler applies only to the new exception class.
- **Implemented — `server.py`:**
  - `_record_registration_failure` classifies every registration 409 as `device_conflict`; it never produces `removed`. `_registration_code` reads the backend's `code` or `X-JCloud-Error`.
  - `register_with_online_backend` no longer sets reactivation-required from a 409.
  - `raise_registration_error` emits 409 `device_registered_to_other_account` with the backend's detail and no removal or reactivation text. The `removed` branch is gone.
  - `_pairing_session_transaction` always ends the claim on failure; the reactivation retry-release path is removed, so no failure response leaves a same-code retry possible (Decision 29).
  - `pair_device` no longer reactivates from a registration refusal (E-5 Option A). `reactivate_removed_laptop` is now unreferenced; its removal or reuse belongs to a later cleanup, not this package. The explicit `/api/v1/system/reactivate` endpoint is unchanged.
  - `check_pairing_session_attempt` emits 400 `pairing_code_invalid` instead of a bare 400. `pairing_in_progress`, `pairing_session_ended`, `pairing_locked` and `pairing_code_changed` were already coded and are unchanged.

| Initial-pairing surface | HTTP | Stable code | Meaning |
|---|---:|---|---|
| Same-session competitor | 409 | `pairing_in_progress` | Busy; wait, do not retry automatically |
| Wrong check code | 400 | `pairing_code_invalid` | Ordinary wrong code |
| Session ended or expired | 400 | `pairing_session_ended` | Start a new pairing on the phone |
| Too many wrong codes from this phone | 429 | `pairing_locked` | Wait for the lockout |
| Laptop made a new code | 429 | `pairing_code_changed` | Read the new code on the laptop |
| Laptop active on another account | 409 | `device_registered_to_other_account` | Conflict, never removal |
| Recovery-refusal family | as before | `recovery_*` | Unchanged Decision 25 / Step 3 meanings |
| Online backend unreachable | 503 | `online_unreachable` | Unchanged |

- **Tests executed 2026-11-25:** `python -m unittest test_pairing_identity -v` → 23 passed; `python -m unittest test_device_account_lifecycle -v` → 6 passed; `python -m unittest test_pairing_recovery test_pairing_recovery_client test_recovery_state_machine test_refresh_locking_contract` → 44 passed. These are local source-level tests, not staging or device verification.
- **Not verified:** No PostgreSQL staging, deployment, physical device, live backend or Flutter change. An older client still collapses any 409 to reactivation until Package B ships; Package A does not change the client.
- **Rollback:** Revert only these localized response/classification hunks and tests; no schema or data to reverse.
- **Gate remaining after authorization:** Package B is not authorized by this entry. Packages C, D and E remain unauthorized. No claim is made that cross-device overlap is solved, that deployment is ready, or that the installed client behaves differently.

### Package B — Flutter 409 intake, busy presentation and stale-code cleanup

1. **Objective:** Ensure the phone displays a truthful initial-pairing busy state and never invents removal, readiness, success, rollback or a safe fresh attempt.
2. **Selected design:** Decision 31 Option A; code-first classification; no automatic retry after any HTTP response (Decision 29).
3. **Relevant decisions:** Decisions 1, 7, 29, 30 and 31; Decision 25's Resume behavior is separate.
4. **Likely source files/functions:** `my_cloud_app/lib/services/api_service.dart` `finishSecurePairing`, `startSecurePairing`, `_pairErrorCode`, `_pairErrorMessage`, `lastPairNeedsReactivation`, `lastPairNeedsRestart`; `my_cloud_app/lib/screens/pairing_screen.dart` `_pairLaptop`, `_refreshRecoveryState`, `_confirmReactivation`, `_startAgain`.
5. **Database/migration effects:** None.
6. **Backend changes:** None; consume Package A codes. Do not depend on a new endpoint or schema.
7. **Laptop changes:** None.
8. **Flutter/Android changes:** Add a dedicated initial busy state/result, remove the generic 409-to-reactivation assignment, narrow restart to known codes, hide/clear the old code action after busy, and retain the existing explicit Resume path without automatic work.
9. **Authentication/authorization impact:** None; do not change account identity, token storage or recovery secret handling.
10. **Concurrency/transaction impact:** No local concurrency guarantee is added; Package C is separate. The phone must not issue two pairing requests in response to one action.
11. **Failure handling:** Unknown response code = honest generic stop; timeout/unreachable = no success and no reactivation; a lost response does not trigger a retry; a pending recovery is discovered only by the existing read-only check and requires explicit Resume.
12. **Compatibility:** A new client talking to an older laptop without codes must use the generic honest fallback rather than guessing removal. An older client talking to a new laptop may still misdisplay a busy 409; that limitation must be documented in the rollout note.
13. **Tests required (executed 2026-11-25):** Widget/unit tests using the existing scripted clients in `secure_pairing_laptop_identity_test.dart`, `pairing_restart_test.dart` or a new focused test: busy code produces no Reactivate and no removed text; no automatic second request; unknown 409 produces no false claim; recovery/Resume and `pairing_session_ended` remain distinct; stale code is no longer offered.
14. **Acceptance criteria:** All Decision 31 acceptance criteria are covered by executed tests under separate authorization; a visual/manual review confirms the exact message and available actions; no code path claims rollback or success.
15. **Rollback strategy:** Revert only the Flutter response-classification/UI hunks and tests; no stored data or schema change to reverse; keep the old build's behavior documented as affected.
16. **Dependencies:** Package A contract reviewed; Decision 29 remains in force; no dependency on E-1, E-2, E-3 or E-4 for the busy-state correction. E-2 still governs any Reactivate display beyond explicit evidence.
17. **Approval:** Authorized 2026-11-25 (block below). Implemented and locally tested; device-test and deployment are not verified.

**2026-11-25 — Owner authorization recorded and Package B implemented: Flutter 409 intake.**

- **Authorized:** The owner directed Package B implementation in this session: the phone must show a truthful busy state for `pairing_in_progress` and must not treat any 409 as a removed laptop. Scope is the separate Flutter/Android repository (`my_cloud_app`) — `lib/services/api_service.dart`, `lib/screens/pairing_screen.dart` and their tests. No laptop, backend, migration, deployment or production action.
- **Implemented — `api_service.dart`:**
  - `lastPairInProgress` replaces `lastPairNeedsReactivation`; it is set only for the explicit `pairing_in_progress` code. `lastPairNeedsReactivation` is deleted outright, so no pairing response can reach the reactivation prompt again.
  - `finishSecurePairing` classifies by code before any status fallback (Decision 31): `pairing_in_progress` → honest busy; `pairing_session_ended`, `pairing_locked`, `pairing_code_changed`, `pairing_code_invalid`, `app_update_required`, `device_registered_to_other_account`, and a bare 400 → restart; an unknown or uncoded 409 → honest generic stop with no state claim. Recovery-prefixed refusals keep their separate handling and never reach the busy path.
  - `startSecurePairing` also maps a busy `/pair/start` rejection to `lastPairInProgress`.
  - Exactly one request is issued per user action; no code path retries after any response (Decision 29).
- **Implemented — `pairing_screen.dart`:** A dedicated busy branch hides the code field and the "Start again" action, shows "Another pairing step is still running. Wait a moment, then open this screen again." with no removed-laptop text and no Reactivate, and leaves only the "Not now" exit. Restart-capable codes clear the stale code; the explicit recovery Resume path is unchanged.
- **Tests executed 2026-11-25:** `flutter test test/package_b_pairing_outcomes_test.dart` → 6 passed (busy stops with one request and no reactivation; active-foreign-account conflict is named and never removal; an uncoded 409 makes no removal, reactivation or restart claim; session-ended and invalid-code codes keep distinct meanings; a recovery-prefixed refusal stays distinct from busy; the widget test proves the busy screen hides the code and offers only a safe exit). `flutter test test/local_renewal_test.dart` → 45 passed; `flutter test test/pairing_restart_test.dart test/secure_pairing_laptop_identity_test.dart test/pairing_recovery_test.dart` → 26 passed; `dart analyze` on the two changed files and the two test files → no issues. These are local widget/unit tests, not physical-device verification.
- **Not verified:** No physical Android or laptop device, no live laptop or backend, no visual/manual review of the exact busy message, no deployment. An older client still collapses any 409 to reactivation until this build ships (E-3 compatibility window); the laptop side still needs Package C's interlock before a second device can receive the busy code from `/pair` itself.
- **Rollback:** Revert only the Flutter response-classification/UI hunks and tests; no stored data or schema change to reverse.
- **Gate remaining after authorization:** Packages C, D and E remain unauthorized. **2026-12-01:** Package A's contract is now running on this one laptop with the installed build (§G) — that is a single-machine deployment, not a release, and it authorizes no other package's deployment and no production action. No claim is made that cross-device overlap is solved, that deployment is ready, or that the installed client behaves differently.

### Package C — Laptop-wide single pairing transaction (Decision 32 Option B; implemented locally 2026-11-27, deployed to this laptop 2026-12-01)

1. **Objective:** Prevent a second session/device from starting state-changing pairing work while another pairing transaction is executing.
2. **Selected design:** Decision 32 Option B, only if the owner ratifies it. No implementation may begin from this document alone.
3. **Relevant decisions:** Decisions 1, 2, 3, 12, 29 and 31; Decision 25's Resume controls remain unchanged.
4. **Likely source files/functions:** `server.py` `pair_start`, `_pairing_session_transaction`, `pair_device`, `pair_resume`, and the process-wide initialization/cleanup around those routes. Exact concurrency primitive is an implementation choice for the approved package.
5. **Database/migration effects:** None; this is a laptop-process interlock. The existing account-side one-pending-attempt guard stays.
6. **Backend changes:** None required for the interlock itself; the online recovery guard remains authoritative for account-side attempts.
7. **Laptop changes:** Acquire a non-blocking process-local transaction lock for the entire state-changing operation; reject competing `/pair/start`, `/pair` and `/pair/resume` with the explicit busy outcome; release in a `finally` path; do not queue requests.
8. **Flutter/Android changes:** None beyond consuming the same `pairing_in_progress` presentation from Package B.
9. **Authentication/authorization impact:** None; the interlock is not an authorization substitute and must not let a second caller inherit an account or phone identity.
10. **Concurrency/transaction impact:** This is the central change. It eliminates the source-level overlap between session replacement and an executing transaction for a single-process deployment. It does not provide distributed locking.
11. **Failure handling:** A process crash releases the lock; a pending account attempt remains recoverable only through the approved Resume path. A database stall must time out rather than become success. No automatic replay or cancellation claim.
12. **Compatibility:** A second phone receives a new busy outcome; older clients may not understand it and must be covered by rollout notes. The existing test asserting independent session claims must be changed only with ratification.
13. **Tests required (not run):** Controlled concurrency tests in `test_pairing_identity.py` and a new focused test: one `/pair` executes, competing `/pair` and `/pair/start` get the explicit busy result with no side effects, `/pair/resume` is excluded while the lock is held, and release allows a later explicit flow. Add a documented single-process deployment check.
14. **Acceptance criteria:** No state-changing pairing operation overlaps another in the tested deployment; the lock release is observed on success, controlled failure and exception; account recovery authority and no-auto-retry rules remain intact; owner has ratified the behavior change.
15. **Rollback strategy:** Revert the interlock and restore the prior session-only behavior and test expectation. Do not delete account recovery data as a rollback measure.
16. **Dependencies:** E-1 ratification (met 2026-11-25); Package A/B contract; single-process deployment assumption documented. Package C remains unapproved until separate implementation approval.
17. **Approval:** Ratified 2026-11-25 as E-1 Option B; implementation approval given by the owner 2026-11-27, with `/pair/reveal` included in the lock and the existing busy sentence kept verbatim.

**2026-11-27 — Package C implemented and locally tested; not deployed.**

- **Implemented — `server.py`:** `_pairing_transaction_lock`, `_busy_pairing_error()`, `_pairing_transaction()` (non-blocking acquire; busy `CodedHTTPException` on contention; release in `finally`) and `_serialized_pairing`. `/pair/start`, `/pair` and `/pair/resume` take the lock; `/pair/reveal` takes it for the code-setting critical section. The per-session claim in `check_pairing_session_attempt` stays underneath the lock and is unchanged.
- **Scope B as implemented:** a live unexpired session whose `source` differs from the caller is refused with the busy outcome and the live session's id/code survive; the same source may still replace its own session, so the screen that owns a session never has to wait for the 5-minute TTL to retry. A transaction in flight refuses every competing route regardless of source.
- **Busy outcome:** HTTP 409, `code="pairing_in_progress"`, `X-JCloud-Error: pairing_in_progress`, detail "This pairing request is already being completed. Please wait." — the existing sentence, so no new compatibility surface.
- **Single-process deployment check (§5):** `server.py` constructs two `uvicorn.Server` instances inside one process (HTTP :8000 and the LAN HTTPS listener), both with `reload=False` and no `workers` argument, and `_acquire_single_instance_lock()` refuses a second server copy in the same Windows session; `run_server_background.ps1` starts exactly one `python -u server.py`. The process-local lock therefore covers both listeners.
- **Tests executed:** `test_pairing_identity` 28 passed (new: `test_19b` second-phone start refused, `test_19c` same-source restart allowed, `test_24` start/resume/reveal refused while `/pair` holds the lock with no side effects, `test_25` release after success/failure/exception, `test_26` non-blocking refusal); `test_pairing_recovery` 10 passed; `test_pairing_recovery_client` 10 passed; `test_local_renewal` 14 passed; `test_require_auth_failures` 9 passed. `python -m py_compile server.py` clean.
- **Not verified (2026-11-27):** no live pairing against a real phone and no claim that cross-device overlap is solved in any shipped build. The phone needs no change: Package B already renders this busy outcome. **2026-12-01:** the deployment half is executed — the build carrying this interlock is installed and running on this laptop — but no pairing and no second-device overlap test has been run on the deployed build, so the interlock is deployed, not device-verified.
- **Rollback:** revert the `server.py` lock/helper hunks and restore `pair_start`'s unconditional replacement; no data or schema change to reverse.

### Package D — Executable Recovery Step 5 verification

1. **Objective:** Convert the locally complete Recovery Step 5 implementation into independently evidenced behavior without changing its design.
2. **Selected design:** The approved Recovery Steps 1–4 and Step 5 checkpoints, with account authority, exact-row compensation and LAN-only pinned Resume preserved.
3. **Relevant decisions:** Decisions 3–28, especially 20–28; Decisions 29–31 do not alter recovery authority.
4. **Likely source files/functions:** `online_backend.py` recovery endpoints and locking helpers; `server.py` `PairingRecovery`, `/pair/resume`, display/cancel paths; `migrations/versions/0014_recovery_attempts.py`; Flutter `pairing_recovery.dart`, `api_service.dart`, `pairing_screen.dart`; existing test files listed in §12.4.
5. **Database/migration effects:** Execute migration 0014 upgrade/downgrade only in the approved disposable/staging database procedure. No production migration is authorized.
6. **Backend changes:** None by design; record defects found during verification and stop rather than silently patching them in this design task.
7. **Laptop changes:** None by design; verify real LAN/TLS, discovery, cancellation and display behavior.
8. **Flutter/Android changes:** None by design; verify native enumeration, secure storage, pinned TLS and real device behavior.
9. **Authentication/authorization impact:** Verify account ownership, phone secret, device binding, cancellation authority and no cross-account reuse; do not redesign them.
10. **Concurrency/transaction impact:** Verify PostgreSQL lock order, lock-timeout, rollback, RLS and the one-pending-attempt constraint under contention.
11. **Failure handling:** Verify lost responses, ambiguous outcomes, restart recovery, offline cancellation and unknown steps remain honest and non-repeating.
12. **Compatibility:** Verify current phone/laptop pairing and existing supported flows separately from recovery; record any unsupported client explicitly.
13. **Tests required (not run):** PostgreSQL staging migration/upgrade/downgrade; real lock-contention and deadlock/lock-timeout checks; RLS/transaction checks; physical Android/laptop pairing, network enumeration, secure storage, pinned TLS discovery, LAN Resume and ticket delivery; interrupted-pairing recovery. Local unit tests alone are insufficient.
14. **Acceptance criteria:** Every executable check has captured evidence; unavailable checks are reported as unavailable, never passes; migration object identity and downgrade guards behave as specified; no production claim is inferred from local checkpoints.
15. **Rollback strategy:** Use the disposable database downgrade and application rollback defined by the approved plan; do not modify unrelated user/device/account data. Production rollback remains a separate authorized operation.
16. **Dependencies:** Approved local checkpoints; separate staging/device authorization; migration execution authorization; no dependency on Decision 32's ratification.
17. **Approval:** Separate verification authorization required. No deployment or production migration is authorized.

#### Package D — required staging and device access (worked out 2026-11-25)

This is the access Package D needs before any check in item 13 can be executed. **None of it is granted by this document.**

**2026-11-27 — Staging access granted; steps A–C executed; the migration gate is reached and blocked.** The PostgreSQL 17 installation at `C:\Program Files\PostgreSQL\17` remains unusable (`share/` absent, so `initdb` fails with `postgres.bki does not exist`), but a portable PostgreSQL **17.11-4** archive is now extracted under the disposable `staging/` directory and a loopback cluster is initialized and running on `127.0.0.1:5544`. `venv-backend` now carries psycopg, psycopg-pool and alembic (the desktop `venv` still has none, by design), the base J-Cloud tables were replayed from `online_backend.init_db()` (14 `public` tables plus `alembic_version`, all owned by `jcloud_owner`), and `alembic upgrade head` was executed. It attempted only `0003 -> 0004` and exited 1 with `Stopped: expected scheduler/crypto/Vault dependencies missing`: `0004` needs pg_net's `net.http_post`, a Supabase-style `extensions` schema and `vault.decrypted_secrets`, none of which plain PostgreSQL 17 provides, so the chain cannot reach `0014` on this cluster and the version stays at `0003`. The phone app still hardcodes the production online host. The execution record, evidence files and the three owner choices for the gate (stop, a disposable Supabase-shaped database, or local reproduction of Supabase objects) are in `PACKAGE_D_STAGING_PLAN.md` §11. Steps D–F have not started: a failure in C stops the plan.

**PostgreSQL staging**

- **Server:** A PostgreSQL server whose major version matches production. The reviewed records establish PostgreSQL 17 only (client `psql` 17.11). The install on this machine is **client-only**: no data directory, `pg_isready` reports no response on `127.0.0.1:5432`, `share/postgres.bki` is absent so `initdb` cannot create a cluster, and Docker is not installed. **Corrected 2026-11-27:** a disposable local server *was* created from that situation — a portable 17.11-4 archive under `staging/pgsql`, initialized and running on loopback `127.0.0.1:5544`. It is the staging server now used for the migration gate; it cannot run `0004` onward, which needs the Supabase-only objects listed under migration execution below.
- **Starting state:** A database with migrations through 0013 applied, so `public.users` exists. Migration 0014 raises and refuses to run when `public.users` is missing or `jcloud_recovery` already exists, so a partially migrated database is not a valid starting point. **2026-11-27:** the disposable cluster reaches exactly this starting state — `public.users` exists with 14 `public` tables — because the application bootstrap creates the base tables and Alembic starts only at `0001`; `jcloud_recovery` does not exist there, so 0014's guard would pass on that cluster.
- **Roles:** An owner role that can create the `jcloud_recovery` schema, tables, indexes and constraints. Migration 0014's `_secure` helper revokes privileges from `PUBLIC`, `anon` and `authenticated`, so those two role names must exist or the migration fails. At least one non-superuser application role is needed for meaningful RLS checks: the owner role bypasses RLS unless `FORCE ROW LEVEL SECURITY` is set, and 0014 does not set it, so the RLS evidence must name the role it used.
- **Privileges:** `CREATE`/`DROP` schema and tables, `ALTER TABLE`, index/constraint changes, and two independent sessions for lock contention. Each session must be allowed to set `lock_timeout` and `statement_timeout`.
- **Migration execution:** `alembic upgrade` to 0014 and `downgrade` back to 0013, with a snapshot or recreate step between runs. The downgrade has object-identity guards and must be allowed to stop instead of dropping an unexpected object, so the database must be disposable. **Executed 2026-11-27 on the disposable loopback cluster:** the upgrade stopped at `0004` (`Stopped: expected scheduler/crypto/Vault dependencies missing` — pg_net's `net.http_post`, a Supabase-style `extensions` schema, `vault.decrypted_secrets`), so `0005`–`0014` have never been executed anywhere, and the downgrade has never been exercised either. **Corrected exit-status record:** an earlier line in the staging evidence read `exit=0`; that was the exit status of a `tail` in the pipeline, not of Alembic, whose real exit code was 1.
- **Data:** No production data, real accounts or real device rows. Seed only test users, devices and refresh tokens.
- **Configuration:** The connection string is supplied through the existing `DATABASE_URL` variable. No staging credential is committed, logged or copied into a test file.
- **Evidence to capture:** Server version; the role used and its `row_security` setting; `alembic current` before and after; the `jcloud_recovery` object list and the constraint/index definitions; the RLS state of all four tables; the full upgrade and downgrade output; and the contention timing results.

**Physical devices**

- **Phone:** One Android device supported by the project's `flutter.minSdkVersion` (inherited from the pinned Flutter SDK), with a lock screen and Android Keystore available for `flutter_secure_storage ^10.3.1`. A debug or profile build installed from source is sufficient; no store build is required.
- **Laptop:** One Windows machine running the server build from this repository with its LAN TLS certificate and persisted device identity, on the same subnet as the phone.
- **Network:** A LAN where the phone can open a direct TCP connection to the laptop's LAN IP and port. Client/AP isolation must be off, because the laptop refuses Resume from remote or relay sources. No VPN or guest network.
- **Accounts and identities:** At least two test accounts. One owns the laptop for the happy path; the second is needed for cross-account refusal and active-foreign-device conflict checks. A second device identity (another laptop or phone identity) is needed for wrong-device Resume, the one-pending-attempt rule and the Basic device limit.
- **Phone controls:** Install/uninstall, clear app data, revoke and regrant permissions, toggle Wi-Fi, and force-stop during pairing so an interrupted attempt can be shown to survive a restart.
- **Expiry control:** Either a staging clock offset or an approved way to shorten the roughly one-day attempt lifetime. Waiting a real day is not a practical check. Any clock manipulation must be recorded, because the account is authoritative for the attempt's age.
- **Certificate work:** The ability to install and inspect the laptop's LAN certificate through the app's existing pinning flow. TLS verification is never disabled to make a check pass.
- **Evidence to capture:** Device models and Android versions, the app build id, the network topology, exact steps, screenshots or recordings of each state, redacted logs, and the account-side rows observed after each scenario.

**Not required and not authorized**

- Production database, production migration, production accounts or production traffic.
- A relay or tunnel Resume path; Resume is LAN-only by design.
- A store release or signing change.
- Any Package B Flutter behavior change. Package D verifies the current client; a defect found during verification is recorded and work stops rather than being patched inside the verification package.

**Authorization state:** None of this access is granted here. Package D still requires separate verification authorization, and the staging and device credentials must be supplied by the owner, never invented or committed. **2026-11-27 update:** staging access for setup steps A–C was granted and those steps were executed; the migration gate is now reached and blocked, so the remaining access (a decision on the gate, the laptop/phone work and deployment-side items) is still outstanding and no deployed claim exists.

### Package E — Recovery Step 6 credential synchronization (implemented and locally verified 2026-11-29; deployed to this laptop with the same build 2026-12-01)

1. **Objective:** Define, and only later implement, the remaining credential-synchronization behavior needed for pairing and refresh consistency under the approved recovery design, without reopening Decisions 20–28.
2. **Selected design:** E-4 Option B, authorized 2026-11-25. Keep the fail-closed refresh reuse detection and family revocation; add no replay or recovery cache; accept that a lost refresh response may require a fresh pairing or local renewal. Step 6 therefore verifies and documents consistency instead of adding credential retention.
3. **Relevant decisions:** Decisions 10–13 and 20–28 (recovery authority, attempt scope, idempotency, cleanup); E-4 Option B. Decisions 29–32 are separate and unchanged.
4. **Likely source files/functions:** `server.py` `refresh_online_access_token` and its serialization helpers, `save_online_refresh_token`, `load_online_refresh_token`, and the `PairingRecovery` step 5/6 paths; `online_backend.py` `/auth/refresh` rotation inside the device and token locks; `test_refresh_locking_contract.py`.
5. **Database/migration effects:** None planned. No new table, column or migration. The existing `refresh_tokens` hashes remain the only stored form. Any migration requires separate approval.
6. **Backend changes:** None by design under Option B. Verify that `/auth/refresh` still revokes the used row and issues its replacement in one locked transaction, and that reuse revokes the family. Defects are recorded, not patched, in this design task.
7. **Laptop changes:** None by design. Verify the serialized refresh and the checked save/readback on the recovery-aware path, and state the accepted lost-response limit. The legacy no-recovery unchecked `save_online_refresh_token` return remains E-3's boundary.
8. **Flutter/Android changes:** None. The phone does not participate in laptop refresh rotation.
9. **Authentication/authorization impact:** Verify device binding, family scoping and reuse detection are unchanged. No new token, endpoint or client secret.
10. **Concurrency/transaction impact:** Verify the user-first/device/token lock order and that a retry of a spent token cannot be mistaken for benign replay. Option B adds no new lock or cache.
11. **Failure handling:** A lost refresh response ends in the accepted E-4 outcome: the family may be revoked and the laptop re-pairs or renews locally. No silent retry, no exactly-once claim and no automatic replay.
12. **Compatibility:** No client contract change. The accepted availability limitation must appear in rollout notes wherever recovery is described.
13. **Tests required (not run):** Execute and extend `test_refresh_locking_contract.py` for serialized refresh, one-commit rotation, reuse-triggered family revocation and lost-response behavior. PostgreSQL staging belongs to Package D, not this package.
14. **Acceptance criteria:** Every refresh-consistency claim is tied to executed local tests and, where required, staging evidence; the E-4 limitation is stated wherever recovery is described; no replay cache, credential retention or exactly-once claim exists.
15. **Rollback strategy:** Documentation and tests only; no data migration. If a later implementation is approved, revert its localized hunks and keep family revocation.
16. **Dependencies:** E-4 Option B (authorized 2026-11-25). No dependency on Decision 32. Package D's staging evidence is required before any deployed claim, not before local work.
17. **Approval:** Authorized by the owner on 2026-11-29 together with the five remaining items; implemented and locally verified the same day. The package kept its stated boundary: no source behavior changed, no replay cache or credential retention was added, and no deployed or PostgreSQL claim is made. Scope note: the E-4 limitation is now stated in `PAIRING_COMPATIBILITY_ROLLOUT.md` §5 (with the verification status in §6) and `RECOVERY_IMPLEMENTATION_PLAN.md` §17.9.

## 12.4 Cannot be verified without deployment

**Recovery Step 5 is locally complete at Checkpoints 1–5, but the work is not fully verified in the target operational environment.**

The following remain outstanding unless fresh authoritative evidence establishes otherwise:

- PostgreSQL staging verification.
- Migration 0014 upgrade/downgrade execution in the required disposable or staging database.
- Real database lock contention and deadlock behaviour.
- RLS and transaction behaviour in PostgreSQL.
- Physical Android/laptop testing.
- Native network-interface enumeration on actual devices.
- Secure storage behaviour.
- Pinned TLS discovery.
- Real LAN Resume and ticket delivery.
- Real interrupted-pairing recovery.

**2026-11-30 — fresh executed evidence recorded for the five database rows.** PostgreSQL staging, migration `0014` upgrade/downgrade, real database lock contention and deadlock behaviour, and RLS and transaction behaviour now carry dated re-execution evidence on the disposable throwaway Supabase project and the disposable loopback cluster (change-history entry of the same date; artifacts under `staging/evidence/`). These rows stay listed because they are still not verified in the target operational environment: the round-trip and the 17/17 contention run ran against a disposable Supabase-shaped project whose own production application on 2026-11-29 is recorded in `MIGRATIONS.txt`, the loopback cluster cannot reach `0014` at all, and the contention run used a loopback-bound backend against that disposable project, not a deployed one. Every physical-device row was unchanged and still outstanding — the device work was blocked on the suspended install. **2026-12-01:** the laptop half of those rows is partly executed — the build carrying Packages A, C and E is installed on this machine, starts, listens on `0.0.0.0:8000` and `0.0.0.0:8443`, and registers with the online backend — but no pairing, Resume, discovery or ticket delivery was exercised on it, and every Android row remains outstanding.

No tests were run during the design-only task that produced this register. The Package A unit tests recorded in §12.3 do not change any item here: they are local source-level tests, not PostgreSQL, device, deployment or production evidence. None of these items is verified, and no deployment readiness is claimed merely because local Checkpoints 1–5 passed.

## 12.5 Out of scope

- **Recovery Step 6 credential synchronization:** the lost-refresh-response policy is decided (E-4 Option B, authorized 2026-11-25) and Package E now records the scope; no implementation is authorized.
- **Later master security stages:** Stages 3–6 remain not started.
- **R6 gate execution:** R6 Plan v2.7 (W-1) remains a planning baseline; R6-P0, G0–G9 and all blockers/dependencies remain unchanged.
- **PX-08 Decisions 1–20 mapping and independent verification:** untouched and still outstanding.
- **Production deployment and migration:** prohibited. **2026-12-01 exception, this laptop only:** the owner directed the laptop build be installed and deployed, and the single-machine install on `DESKTOP-D20BPCT` was executed 2026-12-01. Production deployment, and every release, push, tag, store upload and rollout step, remain prohibited.
- **Physical-device and PostgreSQL staging verification:** the migration gate, RLS, pairing, device, lock-contention and TTL checks are executed and passing on the disposable project; the §4 F phone group (pinned LAN Resume, interrupted-attempt survival, expiry) executed 2026-11-30 and the laptop now runs the Package A/C/E build (2026-12-01); what remains is running pairing, Resume and discovery on the deployed laptop against the phone; the phone-app fixes (the 120 s Resume timeout, the expiry prompt, the scrollable pairing layout and the phone identity) are implemented and present in the installed build as of 2026-12-01 (later), but have not been observed on-device.
- **Owner-ratification matters:** Resolved on 2026-11-25. Decision 32 (E-1) and escalations E-2, E-3, E-4 and E-5 now have owner authorizations recorded in §12.2. Ratification closes the decision questions only; it authorizes no package implementation — except that Package A was separately authorized, implemented and locally tested on 2026-11-25, and Item zero and Item zero.1 now carry commit authorizations. Package B is authorized, implemented and locally tested on 2026-11-25. **Superseded 2026-11-30 for implementation and verification only:** the owner granted every outstanding implementation and verification block on both active branches, which lifts this line's "Packages C–E remain unauthorized" status for implementation and verification across the affected packages while leaving every package's deployment unauthorized — Package B's separate 2026-11-30 deployment approval remains the only one and remains unexecuted. E-3's two rollout parameters are recorded in §12.2 as determination rules rather than numbers: the minimum client version cannot be named until a build ships `client_version`, and the window duration is set by the owner when the first recovery-capable release reaches an accepted install share.
- **Revoked-device lifecycle policy:** escalated under E-2; no redesign of Stage 1 or Stage 3 is performed here.

## 12.6 Stage 2 issue disposition register

This register distinguishes current source evidence from executable verification. "Implemented" means the source contains the behavior; it does not mean PostgreSQL, devices, staging or production were exercised.

| Stage 2 issue | Current disposition | Evidence and limitation |
|---|---|---|
| Pairing versus online token-refresh synchronization | Source-level controls present; staging unverified | Laptop refresh serialization `server.py:6105-6198`; backend device/token locks `online_backend.py:1468-1550`, `3828-3898`. |
| Shared access/refresh credential races | Source-level locking present; not PostgreSQL-verified | User-first and device locks in `online_backend.py:1468-1519`; refresh/device-session routes `3828-3898`, `4618-4675`. |
| Request-local account/token binding | Source uses the phone's request token for the active pairing; concurrency verification outstanding | `server.py:7369-7396` selects and stores the accepted request token; no claim of complete concurrency proof. |
| Credential/token persistence failure | Recovery path verifies save/readback; legacy no-recovery path remains unchecked; E-3 authorized 2026-11-25, legacy path unchanged until a package is approved | `server.py:7650-7676`; helper return contract `server.py:3079-3087`. |
| Backend device-session transaction atomicity | Implemented in one transaction; not staging-verified | `online_backend.py:4618-4675`; local contract tests exist but were not run here. |
| Refresh rotation transaction atomicity/concurrency | Implemented with locked re-read and one commit; contention executed on the disposable project 2026-11-28 and re-executed 2026-11-30, not PostgreSQL-verified in the target operational environment | `online_backend.py:3828-3898`; `staging/evidence/pkgd_lock_contention.{json,txt}` (17/17 both dates). |
| Lost-success-response idempotency | Recovery operations have intent/completion and exact-step evidence; normal refresh lost response remains an accepted gap under E-4 | `server.py:1460-1538`; `online_backend.py:8272-8805`; no blanket exactly-once claim. |
| Partial-failure reconciliation | Recovery-aware implementation present; no deployment evidence | Step catalogue `jcloud_pairing_recovery.py:26-41`; exact-id handling in `server.py:7500-7752`; recovery endpoints `online_backend.py:8272-8805`. |
| Recovery-state integrity, authorization and progress validation | Implemented in source; RLS/PostgreSQL unverified | Migration `0014_recovery_attempts.py:20-92`; recovery secret/authority endpoints `online_backend.py:7985-8805`. |
| Recovery cleanup | Implemented erasure paths; executable database verification outstanding | `online_backend.py:7889-7901`; ticket/attempt cascade schema `0014_recovery_attempts.py:43-78`. |
| Remaining retry-policy and phone error/recovery UX | Closed at design level (Topics 1, 2, 4, 5); server contract implemented (Package A, 2026-11-25); the Flutter half is implemented (Package B, 2026-11-25); the phone presentation is device-verified on real hardware (2026-11-27, `device_verify_run16.log`); Package C is deployed on this laptop (2026-12-01) and cross-device verification against that deployed build has not been run | Decisions 29–31; Package A and Package B blocks in §12.3; the old installed build still misdisplays a busy 409. |
| Cross-device/global pairing overlap | Decision 32 ratified as Option B on 2026-11-25; implemented 2026-11-27 and deployed to this laptop 2026-12-01; a second-device overlap test on the deployed build has not been run | `server.py:7226-7272`; `test_pairing_identity.py:735-749`; Decision 32/E-1. |
| Laptop cancellation when no usable online credential | Existing source behavior matches Decision 26/27: reports pending, never success | `server.py:4104-4145`. |
| Phone-side pending certificate pin | Implemented in source; real secure-storage/device evidence absent | `my_cloud_app/lib/services/pairing_recovery.dart:24-220`; `my_cloud_app/lib/services/api_service.dart:4698-4718`. |
| Local discovery limits | Implemented bounded discovery; actual OEM/device behavior absent | `my_cloud_app/lib/services/pairing_recovery.dart:180-300`; `/31` and `/32` behavior documented in the plan. |
| Deadlock and lock-timeout behaviour | Executed on staging 2026-11-28: bounded timeout, rollback, account-first lock order, one-pending-attempt under contention and 40P01 detection all measured | `staging/evidence/pkgd_lock_contention.json`; `online_backend.py` `_recovery_apply_lock_timeout` / `_recovery_raise_contention`; commit `c7e5a10`. |
| Cross-account/removed-device 409 semantics | E-2 and E-5 authorized as Option A on 2026-11-25; the server contradiction is corrected (Package A, 2026-11-25); the Flutter presentation is corrected (Package B, 2026-11-25); the phone presentation is device-verified on real hardware (2026-11-27, `device_verify_run16.log`); Package C is deployed on this laptop (2026-12-01) and cross-device verification against that deployed build has not been run | `server.py` `_record_registration_failure` / `raise_registration_error`; `online_backend.py` `register_device`; `my_cloud_app/lib/services/api_service.dart` `finishSecurePairing`; the old installed build retains the false mapping. |

**No item in this register is converted into a security pass.** Source implementation, local test reports, plans and design selections are separate evidence classes.

## 12.7 Stage 3 issue disposition register

Recorded 2026-12-01 from the Stage 3 investigation. As with §12.6, "present in source" is not "exercised": no PostgreSQL instance, staging database, real account or deployed build was involved in this investigation. **Updated 2026-12-01 after the E-6 remediation was written in source: implemented in source is still not applied, and nothing below is closed or verified against a database.**

| Stage 3 issue | Current disposition | Evidence and limitation |
|---|---|---|
| Are Basic limits enforced correctly? | Partially — the count is correct, consistently locked and consistently applied; as of 2026-12-01 the count is scoped to laptops in source but unapplied and unverified | `register_device` count `online_backend.py:4456-4575` (def 4456, count SQL 4526-4536, 403 at 4545-4547) under `_lock_registration_user` (def 1532); `reactivate_device` cap `online_backend.py:4800-4914` (count at 4888-4912, 403 at 4909-4914); no PostgreSQL verification. Line numbers have since drifted from the remediation; re-read before citing |
| Are device types counted as intended? | **Yes in source, no in the database** — `0016` adds the type and both Basic counts filter on `device_type = 'laptop'`, but the migration is not applied | Migration `0016_device_type.py` written 2026-12-01 (guarded, CHECK-constrained, `phone-%` backfill); `register_device` and `reactivate_device` count SQL now carries the filter; the verdict above the remediation line was "there is no device type anywhere in the schema" |
| Do phones and laptops share the same limit? | **Yes.** The phone holds a `devices` row | `relay_service.dart:_ensurePhoneDeviceId()` (def line 548, body 548-592 — verified 2026-12-01) POSTs `/api/v1/devices/register` with `phone-<base36><seed>`, `device_name: 'My Cloud phone'` (lines 571-578) |
| Is the phone-path reachable for a paid Basic account? | Latent, not live, on paid Basic | `_relay_user_is_premium` (def `online_backend.py:6677`) gates relay setup; relay setup refused 403 at `online_backend.py:6826-6832` and `7358-7364`; the third `_relay_user_is_premium` call at 7547 refuses a paired session with 401 `"Relay is not entitled."`. The gate is not the fix: see the row that survives downgrade |
| Phone row survival into Basic | **Confirmed open defect (F1)** — remediated in source by 0016's phone typing plus the scoped count; not applied, so it is not fixed | `_apply_paystack_entitlement()` (def `online_backend.py:5147`, body 5163-5334) writes subscription columns only and never touches `devices`; the lazy downgrade writer `_apply_premium_expiry()` (def 2035) also writes `subscriptions` only. Survival on downgrade is pinned by `test_premium_lapse_write_never_touches_devices` but not observed against a real account. Line numbers have since drifted; re-read before citing |
| Laptop refused on registration/reactivation by a phone row (F1-B) | **Confirmed open defect** — the count that caused the refusal is now laptop-scoped in source; unapplied, so not fixed, and the message and the offered remedy both still misdirect | 403 → `_record_registration_failure` kind `limit` (def `server.py:5828`) → `raise_registration_error` (def 5970, message at 5983) "Remove your old laptop from your account, then pair again"; reactivation refusal at `online_backend.py:4909-4914` surfaced at `server.py:12044-12052`; source-level only |
| User-visible device list labelled as laptops but contains the phone (F3) | **Confirmed open defect**, live on Premium/trial rather than Basic — partially remediated in source: `list_devices` now returns `device_type` | `subscription_screen.dart` 1374/1384/1391; `devices_screen.dart` 247/358/470 (both verified 2026-12-01); `list_devices()` (def `online_backend.py:4839`) selects `device_type`; `relay_service.dart:538` comment is stale |
| Type-aware remediation path (F2) | **Implemented in source, not applied** — migrations `0016` (column, CHECK, `phone-%` backfill, RLS) and `0017` (outbox kind CHECK) written 2026-12-01 | Neither migration has been executed against any database; `0016`'s guards, constraint and backfill are unexercised on a real PostgreSQL instance; the Flutter register call site still omits `device_type` |
| Enforcement consistency across endpoints (F4) | Consistent — no bypass | `register_device` (def 4456), `reactivate_device` (def 4800), `revoke_device` (def 4742) all respect the count; `list_devices`/`count_devices`/`/api/v1/plans` are read-only and self-consistent (`laptop_limit: 1` Basic at 2475, `null` Premium at 2486, `online_backend.py:2462-2499`) |
| Second activation path bypass | None found | No endpoint other than register/reactivate writes `status='active'` in source |
| Cross-account protection | Intact, unrelated to the limit; Stage 1 territory | `register_device` upsert refuses an active foreign row (409) after the user advisory lock; revoked rows are reclaimable |
| Local verification actually run (latest, 2026-12-01) | `python -m pytest test_device_account_lifecycle.py test_refresh_locking_contract.py -q` → **39 passed**; `test_server_restart.py` 14, `test_startup_notification.py` 3, `test_trial_activation.py` 15, `test_trial_entitlement.py` 18, each run in its own process | Local contract tests only, including the new `BasicDeviceTypeScopeTests`; suites must run one per process because each import starts a discovery listener and a database pool. Not PostgreSQL, not staging, not production. The earlier `31 tests, OK` row stands for the pre-remediation record |

**No item in this register is converted into a security pass.** Nothing above is exercised database evidence, and no Stage 3 item is closed or fixed by this register.

**Flutter-side evidence is now verified (2026-12-01).** The Flutter sources are not part of this working copy — zero `.dart` files are tracked or present here — but the owner authorized reading them at `C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app\lib`, and every Flutter citation in this register was re-read there and confirmed, with two line-number corrections applied (`subscription_screen.dart`'s empty state is at 1391, not 1396; `devices_screen.dart`'s revoke `IconButton` tooltip is at 358, not 354). No Stage 3 finding rests on Flutter evidence alone: F1's mechanism is established entirely by backend-side evidence (`register_device`'s count, and `_apply_paystack_entitlement` / `_apply_premium_expiry` never touching `devices`), and F3 is a labelling consequence of `list_devices()` returning no role, which is backend-side.

**Schema correction (2026-12-01).** `CREATE TABLE IF NOT EXISTS devices` at `online_backend.py:876-892` defines eight columns (`id`, `user_id`, `device_id`, `device_name`, `local_ip`, `tunnel_url`, `status`, `last_seen`). The earlier "exactly five columns" wording in `STAGE3_DEVICE_LIMIT_FINDINGS.md` was wrong; the substantive point — no role/type column anywhere — stands.
