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

function App(){
  const [session,setSession]=useState<{token:string}|null>(null);
  const [draft,setDraft]=useState('');
  const [fleet,setFleet]=useState<Fleet|null>(null);
  const [jobs,setJobs]=useState<Job[]>([]);
  const [status,setStatus]=useState('Disconnected');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [cap,setCap]=useState('');
  const [target,setTarget]=useState('');
  const [payload,setPayload]=useState('{}');
  const [light,setLight]=useState(()=>localStorage.getItem('theme')==='light');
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
      }catch(e){
        if(current.current===session&&!controller.signal.aborted){setFleet(null);setJobs([]);setStatus('Broker unavailable: '+String(e))}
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
    setFleet(null);setJobs([]);setError('');setBusy(false);
    setStatus(token?'Connecting…':'Disconnected');
  }

  async function mutate(path:string,body:unknown){
    if(!session||action.current&&!action.current.signal.aborted&&busy)return;
    const c=new AbortController();action.current=c;setBusy(true);setError('');
    try{await api(session.token,path,body,c.signal);if(current.current===session)refreshNow.current()}
    catch(e){if(current.current===session)setError(String(e))}
    finally{if(current.current===session)setBusy(false)}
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
  const chip=session&&fleet?'live':session?'warn':'off';

  return <>
    <aside>
      <h2>◈ Pi Fleet</h2><small>CONTROL PLANE</small>
      <nav>{['Overview','Fleet','Jobs','Capabilities','Board'].map(n=><a key={n} href={'#'+n.toLowerCase()}>{n}</a>)}</nav>
    </aside>
    <main>
      <header>
        <div><small>FLEET / OVERVIEW</small><h1>Fleet Console</h1></div>
        <div className="head-right">
          <span className={'status-chip '+chip}>{session&&fleet?'● Live':session?'● Connecting…':'○ Disconnected'}</span>
          <button onClick={()=>setLight(!light)}>{light?'Dark':'Light'} mode</button>
        </div>
      </header>

      <form className="login" onSubmit={e=>{e.preventDefault();connect(draft)}}>
        <label>Broker access<input type="password" value={draft} onChange={e=>setDraft(e.target.value)} required autoComplete="off" placeholder="Bearer token"/></label>
        <button>Connect</button>
        <button type="button" onClick={()=>connect('')}>Disconnect</button>
      </form>
      <p role="status">{status}</p>
      {error&&<p role="alert">{error}</p>}
      {!session&&<div className="notice"><b>Connect to see your fleet.</b><span> Paste your broker token above and press Connect. The token stays in this browser tab only.</span></div>}

      <section id="overview">
        <h2>Overview</h2>
        <div className="stats">
          <div className="stat-card"><b>{fleet?liveCount+'/'+workers.length:'—'}</b><small>Workers live</small></div>
          <div className="stat-card"><b>{fleet?pendingCount:'—'}</b><small>Pending</small></div>
          <div className="stat-card"><b>{fleet?leasedCount:'—'}</b><small>Leased</small></div>
          <div className="stat-card"><b>{fleet?completedCount:'—'}</b><small>Completed</small></div>
        </div>
        <div className="topology-panel">
          <h3>Network topology</h3>
          <div className="hub">◈ Thin broker<small>SQLite · durable queue</small></div>
          {workers.length>0&&<div className="spokes" style={{gridTemplateColumns:`repeat(${workers.length}, minmax(140px,1fr))`}}>{workers.map(w=>
            <div className="branch" key={w.id}>
              <div className="node"><span className={live(w)?'dot live':'dot'}></span>{w.id}<small>{contact(w)}</small>
                <span className="chips">{w.capabilities.map(c=><span className="chip" key={c}>{c}</span>)}</span>
              </div>
            </div>)}
          </div>}
          {!workers.length&&<p className="empty">No managed workers observed.</p>}
        </div>
      </section>

      <section className="isolated" aria-label="Internal Trust Domain"><p>Internal-only · Tidak dikelola console ini</p></section>

      <section id="fleet">
        <h2>Fleet <small>Managed workers / host identity</small></h2>
        {workers.length>0
          ?<div className="cards">{workers.map(w=>
            <div className="card worker-card" key={w.id}>
              <div className="card-head"><span className={live(w)?'dot live':'dot'}></span><b>{w.id}</b><span className={'mini-pill '+(live(w)?'live':'off')}>{live(w)?'Live':'Offline'}</span></div>
              <p>Last broker contact: {contact(w)}</p>
              <span className="chips">{w.capabilities.map(c=><span className="chip" key={c}>{c}</span>)}</span>
            </div>)}
          </div>
          :<p className="empty">No managed workers observed.</p>}
      </section>

      <section id="jobs">
        <h2>Jobs <small>Latest 200</small></h2>
        <form onSubmit={e=>{e.preventDefault();try{const p=JSON.parse(payload);if(!p||typeof p!=='object'||Array.isArray(p))throw Error('Payload must be a JSON object');void mutate('/v1/jobs',{capability:cap,targetAlias:target,payload:p})}catch(e){setError(String(e))}}}>
          <label>Capability<select required value={cap} onChange={e=>setCap(e.target.value)}>{fleet?.submit.map(c=><option key={c}>{c}</option>)}</select></label>
          <label>Target alias<input required pattern="[a-z0-9][a-z0-9._\-]*" value={target} onChange={e=>setTarget(e.target.value)}/></label>
          <label>Payload JSON<textarea value={payload} onChange={e=>setPayload(e.target.value)}/></label>
          <button disabled={busy||!fleet||!cap}>Submit job</button>
        </form>
        {jobs.length>0
          ?<div className="cards">{jobs.map(j=>
            <div className="card job-card" key={j.id}>
              <div className="card-head"><b title={j.id}>{j.id.slice(0,8)}</b><span className={'pill '+j.status}>{j.status}</span></div>
              <p>{j.capability} → {j.targetAlias}</p>
              <p className="muted">Worker: {j.workerId??'—'}</p>
              <div className="card-actions">
                <button disabled={busy||j.requester!==fleet?.requester||!['pending','leased','expired'].includes(j.status)} onClick={()=>void mutate(`/v1/jobs/${encodeURIComponent(j.id)}/cancel`,{})}>Cancel</button>
                <button disabled={busy||j.requester!==fleet?.requester||!['failed','cancelled'].includes(j.status)||!fleet?.submit.includes(j.capability)} onClick={()=>{if(confirm('Submit a new job? Confirm the previous attempt had no unsafe side effects.'))void mutate('/v1/jobs',{capability:j.capability,targetAlias:j.targetAlias,payload:j.payload})}}>Requeue</button>
              </div>
            </div>)}
          </div>
          :<p className="empty">No jobs to display.</p>}
      </section>

      <section id="capabilities">
        <h2>Capabilities <small>Token-authorized routing</small></h2>
        {caps.length>0
          ?<div className="cards">{caps.map(c=>
            <div className="card cap-card" key={c}>
              <b>{c}</b>
              <span className="chips">{workers.map(w=><span className={'chip '+(w.capabilities.includes(c)?'ok':'')} key={w.id}>{w.capabilities.includes(c)?'✓ ':'— '}{w.id}</span>)}</span>
            </div>)}
          </div>
          :<p className="empty">No capabilities observed.</p>}
      </section>

      <section id="board">
        <h2>Board <small>Project tasks · from KANBAN.md</small></h2>
        {board===null?<p>Loading board…</p>:<>
          <div className="progress"><span style={{width:boardPct+'%'}}></span></div>
          <p className="muted">{boardDone}/{boardTotal} done · {boardPct}%</p>
          <div className="board">{board.map(col=>
            <div className="board-col" key={col.name}>
              <h3>{col.name} <small>{col.tasks.length}</small></h3>
              {col.tasks.map((t,i)=><div className={t.done?'board-card done':'board-card'} key={i}>{t.done?'☑ ':'☐ '}{t.text}</div>)}
              {!col.tasks.length&&<p>No tasks.</p>}
            </div>)}
          </div>
        </>}
      </section>
    </main>
  </>;
}
createRoot(document.getElementById('root')!).render(<App/>);
