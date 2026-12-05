#!/usr/bin/env bash
# Stage 1-6 verification sweep: one process per suite.
PY="venv/Scripts/python.exe"
OUT=".tooling/stage_all_results.txt"
: > "$OUT"
for f in test_*.py; do
  start=$(date +%s)
  out=$("$PY" -m pytest -q "$f" 2>&1)
  rc=$?
  end=$(date +%s)
  summary=$(printf '%s\n' "$out" | grep -E "passed|failed|error|no tests ran" | tail -1)
  echo "$f | rc=$rc | $((end-start))s | $summary" >> "$OUT"
done
echo "SWEEP_DONE" >> "$OUT"
