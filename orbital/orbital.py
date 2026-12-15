#!/usr/bin/env python3
"""ORBITAL Console — monitor-only cockpit, executor OFF. Stdlib only.
Auth: /api/status, /api/feed, /api/decision require operator token
(X-Orbital-Operator header, env ORBITAL_OPERATOR_TOKEN). /hook requires
separate Bearer ORBITAL_HOOK_TOKEN. Decisions record-only, bound to the
server-held fresh approval (full SHA+diff), deduped, atomically persisted."""
import collections, hashlib, hmac, json, os, re, threading, time, subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
PORT = int(os.environ.get("ORBITAL_PORT", "3020"))
START = time.time()
EVENTS = collections.deque(maxlen=50)
BASE = os.path.dirname(os.path.abspath(__file__))
FEED = os.path.join(BASE, "feed.json")
DECISIONS = os.path.join(BASE, "decisions.json")
LOCK = threading.Lock()
SEM = threading.BoundedSemaphore(16)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
STATUSES = {"running", "passed", "pending", "failed", "stale", "offline"}
ACTIONS = {"PUSH", "MERGE-GATE", "MERGE", "DEPLOY"}
FEED_MAX_AGE = 1800  # 30m freshness for decisions/fresh label

def _env(name):
    if os.environ.get(name):
        return os.environ[name]
    for pth in (os.path.join(BASE, "orbital.env"), "/etc/orbital.env"):
        try:
            for line in open(pth):
                if line.startswith(name + "="):
                    return line.strip().split("=", 1)[1]
        except Exception:
            pass
    return ""
HOOK_TOKEN = _env("ORBITAL_HOOK_TOKEN")
OPERATOR_TOKEN = _env("ORBITAL_OPERATOR_TOKEN")
OPERATOR_ID = _env("ORBITAL_OPERATOR_ID") or "operator"

def _authed(given, expected):
    return bool(expected) and bool(given) and hmac.compare_digest(str(given), expected)

def sh(argv):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=5)
        return r.stdout.strip()[:4096]
    except Exception:
        return ""

def status():
    mem = {}
    try:
        for l in open("/proc/meminfo"):
            k, v = l.split(":"); mem[k] = int(v.split()[0]) // 1024
    except Exception:
        pass
    disk = ""
    try:
        st = os.statvfs("/"); disk = f"{st.f_bavail * st.f_frsize // (1024**3)}G"
    except Exception:
        pass
    out = {"service": "orbital", "mode": "monitor-only", "executor": "OFF",
           "ts": int(time.time()), "uptime_s": int(time.time() - START),
           "load": [round(x, 2) for x in os.getloadavg()],
           "mem_available_mb": mem.get("MemAvailable"), "swap_free_mb": mem.get("SwapFree"),
           "disk_free": disk, "events": list(EVENTS)[-10:],
           "update": "scheduler fallback + POST /hook"}
    svc = os.environ.get("ORBITAL_WATCH_SERVICE", "")
    if svc:
        out["watch_service"] = svc
        out["watch_state"] = sh(["systemctl", "is-active", svc])[:64]
    url = os.environ.get("ORBITAL_WATCH_URL", "")
    if url.startswith("http://127.0.0.1:"):
        out["watch_http"] = sh(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                                 "--max-time", "3", url])[:8]
    if os.environ.get("ORBITAL_CONTAINERS") == "1":
        out["containers"] = sh(["podman", "ps", "--format", "{{.Names}} {{.Status}}"]).splitlines()[:20]
    else:
        out["containers"] = []
    return out

def _s(v, n=200):
    return isinstance(v, str) and len(v) <= n

