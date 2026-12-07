# Fix design — phone times out on `/api/v1/system/pair` while the laptop is still working

Status: **design only, not implemented.** AGENTS.md §2 requires the owner's
go-ahead before code changes. This document is the report.

Date: 2026-12-05

---

## 0. The interview, in one page (what was actually verified)

1. **What the finding claims, and is the mechanism named correctly?**
   Yes. Verified against source, not memory:
   - The phone's pairing POST is
     [`api_service.dart:5011`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5011) —
     `.timeout(const Duration(seconds: 20))` on `POST {base}/api/v1/system/pair`.
   - The handler it calls is `pair_device` at
     [`server.py:7812`](server.py#L7812), whose route is `/api/v1/system/pair`.
   - On any exception the phone sets `lastPairError = _pairUnreachableError`
     ([`api_service.dart:5125-5128`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5125)),
     which is the string the user has been seeing.
   - On success the handler commits the pairing itself, on the laptop, and
     *then* replies — `save_active_pairing()` at
     [`server.py:8068`](server.py#L8068) (and the read-back verification at
     8069-8087), the resume twin at [`server.py:8431`](server.py#L8431).

2. **Who calls this, and what breaks if its signature or behaviour changes?**
   Nothing on the laptop side changes signature. Only two numbers/messages are
   in scope: the phone's POST timeout, and how the phone reports an abort.
   No test references the timeout constant (grep for
   `Duration(seconds: 20)` hits call sites only, no assertions on pairing
   duration). `test_require_auth_failures.py`,
   `test_pairing_recovery.py`, `test_pairing_identity.py` drive endpoints
   directly with faked connections, so they do not observe the phone's client
   timeout at all.

3. **Which trust domain?** Client-facing (`get_current_user`). The phone is
   the untrusted party here: the fix must not let a phone abort make the
   laptop's state ambiguous, and must not make the laptop's own failure paths
   (503 `online_unreachable`, 409 `pairing_in_progress`) look like success.

4. **Smallest change that removes the harm?** See §2. One constant, plus a
   distinguishing message so a timeout is never reported as "could not reach
   your laptop" when the laptop demonstrably answered a *previous* hop.

5. **Does the design work end to end?** Walked in §3. It depends on one
   assumption — that the laptop's slow step is bounded — which §2 measures.

6. **What this working copy cannot do.** No access to the phone's Dart logs
   beyond what `flutter run`/logcat print; no ability to change the latency of
   `j-cloud-online.fastapicloud.dev`; no production database. Every timing
   number below comes from this laptop's own log and the phone's own logcat.

7. **What verifies it, and can it run here?** §4. The suite exists
   (`test_pairing_recovery.py`, `test_pairing_identity.py`,
   `test_require_auth_failures.py` — no DB, no network, endpoints called
   directly with faked connections). The *pairing-message* test does not exist
   yet and is listed as new work in §4.

---

## 1. Evidence (live capture, 2026-12-05 21:51:14 – 21:52:18)

Debug build on the phone (pid 27983, `ZPSW8LAULVFEEAO7`), `AppLog` active
(`enabled = kDebugMode`, [app_log.dart:67](../j_cloud_app/my_cloud_app/lib/utils/app_log.dart#L67)),
plus the laptop server log. One pairing attempt.

**Laptop log — the whole `/system/pair` call, start to finish:**

```
21:51:14,060  Check-code pairing started from 10.205.177.62.
21:51:24,435  Check-code pairing: an older request was replaced.
21:51:24,441  Check-code pairing started from 10.205.177.62.
21:51:35,581  Valid check code submitted; pairing session claimed.   <- POST /system/pair begins
21:51:43,947  REGISTERING ONLINE: tunnel_url=https://fortune-entering-rachel-markets.trycloudflare.com
21:51:46,640  Successfully registered device 'DESKTOP-D20BPCT' (laptop-afa2e6ff)
21:52:05,523  Active pairing saved: local user_id=6, online id=24.     <- committed
21:52:08,224  Online user token saved successfully.
21:52:18,311  Online refresh token saved successfully.                <- POST /system/pair ends
```

Elapsed server-side: **21:51:35.581 → 21:52:18.311 = 42.7 seconds**, and it
succeeded. Note the two long internal gaps: 8.4s before `REGISTERING ONLINE`
(that is `get_online_user(pair_req.user_token)` at
[`server.py:7884`](server.py#L7884), an outbound call to the account backend
with the phone's token), and 18.9s between registration completing and
`Active pairing saved`. Those two steps are not separately logged, so I
cannot name which single call inside them is slow without instrumenting —
that is stated as a limitation, not assumed away.

**Phone log — what the phone saw:**

```
(no line at all)
```

The success path prints `PAIR STATUS: ${res.statusCode}` in debug mode at
[`api_service.dart:5006`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5006).
**That line never appeared.** No `AppLog.e('ApiService', 'Secure pairing
failed', ...)` line appeared either, because `developer.log` output does not
reach logcat in this build (the same silence was observed for every other
`AppLog` call, including `AppLog.http` on subscription calls, while plain
`print`s come through fine) — so the exception object is still not in the log.
The absence of `PAIR STATUS` is the decisive fact: the phone's request never
received an HTTP response. Its 20s budget expired at ~21:51:55, while the
laptop was between "registered device" and "Active pairing saved".

**Phone state after the abort, read from its own retry loop:**

```
Local address: null
Remote address: https://fortune-entering-rachel-markets.trycloudflare.com
Local token exists: false
Online token exists: true
MY CLOUD: Still offline. Will retry in 60s.
```

Consistent with `_writeSecure(_secureLocalToken, ...)` and `_saveLocalAddress(base)`
(both at [`api_service.dart:5062-5066`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5062),
i.e. *after* the response) never running, and with `_pairUnreachableError`
being set instead.

**Conclusion.** The failure is not the network, not the tunnel, not DNS, and
not the account backend this time. The phone aborts its own request 20s in;
the laptop needs 42.7s and finishes correctly anyway. Both sides then disagree:
the laptop believes it is paired (`paired: true`, `local_pairing_record_exists:
true`, `lan_tls_available: true` — read back from the running server after the
attempt), while the phone has no local address and no local token and shows
"could not reach your laptop, make sure my cloud server is running".

This is reproducible on demand: every successful pairing in the last hour took
42.7s, 43.2s or 19s server-side against a 20s client budget.

---

## 2. The design

**Change 1 — give the pairing POST a budget that clears the work it bounds.**
Raise the `/api/v1/system/pair` client timeout from 20s to 60s at
[`api_service.dart:5011`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5011).

Why 60s and not 20s: the phone already carries a documented precedent for
exactly this reasoning. `_recoveryTimeout` is 30s at
[`api_service.dart:5163`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5163),
and the comment above it states the rule: a cut-off is an *unknown outcome*,
not a failure, so the bound must clear the work it bounds rather than interrupt
it. `/system/pair` bounds strictly more work than a recovery claim — a token
refresh against the account backend, a device registration against the account
backend, a tunnel-URL fetch, local user resolution, session cleanup and two
token stores. Measured worst case here is 42.7s. 60s is 1.4x that and keeps
the phone wait bounded; 20s is *half* of it.

Naming: introduce a named constant next to `_recoveryTimeout`
(`_pairingSubmitTimeout = Duration(seconds: 60)`) rather than a bare literal,
so the next person can see the same reasoning the recovery timeout documents.

**Change 2 — stop reporting an abort as the wrong sentence.** When the POST
times out, `_pairUnreachableError` is set unconditionally
([`api_service.dart:5125`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5125)).
That string says "could not reach your laptop", which is a claim about the
network that this capture disproves: the phone reached the laptop's `/pair/start`
twenty seconds earlier over the same pinned connection, and the laptop went on
to answer `/system/pair` correctly. Distinguish the timeout from a genuine
`SocketException`/`TLSException` and show the laptop "is still finishing
pairing" wording instead, so the user's next action is "wait" rather than
"check your Wi-Fi". No state claim is made by either message — both remain
`return false` with `lastPairNeedsRestart` untouched.

**Why this does not weaken security.** It lengthens how long a phone waits for
one authenticated, certificate-pinned, LAN-only endpoint to answer. It does not
relax the pin ([`LaptopTrust.clientPinnedTo(fingerprint)`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#4990)),
does not widen any trust check, does not touch `get_current_user`,
`_require_relay_secret`, `RELAY_SERVER_SECRET`, or any migration. The 503
`online_unreachable` path and the 409 `pairing_in_progress` path are unchanged
and now actually reach the phone as HTTP replies instead of being masked as a
network error. The one risk created is that a phone can hold a pairing session
open longer — which `/pair/start`'s session TTL and the `pairing_in_progress`
busy state already bound on the laptop side.

**Rejected alternative (larger, not needed now):** make the laptop fast —
split `/system/pair` into a claim step (fast, returns the ticket) and a commit
step, or move registration off the phone's critical path. That is the
architecturally better answer and would also fix the resume flow
([`server.py:8364`](server.py#L8364)) which bounds the same work at 30s. It
costs a protocol change across both clients, a new recovery step, and a
migration-grade state machine review. It is out of scope for "pairing keeps
failing on my phone" and can follow once the timeout change has a clean
re-test.

> **Correction (Dec 5, 2026).** This sentence claimed the resume flow
> "bounds the same work at 30s". That is wrong, and it is what prompted the
> second request against this design. See §6. Second rejected option: retry the POST on timeout — rejected because
the phone cannot know whether the laptop committed, so a blind retry is exactly
the unknown-outcome pattern the recovery timeout comment forbids.

---

## 3. End-to-end walk of the fixed flow

1. Phone taps Start pairing → `/pair/start` over the pinned LAN connection →
   200, session id. Unchanged.
2. Phone submits the code → `POST /api/v1/system/pair`, budget now 60s.
3. Laptop refreshes the online token (8.4s), registers the device (2.7s),
   resolves the local user, cleans sessions, commits `save_active_pairing`
   (18.9s), stores the user and refresh tokens (9.1s) → 42.7s total.
4. Laptop replies 200 with `local_token`; the phone's 60s budget has ~17s left,
   so `PAIR STATUS: 200` prints and the success branch runs:
   `LaptopTrust.savePin`, `_writeSecure(_secureLocalToken)`,
   `_saveLocalAddress(base)`, `_connectionMode = 'local'`, `HttpPool.invalidate()`.
5. If the laptop instead answers 503 `online_unreachable`, the phone now shows
   "The laptop couldn't reach My Cloud online. Check its internet connection
   and try again." verbatim from `detail` — the true cause, not a network lie.
6. If the laptop is genuinely gone, the 60s budget expires and the phone shows
   the new "still finishing" wording; `lastPairNeedsRestart` stays false, so no
   reactivation prompt and no blind retry.

---

## 4. Verification — what runs here, and what does not

Runs here, no DB / no network / no FastAPI startup, per AGENTS.md §7:

- `python -m pytest test_pairing_recovery.py test_pairing_identity.py test_require_auth_failures.py`
  — covers the `/system/pair` handlers, the refusal codes, and the pairing
  identity reconciliation. These call the endpoints directly with faked
  connections, so they will pass before and after and prove only that the
  handlers were not broken; they **cannot** prove the phone's timeout is gone.
- New, small, and worth adding if you approve: a unit test that drives
  `submitSecurePairingCode` against a fake `http.Client` that answers after
  `Duration(seconds: 42)` and asserts the call is *not* abandoned — i.e. that
  the client timeout constant exceeds the laptop's measured worst case. This is
  the only test that would actually fail before the change and pass after.

Does not run here: the real phone↔laptop pairing. It can only be re-tested by
you, on the phone, the same way this capture was taken.

Recorded limitation: `AppLog`/`developer.log` output does not reach logcat in
this build, so the phone's exception object is still not capturable. Change 2's
distinguishing of timeout vs socket error therefore cannot be verified from a
log either — it needs either the print site at
[`api_service.dart:5006`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5006)
to be duplicated in the catch, or an on-device run in DevTools. I have not
changed that in this design; flagging it as the reason the phone-side half of
this fix cannot be log-verified locally.

---

## 5. What I need from you

Approve, amend, or reject:

1. **Change 1** — `/api/v1/system/pair` client timeout 20s → 60s, named
   `_pairingSubmitTimeout`, with the reasoning comment.
2. **Change 2** — timeout gets its own message instead of
   `_pairUnreachableError`.
3. **New test** — the 42s late-response test above.If you would rather do the deeper fix now (Change 1's rejected alternative —
split claim/commit so registration leaves the phone's critical path), say so
and I will scope that instead; I have not started either.

---

## 6. Change 3 — the resume flow (requested; closed, no change made)

**The request:** "Apply the same unknown-outcome timeout treatment to the pairing
resume flow, which bounds the same work at 30s."

**Finding: the treatment is already in place, and the bound is not 30s.** No
edit was made to `api_service.dart` for this, because the source contradicts the
premise on both halves.

**Evidence against the source, not memory.
**

1. The laptop-side resume POST is bounded at **120s**, not 30s:
   [`api_service.dart:5571-5580`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5571)
   — `.timeout(const Duration(seconds: 120))`, with a comment that names the
   alternative explicitly: "120s, not 30s: this is not one call but the laptop's
   whole recovery chain … Cutting the phone off at 30s while the laptop is
   mid-chain would turn an unknown outcome into a reported failure after the
   old sessions were already revoked - the E-4 hazard."
2. The cut-off is already reported as an unknown outcome. The catch at
   [`api_service.dart:5645-5648`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5645)
   branches on the type: `TimeoutException` → `_pairResumeUnknownError`, anything
   else → `_pairUnreachableError`. `_pairResumeUnknownError`
   ([`api_service.dart:4716-4720`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L4716))
   is the unknown-outcome wording with the two settling observations ("if it now
   shows your files, Resume is done; if it still shows pairing, try Resume
   again. Nothing was repeated automatically."), and cites Decisions 22 and 23
   and E-4.
3. The 30s the request meant is `_recoveryTimeout`
   ([`api_service.dart:5206`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5206)),
   which bounds a *different* call: the account-side recovery claim, status and
   cancel calls via `_recoverySend`. That bound was raised from 10s to 30s for
   the 5s recovery-lock worst case (6.6-8.8s measured, PostgreSQL 17.12), not
   for the laptop's resume chain. That path carries the same treatment: a
   `TimeoutException` returns `FailureKind.unknown` with "not known whether the
   unfinished pairing is still open"
   ([`api_service.dart:5368-5382`](../j_cloud_app/my_cloud_app/lib/services/api_service.dart#L5368)).
   A 30s value here is the pre-existing, separately justified number, not a
   stale one.
4. This was already done once: the Resume bound 30s → 120s and
   `_pairResumeUnknownError` were both added in `4451637` (branch HEAD before
   this change's commit), recorded in
   [`SECURITY_REVIEW_MASTER_ROADMAP.md`](../SECURITY_REVIEW_MASTER_ROADMAP.md)
   §E-4 / the change-register entry at line 1315.

**Why I did not "apply" it anyway.** Re-raising an already-120s bound or adding a
duplicate `TimeoutException` branch would be churn that looks like a fix and
proves nothing; per AGENTS.md §1.1 and §3 the finding named the wrong mechanism,
so the fix it implies is not the fix that was needed. Nothing in this task
required touching the resume flow, so nothing was touched.

**What verifies it, and what it ran on.**
[`test/recovery_interrupted_pairing_test.dart`](../j_cloud_app/my_cloud_app/test/recovery_interrupted_pairing_test.dart)
already covers both branches of that catch, using `_SilentLaptopClient`
(TimeoutException) and `_UnreachableLaptopClient` (SocketException) through
`ApiService.setResumeClientForTesting`:

- line 224-230 — a laptop that never answers reports an unknown outcome
  (`expect(ApiService.lastPairError, contains('not known'))`);
- line 241-248 — an unreachable laptop still reports a failure
  (`isNot(contains('not known'))`).

Run here, no DB / no network / no FastAPI startup:

```
flutter test test/recovery_interrupted_pairing_test.dart test/secure_pairing_submit_timeout_test.dart
→ 14 tests, all passed (5 recovery + 9 submit-timeout), exit 0
```

**Register gap found, not closed by this task:** no test pins the resume budget
*value* (no reference to 120 or a resume-timeout constant exists under `test/`),
so nothing here fails if someone reintroduces 30s. The submit-side change added
exactly such a test (`the submit budget is at least the laptop's measured worst
case`); the resume side never got the equivalent. That is a genuine follow-up,
and it is the one piece of the original request that would have added anything.

**Not done here, and not claimed:** the real phone↔laptop Resume against real
hardware. These tests drive scripted clients through the Flutter test binding;
they prove the message distinction and that a late response is not abandoned,
not that Resume succeeds on your laptop.
