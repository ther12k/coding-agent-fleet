// The thin broker: a durable SQLite job store plus atomic claims, leases,
// capability routing, and fencing generations. No LLM, no tool access, no
// filesystem access — it only moves jobs between authenticated workers.
//
// Concurrency: every claim/complete/heartbeat is a single SQLite write
// transaction (BEGIN IMMEDIATE), so competing claims are serialised by the
// database and a claim is only reported as won after the commit.

import { Database } from "bun:sqlite";
import { randomUUID } from "node:crypto";
import {
  byteLength,
  isValidCapability,
  isValidTargetAlias,
  MAX_JOB_LOG_BYTES,
  MAX_LOG_POST_BYTES,
  MAX_PAYLOAD_BYTES,
  MAX_RETRIES,
  validateResult,
  type Job,
  type JobResult,
  type JobStatus,
} from "./types";

export interface BrokerOptions {
  /** Path to the SQLite file, or ":memory:" for an in-memory store. */
  dbPath?: string;
  /** An already-open database (used by tests). */
  db?: Database;
  /** Lease lifetime in milliseconds. Default: 5 minutes. */
  leaseMs?: number;
  /** Clock, injectable for tests. Default: Date.now. */
  now?: () => number;
  /** Stored per-job log cap in bytes. Default: MAX_JOB_LOG_BYTES (512 KiB). */
  maxLogBytes?: number;
}

export type BrokerError = { status: number; code: string; message: string };
function err(status: number, code: string, message: string): BrokerError {
  return { status, code, message };
}

/**
 * Drop the oldest bytes of `text` until it fits `maxBytes`, without
 * splitting a multi-byte UTF-8 character at the cut.
 */
export function trimLogToCap(text: string, maxBytes: number): string {
  const buf = Buffer.from(text, "utf8");
  if (buf.length <= maxBytes) return text;
  const cut = buf.subarray(buf.length - maxBytes);
  let i = 0;
  while (i < cut.length && (cut[i] & 0xc0) === 0x80) i++;
  return cut.subarray(i).toString("utf8");
}

export class Broker {
  private db: Database;
  private leaseMs: number;
  private now: () => number;
  private maxLogBytes: number;