def _item(d):
    if not isinstance(d, dict) or not _s(d.get("name"), 80) or d.get("status") not in STATUSES:
        return None
    o = {"name": d["name"], "status": d["status"]}
    for k, n in (("thread", 120), ("note", 500)):
        if k in d:
            if not _s(d[k], n): return None
            o[k] = d[k]
    if "repo" in d:
        if not (isinstance(d["repo"], str) and REPO_RE.match(d["repo"])): return None
        o["repo"] = d["repo"]
    if "pr" in d:
        if not isinstance(d["pr"], int) or not (0 < d["pr"] < 10**7): return None
        o["pr"] = d["pr"]
    if "sha" in d:
        if not (isinstance(d["sha"], str) and SHA_RE.match(d["sha"])): return None
        o["sha"] = d["sha"]
    if "url" in d:
        u = d["url"]
        if not (isinstance(u, str) and re.match(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+$", u)):
            return None
        o["url"] = u
    return o

def validate_feed(d, now=None):
    """Return cleaned feed or None. Strict schema; collected_at required."""
    now = int(now or time.time())
    if not isinstance(d, dict): return None
    ca = d.get("collected_at")
    if not isinstance(ca, int) or ca > now + 300 or ca < now - 7 * 86400: return None
    projects, gates = d.get("projects"), d.get("gates")
    if not isinstance(projects, list) or len(projects) > 50: return None
    if not isinstance(gates, list) or len(gates) > 50: return None
    cp = [_item(x) for x in projects]; cg = [_item(x) for x in gates]
    if any(x is None for x in cp + cg): return None
    tr = d.get("transcript", [])
    if not isinstance(tr, list) or len(tr) > 30 or any(not _s(x, 1000) for x in tr): return None
    ap = d.get("approval")
    if ap is not None:
        if not isinstance(ap, dict): return None
        if not (isinstance(ap.get("repo"), str) and REPO_RE.match(ap["repo"])): return None
        if not _s(ap.get("branch"), 120) or not ap["branch"]: return None
        if not (isinstance(ap.get("sha"), str) and SHA_RE.match(ap["sha"])): return None
        if ap.get("action") not in ACTIONS: return None
        if not (isinstance(ap.get("additions"), int) and isinstance(ap.get("deletions"), int)
                and 0 <= ap["additions"] < 10**7 and 0 <= ap["deletions"] < 10**7): return None
        if "note" in ap and not _s(ap["note"], 500): return None
        ap = {"repo": ap["repo"], "branch": ap["branch"], "sha": ap["sha"],
              "additions": ap["additions"], "deletions": ap["deletions"],
              "diff": f"+{ap['additions']} / -{ap['deletions']}",
              "action": ap["action"], "note": ap.get("note", "")}
    total = d.get("pr_total", 0)
    if not isinstance(total, int) or not (0 <= total < 10000): return None
    return {"source": "REAL-FEED", "collected_at": ca, "ts": ca,
            "projects": cp, "gates": cg, "approval": ap,
            "transcript": tr, "pr_total": total}

def feed_state(d, now=None):
    now = int(now or time.time())
    if not d or d.get("source") == "SAMPLE": return "SAMPLE"
    age = now - int(d.get("collected_at", 0))
    return "FRESH" if age <= FEED_MAX_AGE else "STALE"

def atomic_write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)

SAMPLE_FEED = {
  "source": "SAMPLE", "ts": None, "collected_at": None,
  "projects": [
    {"name": "Luma", "thread": "session resumption", "status": "passed", "note": "PR #7 merged+deployed (sample)"},
    {"name": "bikinpakeai", "thread": "M3 handoff", "status": "pending", "note": "di thread sendiri (sample)"},
    {"name": "Velqu", "thread": "Rust via CI/registry", "status": "running", "note": "sample"},
    {"name": "A Browser", "thread": "review gate", "status": "pending", "note": "sample"}],
  "gates": [
    {"name": "Gemini review", "status": "passed", "note": "sample"},
    {"name": "Dot ≥90 merge", "status": "pending", "note": "sample"},
    {"name": "CI exact-head", "status": "passed", "note": "sample"}],
  "approval": {"repo": "owner/example", "branch": "feat/example", "sha": "0000000000000000000000000000000000000000", "additions": 0, "deletions": 0,
               "diff": "+0 / -0", "action": "PUSH", "note": "DEMO record-only — bukan approval nyata"},
  "transcript": ["[sample] transcript thread tampil di sini saat feed hook masuk",
                 "[sample] tool call / diff wrapping, approval bound SHA+diff"]}

def feed():
    try:
        raw = json.load(open(FEED))
    except Exception:
        return SAMPLE_FEED
    d = validate_feed(raw)
    if d is None:
        return {"source": "INVALID", "collected_at": None, "ts": None, "projects": [], "gates": [], "approval": None, "transcript": [], "pr_total": 0, "state": "OFFLINE"}
    d["state"] = feed_state(d)
    return d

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
<header><button id="menuBtn" aria-label="Menu" aria-expanded="false" aria-controls="left">☰</button><h1>ORBITAL Console</h1>
<span class="badge">Oracle · <b>REAL</b></span><span class="badge" id="feedBadge">Feed: …</span>
<span class="badge">MONITOR-ONLY</span><span class="badge">EXECUTOR <b>OFF</b></span>
<span class="badge" id="fresh">freshness: …</span>
<input type="password" id="opToken" placeholder="Operator token" aria-label="Operator token" style="width:180px;min-height:44px;padding:8px;border-radius:6px;border:1px solid var(--border);background:var(--elev);color:var(--text)"><button id="refresh">Refresh</button><span class="badge" id="refreshErr" role="alert" style="display:none;color:var(--fail)"></span><button id="theme">Light</button></header>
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
const opTok=()=>sessionStorage.getItem('orbitalOp')||'';
const authFetch=(u,o={})=>fetch(u,{...o,headers:{...(o.headers||{}),'X-Orbital-Operator':opTok()}});
const esc=t=>String(t??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function renderProjects(){const q=($('filter').value||'').toLowerCase();const ps=(feedCache.projects||[]).filter(p=>JSON.stringify(p).toLowerCase().includes(q));
$('projects').innerHTML=ps.length?ps.map(p=>`<div class="item" tabindex="0" data-repo="${esc(p.repo||'')}" data-pr="${esc(p.pr||'')}"><b>${esc(p.name)}</b>${p.pr?' #'+esc(p.pr):''}<small>${esc(p.thread||'')}</small><span class="st ${esc(p.status)}">${icon[p.status]||esc(p.status)}</span><small>${esc(p.note||'')}</small>${p.url?`<small><a href="${esc(p.url)}" target="_blank" rel="noopener">Buka PR ↗</a></small>`:''}</div>`).join(''):'<div class="empty">Tidak ada project cocok filter.</div>';
document.querySelectorAll('#projects .item').forEach(el=>{const jump=()=>{document.querySelectorAll('#gates .item').forEach(g=>g.classList.toggle('hl',g.dataset.repo===el.dataset.repo&&g.dataset.pr===el.dataset.pr));const t=document.querySelector('#gates .item.hl');if(t)t.scrollIntoView({behavior:'smooth',block:'center'});close()};el.onclick=jump;el.onkeydown=e=>{if(e.key==='Enter')jump()}})}
async function load(){
 let s,f; try{const rs=await Promise.all([authFetch('/api/status'),authFetch('/api/feed')]);if(rs.some(r=>!r.ok))throw new Error(rs.map(r=>r.status).join('/'));[s,f]=await Promise.all(rs.map(r=>r.json()));$('refreshErr').style.display='none'}catch(e){const b=$('refreshErr');b.style.display='';b.textContent='× Refresh gagal ('+e.message+') — data lama mungkin stale';return}
 $('fresh').textContent='freshness: '+new Date(s.ts*1000).toLocaleTimeString('id-ID')+' WIB';
 const age=f.collected_at?Math.round((Date.now()/1000-f.collected_at)/60):null, stale=f.state==='STALE'||(age!==null&&age>30);
 $('feedBadge').innerHTML='Feed: <b>'+esc(f.source)+(stale?' · STALE '+age+'m':'')+'</b>';
 $('feedNote').textContent=f.source==='SAMPLE'?'Project/gate masih SAMPLE — feed nyata masuk via POST /hook (scheduler VM fallback 15m). Panel fleet/T3/resource REAL dari Oracle.':'Feed nyata dari hook'+(f.pr_total!==undefined?' · '+f.pr_total+' PR terbuka':'')+' · '+(f.ts?new Date(f.ts*1000).toLocaleString('id-ID')+' WIB':'-')+(stale?' · STALE >30m, scheduler fallback belum update':'');
 feedCache=f; renderProjects();
 $('transcript').innerHTML=(f.transcript||[]).length?(f.transcript).map(t=>`<div class="item"><pre>${esc(t).replace(/\(\+(\d+)\/(-\d+)\)/g,'( <span class="add">+$1</span> / <span class="del">$2</span> )')}</pre></div>`).join(''):'<div class="empty">Transcript kosong — menunggu feed hook.</div>';
 approval=f.approval; const canDecide=!!approval&&f.state==='FRESH';$('approveBtn').disabled=$('rejectBtn').disabled=!canDecide||decided;if(!canDecide)$('decisionState').textContent='○ Keputusan nonaktif: '+(f.source==='SAMPLE'?'feed SAMPLE':f.state!=='FRESH'?'feed '+(f.state||'stale'):'tidak ada approval menunggu');
 $('approvalBody').innerHTML=approval?`<div class="kv"><span>Repo</span><b>${esc(approval.repo)}</b></div><div class="kv"><span>Branch</span><b>${esc(approval.branch)}</b></div><div class="kv"><span>SHA</span><b>${esc(approval.sha)}</b></div><div class="kv"><span>Diff</span><b>${esc(approval.diff)}</b></div><div class="kv"><span>Action</span><b>${esc(approval.action)}</b></div><small>${esc(approval.note||'')}</small>`:'<div class="empty">Tidak ada approval menunggu.</div>';
 $('fleet').replaceChildren(...[['Load',(s.load||[]).join(' / ')],['RAM available',s.mem_available_mb+' MB'],['Swap free',s.swap_free_mb+' MB'],['Disk free',s.disk_free],['Watch service',(s.watch_service||'-')+' '+(s.watch_state||'')],['Watch HTTP',s.watch_http||'-'],['Executor',s.executor],['Uptime',s.uptime_s+'s']].map(([k,v])=>{const d=document.createElement('div');d.className='kv';const a=document.createElement('span');a.textContent=k;const b=document.createElement('b');b.textContent=String(v??'-');d.append(a,b);return d}));
 $('gates').innerHTML=(f.gates||[]).length?f.gates.map(g=>`<div class="item" data-repo="${esc(g.repo||'')}" data-pr="${esc(g.pr||'')}"><b>${esc(g.name)}</b> <span class="st ${esc(g.status)}">${icon[g.status]||esc(g.status)}</span><small>${esc(g.note||'')}</small></div>`).join(''):'<div class="empty">Tidak ada gate aktif.</div>';
 $('containers').replaceChildren(...((s.containers&&s.containers.length?s.containers:['—']).map(c=>{const d=document.createElement('div');d.className='item';d.textContent=c;return d})));
}
async function decide(v){ if(decided||!approval)return; decided=true;
 $('approveBtn').disabled=$('rejectBtn').disabled=true; $('decisionState').textContent='◷ Mencatat…';
 try{const r=await authFetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision:v,repo:approval.repo,branch:approval.branch,sha:approval.sha,action:approval.action,additions:approval.additions,deletions:approval.deletions})});if(!r.ok)throw new Error('HTTP '+r.status);
  const d=await r.json(); $('decisionState').className='st '+(v==='approve'?'passed':'failed');
  $('decisionState').textContent=(v==='approve'?'✓ Approved (recorded)':'× Rejected (recorded)')+' · '+d.id;
 }catch(e){decided=false;$('approveBtn').disabled=$('rejectBtn').disabled=false;$('decisionState').textContent='× Gagal mencatat ('+e.message+'), coba lagi';}}
