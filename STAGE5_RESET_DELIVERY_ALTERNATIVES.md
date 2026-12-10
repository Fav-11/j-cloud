# STAGE 5 — Password-reset delivery without email: alternatives investigated

Scope: the user has no custom domain yet and does not want a third-party email
provider. Question: what software design can deliver a reset code instead?

This is a report, not an implementation. Per AGENTS.md §2 nothing here is built
until you approve a design.

## §1 Self-interview (AGENTS.md §1) against the actual source

**1. What exactly does the finding claim, and is the mechanism named correctly?**

Verified in this working copy:

- Delivery is Resend-only, hard-gated at [online_backend.py:4093](online_backend.py#L4093)
  (`if not RESEND_API_KEY or not PASSWORD_RESET_FROM`), inside `_send_reset_email`
  at [online_backend.py:4075-4141](online_backend.py#L4075-L4141).
- No SMTP path exists. `grep -n "smtplib\|SMTP_\|smtp" online_backend.py server.py`
  returned **zero matches** (2026-12-09 run). The `smtplib.SMTPException` catch
  described in STAGE5 §10 does not exist; it was prose about a future change.
- The request handler
  [online_backend.py:4146](online_backend.py#L4146) creates the code
  ([:4180-4228](online_backend.py#L4180-L4228)), sends it
  ([:4229-4236](online_backend.py#L4229-L4236)), and **discards the result**, always
  answering `202` `{"ok": true, "message": "If an account exists for that email, a
  reset code has been sent."}`
  ([:4238-4245](online_backend.py#L4238-L4245)).
- Therefore, today, with no Resend key the code is written to
  `jcloud_password_reset.codes` and then **silently rots**. There is no error, no
  log the user sees, no 503. This is a live dead end, not a theoretical one.
- Email verification is the same shape:
  [migrations/versions/0009_user_email_verification.py:27-32](migrations/versions/0009_user_email_verification.py#L27-L32)
  adds only a `users.email_verified_at` timestamp — no send path anywhere.
  [phone_account_verify.py:87](phone_account_verify.py#L87) *requires* it and
  [researcher_account_verify.py:110-112](researcher_account_verify.py#L110-L112)
  denies **pending** users. So a phone user with no verified email cannot finish
  registration, and there is no in-platform way to send them the verification.
  Your RM5 finding reproduced this against the real phone.

**2. Who calls this, and what breaks if its signature or behaviour changes?**

- `_send_reset_email` — one caller,
  [online_backend.py:4233](online_backend.py#L4233). Nothing else.
- `password_reset_request` — the phone: [api_service.dart:2889-2906](file:///C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app/lib/services/api_service.dart)
  maps 200/201/202 → success, 429 → `unavailable`, everything else →
  `ConfirmResult.message`; [forgot_password_screen.dart:105-116](file:///C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app/lib/screens/auth/forgot_password_screen.dart)
  renders it. **Any change to the response contract must keep the 202 constant
  message**, or an unauthenticated caller can distinguish "account exists".
- `password_reset_confirm` — new tests added 2026-12-09 at
  [test_password_reset.py:288-291](test_password_reset.py#L288-L291),
  :410-413, :441-442: invalid, consumed, superseded, wrong-shape and
  unknown-account codes are `ConfirmResult.INVALID_CODE`
  ([online_backend.py:220-223](online_backend.py#L220-L223)). A delivery change must
  not make the confirm endpoint distinguish "no code ever existed".

**3. Which trust domain is this code in?**

Client-facing and unauthenticated. `password_reset_request` takes no credential.
That is why the answer must stay constant, and why **any** delivery replacement
must preserve that property.

**4. What is the smallest change that removes the harm?** See §3 below.

**5. Does the proposed design actually work end to end?**

Checked each, including the dispatcher dependency (see the pg_cron finding below).

**6. What can this working copy not do?** It cannot open SMTP egress to a live
provider, cannot touch Resend, cannot install a Flutter build on a handset, and
cannot see the live `cron` schedule or the live env values. Where I relied on
screenshots or on Supabase docs I say so.

**7. What verifies it, and can that run here?** [test_password_reset.py](test_password_reset.py)
needs no DB, no network, no startup. New delivery tests (constant 202, one live
code per user, unique `source_ref`) can run here. What cannot be verified here:
real FCM delivery, real Resend delivery, cron firing, and the phone rebuild.

### Material finding: nothing in this repo schedules the dispatcher

`jcloud_notify_private.wake_due()` is created in
[0004_notification_outbox.py:29-74](migrations/versions/0004_notification_outbox.py#L29-L74)
and re-created in
[0007_laptop_presence_notifications.py:101-153](migrations/versions/0007_laptop_presence_notifications.py#L101-L153).
It signs an HMAC wake and calls `net.http_post` to
`/api/v1/notifications/b2/dispatch`. **No migration in this repository calls
`cron.schedule(...)`** — `grep -rIn wake_due` finds the name only in those two
migrations. The dispatcher endpoint itself is gated to signed wakes only
([jcloud_notification_outbox.py:242-256](jcloud_notification_outbox.py#L242-L256):
503 without the worker key, 401 on replay or query-string).

So for the in-app option, the delivery **machinery** exists and is production-shaped,
but whether it is **currently firing** is unverified from here. Before relying on it
the owner must confirm a schedule exists, e.g.
`select cron.schedule('jcloud-wake','* * * * *', $$select jcloud_notify_private.wake_due()$$);`.

(Panel values `JCLOUD_B2_DURABLE_TESTS_ENABLED=1`, `JCLOUD_NOTIFICATION_WORKER_KEY`
(v1) and `alembic at 0019` come from your screenshots. I cannot re-verify them
from this workspace.)

## §2 The constraint that shapes everything

A reset code must travel over a channel the *account holder* controls. Two such
channels already exist in this system:

| Channel | Who controls it | Exists today |
|---|---|---|
| Email (Resend) | the mailbox | yes, needs a domain |
| Phone push (FCM) | the unlocked, signed-in phone | yes, delivery machinery in repo |

The request endpoint must answer identically for "no account", "no email
configured", "no phone registered" and "provider accepted". That invariant rules
out several otherwise-attractive designs.

## §3 Alternatives examined

### A. Deliver the code over the existing FCM channel (no email, no domain) — **recommended**

Reuses `jcloud_push_registrations`, `phone_sessions`, the private outbox, the
signed-wake dispatcher, the B1 claim route and 14 migrations of working code.
No new credential in your panel; no new third party (Google FCM is already a
dependency you cannot remove on Android).

The hard constraint, verified: the phone **rejects** any push that is not exactly
`{type:'jcloud_event', registration_id, event_id}` — [push_notification_policy.dart:44-51](file:///C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app/lib/models/push_notification_policy.dart#L44-L51)
(`if (data.length == 3)` and `notification != null` → reject data-less messages).
Display text is a fixed client map
([:60-65](file:///C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app/lib/models/push_notification_policy.dart#L60-L65)),
image-from-payload is unreachable code, and the claim response returns **only the
kind** ([jcloud_push_contracts.py:26-30](jcloud_push_contracts.py#L26-L30)).
So the code cannot ride in the FCM payload, cannot ride in the outbox row (design
rule: no sensitive payloads), and cannot be shown from the push.

Shape that respects those walls:

1. `password_reset_request` keeps the code it already creates, and enqueues a new
   event kind `password_reset` per registered family, instead of emailing.
2. The push shows fixed text from the phone's map ("A password reset was
   requested. Open My Cloud to continue.") — one line in the phone app.
3. Tapping opens the app; the app, which already holds a live refresh token, calls
   a new authenticated endpoint `GET /api/v1/auth/password-reset/mine` with
   `{registration_id, guard, refresh_token}` — the exact B1 proof at
   [api_service.dart:2838-2850](file:///C:/Users/FAV-11/Documents/j_cloud_app/my_cloud_app/lib/services/api_service.dart#L2838-L2850)
   → [online_backend.py:1242](online_backend.py#L1242) → [jcloud_push_b1.py:132-172](jcloud_push_b1.py#L132-L172).
   It returns the live code **once**, consuming it on read.
4. The user confirms as today.

Cost: one migration (widen `outbox_kind_check`, as 0017 already did once),
`enqueue_event` reuse with a unique `source_ref` per request, one new endpoint,
one phone line. It only reaches accounts with a live phone session — so it is a
*replacement for email among app users*, not a universal reset path. Keep it
alongside, not instead of, the Resend branch.

### B. SMTP with a mailbox you already own (no domain needed)

`SMTP_HOST/PORT/USER/PASS/FROM`, a new ~60-line queue-and-retry path. Cheapest to
write, but: no code path exists today (zero `smtplib` matches); FastAPI Cloud
egress on 465/587 is **unverified** (page timeout 180 s vs SMTP's needs; SMTP over
one connection cannot exceed one request); Google/Microsoft terms do not cover
automated product mail; deliverability from `@gmail.com` is Gmail-good and
elsewhere mediocre with no SPF alignment; and it moves the third party rather than
removing it. Viable only as a stopgap, and only if egress is proven first.

### C. Return the code in the HTTP response

No delivery at all — but it turns a reset code into a "reset anybody" primitive
for anyone who knows an address. Dead on arrival outside a dev-only flag, and even
then it must be unreachable in production.

### D. Authenticated change-password for signed-in users — **recommended alongside A**

Does not exist today (only `/password-reset/*`). Most "I forgot my password"
traffic is from signed-in users.
`POST /api/v1/auth/password/change {current_password, new_password}` with
`get_current_user`, Argon2 re-hash. No delivery problem at all, no domain, no
provider. It is the highest value-per-line change here and shrinks the delivery
problem to the genuinely locked-out minority.

### E. Device-proved reset (no delivery at all)

`jcloud_recovery` already has a step-based, hashed-secret, ticket pattern
([migrations/versions/0014_recovery_attempts.py](migrations/versions/0014_recovery_attempts.py)).
A challenge-response signed by a device key provisioned while logged in would be
the most private answer: no email, no third party, no code. Largest build, and
useless to a user who never registered a device. Right long-term answer, wrong
first step.

### F. Manual owner-assisted reset

You reset it by hand. No code, no provider, scales to zero. Not a software
design; also puts a human in possession of accounts.

## §4 Recommendation

1. **Option D** first — change-password for signed-in users. Removes the delivery
   problem from most cases, with no dependency on Resend, FCM or a domain.
2. **Option A** second — `password_reset` push delivery, and confirm the
   `wake_due()` cron schedule exists, since a missing schedule makes it silently
   fail (the push is never sent and the request still answers 202).
3. **Option B** only if you want SMTP before FCM delivery lands, and only after
   proving FastAPI Cloud egress with a real connect test.

Option C and F are not recommended.

## §5 Risks and limits (must be carried in any design document)

- **Account-existence oracle.** With no phone registered, or with the dispatcher
  not firing, the endpoint must still answer the identical 202 constant message.
  The silent-rot problem of today becomes a silent-no-push problem; it is
  operationally invisible, so it needs at least a server-side counter you can see.
- **Migration 0020 is owner-applied** (`jcloud_migrate.ps1`) and is **not applied
  here**. Outbox kinds are constrained by `outbox_kind_check`
  ([0017_widen_outbox_event_kinds.py:9](migrations/versions/0017_widen_outbox_event_kinds.py#L9));
  `server.py:770-795` declares the outbox tables UNLOGGED, which is out-of-sync
  with the migration and needs a deliberate decision either way.
- **The phone half lives outside this repo**
  (AGENTS.md §3b: `my_cloud_app`) — a Flutter change, build and install, which
  cannot be verified from this workspace.
- **What I could not verify here:** real FCM send, real Resend send, the live cron
  schedule, live env values, and FastAPI Cloud SMTP egress.

## §6 Verification plan (all runnable here, offline)

`test_password_reset.py` imports `online_backend` and calls endpoints directly
with faked connections. New cases: (a) request with no registered phone still
returns the identical 202 message; (b) two rapid requests leave exactly one live
code; (c) `enqueue_event` for `password_reset` yields a unique `source_ref` per
request; (d) `GET /password-reset/mine` with a stale refresh token returns
`ConfirmResult.INVALID_CODE`, never a code; (e) migration 0020 keeps RLS disabled
on `jcloud_password_reset.codes`, matching
[test_recovery_migration_contract.py:714-723](test_recovery_migration_contract.py#L714-L723)
and `0019:61,76-82,159-162`.