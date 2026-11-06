# J-Cloud — Seven-Day Full-Access Trial
## Stage 5/6 — Implementation Complete, Rollout Report

> **Superseded in one respect.** The trial is no longer started automatically
> at registration. New accounts receive `trial_eligible = TRUE` (migration
> `0011`) and activate the seven-day trial explicitly, after email
> verification, through `POST /api/v1/subscriptions/trial/activate`. The
> trial metadata, resolution order, expiry and downgrade behaviour described
> below are unchanged. See `EMAIL_VERIFICATION_ROLLOUT.md` for the current
> rollout procedure.

**Status:** implemented on disk, unit-tested, analyzer-clean.
**Not deployed.** Migration `0010` has not been applied to any database, and no backend
code has been released.

**Approved design:** Option B — the access tier stays `Premium` while the trial is
active, with the trial tracked in its own columns and reported as `is_trial`.

Approved decisions as implemented:

| # | Decision | Where it lives |
| --- | --- | --- |
| 1 | Access tier `Premium` during trial, separate trial metadata | `_plan_from_row` returns `Premium` + `is_trial=True` |
| 2 | Unlimited registered laptops during the trial | Trial resolves to `Premium`, so the Basic one-laptop limit never applies |
| 3 | Premium bought during trial = existing 30-days-from-payment rule, no stacking/deferral | `_apply_paystack_entitlement` untouched; trial columns never read by the payment path |
| 4 | No extra email-verification gate for trial activation | `register_user` / `google_sign_in` unchanged apart from the subscription insert |

---

## 1. What changed

### 1.1 Database — `migrations/versions/0010_subscription_trial.py` (new)

- Adds `trial_started_at TIMESTAMP NULL` and `trial_expires_at TIMESTAMP NULL` to
  `public.subscriptions`.
- **No backfill.** Every existing row keeps `NULL`, so no account created before the
  rollout can ever acquire a trial.
- Guard block aborts if the table is missing or the columns already exist.
- `subscriptions_trial_window_check` allows both columns `NULL`, or both non-`NULL` with
  `trial_expires_at > trial_started_at`.
- No new index (rows are read by the existing `user_id UNIQUE`), no RLS change, no
  default, no `NOT NULL`.
- `downgrade()` drops the constraint and both columns.

### 1.2 Online backend — `online_backend.py`

New:

- `TRIAL_DURATION_DAYS = 7`.
- `_trial_is_active(trial_started_at, trial_expires_at, now=None)` — pure, server
  timestamps only.
- `_trial_days_remaining(trial_expires_at)` — ceil, clamped at 0.
- `_iso_or_none(value)` — JSON timestamp helper.
- `_insert_subscription_with_trial(cursor, user_id)` — the single new-account insert:

  ```sql
  INSERT INTO subscriptions (
      user_id, plan_name, status, trial_started_at, trial_expires_at
  )
  VALUES (
      %s, 'Locked', 'inactive',
      CURRENT_TIMESTAMP,
      CURRENT_TIMESTAMP + make_interval(days => %s)
  )
  ```

  It writes **no** payment column: `premium_active` stays `0`, `premium_reference`,
  `premium_started_at` and `premium_expires_at` stay `NULL`.
- `_subscription_status_payload(plan_result)` — the one serializer for the status
  endpoint.

Changed:

- `_plan_from_row` — resolution order is now paid Premium → active trial → Basic →
  Locked, and the result carries `is_trial`, `trial_started_at`, `trial_expires_at`,
  `trial_days_remaining`. `premium_expired` is still reported, not written.
- `get_subscription_status` — now uses the shared resolver and serializer instead of its
  own duplicate copy of the same branching, and adds the trial keys to the response.
  The lazy Premium downgrade write is unchanged (same columns, same commit).
- `register_user`, `google_sign_in` — both call `_insert_subscription_with_trial` inside
  the existing account-creation transaction. These remain the only two creation paths.
- `usage_status`, `consume_usage`, `register_device`, `reactivate_device` — their
  subscription `SELECT`s include the two new columns, because they all feed
  `_plan_from_row`.
- `_relay_user_is_premium` — returns true for paid Premium (unchanged rule) **or** an
  active trial. `plan_name` is still never trusted.
- `relay_session_entitlement` — the "no longer entitled" predicate now keeps sessions
  whose owner is in a paid term **or** an active trial, so the relay poller stops
  terminating trial sessions and still terminates them after expiry.

Untouched: prices (`BASIC_PRICE_NGN`, `PREMIUM_PRICE_NGN`), plan catalogue, Paystack
initialize/verify/webhook, `_apply_paystack_entitlement`, reference uniqueness,
JWT/refresh rotation, device revocation, relay tokens/protocol, laptop server
(`server.py`, `relay_client.py`), and the whole `relay_r5` package.

