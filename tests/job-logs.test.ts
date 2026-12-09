// Tests for job logs: the lease holder appends Pi transcripts / stdout to
// the broker, the console reads them back. Covers lease ownership, fencing,
// the 512 KiB stored-log cap (oldest content dropped first), and the HTTP
// endpoints incl. auth. Run with: bun test

import { Database } from "bun:sqlite";
import { describe, expect, test } from "bun:test";
import { Broker, isBrokerError, trimLogToCap } from "../src/broker";
import { createServer } from "../src/server";
import { tokenStoreFromObject } from "../src/tokens";
import type { Job } from "../src/types";

const CAP = "demo.health.read.v1";

function testBroker(opts: { maxLogBytes?: number; now?: () => number } = {}): Broker {
  return new Broker({ db: new Database(":memory:"), leaseMs: 60_000, now: opts.now, maxLogBytes: opts.maxLogBytes });
}

function submitOk(broker: Broker): Job {
  const result = broker.submit({
    capability: CAP,
    targetAlias: "target-main",
    payload: {},
    requester: "worker-a",
  });
  if (isBrokerError(result)) throw new Error(`submit failed: ${result.message}`);
  return result;
}

function leaseOk(broker: Broker, worker = "worker-a"): Job {
  const leased = broker.lease(worker, [CAP]);
  if (!leased) throw new Error("lease failed");
  return leased;
}

describe("trimLogToCap", () => {
  test("short text is untouched; long text keeps the newest bytes", () => {
    expect(trimLogToCap("hello", 100)).toBe("hello");
    const text = "a".repeat(50) + "b".repeat(50);
    expect(trimLogToCap(text, 50)).toBe("b".repeat(50));
  });

  test("cut never splits a multi-byte character", () => {
    // 60 × "é" (2 bytes each = 120 bytes); cap 100 keeps 50 whole chars.
    const text = "é".repeat(60);
    const out = trimLogToCap(text, 100);
    expect(out).toBe("é".repeat(50));
    expect(Buffer.byteLength(out, "utf8")).toBe(100);
  });
});

describe("appendJobLog / getJobLog", () => {
  test("round-trip: append then read back, with source header", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const leased = leaseOk(broker);
    const res = broker.appendJobLog(job.id, "worker-a", leased.generation, "pi did the thing", "pi-hook");
    expect(isBrokerError(res)).toBe(false);
    const stored = broker.getJobLog(job.id);
    expect(stored).not.toBeNull();
    expect(stored!.log).toContain("[pi-hook · ");
    expect(stored!.log).toContain("pi did the thing");
    broker.close();
  });

  test("two appends accumulate in order", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const leased = leaseOk(broker);
    broker.appendJobLog(job.id, "worker-a", leased.generation, "first chunk", "pi-hook");
    broker.appendJobLog(job.id, "worker-a", leased.generation, "second chunk", "pi-stdout");
    const stored = broker.getJobLog(job.id);
    const first = stored!.log.indexOf("first chunk");
    const second = stored!.log.indexOf("second chunk");
    expect(first).toBeGreaterThanOrEqual(0);
    expect(second).toBeGreaterThan(first);
    broker.close();
  });

  test("stored log is capped, oldest content dropped first", () => {
    const broker = testBroker({ maxLogBytes: 100 });
    const job = submitOk(broker);
    const leased = leaseOk(broker);
    broker.appendJobLog(job.id, "worker-a", leased.generation, "A".repeat(80), "pi-hook");
    broker.appendJobLog(job.id, "worker-a", leased.generation, "B".repeat(80), "pi-stdout");
    const stored = broker.getJobLog(job.id);
    expect(Buffer.byteLength(stored!.log, "utf8")).toBeLessThanOrEqual(100);
    expect(stored!.log).toContain("B".repeat(10)); // newest chunk survives
    expect(stored!.log).not.toContain("A".repeat(10)); // oldest chunk is gone
    broker.close();
  });

  test("getJobLog is null when no log was ever posted", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    expect(broker.getJobLog(job.id)).toBeNull();
    broker.close();
  });

  test("unknown job: 404", () => {
    const broker = testBroker();
    const res = broker.appendJobLog("no-such-job", "worker-a", 1, "x");
    expect(isBrokerError(res)).toBe(true);
    if (isBrokerError(res)) expect(res.status).toBe(404);
    broker.close();
  });

  test("pending job (not leased): 409 not_leased", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const res = broker.appendJobLog(job.id, "worker-a", 0, "x");
    expect(isBrokerError(res)).toBe(true);
    if (isBrokerError(res)) {
      expect(res.status).toBe(409);
      expect(res.code).toBe("not_leased");
    }
    broker.close();
  });

  test("another worker cannot write to the lease: 409 not_leased", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    leaseOk(broker, "worker-a");
    const res = broker.appendJobLog(job.id, "worker-b", 1, "x");
    expect(isBrokerError(res)).toBe(true);
    if (isBrokerError(res)) {
      expect(res.status).toBe(409);
      expect(res.code).toBe("not_leased");
    }
    broker.close();
  });

  test("stale generation cannot write: 409 stale_generation", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const leased = leaseOk(broker);
    const res = broker.appendJobLog(job.id, "worker-a", leased.generation + 5, "x");
    expect(isBrokerError(res)).toBe(true);
    if (isBrokerError(res)) {
      expect(res.status).toBe(409);
      expect(res.code).toBe("stale_generation");
    }
    broker.close();
  });

  test("empty or non-string log: 400", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const leased = leaseOk(broker);
    expect(isBrokerError(broker.appendJobLog(job.id, "worker-a", leased.generation, ""))).toBe(true);
    expect(isBrokerError(broker.appendJobLog(job.id, "worker-a", leased.generation, 42))).toBe(true);
    broker.close();
  });

  test("oversized single upload: 413", () => {
    const broker = testBroker();
    const job = submitOk(broker);
    const leased = leaseOk(broker);
    const res = broker.appendJobLog(job.id, "worker-a", leased.generation, "x".repeat(640 * 1024 + 1));
    expect(isBrokerError(res)).toBe(true);
    if (isBrokerError(res)) expect(res.status).toBe(413);
    broker.close();
  });
});

