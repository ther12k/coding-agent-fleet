// Per-worker tokens. Tokens are supplied by the operator, never hardcoded:
//   - env BROKER_TOKENS: a JSON object mapping token -> { workerId, submit, work }
//   - or a file via env BROKER_TOKENS_FILE with the same JSON shape
// Example shape (with placeholder values only) is in examples/tokens.example.json.
//
// Tokens are compared by their SHA-256 hash with a constant-time compare, and
// a generic 401 is returned for unknown, expired, or out-of-scope tokens —
// the caller is never told which of those applied.

import { createHash, timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";
import type { WorkerToken } from "./types";
import { isValidCapability } from "./types";

export interface TokenStore {
  /** Returns the token record for a presented token, or null. */
  lookup(presented: string): WorkerToken | null;
  workers?(): WorkerToken[];
}

function hashToken(token: string): Buffer {
  return createHash("sha256").update(token, "utf8").digest();
}

function parseTokens(raw: unknown): Map<string, WorkerToken> {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    throw new Error("tokens must be a JSON object mapping token to a worker record");
  }
  const store = new Map<string, WorkerToken>();
  for (const [token, record] of Object.entries(raw as Record<string, unknown>)) {
    if (typeof token !== "string" || token.length < 16) {
      throw new Error("each token must be a string of at least 16 characters");
    }
    if (typeof record !== "object" || record === null || Array.isArray(record)) {
      throw new Error(`token record for worker must be an object`);
    }
    const r = record as Record<string, unknown>;
    if (typeof r.workerId !== "string" || r.workerId.length === 0 || r.workerId.length > 128) {
      throw new Error("token record workerId must be a non-empty string");
    }
    if (!Array.isArray(r.submit) || !r.submit.every(isValidCapability)) {
      throw new Error(`token record for ${r.workerId}: submit must be a list of capability names`);
    }
    if (!Array.isArray(r.work) || !r.work.every(isValidCapability)) {
      throw new Error(`token record for ${r.workerId}: work must be a list of capability names`);
    }
    if (/internal/i.test(r.workerId)) throw new Error("Internal identities are not permitted in fleet tokens");
    // Store by hash so the plaintext token is not kept in memory longer than load.
    store.set(hashToken(token).toString("hex"), {
      workerId: r.workerId,
      submit: [...(r.submit as string[])],
      work: [...(r.work as string[])],
    });
  }
  return store;
}

export function loadTokenStore(): TokenStore {
  let raw: unknown;
  const file = process.env.BROKER_TOKENS_FILE;
  if (file) {
    raw = JSON.parse(readFileSync(file, "utf8"));
  } else if (process.env.BROKER_TOKENS) {
    raw = JSON.parse(process.env.BROKER_TOKENS);
  } else {
    throw new Error(
      "no worker tokens configured: set BROKER_TOKENS (JSON) or BROKER_TOKENS_FILE (path to a JSON file)",
    );
  }
  const byHash = parseTokens(raw);
  return {
    workers: () => [...byHash.values()].filter(w => w.work.length > 0),
    lookup(presented: string): WorkerToken | null {
      if (typeof presented !== "string" || presented.length === 0) return null;
      const presentedHash = hashToken(presented);
      for (const [hex, record] of byHash) {
        const storedHash = Buffer.from(hex, "hex");
        // Both buffers are 32-byte SHA-256 digests; timingSafeEqual is safe here.
        if (timingSafeEqual(presentedHash, storedHash)) return record;
      }
      return null;
    },
  };
}

/** Build a token store from an already-parsed object (used by tests). */
export function tokenStoreFromObject(raw: Record<string, WorkerToken>): TokenStore {
  const byHash = parseTokens(raw);
  return {
    workers: () => [...byHash.values()].filter(w => w.work.length > 0),
    lookup(presented: string): WorkerToken | null {
      if (typeof presented !== "string" || presented.length === 0) return null;
      const presentedHash = hashToken(presented);
      for (const [hex, record] of byHash) {
        if (timingSafeEqual(presentedHash, Buffer.from(hex, "hex"))) return record;
      }
      return null;
    },
  };
}
