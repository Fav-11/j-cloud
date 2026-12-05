# Release notes — next J-Cloud pairing build (draft)

Status: **draft, not shipped.** This file is the release-notes deliverable that
2B-1R owes for the E-4 lost-refresh-response limitation. It is written so the
limitation ships with the build instead of being discovered by a user after a
failed refresh. It is not a release, a change log for an existing version, or
an authorization to publish anything.

Fill in the version number and date at release time. Nothing in this file may
be used to claim that a build was released, that pairing was verified on a
second device, or that cross-device overlap is solved on any machine other than
the one laptop that ran the 2026-12-01 build.

## Pairing now tells you *why* it stopped

When a pairing attempt does not go through, the laptop returns a specific
reason and the phone shows a message that matches it. The important change is
what the phone no longer does:

- **A busy laptop is shown as busy, not as a removed laptop.** If another
  pairing step is still running, the phone says so and offers only a way out.
  It does not offer "Reactivate", and it does not tell you the laptop removed
  this phone unless the laptop actually did.
- **One tap is one request.** The phone never silently retries after a
  response, so a slow or refused pairing cannot turn into a loop of attempts.
- **Working on two phones at once is refused.** While a pairing step is
  running, the laptop refuses a competing pairing request instead of running
  both, and a second phone is refused while another phone's session is live.

## Known limitation: a lost refresh response cannot be recovered

This is an accepted limitation of this release, recorded here deliberately.
It is not a defect that a later pairing-recovery step will quietly fix.

If the laptop sends a token refresh and the online service processes it but the
**successful response is lost on the network**, the refresh cannot be completed
by retrying:

1. The online service has already rotated the token and revoked the one the
   laptop presented.
2. The laptop still holds the token it just spent.
3. Its next refresh is treated as reuse, so it is refused and the refresh
   family is revoked.
4. The laptop deletes the stored token and you must **pair again, or renew
   locally**.

What this release deliberately does **not** do: keep a replay cache, retain
rotation outcomes, or claim that a refresh happens exactly once. Those were
considered and rejected in favour of keeping the fail-closed reuse detection
that protects against a stolen token being replayed. The trade-off is
availability after a rare network failure, not a weakening of the security
property.

Signed out on the laptop after a network drop is therefore expected behaviour
under this policy, not a sign that the laptop was removed or that the account
changed.

## If your phone is on an older build

Builds that predate this change have no "busy" state at all: they treat any
initial conflict as "the laptop removed this phone". On an old phone build, a
busy laptop still looks like a removed laptop, and updating the phone is the
only fix. The laptop cannot correct how an old client interprets the answer.

## Before you update

- The Windows installer is unsigned, so Windows will warn you when you run it.
  `UNSIGNED_INSTALLER_LIMITATIONS.md` explains what that warning does and does
  not mean. It is unchanged by this release.
- Upgrading keeps your existing data. The 2026-12-01 upgrade on the reference
  laptop preserved `j_cloud.db`, the online tokens, the pairing state and the
  LAN TLS material; only the program files were replaced.

## What was and was not verified for this release

Verified: the server contract and the phone's intake of it are covered by
local unit and widget tests; the phone's busy screen was exercised on a physical
Redmi 2409BRN2CA running Android 16 on 2026-11-27; the laptop-wide interlock
passed its local concurrency tests; the installed laptop build started, listened
on `:8000` and `:8443`, registered with the online service and answered with the
expected authenticated 401.

Not verified: no pairing, resume, discovery or ticket delivery has been run
against the deployed laptop build, and no second-device overlap test has been
run on it. Do not state that cross-device overlap is solved. **(2026-12-03: the
owner discarded the second-device overlap test; it stays unrun and is no longer
an obligation, see `STAGE2_BRANCH_CLOSEOUT.md` §5.1. The pairing and resume
items above are unaffected.)**

## Where the details live

- `PAIRING_COMPATIBILITY_ROLLOUT.md` — the per-outcome contract table, the
  client-version compatibility window, and the E-3/E-4/E-5 boundaries.
- `RECOVERY_IMPLEMENTATION_PLAN.md` §17.9 — the refresh-contract reasoning
  behind the limitation above.
- `SECURITY_REVIEW_MASTER_ROADMAP.md` §G — the dated evidence for every claim
  in this file.
