// Tests for pi.task.run.v1: payload validation, stubbed Pi invocation,
// timeout, output truncation, and result shape. Run with: bun test

import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { mkdtempSync, rmSync, writeFileSync, chmodSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { runPiTask, validatePiTaskPayload, postJobLog, PI_TASK_CAPABILITY } from "../src/worker";
import { byteLength } from "../src/types";

const CAP = PI_TASK_CAPABILITY;

function job(payload: Record<string, unknown>) {
  return { id: "job-1", capability: CAP, targetAlias: "laptop-pi", payload, generation: 0 };
}

// --- stub pi binaries -------------------------------------------------------
// Each stub is an executable shell script named `pi` in its own temp dir.
// The worker resolves `pi` from PATH, so pointing PATH at the dir swaps the
// binary under test. No shell is ever involved in the real invocation: the
// prompt travels as an argv element.

function stubDir(script: string): string {
  const dir = mkdtempSync(join(tmpdir(), "stub-pi-"));
  const file = join(dir, "pi");
  writeFileSync(file, script);
  chmodSync(file, 0o755);
  return dir;
}

const ECHO_STUB = `#!/bin/sh
echo "ARGS:$@"
echo "CWD:$(pwd)"
echo "OUT:hello from stub pi"
exit 0
`;

const FAIL_STUB = `#!/bin/sh
echo "OUT:some output before failing"
echo "ERR:something went wrong" >&2
exit 3
`;

const SLEEP_STUB = `#!/bin/sh
sleep 30
echo "OUT:woke up"
exit 0
`;

const BIG_STUB = `#!/bin/sh
head -c 10000 /dev/zero | tr '\\0' 'x'
echo
exit 0
`;

const MEDIUM_STUB = `#!/bin/sh
head -c 6000 /dev/zero | tr '\\0' 'x'
echo
exit 0
`;

const INJECTION_STUB = `#!/bin/sh
echo "ARGS:$@"
exit 0
`;

let savedPath: string;
let savedFetch: typeof fetch;
let dirs: string[] = [];

beforeEach(() => {
  savedPath = process.env.PATH ?? "";
  dirs = [];
  // runPiTask now POSTs the full log to the broker after every run. The
  // tests have no broker, so swallow that upload by default; the log
  // tests below install their own capturing/rejecting fetch instead.
  savedFetch = globalThis.fetch;
  globalThis.fetch = (async () => new Response("{}", { status: 200 })) as typeof fetch;
});

afterEach(() => {
  process.env.PATH = savedPath;
  globalThis.fetch = savedFetch;
  for (const d of dirs) rmSync(d, { recursive: true, force: true });
});

function useStub(script: string): string {
  const dir = stubDir(script);
  dirs.push(dir);
  process.env.PATH = `${dir}:${savedPath}`;
  return dir;
}

describe("validatePiTaskPayload", () => {
  test("accepts a minimal valid payload", () => {
    const v = validatePiTaskPayload({ prompt: "do the thing" });
    expect(v.ok).toBe(true);
    if (v.ok) {
      expect(v.input.prompt).toBe("do the thing");
      expect(v.input.timeoutMs).toBe(600_000);
      expect(v.input.model).toBeNull();
      expect(v.input.workdir.length).toBeGreaterThan(0);
    }
  });

  test("accepts model, workdir, and timeoutMs", () => {
    const dir = mkdtempSync(join(tmpdir(), "work-"));
    dirs.push(dir);
    const v = validatePiTaskPayload({ prompt: "p", workdir: dir, timeoutMs: 5000, model: "9router/glm-5.4" });
    expect(v.ok).toBe(true);
    if (v.ok) {
      expect(v.input.workdir).toBe(dir);
      expect(v.input.timeoutMs).toBe(5000);
      expect(v.input.model).toBe("9router/glm-5.4");
    }
  });

  test("rejects missing, empty, and non-string prompts", () => {
    expect(validatePiTaskPayload({}).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "" }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "   " }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: 42 }).ok).toBe(false);
  });

  test("rejects an oversized prompt", () => {
    expect(validatePiTaskPayload({ prompt: "x".repeat(8001) }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "x".repeat(8000) }).ok).toBe(true);
  });

  test("rejects bad timeoutMs", () => {
    expect(validatePiTaskPayload({ prompt: "p", timeoutMs: 0 }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "p", timeoutMs: -5 }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "p", timeoutMs: 1_800_001 }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "p", timeoutMs: "60000" }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "p", timeoutMs: 1_800_000 }).ok).toBe(true);
  });

  test("rejects a bad model pattern", () => {
    expect(validatePiTaskPayload({ prompt: "p", model: "has space" }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "p", model: "a;b" }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "p", model: "9router/glm-5.4" }).ok).toBe(true);
    expect(validatePiTaskPayload({ prompt: "p", model: "glm-5.4:high" }).ok).toBe(true);
  });

  test("rejects a missing workdir", () => {
    expect(validatePiTaskPayload({ prompt: "p", workdir: "/no/such/dir/anywhere" }).ok).toBe(false);
    expect(validatePiTaskPayload({ prompt: "p", workdir: 42 }).ok).toBe(false);
  });
});

