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
