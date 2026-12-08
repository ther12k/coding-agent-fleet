#!/bin/bash
# End-to-end test for coding-agent-fleet (local only, no deployment).
#
# Starts a real broker plus two real worker pollers and drives jobs through
# the real HTTP API. Checks:
#   1. submit -> lease -> heartbeat -> complete via the worker poller
#   2. capability routing (a job only worker-b can do never lands on worker-a)
#   3. fencing (stale generation heartbeat/complete rejected)
#   4. lease expiry (job returns to the queue, re-lease gets generation 2)
#   5. console serves over HTTP and /v1/fleet lists workers
#
# Usage: bash tests/e2e-local.sh   (from the repo root; needs bun, node, curl)
# Everything it creates lives under /tmp/fleet-e2e and is removed on exit.
set -u
cd "$(dirname "$0")/.."

BUN="${BUN:-bun}"
E2E_DIR=/tmp/fleet-e2e
PORT=3130
EXPIRY_PORT=3131
PASS=0
FAIL=0

ok()   { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad()  { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1 (expected '$3', got '$2')"; fi; }

cleanup() {
  kill $BROKER_PID $WORKER_A_PID $WORKER_B_PID $EXPIRY_PID 2>/dev/null || true
  rm -rf "$E2E_DIR"
}
trap cleanup EXIT

rm -rf "$E2E_DIR" && mkdir -p "$E2E_DIR"

# --- tokens + manifests -------------------------------------------------
$BUN -e 'const c=crypto.randomUUID(), a=crypto.randomUUID(), b=crypto.randomUUID(); await Bun.write("'$E2E_DIR'/tokens.json", JSON.stringify({[c]:{workerId:"console",submit:["demo.health.read.v1","demo.ping.v1"],work:[]},[a]:{workerId:"worker-a",submit:["demo.health.read.v1"],work:["demo.health.read.v1"]},[b]:{workerId:"worker-b",submit:[],work:["demo.ping.v1"]}},null,2)); await Bun.write("'$E2E_DIR'/console-token", c); await Bun.write("'$E2E_DIR'/worker-a-token", a); await Bun.write("'$E2E_DIR'/worker-b-token", b)'
chmod 600 "$E2E_DIR/tokens.json"
CONSOLE_TOKEN=$(cat "$E2E_DIR/console-token")
WORKER_A_TOKEN=$(cat "$E2E_DIR/worker-a-token")
WORKER_B_TOKEN=$(cat "$E2E_DIR/worker-b-token")

cat > "$E2E_DIR/manifest-b.yaml" <<'EOF'
worker: worker-b
capabilities:
  - demo.ping.v1
EOF

wait_health() { # $1 = port
  for _ in $(seq 1 40); do
    if curl --fail --silent "http://127.0.0.1:$1/healthz" | grep -q '"ok":true'; then return 0; fi
    sleep 1
  done
  return 1
}

wait_job_status() { # $1 = port, $2 = token, $3 = job id, $4 = wanted status, $5 = seconds
  for _ in $(seq 1 "$5"); do
    s=$(curl --silent -H "Authorization: Bearer $2" "http://127.0.0.1:$1/v1/jobs/$3" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.status))')
    if [ "$s" = "$4" ]; then echo "$s"; return 0; fi
    sleep 1
  done
  echo "$s"
  return 1
}

# --- broker A + two real worker pollers ----------------------------------
BROKER_DB="$E2E_DIR/broker.db" BROKER_TOKENS_FILE="$E2E_DIR/tokens.json" BROKER_PORT=$PORT $BUN run src/index.ts > "$E2E_DIR/broker.log" 2>&1 &
BROKER_PID=$!
wait_health $PORT || { bad "broker A did not come up"; cat "$E2E_DIR/broker.log"; exit 1; }
ok "broker A up"

BROKER_URL="http://127.0.0.1:$PORT" WORKER_TOKEN="$WORKER_A_TOKEN" WORKER_MANIFEST="./examples/worker-manifest.example.yaml" POLL_INTERVAL_MS=1000 HEARTBEAT_MS=1000 $BUN run src/worker.ts > "$E2E_DIR/worker-a.log" 2>&1 &
WORKER_A_PID=$!
BROKER_URL="http://127.0.0.1:$PORT" WORKER_TOKEN="$WORKER_B_TOKEN" WORKER_MANIFEST="$E2E_DIR/manifest-b.yaml" POLL_INTERVAL_MS=1000 HEARTBEAT_MS=1000 $BUN run src/worker.ts > "$E2E_DIR/worker-b.log" 2>&1 &
WORKER_B_PID=$!
sleep 2

# --- 1. worker poller completes a job ------------------------------------
J1=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"demo.health.read.v1","targetAlias":"worker-a","payload":{}}' "http://127.0.0.1:$PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
S1=$(wait_job_status $PORT "$CONSOLE_TOKEN" "$J1" completed 15 || true)
check "1. poller completes demo.health.read.v1" "$S1" "completed"
# NOTE: the broker clears worker_id on terminal states by design (the audit
# trail lives in job_events), so "who ran it" is proven from the worker logs.
grep -q "leased job $J1" "$E2E_DIR/worker-a.log" && ok "1. worker-a leased the job" || bad "1. worker-a leased the job"
grep -q "job $J1 -> completed" "$E2E_DIR/worker-a.log" && ok "1. worker-a completed the job" || bad "1. worker-a completed the job"
R1=$(curl --silent -H "Authorization: Bearer $CONSOLE_TOKEN" "http://127.0.0.1:$PORT/v1/jobs/$J1" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.result.summary.checked))')
check "1. result summary checked=true" "$R1" "true"

