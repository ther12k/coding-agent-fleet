import React, {useEffect,useState,useRef} from 'react';
import {createRoot} from 'react-dom/client';
import type {Job} from '../src/types';
import {parseKanban, type BoardColumn} from './board';
import './style.css';

type Worker={id:string;capabilities:string[];lastSeen:number|null};
type Fleet={requester:string;submit:string[];workers:Worker[]};

async function api<T>(token:string,path:string,body?:unknown,signal?:AbortSignal):Promise<T>{
  const r=await fetch(path,{method:body===undefined?'GET':'POST',headers:{authorization:`Bearer ${token}`,'content-type':'application/json'},body:body===undefined?undefined:JSON.stringify(body),cache:'no-store',signal});
  const data=await r.json();
  if(!r.ok)throw new Error(data.message||data.error||String(r.status));
  return data;
}

const COL_ORDER=['To Do','In Progress','Blocked','Done'];
const COLOUR:Record<string,string>={'To Do':'#a1a1aa','In Progress':'#38bdf8','Blocked':'#fb7185','Done':'#34d399'};
const COL_HINT:Record<string,string>={'To Do':'Queued for the fleet','In Progress':'Running now','Blocked':'Needs attention','Done':'Completed work'};
const COL_EMPTY:Record<string,string>={'To Do':'Nothing queued. Add the next fleet task.','In Progress':'Nothing running right now. Move a task here when work starts.','Blocked':'No blockers. Good.','Done':'Nothing completed yet.'};
const JOB_COLOUR:Record<string,string>={completed:'#34d399',leased:'#38bdf8',failed:'#fb7185',expired:'#fb7185',effect_unknown:'#fb7185',pending:'#a1a1aa',cancelled:'#a1a1aa'};

