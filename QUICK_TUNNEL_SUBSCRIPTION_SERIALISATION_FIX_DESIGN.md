# Quick Tunnel subscription serialisation — findings and fix design

Status: design + implementation in this working copy. Nothing is committed or
deployed. Owner review still applies to the copy and to any migration step
(there is none: this change touches no schema).

Scope: laptop (`server.py`) request-path entitlement gate only. No change to
`require_auth`, the `X-JCloud-Relay` marker, the online backend, the relay
server, E2E crypto, the usage counter or the phone app.

---

## 0. Self-interview (AGENTS.md §1)

### 0.1 What does the finding claim, and is the mechanism named correctly?

Claim: on the laptop, a **relayed** request (Quick Tunnel traffic tagged
`X-JCloud-Relay: 1`) can be made to wait on a *live* subscription fetch to the
Online Backend, and because the fetch is single-flighted and **only a
successful fetch writes the cache**, a failing backend makes every subsequent
relayed request repeat that fetch. Requests therefore serialise behind
`_subscription_fetch_lock`, one backend timeout each. During a Quick Tunnel
transfer (a resumable upload's chunks, a download retry, or a screen issuing
several requests at once) that queue is what the phone experiences as a stall.

Verified in source, not memory:

| Mechanism | Evidence |
| --- | --- |
| Cache holds only the verdict + `checked_at`; no attempt timestamp | `server.py:5652-5656` |
| Single-flight fetch lock, one global | `server.py:5667-5673` |
| Freshness test uses `checked_at` only | `server.py:5795` |
| Relay requests are exempt from the forced/remote check, but still call the *cached-or-fetch* path with no deadline | `server.py:6184-6210` |
| Download route gets a 12 s budget; every other route passes `deadline=None` | `server.py:6192-6205`, `test_download_preflight.py::test_other_routes_keep_the_unbounded_default` |
| On failure the function returns `cached_status()` **without writing `checked_at`** | `server.py:5866`, `5874-5881`, `5885`, `5898-5907`, `5902`, `5913`, `5958-5963` |
| Unbounded wait when `deadline is None` | `server.py:5806-5812` |

Probe (`.tooling/probe_subscription_serialisation.py`, run in this environment
with `venv/Scripts/python.exe`): verdict 301 s old, backend raises after 1 s,
5 concurrent relayed requests through `require_subscription_access`:

```
requests        : 5
backend fetches : 5
wall clock      : 5.01s
```

Five fetches, five seconds: one second per queued request, strictly serial. A
real 5 s backend timeout plus the token-refresh leg (`5789-5907`: 5 s + 10 s +
5 s) scales the same queue to tens of seconds.

### 0.2 Who calls this, and what breaks if it changes?

`get_online_subscription_status` callers:

| Caller | Line | Deadline | `force` |
| --- | --- | --- | --- |
| `require_subscription_access` | `6208` | 12 s on `/api/v1/files/download`, else None | no |
| `require_subscription_access` remote branch | `6215` | same | `force=True, fail_closed=True` |
| `require_premium_access` | `6259` | None | no |
| `consume_online_usage` | `6314` | caller's budget | no |
| `OnlineCacheWarmer._tick` | `6097` | None | `force=True` |
| `refresh_subscription_cache` | `6002` | None | `force=True` |

Tests that assert today's contract: `test_download_preflight.py` (deadline,
fail-closed with a spent budget, single-flight, account-change discard,
warmer), `test_require_auth_failures.py`, `test_trial_entitlement.py`,
`test_download_timing.py`, `test_download_resume.py`, `test_upload_resume.py`,
`test_tunnel_e2e.py`, `test_stream_e2e_routes.py`. The new suppression window
must not break `force=True` callers: `refresh_subscription_cache` is what makes
a trial activation visible immediately (`server.py:6175`), and the warmer is
the mechanism that keeps the cache 240 s fresh (`server.py:6019`).

Grep used: `grep -n "get_online_subscription_status" server.py test_*.py`.

### 0.3 Which trust domain?

`require_subscription_access` is client-facing (`Depends(require_auth)`).
Relay requests are loopback connections whose marker is injected by the
laptop's own relay bridge (`relay_client.py:1864-1870`), and the online backend
already refuses to *create* a relay session for a non-Premium account
(`online_backend.py:8398-8407`, `_relay_user_is_premium`) and revokes
unentitled sessions through `/api/v1/relay/session-entitlement`
(`online_backend.py:9330-9385`, service-domain `_require_relay_secret`).
The laptop gate is therefore the second enforcement point, and this change
stays inside it: it does not move the check, does not make relay traffic skip
the gate, and never grants access that the cached verdict does not already
grant.

### 0.4 Smallest change that removes the harm

1. **Remember the attempt, not only the success.** Add
   `_subscription_last_attempt_at`, written under the existing cache lock right
   before the backend call. If it is within `SUBSCRIPTION_FETCH_RETRY_SECONDS`
   (30 s), reuse the cached verdict instead of fetching again. A failed attempt
   now costs one timeout per 30 s, not one per request.
