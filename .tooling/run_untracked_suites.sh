#!/usr/bin/env bash
PY="venv/Scripts/python.exe"
OUT=".tooling/untracked_suites_results.txt"
: > "$OUT"
for f in test_auto_start.py test_connection_stability.py test_firewall_rules.py test_local_renewal.py test_relay_join_policy.py test_relay_session_lifecycle.py test_require_auth_failures.py test_s4_verification.py test_sandbox_root.py test_startup_notification.py; do
  out=$("$PY" -m pytest -q "$f" 2>&1)
  rc=$?
  summary=$(printf '%s\n' "$out" | grep -E "passed|failed|error|no tests ran" | tail -1)
  echo "$f | rc=$rc | $summary" >> "$OUT"
done
echo "DONE" >> "$OUT"
