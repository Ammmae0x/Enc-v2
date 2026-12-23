"use strict";
const assert=require("node:assert/strict");
const vm=require("node:vm");
const fs=require("node:fs");
const app=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const env=vm.createContext({
 AbortController, S:{view:"queue",seq:0,pollMs:5000,backoffMs:5000}, LIVE:{mounted:false},
});
const timers=new Map(), requests=[], rendered=[], notices=[], offline=[];
let timerId=0, scheduled=0, mode="hang";
Object.assign(env,{
 setTimeout(fn,ms){let id=++timerId;timers.set(id,{fn,ms});return id;},
 clearTimeout(id){timers.delete(id);},
 req:(path,body,signal)=>{requests.push({path,body,signal});return mode==="hang"?new Promise(()=>{}):Promise.resolve({items:["new"]});},
 endpoint:()=>"/api/queue",hasFreshStreamOverview:()=>true,
 RENDERERS:{queue:d=>rendered.push(d.items)},renderOverview:()=>{},
 restoreNavigationScroll:()=>null,updateChrome:(d,off)=>offline.push(off),
 toast:msg=>notices.push(msg),renderNavigationError:()=>{},
 schedulePoll:()=>{scheduled++;}
});
const helper=app.indexOf(" async function reqSnapshot(");
if(helper>=0)vm.runInContext(app.slice(helper,app.indexOf(" async function mutate(")),env);
vm.runInContext(app.slice(app.indexOf(" async function refresh("),app.indexOf(' window.matchMedia?.("(max-width: 680px)").addEventListener')),env);
async function flush(){for(let i=0;i<10;i++)await Promise.resolve();}
(async()=>{
 // A stalled queue snapshot must fail within its read deadline, keep the
 // prior rows and resume polling, even if the mocked request never settles.
 const old=env.refresh();await flush();
 const deadline=[...timers.values()].find(x=>x.ms>=5000);
 assert.ok(deadline,"snapshot fetch must have a bounded read deadline");
 deadline.fn();await old;
 assert.equal(requests[0].signal.aborted,true);
 assert.deepEqual(rendered,[]);
 assert.equal(scheduled,1);assert.equal(offline.at(-1),true);
 assert.match(notices.at(-1),/timed out/i);assert.equal(timers.size,0);
 mode="ready";await env.refresh();
 assert.deepEqual(rendered,[["new"]]);assert.equal(scheduled,2);

 // View changes cancel their old request without treating it as a timeout.
 mode="hang";const parent=new AbortController();
 const pending=env.reqSnapshot("/api/analytics",parent.signal);await flush();
 parent.abort();
 await assert.rejects(pending,{name:"AbortError"});
 assert.equal(requests.at(-1).signal.aborted,true);
 assert.equal(timers.size,0);
 const prior=requests.length;
 await assert.rejects(env.reqSnapshot("/api/queue",parent.signal),{name:"AbortError"});
 assert.equal(requests.length,prior,"already cancelled navigation must not start another request");
})().catch(err=>{console.error(err);process.exitCode=1;});