Why the laptop needs no change: it already treats a fresh `Premium` + `active` status as
full access, so the trial inherits LAN, Quick Tunnel, relay, video preview and cloud
export exactly as a paying Premium user, and loses them the moment the resolver stops
returning Premium.

### 1.3 Flutter app

- `lib/services/api_service.dart` — parses `is_trial`, `trial_expires_at`,
  `trial_days_remaining` from `/api/v1/subscriptions/status`, keeps them in memory and in
  prefs, exposes `subscriptionIsTrial`, `subscriptionTrialExpiresAt`,
  `subscriptionTrialDaysRemaining`, and clears all three on logout.
- `lib/screens/subscription_screen.dart` — trial is a fourth display state, checked
  before paid Premium. Adds a "FREE TRIAL" card with days remaining, end date and what
  happens at expiry, plus the Basic and Premium purchase cards. The paid-Premium card is
  suppressed while `is_trial` is true so the screen cannot imply a payment exists.
  Existing Locked/Basic/Premium layouts are unchanged.
- `lib/screens/settings_tab.dart` — badge reads `Premium (Trial)` while `is_trial` is
  true; otherwise it still reads `plan` (falling back to `plan_name`).

### 1.4 Enforcement summary

| Surface | Trial active | Trial expired |
| --- | --- | --- |
| `/api/v1/subscriptions/status` | `Premium`, `active`, `is_trial: true` | `Basic` if owned, else `Locked`; `is_trial: false` |
| Laptop `require_subscription_access` | allowed (LAN and remote) | local/LAN 403 unless Basic; remote 403 |
| Laptop `require_premium_access` (folder create, video, cloud export) | allowed | 403/402 |
| Usage counters | Premium path: no Basic counters | normal Basic/Locked rules |
| Relay session create / token / validate | allowed | rejected |
| Relay entitlement poller | session kept | session closed as `unauthorized` |
| Device registration | no laptop limit | Basic limit (1 active laptop) applies |
| Files on the laptop | untouched | untouched |

Expiry is evaluated on the backend from `trial_expires_at` on every read. No client
clock, stored plan label or cached timestamp can extend it. Expiring a trial performs no
write and deletes nothing, so downloaded, uploaded and locally held files are preserved.

---

## 2. Deployment order

1. **Back up + inspect.** `jcloud_migrate.ps1` already backs up and asks for `YES`.
   Run `preview` first to see the exact SQL:

   ```
   powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 preview
   ```

2. **Apply the migration** (session pooler on 5432 only):

   ```
   powershell -NoProfile -ExecutionPolicy Bypass -File .\jcloud_migrate.ps1 upgrade
   ```

   This must happen **before** the new backend code is live: the new code reads the two
   columns on login, status, usage, device and relay paths. Old code ignores them, so the
   reverse order is what produces errors, not this one.

3. **Deploy `online_backend.py`.**
4. **Ship the Flutter build.** Until the app is updated, trial users simply see the old
   Premium screen with no countdown; no server behaviour depends on the app version.
5. **No laptop or relay release is required.**

### Rollback

1. Revert `online_backend.py` first (old code never references the trial columns).
2. Then `.\jcloud_migrate.ps1 downgrade-one` to drop the constraint and columns.

Dropping the columns loses trial history only: `basic_owned`, `premium_active` and
`premium_expires_at` are untouched, so paid Basic and Premium accounts are unaffected.
Trial users fall back to Locked.

---

## 3. Verification actually run

| Check | Command | Result |
| --- | --- | --- |
| Backend unit tests | `venv\Scripts\python.exe -m unittest test_trial_entitlement -v` | **18 passed** |
| Python syntax | `venv\Scripts\python.exe -m py_compile online_backend.py test_trial_entitlement.py` | passed |
| Migration chain / single head | `alembic heads` | `0010 (head)` |
| Migration SQL generation | `alembic upgrade 0009:0010 --sql` | guarded `DO` block, both `ADD COLUMN`s, `CHECK` constraint and `alembic_version` bump emitted; no connection made |
| Flutter analyzer | `flutter analyze` | **No issues found** |
| Flutter tests | `flutter test` | **23 passed** |

`test_trial_entitlement.py` (new) covers: no row; paid Premium; paid Premium hides an
active trial; active trial metadata and day count; trial + Basic; expiry boundary at
`expires_at`; expired trial → Basic; expired trial → Locked; half-written window ignored;
expired paid Premium + live trial; status payload keys and JSON timestamp types; relay
helper for paid, trial, expired trial and missing row; the insert statement's columns,
`make_interval` window and absence of paid fields; the seven-day constant; day rounding
at +1 h, +7 d and −1 s.

### Not verified here, and why

