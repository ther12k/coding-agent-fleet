# ORBITAL Executor Setup — Pi ACP node

Operator setup for the executor hub (`hub.py`) + Pi adapter
(`pi_adapter.py`). Contract/semantics live in
[`EXECUTOR-CONTRACT.md`](EXECUTOR-CONTRACT.md); this file is only
configuration and proof procedure.

**Executor is OFF by default and stays OFF unless an operator
explicitly activates it.** Nothing here deploys or activates
anything; merging this documentation changes no runtime state.

## Configuration

Set in the process environment or `orbital.env` (mode 600, never in
the repo/chat/log). No secret values belong in this file or in git.

### Hub side (`orbital.py`)

| Variable | Required | Meaning |
|---|---|---|
| `ORBITAL_EXECUTOR` | activation only | Executor runs only when exactly `1`; `/healthz` reports ON/OFF. Unset/anything else = OFF. |
| `ORBITAL_PI_ADAPTER_CMD` | yes, if ON | JSON argv array prefix for the adapter, e.g. `["python3","/opt/orbital/pi_adapter.py"]`. Hub appends `<action> <session> <text> <epoch>`. No shell is involved. Unset/invalid JSON = adapter rejected before any effect (known no-effect). |

### Adapter side (`pi_adapter.py`)

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `ORBITAL_ACP_SESSION` | yes | — | Path to the ACP session manager script (`acp_session.py`, ACP-over-SSH route). Missing = rejected before admission, no marker stranded. |
| `ORBITAL_ACP_REGISTRY` | no | — | Passed through to the manager as `ACP_AGENTS_JSON`. |
| `ORBITAL_PI_AGENT` | no | `pi-laptop` | Agent name handed to the manager on `start`. |
| `ORBITAL_PI_CWD` | no | `/tmp` | Working directory for new Pi sessions. Set this to the real project checkout for real work. |
| `ORBITAL_PI_MODEL` | no | `9router/nara/glm-5.3-flash-free` | Model for new sessions. Override explicitly; do not rely on the default for a different class of work. |

### Hub-injected — do not set manually

The hub sets these per operation when it spawns the adapter.
Setting them yourself can only fence or confuse admission:

- `ORBITAL_NODE` — node id the op was leased to.
- `ORBITAL_HUB_DB` — path to the hub SQLite store (shared fencing
  authority; adapter checks epoch + live lease there).
- `ORBITAL_OP_ID` — the hub's single operation identity. A
  well-formed id is not proof of admission: the adapter requires
  the hub admission row matching op_id+node+session+epoch, and
  fails closed pre-effect without one.

Permission mode for Pi sessions is always `deny` (hard-coded in the
adapter); there is no config to widen it.

## Fail-closed behaviour to expect

- Adapter not configured / bad template / missing
  `ORBITAL_ACP_SESSION` → rejected, known no-effect, drain marker
  releases.
- Stale epoch, expired lease (>30s heartbeat), or takeover between
  admission and exec → fenced before the ACP call; the manager
  never runs.
- Manager timeout or any nonzero exit after submission →
  outcome-unknown: the op is retained for reconciliation, never
  silently retried. Child exit codes never speak for the adapter;
  only its disposition sentinel does.

## "Recovery" means reconcile, not auto-retry

Recovery in this codebase is **operator reconciliation of retained
ops** (`Hub.reconciliations()` / `Hub.reconcile(...)`), not
automatic retry and not hub-restart recovery. A retained op blocks
retry/takeover until an operator resolves it as `applied`
(downstream effect confirmed) or `discarded` (confirmed no
effect/superseded). Clearing `unknown` or terminal `in_progress`
entries additionally requires the literal attestation
`confirm_terminated=True` (old adapter/executor can no longer
submit — quiescence, not merely "no effect observed").
`completed_uncommitted` needs no attestation. Attestation never
overrides live proof: an op active on this hub, or a foreign
owner with a fresh liveness heartbeat, still 409s. See
`EXECUTOR-CONTRACT.md` for the full rules.

## Live proof checklist (before trusting a node)

Run against the real hub path, in order; record exact outputs:

1. **Config negative**: executor ON but `ORBITAL_PI_ADAPTER_CMD`
   unset → command rejected, no session created, no marker left.
2. **Lease + start**: lease the node, `start` a session, confirm
   the manager created it with permission `deny`.
3. **Exact-token send**: `send` a prompt asking for one exact
   token reply; the reply through the hub must match byte-for-byte.
4. **Status/stop/resume**: each returns the real manager state;
   stop on a busy session fails fast (409, not an interrupt).
5. **Fencing negative**: replay a command with the previous epoch
   after takeover → fenced, manager never runs.
6. **Stall negative**: let the heartbeat age past 30s, then send
   → fenced as expired; a late refresh must not revive the epoch.
7. **Reconcile drill**: force an outcome-unknown (e.g. manager
   killed mid-send), confirm the op is retained, retry is blocked,
   and `reconcile` with attestation clears it exactly once.

Until all seven pass on the target machine, treat the node as
unproven: monitor-only, executor OFF.
