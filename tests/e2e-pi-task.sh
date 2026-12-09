#!/bin/bash
# End-to-end test for pi.task.run.v1 (local only, no deployment).
#
# Starts a real broker plus a real worker poller with a STUB `pi` binary on
# PATH, and drives pi.task.run.v1 jobs through the real HTTP API. Checks:
#   1. echo stub: job leases, runs, completes; result carries the stub
#      output, the --model flag, and the prompt — proving the worker spawns
#      `pi -p` with argv (no shell) and reports back through the broker
#   2. fail stub (exit 3): job ends failed with errorCode pi_failed
#   3. sleep stub + short timeoutMs: job ends failed with errorCode timeout,
#      well before the stub would finish
#   4. routing: a pi.task.run.v1 job never lands on a worker whose manifest
#      lacks the capability (it stays pending)
#
# Usage: bash tests/e2e-pi-task.sh   (from the repo root; needs bun, node, curl)
# Everything it creates lives under /tmp/fleet-e2e-pi and is removed on exit.
set -u
cd "$(dirname "$0")/.."

BUN="${BUN:-bun}"
E2E_DIR=/tmp/fleet-e2e-pi
PORT=3132
PASS=0
FAIL=0

ok()   { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad()  { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1 (expected '$3', got '$2')"; fi; }

cleanup() {
  kill $BROKER_PID $WORKER_PI_PID $WORKER_DEMO_PID 2>/dev/null || true
  rm -rf "$E2E_DIR"
}
trap cleanup EXIT

rm -rf "$E2E_DIR" && mkdir -p "$E2E_DIR/stubbin"

# --- stub pi binaries -------------------------------------------------------
cat > "$E2E_DIR/stubbin/pi" <<'EOF'
#!/bin/sh
echo "ARGS:$@"
echo "CWD:$(pwd)"
echo "OUT:stub pi did the task"
exit 0
EOF
chmod +x "$E2E_DIR/stubbin/pi"
cat > "$E2E_DIR/stubbin/pi-fail" <<'EOF'
#!/bin/sh
echo "ERR:stub pi failed" >&2
exit 3
EOF
chmod +x "$E2E_DIR/stubbin/pi-fail"

# --- tokens + manifests -----------------------------------------------------
$BUN -e 'const c=crypto.randomUUID(), p=crypto.randomUUID(), d=crypto.randomUUID(); await Bun.write("'$E2E_DIR'/tokens.json", JSON.stringify({[c]:{workerId:"console",submit:["pi.task.run.v1","demo.health.read.v1"],work:[]},[p]:{workerId:"laptop-pi",submit:[],work:["pi.task.run.v1"]},[d]:{workerId:"demo-pi",submit:[],work:["demo.health.read.v1"]}},null,2)); await Bun.write("'$E2E_DIR'/console-token", c); await Bun.write("'$E2E_DIR'/laptop-token", p); await Bun.write("'$E2E_DIR'/demo-token", d)'
chmod 600 "$E2E_DIR/tokens.json"
CONSOLE_TOKEN=$(cat "$E2E_DIR/console-token")
LAPTOP_TOKEN=$(cat "$E2E_DIR/laptop-token")
DEMO_TOKEN=$(cat "$E2E_DIR/demo-token")

cat > "$E2E_DIR/manifest-pi.yaml" <<'EOF'
worker: laptop-pi
capabilities:
  - pi.task.run.v1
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

job_field() { # $1 = port, $2 = token, $3 = job id, $4 = node expr on the job
  curl --silent -H "Authorization: Bearer $2" "http://127.0.0.1:$1/v1/jobs/$3" | node -e "let s='';process.stdin.on('data',d=>s+=d).on('end',()=>console.log(($4)(JSON.parse(s).job)))"
}

# --- broker + workers -------------------------------------------------------
BROKER_DB="$E2E_DIR/broker.db" BROKER_TOKENS_FILE="$E2E_DIR/tokens.json" BROKER_PORT=$PORT $BUN run src/index.ts > "$E2E_DIR/broker.log" 2>&1 &
BROKER_PID=$!
wait_health $PORT || { bad "broker did not come up"; cat "$E2E_DIR/broker.log"; exit 1; }
ok "broker up"

PATH="$E2E_DIR/stubbin:$PATH" BROKER_URL="http://127.0.0.1:$PORT" WORKER_TOKEN="$LAPTOP_TOKEN" WORKER_MANIFEST="$E2E_DIR/manifest-pi.yaml" POLL_INTERVAL_MS=1000 HEARTBEAT_MS=1000 $BUN run src/worker.ts > "$E2E_DIR/worker-pi.log" 2>&1 &
WORKER_PI_PID=$!
BROKER_URL="http://127.0.0.1:$PORT" WORKER_TOKEN="$DEMO_TOKEN" WORKER_MANIFEST="./examples/worker-manifest.example.yaml" POLL_INTERVAL_MS=1000 HEARTBEAT_MS=1000 $BUN run src/worker.ts > "$E2E_DIR/worker-demo.log" 2>&1 &
WORKER_DEMO_PID=$!
sleep 2

# --- 1. echo stub completes -------------------------------------------------
J1=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"pi.task.run.v1","targetAlias":"laptop-pi","payload":{"prompt":"do the zcode thing","model":"mock9/glm-5.4"}}' "http://127.0.0.1:$PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
S1=$(wait_job_status $PORT "$CONSOLE_TOKEN" "$J1" completed 15 || true)
check "1. stub pi job completes" "$S1" "completed"
grep -q "leased job $J1" "$E2E_DIR/worker-pi.log" && ok "1. laptop-pi worker leased the job" || bad "1. laptop-pi worker leased the job"
OUT1=$(job_field $PORT "$CONSOLE_TOKEN" "$J1" 'j=>j.result.summary.output')
echo "$OUT1" | grep -q "OUT:stub pi did the task" && ok "1. result carries stub output" || bad "1. result carries stub output"
echo "$OUT1" | grep -q "\-\-model mock9/glm-5.4" && ok "1. result shows --model flag was passed" || bad "1. result shows --model flag was passed"
echo "$OUT1" | grep -q "do the zcode thing" && ok "1. result shows the prompt was passed" || bad "1. result shows the prompt was passed"
MODEL1=$(job_field $PORT "$CONSOLE_TOKEN" "$J1" 'j=>j.result.summary.model')
check "1. result records the model" "$MODEL1" "mock9/glm-5.4"

# --- 2. fail stub -> failed/pi_failed ---------------------------------------
cp "$E2E_DIR/stubbin/pi-fail" "$E2E_DIR/stubbin/pi"
J2=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"pi.task.run.v1","targetAlias":"laptop-pi","payload":{"prompt":"boom"}}' "http://127.0.0.1:$PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
S2=$(wait_job_status $PORT "$CONSOLE_TOKEN" "$J2" failed 15 || true)
check "2. failing stub job ends failed" "$S2" "failed"
E2=$(job_field $PORT "$CONSOLE_TOKEN" "$J2" 'j=>j.result.errorCode')
check "2. errorCode is pi_failed" "$E2" "pi_failed"
X2=$(job_field $PORT "$CONSOLE_TOKEN" "$J2" 'j=>j.result.summary.exitCode')
check "2. result records exit code 3" "$X2" "3"

