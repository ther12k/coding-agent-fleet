// HTTP layer for the thin broker. Thin by design: it authenticates, validates
// sizes and shapes, and delegates every decision to the Broker class.

import { Elysia } from "elysia";
import { Broker, isBrokerError } from "./broker";
import { loadTokenStore, type TokenStore } from "./tokens";
import { MAX_BODY_BYTES, MAX_LOG_POST_BYTES, type WorkerToken } from "./types";

export interface ServerOptions {
  broker: Broker;
  tokens: TokenStore;
  port?: number;
  hostname?: string;
  /** Reclaim overdue leases this often (ms). Default: 10_000. */
  sweepMs?: number;
}

const UNAUTHORISED = { error: "unauthorized" };

// CORS: the Space fleet view reads this API from the user's browser, so the
// API must answer preflights and label responses cross-origin. Token auth
// stays the gate; origin is not a trust boundary here.
const CORS_HEADERS = {
  "access-control-allow-origin": "*",
  "access-control-allow-headers": "authorization, content-type",
  "access-control-allow-methods": "GET, POST, OPTIONS",
};

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...CORS_HEADERS },
  });
}

async function readBody(req: Request, maxBytes: number = MAX_BODY_BYTES): Promise<unknown | { error: string }> {
  const text = await req.text();
  if (text.length > maxBytes) return { error: "body too large" };
  if (!text) return {};
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return { error: "body is not valid JSON" };
  }
}

function bearerToken(req: Request): string | null {
  const header = req.headers.get("authorization");
  if (!header || !header.startsWith("Bearer ")) return null;
  return header.slice("Bearer ".length).trim();
}

/** Strip internal fields the API never exposes (none today — kept explicit). */
function publicJob(job: Parameters<typeof json>[1]) {
  return job;
}

