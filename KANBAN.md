# Coding Agent Fleet — Kanban

Task board for this repo. Source of truth for project status; the interactive
board mirrors this file. Move a task when its state changes and keep the notes
short.

## To Do

- [ ] Deploy the broker to ther12k (Docker compose is in the repo: `compose.yaml`)
- [ ] Connect the 3 real Pi workers — laptop, Oracle/server, Muse VM — with real
  tokens and capability manifests
- [ ] Real laptop-only adapters (work only the laptop Pi can do, credentials stay
  on the laptop)
- [ ] Muse as a fleet agent via scheduler polling (~1 min, pull-based, no push)
- [ ] Browser click-through test of the console against the deployed broker
- [ ] Internal trust domain deployment separation (no token, no broker URL, no
  network access to the broker)

## In Progress

- (empty — pick the next item from To Do)

## Blocked

- [ ] CI workflow upload — `.github/workflows/ci.yml` is written and tested
  locally, but the GitHub connection returns 403 creating workflow files.
  Unblock by uploading the file via the GitHub web UI, or by granting the
  GitHub App the workflow permission and pushing again.

## Done

- [x] Thin broker prototype — SQLite durable queue, atomic claims, leases,
  capability routing, worker poller (`39d1115`)
- [x] Web console, vanilla HTML/CSS/JS wired to the broker API (`09535bf`)
- [x] Console rebuilt in React + Vite, server migrated to Elysia 2, Docker +
  compose files added (`1243418`)
- [x] Unit tests — 14 pass (`bun test`)
- [x] End-to-end test — 17/17 pass, `bash tests/e2e-local.sh`: full lifecycle,
  capability routing, generation fencing, lease expiry + re-lease, console and
  auth (`975d769`)
- [x] CI workflow written (tests, React build, broker smoke test, E2E) and
  tested locally with the exact CI invocation; README badge added (`e7b5881`)
