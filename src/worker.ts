// Example worker poller: pulls jobs from the broker on a scheduler interval,
// runs a local capability handler, and reports a bounded structured result.
//
// Built-in capabilities:
//   - `demo.health.read.v1` — in-memory demo check; no network, no files.
//   - `pi.task.run.v1` — runs one non-interactive Pi task on this machine
//     (`pi -p`, prompt as an argv element, never a shell) and reports a
//     bounded result. Pi's model comes from this machine's own Pi config;
//     the worker never sets or embeds API keys.
//
// A real worker replaces `runCapability` with local adapters that are listed
// in its manifest, and keeps its own credentials in its own local store —
// never in the broker.
//
// Configuration (environment):
//   BROKER_URL          default http://127.0.0.1:3000
//   WORKER_TOKEN        per-worker token (from the broker operator)
//   WORKER_MANIFEST     path to the capability manifest (default: ./examples/worker-manifest.example.yaml)
//   POLL_INTERVAL_MS    scheduler interval (default 60000 — one minute)
//   HEARTBEAT_MS        heartbeat interval while working (default 60000)

import { readFileSync, statSync } from "node:fs";
import { byteLength, isValidCapability, type JobResult } from "./types";

const BROKER_URL = (process.env.BROKER_URL ?? "http://127.0.0.1:3000").replace(/\/$/, "");
const TOKEN = process.env.WORKER_TOKEN ?? "";
const MANIFEST_PATH = process.env.WORKER_MANIFEST ?? "./examples/worker-manifest.example.yaml";
const POLL_INTERVAL_MS = Number(process.env.POLL_INTERVAL_MS ?? "60000");
const HEARTBEAT_MS = Number(process.env.HEARTBEAT_MS ?? "60000");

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
    case PI_TASK_CAPABILITY:
      return runPiTask(job);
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

// --- pi.task.run.v1 ---------------------------------------------------------
// Runs one non-interactive Pi task on this machine and reports a bounded
// result. Verified against Pi 1.8.0 (@earendil-works/pi-coding-agent):
//   pi -p "<prompt>"              non-interactive one-shot, process and exit
//   pi -p --model provider/id     model selection (provider/id form)
//   pi -p --no-session            ephemeral run, no session saved
// The prompt travels as an argv element — never through a shell — and stdin
// is closed, because with a pipe open `pi -p` waits on stdin instead of
// exiting. 9Router is not a built-in Pi provider: the laptop's Pi must have
// it configured as a compatible endpoint in its own models.json (baseUrl +
// apiKey from the laptop's own env/auth); the worker never sets API keys.
// If the payload omits `model`, Pi uses its configured default.

export const PI_TASK_CAPABILITY = "pi.task.run.v1";
const PI_TASK_MAX_PROMPT_CHARS = 8000;
const PI_TASK_DEFAULT_TIMEOUT_MS = 600_000; // 10 minutes
const PI_TASK_MAX_TIMEOUT_MS = 1_800_000; // 30 minutes
const PI_TASK_MIN_TIMEOUT_MS = 1_000;
const PI_TASK_MAX_OUTPUT_CHARS = 4096;
const PI_TASK_MAX_ERROR_CHARS = 1024;
const PI_TASK_MAX_SUMMARY_BYTES = 4000; // broker rejects larger summaries
// Full log kept for the broker log endpoint (the summary above stays 4 KB).
// Stdout + stderr together stay under the broker's 512 KiB stored-log cap.
const PI_TASK_MAX_LOG_STDOUT_CHARS = 448 * 1024;
const PI_TASK_MAX_LOG_STDERR_CHARS = 64 * 1024;
const PI_TASK_MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._/:-]{0,127}$/;

export interface PiTaskInput {
  prompt: string;
  workdir: string;
  timeoutMs: number;
  model: string | null;
}