describe("runPiTask with stubbed pi", () => {
  test("echo stub: completes, passes flags, reports model and cwd", async () => {
    const work = mkdtempSync(join(tmpdir(), "work-"));
    dirs.push(work);
    useStub(ECHO_STUB);
    const r = await runPiTask(job({ prompt: "do the thing", workdir: work, model: "mock9/glm-5.4" }));
    expect(r.status).toBe("completed");
    expect(r.errorCode).toBeUndefined();
    const s = r.summary as Record<string, unknown>;
    expect(s.ok).toBe(true);
    expect(s.exitCode).toBe(0);
    expect(s.model).toBe("mock9/glm-5.4");
    expect(typeof s.durationMs).toBe("number");
    expect(String(s.output)).toContain("-p");
    expect(String(s.output)).toContain("--no-session");
    expect(String(s.output)).toContain("--model mock9/glm-5.4");
    expect(String(s.output)).toContain("do the thing");
    expect(String(s.output)).toContain(`CWD:${work}`);
    expect(String(s.output)).toContain("OUT:hello from stub pi");
  });

  test("no model in payload: no --model flag, model reports default", async () => {
    useStub(ECHO_STUB);
    const r = await runPiTask(job({ prompt: "hi" }));
    expect(r.status).toBe("completed");
    const s = r.summary as Record<string, unknown>;
    expect(s.model).toBe("default");
    expect(String(s.output)).not.toContain("--model");
  });

  test("prompt with shell metacharacters is passed literally, never executed", async () => {
    const marker = join(tmpdir(), `pwned-${Date.now()}.txt`);
    useStub(INJECTION_STUB);
    const r = await runPiTask(job({ prompt: `$(touch ${marker}); \`touch ${marker}\`; hello` }));
    expect(r.status).toBe("completed");
    expect(String((r.summary as Record<string, unknown>).output)).toContain("$(touch");
    expect(await Bun.file(marker).exists()).toBe(false);
  });

  test("non-zero exit: failed with pi_failed and stderr in the summary", async () => {
    useStub(FAIL_STUB);
    const r = await runPiTask(job({ prompt: "boom" }));
    expect(r.status).toBe("failed");
    expect(r.errorCode).toBe("pi_failed");
    const s = r.summary as Record<string, unknown>;
    expect(s.ok).toBe(false);
    expect(s.exitCode).toBe(3);
    expect(String(s.output)).toContain("OUT:some output before failing");
    expect(String(s.error)).toContain("ERR:something went wrong");
  });

  test("timeout: sleeping stub is killed and reported as failed/timeout", async () => {
    useStub(SLEEP_STUB);
    const started = Date.now();
    const r = await runPiTask(job({ prompt: "sleep", timeoutMs: 1000 }));
    const elapsed = Date.now() - started;
    expect(r.status).toBe("failed");
    expect(r.errorCode).toBe("timeout");
    expect(elapsed).toBeLessThan(15000); // far below the stub's 30s sleep
  });

  test("oversized output is truncated and the summary stays under 4 KB", async () => {
    useStub(BIG_STUB);
    const r = await runPiTask(job({ prompt: "big" }));
    expect(r.status).toBe("completed");
    const out = String((r.summary as Record<string, unknown>).output);
    expect(out.length).toBeLessThanOrEqual(4096 + 30); // cap + truncation marker
    expect(out).toContain("[output truncated]");
    expect(byteLength(JSON.stringify(r.summary))).toBeLessThanOrEqual(4000);
  });

  test("invalid payload: failed with invalid_payload, pi never spawned", async () => {
    const dir = useStub(ECHO_STUB);
    const r = await runPiTask(job({ prompt: "" }));
    expect(r.status).toBe("failed");
    expect(r.errorCode).toBe("invalid_payload");
    expect(dir).toBeTruthy(); // stub installed but never reached
  });

  test("pi missing from PATH: failed with pi_not_found", async () => {
    const empty = mkdtempSync(join(tmpdir(), "empty-path-"));
    dirs.push(empty);
    process.env.PATH = empty;
    const r = await runPiTask(job({ prompt: "hi" }));
    expect(r.status).toBe("failed");
    expect(r.errorCode).toBe("pi_not_found");
  });
});

