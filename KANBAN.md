# Coding Agent Fleet — Kanban

Task board for this repo. Source of truth for project status; the interactive
board mirrors this file. Move a task when its state changes and keep the notes
short.

## To Do

- [ ] Real laptop-only adapters (work only the laptop Pi can do, credentials stay
  on the laptop)
- [ ] Muse as a fleet agent via scheduler polling (~1 min, pull-based, no push)
- [ ] Browser click-through test of the console against the deployed broker
- [ ] Internal trust domain deployment separation (no token, no broker URL, no
  network access to the broker)

## In Progress

- [ ] Connect the 3 real Pi workers — tokens issued (laptop-pi, server-pi,
  muse-vm-pi, halotec-pi); server-pi LIVE on ther12k (systemd, test job
  completed 2026-12-08); laptop-pi LIVE since 2026-12-09 10:20 WIB
  (tailnet BROKER_URL, test job ce583ab9 completed 10:27 WIB);
  halotec-pi container running on halotec, awaiting subdomain
  URL; muse-vm-pi poller not yet running

## Blocked

- (empty — the CI upload blocker was not a permissions 403: workflow files only
  register on the default branch, and `on.push.branches: [main]` kept the file
  from running on feature branches. Pushing to `main` registered it.)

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
- [x] CI running on GitHub — `.github/workflows/ci.yml` on `main`; first run
  passed all steps: install, 17 tests, build, E2E (17/17), smoke test
  (`06b49f9`)
- [x] Broker deployed to ther12k — Podman container `fleet-broker`, Quadlet
  service, 127.0.0.1:3010, healthz/console/kanban.md 200, live smoke test
  (submit → lease → cancel) passed; tokens issued for 3 workers
  (`57609a2` + deploy 2026-12-08)
- [x] Console restyled to the Space kanban look — dark zinc theme, status
  pills, live worker dots, relative last-seen, connect notice; 17 tests pass
  (2026-12-09)
- [x] Console rebuilt Space-style — worker/job/capability cards instead of
  tables, stat cards, live status chip, hub-and-spoke topology with worker
  nodes, Board progress bar; same API and functionality, 17 tests pass
  (2026-12-09)
- [x] Console rebuilt to Space parity (ChatGPT Instant verdict
  2026-12-09) — Board/Fleet views with Board default, segmented mobile
  tabs, Space sidebar (MENU/BOARD shortcuts/STATUS/PROGRESS), horizontal
  Kanban with Board search, responsive 2×2 topology, compact spacing and
  forms; same API and functionality, 17 tests pass (2026-12-09)
- [x] Console styling fixes from ChatGPT Instant review (2026-12-09,
  CSS 79.4/HTML 80) — Preflight reset, explicit line-heights, header out
  of main with .header-inner, pseudo-element topology connectors 16+16px,
  task-card title hierarchy, 44px inputs, 6px metadata chips; same API and
  functionality, 17 tests pass (2026-12-09)
