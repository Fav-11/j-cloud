# Stage 5 — `phone_sessions` lock-order findings (item 3)

Recorded 2026-12-09. This answers the question the owner asked with item 3:
**does the lock-order guard in `test_refresh_locking_contract.py` need a
`phone_sessions` writer registered?**

Answer: **no, not today.** No `phone_sessions` route writer can create the
inverse wait the guard exists to prevent, and every writer that *can* hold a
users-FK child-row lock already takes the parent-account lock first. The guard
is, however, **blind** to `phone_sessions`, so that state is maintained by a
proof rather than by a check. The hardening in §4 was implemented on
2026-12-09 after go-ahead (items 1→4): the guard no longer needs to name
`phone_sessions` at all, because it now rejects *any* unregistered
`refresh_tokens` write and any unregistered* device-row write,
`phone_sessions` included.

## 0. What was verified here, and what was not

Verified in this working copy, by reading source (no database, no server):

- `phone_sessions` is a `users`-FK child with `ON DELETE CASCADE`
  ([online_backend.py:997-1010](online_backend.py#L997-L1010)), i.e. exactly the
  hazard class the guard covers for `refresh_tokens` and `devices`.
- `revoked_tokens` has **no** foreign key to `users`
  ([online_backend.py:1111-1117](online_backend.py#L1111-L1117)). The baseline
  migration `0001` is a stamp that changes nothing
  ([migrations/versions/0001_baseline.py](migrations/versions/0001_baseline.py)),
  and no later migration adds that constraint, so the startup DDL is the
  authoritative definition. This matters below: it is why `logout`'s
  `revoke_jti` cannot wait on the `users` row.
- Every `phone_sessions` writer, listed in §2.
- The guard's actual scope, in §3.

Not verified here (recorded so it is not mistaken for a pass): real lock
contention, FK trigger behaviour, deadlock detection, isolation — no PostgreSQL
instance, no disposable cluster. The suites are SQL/AST contracts plus mocked
handlers. The wider enumeration of the *other* `users`-FK child tables still
owed under [RECOVERY_IMPLEMENTATION_PLAN.md:411](RECOVERY_IMPLEMENTATION_PLAN.md#L411)
is **not** closed by this document; see §5.

## 1. The mechanism, named exactly (AGENTS.md §1.1)

- The guard is `unprotected_mutations()` in
  [test_refresh_locking_contract.py:55](test_refresh_locking_contract.py#L55).
  It parses `online_backend.py` with `ast`, and for every function whose source
  matches `INSERT INTO|UPDATE|DELETE FROM (public\.)?refresh_tokens`
  (line 22) or the same against `devices` (line 27), it requires the function to
  be listed in `LOCKED_WRITERS` (lines 31-41) and to contain the required lock
  helper **before** the first matching write.
- It is an AST/text contract, not a runtime check: no database is touched.
- `phone_sessions` appears nowhere in those regexes, so a `phone_sessions`
  writer is invisible to it — that is the blind spot, and it is the whole
  question.

## 2. Enumeration of every `phone_sessions` writer

The inverse wait needs two things: a transaction that **holds** a users-FK
child-row lock, and then **waits** for the `users` row (or for another child row
the deletion cascades through). Account deletion takes `users ... FOR UPDATE`
first and then the children
([online_backend.py:1672-1690](online_backend.py#L1672-L1690),
[delete_account](online_backend.py#L5127)), so the parent-first order is what
breaks the cycle. Each writer below is judged against that.

| # | Writer | Takes the parent lock first? | Proof / risk |
|---|---|---|---|
| 1 |  `create_phone_refresh_token` [online_backend.py:1715](online_backend.py#L1715) | n/a — own transaction, one statement | Opens its own `get_db()` and runs a single `INSERT INTO phone_sessions` ([1724](online_backend.py#L1724)). The only lock it acquires beyond its own new row is the FK insert trigger's implicit `SELECT ... FOR KEY SHARE` on `users`, taken *inside that same INSERT statement*. It holds no pre-existing child-row lock, and the row it inserts is uncommitted and invisible to the deletion's cascade, so deletion can never be waiting for it. All three callers ([3244](online_backend.py#L3244), [3387](online_backend.py#L3387), [3639](online_backend.py#L3639)) call it after the earlier `conn.commit()`, i.e. with no open transaction holding locks. **No inverse wait.** |
| 2 | `phone_refresh` [online_backend.py:4795](online_backend.py#L4795) | **Yes** | Reads the account with an *unlocked* `SELECT` (4809, and its fallback at 4814) so no child lock is held, then `_lock_user_key_share(cursor, identity["user_id"])` at [4818](online_backend.py#L4818), and only then the locked re-read `SELECT ... FROM phone_sessions ... FOR UPDATE` ([4820](online_backend.py#L4820)), the single-row `UPDATE` (4839) and `_issue_rotated_refresh_token` (4841). Already covered by an existing contract test (`test_phone_refresh_rotation_preserves_response_and_lock_order`, which asserts the `FOR KEY SHARE` precedes the `FOR UPDATE`). |
| 3 | `logout` [online_backend.py:4928](online_backend.py#L4928) | n/a — nothing is waited on | `UPDATE phone_sessions SET revoked = TRUE WHERE token_hash=%s AND user_id=%s AND revoked=FALSE` ([4960](online_backend.py#L4960)). The update does not touch `user_id`, so no FK re-check runs and no `users` lock is requested. What follows is `revoke_jti` ([4986](online_backend.py#L4986)) → `INSERT INTO revoked_tokens`, and `revoked_tokens` has no FK to `users` (§0). So this transaction holds a child-row lock and waits for nothing the deletion holds. **No inverse wait.** |
| 4 | `logout_all` [online_backend.py:5049](online_backend.py#L5049) | n/a — same reasoning | `UPDATE phone_sessions SET revoked = TRUE WHERE user_id=%s` ([5060](online_backend.py#L5060)) then `DELETE FROM revoked_tokens WHERE expires_at < %s` ([5079](online_backend.py#L5079)); same FK argument as #3. |
| 5 | `password_reset_confirm` [online_backend.py:4246](online_backend.py#L4246) | **Yes** — the item-1 fix | Reads the code row with a plain `SELECT` (no `FOR UPDATE`), then takes `_lock_user_key_share(cursor, user["id"])` at [4324](online_backend.py#L4324) **before** every child-row write: `UPDATE refresh_tokens` ([4426](online_backend.py#L4426)) and `UPDATE phone_sessions` ([4435](online_backend.py#L4435)). Registered on `LOCKED_WRITERS` as item 1 and covered by the new SQL-order assertion in `test_password_reset.py` (`test_the_account_lock_precedes_every_child_row_write`). |
| 6 | `jcloud_push_b1.py` `phone()` [jcloud_push_b1.py:141](jcloud_push_b1.py#L141) | **Yes** | `SELECT 1 FROM public.users WHERE id=%s FOR KEY SHARE` at [148-151](jcloud_push_b1.py#L148-L151) precedes the `phone_sessions ... FOR UPDATE` at [154-157](jcloud_push_b1.py#L154-L157) and the account advisory lock at 167. This is the inversion
  [RECOVERY_IMPLEMENTATION_PLAN.md:702](RECOVERY_IMPLEMENTATION_PLAN.md#L702)
  recorded as not-yet-fixed; it is fixed in this working tree, and the existing
  test `test_push_rejects_a_deleted_account_before_child_rows` /
  `test_phone_first_lock_precedes_the_session_lock` pin the order. |
| 7 | `_revoke_family` [online_backend.py:1875](online_backend.py#L1875) | caller's job | `UPDATE {table} SET revoked=TRUE ...` on the caller's cursor. Both callers, [4633](online_backend.py#L4633) (`refresh_access_token`) and [4828](online_backend.py#L4828) (`phone_refresh`), already hold the parent lock, and the helper is in `LOW_LEVEL_HELPERS` so the guard skips it by design. |
| 8 | `_issue_rotated_refresh_token` [online_backend.py:1828](online_backend.py#L1828) | caller's job | `INSERT INTO {table}` (the table is a parameter), on the caller's cursor, after the parent lock. Also in `LOW_LEVEL_HELPERS`. |

Read-only users of `phone_sessions` (`jcloud_notification_outbox.py:118,126,146`
and `jcloud_notification_events.py:75`) are `EXISTS` subqueries; they take no
row locks and are not writers.
## 3. Why the answer is "no writer to register", stated as a proof

A `phone_sessions` writer becomes dangerous only if it takes a child-row lock
**and then** acquires a lock the deletion holds. Grouping §2 by that test:

- Writers that take the parent lock first: #2, #5, #6 — the definition of
  compliance, and #2/#5 are already pinned by tests.
- Writers that take no `users`-row lock at all after their child write: #3, #4
  (they finish with `revoked_tokens`, which has no users FK).
- Writers whose transaction contains exactly one statement, whose only
  `users`-row lock is the FK trigger's own `FOR KEY SHARE` taken inside that
  statement, on a row that cannot already be in the deletion's cascade: #1.
- Helpers that only run on a caller's already-locked transaction: #7, #8.

So there is no live inversion to fix, and nothing to add to `LOCKED_WRITERS`
that would be more than bookkeeping.

## 4. The residual risk and the recommended hardening

The residual risk is **regression, not a bug**: the guard could not see a
future `phone_sessions` writer that flips into the dangerous shape (a
`FOR UPDATE` on the session row followed by a
`refresh_tokens`/`devices`/`users` write, or an update of `user_id` on the
row). It is now closed by the implemented hardening recorded below; the
original three options are kept for the audit trail.

1. ~~Recommended — test-only.~~ **Superseded and implemented (2026-12-09).**
   Registering `phone_sessions` by name has a shorter reach than closing the
   general gap, so the guard was widened instead: `unprotected_mutations()`
   now also flags any *unregistered* `UPDATE refresh_tokens` (the
   `REFRESH_TOKEN_MUTATION` family, which covers `refresh_token`), any
   unregistered update of a `devices` column, and any write to the
   `revoked_tokens` auxiliary table ([test_refresh_locking_contract.py](test_refresh_locking_contract.py)).
   The six writers in §2 stay exempt — the exemption is now the
   general unregistered-writer class, not a bare `phone_sessions`
   allow-list — and the contract test asserts the rejection fires on a
   future `refresh_tokens` route. Cost: one regex family, one dict, one
   test. Risk: none at runtime.
2. **Rejected for now — add `_lock_user_key_share` to `logout`, `logout_all`
   and `create_phone_refresh_token`.** It would make the code self-evidently
   ordered, but it changes the lock behaviour of two endpoints that today
   cannot deadlock, adds a `FOR KEY SHARE` on the hot logout path, and buys
   nothing the proof does not already give.
3. **Rejected — leave it undocumented.** That was the current state and it is
   the one that let the plan's §702 inversion live until someone noticed.

The hardened guard also *rejects* inverted lock order inside the
`refresh_tokens` writers (parent-account lock after a child-row write),
which is the §702 class itself.

## 5. What still cannot be claimed

- No whole-backend deadlock-freedom claim. `RECOVERY_IMPLEMENTATION_PLAN.md:411`
  requires the same user-first proof for the *other* `users`-FK child tables:
  `subscriptions`, `paystack_transactions`, `google_identities`,
  `relay_sessions` (and `relay_tokens`, which references `relay_sessions`, not
  `users`), plus `jcloud_push_registrations` / `jcloud_push_tests`
  ([migrations/versions/0003_phone_push_registration.py:29,44](migrations/versions/0003_phone_push_registration.py#L29)).
  This document closes `phone_sessions` only. The rest remains an open
  obligation on the deferred register.
- Nothing here is execution evidence. The lock-order claims are source-derived;
  the only execution in this repo is
  `python -m pytest -q test_refresh_locking_contract.py test_password_reset.py`
  (44 passed, 6 subtests, on 2026-12-09), which proves the contracts, not
  contention.