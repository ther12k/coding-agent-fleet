#!/usr/bin/env python3
"""ORBITAL Console (Oracle) — monitor-only cockpit, executor OFF.
Stdlib only. Data real: /api/status (host/T3/containers).
Project/gate feed: POST /hook (Bearer) JSON -> feed.json; tanpa feed = SAMPLE berlabel.
Approval: record-only, tidak pernah merge/push/deploy."""
import json, os, time, subprocess, html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
PORT = 3020
START = time.time()
EVENTS = []
BASE = os.path.dirname(os.path.abspath(__file__))
FEED = os.path.join(BASE, "feed.json")
DECISIONS = os.path.join(BASE, "decisions.json")

def _token():
    if os.environ.get("ORBITAL_HOOK_TOKEN"):
        return os.environ["ORBITAL_HOOK_TOKEN"]
    for p in (os.path.join(BASE, "orbital.env"), "/etc/orbital.env"):
        try:
            for line in open(p):
                if line.startswith("ORBITAL_HOOK_TOKEN="):
                    return line.strip().split("=", 1)[1]
        except Exception:
            pass
    return ""
TOKEN = _token()

def sh(cmd):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""

def status():
    mem = {}
    for l in open("/proc/meminfo"):
        k, v = l.split(":"); mem[k] = int(v.split()[0]) // 1024
    return {"service": "orbital", "mode": "monitor-only", "executor": "OFF",
            "ts": int(time.time()), "uptime_s": int(time.time() - START),
            "load": [round(x, 2) for x in os.getloadavg()],
            "mem_available_mb": mem.get("MemAvailable"), "swap_free_mb": mem.get("SwapFree"),
            "disk_free": sh("df -h / | tail -1 | awk '{print $4}'"),
            "t3_http": sh("curl -s -o /dev/null -w %{http_code} --max-time 3 http://127.0.0.1:3773/"),
            "t3_service": sh("systemctl is-active t3code-test.service"),
            "containers": sh("podman ps --format '{{.Names}} {{.Status}}' 2>/dev/null").splitlines(),
            "events": EVENTS[-10:], "update": "scheduler fallback 15m + POST /hook"}

SAMPLE_FEED = {
  "source": "SAMPLE", "ts": None,
  "projects": [
    {"name": "Luma", "thread": "session resumption", "status": "passed", "note": "PR #7 merged+deployed (sample)"},
    {"name": "bikinpakeai", "thread": "M3 handoff", "status": "pending", "note": "di thread sendiri (sample)"},
    {"name": "Velqu", "thread": "Rust via CI/registry", "status": "running", "note": "sample"},
    {"name": "A Browser", "thread": "review gate", "status": "pending", "note": "sample"}],
  "gates": [
    {"name": "Gemini review", "status": "passed", "note": "sample"},
    {"name": "Dot ≥90 merge", "status": "pending", "note": "sample"},
    {"name": "CI exact-head", "status": "passed", "note": "sample"}],
  "approval": {"repo": "zulcoding/luma", "branch": "feat/example", "sha": "0000000",
               "diff": "+0 / -0", "action": "PUSH", "note": "DEMO record-only — bukan approval nyata"},
  "transcript": ["[sample] transcript thread tampil di sini saat feed hook masuk",
                 "[sample] tool call / diff wrapping, approval bound SHA+diff"]}

def feed():
    try:
        d = json.load(open(FEED)); d.setdefault("source", "REAL-FEED"); return d
    except Exception:
        return SAMPLE_FEED

