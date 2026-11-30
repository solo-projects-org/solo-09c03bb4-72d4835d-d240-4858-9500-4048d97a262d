#!/usr/bin/env bash
# End-to-end trial run against a temporary SQLite database (no Docker needed).
# Usage: bash scripts/selftest.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DB="$(mktemp -d)/selftest.db"
export NOISE_DB_PATH="$DB"
PORT="${PORT:-8011}"
BASE="http://127.0.0.1:${PORT}"

cd "$ROOT"
python3 -m flask --app app run --port "$PORT" >/tmp/noise_selftest.log 2>&1 &
SERVER_PID=$!
trap 'kill $SERVER_PID 2>/dev/null || true' EXIT

echo "== waiting for dev server on $BASE =="
for _ in $(seq 1 30); do
  curl -sf "$BASE/api/state" >/dev/null && break
  sleep 0.3
done

echo; echo "== 1. import frozen CSV =="
curl -s -X POST "$BASE/api/import" \
  -F "csv_file=@sample/trial_sample.csv;type=text/csv" | python3 -m json.tool

echo; echo "== 2. current Holm judgment (m=8, alpha=0.05) =="
curl -s "$BASE/api/state" | python3 -m json.tool

echo; echo "== 3. withdraw sheet S1 (withdrawal + erratum in one transaction) =="
curl -s -X POST "$BASE/api/withdraw" -H 'Content-Type: application/json' \
  -d '{"sheet_no":"S1","reason":"仪器校准异常，S1 单作废"}' | python3 -m json.tool

echo; echo "== 4. repeated withdrawal of S1 returns the original erratum =="
curl -s -X POST "$BASE/api/withdraw" -H 'Content-Type: application/json' \
  -d '{"sheet_no":"S1","reason":"重复撤回尝试"}' | python3 -m json.tool

echo; echo "== 5. withdraw sheet S2 =="
curl -s -X POST "$BASE/api/withdraw" -H 'Content-Type: application/json' \
  -d '{"sheet_no":"S2","reason":"样件编号不符"}' | python3 -m json.tool

echo; echo "== 6. look up old erratum by sheet number S1 =="
curl -s "$BASE/api/sheets/S1" | python3 -m json.tool

echo; echo "== 7. invalid withdrawal keeps the last judgment =="
curl -s -X POST "$BASE/api/withdraw" -H 'Content-Type: application/json' \
  -d '{"sheet_no":"NOT-EXIST","reason":"should fail"}' | python3 -m json.tool

echo; echo "== 8. ledger and final state =="
curl -s "$BASE/api/withdrawals" | python3 -m json.tool
curl -s "$BASE/api/state" | python3 -m json.tool

echo; echo "Self-test finished. DB was: $DB"