$('approveBtn').onclick=()=>decide('approve'); $('rejectBtn').onclick=()=>decide('reject');
$('opToken').value=opTok();$('opToken').onchange=e=>{sessionStorage.setItem('orbitalOp',e.target.value);load()};
$('refresh').onclick=load; $('filter').oninput=()=>feedCache&&renderProjects();
$('theme').onclick=()=>{const h=document.documentElement,n=h.dataset.theme==='dark'?'light':'dark';h.dataset.theme=n;$('theme').textContent=n==='dark'?'Light':'Dark'};
const close=()=>{$('left').classList.remove('open');$('scrim').classList.remove('open');$('menuBtn').setAttribute('aria-expanded','false');$('menuBtn').focus()};
$('menuBtn').onclick=()=>{$('left').classList.add('open');$('scrim').classList.add('open');$('menuBtn').setAttribute('aria-expanded','true');$('filter').focus()}; $('scrim').onclick=close;document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('left').classList.contains('open'))close()});
load(); setInterval(load,45000);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def sendb(self, code, body, ct="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", ct)
        self.send_header("Content-Length", len(b))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers(); self.wfile.write(b)
    def _operator(self):
        return _authed(self.headers.get("X-Orbital-Operator"), OPERATOR_TOKEN)
    def do_GET(self):
        if not SEM.acquire(blocking=False):
            return self.sendb(503, '{"error":"busy"}')
        try:
            if self.path == "/healthz":
                self.sendb(200, json.dumps({"ok": True, "executor": "OFF"}))
            elif self.path == "/":
                self.sendb(200, HTML, "text/html; charset=utf-8")
            elif self.path in ("/api/status", "/api/feed"):
                if not self._operator():
                    return self.sendb(401, '{"error":"operator auth required"}')
                self.sendb(200, json.dumps(status() if self.path.endswith("status") else feed()))
            else:
                self.sendb(404, '{"error":"not found"}')
        finally:
            SEM.release()
    def do_POST(self):
        if not SEM.acquire(blocking=False):
            return self.sendb(503, '{"error":"busy"}')
        try:
            self._post()
        finally:
            SEM.release()
    def _post(self):
        try:
            n = int(self.headers.get("Content-Length", ""))
        except Exception:
            return self.sendb(411, '{"error":"content-length required"}')
        if n < 0 or n > 65536:
            return self.sendb(413, '{"error":"too large"}')
        raw = self.rfile.read(n)
        if self.path == "/hook":
            if not _authed((self.headers.get("Authorization") or "").removeprefix("Bearer "), HOOK_TOKEN):
                return self.sendb(401, '{"error":"unauthorized"}')
            try:
                d = validate_feed(json.loads(raw))
            except Exception:
                d = None
            if d is None:
                EVENTS.append({"ts": int(time.time()), "event": "feed rejected: invalid schema"})
                return self.sendb(400, '{"error":"invalid feed schema"}')
            with LOCK:
                atomic_write(FEED, d)
            EVENTS.append({"ts": int(time.time()), "event": "feed updated"})
            return self.sendb(200, '{"ok":true,"feed":true}')
        if self.path == "/api/decision":  # record-only, never executes
            if not self._operator():
                return self.sendb(401, '{"error":"operator auth required"}')
            try:
                d = json.loads(raw)
            except Exception:
                return self.sendb(400, '{"error":"bad json"}')
            if not isinstance(d, dict) or d.get("decision") not in ("approve", "reject"):
                return self.sendb(400, '{"error":"bad decision"}')
            f = feed()
            ap = f.get("approval")
            if f.get("source") != "REAL-FEED" or f.get("state") != "FRESH" or not ap:
                return self.sendb(409, '{"error":"no fresh server-held approval"}')
            want = {"repo": ap["repo"], "branch": ap["branch"], "sha": ap["sha"],
                    "action": ap["action"], "additions": ap["additions"],
                    "deletions": ap["deletions"]}
            if any(d.get(k) != v for k, v in want.items()):
                return self.sendb(409, '{"error":"approval mismatch (stale head/diff)"}')
            key = hashlib.sha256(json.dumps({**want, "decision": d["decision"]},
                                            sort_keys=True).encode()).hexdigest()
            with LOCK:
                try:
                    all_ = json.load(open(DECISIONS))
                    if not isinstance(all_, list): all_ = []
                except Exception:
                    all_ = []
                for rec in all_:
                    if rec.get("dedupe") == key:
                        return self.sendb(200, json.dumps(
                            {"ok": True, "id": rec["id"], "executed": False, "deduped": True}))
                rec = {"id": key[:16], "dedupe": key, "ts": int(time.time()),
                       "operator": OPERATOR_ID, "decision": d["decision"], **want,
                       "executed": False}
                all_.append(rec)
                try:
                    atomic_write(DECISIONS, all_[-200:])
                except Exception:
                    return self.sendb(500, '{"error":"persist failed"}')
            return self.sendb(200, json.dumps({"ok": True, "id": rec["id"], "executed": False}))
        self.sendb(404, '{"error":"not found"}')

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
