# ORBITAL Console — Oracle

Cockpit monitoring coding-agent, port UI dari ORBITAL Space: 3 kolom
(project/thread · transcript+approval · fleet/gate), dark black-grey tanpa
hijau + light muted slate, mobile drawer, touch >=44px.

**Monitor-only, executor OFF.** Approval card record-only: keputusan tercatat
di `decisions.json`, tidak pernah merge/push/deploy. Approve push != merge != deploy.

## Data
- REAL dari Oracle: `GET /api/status` (load, RAM, swap, disk, T3, containers).
- Project/gate/transcript: `GET /api/feed`. Tanpa feed = SAMPLE berlabel jelas.
- Feed nyata masuk via `POST /hook` (Bearer `ORBITAL_HOOK_TOKEN`, env file
  mode 600 di server, tidak di repo) JSON `{projects,gates,approval,transcript}`
  -> tersimpan `feed.json`, badge berubah REAL-FEED.
- Scheduler fallback: collector eksternal (15m) POST ke /hook; UI polling 45s
  + tombol Refresh. Tidak realtime berat.

## Deploy (Oracle)
```bash
mkdir -p ~/orbital && cp orbital.py orbital.service ~/orbital/
printf 'ORBITAL_HOOK_TOKEN=%s\n' "$(openssl rand -hex 24)" > ~/orbital/orbital.env
chmod 600 ~/orbital/orbital.env
sudo cp ~/orbital/orbital.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now orbital
curl -s http://127.0.0.1:3020/healthz
# akses privat tailnet-only (JANGAN Funnel publik):
sudo tailscale serve --bg --https=8444 http://127.0.0.1:3020
```
TryCloudflare hanya untuk test publik sementara:
`cloudflared tunnel --url http://127.0.0.1:3020` (URL berubah tiap restart).

## Rollback
```bash
sudo tailscale serve --https=8444 off
sudo systemctl disable --now orbital
# atau restore orbital.py.bak-pre-ui-* lalu restart orbital
```

## Feed nyata (collector VM)
`collector.py` di VM (scheduler fallback 15m, bukan realtime) mengumpulkan PR terbuka
+ CI via `gh` (Luma, bikinpakeai, Velqu, A Browser, ORBITAL) lalu POST ke `/hook`
via SSH ke localhost Oracle (TryCloudflare memblokir curl VM 403). Token hook hanya
di env Oracle + `hook.env` VM mode 600, tidak pernah di repo/chat/log. Badge UI jadi
REAL-FEED + timestamp; stale >30m ditandai. Skor Dot/Gemini hanya dari `scores.json`
lokal VM bila ada — tidak diinvent.