export function validatePiTaskPayload(
  payload: Record<string, unknown>,
): { ok: true; input: PiTaskInput } | { ok: false; error: string } {
  const prompt = payload.prompt;
  if (typeof prompt !== "string" || prompt.trim().length === 0) {
    return { ok: false, error: "prompt must be a non-empty string" };
  }
  if (prompt.length > PI_TASK_MAX_PROMPT_CHARS) {
    return { ok: false, error: `prompt exceeds ${PI_TASK_MAX_PROMPT_CHARS} characters` };
  }
  let workdir: string;
  if (payload.workdir === undefined) {
    workdir = process.env.HOME ?? process.cwd();
  } else if (typeof payload.workdir === "string" && payload.workdir.length > 0) {
    workdir = payload.workdir;
  } else {
    return { ok: false, error: "workdir must be a non-empty string" };
  }
  try {
    if (!statSync(workdir).isDirectory()) return { ok: false, error: "workdir is not a directory" };
  } catch {
    return { ok: false, error: "workdir does not exist" };
  }
  let timeoutMs = PI_TASK_DEFAULT_TIMEOUT_MS;
  if (payload.timeoutMs !== undefined) {
    if (typeof payload.timeoutMs !== "number" || !Number.isFinite(payload.timeoutMs)) {
      return { ok: false, error: "timeoutMs must be a number" };
    }
    timeoutMs = Math.floor(payload.timeoutMs);
    if (timeoutMs < PI_TASK_MIN_TIMEOUT_MS || timeoutMs > PI_TASK_MAX_TIMEOUT_MS) {
      return {
        ok: false,
        error: `timeoutMs must be between ${PI_TASK_MIN_TIMEOUT_MS} and ${PI_TASK_MAX_TIMEOUT_MS}`,
      };
    }
  }
  let model: string | null = null;
  if (payload.model !== undefined && payload.model !== null) {
    if (typeof payload.model !== "string" || !PI_TASK_MODEL_RE.test(payload.model)) {
      return { ok: false, error: "model must be a provider/model pattern" };
    }
    model = payload.model;
  }
  return { ok: true, input: { prompt, workdir, timeoutMs, model } };
}

/** Read a pipe, storing at most maxChars; keep draining past the cap so a
 *  chatty child never blocks on a full pipe. */
async function readCapped(
  stream: ReadableStream<Uint8Array> | null,
  maxChars: number,
): Promise<{ text: string; truncated: boolean }> {
  if (!stream) return { text: "", truncated: false };
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let text = "";
  let truncated = false;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!truncated) {
        text += decoder.decode(value, { stream: true });
        if (text.length > maxChars) {
          text = text.slice(0, maxChars);
          truncated = true;
        }
      }
    }
    if (!truncated) text += decoder.decode();
  } finally {
    reader.releaseLock();
  }
  return { text, truncated };
}

/** Shrink `output` first, then `error`, until the summary JSON fits the
 *  broker's 4 KB summary bound (multibyte output can exceed it even when
 *  the character caps hold). `reserve` leaves room for truncation markers
 *  appended afterwards. */
function fitSummary(summary: Record<string, unknown>, reserve = 0): Record<string, unknown> {
  const budget = PI_TASK_MAX_SUMMARY_BYTES - reserve;
  for (const field of ["output", "error"] as const) {
    while (
      byteLength(JSON.stringify(summary)) > budget &&
      typeof summary[field] === "string" &&
      (summary[field] as string).length > 0
    ) {
      const s = summary[field] as string;
      summary[field] = s.slice(0, Math.max(0, s.length - 256));
    }
  }
  return summary;
}

/** Ship a Pi run's full log to the broker. Best-effort by design: a failed
 *  upload is logged locally and never fails the job — the bounded summary
 *  in `complete` is the delivery the job depends on. Exported for tests. */
export async function postJobLog(
  brokerUrl: string,
  token: string,
  jobId: string,
  generation: number,
  log: string,
  source: string,
): Promise<void> {
  if (!log) return;
  try {
    const res = await fetch(`${brokerUrl.replace(/\/$/, "")}/v1/jobs/${encodeURIComponent(jobId)}/logs`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
      body: JSON.stringify({ generation, log, source }),
    });
    if (!res.ok) console.error(`log upload failed: HTTP ${res.status}`);
  } catch (e) {
    console.error("log upload error (job result unaffected)", e);
  }
}

