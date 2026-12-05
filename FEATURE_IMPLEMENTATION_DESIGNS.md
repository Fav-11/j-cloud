# Feature implementation designs (F1 … F11)

**Status: design only, nothing implemented. 2026-12-04. Owner go-ahead requested in §13.**
*(Update 2026-12-04: F3's server half was approved with Rule B, implemented and
verified — see `STAGE7_FIX_DESIGN.md`. Everything else below remains design-only.)*
Every claim below was re-read in **this** working copy, not taken from
`FEATURE_VERIFICATION_REPORT.md`. Where the report and the source disagree, the
source wins and the disagreement is recorded. No source, test, schema, migration,
deployment, commit, push, tag, build or production access was made.

Run against the tree at `main` (`online_backend.py` already has uncommitted
Stage 4/6 changes; that is pre-existing and untouched here).

---

## 0. The self-interview (AGENTS.md §1), answered before any design

### 0.1 Two structural findings that decide what is even buildable here

**A. The Flutter client is not in this working copy.**
`find . -name "*.dart"` returns nothing; `git log --all -- my_cloud_app lib` returns
nothing. `SECURITY_REVIEW_MASTER_ROADMAP.md:1352` says so explicitly ("the app
sources at `Documents/j_cloud_app/my_cloud_app/lib` … are not part of this working
copy, which tracks no `.dart` files"), and `MIGRATIONS.txt` cites
`relay_service.dart:585` from that checkout.

Consequence: **every one of the eleven features is at least partly client-side,
and for five (F1, F5, F7, F9, F10) the remaining work is entirely so** — none of
it can be read, implemented, compiled or tested here. Only F3, F4 (contract test), F6 and F8 have any repo-side work, and
even those cannot be finished without the app. I will not write Dart against a
file I cannot open. Decision **D0** in §13 asks for the checkout path.

**B. `FEATURE_VERIFICATION_REPORT.md` is stale on two of its eleven verdicts, and
names the wrong server file on a third.**

| Report claim | What the source says |
|---|---|
| F6 Installer Link "NOT FOUND" | `USER_MANUAL.md:169` and `:226` document a Settings row **"Download Windows Server — Opens the laptop server download page in your browser."** |
| F11 "no Device Management entry in Settings" | `USER_MANUAL.md:165` and `:222` document a Settings row **"Devices — View and revoke laptops registered to your account."** |
| F3 "No server-side plan-transition validation in `server.py` (`/subscriptions/*` endpoints)" | The subscription endpoints are in **`online_backend.py`** (`:2407` status, `:2496` trial, `:5367` initialize, `:6367` verify, `:6653` reconcile). `server.py` only proxies (`server.py:5161` trial activate). |

The manual is a user-facing contract in this repo, so it is evidence that the
code existed at some point; it is not proof the current client build ships it.
Two verdicts therefore become "conflict — verify in the client", not "missing".

### 0.2 The seven questions, project-wide

1. **Are the mechanisms named correctly?** Every endpoint, column and helper used
   below was re-read: `_plan_from_row` (`online_backend.py:2055`), `initialize_payment`
   (`:5368`), `_apply_paystack_entitlement` (`:5521`), `_verify_google_id_token`
   (`:3449`), `verify_email` (`:3942`), `GET /api/v1/devices` (`:4971`),
   `download_file` (`server.py:9024`), `is_path_allowed` (`server.py:8582`),
   `_canonical_path` (`server.py:8387`), `consume_usage` (`online_backend.py:2905`).
2. **Who calls it?** Callers are named per feature. Notable: **no test in this repo
   references `verify_email` or `google_reauth_required`** (`grep` over `test_*.py`
   returned zero), and `test_pairing_identity.py` is irrelevant to these features.
   Payment tests do exist: `test_payment_verification_gate.py` (26 tests) and
   `test_trial_entitlement.py`.
3. **Trust domain.** Every server change below stays in the client-facing
   `get_current_user` domain. No design relaxes an existing check, and none moves a
   decision into a client-supplied claim: plan state, verification state and device
   ownership are read from the database row for the authenticated user.
4. **Smallest change.** Stated per feature; the larger alternative is named with
   its cost. Three features (F2, F5, F10) need **no change at all**, and one (F7)
   is already guarded server-side — building UI "guards" there would add failure
   modes, not protection.
5. **Does it work end to end?** Each design walks request → status code → receiver.
   The weak links are named: F3's commercial rule is a product decision, and F4's
   fix lives in code I cannot see.
6. **What can this copy not do?** No Flutter/Dart build, no PostgreSQL, no Paystack,
   no Google tokeninfo, no relay server, no production data. Stated per feature and
   again in §12.
7. **What verifies it?** The `test_*.py` harness imports the modules with faked
   connections — no DB, no network, no FastAPI startup. **Ran today:
   `venv/Scripts/python.exe -m unittest test_payment_verification_gate` → `Ran 26
   tests … OK` (0.042 s).** That harness is what F3/F4/F6 tests would extend.

### 0.3 Shared constraints

- **No migration is proposed by any design.** F3 reads columns that already exist
  (`subscriptions.basic_owned`, `trial_started_at`, `premium_active`,
  `premium_expires_at`, set by `_init_db_schema` / migrations `0010`–`0011`); F8
  reads the existing usage counters (`online_backend.py:1030-1032`). Alembic head
  stays **0017**. A future design that needs a column is a migration, not a DDL
  line in startup code (`MIGRATIONS.txt`).
- **Deferred-suite register:** nothing here lifts `SECURITY_REVIEW_MASTER_ROADMAP.md`
  §12.8.1. The suites named as verification are the ordinary payment/trial suites
  quoted in the roadmap's own execution records, not deferred ones.
- **No `EVENT_KINDS` change.** No design adds an outbox kind.

---

## F1 — Persistent transfer history (by day/month)

**Report:** PARTIAL — 12-month and 2,000/month caps, grouped by month only.

**Verified here.** `USER_MANUAL.md:113-115` documents the Transfers tab as "your
file transfer history and … cloud saves". There is **no server-side transfer log**:
`grep transfer_history server.py` returns nothing; `/api/v1/files/recent`
(`server.py:8859`) is a filesystem scan of recently modified files, not a record of
transfers, and `/api/v1/usage/consume` keeps only per-day counters
(`online_backend.py:1030-1032`, `:3062-3080`). The store itself
(`lib/services/transfer_history_store.dart`) is in the client checkout, not here,
so the caps quoted in the report (`_maxMonthsToRetain = 12`,
`_maxRecordsPerMonth = 2000`) are **unverified in this copy**.

**Design (client only).**
1. Replace the month bucket key `YYYY-MM` with a day key `YYYY-MM-DD` and keep a
   month→day nesting for section headers in `transfers_screen.dart`.
2. On first open after upgrade, migrate existing records by writing their own
   timestamp into the new key (Hive box version bump + one-shot rewrite). Old
   records whose timestamp is missing keep the month key and render under
   "Earlier".
3. Retention: remove `_maxMonthsToRetain` as the primary rule. "Permanent" still
   needs a disk bound, so add one global budget (records and bytes, env-free
   constant) with oldest-first eviction, plus an explicit **Clear history** action
   if one does not already exist.
4. Keep the month filter as a navigation affordance over day sections.

**Rejected:** a server-side transfer log. It needs a table + migration, stores
filenames centrally, and buys nothing the local store does not already do. Privacy
of filenames is a reason *not* to build it.

**Security:** none affected — local app storage, no endpoint, no auth.

**Risk:** the migration is the risky part; a botched rewrite loses history. Mitigate
by copying the old box to a backup key before rewriting, and by treating an
unparseable record as "keep as-is", never delete.

**Verification:** `transfer_history_store_test.dart` (report says it compiles but
was not executed) plus a new day-grouping test. **Cannot run here** — no Dart SDK,
no client source.

**Implementable in this copy:** **no.**

---

## F2 — Entitlement refresh

**Report:** IMPLEMENTED.

**Verified here.** `GET /api/v1/subscriptions/status` (`online_backend.py:2407`)
returns `get_subscription_status` (`:2338`), which resolves
paid Premium → active trial → Basic → Locked (`_plan_from_row`, `:2055`) and
persists a lazy Premium expiry on the same connection (`:2384-2392`). The laptop
caches for 300 s (`server.py:5014-5038`) and forces a fresh, fail-closed check for
remote Cloudflare requests (`server.py:5228-5240`). The phone-side
`refreshEntitlement()` is in the client checkout and unverified here.

**Design: no production change.** Two behaviours are worth recording rather than
"fixing":
- the laptop cache is deliberate (`server.py:5029`) and the remote path already
  forces a fresh read, so a stale cache cannot grant remote file access;
- a non-200 subscription read falls back to the cached plan for LAN access
  (`server.py:5089-5096`) but returns `LOCKED` when `fail_closed` is set. That
  asymmetry is the existing, documented design.

**Rejected:** shortening the cache or making every local request force a remote
round-trip — it would turn an online outage into a local lockout.

**Verification:** `test_trial_entitlement.py` already pins plan resolution
(including the lapsed-Premium→Basic case quoted at
`SECURITY_REVIEW_MASTER_ROADMAP.md:1374`). Nothing new is needed.

**Implementable in this copy:** nothing to do.

---

## F3 — Basic-before-Premium enforcement

**Report:** NOT FOUND (server file misattributed, see §0.1B).

**Verified here.** `initialize_payment` (`online_backend.py:5368`) validates the
plan name (`:5373-5391`), enforces the email-verification gate from the database
(`:5410-5437`), then calls Paystack (`:5442`). `_apply_paystack_entitlement`
(`:5521`) grants Basic (`:5589-5611`) or Premium (`:5613-5671`) independently; the
Premium branch only stacks on an unexpired term. `_plan_from_row` resolves
**paid Premium → trial → Basic → Locked** (`:2055-2160`), so an account that buys
Premium with no Basic falls to **Locked** when the term lapses, and
`require_subscription_access` (`server.py:5213`) then refuses all file access.

That is the real harm: direct Premium is a subscription that ends in total lockout.

**Design (repo-side, `online_backend.py`).**
1. Extend the existing database read in `initialize_payment` to fetch
   `basic_owned, premium_active, premium_expires_at, trial_started_at` from
   `subscriptions` for the authenticated user (same connection, no new query
   round-trip if the email-gate SELECT is widened). No row lock: this is an
   advisory purchase gate, and the money path is already idempotent by reference.
2. For `plan_name == "premium"`, refuse **before Paystack is contacted** with
   `403` and a coded body `{"code": "basic_plan_required", "message": …}` — the
   same envelope `_google_error` already produces, so existing clients keep
   parsing it.
3. Basic purchase path unchanged.
4. **Grant path: reuse the existing withhold-and-reconcile pattern, not a silent
grant.** The repo already handles "Paystack confirmed a payment we will not honour
*yet*": `_record_refused_payment` (`:5867`) writes `paystack_rejected_payments`
(`UNIQUE (reference, reason)`, created at `:1268-1283`), the webhook answers `422`,
and `POST /api/v1/subscriptions/reconcile` (`:6654`) later applies the same
reference through `_apply_paystack_entitlement` once the blocking condition is
gone. For a Premium payment that arrives without the required history:
   - record it with a **new reason string** `basic_required` (the table's `reason`
     column is free text; `UNIQUE` already allows one row per reason — **no
     migration**), answer `422`, and do not grant;
   - extend `reconcile_pending_payment` to also accept
     `reason='basic_required'` (its `UPDATE`/`DELETE` filters currently name
     `email_unverified` only, `:6836` and `:6866`), **and re-evaluate the plan
     ladder inside that same transaction before calling
     `_apply_paystack_entitlement`** — otherwise reconcile becomes the bypass this
     design exists to close. The email gate it copies already re-reads its
     condition from `users` in the same transaction (`:6812-6822`); this is the
     same shape;
   - the owner's review queue (`paystack_rejected_payments`) therefore lists the
     payment until it is reconciled, exactly as it does for unverified email.

   **Rejected alternative:** grant Premium anyway and log a warning. It takes the
   money but leaves the rule unenforced at the only authoritative place, and the
   account still collapses to Locked at expiry — the original harm, now with a
   warning line nobody reads.

**Rule definition — owner decision (D1).** Two readings:
- **Rule A (literal):** Premium always requires `basic_owned = 1`.
  *Consequence:* an active trial user (who has Premium access today) cannot buy
  Premium, and a lapsed Premium customer cannot renew without first buying Basic.
  That is hostile and probably not intended.
- **Rule B (recommended, history-aware):** Premium requires an existing
  entitlement history — `basic_owned = 1` **or** a trial was ever started
  (`trial_started_at IS NOT NULL`) **or** Premium was ever started
  (`premium_started_at IS NOT NULL`). Free accounts that have never subscribed must
  buy Basic first; renewals and trial conversions are unaffected. This still fixes
  the lockout, because every allowed path ends with Basic owned or Premium already
  owned.

**Client half:** disable/annotate the Premium purchase when the account has no
history, and show the coded message. Not implementable here.

**Security:** the gate is DB-derived, never a client claim; auth domain unchanged;
no check relaxed. At initialize it refuses *before* a charge. At the grant path it
withholds (never grants) and records why, using the same mechanism the email gate
already uses; reconcile re-verifies the amount, currency and plan with Paystack and
re-checks the condition before applying.

**Risk:** if the owner actually wants direct Free→Premium purchase, this blocks
revenue. Hence D1, not an assumption. Withhold-then-reconcile also means a user who
pays Premium without Basic has paid and not been served until they buy Basic or are
refunded — the same trade-off the email gate already documents, and the owner's
review queue already handles it. The two behaviours (grant anyway vs. withhold) are
an owner choice, recorded in D1.

**Verification (runnable here):** extend `test_payment_verification_gate.py`
(`_FakeCursor`/`_FakeDB`, mocked `requests.post`) with: premium refused when no
history and **Paystack not called**; premium allowed with `basic_owned=1`; allowed
after a trial; allowed for a Premium renewal; Basic purchase unaffected; coded body
shape; the webhook/verify path withholds a Premium payment with no history and
records `basic_required` without calling the entitlement helper; reconcile before
Basic is bought still refuses, and after Basic is bought applies exactly once
(idempotent on the reference). Existing 26 tests must stay green. No test in this
repo currently covers `initialize_payment`'s plan history — say so in the fix
record.

**Implementable in this copy:** **yes (server half)**, once D1 is answered.

---

## F4 — Google email verification / token freshness

**Report:** IMPLEMENTED BUT HAS A TOKEN FRESHNESS BUG (client sends a cached token).

**Verified here.** `_verify_google_id_token` (`online_backend.py:3449`) validates
via Google's tokeninfo: `aud` (`:3513`), `iss` (`:3516`), `exp`/`iat` with a 60 s
skew (`:3527`), `sub` (`:3530`), `email` (`:3535`), `email_verified`
(`:3540-3547`). `verify_email` (`:3942`) then rejects
`now - iat > GOOGLE_REAUTH_MAX_AGE_S` (`GOOGLE_REAUTH_MAX_AGE_S = 300`,
`:3408`; check at `:3963`), requires the Google email to equal the account email
(`:3974`), and writes `email_verified_at` with `COALESCE` (`:3985`). `set_password`
applies the same freshness rule (`:3842`, check `:3870`). **No test in this repo
references either endpoint.**

**Assessment.** The backend is doing what its comments say: freshness comes from
Google's signed `iat`, never from the client. A cached Google ID token is a
**client** defect. Relaxing the 5-minute rule is the one change that would make
this "work" — and it would weaken a security control, so it is rejected outright.

**Design (client only).**
1. Add `signInFreshIdToken()` that guarantees a newly minted token: `signOut()`
   then `authenticate()` (or an equivalent that discards the cached credential),
   and use it from Settings → Verify Email and the Subscription verification flow.
2. Handle the coded `401 google_reauth_required` by telling the user to sign in
   again and offering a **single, user-initiated** retry. This is not the Decision
   29 auto-retry (which is pairing-specific and still holds).
3. Do not parse the JWT client-side to guess freshness; that duplicates a check
   this server already makes.

**Repo-side work that is justified:** a contract test that pins the server
behaviour the client must satisfy (stale `iat` → `401 google_reauth_required`;
fresh `iat` + matching email → `200`; mismatched email → `403
google_email_mismatch`; unverified Google email → `403 google_email_unverified`).
It changes no production code and blocks a future "just relax it" patch.

**Security:** unchanged. The 5-minute rule, `aud`/`iss`/`exp` checks and the
email-match requirement all stay.

**Verification:** the new fake-tokeninfo/fake-DB test is runnable here (same
harness as `test_payment_verification_gate.py`). The client fix is not.

**Implementable in this copy:** contract test **yes**; the actual bug fix **no.**

**Implemented 2026-12-04:** `test_google_email_contract.py` — six cases pinning the
four codes plus the exact 300 s boundary and the `aud` check; 6/6 alone, 68/68 with
the payment and trial suites. No production change. See `STAGE7_FIX_DESIGN.md` §10.1.

---

## F5 — Offline navigation

**Report:** IMPLEMENTED.

**Verified here.** Offline is a client notion: `grep is_online server.py` returns
no state flag, only an unrelated shutdown comment. `USER_MANUAL.md:14`, `:68` and
`:233-235` document the offline experience (Try Again, Pair anyway, Wake laptop,
subscription screens reachable offline). The server has nothing to change.

**Design: none.** Building a server "offline mode" would mean caching file data
server-side for a client that is not there.

**Verification:** `test/continue_offline_test.dart` (not runnable here).

**Implementable in this copy:** no, and nothing is needed.

---

## F6 — Installer link

**Report:** NOT FOUND. **Contradicted by `USER_MANUAL.md:169`, `:226`.**

**Verified here.** No installer endpoint exists in either server:
`grep installer server.py online_backend.py` returns two unrelated comments
(`server.py:6676`, `:12511`). The artifact is in the repo root
(`JCloudServer-Setup.exe`, 51 MiB, plus `.sha256`). `USER_MANUAL.md:236` states the
installer "is not part of the phone app and is handled separately", while `:169`
says the Settings row "opens the laptop server download page in your browser" —
i.e. the link points at a **page that is not defined anywhere in this repo.**

**Design — depends on what D4 says.**
- **If the client row exists and opens a working page:** no code change. The
  finding is a report error; correct the report and the register.
- **If the link is missing or dead (recommended repo-side shape anyway):** add a
  **public, DB-free metadata endpoint on `online_backend.py`**,
  `GET /api/v1/installer/latest` → `{version, url, sha256, size_bytes}`, read from
  env (`INSTALLER_VERSION`, `INSTALLER_DOWNLOAD_URL`, `INSTALLER_SHA256`). The
  client opens `url`. Public on purpose, exactly like `GET /api/v1/plans`
  (`online_backend.py:2661`) — a user must be able to install before signing in.
- **Not** serving the 51 MiB binary from the API: no CDN, upload/build limits, and
  it grows the auth service's surface for no benefit. The page/artifact stays
  external; the endpoint only publishes where it is and what its hash is.

**Security:** none — public metadata, no account data, no path input. The SHA-256
is published so the unsigned-installer warning is checkable
(`UNSIGNED_INSTALLER_LIMITATIONS.md:29`, `:214-217`).

**Risk:** a wrong `INSTALLER_DOWNLOAD_URL` is a phishing vector *if* the client
trusts it blindly; mitigate by serving `https` only and pinning the URL in env, not
deriving it from a request header.

**Verification:** a no-DB unit test for the endpoint's payload and its behaviour
when the env is unset (503 `installer_not_configured`, mirroring
`google_not_configured`). Client link: cannot run here.

**Implementable in this copy:** the endpoint **yes**, if D4 says the current link
is broken.

---

## F7 — Download guard

**Report:** PARTIAL — blocks when offline/peer unreachable; "no explicit guard UI".

**Verified here.** The authoritative guard already exists server-side and is not
bypassable from the client:
- `download_file` (`server.py:9024`) requires `require_subscription_access`
  (`server.py:5213`), then `is_path_allowed` (`:8582`), then canonicalises the
  **same** resolved path (`:8387`) before serving, then consumes one daily
  download (`consume_online_usage`, `:5291`).
- Previews deliberately do not consume the daily count (`server.py:9085`).
- The off-switch the report asks for ("no dedicated settings toggle") would be a
  client preference, not a guard.

**Design: no production change.** A client toggle that "guards downloads" cannot
add protection the server already enforces, and would create a new way for a user
to break their own downloads. If the owner wants *copy*, the client should show
the existing reason (`offline`, `peer unreachable`, `403 subscription`, `403
outside allowed folders`, `429 daily limit`) instead of a generic failure.

**Rejected:** a server-side `download_guard_enabled` setting. It is a new
user-visible switch with no security value and no request behind it.

**Verification:** no suite in this copy exercises `download_file`'s full check
chain end to end (the pieces are covered in part by
`test_trial_entitlement.py`, which tests plan resolution). That is acceptable
because this finding changes no production code; I am not claiming coverage that
does not exist.

**Implementable in this copy:** nothing (the entire gap is client copy).

---

## F8 — Bulk download

**Report:** NOT FOUND — no multi-select, no bulk action, no zip endpoint.

**Verified here.** `download_file` (`server.py:9024`) takes exactly one
`file_path`; `grep` finds no batch or zip route. The access path is
`require_subscription_access` → `is_path_allowed` → `_canonical_path` →
`consume_online_usage("download")`. Basic is limited to 10 downloads/day
(`online_backend.py:96`, enforced `:2966-3070`); counters and `usage_date` already
exist (`:1030-1032`), so no schema work is needed for either option below.

**Option A (recommended — smallest change, client only).**
1. Multi-select mode in the file browser (see F9 — the two features share one
   interaction model).
2. "Download selected" issues **sequential** calls to the existing, already-hardened
   `/api/v1/files/download`, one per file, with per-file progress and a
   continue-on-error summary.
3. No server change, no new endpoint, no new attack surface; existing per-file
   usage consumption and path checks apply unchanged.

**Implemented 2026-12-04 (Option A, client only):** "Download selected" in the
existing selection app bar. Strictly sequential via
`TransferManager.downloadBulkSequentially`, so each file still gets a normal
transfer card, cancel action and history; continue-on-error summary naming at most
three failures; duplicate names get " (2)" so a batch cannot overwrite itself.
10/10 Dart tests, analyze clean. See `STAGE7_FIX_DESIGN.md` §10.3.

**Option B (larger — repo-side work).** One archive, one request:
1. `POST /api/v1/files/download-batch`, body `{"paths": [...]}`, cap 50 paths,
   reject empty/duplicate entries.
2. Validate **every** path before any work: `is_path_allowed` + `_canonical_path` +
   regular-file check + reject symlinks/reparse points. Any failure fails the whole
   request (403/404) — never a partially trusted archive.
3. Usage must be all-or-nothing, or a 10-file Basic batch burns the daily allowance
   and then fails midway. Add `POST /api/v1/usage/consume-batch` on
   `online_backend.py`: `{operation, count}`, performed under the existing
   `SELECT … FOR UPDATE` on the subscription row
   (`online_backend.py:2966-3010`), with one `UPDATE … WHERE {column} + count <=
   limit`; `429` with `used`/`limit` otherwise. Counters already exist; **no
   migration.**
4. Build the archive in a `tempfile` **outside** the sandbox with
   `zipfile.ZipFile(ZIP_DEFLATED, allowZip64=True)`; entry names are the canonical
   path relative to its matching allowed root, `/` separators, no drive letters, no
   leading `..`, collisions suffixed. Enforce a total-size cap
   (`BULK_DOWNLOAD_MAX_BYTES`, default 1 GiB) both by pre-summing `getsize` and by
   aborting if the written total exceeds it (files can grow).
5. Return `FileResponse(media_type="application/zip")` with a
   `BackgroundTask` that deletes the temp file; delete it on every exception path
   too.

**Why B is rejected as the default:** it adds a request that builds archives on
someone's laptop, a temp-disk failure mode, and a new endpoint that must re-prove
the path checks. It only pays off for large selections. Option A removes the stated
harm (no way to download several files) with no new surface.

**Security (either option):** identical trust domain and identical path checks as
the single download. In B, per-file consumption prevents the archive from becoming
a daily-limit bypass, and entry-name sanitising prevents this server from producing
a zip-slip archive for the phone to extract.

**Risk:** Option A is slow for large selections and leaves a partial set on
failure; Option B adds temp disk pressure and needs careful cleanup.

**Verification:** Option A — Dart widget/integration tests (cannot run here).
Option B — extend the Python harness: path rejection fails the whole request,
batch consumption is atomic at the limit, archive entry names contain no absolute
path or `..`, temp file removed on success and on failure. Runnable here.

**Implementable in this copy:** A **no**; B **yes**, if D2 selects it.

---

## F9 — Unified interactions (tap / long-press / multi-select)

**Report:** PARTIAL — tap→preview and long-press→context exist; drag-to-select
missing.

**Verified here.** Nothing in this repo defines the phone's gesture layer; the
manual documents only "tap a folder to open it, tap a file to view or download it"
(`USER_MANUAL.md:109`). The server has no interaction surface.

**Design (client only) — one model, not a gesture rewrite:**
- tap = open/preview (unchanged);
- long-press = enter selection mode with that item selected;
- tap while in selection mode = toggle (never opens);
- app bar shows `n selected` with Download (F8), Share, Select all, Cancel;
- back exits selection mode before it pops the screen;
- no swipe actions and no freeform drag rectangle: both conflict with list
  scrolling on a phone and make destructive actions too easy.

**Rejected:** drag-to-select. It is the report's suggestion, but on a scrolling
file list it fights the scroll gesture, is inaccessible, and is not needed to
download several files. Selection-by-long-press is the standard model and works
with screen readers.

**Security:** none.

**Verification:** widget tests (cannot run here).

**Implementable in this copy:** no.

---

## F10 — Document navigation (tap a file → preview)

**Report:** IMPLEMENTED.

**Verified here.** `preview_file` (`server.py:9225`) serves images, PDFs and text
on Basic and Premium, video on Premium only (`402` otherwise, which the client
turns into the upgrade dialog), `415` for other types, with `HEAD` and a single
byte range; text is always served as `text/plain` so `.html`/`.js` is never
executed (`server.py:9085-9118`). `_handleTap` routing is client-side and
unverified here.

**Design: none.** The server contract matches the claim. Record only that
video-on-Basic is intentionally refused, so a future report does not re-file it as
a bug.

**Verification:** nothing to verify — no production code changes. No suite in this
copy references `preview_file`; I am not claiming preview coverage that does not
exist.

**Implementable in this copy:** nothing.

---

## F11 — Account deletion warning + device management

**Report:** PARTIAL — warning dialog exists; "no Device Management entry in
Settings". **Second half contradicted by `USER_MANUAL.md:165`, `:222`.**

**Verified here.**
- Warning: `USER_MANUAL.md:137` documents "Delete Account → Opens a confirmation
  dialog", and `:216` repeats it. The dialog is client-side; I cannot read it.
- Server deletion: `DELETE /api/v1/account` (`online_backend.py:4593`) takes **no
  confirmation body and no re-authentication** — an access token alone deletes the
  account, with locks applied inside (`:4607`).
- Device management server side already exists and is complete:
  `GET /api/v1/devices` returns `device_type` (`:4971-4998`),
  `DELETE /api/v1/devices/{device_id}` (`:5004`), and
  `POST /api/v1/devices/revoke-batch` (`:5043`, Stage 4). `server.py` also has a
  **separate local** device list (`:8308`) over its own SQLite `DeviceModel`
  (`:690-705`: `device_token`, `is_active`, no `device_type`/`status`). The
  account-level management the manual describes is the online endpoint; the two
  must not be mixed, and the client's Devices screen must confirm which it uses.

**Design.**
1. **Device management:** verify the Settings→Devices row in the client (D0). If it
   exists, close the finding — no server work. If it is missing, add the row and
   route it to the existing `devices_screen.dart`; the endpoints it needs are
   already deployed. No server change either way.
2. **Deletion warning:** the client dialog stays as is.
3. **Server-side re-authentication for deletion: defer, and record it as a
   finding.** Making `DELETE /api/v1/account` require a body would break the
   currently shipped client (which sends none) and cannot be tested here. The
   honest options are (a) a version-gated new endpoint that old clients never call,
   or (b) a typed-email confirmation implemented in the client only (no security
   value against a stolen token). Recommend neither in this batch: record
   "account deletion needs re-authentication" as an open security finding for a
   later stage with the client in hand.

**Security:** device revocation already uses `get_current_user` with ownership
scoping and 404-not-403 semantics (Stage 4). Nothing here weakens it.

**Verification:** `test_device_account_lifecycle.py` already covers device
revocation and the batch endpoint; no new test needed for the client navigation.

**Implementable in this copy:** **no** (both halves are client navigation), except
the recorded deferral.

---

## 12. Summary: corrected verdicts and where the work can happen

| # | Feature | Verdict after re-reading the source | Repo-side work here | Needs the client | Needs an owner decision |
|---|---|---|---|---|---|
| 1 | Transfer history | PARTIAL — caps/grouping are client code, unreadable here | none possible | yes | D3 |
| 2 | Entitlement refresh | IMPLEMENTED | none | no | — |
| 3 | Basic-before-Premium | NOT FOUND (server is `online_backend.py`) | gate at initialize + withhold/reconcile at grant | yes (copy/UX) | **D1** |
| 4 | Email verification | IMPLEMENTED; bug is client token reuse | contract test only | yes (the fix) | D6 |
| 5 | Offline navigation | IMPLEMENTED | none | no | — |
| 6 | Installer link | **conflict** — manual documents it | optional public metadata endpoint | likely yes | **D4** |
| 7 | Download guard | IMPLEMENTED (server-enforced) | none | copy only | — |
| 8 | Bulk download | NOT FOUND | Option B only | yes (either way) | **D2** |
| 9 | Unified interactions | PARTIAL | none | yes | — |
| 10 | Document navigation | IMPLEMENTED | none | no | — |
| 11 | Deletion warning + devices | **partial conflict** — devices row documented | none; record reauth finding | yes | D5 |

**What can run here:** the Python `unittest` suites, with faked DB/connection
objects and no network. Baseline re-established today:
`test_payment_verification_gate` → **26 tests OK**.

**What cannot run here, and why:** any Dart/Flutter test (no SDK, no client
source); any PostgreSQL run (no database in this copy); Paystack and Google
tokeninfo (external, and tests fake them); the relay server; any deployed build or
production account.

**No migration:** F3 and F8 use existing columns; head stays 0017.

---

## 13. Decisions requested before any implementation

1. **D0 — Where is the Flutter client?** Give me the checkout path (or add it to the
   workspace). Without it, F1/F5/F7/F9/F10 and the client halves of F3/F4/F6/F8/F11
   stay design-only, and two "missing" findings (F6, F11) cannot be resolved.
2. **D1 — F3 rule.** Rule A (literal `basic_owned` required) or Rule B (recommended:
   history-aware, so renewals and trial conversions still work)? And confirm the
   gate belongs at `initialize` (before money) rather than at the grant.
3. **D2 — F8 shape.** Option A (recommended: client multi-select + existing
   endpoint, zero server change) or Option B (server-side zip + atomic batch
   usage, implementable here)?
4. **D3 — F1 retention.** "Permanent" with a bounded global budget (recommended) or
   truly unbounded? Add a Clear-history action?
5. **D4 — F6.** Does the shipped Settings link open a page that actually hosts the
   installer? If not, do you want the public `GET /api/v1/installer/latest`
   metadata endpoint, and where does the artifact live?
6. **D5 — F11 deletion re-authentication.** Record it as an open finding for a later
   stage (recommended), or design a version-gated endpoint now?
7. **D6 — F4.** Confirm the 5-minute reauth rule stays untouched and only the
   client changes, plus the contract test.

**Suggested implementation order once decided:** F3 server gate + tests → F4
contract test → F8 Option B (if chosen) → F6 endpoint (if chosen) → client batch
(F1, F4, F8, F9, F11) when D0 is answered.

---

## 14. Approval

Nothing above is implemented, no finding is closed, and no report verdict has been
rewritten in place — §0.1B only records the disagreement. I need answers to D0–D6
(§13) before writing any code, and for D1/D2 the choice decides what is even built.