describe("job logs over HTTP", () => {
  const tokens = tokenStoreFromObject({
    ["a".repeat(32)]: { workerId: "worker-a", submit: [CAP], work: [CAP] },
    ["b".repeat(32)]: { workerId: "worker-b", submit: [], work: [CAP] },
  });
  const authA = { authorization: `Bearer ${"a".repeat(32)}`, "content-type": "application/json" };
  const authB = { authorization: `Bearer ${"b".repeat(32)}`, "content-type": "application/json" };

  async function startServer() {
    const broker = testBroker();
    const { url, stop } = createServer({ broker, tokens, port: 0, hostname: "127.0.0.1", sweepMs: 60_000 });
    return { broker, url, stop };
  }

  async function leaseJob(url: string): Promise<{ id: string; generation: number }> {
    const submitted = await fetch(`${url}/v1/jobs`, {
      method: "POST",
      headers: authA,
      body: JSON.stringify({ capability: CAP, targetAlias: "target-main", payload: {} }),
    });
    const { job } = (await submitted.json()) as { job: Job };
    const leased = await fetch(`${url}/v1/workers/lease`, {
      method: "POST",
      headers: authB,
      body: JSON.stringify({ capabilities: [CAP] }),
    });
    const { job: leasedJob } = (await leased.json()) as { job: Job };
    expect(leasedJob.id).toBe(job.id);
    return { id: job.id, generation: leasedJob.generation };
  }

  test("lease holder posts, console token reads back", async () => {
    const { url, stop } = await startServer();
    try {
      const { id, generation } = await leaseJob(url);
      const posted = await fetch(`${url}/v1/jobs/${id}/logs`, {
        method: "POST",
        headers: authB,
        body: JSON.stringify({ generation, log: "hook transcript here", source: "pi-hook" }),
      });
      expect(posted.status).toBe(200);
      const read = await fetch(`${url}/v1/jobs/${id}/logs`, { headers: authA });
      expect(read.status).toBe(200);
      const body = (await read.json()) as { log: string };
      expect(body.log).toContain("hook transcript here");
    } finally {
      stop();
    }
  });

  test("GET before any log: 404; unknown job: 404", async () => {
    const { url, stop } = await startServer();
    try {
      const submitted = await fetch(`${url}/v1/jobs`, {
        method: "POST",
        headers: authA,
        body: JSON.stringify({ capability: CAP, targetAlias: "target-main", payload: {} }),
      });
      const { job } = (await submitted.json()) as { job: Job };
      const empty = await fetch(`${url}/v1/jobs/${job.id}/logs`, { headers: authA });
      expect(empty.status).toBe(404);
      const missing = await fetch(`${url}/v1/jobs/no-such-job/logs`, { headers: authA });
      expect(missing.status).toBe(404);
    } finally {
      stop();
    }
  });

  test("a non-holder token gets 409; no token gets 401", async () => {
    const { url, stop } = await startServer();
    try {
      const { id, generation } = await leaseJob(url);
      // worker-a holds no lease for this job (worker-b does).
      const denied = await fetch(`${url}/v1/jobs/${id}/logs`, {
        method: "POST",
        headers: authA,
        body: JSON.stringify({ generation, log: "x" }),
      });
      expect(denied.status).toBe(409);
      const noAuth = await fetch(`${url}/v1/jobs/${id}/logs`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ generation, log: "x" }),
      });
      expect(noAuth.status).toBe(401);
      const noAuthGet = await fetch(`${url}/v1/jobs/${id}/logs`);
      expect(noAuthGet.status).toBe(401);
    } finally {
      stop();
    }
  });

  test("missing generation or log: 400", async () => {
    const { url, stop } = await startServer();
    try {
      const { id } = await leaseJob(url);
      const bad = await fetch(`${url}/v1/jobs/${id}/logs`, {
        method: "POST",
        headers: authB,
        body: JSON.stringify({ log: "x" }),
      });
      expect(bad.status).toBe(400);
    } finally {
      stop();
    }
  });
});
