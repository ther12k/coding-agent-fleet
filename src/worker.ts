// Example worker poller: pulls jobs from the broker on a scheduler interval,
// runs a local capability handler, and reports a bounded structured result.
//
// This is a demo worker. Its only built-in capability is the in-memory
// `demo.health.read.v1` check — it makes no network calls and touches no
// files besides its own capability manifest. A real worker replaces
// `runCapability` with local adapters that are listed in its manifest, and
// keeps its own credentials in its own local store — never in the broker.
//
// Configuration (environment):
//   BROKER_URL          default http://127.0.0.1:3000
//   WORKER_TOKEN        per-worker token (from the broker operator)
//   WORKER_MANIFEST     path to the capability manifest (default: ./examples/worker-manifest.example.yaml)
//   POLL_INTERVAL_MS    scheduler interval (default 60000 — one minute)
//   HEARTBEAT_MS        heartbeat interval while working (default 60000)

import { readFileSync } from "node:fs";
import { isValidCapability, type JobResult } from "./types";

const BROKER_URL = (process.env.BROKER_URL ?? "http://127.0.0.1:3000").replace(/\/$/, "");
const TOKEN = process.env.WORKER_TOKEN ?? "";
const MANIFEST_PATH = process.env.WORKER_MANIFEST ?? "./examples/worker-manifest.example.yaml";
const POLL_INTERVAL_MS = Number(process.env.POLL_INTERVAL_MS ?? "60000");
const HEARTBEAT_MS = Number(process.env.HEARTBEAT_MS ?? "60000");

if (!TOKEN) {
  console.error("WORKER_TOKEN is not set");
  process.exit(1);
}

interface LeasedJob {
  id: string;
  capability: string;
  targetAlias: string;
  payload: Record<string, unknown>;
  generation: number;
}

/** Parse the small manifest shape used by examples/worker-manifest.example.yaml. */
function loadManifestCapabilities(path: string): string[] {
  const text = readFileSync(path, "utf8");
  const lines = text.split("\n");
  const capabilities: string[] = [];
  let inCapabilities = false;
  for (const line of lines) {
    if (/^capabilities\s*:/.test(line)) {
      inCapabilities = true;
      continue;
    }
    if (inCapabilities) {
      if (/^\S/.test(line) && !line.startsWith(" ") && !line.startsWith("\t")) break;
      const m = line.match(/^\s*-\s*([A-Za-z0-9._-]+)\s*$/);
      if (m && isValidCapability(m[1])) capabilities.push(m[1]);
    }
  }
  if (capabilities.length === 0) throw new Error(`no capabilities found in manifest ${path}`);
  return capabilities;
}

async function api(path: string, method: string, body?: unknown): Promise<Response> {
  return fetch(`${BROKER_URL}${path}`, {
    method,
    headers: { "content-type": "application/json", authorization: `Bearer ${TOKEN}` },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

/** Local capability handlers. Each returns a bounded structured result. */
async function runCapability(job: LeasedJob): Promise<JobResult> {
  switch (job.capability) {
    case "demo.health.read.v1":
      // Demo only: no network, no filesystem — a fixed, bounded answer.
      return {
        capability: job.capability,
        targetAlias: job.targetAlias,
        status: "completed",
        summary: { checked: true, ok: true, at: new Date().toISOString() },
      };
    default:
      return {
        capability: job.capability,
        targetAlias: job.targetAlias,
        status: "failed",
        summary: {},
        errorCode: "unknown_capability",
      };
  }
}

async function pollOnce(capabilities: string[]): Promise<void> {
  const leaseRes = await api("/v1/workers/lease", "POST", { capabilities });
  if (!leaseRes.ok) {
    console.error(`lease failed: HTTP ${leaseRes.status}`);
    return;
  }
  const { job } = (await leaseRes.json()) as { job: LeasedJob | null };
  if (!job) return; // Nothing to do this tick — the queue simply has no eligible job.
  console.log(`leased job ${job.id} (${job.capability}, generation ${job.generation})`);

  const heartbeat = setInterval(async () => {
    try {
      const res = await api(`/v1/jobs/${job.id}/heartbeat`, "POST", { generation: job.generation });
      if (!res.ok) console.error(`heartbeat failed: HTTP ${res.status} — stopping work`);
    } catch (e) {
      console.error("heartbeat error", e);
    }
  }, HEARTBEAT_MS);

  try {
    let result: JobResult;
    try {
      result = await runCapability(job);
    } catch (e) {
      // The work may or may not have happened. Report effect_unknown and let
      // a human (or a reconciler) decide — never silently retry as if nothing
      // happened.
      result = {
        capability: job.capability,
        targetAlias: job.targetAlias,
        status: "effect_unknown",
        summary: {},
        errorCode: "worker_error",
      };
      console.error("capability handler threw; reporting effect_unknown", e);
    }
    const done = await api(`/v1/jobs/${job.id}/complete`, "POST", { generation: job.generation, result });
    if (!done.ok) {
      // 409 stale_generation means another worker took over the lease; the
      // result is rejected by design and must not be retried here.
      console.error(`complete failed: HTTP ${done.status} ${await done.text()}`);
    } else {
      console.log(`job ${job.id} -> ${result.status}`);
    }
  } finally {
    clearInterval(heartbeat);
  }
}

async function main(): Promise<void> {
  const capabilities = loadManifestCapabilities(MANIFEST_PATH);
  console.log(`worker polling ${BROKER_URL} every ${POLL_INTERVAL_MS}ms for: ${capabilities.join(", ")}`);
  for (;;) {
    try {
      await pollOnce(capabilities);
    } catch (e) {
      console.error("poll error (job stays in the queue)", e);
    }
    await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS));
  }
}

main();
