# Coding Agent Fleet

Lightweight multi-agent coordination for coding agents, with persistent job queues, atomic claims, leases, and a web console.

## Idea

Several coding agents run on different machines as equal peers. A thin broker coordinates them — it does not write code, run models, or hold agent credentials. It only moves jobs:

- authenticate workers and check their scope
- keep a durable record of each job
- hand out short-lived leases
- collect bounded, structured results
- handle timeouts, retries, and expiry

Agents pull work when they are online. If a machine is asleep or offline, its jobs wait in the queue. A lease that expires returns to the queue.

## How jobs work

1. A job is submitted to the broker with a required capability.
2. The broker routes by capability, using each worker's static capability manifest. The broker, the payload, and the chat cannot expand a worker's capabilities.
3. A worker claims a job atomically. Only one worker can hold a claim.
4. The claim is a short-lived lease with a fencing token. If the worker disappears, the lease expires and the job becomes available again.
5. Results are bounded structured records. Ambiguous disconnects are reported as `effect_unknown` and reconciled, never silently retried as if nothing happened.

A job is only marked taken when a worker is actually active and successfully claims it. If a worker's model quota is exhausted, the job stays in the queue.

## What makes this different

- **Thin broker, not a smart orchestrator.** No LLM, no tool access, no filesystem access in the broker.
- **Equal peers, no permanent planner.** Planning is a per-job role, not a fixed caste.
- **Offline-tolerant by design.** Machines can sleep. The queue is persistent and lives on an always-available server.
- **Capability-routed, no fallback to the wrong machine.** A job that needs a capability only one worker has is never silently rerouted to another worker.
- **Separate trust domain for internal-only work.** An internal-only agent has no fleet token, no broker URL, and no shared files with the fleet. Exchange happens only through a human-approved transfer.
- **Agent-agnostic.** Workers are defined by the capabilities they advertise, not by which coding agent they run.

## Console

A web console shows the fleet, the broker queue, jobs, and capabilities, with a dark/light toggle. It is a view over the broker — it does not bypass claim, permission, or job recording.

## Status

Early prototype. The broker, capability manifests, tokens, and console are being built in this repo. See the issues for the current plan.

## Run the combined prototype

Install Bun 1.2 or newer. No npm dependencies are required. From the project root:

```sh
mkdir -p data
bun -e 'const c=crypto.randomUUID(), w=crypto.randomUUID(); await Bun.write("tokens.json", JSON.stringify({[c]:{workerId:"console",submit:["demo.health.read.v1"],work:[]},[w]:{workerId:"worker-a",submit:[],work:["demo.health.read.v1"]}},null,2))'
chmod 600 tokens.json
BROKER_TOKENS_FILE=./tokens.json bun run start
```

Open http://127.0.0.1:3000 and enter the console token (the JSON key for the console identity). Tokens are kept only in browser memory. In another terminal, optionally run the original demo worker:

```sh
WORKER_TOKEN=$(bun -e 'const t=await Bun.file("tokens.json").json(); console.log(Object.keys(t).find(k=>t[k].workerId==="worker-a"))') POLL_INTERVAL_MS=3000 bun run worker
```

Submit `demo.health.read.v1` with target `demo` and payload `{}` to exercise the real queue. No demo data is inserted automatically. The demo worker is not a real Pi adapter. For additional managed peers, add distinct worker tokens and run their own locally configured workers. Restart the broker after editing tokens. Worker IDs serve as host aliases in this initial version; no host discovery or separate host inventory exists. Last contact is observed from lease polls and successful heartbeats, is in-memory, and resets on broker restart; it is not a network-health guarantee. Counters cover the latest 200 jobs only.

The console uses the existing authenticated submit/list/cancel API. Workers, not browsers, call lease/heartbeat/complete. The added GET /v1/fleet exposes authorized worker IDs, capability lists and observed contact times, never tokens. Requeue submits a NEW job for failed/cancelled jobs after confirmation; it does not mutate the original job or retry effect_unknown. Cancellation fences broker results but cannot guarantee that a running external action stops. Target aliases describe work, not a specific host: the existing broker routes by capability only.

Keep the broker private. Do not expose the prototype to the public internet; use a trusted private network and encrypted transport for remote access. The internal trust domain must have no token, no broker URL and no network access to the broker. Token configuration is the actual allowlist; the additional internal-name rejection is only a guardrail, not a substitute for network isolation. The console token must have an empty work list. Existing broker API permits authenticated users to list jobs; do not mix mutually untrusted users or sensitive payloads in this prototype.

Run `bun test` for the original broker tests and the added console API tests. The supplied broker core and worker poller are unchanged. The UI uses plain HTML/CSS/JS served by Bun, without React or Vite. The Arena preview was not available as inspectable rendered content during implementation, so this is a reconstruction from the requested design features, not a pixel-identical port. Bun was unavailable in the build environment; browser and Bun integration tests remain to be run locally.
