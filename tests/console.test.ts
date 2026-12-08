import { test, expect } from 'bun:test';
import { Broker } from '../src/broker';
import { createServer } from '../src/server';
import { tokenStoreFromObject } from '../src/tokens';
test('internal identity cannot be provisioned',()=>{
  expect(()=>tokenStoreFromObject({'test-token-123456789':{workerId:'internal-pi',submit:[],work:['demo.health.read.v1']}})).toThrow();
});
test('console reads real worker scope and contact after poll',async()=>{
  const cap='demo.health.read.v1';
  const key='test-token-123456789';
  const tokens=tokenStoreFromObject({[key]:{workerId:'worker-a',submit:[cap],work:[cap]}});
  const s=createServer({broker:new Broker({dbPath:':memory:'}),tokens,port:0});
  const headers={authorization:`Bearer ${key}`,'content-type':'application/json'};
  try {
    expect((await fetch(s.url+'/v1/fleet')).status).toBe(401);
    const before=await (await fetch(s.url+'/v1/fleet',{headers})).json();
    expect(before.workers).toEqual([{id:'worker-a',capabilities:[cap],lastSeen:null}]);
    await fetch(s.url+'/v1/workers/lease',{method:'POST',headers,body:'{}'});
    const after=await (await fetch(s.url+'/v1/fleet',{headers})).json();
    expect(typeof after.workers[0].lastSeen).toBe('number');
    expect((await fetch(s.url+'/')).status).toBe(200);
    const kanban = await fetch(s.url+'/kanban.md');
    expect(kanban.status).toBe(200);
    expect(await kanban.text()).toContain('## To Do');
  } finally {s.stop()}
});
