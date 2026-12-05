# F1 (D3) — transfer-history day-key migration: design

**Item:** `FEATURE_VERIFICATION_2026_12_04.md` F1 *PARTIAL (by design)* — "day-key grouping was
not built (D3 decision)". The owner asked for the day-key rewrite to be implemented after all.

**Requested:** implement the day-key retention migration for transfer history, with a one-time
rewrite of existing records and a backup step.

## 1. What the change claims, and the evidence it rests on

The claim is about the **storage key layout** of `TransferHistoryStore`, not about the UI.

| Claim | Evidence (source, current working copy) |
|---|---|
| History is grouped in one key per *month* | `lib/services/transfer_history_store.dart:238` `_prefix = 'transfer_history_v1_'`; `:275` `_monthKey(accountId, month)`; `:281` `_monthFor(DateTime)` returns `YYYY_MM`; `:425` `_scanMonths` accepts only `_isMonthKey` |
| A month key holds a JSON list of records | `:447` `_readMonth` decodes the list; `:470` writes `jsonEncode(records...)` |
| Retention compares month strings | `:286` `_cutoffMonth`, `:496` `if (month.compareTo(_cutoffMonth(now)) < 0) return`, `:558` `_pruneAccount` removes months older than the cutoff |
| Writes are serialized and never throw | `:253` `_serialized`, `:268` `_runWrites` swallows per-job errors |
| The account set is parsed from key endings | `:642` `_accountsIn` expects a 7-char month suffix |
| Clearing is suffix-aware | `:337` `_belongsToAccount` (`suffix == 'index' \|\| _isMonthKey(suffix)`) |
| App start sweeps history | `lib/main.dart:125` `unawaited(TransferHistoryStore.instance.pruneAllAccounts())` |

Target key layout after the change:

```
transfer_history_v1_<accountId>_index       {"v":1,"months":["2026_11_04", ...]}   (day keys)
transfer_history_v1_<accountId>_<YYYY_MM_DD> [record, ...]                          (one day per key)
```

## 2. Who calls this, and what breaks

Callers of the store, verified with `rg`:

- `lib/screens/transfers_screen.dart:163` `clearForAccount`
- `lib/screens/settings_tab.dart:37` clear-history button (the store is injected in tests)
- `lib/main.dart:125` `pruneAllAccounts()` at startup
- `test/transfer_history_store_test.dart` (local `_monthKey` / `_seedMonth` helpers and the
  `limits and retention` group)

No caller reads a month key directly; every read goes through `load()`, `clearForAccount()` or
`pruneAllAccounts()`. **Today a day key would be invisible to all three**, so the migration is not
just a writer change: `_accountsIn`, `_belongsToAccount`, `_readIndex`, `_scanMonths` and the
cutoff comparison must all learn the 10-character day suffix. That is the whole blast radius.
There are no other call sites (`rg` for `_monthKey|_monthFor|_isMonthKey` finds only this file).

## 3. Trust domain

Local-only app-private storage (`SharedPreferences`). No credential, no server, no relay path
changes. Nothing moves between trust domains; no auth check is weakened or relocated.

## 4. Smallest change that removes the harm

1. `_isDayKey` (`^\d{4}_(0[1-9]|1[0-2])_(0[1-9]|[12]\d|3[01])$`) and `_isMonthOrDayKey`.
2. `_dayFor(DateTime)` → `YYYY_MM_DD`; `_monthOf(String monthOrDay)` → first 7 chars, so cutoff
   comparison still works on day keys.
3. `recordTerminal` writes to the day key instead of the month key; its cutoff test compares
   `_monthOf(day)` with `_cutoffMonth(now)`.
4. `_accountsIn` and `_belongsToAccount` accept the 11-char day suffix; `_readIndex` accepts
   month-or-day values so a migrated index is not treated as corrupt on every launch.
5. `_pruneAccount` prunes on `_monthOf(month)` so an expired *day* is removed.
6. `migrateToDayKeys()`: one sweep, per account: for every month-shaped key that still holds
   records, re-group them by `_dayFor(record.sortTime)`, dedupe by id (newest `sortTime` wins),
   apply the same `_trim` cap per day, write the day keys, remove the month key, then
   `_updateIndex`. Returns whether anything was rewritten. Runs inside `_serialized`.
7. Backup: before the first rewrite of a run, read every month key value and write them verbatim
   to `transfer_history_v1_migration_backup` as `{"v":1,"months":{"<accountId>_<YYYY_MM>":<raw JSON>}}`.
   Only written when at least one month key is about to change (so a second run never overwrites
   the backup of the first).
8. Call it from `lib/main.dart` next to `pruneAllAccounts()`, so the sweep is once at app start.

**Why a backup of raw strings rather than parsed records:** the backup's job is to be exactly what
was on disk before the rewrite, byte for byte, so a recovery path can restore it without depending
on the record schema surviving a later change.

### Partial failure

If a day key write throws, that month key is **left in place** and the sweep continues; a later
launch retries that account. `_runWrites` already swallows a failing job, so a migration failure
can never break a transfer or the Transfers screen; the cost is that the month key simply survives
until the next run.

### Rejected larger options

- **Rewriting the record JSON** (adding a `day` field, or re-timestamping `recordedAt`): changes
  stored semantics and the dedupe/`sortTime` contract for no user-visible gain.
- **Two-phase with a schema version key** (`v2` prefix + keeping `v1` forever): a second layout
  to keep in every reader for nothing.
- **Deleting the backup once the sweep succeeds**: removes the only recovery artifact while giving
  up nothing in exchange; the retention prune deliberately does not touch the backup key.

## 5. Does it work end to end?

- Fresh install: no month keys exist → `migrateToDayKeys()` finds nothing, returns `false`,
  writes no backup, does nothing else.
- Existing user: month keys `acc_2026_11` with records from 3 Nov and 17 Nov → backup written
  with that raw list; keys `acc_2026_11_03` and `acc_2026_11_17` written with their records;
  `acc_2026_11` removed; index rewritten to the day keys. `load()` returns the same records as
  before, in the same order (they are merged and sorted by `sortTime`, not by key).
- Retention still works: a day key older than the 12-month cutoff is pruned by
  `pruneAllAccounts`/`recordTerminal` through `_monthOf`.
- Next launch: no month-shaped keys → no-op.

## 6. What this working copy cannot do

- No device/emulator run is performed **here**. The device log check for `iat_age_seconds` is a
  separate, already-reported item; this document does not touch it.
- Real installed-app SharedPreferences are not read or migrated by these tests: the tests use
  `SharedPreferences.setMockInitialValues`, which is how this suite already works.

## 7. Verification

`cd my_cloud_app && flutter test test/transfer_history_store_test.dart` covers, in the existing
suite's style (no DB, no network, endpoints/store called directly):

1. migration re-groups a month's records into day keys and removes the month key;
2. a record whose `sortTime` day differs from its siblings lands in that day's key;
3. duplicate ids collapse to the newest record;
4. the backup key holds each month's original raw JSON, and a second run does not overwrite it;
5. a second run is a no-op (returns `false`, no backup rewrite, day keys untouched);
6. an unreadable/invalid month key is skipped, not deleted (no data loss on a bad month);
7. retention prunes an expired **day** key and keeps the current month's day key;
8. `clearForAccount` still removes day keys and leaves other accounts alone;
9. `recordTerminal` writes to the day key after migration, so no month key is recreated.

`flutter analyze lib/services/transfer_history_store.dart lib/main.dart test/transfer_history_store_test.dart`
covers the type/compile level. Results are recorded in the run report below the code changes.