function Svg({size=16,children}:{size?:number;children:React.ReactNode}){
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{children}</svg>;
}
const GlobeIcon=()=>(<Svg size={20}><circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3 12h18"/></Svg>);
const BoardIcon=()=>(<Svg><rect x="3" y="4" width="5" height="16" rx="1.5"/><rect x="10" y="4" width="5" height="10" rx="1.5"/><rect x="17" y="4" width="5" height="13" rx="1.5"/></Svg>);
const FleetIcon=()=>(<Svg><circle cx="12" cy="12" r="2.5"/><circle cx="5" cy="5" r="1.8"/><circle cx="19" cy="5" r="1.8"/><circle cx="12" cy="19" r="1.8"/><path d="M10.2 10.2 6.5 6.5M13.8 10.2l3.7-3.7M12 14.5v2.7"/></Svg>);
const SearchIcon=()=>(<Svg><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></Svg>);
const SunIcon=()=>(<Svg><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></Svg>);
const MoonIcon=()=>(<Svg><path d="M20 13.5A8.5 8.5 0 1 1 10.5 4 6.5 6.5 0 0 0 20 13.5Z"/></Svg>);

function App(){
  const [session,setSession]=useState<{token:string}|null>(null);
  const [draft,setDraft]=useState('');
  const [fleet,setFleet]=useState<Fleet|null>(null);
  const [jobs,setJobs]=useState<Job[]>([]);
  const [status,setStatus]=useState('');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [cap,setCap]=useState('');
  const [target,setTarget]=useState('');
  const [payload,setPayload]=useState('{}');
  const [light,setLight]=useState(()=>localStorage.getItem('theme')==='light');
  const [health,setHealth]=useState<'ok'|'unreachable'|null>(null);
  const [checking,setChecking]=useState(false);
  const [unreachable,setUnreachable]=useState(false);
  const current=useRef(session);
  const refreshNow=useRef<()=>void>(()=>{});
  const action=useRef<AbortController|null>(null);

  useEffect(()=>{document.documentElement.classList.toggle('light',light);localStorage.setItem('theme',light?'light':'dark')},[light]);

  const [board,setBoard]=useState<BoardColumn[]|null>(null);
  useEffect(()=>{let live=true;fetch('/kanban.md',{cache:'no-store'}).then(r=>{if(!r.ok)throw Error(String(r.status));return r.text()}).then(t=>{if(live)setBoard(parseKanban(t))}).catch(()=>{if(live)setBoard([])});return()=>{live=false}},[]);

  useEffect(()=>{
    if(!session)return;
    const controller=new AbortController();
    let running=false;
    async function refresh(){
      if(running)return;running=true;
      try{
        const [f,j]=await Promise.all([
          api<Fleet>(session!.token,'/v1/fleet',undefined,controller.signal),
          api<{jobs:Job[]}>(session!.token,'/v1/jobs?limit=200',undefined,controller.signal)
        ]);
        if(current.current!==session)return;
        setFleet(f);setJobs(j.jobs);
        setCap(old=>f.submit.includes(old)?old:f.submit[0]||'');
        setStatus('Connected · refreshed '+new Date().toLocaleTimeString());
        setUnreachable(false);setError('');
      }catch(e){
        if(current.current===session&&!controller.signal.aborted){
          setFleet(null);setJobs([]);setStatus('Broker unavailable');
          const m=String(e);
          if(/failed to fetch|network ?error|load failed/i.test(m)){setUnreachable(true);setError('');}
          else{setUnreachable(false);setError(m);}
        }
      }finally{running=false}
    }
    refreshNow.current=refresh;void refresh();
    const timer=setInterval(refresh,3000);
    return()=>{controller.abort();clearInterval(timer);refreshNow.current=()=>{}};
  },[session]);

  function connect(token:string){
    action.current?.abort();
    const next=token?{token}:null;
    current.current=next;setSession(next);setDraft('');
    setFleet(null);setJobs([]);setError('');setBusy(false);setHealth(null);setUnreachable(false);
    setStatus(token?'Connecting…':'');
  }

  async function checkBroker(){
    setChecking(true);setHealth(null);
    try{
      const r=await fetch('/healthz',{cache:'no-store'});
      if(!r.ok)throw Error(String(r.status));
      setHealth('ok');setUnreachable(false);
    }catch{
      setHealth('unreachable');
    }finally{setChecking(false);}
  }

  async function mutate(path:string,body:unknown){
    if(!session||action.current&&!action.current.signal.aborted&&busy)return;
    const c=new AbortController();action.current=c;setBusy(true);setError('');
    try{await api(session.token,path,body,c.signal);if(current.current===session)refreshNow.current()}
    catch(e){if(current.current===session)setError(String(e))}
    finally{if(current.current===session)setBusy(false)}
  }

  // Full job logs (Pi transcript + stdout/stderr) shipped to the broker
  // by the worker / Pi log hook. Fetched on demand, not on the refresh
  // tick — logs only arrive when a run finishes.
  async function loadLogs(jobId:string){
    if(!session)return;
    setLogJobId(jobId);setLogLoading(true);setLogError('');setLogText('');setLogUpdatedAt(null);
    try{
      const data=await api<{jobId:string;log:string;updatedAt:number}>(session.token,`/v1/jobs/${encodeURIComponent(jobId)}/logs`);
      if(current.current!==session)return;
      setLogText(data.log);setLogUpdatedAt(data.updatedAt);
    }catch(e){
      if(current.current===session)setLogError(String(e));
    }finally{
      if(current.current===session)setLogLoading(false);
    }
  }

  const workers=fleet?.workers??[];
  const caps=[...new Set(workers.flatMap(w=>w.capabilities))].sort();
  const ago=(t:number)=>{const s=Math.max(0,Math.floor((Date.now()-t)/1000));if(s<60)return s+'s ago';const m=Math.floor(s/60);if(m<60)return m+'m ago';const h=Math.floor(m/60);if(h<24)return h+'h ago';return Math.floor(h/24)+'d ago'};
  const contact=(w:Worker)=>w.lastSeen?ago(w.lastSeen):'Not observed';
  const live=(w:Worker)=>!!w.lastSeen&&Date.now()-w.lastSeen<120000;
  const liveCount=workers.filter(live).length;
  const pendingCount=jobs.filter(j=>['pending','expired'].includes(j.status)).length;
  const leasedCount=jobs.filter(j=>j.status==='leased').length;
  const completedCount=jobs.filter(j=>j.status==='completed').length;
  const boardTasks=board??[];
  const boardTotal=boardTasks.reduce((n,c)=>n+c.tasks.length,0);
  const boardDone=boardTasks.reduce((n,c)=>n+c.tasks.filter(t=>t.done).length,0);
  const boardPct=boardTotal?Math.round(boardDone/boardTotal*100):0;
  const [boardCol,setBoardCol]=useState('To Do');
  const [boardQuery,setBoardQuery]=useState('');
  const [logJobId,setLogJobId]=useState<string|null>(null);
  const [logText,setLogText]=useState('');
  const [logUpdatedAt,setLogUpdatedAt]=useState<number|null>(null);
  const [logLoading,setLogLoading]=useState(false);
  const [logError,setLogError]=useState('');
  type View='board'|'fleet';
  const [view,setView]=useState<View>('board');
  const q=boardQuery.trim().toLowerCase();
  const shownBoard=boardTasks.map(c=>({...c,tasks:q?c.tasks.filter(t=>t.text.toLowerCase().includes(q)):c.tasks}));
  const filteredTotal=shownBoard.reduce((n,c)=>n+c.tasks.length,0);
  const pill=!session
    ? health==='ok'?{dot:'#34d399',text:'Broker healthy'}
    : health==='unreachable'?{dot:'#fb7185',text:'Broker not reachable'}
    : {dot:'#a1a1aa',text:'Not connected'}
    : fleet?{dot:'#34d399',text:'Broker healthy'}
    : unreachable?{dot:'#fb7185',text:'Broker not reachable'}
    : {dot:'#a1a1aa',text:'Connecting…'};
  const primaryLabel=checking?'Loading…':session?'Refresh':draft?'Connect':'Check broker';

  return <>
    <aside className="sidebar">
      <div className="brand">
        <span className="brand-mark"><GlobeIcon/></span>
        <span className="brand-text"><span className="brand-name">Pi Fleet Console</span><span className="brand-sub">Hub-and-spoke · Kanban</span></span>
      </div>
      <div className="sidebar-body">
        <div className="side-section">
          <p className="side-label">Menu</p>
          <nav className="menu">
            <button className={'menu-item'+(view==='board'?' active':'')} aria-current={view==='board'?'page':undefined} onClick={()=>setView('board')}><BoardIcon/>Board</button>
            <button className={'menu-item'+(view==='fleet'?' active':'')} aria-current={view==='fleet'?'page':undefined} onClick={()=>setView('fleet')}><FleetIcon/>Fleet</button>
          </nav>
        </div>
        <div className="side-section">
          <p className="side-label">Board</p>
          {boardTasks.map(c=>(
            <button key={c.name} className="side-item" onClick={()=>{setView('board');setBoardCol(c.name);setTimeout(()=>document.getElementById('board')?.scrollIntoView(),50)}}>
              <span className="dot sm" style={{background:COLOUR[c.name]}}/>
              <span>{c.name}</span>
              <span className="count">{c.tasks.length}</span>
            </button>
          ))}
        </div>
        <div className="side-section">
          <p className="side-label">Status</p>
          {COL_ORDER.map(n=>(
            <div className="legend-row" key={n}>
              <span className="dot" style={{background:COLOUR[n]}}/>
              <span className="legend-text"><b>{n}</b><small>{COL_HINT[n]}</small></span>
            </div>
          ))}
        </div>
      </div>
      <div className="sidebar-footer">
        <div className="progress-card">
          <div className="progress-card-head">
            <span className="side-label">Progress</span>
            <span className="progress-live"><span className="dot sm" style={{background:'#10b981'}}/><b>{boardPct}%</b></span>
          </div>
          <p className="progress-count mono">{boardDone}/{boardTotal} done</p>
          <div className="progress"><span style={{width:boardPct+'%'}}/></div>
        </div>
      </div>
    </aside>
    <div className="page">
      <header className="app-header">
        <div className="header-inner">
          <div className="app-title">
            <h1>{view==='board'?'Kanban board':'Fleet'}</h1>
            <p>{view==='board'?'ther12k/coding-agent-fleet':'Live broker detail'}</p>
          </div>
          <button className="theme-btn" onClick={()=>setLight(!light)} aria-label={light?'Switch to dark mode':'Switch to light mode'}>{light?<MoonIcon/>:<SunIcon/>}</button>
        </div>
      </header>
      <main className="main-content">
        <div className="tabs" role="group" aria-label="View">
          <button aria-pressed={view==='board'} className={'tab-btn'+(view==='board'?' active':'')} onClick={()=>setView('board')}><BoardIcon/><span>Board</span></button>
          <button aria-pressed={view==='fleet'} className={'tab-btn'+(view==='fleet'?' active':'')} onClick={()=>setView('fleet')}><FleetIcon/><span>Fleet</span></button>
        </div>

        <div hidden={view!=='board'} id="board" className="board-view">
          {board===null?<p className="empty">Loading board…</p>:<>
          <section className="panel topo">
            <div className="panel-head">
              <div className="panel-heading"><h2 className="panel-title">Board topology</h2><p className="panel-sub">Hub-and-spoke · tasks flow through the fleet board</p></div>
              <div className="topo-legend">
                <span className="legend-pill"><span className="dot sm" style={{background:'#a1a1aa'}}/>Hub</span>
                <span className="legend-pill"><span className="dot sm" style={{background:'#38bdf8'}}/>Running</span>
                <span className="legend-pill"><span className="dot sm" style={{background:'#fb7185'}}/>Blocked</span>
              </div>
            </div>
            <div className="topo-field">
              <div className="hub">
                <span className="hub-kicker mono">HUB · CORE</span>
                <b className="hub-name">coding-agent-fleet</b>
                <span className="hub-meta mono">{boardTotal} tasks · {boardDone} done</span>
              </div>
              <div className="spokes">
                {boardTasks.map(col=>(
                  <button key={col.name} className={boardCol===col.name?'spoke active':'spoke'} aria-pressed={boardCol===col.name} onClick={()=>setBoardCol(col.name)}>
                    <span className="spoke-label"><span className={'dot sm'+(col.name==='In Progress'?' pulse-dot':'')} style={{background:COLOUR[col.name]}}/>{col.name}</span>
                    <b className="spoke-count">{col.tasks.length}</b>
                  </button>
                ))}
              </div>
            </div>
            <div className="topo-progress"><b>{boardDone} of {boardTotal} done</b><span>{boardPct}%</span></div>
            <div className="progress"><span style={{width:boardPct+'%'}}/></div>
          </section>
          <div className="search-wrap">
            <span className="search-icon"><SearchIcon/></span>
            <input className="search-input" type="search" value={boardQuery} onChange={e=>setBoardQuery(e.target.value)} placeholder="Search title, notes, or assignee…" aria-label="Search tasks"/>
          </div>
          {q&&<p className="search-count">Showing {filteredTotal} of {boardTotal} tasks</p>}
          <div className="board-pills" role="tablist" aria-label="Board columns">
            {boardTasks.map(c=>(
              <button key={c.name} role="tab" aria-selected={boardCol===c.name} className={boardCol===c.name?'pill-btn active':'pill-btn'} onClick={()=>setBoardCol(c.name)}>
                {c.name}<span className="count">{c.tasks.length}</span>
              </button>
            ))}
          </div>
          <div className="board">
            {shownBoard.map(col=>(
              <div className={boardCol===col.name?'board-col active':'board-col'} key={col.name}>
                <div className="board-col-head">
                  <span className="dot" style={{background:COLOUR[col.name]}}/>
                  <h3>{col.name}</h3>
                  <span className="count-chip">{col.tasks.length}</span>
                </div>
                <div className="board-col-body">
                  {col.tasks.map((t,i)=>(
                    <div className={t.done?'board-card done':'board-card'} key={i}>
                      <div className="task-head">
                        <span className="task-indicator" aria-hidden="true">{t.done?'☑':'☐'}</span>
                        <div className="task-content"><p className="task-title">{t.text}</p></div>
                      </div>
                    </div>
                  ))}
                  {!col.tasks.length&&<div className="board-empty">{q?'No tasks match this search.':COL_EMPTY[col.name]}</div>}
                </div>
              </div>
            ))}
          </div>
          </>}
        </div>

        <div hidden={view!=='fleet'} className="fleet-view">
          <section className="panel">
            <div className="panel-head">
              <div className="panel-heading"><h2 className="panel-title">Fleet</h2><p className="panel-sub">Live workers and jobs, straight from the broker.</p></div>
              <span className="status-pill"><span className="dot sm" style={{background:pill.dot}}/>{pill.text}</span>
            </div>
            <form className="token-form" onSubmit={e=>{e.preventDefault();if(session){refreshNow.current();}else if(draft){connect(draft);}else{void checkBroker();}}}>
              <div className="field">
                <label htmlFor="broker-token">Bearer token</label>
                <input id="broker-token" className="mono-input" type="password" value={draft} onChange={e=>setDraft(e.target.value)} autoComplete="off" placeholder="Paste token for /v1/fleet and /v1/jobs"/>
              </div>
              <div className="fleet-actions">
                <button className="btn-primary" disabled={busy||checking}>{primaryLabel}</button>
                {(session||draft)&&<button type="button" className="btn-ghost" onClick={()=>{connect('');setDraft('');setHealth(null);setUnreachable(false);}}>Clear token</button>}
              </div>
            </form>
            <p className="caption">The token stays in this tab's memory only — it is never saved.</p>
            {status&&session&&<p className="caption">{status}</p>}
            {error&&<p role="alert" className="alert">{error}</p>}
          </section>

          {(unreachable||health==='unreachable')&&(
            <div className="danger" role="alert">
              <b>Broker not reachable from here.</b> The fleet API did not answer from this browser.
              No fleet status is shown rather than guessing it.
              <button type="button" className="btn-ghost btn-sm" onClick={()=>void checkBroker()}>Retry</button>
            </div>
          )}

          <section className="panel">
            <div className="panel-head">
              <div className="panel-heading"><h2 className="panel-title">Workers</h2><p className="panel-sub">{liveCount} of {workers.length} live</p></div>
            </div>
            {workers.length>0
              ?<div className="worker-grid">{workers.map(w=>(
                <div className="worker-card" key={w.id}>
                  <div className="worker-top">
                    <div className="worker-identity">
                      <span className={live(w)?'dot pulse-dot':'dot'} style={{background:live(w)?'#34d399':'#a1a1aa'}}/>
                      <b className="worker-name mono">{w.id}</b>
                    </div>
                    <span className={'mini-chip '+(live(w)?'live':'')}>{live(w)?'Live':'Offline'}</span>
                  </div>
                  <p className="worker-seen">Last seen {w.lastSeen?ago(w.lastSeen)+' · '+new Date(w.lastSeen).toLocaleString():'Not observed'}</p>
                  {w.capabilities.length>0
                    ?<span className="chips">{w.capabilities.map(c=><span className="chip" key={c}>{c}</span>)}</span>
                    :<p className="worker-seen">No capabilities reported.</p>}
                </div>))}
              </div>
              :<p className="empty">No managed workers observed.</p>}
            {fleet&&<details className="raw"><summary>Raw /v1/fleet response</summary><pre>{JSON.stringify(fleet,null,2)}</pre></details>}
          </section>

          <section className="panel">
            <div className="panel-head">
              <div className="panel-heading"><h2 className="panel-title">Jobs</h2><p className="panel-sub">{pendingCount} pending · {leasedCount} leased · {completedCount} completed</p></div>
            </div>
            <form id="jobs-form" onSubmit={e=>{e.preventDefault();try{const p=JSON.parse(payload);if(!p||typeof p!=='object'||Array.isArray(p))throw Error('Payload must be a JSON object');void mutate('/v1/jobs',{capability:cap,targetAlias:target,payload:p})}catch(e){setError(String(e))}}}>
              <div className="field"><label htmlFor="job-cap">Capability</label><select id="job-cap" required value={cap} onChange={e=>setCap(e.target.value)}>{fleet?.submit.map(c=><option key={c}>{c}</option>)}</select></div>
              <div className="field"><label htmlFor="job-target">Target alias</label><input id="job-target" required pattern="[a-z0-9][a-z0-9._\-]*" value={target} onChange={e=>setTarget(e.target.value)}/></div>
              <div className="field field-full"><label htmlFor="job-payload">Payload JSON</label><textarea id="job-payload" value={payload} onChange={e=>setPayload(e.target.value)}/></div>
              <div className="field-full"><button className="btn-primary" disabled={busy||!fleet||!cap}>Submit job</button></div>
            </form>
            {jobs.length>0
              ?<div className="job-list">{jobs.map(j=>(
                <div className="job-row" key={j.id}>
                  <div className="job-identity">
                    <span className="dot" style={{background:JOB_COLOUR[j.status]}}/>
                    <div className="job-main">
                      <span className="job-title mono">{j.id.slice(0,8)}</span>
                      <span className="job-meta mono">{j.capability} · on {j.workerId??'—'} · {ago(j.updatedAt)}</span>
                    </div>
                  </div>
                  <div className="job-side">
                    <span className={'job-pill '+j.status}>{j.status}</span>
                    <div className="job-actions">
                      <button className="btn-ghost btn-sm" onClick={()=>void loadLogs(j.id)}>Logs</button>
                      <button className="btn-ghost btn-sm" disabled={busy||j.requester!==fleet?.requester||!['pending','leased','expired'].includes(j.status)} onClick={()=>void mutate(`/v1/jobs/${encodeURIComponent(j.id)}/cancel`,{})}>Cancel</button>
                      <button className="btn-ghost btn-sm" disabled={busy||j.requester!==fleet?.requester||!['failed','cancelled'].includes(j.status)||!fleet?.submit.includes(j.capability)} onClick={()=>{if(confirm('Submit a new job? Confirm the previous attempt had no unsafe side effects.'))void mutate('/v1/jobs',{capability:j.capability,targetAlias:j.targetAlias,payload:j.payload})}}>Requeue</button>
                    </div>
                  </div>
                </div>))}
              </div>
              :<p className="empty">No jobs to display.</p>}
            {logJobId&&<section className="log-panel" aria-label="Job logs">
              <div className="panel-head">
                <div className="panel-heading">
                  <h3 className="panel-title">Logs · <span className="mono">{logJobId.slice(0,8)}</span></h3>
                  <p className="panel-sub">{logUpdatedAt?`Updated ${new Date(logUpdatedAt).toLocaleString()} · ${logText.length.toLocaleString()} chars`:'No logs loaded'}</p>
                </div>
                <div className="fleet-actions">
                  <button type="button" className="btn-ghost btn-sm" disabled={logLoading} onClick={()=>void loadLogs(logJobId)}>Refresh</button>
                  <button type="button" className="btn-ghost btn-sm" onClick={()=>{setLogJobId(null);setLogText('');setLogError('');setLogUpdatedAt(null);}}>Close</button>
                </div>
              </div>
              {logLoading
                ?<p className="empty">Loading logs…</p>
                :logError?<p role="alert" className="alert">{logError}</p>
                :logText?<pre className="log-pre">{logText}</pre>
                :<p className="empty">No logs for this job yet — logs arrive when the run finishes.</p>}
            </section>}
            {fleet&&<details className="raw"><summary>Raw /v1/jobs response</summary><pre>{JSON.stringify(jobs,null,2)}</pre></details>}
          </section>

          <section className="panel">
            <div className="panel-head">
              <div className="panel-heading"><h2 className="panel-title">Capabilities</h2><p className="panel-sub">Token-authorized routing</p></div>
            </div>
            {caps.length>0
              ?<div className="cap-grid">{caps.map(c=>(
                <div className="cap-card" key={c}>
                  <b className="cap-name mono">{c}</b>
                  <span className="chips">{workers.map(w=><span className={'chip '+(w.capabilities.includes(c)?'ok':'')} key={w.id}>{w.capabilities.includes(c)?'✓ ':'— '}{w.id}</span>)}</span>
                </div>))}
              </div>
              :<p className="empty">No capabilities observed.</p>}
          </section>
        </div>

        <section className="isolated" aria-label="Internal Trust Domain"><p>Internal-only · Tidak dikelola console ini</p></section>
      </main>
    </div>
  </>;
}
createRoot(document.getElementById('root')!).render(<App/>);