export async function runPiTask(job: LeasedJob): Promise<JobResult> {
  const started = Date.now();
  const modelLabel = (m: string | null) => m ?? "default";
  const validated = validatePiTaskPayload(job.payload);
  if (!validated.ok) {
    return {
      capability: job.capability,
      targetAlias: job.targetAlias,
      status: "failed",
      summary: {},
      errorCode: "invalid_payload",
    };
  }
  const { prompt, workdir, timeoutMs, model } = validated.input;
  const argv = [
    "pi",
    "-p",
    "--no-session",
    ...(model ? ["--model", model] : []),
    "--",
    prompt,
  ];
  let proc: ReturnType<typeof Bun.spawn>;
  try {
    // Pass env explicitly: Bun resolves the binary from the env given here,
    // so the worker always uses the PATH it was started with. The FLEET_*
    // vars let an installed Pi log hook (examples/pi-fleet-log-hook.ts)
    // ship the session transcript to this same job's log endpoint; they
    // carry no secrets beyond the worker token the child already inherits.
    proc = Bun.spawn(argv, {
      cwd: workdir,
      stdin: "ignore",
      stdout: "pipe",
      stderr: "pipe",
      env: {
        ...process.env,
        FLEET_BROKER_URL: BROKER_URL,
        FLEET_JOB_ID: job.id,
        FLEET_JOB_GENERATION: String(job.generation),
      },
    });
  } catch (e) {
    if ((e as { code?: unknown })?.code === "ENOENT") {
      return {
        capability: job.capability,
        targetAlias: job.targetAlias,
        status: "failed",
        summary: { ok: false, model: modelLabel(model), durationMs: Date.now() - started },
        errorCode: "pi_not_found",
      };
    }
    throw e; // Unexpected spawn failure: effect_unknown via pollOnce.
  }
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    try {
      proc.kill(9);
    } catch {
      // Already gone; the exit path below reports what happened.
    }
  }, timeoutMs);
  try {
    // Wait for the process to exit, then give the pipes a brief grace
    // period to flush. A killed process's children can hold the pipe open
    // indefinitely, so the reads must not be awaited forever.
    // The pipes are read at the full-log caps; the bounded summary below
    // is sliced out of that full text, so one read serves both.
    const reads = Promise.all([
      readCapped(proc.stdout, PI_TASK_MAX_LOG_STDOUT_CHARS),
      readCapped(proc.stderr, PI_TASK_MAX_LOG_STDERR_CHARS),
    ]);
    const exitCode = await proc.exited;
    const drained = await Promise.race([
      reads.then((v) => ({ done: true as const, v })),
      new Promise<{ done: false }>((resolve) => setTimeout(() => resolve({ done: false }), 1000)),
    ]);
    const outFull = drained.done ? drained.v[0] : { text: "", truncated: true };
    const errFull = drained.done ? drained.v[1] : { text: "", truncated: true };
    // Summary slices: first 4 KiB / 1 KiB of the full text.
    const out = {
      text: outFull.text.slice(0, PI_TASK_MAX_OUTPUT_CHARS),
      truncated: outFull.text.length > PI_TASK_MAX_OUTPUT_CHARS || outFull.truncated,
    };
    const err = {
      text: errFull.text.slice(0, PI_TASK_MAX_ERROR_CHARS),
      truncated: errFull.text.length > PI_TASK_MAX_ERROR_CHARS || errFull.truncated,
    };
    const durationMs = Date.now() - started;
    const reserve = (out.truncated ? 25 : 0) + (err.truncated ? 25 : 0);
    const summary = fitSummary(
      {
        ok: exitCode === 0 && !timedOut,
        exitCode,
        durationMs,
        model: modelLabel(model),
        output: out.text,
        ...(err.text ? { error: err.text } : {}),
      },
      reserve,
    );
    // Truncation markers go on after fitting, so the fit loop cannot trim
    // them off the tail.
    if (out.truncated) summary.output = `${summary.output as string}\n…[output truncated]`;
    if (err.truncated && typeof summary.error === "string") {
      summary.error = `${summary.error}\n…[stderr truncated]`;
    }
    // Full log for the hub: all of stdout, then stderr under its own
    // marker. Ships best-effort; a failed upload never changes the result.
    const logText = outFull.text + (errFull.text ? `\n[stderr]\n${errFull.text}` : "");
    let status: "completed" | "failed";
    let errorCode: string | undefined;
    if (timedOut) {
      status = "failed";
      errorCode = "timeout";
    } else if (exitCode === 0) {
      status = "completed";
    } else {
      status = "failed";
      errorCode = "pi_failed";
    }
    await postJobLog(BROKER_URL, TOKEN, job.id, job.generation, logText, "pi-stdout");
    return {
      capability: job.capability,
      targetAlias: job.targetAlias,
      status,
      summary,
      ...(errorCode ? { errorCode } : {}),
    };
  } finally {
    clearTimeout(timer);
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
  if (!TOKEN) {
    console.error("WORKER_TOKEN is not set");
    process.exit(1);
  }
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

if (import.meta.main) {
  main();
}