# --- 2. capability routing ------------------------------------------------
J2=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"demo.ping.v1","targetAlias":"worker-b","payload":{}}' "http://127.0.0.1:$PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
S2=$(wait_job_status $PORT "$CONSOLE_TOKEN" "$J2" failed 15 || true)
check "2. demo.ping.v1 job ends failed (worker has no handler for it)" "$S2" "failed"
grep -q "leased job $J2" "$E2E_DIR/worker-b.log" && ok "2. worker-b leased the job" || bad "2. worker-b leased the job"
grep -q "leased job $J2" "$E2E_DIR/worker-a.log" && bad "2. worker-a never touched the job" || ok "2. worker-a never touched the job"

# --- stop pollers so curl owns the next leases ---------------------------
kill $WORKER_A_PID $WORKER_B_PID 2>/dev/null || true
sleep 1

# --- 3. fencing ------------------------------------------------------------
J3=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"demo.health.read.v1","targetAlias":"worker-a","payload":{}}' "http://127.0.0.1:$PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
LEASED=$(curl --silent -X POST -H "Authorization: Bearer $WORKER_A_TOKEN" -H 'Content-Type: application/json' -d '{"workerId":"worker-a","capabilities":["demo.health.read.v1"]}' "http://127.0.0.1:$PORT/v1/workers/lease")
GEN=$(echo "$LEASED" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.generation))')
HB_BAD=$(curl --silent -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $WORKER_A_TOKEN" -H 'Content-Type: application/json' -d '{"generation":99}' "http://127.0.0.1:$PORT/v1/jobs/$J3/heartbeat")
check "3. stale-generation heartbeat rejected" "$HB_BAD" "409"
HB_OK=$(curl --silent -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $WORKER_A_TOKEN" -H 'Content-Type: application/json' -d "{\"generation\":$GEN}" "http://127.0.0.1:$PORT/v1/jobs/$J3/heartbeat")
check "3. correct-generation heartbeat accepted" "$HB_OK" "200"
CP_BAD=$(curl --silent -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $WORKER_A_TOKEN" -H 'Content-Type: application/json' -d '{"generation":99,"result":{"capability":"demo.health.read.v1","targetAlias":"worker-a","status":"completed","summary":{}}}' "http://127.0.0.1:$PORT/v1/jobs/$J3/complete")
check "3. stale-generation complete rejected" "$CP_BAD" "409"
CP_OK=$(curl --silent -X POST -H "Authorization: Bearer $WORKER_A_TOKEN" -H 'Content-Type: application/json' -d "{\"generation\":$GEN,\"result\":{\"capability\":\"demo.health.read.v1\",\"targetAlias\":\"worker-a\",\"status\":\"completed\",\"summary\":{\"checked\":true}}}" "http://127.0.0.1:$PORT/v1/jobs/$J3/complete" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.status))')
check "3. correct-generation complete accepted" "$CP_OK" "completed"

# --- 4. lease expiry + re-lease -------------------------------------------
BROKER_DB="$E2E_DIR/broker-expiry.db" BROKER_TOKENS_FILE="$E2E_DIR/tokens.json" BROKER_PORT=$EXPIRY_PORT BROKER_LEASE_MS=3000 $BUN run src/index.ts > "$E2E_DIR/broker-expiry.log" 2>&1 &
EXPIRY_PID=$!
wait_health $EXPIRY_PORT || { bad "expiry broker did not come up"; cat "$E2E_DIR/broker-expiry.log"; exit 1; }
J4=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"demo.health.read.v1","targetAlias":"worker-a","payload":{}}' "http://127.0.0.1:$EXPIRY_PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
curl --silent -X POST -H "Authorization: Bearer $WORKER_A_TOKEN" -H 'Content-Type: application/json' -d '{"workerId":"worker-a","capabilities":["demo.health.read.v1"]}' "http://127.0.0.1:$EXPIRY_PORT/v1/workers/lease" > /dev/null
# Lease is 3s, but the expiry sweep runs every 10s, so poll up to 15s.
# NOTE: the broker marks an expired lease 'expired' (retry available), not
# 'pending' — the job re-enters the queue and the re-lease below proves it.
S4=$(wait_job_status $EXPIRY_PORT "$CONSOLE_TOKEN" "$J4" expired 15 || true)
check "4. expired lease marks job expired (retry available)" "$S4" "expired"
LEASED2=$(curl --silent -X POST -H "Authorization: Bearer $WORKER_A_TOKEN" -H 'Content-Type: application/json' -d '{"workerId":"worker-a","capabilities":["demo.health.read.v1"]}' "http://127.0.0.1:$EXPIRY_PORT/v1/workers/lease")
GEN2=$(echo "$LEASED2" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.generation))')
check "4. re-lease gets generation 2" "$GEN2" "2"

# --- 5. console + fleet -----------------------------------------------------
curl --fail --silent "http://127.0.0.1:$PORT/" | grep -q 'Pi Fleet Console' && ok "5. console serves" || bad "5. console serves"
FLEET=$(curl --silent -H "Authorization: Bearer $CONSOLE_TOKEN" "http://127.0.0.1:$PORT/v1/fleet" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).workers.map(w=>w.id).sort().join(",")))')
check "5. /v1/fleet lists worker-a and worker-b" "$FLEET" "worker-a,worker-b"
UNAUTH=$(curl --silent -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/v1/fleet")
check "5. /v1/fleet without token is 401" "$UNAUTH" "401"

echo "----------------------------------------"
echo "E2E: $PASS passed, $FAIL failed"
[ "$FAIL" = "0" ]