HTML = r"""<!doctype html><html lang="id" data-theme="dark"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ORBITAL Console — Oracle</title>
<style>
:root{--bg:#0C0C0E;--surface:#141416;--elev:#1C1C20;--hover:#26262B;--border:#303036;--text:#F2F2F4;--sec:#B4B4BE;--mut:#9999A5;--accent:#FFB36B;--onacc:#171310;--run:#8CBFFF;--pass:#C4CDDC;--pend:#FFB36B;--fail:#FF858D;--stale:#C1A9E8;--off:#9999A5}
[data-theme=light]{--bg:#F3F5F8;--surface:#FFFFFF;--elev:#F8F9FC;--hover:#E9EDF3;--border:#DCE1E9;--text:#182230;--sec:#475569;--mut:#59677B;--accent:#365A91;--onacc:#FFFFFF;--run:#275BA5;--pass:#334155;--pend:#92510B;--fail:#B42338;--stale:#70449B;--off:#59677B}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/20px Inter,system-ui,sans-serif}
header{display:flex;gap:8px;align-items:center;padding:12px 16px;border-bottom:1px solid var(--border);flex-wrap:wrap}
h1{font-size:20px;margin:0 8px 0 0}.badge{padding:2px 8px;border:1px solid var(--border);border-radius:6px;font-size:12px;color:var(--sec)}
.badge b{color:var(--accent)}button{min-height:44px;padding:8px 14px;border-radius:6px;border:1px solid var(--border);background:var(--elev);color:var(--text);cursor:pointer}
button.primary{background:var(--accent);color:var(--onacc);border-color:var(--accent);font-weight:600}
button:disabled{opacity:.5;cursor:default}button:focus-visible,input:focus-visible,.item[tabindex]:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
input[type=search]{width:100%;min-height:44px;padding:8px 12px;margin-bottom:12px;border-radius:6px;border:1px solid var(--border);background:var(--elev);color:var(--text)}
.item.hl{border-color:var(--accent)}.empty{color:var(--mut);padding:16px;border:1px dashed var(--border);border-radius:10px;text-align:center}
.add{color:var(--run)}.del{color:var(--fail)}a{color:var(--accent)}
.grid{display:grid;grid-template-columns:clamp(220px,19vw,280px) minmax(0,1fr) clamp(280px,23vw,360px);gap:12px;padding:12px}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px;min-width:0}
.panel h2{font-size:16px;margin:0 0 12px}.item{padding:10px;border:1px solid var(--border);border-radius:6px;margin-bottom:8px;background:var(--elev);overflow-wrap:anywhere}
.item small{color:var(--mut);display:block}.st{font-weight:600}.running{color:var(--run)}.passed{color:var(--pass)}.pending{color:var(--pend)}.failed{color:var(--fail)}.stale{color:var(--stale)}.offline{color:var(--off)}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/20px "JetBrains Mono",monospace;color:var(--sec)}
.kv{display:flex;justify-content:space-between;gap:8px;padding:4px 0;border-bottom:1px solid var(--border)}.kv span{color:var(--mut)}
#menuBtn{display:none}.scrim{display:none}
@media(max-width:1200px){.grid{grid-template-columns:clamp(220px,25vw,280px) minmax(0,1fr)}#right{grid-column:1/-1}}
@media(max-width:900px){.grid{grid-template-columns:minmax(0,1fr)}#menuBtn{display:block}
#left{position:fixed;inset:0 auto 0 0;width:280px;z-index:20;transform:translateX(-100%);transition:transform .2s;border-radius:0;overflow:auto}
#left.open{transform:none}.scrim.open{display:block;position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:19}}
</style></head><body>
<header><button id="menuBtn" aria-label="Menu">☰</button><h1>ORBITAL Console</h1>
<span class="badge">Oracle · <b>REAL</b></span><span class="badge" id="feedBadge">Feed: …</span>
<span class="badge">MONITOR-ONLY</span><span class="badge">EXECUTOR <b>OFF</b></span>
<span class="badge" id="fresh">freshness: …</span>
<button id="refresh">Refresh</button><button id="theme">Light</button></header>
<div class="scrim" id="scrim"></div>
<main class="grid">
<aside class="panel" id="left"><h2>Projects / Threads</h2><input type="search" id="filter" placeholder="Filter project / PR…" aria-label="Filter project"><div id="projects">memuat…</div>
<p><small id="feedNote" style="color:var(--mut)"></small></p></aside>
<section class="panel"><h2>Thread</h2><div id="transcript"></div>
<div class="item" id="approvalCard"><b>Approval required — record-only</b><div id="approvalBody"></div>
<p><small>Approve push ≠ merge ≠ deploy. Keputusan hanya tercatat di sini, tidak menjalankan apa pun.</small></p>
<button class="primary" id="approveBtn">Approve (record)</button> <button id="rejectBtn">Reject (record)</button>
<p id="decisionState" class="st pending">◷ Pending</p></div></section>
<aside class="panel" id="right"><h2>Fleet / Resource / T3</h2><div id="fleet">memuat…</div>
<h2 style="margin-top:16px">Review Gates</h2><div id="gates"></div>
<h2 style="margin-top:16px">Containers</h2><div id="containers"></div></aside>
</main>
<script>
const $=id=>document.getElementById(id), icon={running:'● Running',passed:'✓ Passed',pending:'◷ Pending',failed:'× Failed',stale:'◴ Stale',offline:'○ Offline'};
let approval=null, decided=false, feedCache=null;
const esc=t=>String(t??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function renderProjects(){const q=($('filter').value||'').toLowerCase();const ps=(feedCache.projects||[]).filter(p=>JSON.stringify(p).toLowerCase().includes(q));
$('projects').innerHTML=ps.length?ps.map(p=>`<div class="item" tabindex="0" data-repo="${esc(p.repo||'')}" data-pr="${esc(p.pr||'')}"><b>${esc(p.name)}</b>${p.pr?' #'+esc(p.pr):''}<small>${esc(p.thread||'')}</small><span class="st ${esc(p.status)}">${icon[p.status]||esc(p.status)}</span><small>${esc(p.note||'')}</small>${p.url?`<small><a href="${esc(p.url)}" target="_blank" rel="noopener">Buka PR ↗</a></small>`:''}</div>`).join(''):'<div class="empty">Tidak ada project cocok filter.</div>';
document.querySelectorAll('#projects .item').forEach(el=>{const jump=()=>{document.querySelectorAll('#gates .item').forEach(g=>g.classList.toggle('hl',g.dataset.repo===el.dataset.repo&&g.dataset.pr===el.dataset.pr));const t=document.querySelector('#gates .item.hl');if(t)t.scrollIntoView({behavior:'smooth',block:'center'});close()};el.onclick=jump;el.onkeydown=e=>{if(e.key==='Enter')jump()}})}
async function load(){
 const [s,f]=await Promise.all([fetch('/api/status').then(r=>r.json()),fetch('/api/feed').then(r=>r.json())]);
 $('fresh').textContent='freshness: '+new Date(s.ts*1000).toLocaleTimeString('id-ID')+' WIB';
 const age=f.ts?Math.round((Date.now()/1000-f.ts)/60):null, stale=age!==null&&age>30;
 $('feedBadge').innerHTML='Feed: <b>'+esc(f.source)+(stale?' · STALE '+age+'m':'')+'</b>';
 $('feedNote').textContent=f.source==='SAMPLE'?'Project/gate masih SAMPLE — feed nyata masuk via POST /hook (scheduler VM fallback 15m). Panel fleet/T3/resource REAL dari Oracle.':'Feed nyata dari hook'+(f.pr_total!==undefined?' · '+f.pr_total+' PR terbuka':'')+' · '+(f.ts?new Date(f.ts*1000).toLocaleString('id-ID')+' WIB':'-')+(stale?' · STALE >30m, scheduler fallback belum update':'');
 feedCache=f; renderProjects();
 $('transcript').innerHTML=(f.transcript||[]).length?(f.transcript).map(t=>`<div class="item"><pre>${esc(t).replace(/\(\+(\d+)\/(-\d+)\)/g,'( <span class="add">+$1</span> / <span class="del">$2</span> )')}</pre></div>`).join(''):'<div class="empty">Transcript kosong — menunggu feed hook.</div>';
 approval=f.approval;
 $('approvalBody').innerHTML=`<div class="kv"><span>Repo</span><b>${esc(approval.repo)}</b></div><div class="kv"><span>Branch</span><b>${esc(approval.branch)}</b></div><div class="kv"><span>SHA</span><b>${esc(approval.sha)}</b></div><div class="kv"><span>Diff</span><b>${esc(approval.diff)}</b></div><div class="kv"><span>Action</span><b>${esc(approval.action)}</b></div><small>${esc(approval.note||'')}</small>`;
 $('fleet').innerHTML=[['Load',s.load.join(' / ')],['RAM available',s.mem_available_mb+' MB'],['Swap free',s.swap_free_mb+' MB'],['Disk free',s.disk_free],['T3 service',s.t3_service],['T3 HTTP',s.t3_http],['Executor',s.executor],['Uptime',s.uptime_s+'s']].map(([k,v])=>`<div class="kv"><span>${k}</span><b>${v}</b></div>`).join('');
 $('gates').innerHTML=(f.gates||[]).length?f.gates.map(g=>`<div class="item" data-repo="${esc(g.repo||'')}" data-pr="${esc(g.pr||'')}"><b>${esc(g.name)}</b> <span class="st ${esc(g.status)}">${icon[g.status]||esc(g.status)}</span><small>${esc(g.note||'')}</small></div>`).join(''):'<div class="empty">Tidak ada gate aktif.</div>';
 $('containers').innerHTML=s.containers.map(c=>`<div class="item">${esc(c)}</div>`).join('')||'<div class="item">—</div>';
}
async function decide(v){ if(decided||!approval)return; decided=true;
 $('approveBtn').disabled=$('rejectBtn').disabled=true; $('decisionState').textContent='◷ Mencatat…';
 try{const r=await fetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision:v,repo:approval.repo,branch:approval.branch,sha:approval.sha,action:approval.action})});
  const d=await r.json(); $('decisionState').className='st '+(v==='approve'?'passed':'failed');
  $('decisionState').textContent=(v==='approve'?'✓ Approved (recorded)':'× Rejected (recorded)')+' · '+d.id;
 }catch(e){decided=false;$('approveBtn').disabled=$('rejectBtn').disabled=false;$('decisionState').textContent='× Gagal mencatat, coba lagi';}}
$('approveBtn').onclick=()=>decide('approve'); $('rejectBtn').onclick=()=>decide('reject');
$('refresh').onclick=load; $('filter').oninput=()=>feedCache&&renderProjects();
$('theme').onclick=()=>{const h=document.documentElement,n=h.dataset.theme==='dark'?'light':'dark';h.dataset.theme=n;$('theme').textContent=n==='dark'?'Light':'Dark'};
const close=()=>{$('left').classList.remove('open');$('scrim').classList.remove('open')};
$('menuBtn').onclick=()=>{$('left').classList.add('open');$('scrim').classList.add('open')}; $('scrim').onclick=close;
load(); setInterval(load,45000);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def sendb(self, code, body, ct="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", ct)
        self.send_header("Content-Length", len(b)); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/healthz": self.sendb(200, json.dumps({"ok": True, "executor": "OFF"}))
        elif self.path == "/api/status": self.sendb(200, json.dumps(status()))
        elif self.path == "/api/feed": self.sendb(200, json.dumps(feed()))
        elif self.path == "/": self.sendb(200, HTML, "text/html; charset=utf-8")
        else: self.sendb(404, '{"error":"not found"}')
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(min(n, 65536))
        if self.path == "/hook":
            if not TOKEN or self.headers.get("Authorization") != "Bearer " + TOKEN:
                return self.sendb(401, '{"error":"unauthorized"}')
            try:
                d = json.loads(raw)
                if isinstance(d, dict) and ("projects" in d or "gates" in d):
                    d["source"] = "REAL-FEED"; d["ts"] = int(time.time())
                    json.dump(d, open(FEED, "w"))
                    EVENTS.append({"ts": int(time.time()), "event": "feed updated"})
                    return self.sendb(200, '{"ok":true,"feed":true}')
            except Exception:
                pass
            EVENTS.append({"ts": int(time.time()), "event": raw.decode(errors="replace")[:500]})
            return self.sendb(200, '{"ok":true}')
        if self.path == "/api/decision":  # record-only, never executes
            try: d = json.loads(raw)
            except Exception: return self.sendb(400, '{"error":"bad json"}')
            if d.get("decision") not in ("approve", "reject"):
                return self.sendb(400, '{"error":"bad decision"}')
            rec = {"id": str(int(time.time() * 1000)), "ts": int(time.time()),
                   "decision": d["decision"], "repo": str(d.get("repo", ""))[:120],
                   "branch": str(d.get("branch", ""))[:120], "sha": str(d.get("sha", ""))[:64],
                   "action": str(d.get("action", ""))[:32], "executed": False}
            try: all_ = json.load(open(DECISIONS))
            except Exception: all_ = []
            all_.append(rec); json.dump(all_[-200:], open(DECISIONS, "w"))
            return self.sendb(200, json.dumps({"ok": True, "id": rec["id"], "executed": False}))
        self.sendb(404, '{"error":"not found"}')

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
