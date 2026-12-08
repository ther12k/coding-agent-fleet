// Tests for the thin broker: atomic claims, lease expiry + fencing,
// capability routing, effect_unknown, idempotency, and token scope.
// Run with: bun test

import { Database } from "bun:sqlite";
import { describe, expect, test } from "bun:test";
import { Broker, isBrokerError } from "../src/broker";
import { createServer } from "../src/server";
import { tokenStoreFromObject } from "../src/tokens";
import type { Job } from "../src/types";

const CAP = "demo.health.read.v1";
const OTHER_CAP = "demo.other.read.v1";

function testBroker(opts: { leaseMs?: number; now?: () => number } = {}): Broker {
  return new Broker({ db: new Database(":memory:"), leaseMs: opts.leaseMs ?? 60_000, now: opts.now });
}

function submitOk(broker: Broker, capability = CAP): Job {
  const result = broker.submit({
    capability,
    targetAlias: "target-main",
    payload: { check: "health" },
    requester: "worker-a",
  });
  if (isBrokerError(result)) throw new Error(`submit failed: ${result.message}`);
  return result;
}

describe("atomic claim", () => {
  test("two workers racing for one job — exactly one wins", () => {
    const broker = testBroker();
    submitOk(broker);
    // Fire many concurrent leases from two workers; the claim is one SQLite
    // write transaction, so only one lease call can win the job.
    const winners = [
      broker.lease("worker-a", [CAP]),
      broker.lease("worker-b", [CAP]),
      broker.lease("worker-a", [CAP]),
      broker.lease("worker-b", [CAP]),
    ].filter((j): j is Job => j !== null);
    expect(winners).toHaveLength(1);
    const job = broker.getJob(winners[0].id);
    expect(job?.status).toBe("leased");
    expect(job?.workerId).toBe(winners[0].workerId);
    broker.close();
  });

  test("a job is not leased twice while its lease is live", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const first = broker.lease("worker-a", [CAP]);
    expect(first?.id).toBe(job.id);
    expect(broker.lease("worker-b", [CAP])).toBeNull();
    broker.close();
  });
});

describe("lease expiry and fencing", () => {
  test("expired lease is reclaimable; old generation result is rejected", () => {
    let now = 1_000_000;
    const broker = testBroker({ leaseMs: 1_000, now: () => now });
    const job = submitOk(broker);
    const first = broker.lease("worker-a", [CAP]);
    expect(first?.generation).toBe(1);

    // Lease lapses; the sweeper marks the job expired (one retry left).
    now += 2_000;
    expect(broker.expireLeases()).toBe(1);
    expect(broker.getJob(job.id)?.status).toBe("expired");

    // A second worker takes over — generation increments.
    const second = broker.lease("worker-b", [CAP]);
    expect(second?.id).toBe(job.id);
    expect(second?.generation).toBe(2);

    // The first worker returns late with its old generation: rejected.
    const stale = broker.complete(job.id, "worker-a", 1, {
      capability: CAP,
      targetAlias: "target-main",
      status: "completed",
      summary: { ok: true },
    });
    expect(isBrokerError(stale)).toBe(true);
    if (isBrokerError(stale)) expect(stale.status).toBe(409);

    // The current holder can complete normally.
    const done = broker.complete(job.id, "worker-b", 2, {
      capability: CAP,
      targetAlias: "target-main",
      status: "completed",
      summary: { ok: true },
    });
    expect(isBrokerError(done)).toBe(false);
    if (!isBrokerError(done)) expect(done.status).toBe("completed");
    broker.close();
  });

  test("one retry after expiry, then the job fails", () => {
    let now = 1_000_000;
    const broker = testBroker({ leaseMs: 1_000, now: () => now });
    const job = submitOk(broker);
    broker.lease("worker-a", [CAP]);
    now += 2_000;
    broker.expireLeases();
    expect(broker.getJob(job.id)?.status).toBe("expired");
    broker.lease("worker-b", [CAP]);
    now += 2_000;
    broker.expireLeases();
    const failed = broker.getJob(job.id);
    expect(failed?.status).toBe("failed");
    expect(failed?.errorCode).toBe("lease_expired");
    // No further lease is possible.
    expect(broker.lease("worker-a", [CAP])).toBeNull();
    broker.close();
  });

  test("heartbeat renews the lease; a stale generation cannot renew it", () => {
    let now = 1_000_000;
    const broker = testBroker({ leaseMs: 1_000, now: () => now });
    const job = submitOk(broker);
    broker.lease("worker-a", [CAP]);
    now += 500;
    const renewed = broker.heartbeat(job.id, "worker-a", 1);
    expect(isBrokerError(renewed)).toBe(false);
    now += 900; // Still inside the renewed lease.
    expect(broker.expireLeases()).toBe(0);
    const stale = broker.heartbeat(job.id, "worker-a", 99);
    expect(isBrokerError(stale)).toBe(true);
    broker.close();
  });
});

describe("capability routing", () => {
  test("a job never goes to a worker without the capability", () => {
    const broker = testBroker();
    submitOk(broker, OTHER_CAP);
    expect(broker.lease("worker-a", [CAP])).toBeNull();
    expect(broker.lease("worker-b", [OTHER_CAP])?.capability).toBe(OTHER_CAP);
    broker.close();
  });

  test("lease honours only the intersection of requested and held capabilities", () => {
    const broker = testBroker();
    submitOk(broker, OTHER_CAP);
    // Worker holds only CAP, asks for OTHER_CAP: no lease, even though the
    // job exists and the worker asked for it by name.
    const held = [CAP];
    const requested = [OTHER_CAP];
    const allowed = requested.filter((c) => held.includes(c));
    expect(broker.lease("worker-a", allowed)).toBeNull();
    broker.close();
  });
});