export function createServer(options: ServerOptions) {
  const { broker, tokens } = options;
  const port = options.port ?? 3000;
  const hostname = options.hostname ?? "127.0.0.1";

  function authenticate(req: Request): WorkerToken | null {
    const presented = bearerToken(req);
    if (!presented) return null;
    return tokens.lookup(presented);
  }

  const seen = new Map<string, number>();
  async function dispatch(req: Request): Promise<Response> {
      const url = new URL(req.url);
      const path = url.pathname;

      if (req.method === "OPTIONS") {
        return new Response(null, { status: 204, headers: CORS_HEADERS });
      }

      if (req.method === "GET" && path === "/healthz") {
        return json(200, { ok: true });
      }

      if (req.method === "GET" && ["/", "/app.js", "/style.css"].includes(path)) {
        return new Response(Bun.file(new URL(`../console/${path === "/" ? "index.html" : path.slice(1)}`, import.meta.url)), { headers: { "content-type": path === "/" ? "text/html; charset=utf-8" : path.endsWith(".js") ? "text/javascript" : "text/css", ...CORS_HEADERS } });
      }

      // The project board is the repo's KANBAN.md, served as-is (public repo
      // content) so the console renders it without a second copy.
      if (req.method === "GET" && path === "/kanban.md") {
        return new Response(Bun.file(new URL("../KANBAN.md", import.meta.url)), { headers: { "content-type": "text/markdown; charset=utf-8", ...CORS_HEADERS } });
      }
      const token = authenticate(req);
      if (!token) return json(401, UNAUTHORISED);

      if (req.method === "GET" && path === "/v1/fleet") {
        return json(200, { requester: token.workerId, submit: token.submit, workers: (tokens.workers?.() ?? []).map(w => ({ id: w.workerId, capabilities: w.work, lastSeen: seen.get(w.workerId) ?? null })) });
      }
      // POST /v1/jobs — submit
      if (req.method === "POST" && path === "/v1/jobs") {
        const body = await readBody(req);
        if (typeof body !== "object" || body === null || Array.isArray(body) || "error" in body) {
          return json(400, { error: "invalid_body", message: "body must be a JSON object" });
        }
        const b = body as Record<string, unknown>;
        if (typeof b.capability !== "string" || !token.submit.includes(b.capability)) {
          // Generic denial: do not reveal whether the capability exists.
          return json(403, { error: "forbidden", message: "token may not submit this capability" });
        }
        if (typeof b.targetAlias === "string" && /internal/i.test(b.targetAlias)) return json(403, { error: "forbidden" });
        const result = broker.submit({
          capability: b.capability,
          targetAlias: b.targetAlias,
          payload: b.payload,
          idempotencyKey: b.idempotencyKey,
          requester: token.workerId,
        });
        if (isBrokerError(result)) return json(result.status, { error: result.code, message: result.message });
        return json(201, { job: publicJob(result) });
      }

      // GET /v1/jobs — list recent jobs (for the console / debugging)
      if (req.method === "GET" && path === "/v1/jobs") {
        const limit = Number(url.searchParams.get("limit") ?? "50");
        return json(200, { jobs: broker.listJobs(Number.isFinite(limit) ? limit : 50) });
      }

      const jobMatch = path.match(/^\/v1\/jobs\/([^/]+)$/);
      const actionMatch = path.match(/^\/v1\/jobs\/([^/]+)\/(cancel|heartbeat|complete)$/);
      const logsMatch = path.match(/^\/v1\/jobs\/([^/]+)\/logs$/);

      // GET /v1/jobs/{id}
      if (req.method === "GET" && jobMatch) {
        const job = broker.getJob(decodeURIComponent(jobMatch[1]));
        if (!job) return json(404, { error: "not_found", message: "job not found" });
        return json(200, { job: publicJob(job) });
      }

      // GET /v1/jobs/{id}/logs — any authenticated token may read (the
      // console uses its submit token). 404 when the job has no log yet.
      if (req.method === "GET" && logsMatch) {
        const jobId = decodeURIComponent(logsMatch[1]);
        if (!broker.getJob(jobId)) return json(404, { error: "not_found", message: "job not found" });
        const stored = broker.getJobLog(jobId);
        if (!stored) return json(404, { error: "not_found", message: "no logs for this job yet" });
        return json(200, { jobId, log: stored.log, updatedAt: stored.updatedAt });
      }

      // POST /v1/jobs/{id}/logs — the lease holder appends log text. Same
      // ownership + fencing check as complete; a larger body limit applies
      // because a full Pi transcript is bigger than other API bodies.
      if (req.method === "POST" && logsMatch) {
        const body = await readBody(req, MAX_LOG_POST_BYTES + 4096);
        if (typeof body !== "object" || body === null || Array.isArray(body) || "error" in body) {
          return json(400, { error: "invalid_body", message: "body must be a JSON object" });
        }
        const b = body as Record<string, unknown>;
        if (typeof b.generation !== "number" || typeof b.log !== "string") {
          return json(400, { error: "invalid_body", message: "generation and log are required" });
        }
        const result = broker.appendJobLog(
          decodeURIComponent(logsMatch[1]),
          token.workerId,
          b.generation,
          b.log,
          b.source,
        );
        if (isBrokerError(result)) return json(result.status, { error: result.code, message: result.message });
        return json(200, result);
      }

      // POST /v1/jobs/{id}/cancel
      if (req.method === "POST" && actionMatch && actionMatch[2] === "cancel") {
        const result = broker.cancel(decodeURIComponent(actionMatch[1]), token.workerId);
        if (isBrokerError(result)) return json(result.status, { error: result.code, message: result.message });
        return json(200, { job: publicJob(result) });
      }

      // POST /v1/jobs/{id}/heartbeat
      if (req.method === "POST" && actionMatch && actionMatch[2] === "heartbeat") {
        const body = await readBody(req);
        if (typeof body !== "object" || body === null || Array.isArray(body) || "error" in body) {
          return json(400, { error: "invalid_body", message: "body must be a JSON object" });
        }
        const b = body as Record<string, unknown>;
        if (typeof b.generation !== "number") {
          return json(400, { error: "invalid_body", message: "generation is required" });
        }
        const result = broker.heartbeat(decodeURIComponent(actionMatch[1]), token.workerId, b.generation);
        if (isBrokerError(result)) return json(result.status, { error: result.code, message: result.message });
        seen.set(token.workerId, Date.now());
        return json(200, { job: publicJob(result) });
      }

      // POST /v1/jobs/{id}/complete
      if (req.method === "POST" && actionMatch && actionMatch[2] === "complete") {
        const body = await readBody(req);
        if (typeof body !== "object" || body === null || Array.isArray(body) || "error" in body) {
          return json(400, { error: "invalid_body", message: "body must be a JSON object" });
        }
        const b = body as Record<string, unknown>;
        if (typeof b.generation !== "number" || b.result === undefined) {
          return json(400, { error: "invalid_body", message: "generation and result are required" });
        }
        const result = broker.complete(
          decodeURIComponent(actionMatch[1]),
          token.workerId,
          b.generation,
          b.result,
        );
        if (isBrokerError(result)) return json(result.status, { error: result.code, message: result.message });
        return json(200, { job: publicJob(result) });
      }

      // POST /v1/workers/lease
      if (req.method === "POST" && path === "/v1/workers/lease") {
        const body = await readBody(req);
        if (typeof body !== "object" || body === null || Array.isArray(body) || "error" in body) {
          return json(400, { error: "invalid_body", message: "body must be a JSON object" });
        }
        const b = body as Record<string, unknown>;
        const requested = Array.isArray(b.capabilities) ? b.capabilities : token.work;
        // Intersect with the token's own work list: a payload can never
        // expand what this worker is allowed to lease.
        const allowed = (requested as unknown[]).filter(
          (c): c is string => typeof c === "string" && token.work.includes(c),
        );
        if (token.work.length) seen.set(token.workerId, Date.now());
        const job = broker.lease(token.workerId, allowed);
        if (!job) return json(200, { job: null });
        return json(200, { job: publicJob(job) });
      }

      return json(404, { error: "not_found", message: "unknown route" });
  }

  // Elysia 2 owns HTTP routing and the Bun listener. The existing request
  // contract stays in dispatch, so queue/claim/lease behavior is unchanged.
  // Explicit root + wildcard routes prevent an SPA fallback from intercepting API paths.
  const app = new Elysia()
    .all("/", ({ request }) => dispatch(request))
    .all("/*", ({ request }) => dispatch(request))
    .listen({ port, hostname });
  const server = app.server;
  if (!server) throw new Error("Elysia failed to start its listener");

  const sweepMs = options.sweepMs ?? 10_000;
  const timer = setInterval(() => {
    try {
      broker.expireLeases();
    } catch {
      // A failed sweep must not crash the server; the next sweep retries.
    }
  }, sweepMs);
  timer.unref?.();

  return {
    server,
    url: `http://${hostname}:${server.port}`,
    stop() {
      clearInterval(timer);
      app.stop();
      broker.close();
    },
  };
}

export function serveFromEnv(): ReturnType<typeof createServer> {
  const broker = new Broker({
    dbPath: process.env.BROKER_DB ?? "./data/broker.db",
    leaseMs: process.env.BROKER_LEASE_MS ? Number(process.env.BROKER_LEASE_MS) : undefined,
  });
  const tokens = loadTokenStore();
  return createServer({
    broker,
    tokens,
    port: process.env.BROKER_PORT ? Number(process.env.BROKER_PORT) : 3000,
    hostname: process.env.BROKER_HOST ?? "127.0.0.1",
  });
}
