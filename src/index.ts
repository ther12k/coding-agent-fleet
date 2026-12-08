// Broker entry point. Configuration comes only from the environment:
//   BROKER_PORT        HTTP port (default 3000)
//   BROKER_HOST        bind address (default 127.0.0.1 — bind to a private
//                      network address only; never expose this publicly)
//   BROKER_DB          SQLite file (default ./data/broker.db)
//   BROKER_LEASE_MS    lease lifetime in ms (default 300000)
//   BROKER_TOKENS      JSON object mapping token -> { workerId, submit, work }
//   BROKER_TOKENS_FILE path to a JSON file with the same shape
// See examples/tokens.example.json for the shape (placeholder values only).

import { serveFromEnv } from "./server";

const { url, server } = serveFromEnv();
console.log(`coding-agent-fleet broker listening on ${url}`);
console.log(`health: ${url}/healthz`);

process.on("SIGINT", () => {
  server.stop();
  process.exit(0);
});
process.on("SIGTERM", () => {
  server.stop();
  process.exit(0);
});
