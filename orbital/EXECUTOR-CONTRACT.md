# ORBITAL Executor Contract — Slice0 (2026-12-19)

Rizky started the executor 2026-12-19 13:17 WIB (HOLD lifted).
Order (Neon verdict): Slice0 contract/UI shell, Slice1 Hub proof one Pi
laptop node. Merge/deploy/publish/spend stay Rizky gates. Review gate
>=95, max 5 turns.

## Invariants (never cut)
- **Authz**: hub commands require the operator token (same
  `X-Orbital-Operator` as monitor APIs). No anonymous executor path.
  Executor is OFF unless `ORBITAL_EXECUTOR=1`; `/healthz` reports it.
- **Lease/fencing**: each node has a monotonic `lease_epoch` (SQLite WAL,
  synchronous=FULL). Takeover or re-lease after stall increments the
  epoch; every command/heartbeat carrying a stale epoch is rejected
  (409) before any adapter call and audited.
- **Heartbeat/stall**: heartbeat older than 30s => node `STALLED`
  (derived from timestamps, never a stored claim); commands to a
  stalled node fail closed (503), adapter untouched. A late heartbeat
  cannot revive a stalled node under the same epoch (409): re-lease
  is the only way back and increments the epoch.
- **Adapter wait**: adapter calls run outside the hub lock (they may
  wait up to 300s); heartbeat/lease stay responsive, and fencing is
  re-validated after the call — a takeover during the wait fences the
  result (409, audited, no session state persisted).
- **Audit**: every lease/heartbeat-fence/command accept+reject appends
  an audit row (actor, action, node, session, epoch, ok, detail).
  No secrets, no prompt bodies in audit detail.
- **Adapter honesty**: hub never shells out itself; node adapters
  (Pi via ACP session manager over SSH — proven route; HTTP bridge
  later) return results or raise. Adapter errors surface as 502,
  never fake success.
- **Floating mailbox never covered**: executor UI shell keeps the
  mailbox rail separate from Accept/Reject and executor controls
  (Arena B winner rule, Gemini judge 86 vs 69).

## Slice1 scope
One node (`pi-laptop`): lease -> heartbeat -> start/send/status/stop/
resume through the hub to the ACP session manager (Pi on Rizky's
laptop, free-gateway model, permission deny). Proof = exact-token
replies through the hub path + fencing/stall negative tests.

## Out of scope
Multi-node scheduling, deploy, publish, spend, browser control,
production auth hardening beyond operator token (separate gate).
