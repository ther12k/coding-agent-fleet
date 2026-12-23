# ORBITAL Console

Cockpit monitoring coding-agent: 3 kolom (project/thread · transcript+approval ·
fleet/gate), dark black-grey tanpa hijau + light muted slate, mobile drawer.

**Monitor-only, executor OFF.** Approval record-only, tidak pernah merge/push/deploy.
Approve push != merge != deploy.

## Auth (wajib)
- `ORBITAL_OPERATOR_TOKEN` — viewer/operator: `GET /api/status`, `GET /api/feed`,
  `POST /api/decision` butuh header `X-Orbital-Operator`. UI meminta token ini
  (sessionStorage browser saja).
- `ORBITAL_HOOK_TOKEN` — token berbeda untuk `POST /hook` (Bearer).
- Kedua token hanya di `orbital.env` mode 600 di server, tidak di repo/chat/log.
- Decision divalidasi terhadap approval server-held yang fresh (<=30m):
  repo+branch+full SHA+action+diff harus persis; demo/stale/mismatch ditolak 409;
  dedupe per tuple; persist atomik; atribusi `ORBITAL_OPERATOR_ID`.

## Data
- Host status: `GET /api/status`. Opsional via env: `ORBITAL_WATCH_SERVICE`,
  `ORBITAL_WATCH_URL` (localhost), `ORBITAL_CONTAINERS=1`.
- Feed project/gate: `POST /hook` JSON ter-validasi schema ketat
  (`collected_at` wajib, full SHA 40-hex, URL hanya github.com pull,
  status enum, ukuran terbatas). Feed invalid ditolak 400 dan tidak dilabel fresh;
  feed lama ditandai STALE, feed rusak di disk tampil INVALID/OFFLINE.
- CI semantics collector: missing checks = `offline` (bukan pass),
  neutral/skipped saja = `pending` (bukan pass), pass butuh >=1 SUCCESS exact-head.
- Skor review hanya dari `scores.json` key `owner/repo#PR@<full-sha>`.

## Collector (scheduler fallback)
Config via env, tanpa default spesifik environment:
```bash
ORBITAL_REPOS='[["Name","owner/repo"]]'
ORBITAL_SSH_TARGET=user@host
ORBITAL_SSH_KEY=~/.ssh/id_ed25519_example
ORBITAL_SSH_KNOWN_HOSTS=~/.ssh/known_hosts
ORBITAL_SSH_PROXY='nc -X connect -x proxy:3130 %h %p'
python3 collector.py
```

## Deploy (separate operator approval)
These are reference commands, not a rollout step for a PR or a local test.
```bash
mkdir -p /opt/orbital && cp orbital.py hub.py pi_adapter.py /opt/orbital/
printf 'ORBITAL_HOOK_TOKEN=...\nORBITAL_OPERATOR_TOKEN=...\n' > /opt/orbital/orbital.env
chmod 600 /opt/orbital/orbital.env
sudo cp orbital.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now orbital
curl -s http://127.0.0.1:3020/healthz
# akses privat tailnet-only (JANGAN Funnel/tunnel publik untuk data nyata):
sudo tailscale serve --bg --https=8444 http://127.0.0.1:3020
```

## Executor (OFF default)
Setup config + proof checklist Pi ACP: [`EXECUTOR-SETUP.md`](EXECUTOR-SETUP.md);
semantics: [`EXECUTOR-CONTRACT.md`](EXECUTOR-CONTRACT.md). Aktivasi/deploy
bukan bagian merge — executor tetap OFF sampai operator mengaktifkan.

## Test
```bash
# From repository root. Install Node.js to include the console JS tests.
python3 -m unittest discover -s orbital -p 'test_*.py' -v
```

## Rollback
```bash
sudo tailscale serve --https=8444 off
sudo systemctl disable --now orbital
```
