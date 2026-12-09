// Shared types for the thin broker. The broker never executes work, loads
// models, or touches a worker's filesystem — it only moves jobs.

export type JobStatus =
  | "pending"
  | "leased"
  | "completed"
  | "failed"
  | "expired"
  | "cancelled"
  | "effect_unknown";

export type ResultStatus = "completed" | "failed" | "effect_unknown";

/** Bounded, structured result a worker reports for a job. */
export interface JobResult {
  capability: string;
  targetAlias: string;
  status: ResultStatus;
  /** Small free-form summary fields, e.g. { checked: 3, ok: true }. */
  summary: Record<string, unknown>;
  /** Optional reference to an artefact the worker produced, e.g. a PR URL. */
  artifactRef?: string;
  /** Short machine-readable error code, e.g. "timeout" or "quota_exhausted". */
  errorCode?: string;
}

export interface Job {
  id: string;
  capability: string;
  targetAlias: string;
  /** Opaque job input, stored as JSON. Bounded by MAX_PAYLOAD_BYTES. */
  payload: Record<string, unknown>;
  status: JobStatus;
  workerId: string | null;
  leaseExpiresAt: number | null;
  /** Fencing token: incremented on every takeover; stale generations are rejected. */
  generation: number;
  /** Number of times a lease was granted for this job. */
  attempts: number;
  /** Number of times a lease expired and the job was re-queued. */
  requeues: number;
  result: JobResult | null;
  errorCode: string | null;
  requester: string;
  idempotencyKey: string | null;
  createdAt: number;
  updatedAt: number;
}

export interface JobEvent {
  jobId: string;
  event: string;
  workerId: string | null;
  generation: number;
  at: number;
  detail: string | null;
}

/** One worker identity. Tokens are never stored here — see tokens.ts. */
export interface WorkerToken {
  workerId: string;
  /** Capabilities this token may submit jobs for. */
  submit: string[];
  /** Capabilities this token may lease jobs for. */
  work: string[];
}

export const MAX_PAYLOAD_BYTES = 16 * 1024;
export const MAX_RESULT_BYTES = 16 * 1024;
export const MAX_BODY_BYTES = 64 * 1024;
export const MAX_SUMMARY_BYTES = 4 * 1024;
/** Stored per-job log cap: oldest content is dropped beyond this. */
export const MAX_JOB_LOG_BYTES = 512 * 1024;
/** Largest single log upload the broker accepts (log + JSON overhead). */
export const MAX_LOG_POST_BYTES = 640 * 1024;

/** One retry after a lease expires, then the job fails. */
export const MAX_RETRIES = 1;

export const CAPABILITY_RE = /^[a-z0-9][a-z0-9._-]{0,127}$/;
export const TARGET_ALIAS_RE = /^[a-z0-9][a-z0-9._-]{0,127}$/;

export function isValidCapability(value: unknown): value is string {
  return typeof value === "string" && CAPABILITY_RE.test(value);
}

export function isValidTargetAlias(value: unknown): value is string {
  return typeof value === "string" && TARGET_ALIAS_RE.test(value);
}

export function byteLength(value: string): number {
  return Buffer.byteLength(value, "utf8");
}

/** Validate a worker-reported result and return a normalised copy. */
export function validateResult(input: unknown): JobResult | { error: string } {
  if (typeof input !== "object" || input === null || Array.isArray(input)) {
    return { error: "result must be an object" };
  }
  const r = input as Record<string, unknown>;
  if (!isValidCapability(r.capability)) return { error: "result.capability is invalid" };
  if (!isValidTargetAlias(r.targetAlias)) return { error: "result.targetAlias is invalid" };
  if (r.status !== "completed" && r.status !== "failed" && r.status !== "effect_unknown") {
    return { error: "result.status must be completed, failed or effect_unknown" };
  }
  if (typeof r.summary !== "object" || r.summary === null || Array.isArray(r.summary)) {
    return { error: "result.summary must be an object" };
  }
  if (byteLength(JSON.stringify(r.summary)) > MAX_SUMMARY_BYTES) {
    return { error: "result.summary is too large" };
  }
  if (r.artifactRef !== undefined && (typeof r.artifactRef !== "string" || r.artifactRef.length > 512)) {
    return { error: "result.artifactRef is too long" };
  }
  if (r.errorCode !== undefined && (typeof r.errorCode !== "string" || r.errorCode.length > 64)) {
    return { error: "result.errorCode is too long" };
  }
  if (byteLength(JSON.stringify(input)) > MAX_RESULT_BYTES) {
    return { error: "result is too large" };
  }
  return {
    capability: r.capability as string,
    targetAlias: r.targetAlias as string,
    status: r.status,
    summary: r.summary as Record<string, unknown>,
    ...(r.artifactRef !== undefined ? { artifactRef: r.artifactRef as string } : {}),
    ...(r.errorCode !== undefined ? { errorCode: r.errorCode as string } : {}),
  };
}