# --- 3. sleep stub + short timeout -> failed/timeout ------------------------
cat > "$E2E_DIR/stubbin/pi" <<'EOF'
#!/bin/sh
sleep 30
echo "OUT:woke up"
exit 0
EOF
chmod +x "$E2E_DIR/stubbin/pi"
J3=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"pi.task.run.v1","targetAlias":"laptop-pi","payload":{"prompt":"sleep","timeoutMs":2000}}' "http://127.0.0.1:$PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
START=$(date +%s)
S3=$(wait_job_status $PORT "$CONSOLE_TOKEN" "$J3" failed 15 || true)
ELAPSED=$(( $(date +%s) - START ))
check "3. sleeping stub job ends failed" "$S3" "failed"
E3=$(job_field $PORT "$CONSOLE_TOKEN" "$J3" 'j=>j.result.errorCode')
check "3. errorCode is timeout" "$E3" "timeout"
if [ "$ELAPSED" -lt 15 ]; then ok "3. timeout reported in ${ELAPSED}s, well before the 30s sleep"; else bad "3. timeout took ${ELAPSED}s"; fi

# --- 4. routing: demo-only worker never takes a pi job ----------------------
kill $WORKER_PI_PID 2>/dev/null || true
sleep 1
J4=$(curl --silent -X POST -H "Authorization: Bearer $CONSOLE_TOKEN" -H 'Content-Type: application/json' -d '{"capability":"pi.task.run.v1","targetAlias":"laptop-pi","payload":{"prompt":"nobody can run me"}}' "http://127.0.0.1:$PORT/v1/jobs" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>console.log(JSON.parse(s).job.id))')
sleep 3
S4=$(job_field $PORT "$CONSOLE_TOKEN" "$J4" 'j=>j.status')
check "4. pi job stays pending when no pi worker is up" "$S4" "pending"
grep -q "leased job $J4" "$E2E_DIR/worker-demo.log" && bad "4. demo worker never touched the pi job" || ok "4. demo worker never touched the pi job"

echo "----------------------------------------"
echo "E2E pi.task: $PASS passed, $FAIL failed"
[ "$FAIL" = "0" ]