2. **Bound the wait for relayed requests that already have a verdict.** When the
   cache holds a verdict (`checked_at > 0`), a relayed request that is not the
   download route gets `RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS` (2 s) so
   its chunks cannot queue behind a slow-but-not-failed fetch. With no verdict
   at all it keeps the current unbounded wait: there is nothing to fall back
   on, and refusing immediately would deny a freshly paired, legitimately
   entitled phone.

Rejected larger options:

* **Cache the verdict for the whole relay session / bypass the gate for relay.**
  Moves a check from a stronger domain to a weaker one, and makes revocation
  depend on session teardown. Rejected.
* **Move the check off the request path into middleware that answers later.**
  Bytes could be sent before entitlement; violates the ordering that
  `RELAY_DOWNLOAD_REVERIFICATION.md` records as required.
* **Make the phone poll/renew entitlement.** Client change, new contract, and
  the phone half lives in another repo. Not needed for this harm.

### 0.5 Does the design work end to end?

Relayed upload chunk arrives → `require_auth` (local session, unchanged) →
`require_subscription_access` → relay marker set, path is not `/files/download`
→ a cached verdict exists → 2 s budget → `get_online_subscription_status` finds
the latest attempt inside 30 s (or a fresh `checked_at`) → returns the cached
plan/status immediately → chunk is written. If no verdict exists → current
behaviour: wait for the fetch; if it fails → `cached_status()` → `LOCKED` →
403 (fail closed, unchanged). Download keeps its 12 s shared budget; remote
non-relay traffic keeps `force=True, fail_closed=True` and still gets `LOCKED`
on any failure (`5790-5797` preserves that because `fail_closed` short-circuits
to LOCKED when the fetch did not happen).

### 0.6 What this working copy cannot do

No Online Backend, no relay server, no Quick Tunnel, no production data. The
probe and tests patch `requests`; they prove the laptop's decision logic and
call ordering, not end-to-end tunnel latency. `RELAY_SERVER_SECRET` is not
involved. No migration is needed (`alembic` head untouched).

### 0.7 What verifies it, and can it run here?

New suite `test_quick_tunnel_subscription_decisions.py` (unittest, no DB, no
network, no FastAPI startup — same pattern as `test_download_preflight.py`):

* a failed fetch suppresses the next fetch inside the retry window (1 call);
* a new fetch happens after the window elapses;
* a relayed non-download request with a verdict gets a 2 s budget and no
  `request.state.download_deadline`;
* a relayed request with no verdict keeps the unbounded wait;
* a spent budget with no verdict fails closed (`LOCKED` → 403);
* `force=True` still bypasses the suppression (trial activation path);
* the probe as a regression test: 5 concurrent relayed requests against a
  failing backend → exactly one fetch and bounded wall clock.

Regression run: `test_download_preflight.py`, `test_require_auth_failures.py`,
`test_trial_entitlement.py`, `test_tunnel_e2e.py`, `test_relay_mux_fairness.py`,
`test_recent_files_cache.py`, `test_s6_regression_fixes.py`.

---

## 1. Risk

* A verdict can now outlive `checked_at` by up to 30 s of *failed* attempts —
  exactly the window in which today's code already returns the same cached
  verdict after paying a timeout, so no access is granted that a completed
  failing fetch would have refused (fail-closed remote callers still get
  LOCKED).
* A 2 s relay budget can serve a stale verdict where a 3 s fetch would have
  returned LOCKED (downgrade during a transfer). Bounded by the existing 300 s
  cache window and the 30 s retry window; the online backend also revokes
  relay sessions at the service domain. Accepted, documented.
* No schema, no credential, no protocol change.

## 2. Verification log

Run in this working copy (`venv/Scripts/python.exe`), 2026-12-14.

Probe, `5` concurrent relayed requests, 301 s-old verdict, backend raising
after 1 s:

| | fetches | wall clock |
| --- | --- | --- |
| before | 5 | 5.01 s |
| after | 1 | 1.01 s |

New suite: `python -m unittest test_quick_tunnel_subscription_decisions -v`
→ **11 tests, OK** (failed-attempt window, retry after the window, fail-closed
remote on the suppressed path, `force`/trial-activation bypass, queued burst →
one fetch, bounded relay budget, unbounded no-verdict wait, fail-closed with no
verdict, cached verdict on a spent budget, non-relay default, reset clears the
window).

Regression run (exit 0, unchanged suites):
`test_download_preflight`, `test_require_auth_failures`, `test_trial_entitlement`,
`test_trial_activation`, `test_tunnel_e2e`, `test_relay_mux_fairness`,
`test_recent_files_cache`, `test_s6_regression_fixes`, `test_download_timing`,
`test_download_resume`, `test_upload_resume`, `test_stream_e2e_routes`,
`test_local_renewal` → **165 tests, OK**.

Not verified here: a real Quick Tunnel transfer, the Online Backend, the relay
server, production data. No migration, no deployment, no commit.

## 3. Files

* `server.py` — attempt stamp, retry window, queued-attempt reuse, relay budget.
* `test_quick_tunnel_subscription_decisions.py` — new suite.
* `.tooling/probe_subscription_serialisation.py` — before/after measurement.
