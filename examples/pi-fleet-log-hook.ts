// Fleet log hook — a Pi extension that ships the session transcript to
// the coding-agent-fleet broker when a run settles.
//
// Verified against Pi 1.8.0 (@earendil-works/pi-coding-agent,
// packages/coding-agent/docs/extensions.md + session-format.md):
//   - Extensions auto-load from ~/.pi/agent/extensions/*.ts (global).
//   - Extensions DO run in print mode (`pi -p`): "Extensions run but
//     can't prompt" (Mode Behavior table).
//   - `agent_settled` is the final, notification-only event: "use it for
//     status integrations that need to know Pi will not continue running
//     automatically". `agent_end` is NOT final (retries/compaction may
//     follow), so this hook listens on `agent_settled`, not `agent_end`.
//   - `ctx.sessionManager.getEntries()` returns all session entries.
//     Entry shapes (session-format.md): `message` entries carry
//     message.role ("system" | "user" | "assistant" | "toolResult") and
//     message.content (a string, or an array of {type:"text", text}
//     blocks); `toolResult` entries also carry toolName and isError.
//   - `fetch()` is usable inside extensions (docs examples POST to local
//     servers from handlers).
//   - Extension errors are logged and the agent continues, so a failed
//     upload can never break the Pi run.
//
// Activation: the hook does nothing unless the fleet worker set the
// FLEET_* environment variables when it spawned `pi -p` (see
// src/worker.ts runPiTask). Interactive Pi runs never set them, so the
// hook is inert outside fleet jobs. It authenticates with the worker
// token the Pi child already inherits (WORKER_TOKEN); no extra secret
// is introduced.
//
// Guarantee: this hook is a bonus, not the delivery mechanism. The
// worker itself POSTs Pi's full stdout+stderr to the same endpoint
// after the child exits (src/worker.ts postJobLog), so the hub gets the
// full log even if this extension is not installed or its upload fails.
// The hook adds the structured transcript (tool calls, files touched,
// usage) that raw stdout does not carry.
//
// Install (local agent on the laptop):
//   cp examples/pi-fleet-log-hook.ts ~/.pi/agent/extensions/fleet-log-hook.ts
// No restart is needed: the worker spawns a fresh `pi -p` per job, which
// loads extensions at startup. Verify with a pi.task.run.v1 test job and
// check the job's Logs in the console — the stored log should contain a
// "[pi-hook · ...]" chunk followed by a "[pi-stdout · ...]" chunk.

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const MAX_TRANSCRIPT_CHARS = 400_000; // broker accepts 640 KiB per upload
const MAX_LINE_CHARS = 2000;
const UPLOAD_TIMEOUT_MS = 15_000;

/** Pull plain text out of a message content: string, or text blocks. */
function textOf(content: unknown): string {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    const parts: string[] = [];
    for (const block of content) {
      if (typeof block === "string") parts.push(block);
      else if (block && typeof block === "object" && (block as { type?: unknown }).type === "text") {
        const t = (block as { text?: unknown }).text;
        if (typeof t === "string") parts.push(t);
      }
    }
    return parts.join("");
  }
  return "";
}

function clip(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…[truncated]` : text;
}

/** One readable line per interesting session entry. System messages are
 *  skipped: they carry the whole system prompt and tool list, which
 *  would drown the log and the upload cap. */
function serializeEntries(entries: readonly unknown[]): string {
  const lines: string[] = [];
  for (const entry of entries) {
    if (!entry || typeof entry !== "object") continue;
    const e = entry as Record<string, unknown>;
    if (e.type === "message") {
      const m = e.message as Record<string, unknown> | undefined;
      if (!m || typeof m.role !== "string") continue;
      if (m.role === "system") continue;
      if (m.role === "user") lines.push(`USER: ${clip(textOf(m.content), MAX_LINE_CHARS)}`);
      else if (m.role === "assistant") {
        const text = clip(textOf(m.content), MAX_LINE_CHARS);
        if (text) lines.push(`ASSISTANT: ${text}`);
      } else if (m.role === "toolResult") {
        const name = typeof m.toolName === "string" ? m.toolName : "?";
        const text = clip(textOf(m.content), MAX_LINE_CHARS);
        lines.push(`TOOL ${name}${m.isError ? " [error]" : ""}: ${text}`);
      }
    } else if (e.type === "usage") {
      const u = e.usage as Record<string, unknown> | undefined;
      const total = u && typeof u.totalTokens === "number" ? u.totalTokens : "?";
      const provider = typeof e.provider === "string" ? e.provider : "?";
      const model = typeof e.model === "string" ? e.model : "?";
      lines.push(`USAGE: ${provider}/${model} totalTokens=${total}`);
    } else if (e.type === "model_change") {
      lines.push(`MODEL: ${String(e.provider ?? "?")}/${String(e.modelId ?? "?")}`);
    } else if (e.type === "compaction") {
      lines.push(`COMPACTION: ${clip(String(e.summary ?? ""), 500)}`);
    }
  }
  return lines.join("\n");
}

export default function (pi: ExtensionAPI) {
  pi.on("agent_settled", async (_event, ctx) => {
    const broker = process.env.FLEET_BROKER_URL;
    const jobId = process.env.FLEET_JOB_ID;
    const token = process.env.WORKER_TOKEN;
    const generation = Number(process.env.FLEET_JOB_GENERATION ?? "");
    // Not a fleet run (e.g. interactive Pi): stay inert.
    if (!broker || !jobId || !token || !Number.isFinite(generation)) return;
    try {
      const transcript = serializeEntries(ctx.sessionManager.getEntries());
      if (!transcript) return;
      // Fire-and-forget with a hard timeout: a slow upload must never
      // hold the Pi process open. Non-OK responses are ignored — the
      // worker-side sender is the guarantee.
      await fetch(`${broker.replace(/\/$/, "")}/v1/jobs/${encodeURIComponent(jobId)}/logs`, {
        method: "POST",
        headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
        body: JSON.stringify({
          generation,
          log: transcript.slice(0, MAX_TRANSCRIPT_CHARS),
          source: "pi-hook",
        }),
        signal: AbortSignal.timeout(UPLOAD_TIMEOUT_MS),
      });
    } catch {
      // Never break the Pi run.
    }
  });
}