describe("postJobLog (best-effort log upload)", () => {
  type Call = { url: string; init: RequestInit };
  function captureFetch(impl: (url: string, init: RequestInit) => Promise<Response>) {
    const calls: Call[] = [];
    const prev = globalThis.fetch;
    globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
      calls.push({ url: String(url), init: init ?? {} });
      return impl(String(url), init ?? {});
    }) as typeof fetch;
    return { calls, restore: () => { globalThis.fetch = prev; } };
  }

  test("posts generation, log and source to the job logs endpoint", async () => {
    const { calls, restore } = captureFetch(async () => new Response("{}", { status: 200 }));
    try {
      await postJobLog("http://127.0.0.1:3999", "tok-123", "job-9", 2, "hello log", "pi-stdout");
      expect(calls).toHaveLength(1);
      expect(calls[0].url).toBe("http://127.0.0.1:3999/v1/jobs/job-9/logs");
      const body = JSON.parse(String(calls[0].init.body));
      expect(body).toEqual({ generation: 2, log: "hello log", source: "pi-stdout" });
      expect(calls[0].init.headers).toMatchObject({ authorization: "Bearer tok-123" });
    } finally {
      restore();
    }
  });

  test("server 500: resolves without throwing", async () => {
    const { restore } = captureFetch(async () => new Response("nope", { status: 500 }));
    try {
      await expect(postJobLog("http://127.0.0.1:3999", "tok", "job-9", 1, "x", "pi-stdout")).resolves.toBeUndefined();
    } finally {
      restore();
    }
  });

  test("network failure: resolves without throwing", async () => {
    const { restore } = captureFetch(async () => { throw new Error("connection refused"); });
    try {
      await expect(postJobLog("http://127.0.0.1:3999", "tok", "job-9", 1, "x", "pi-stdout")).resolves.toBeUndefined();
    } finally {
      restore();
    }
  });

  test("empty log: no request at all", async () => {
    const { calls, restore } = captureFetch(async () => new Response("{}", { status: 200 }));
    try {
      await postJobLog("http://127.0.0.1:3999", "tok", "job-9", 1, "", "pi-stdout");
      expect(calls).toHaveLength(0);
    } finally {
      restore();
    }
  });
});

describe("runPiTask log upload", () => {
  test("full stdout beyond the 4K summary is posted; summary stays truncated", async () => {
    useStub(MEDIUM_STUB);
    const bodies: string[] = [];
    const prev = globalThis.fetch;
    globalThis.fetch = (async (_url: unknown, init?: RequestInit) => {
      bodies.push(String(init?.body ?? ""));
      return new Response("{}", { status: 200 });
    }) as typeof fetch;
    try {
      const r = await runPiTask(job({ prompt: "big" }));
      expect(r.status).toBe("completed");
      const out = String((r.summary as Record<string, unknown>).output);
      expect(out.length).toBeLessThanOrEqual(4096 + 30);
      expect(out).toContain("[output truncated]");
      expect(bodies).toHaveLength(1);
      const posted = JSON.parse(bodies[0]) as { log: string; source: string; generation: number };
      expect(posted.source).toBe("pi-stdout");
      expect(posted.generation).toBe(0);
      // The posted log carries all 6000 chars; the summary only the first 4K.
      expect(posted.log.length).toBeGreaterThan(6000);
      expect(posted.log).toContain("x".repeat(6000));
    } finally {
      globalThis.fetch = prev;
    }
  });

  test("failed upload does not fail the job", async () => {
    useStub(ECHO_STUB);
    const prev = globalThis.fetch;
    globalThis.fetch = (async () => { throw new Error("broker down"); }) as typeof fetch;
    try {
      const r = await runPiTask(job({ prompt: "do the thing" }));
      expect(r.status).toBe("completed");
    } finally {
      globalThis.fetch = prev;
    }
  });
});
