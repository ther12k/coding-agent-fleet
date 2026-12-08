#!/usr/bin/env bash
# End-to-end: a real broker process plus two worker pollers.
#
# Proves a job submitted by one identity is leased and completed by a worker
# whose token holds the matching capability. Unlike the CI smoke test this
# exercises src/worker.ts, so the manifest parse, lease, heartbeat and complete
# paths all run for real.
#
# Usage: BUN="npx --yes bun@1.4.5" bash tests/e2e-local.sh
set -euo pipefail

BUN=${BUN:-bun}
PORT=${E2E_PORT:-3999}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TMP=$(mktemp -d)
pids=()

cleanup() {
  for p in ${pids[@]+"${pids[@]}"}; do kill "$p" 2>/dev/null || true; done
  rm -rf "$TMP"
}
trap cleanup EXIT

# Fixed throwaway tokens (>= 16 chars, as tokens.ts requires). They never leave
# this temporary directory.
CONSOLE_TOKEN="e2e-console-token-00000000001"
WORKER_A_TOKEN="e2e-worker-a-token-00000000002"
WORKER_B_TOKEN="e2e-worker-b-token-00000000003"
CAP="demo.health.read.v1"

cat >"$TMP/tokens.json" <<JSON
{
  "$CONSOLE_TOKEN": {"workerId": "console", "submit": ["$CAP"], "work": []},
  "$WORKER_A_TOKEN": {"workerId": "worker-a", "submit": [], "work": ["$CAP"]},
  "$WORKER_B_TOKEN": {"workerId": "worker-b", "submit": [], "work": ["$CAP"]}
}
JSON

cd "$ROOT"

BROKER_DB="$TMP/broker.db" \
BROKER_TOKENS_FILE="$TMP/tokens.json" \
BROKER_PORT="$PORT" \
  $BUN run src/index.ts >"$TMP/broker.log" 2>&1 &
pids+=($!)

for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/healthz" 2>/dev/null | grep -q '"ok":true'; then break; fi
  sleep 0.5
done
if ! curl -fsS "http://127.0.0.1:$PORT/healthz" 2>/dev/null | grep -q '"ok":true'; then
  echo "broker did not become healthy:" >&2
  cat "$TMP/broker.log" >&2
  exit 1
fi

for worker in a b; do
  token_var="WORKER_${worker^^}_TOKEN"
  BROKER_URL="http://127.0.0.1:$PORT" \
  WORKER_TOKEN="${!token_var}" \
  POLL_INTERVAL_MS=200 \
  HEARTBEAT_MS=1000 \
    $BUN run src/worker.ts >"$TMP/worker-$worker.log" 2>&1 &
  pids+=($!)
done

# Read one field off the job object on stdin: job_field <name>
job_field() {
  $BUN -e 'let s="";for await(const c of Bun.stdin.stream())s+=new TextDecoder().decode(c);const j=JSON.parse(s).job;const v=j[process.argv.at(-1)];console.log(v===null||v===undefined?"":v)' "$1"
}

JOB=$(curl -fsS -X POST \
  -H "Authorization: Bearer $CONSOLE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"capability\":\"$CAP\",\"targetAlias\":\"target-main\",\"payload\":{}}" \
  "http://127.0.0.1:$PORT/v1/jobs")
ID=$(printf '%s' "$JOB" | job_field id)
if [ -z "$ID" ]; then
  echo "submit returned no job id: $JOB" >&2
  exit 1
fi

STATUS=""
for _ in $(seq 1 60); do
  BODY=$(curl -fsS -H "Authorization: Bearer $CONSOLE_TOKEN" "http://127.0.0.1:$PORT/v1/jobs/$ID")
  STATUS=$(printf '%s' "$BODY" | job_field status)
  case "$STATUS" in
    completed|failed|effect_unknown|cancelled) break ;;
  esac
  sleep 0.5
done

if [ "$STATUS" != "completed" ]; then
  echo "job $ID ended as '$STATUS', expected completed" >&2
  echo "broker log:" >&2
  cat "$TMP/broker.log" >&2
  for worker in a b; do
    echo "worker-$worker log:" >&2
    cat "$TMP/worker-$worker.log" >&2
  done
  exit 1
fi

# The broker clears worker_id on completion, so the worker is identified from
# its own log. Two workers raced for the job; exactly one may have run it.
winners=$(grep -l "job $ID -> completed" "$TMP"/worker-*.log 2>/dev/null | wc -l)
if [ "$winners" -ne 1 ]; then
  echo "expected exactly one worker to complete job $ID, got $winners" >&2
  for worker in a b; do
    echo "worker-$worker log:" >&2
    cat "$TMP/worker-$worker.log" >&2
  done
  exit 1
fi

if [ "$(printf '%s' "$BODY" | job_field attempts)" != "1" ]; then
  echo "job $ID was leased more than once: $BODY" >&2
  exit 1
fi

echo "e2e ok: job $ID completed by $(grep -l "job $ID -> completed" "$TMP"/worker-*.log | head -1)"