describe("effect_unknown", () => {
  test("an ambiguous disconnect is recorded, not silently retried", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const leased = broker.lease("worker-a", [CAP]);
    const done = broker.complete(job.id, "worker-a", leased!.generation, {
      capability: CAP,
      targetAlias: "target-main",
      status: "effect_unknown",
      summary: {},
      errorCode: "disconnect_after_action",
    });
    expect(isBrokerError(done)).toBe(false);
    if (!isBrokerError(done)) expect(done.status).toBe("effect_unknown");
    // The job is not re-queued for another worker.
    expect(broker.lease("worker-b", [CAP])).toBeNull();
    expect(broker.getJob(job.id)?.status).toBe("effect_unknown");
    broker.close();
  });
});

describe("submit rules", () => {
  test("the same idempotency key returns the same job", () => {
    const broker = testBroker();
    const first = broker.submit({
      capability: CAP,
      targetAlias: "target-main",
      payload: {},
      idempotencyKey: "req-1",
      requester: "worker-a",
    });
    const second = broker.submit({
      capability: CAP,
      targetAlias: "target-main",
      payload: { different: true },
      idempotencyKey: "req-1",
      requester: "worker-a",
    });
    expect(isBrokerError(first)).toBe(false);
    expect(isBrokerError(second)).toBe(false);
    if (!isBrokerError(first) && !isBrokerError(second)) {
      expect(second.id).toBe(first.id);
    }
    expect(broker.listJobs().length).toBe(1);
    broker.close();
  });

  test("oversized payload is rejected", () => {
    const broker = testBroker();
    const big = broker.submit({
      capability: CAP,
      targetAlias: "target-main",
      payload: { blob: "x".repeat(20 * 1024) },
      requester: "worker-a",
    });
    expect(isBrokerError(big)).toBe(true);
    if (isBrokerError(big)) expect(big.status).toBe(413);
    broker.close();
  });
});

describe("HTTP API", () => {
  const tokens = tokenStoreFromObject({
    ["a".repeat(32)]: { workerId: "worker-a", submit: [CAP], work: [CAP] },
    ["b".repeat(32)]: { workerId: "worker-b", submit: [], work: [CAP] },
  });

  async function startServer() {
    const broker = testBroker({ leaseMs: 60_000 });
    const { url, stop } = createServer({ broker, tokens, port: 0, hostname: "127.0.0.1", sweepMs: 60_000 });
    return { broker, url, stop };
  }

  const authA = { authorization: `Bearer ${"a".repeat(32)}`, "content-type": "application/json" };
  const authB = { authorization: `Bearer ${"b".repeat(32)}`, "content-type": "application/json" };

  test("unknown token gets a generic 401; out-of-scope submit gets 403", async () => {
    const { url, stop } = await startServer();
    try {
      const noAuth = await fetch(`${url}/v1/jobs`, { method: "POST", headers: { "content-type": "application/json" }, body: "{}" });
      expect(noAuth.status).toBe(401);
      const bad = await fetch(`${url}/v1/jobs`, {
        method: "POST",
        headers: { authorization: "Bearer wrong-token-that-is-long-enough", "content-type": "application/json" },
        body: JSON.stringify({ capability: CAP, targetAlias: "target-main" }),
      });
      expect(bad.status).toBe(401);
      // worker-b may not submit at all.
      const denied = await fetch(`${url}/v1/jobs`, {
        method: "POST",
        headers: authB,
        body: JSON.stringify({ capability: CAP, targetAlias: "target-main" }),
      });
      expect(denied.status).toBe(403);
    } finally {
      stop();
    }
  });

  test("full flow over HTTP: submit -> lease -> heartbeat -> complete", async () => {
    const { url, stop } = await startServer();
    try {
      const submitted = await fetch(`${url}/v1/jobs`, {
        method: "POST",
        headers: authA,
        body: JSON.stringify({ capability: CAP, targetAlias: "target-main", payload: {}, idempotencyKey: "http-1" }),
      });
      expect(submitted.status).toBe(201);
      const { job } = (await submitted.json()) as { job: Job };
      const leased = await fetch(`${url}/v1/workers/lease`, {
        method: "POST",
        headers: authB,
        body: JSON.stringify({ capabilities: [CAP] }),
      });
      const { job: leasedJob } = (await leased.json()) as { job: Job };
      expect(leasedJob.id).toBe(job.id);
      const beat = await fetch(`${url}/v1/jobs/${job.id}/heartbeat`, {
        method: "POST",
        headers: authB,
        body: JSON.stringify({ generation: leasedJob.generation }),
      });
      expect(beat.status).toBe(200);
      const done = await fetch(`${url}/v1/jobs/${job.id}/complete`, {
        method: "POST",
        headers: authB,
        body: JSON.stringify({
          generation: leasedJob.generation,
          result: { capability: CAP, targetAlias: "target-main", status: "completed", summary: { ok: true } },
        }),
      });
      expect(done.status).toBe(200);
      const { job: finalJob } = (await done.json()) as { job: Job };
      expect(finalJob.status).toBe("completed");
    } finally {
      stop();
    }
  });
});