  constructor(options: BrokerOptions = {}) {
    this.db = options.db ?? new Database(options.dbPath ?? "./data/broker.db", { create: true });
    this.db.exec("PRAGMA journal_mode = WAL;");
    this.db.exec("PRAGMA foreign_keys = ON;");
    this.leaseMs = options.leaseMs ?? 5 * 60 * 1000;
    this.now = options.now ?? Date.now;
    this.maxLogBytes = options.maxLogBytes ?? MAX_JOB_LOG_BYTES;
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        capability TEXT NOT NULL,
        target_alias TEXT NOT NULL,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        worker_id TEXT,
        lease_expires_at INTEGER,
        generation INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        requeues INTEGER NOT NULL DEFAULT 0,
        result TEXT,
        error_code TEXT,
        requester TEXT NOT NULL,
        idempotency_key TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        UNIQUE(requester, idempotency_key)
      );
      CREATE INDEX IF NOT EXISTS jobs_claim_idx ON jobs(status, capability, created_at);
      CREATE TABLE IF NOT EXISTS job_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL,
        event TEXT NOT NULL,
        worker_id TEXT,
        generation INTEGER NOT NULL DEFAULT 0,
        at INTEGER NOT NULL,
        detail TEXT
      );
      CREATE INDEX IF NOT EXISTS job_events_job_idx ON job_events(job_id, at);
      CREATE TABLE IF NOT EXISTS job_logs (
        job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
        log TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL
      );
    `);
  }

  close(): void {
    this.db.close();
  }

  // -- helpers ---------------------------------------------------------------

  private rowToJob(row: Record<string, unknown>): Job {
    return {
      id: row.id as string,
      capability: row.capability as string,
      targetAlias: row.target_alias as string,
      payload: JSON.parse(row.payload as string) as Record<string, unknown>,
      status: row.status as JobStatus,
      workerId: (row.worker_id as string | null) ?? null,
      leaseExpiresAt: (row.lease_expires_at as number | null) ?? null,
      generation: row.generation as number,
      attempts: row.attempts as number,
      requeues: row.requeues as number,
      result: row.result ? (JSON.parse(row.result as string) as JobResult) : null,
      errorCode: (row.error_code as string | null) ?? null,
      requester: row.requester as string,
      idempotencyKey: (row.idempotency_key as string | null) ?? null,
      createdAt: row.created_at as number,
      updatedAt: row.updated_at as number,
    };
  }

  private logEvent(jobId: string, event: string, workerId: string | null, generation: number, detail?: string): void {
    this.db
      .query("INSERT INTO job_events (job_id, event, worker_id, generation, at, detail) VALUES (?, ?, ?, ?, ?, ?)")
      .run(jobId, event, workerId, generation, this.now(), detail ?? null);
  }

  /** Run fn inside a single IMMEDIATE write transaction; throws on failure. */
  private transaction<T>(fn: () => T): T {
    this.db.exec("BEGIN IMMEDIATE");
    try {
      const out = fn();
      this.db.exec("COMMIT");
      return out;
    } catch (e) {
      try {
        this.db.exec("ROLLBACK");
      } catch {
        /* already rolled back */
      }
      throw e;
    }
  }

  // -- reads -----------------------------------------------------------------

  getJob(id: string): Job | null {
    const row = this.db.query("SELECT * FROM jobs WHERE id = ?").get(id) as Record<string, unknown> | null;
    return row ? this.rowToJob(row) : null;
  }

  listJobs(limit = 50): Job[] {
    const rows = this.db
      .query("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?")
      .all(Math.max(1, Math.min(200, limit))) as Record<string, unknown>[];
    return rows.map((r) => this.rowToJob(r));
  }

  // -- job logs --------------------------------------------------------------
  // One stored log per job. The lease holder appends chunks (the Pi hook's
  // structured transcript, the worker's full stdout/stderr); the stored
  // text is capped at maxLogBytes with the oldest content dropped first,
  // so a chatty run can never grow the database without bound.

  getJobLog(jobId: string): { log: string; updatedAt: number } | null {
    const row = this.db.query("SELECT log, updated_at FROM job_logs WHERE job_id = ?").get(jobId) as
      | { log: string; updated_at: number }
      | null;
    return row ? { log: row.log, updatedAt: row.updated_at } : null;
  }

  appendJobLog(
    jobId: string,
    workerId: string,
    generation: number,
    logInput: unknown,
    sourceInput?: unknown,
  ): { jobId: string; bytes: number; updatedAt: number } | BrokerError {
    if (typeof logInput !== "string" || logInput.length === 0) {
      return err(400, "invalid_log", "log must be a non-empty string");
    }
    if (byteLength(logInput) > MAX_LOG_POST_BYTES) {
      return err(413, "log_too_large", "log exceeds the upload size limit");
    }
    const source =
      typeof sourceInput === "string" && sourceInput.length > 0 && sourceInput.length <= 64
        ? sourceInput
        : "worker";
    return this.transaction(() => {
      const job = this.getJob(jobId);
      if (!job) return err(404, "not_found", "job not found");
      // Same lease ownership check as complete: only the worker that
      // currently holds the lease, at the current generation, may write.
      if (job.status !== "leased" || job.workerId !== workerId) {
        return err(409, "not_leased", "job is not leased by this worker");
      }
      if (job.generation !== generation) {
        return err(409, "stale_generation", "generation no longer current — the lease was taken over");
      }
      const now = this.now();
      const existing = this.getJobLog(jobId);
      const chunk = `[${source} · ${new Date(now).toISOString()}]\n${logInput}`;
      const merged = trimLogToCap(existing ? `${existing.log}\n${chunk}` : chunk, this.maxLogBytes);
      this.db
        .query(
          `INSERT INTO job_logs (job_id, log, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(job_id) DO UPDATE SET log = excluded.log, updated_at = excluded.updated_at`,
        )
        .run(jobId, merged, now);
      return { jobId, bytes: byteLength(merged), updatedAt: now };
    });
  }

  // -- submit ----------------------------------------------------------------

  submit(input: {
    capability: unknown;
    targetAlias: unknown;
    payload?: unknown;
    idempotencyKey?: unknown;
    requester: string;
  }): Job | BrokerError {
    if (!isValidCapability(input.capability)) return err(400, "invalid_capability", "capability is invalid");
    if (!isValidTargetAlias(input.targetAlias)) return err(400, "invalid_target_alias", "targetAlias is invalid");
    const payload = input.payload ?? {};
    if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
      return err(400, "invalid_payload", "payload must be an object");
    }
    if (byteLength(JSON.stringify(payload)) > MAX_PAYLOAD_BYTES) {
      return err(413, "payload_too_large", "payload exceeds the size limit");
    }
    const idempotencyKey =
      typeof input.idempotencyKey === "string" && input.idempotencyKey.length > 0 ? input.idempotencyKey : null;
    if (idempotencyKey !== null && idempotencyKey.length > 256) {
      return err(400, "invalid_idempotency_key", "idempotencyKey is too long");
    }

    const now = this.now();
    const job: Job = {
      id: randomUUID(),
      capability: input.capability,
      targetAlias: input.targetAlias,
      payload: payload as Record<string, unknown>,
      status: "pending",
      workerId: null,
      leaseExpiresAt: null,
      generation: 0,
      attempts: 0,
      requeues: 0,
      result: null,
      errorCode: null,
      requester: input.requester,
      idempotencyKey,
      createdAt: now,
      updatedAt: now,
    };
    return this.transaction(() => {
      if (idempotencyKey !== null) {
        const existing = this.db
          .query("SELECT * FROM jobs WHERE requester = ? AND idempotency_key = ?")
          .get(input.requester, idempotencyKey) as Record<string, unknown> | null;
        if (existing) return this.rowToJob(existing);
      }
      this.db
        .query(
          `INSERT INTO jobs (id, capability, target_alias, payload, status, worker_id,
            lease_expires_at, generation, attempts, requeues, result, error_code,
            requester, idempotency_key, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
        )
        .run(
          job.id, job.capability, job.targetAlias, JSON.stringify(job.payload), job.status, null, null,
          0, 0, 0, null, null, job.requester, job.idempotencyKey, now, now,
        );
      this.logEvent(job.id, "submitted", null, 0, `capability=${job.capability} target=${job.targetAlias}`);
      return job;
    });
  }

  // -- expiry ----------------------------------------------------------------

  /**
   * Reclaim overdue leases. A job whose lease expired with a retry left
   * becomes "expired" (still claimable); with no retry left it becomes
   * "failed" with error_code lease_expired. Returns the number of jobs moved.
   */
  expireLeases(at?: number): number {
    const now = at ?? this.now();
    return this.transaction(() => {
      const overdue = this.db
        .query("SELECT * FROM jobs WHERE status = 'leased' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?")
        .all(now) as Record<string, unknown>[];
      for (const row of overdue) {
        const job = this.rowToJob(row);
        if (job.requeues >= MAX_RETRIES) {
          this.db
            .query("UPDATE jobs SET status = 'failed', error_code = 'lease_expired', worker_id = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?")
            .run(now, job.id);
          this.logEvent(job.id, "failed", job.workerId, job.generation, "lease_expired: no retries left");
        } else {
          this.db
            .query("UPDATE jobs SET status = 'expired', requeues = requeues + 1, worker_id = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?")
            .run(now, job.id);
          this.logEvent(job.id, "expired", job.workerId, job.generation, "lease expired, retry available");
        }
      }
      return overdue.length;
    });
  }

  // -- lease -----------------------------------------------------------------

  /**
   * Atomically claim the oldest claimable job the worker is entitled to.
   * Claimable: pending, or expired with a retry left. The capability check
   * uses only the worker's own capability list — a payload can never expand it.
   * Returns the leased job, or null when no eligible job exists.
   */
  lease(workerId: string, capabilities: string[]): Job | null {
    const allowed = new Set(capabilities.filter(isValidCapability));
    if (allowed.size === 0) return null;
    return this.transaction(() => {
      this.expireLeasesInTransaction();
      const placeholders = [...allowed].map(() => "?").join(",");
      const row = this.db
        .query(
          `SELECT * FROM jobs
           WHERE (status = 'pending' OR status = 'expired')
             AND capability IN (${placeholders})
           ORDER BY created_at ASC LIMIT 1`,
        )
        .get(...allowed) as Record<string, unknown> | null;
      if (!row) return null;
      const job = this.rowToJob(row);
      const now = this.now();
      this.db
        .query(
          `UPDATE jobs SET status = 'leased', worker_id = ?, lease_expires_at = ?,
             generation = generation + 1, attempts = attempts + 1, updated_at = ?
           WHERE id = ? AND status IN ('pending', 'expired')`,
        )
        .run(workerId, now + this.leaseMs, now, job.id);
      const leased = this.getJob(job.id);
      if (leased) this.logEvent(leased.id, "leased", workerId, leased.generation, `attempt=${leased.attempts}`);
      return leased;
    });
  }

  /** Expiry sweep assuming the caller already holds the write transaction. */
  private expireLeasesInTransaction(): void {
    const now = this.now();
    const overdue = this.db
      .query("SELECT * FROM jobs WHERE status = 'leased' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?")
      .all(now) as Record<string, unknown>[];
    for (const row of overdue) {
      const job = this.rowToJob(row);
      if (job.requeues >= MAX_RETRIES) {
        this.db
          .query("UPDATE jobs SET status = 'failed', error_code = 'lease_expired', worker_id = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?")
          .run(now, job.id);
        this.logEvent(job.id, "failed", job.workerId, job.generation, "lease_expired: no retries left");
      } else {
        this.db
          .query("UPDATE jobs SET status = 'expired', requeues = requeues + 1, worker_id = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?")
          .run(now, job.id);
        this.logEvent(job.id, "expired", job.workerId, job.generation, "lease expired, retry available");
      }
    }
  }

  // -- heartbeat / complete / cancel -----------------------------------------

  heartbeat(jobId: string, workerId: string, generation: number): Job | BrokerError {
    return this.transaction(() => {
      const job = this.getJob(jobId);
      if (!job) return err(404, "not_found", "job not found");
      if (job.status !== "leased" || job.workerId !== workerId) {
        return err(409, "not_leased", "job is not leased by this worker");
      }
      if (job.generation !== generation) {
        return err(409, "stale_generation", "generation no longer current — the lease was taken over");
      }
      const now = this.now();
      this.db
        .query("UPDATE jobs SET lease_expires_at = ?, updated_at = ? WHERE id = ?")
        .run(now + this.leaseMs, now, jobId);
      return this.getJob(jobId) as Job;
    });
  }

  complete(
    jobId: string,
    workerId: string,
    generation: number,
    resultInput: unknown,
  ): Job | BrokerError {
    const validated = validateResult(resultInput);
    if ("error" in validated) return err(400, "invalid_result", validated.error);
    const result = validated;
    return this.transaction(() => {
      const job = this.getJob(jobId);
      if (!job) return err(404, "not_found", "job not found");
      if (job.status !== "leased" || job.workerId !== workerId) {
        return err(409, "not_leased", "job is not leased by this worker");
      }
      // Fencing: a result from a superseded generation is rejected, even if
      // the old worker is still running and reports late.
      if (job.generation !== generation) {
        return err(409, "stale_generation", "generation no longer current — the lease was taken over");
      }
      if (result.capability !== job.capability || result.targetAlias !== job.targetAlias) {
        return err(400, "result_mismatch", "result capability/targetAlias do not match the job");
      }
      const now = this.now();
      // effect_unknown is terminal for the broker: the job is NOT retried.
      // A human (or a reconciler that checks the real target) must decide
      // whether to continue, roll back, or resubmit as a new job.
      const status = result.status;
      this.db
        .query(
          `UPDATE jobs SET status = ?, result = ?, error_code = ?, worker_id = NULL,
             lease_expires_at = NULL, updated_at = ? WHERE id = ?`,
        )
        .run(status, JSON.stringify(result), result.errorCode ?? null, now, jobId);
      const done = this.getJob(jobId) as Job;
      this.logEvent(jobId, status, workerId, generation, result.errorCode ?? null);
      return done;
    });
  }

  cancel(jobId: string, requester: string): Job | BrokerError {
    return this.transaction(() => {
      const job = this.getJob(jobId);
      if (!job) return err(404, "not_found", "job not found");
      if (job.requester !== requester) {
        return err(403, "forbidden", "only the job's requester can cancel it");
      }
      if (job.status !== "pending" && job.status !== "leased" && job.status !== "expired") {
        return err(409, "not_cancellable", `job in status ${job.status} cannot be cancelled`);
      }
      const now = this.now();
      this.db
        .query("UPDATE jobs SET status = 'cancelled', worker_id = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?")
        .run(now, jobId);
      const cancelled = this.getJob(jobId) as Job;
      this.logEvent(jobId, "cancelled", null, cancelled.generation, null);
      return cancelled;
    });
  }
}

export function isBrokerError(value: unknown): value is BrokerError {
  return (
    typeof value === "object" &&
    value !== null &&
    "status" in value &&
    "code" in value &&
    typeof (value as BrokerError).status === "number"
  );
}
