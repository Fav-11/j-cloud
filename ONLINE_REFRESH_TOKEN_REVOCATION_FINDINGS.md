# Online refresh-token revocations — investigation findings (2026-12-18)

Read-only investigation of the recurring laptop `401 Refresh token has been
revoked` events using the available local laptop log
(`C:\Users\FAV-11\AppData\Local\J-Cloud\logs\j_cloud_server.log`), the online
backend source in this workspace (`online_backend.py`), and the project
decision record (`SECURITY_REVIEW_MASTER_ROADMAP.md`). **No production
backend logs are available in this workspace** (the FastAPI Cloud CLI token
was already invalid on 2026-12-11, `staging/deploy_2026-12-11.log`; no
backend log file exists locally) and no production database/account was
accessed. Conclusions below distinguish confirmed local evidence from what
still needs backend logs.

## Events found in the laptop log

All `Online token refresh failed: 401 - {"detail":"Refresh token has been
revoked."}` occurrences:

| # | Date/time (local) | Preceding context | Outcome |
|---|---|---|---|
| 1 | 2026-11-19 07:39:04 | `ConnectionResetError(10054)` on `/auth/refresh` at 07:37:24 | Token deleted; no further log-visible recovery then |
| 2 | 2026-12-05 20:13:50 | Re-paired at 19:55, 19:57 and 20:01; token saved 20:01:19 | Token deleted; revocation check then disabled local device at 20:14:19; re-paired 20:31 |
| 3 | 2026-12-10 08:38:39 | Pairings at 07:43 and 07:45; token saved 07:45:04 | Local-renewal recovery at 08:54:08–10 |
| 4 | 2026-12-10 22:24:30 | Refresh timeouts/DNS failures at 22:18:17, 22:22:23, 22:23:49 | Token deleted; re-paired later (pair at 2026-12-11 09:44) |
| 5 | 2026-12-11 15:28:06 | Pairing completed 14:33:13 (token saved) | Token deleted; local-renewal recovered 17:57:55 |
| 6 | 2026-12-12 14:33:14 | Pairing completed 13:37:16 (token saved) | Token deleted; re-paired 2026-12-15 11:26 |
| 7 | 2026-12-18 00:15:08 | Pairings at 23:18:44 and 23:35:34 on Dec 17 (token saved 23:35:34) | Token deleted; local-renewal recovered 10:08:57–10:09:00 |

## Two distinct mechanisms

### A. Confirmed: lost refresh response followed by retry (events 1 and 4)

`online_backend.py` `/api/v1/auth/refresh` (`online_backend.py:5207-5285`)
rotates the presented refresh token inside one transaction: it marks the old
row `revoked=TRUE` and inserts a replacement (`:5258-5267`). If the reply is
lost on the network, the laptop keeps the old, already-spent token
(`server.py:7426-7558`); its next retry presents that row. The backend finds
the revoked row and returns `401 Refresh token has been revoked.`; when the
row has a `family_id`, it also revokes the rest of the family (`:5243-5250`).
In the two events above the laptop log shows the failed refresh immediately
before the 401:
- 2026-11-19: `ConnectionResetError(10054)` at 07:37:24 → 401 at 07:39:04.
- 2026-12-10: `Read timed out` at 22:18:17 and 22:22:23, then DNS failure at
  22:23:49 → 401 at 22:24:30.

This is the already-recorded, owner-approved **E-4 Option B accepted
limitation** (`SECURITY_REVIEW_MASTER_ROADMAP.md` §E-4, ~lines 1567-1573:
“Preserve the current fail-closed refresh reuse detection and family
revocation. No replay/recovery cache…”). It is also pinned by
`test_refresh_locking_contract.py::test_lost_success_response_ends_in_reuse_refusal_and_no_retry`.
It is not a new security defect.

### B. Confirmed symptom, mechanism needs backend logs: first refresh after pairing is already revoked

Events 2, 3, 5, 6 and 7 share a different pattern:
- a pairing finished and logged `Online refresh token saved successfully.`;
- **no** laptop refresh attempt succeeded between pairing and the 401;
- the 401 arrived on the first token refresh after pairing (40–56 minutes
  later, matching the phone-issued access token's hourly expiry; 12 minutes
  for event 2);
- there is **no** preceding `Could not reach Online Backend for token
  refresh` error near those 401s.

The saved token was obtained during pairing through
`/api/v1/auth/device-session` or the recovery step
`online_refresh_session_created` (`server.py:9021-9063`, `9358`; backend
`online_backend.py:6096-6149`, `10480-10589`). Backend-side revocation
writers are: refresh rotation (`:5264`), device-session (`:6117-6125`),
single/batch device revoke (`:6215`, `:6298`), password reset/password
change (`:4841`, `:5027-5058`), account deletion (`:5764`), and recovery
replacement compensation (`:10554`). No laptop-side token rotation or
`local-renewal` is logged between pairing and the 401 in these events, so
the token appears to have been revoked/consumed on the backend side after
pairing. Which writer did it cannot be identified without production backend
logs (e.g. the `Refresh token reuse detected for user_id=…` warning or
`Refresh session created for user_id=… device_id=…` entries).

Not every pairing shows this: the 2026-12-15 11:26:38 paired token refreshed
successfully at 12:24:37 and continued hourly. That points to a
session-specific race or an external/duplicate action rather than a
deterministic pairing failure.

Code-level hazard noted (not changed here): pairing's
`request_online_refresh_token` (`server.py:3616-3665`) and the pairing
recovery call are not wrapped in the shared `_online_refresh_lock`, while
`local_renewal` is (`server.py:5491-5540`). A background refresh response
racing a pairing/recovery token write could overwrite the newer token with a
spent one. The logs for the events above do not show a concurrent
`Online access token refreshed successfully` at those pairing times, so this
is an unproven hypothesis, not an established cause.

## What still requires online backend production logs

The backend warning `Refresh token reuse detected for user_id=…; revoked N
token(s) in family.` (logged on reuse of a revoked token) and the
`Refresh session created for user_id=… device_id=…` entries would separate
event class B into reuse vs. revoke/password/recovery. They were not
available in this working copy, so no stronger cause is claimed.

## Relation to the LAN offline fix

Independent of the backend cause, the LAN fix keeps LAN usable when the
laptop lacks an online token or cannot reach the backend, persists the last
verified device verdict (bounded by the new 7-day age cap), and adds the
`online_signin` flag so the phone triggers the existing `local-renewal`
recovery when internet is available. That reduces the user-visible impact of
both event classes without changing refresh reuse detection or family
revocation.