- **The migration was not applied to a live PostgreSQL.** This machine has the
  PostgreSQL 17 client tools only (`initdb` fails: `share/postgres.bki` is missing),
  no `docker`, and the local server is not running. Alembic's offline generator proves
  the revision chain and the exact DDL, but only a real server can prove the constraint
  and column types behave. Run step 2 above on staging first.
- **No staging end-to-end run.** Registration → status → LAN/tunnel/relay file
  operations → forced expiry → Basic/Premium purchase were not exercised against a
  running backend, laptop and relay. The unit tests cover the decision logic, not the
  HTTP and relay transports.
- **No Paystack sandbox charge.** The payment path was deliberately not modified, so
  this is regression risk only.

---

## 4. Staging acceptance checklist

Run after `upgrade`, before production.

1. Immediately after the migration:
   `SELECT count(*) FROM subscriptions WHERE trial_started_at IS NOT NULL;` → `0`.
2. Existing fixtures still resolve: a Basic account → `Basic`; an unexpired Premium
   account → `Premium`; a Locked account → `Locked`; all with `is_trial: false`.
3. Register a new email account, then:
   ```sql
   SELECT user_id, plan_name, status, premium_active, premium_reference,
          trial_expires_at - trial_started_at AS window
   FROM subscriptions WHERE user_id = <id>;
   ```
   Expect `plan_name = 'Locked'`, `status = 'inactive'`, `premium_active = 0`,
   `premium_reference IS NULL`, `window = '7 days'`.
   `GET /api/v1/subscriptions/status` → `plan: Premium`, `is_trial: true`,
   `trial_days_remaining: 7`.
4. New Google account: same assertions (second and last creation path).
5. Log out, log in, reinstall the app, re-pair the laptop: trial timestamps unchanged.
6. During the trial: browse/download/upload/rename/delete over LAN, over Quick Tunnel and
   over relay; create a folder; preview a video; export to Google Drive/OneDrive; register
   a second laptop (must succeed); confirm upload/download counters do not move.
7. Relay: create session, mint token, validate — all succeed; confirm
   `/api/v1/relay/session-entitlement` does not list the session.
8. Force expiry on the test account only:
   ```sql
   UPDATE subscriptions
   SET trial_started_at = CURRENT_TIMESTAMP - INTERVAL '8 days',
       trial_expires_at = CURRENT_TIMESTAMP - INTERVAL '1 day'
   WHERE user_id = <id>;
   ```
   Then: status → `Locked`; LAN file ops → 403; remote (tunnel/relay) → 403 with the
   Premium message; folder create/video/cloud export → 403/402; relay session appears in
   the next entitlement poll and closes as `unauthorized`; a new token cannot be minted.
   Laptop files and local DB rows must be unchanged.
9. Buy Basic on that account → `Basic`, `active`; buy Premium → `Premium`,
   `is_trial: false`, expiry ≈ now + 30 days, trial columns unchanged.
10. Buy Premium while still on an active trial → immediate paid Premium with
    `is_trial: false` and 30 days from payment (decision 3); confirm no second term is
    added by a duplicate webhook.

---

## 5. Known limitations and follow-ups

- **Trial farming is still possible.** Email verification exists (`users.email_verified_at`)
  but is not required to log in, so disposable addresses can create repeated trials.
  Explicitly out of scope per approved decision 4.
- **No trial-ending notification.** The relay closes sessions at expiry and the app shows
  Locked, but nothing warns the user beforehand. Not part of this specification.
- **Up to ~5 minutes of LAN grace after expiry.** The laptop caches the subscription
  status for 300 s for local/LAN checks; remote checks are always fresh and the relay
  poller closes within one interval. This is pre-existing cache behaviour, not new.
- **The laptop UI cannot say "Trial".** It sees the `Premium` access tier by design; only
  the phone distinguishes trial from paid.
- **`plan_name` may read `Premium` while `premium_active = 0`** for an account whose paid
  term expired during an active trial. It is a display label only; authorization reads
  `premium_active` / `premium_expires_at` / the trial columns.
- **`MIGRATIONS.txt` is already stale** (its list stops at `0002`), so `0010` was not
  appended to that list. Alembic's own history is authoritative.
- `online_backend_diff.txt` and `TRIAL_AUDIT.md` are pre-existing audit artifacts and were
  left as they were.

---

## 6. Change inventory

| File | State |
| --- | --- |
| `migrations/versions/0010_subscription_trial.py` | new, untracked |
| `test_trial_entitlement.py` | new, untracked |
| `online_backend.py` | modified (+223 / −123; the deletions are the resolver duplication removed from `get_subscription_status`) |
| `lib/services/api_service.dart` | modified (+64) |
| `lib/screens/subscription_screen.dart` | modified (+181 / −7) |
| `lib/screens/settings_tab.dart` | modified (+6) |
| `TRIAL_ROLLOUT.md` | new (this file) |

Nothing has been staged, committed, pushed, deployed or applied to a database.
