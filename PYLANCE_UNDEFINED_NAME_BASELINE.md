# Pylance / pyflakes undefined-name baseline — 2026-12-14

Baseline for comparing future Pylance `reportUndefinedVariable` reports.

## Command

```
python -m pyflakes *.py        # all top-level backend modules, repo root
```

(pyflakes reports the same F821 "undefined name" class that Pylance's
`reportUndefinedVariable` flags; the run is offline and needs no DB.)

## Result BEFORE the 2026-12-14 fix

Exactly one undefined-name finding in the whole repo:

```
online_backend.py:4260:18: undefined name 'e'
```

Cause: `except requests.RequestException:` (line 4255) had no `as` binding
while the handler used `type(e).__name__`. At runtime this raised
`NameError` inside the handler on any Resend transport failure, escaping
`_send_reset_email` (which promises "never raises") and turning the
password-reset endpoint's generic 202 into a 500.

## Fix applied 2026-12-14

- `online_backend.py:4255` — `except requests.RequestException as exc:`
- `online_backend.py:4260` — `type(exc).__name__`

Regression test: `test_password_reset.py::SendResetEmailTransportTests`
drives the real `_send_reset_email` through a raised `RequestException`
and asserts it returns `False` and logs `RESET_DELIVERY_FAILED
reason=transport error=RequestException`. Verified sensitive: the test
fails when the old unbound-`e` code is restored.

## Result AFTER the fix

```
undefined name count: 0
```

All remaining pyflakes findings are benign non-error notes (unused imports
in debug/smoke scripts, unused `global` statements in `server.py`, and
`online_backend.py:5549` `deleted_count` assigned but never used —
intentionally left as-is).

## How to use this baseline

When Pylance reports a new `reportUndefinedVariable`, run the command above
and diff against this file: any `undefined name` line is a real bug (the
2026-12-14 scan proved the repo had exactly one such line and it was real),
so investigate before dismissing it.
