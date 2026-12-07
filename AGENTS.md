# AGENTS.md — standing instructions for this project

These instructions apply to **every task** in this repository, not only the current
one. They were recorded 2026-12-02 at the owner's request.

## 1. Senior-engineer self-interview before any design is proposed or implemented

Before proposing or changing code, run an explicit interview against the **actual
source**, not against memory of it. This project's history already contains one
design written from memory that the source contradicted (the withdrawn
`deleted_at` / `relay_revocations` / `_relay_user_is_entitled` claims, recorded in
`STAGE4_ACCOUNT_DELETION_LIFECYCLE_FINDINGS.md` §0), so a finding that names the
wrong mechanism sends the wrong fix.

Ask, and answer with file:line evidence:

1. **What exactly does the finding claim, and is the mechanism named correctly?**
   Re-read the code at the cited lines. Confirm the symbol, table, column and
   endpoint exist and behave as described.
2. **Who calls this, and what breaks if its signature or behaviour changes?**
   Grep every caller, including tests. No test references a function you are about
   to reshape? Say so explicitly, with the grep you ran.
3. **Which trust domain is this code in?** Client-facing (`get_current_user`) or
   service-facing (`_require_relay_secret`) or local-only. Never let a fix move a
   check from a stronger domain to a weaker one, and never accept "good enough"
   authentication to make a flow reachable.
4. **What is the smallest change that removes the harm?** Prefer it. Name the
   larger option you rejected and why (cost, migration, new credential, contract
   change).
5. **Does the proposed design actually work end to end?** Walk the exact call
   sequence: who sends what, which status code returns, what the receiver does
   with it. If a step depends on an assumption, go and check it.
6. **What can this working copy not do?** External services, other repos, the
   relay server, production data. State the limit instead of designing around it
   silently.
7. **What verifies it, and can that verification run here?** Tests in this repo
   need no database, no network and no FastAPI startup (`test_*.py` import
   `online_backend`/`server`/`relay_client` and call endpoints directly with
   faked connections). Say which suite covers the change, whether it can run in
   this environment, and what it would prove.

## 2. Report the design before implementing it

Write the intended fix down first (`STAGE4_FIX_DESIGN.md` pattern: per-finding
evidence, design, why it does not weaken security, rejected alternative, risk,
verification) and get the owner's go-ahead. Do not implement on the strength of
the report alone.

## 3. Never report unverified work as a fix

- Source-level evidence is not execution. Running a suite is not "verified
  working" unless the result was produced in this environment.
- Record what could not be run, and why, in the same document as the fix.
- Register discipline: when a finding is closed, say what evidence closed it.
- No production account, production database, migration against live data,
  deployment, commit, push, tag, build or store upload without explicit
  authorization for that specific action.

## 3b. Companion projects (paths to remember)

- Phone app (Flutter): `C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app`
  (Git Bash: `/c/Users/FAV-11/Documents/j_cloud_app/my_cloud_app`). The download
  resume phone half lives there (`lib/services/api_service.dart`,
  `downloadFileStreamed`). Outside this repo; only touch it when asked.

## 4. Repository facts to respect

- Migrations are owner-applied (`alembic` head must match the bundle; see
  `MIGRATIONS.txt`, `verify_bundle_vs_head.py`). A source change that needs schema
  must name the migration and say it is **not applied here**.
- `RELAY_SERVER_SECRET` unset means relay endpoints answer 503 (fail closed).
  Never "fix" a reachability problem by relaxing that check.
- "family" means a phone push-registration family
  (`jcloud_notify_registrations.family_id`), never a device class.
- Notification kinds are constrained by `outbox_kind_check`; `EVENT_KINDS` in
  `jcloud_notification_contracts.py` is the client contract. Adding a kind is a
  migration plus a client change, not a local edit.
- Deferred-suite register (`SECURITY_REVIEW_MASTER_ROADMAP.md` §12.8.1) is an
  obligation list, not a result list. Lifting it for one suite because the owner
  asked for tests is allowed; silently claiming it as a pass is not.