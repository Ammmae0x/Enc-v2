"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
let clock=100, stream, deferOverview=false, pending, nextTimer, deferOps=false, pendingOps;
let opsDraws=0;
const requests=[], chrome=[], rendered=[];
const els={"sb-live":{},"overview-uptime":{},"ops-uptime":{},"view-root":{querySelector:()=>null}};
class EventSource {
 constructor(){this.events={};stream=this;}
 addEventListener(name,fn){this.events[name]=fn;}
 close(){}
 fire(name,data){this.events[name]?.({data:JSON.stringify(data)});}
}
const state={view:"queue",seq:0,pollMs:5000,backoffMs:5000,sseBackoffMs:5000,es:null,sseLive:false,sseErrs:0,sseOverviewAt:null,sseOverviewVersion:0,qAddOpen:false};
const env=vm.createContext({
 S:state, LIVE:{mounted:false}, performance:{now:()=>clock}, EventSource, document:{hidden:false}, AbortController,
 $:id=>els[id]||null, fmtDur:s=>String(s)+"s",
 clearTimeout:()=>{},setTimeout:fn=>{nextTimer=fn;return 1;}, endpoint:()=>"/api/"+state.view,
 updateChrome:data=>chrome.push(data?.status),
 renderOverview:data=>rendered.push(data.status), updateLive:data=>rendered.push(data.status),
 RENDERERS:{queue:()=>{},overview:data=>rendered.push(data.status),
  ops:data=>{if(Array.isArray(data.logs))state.liveLogs=data.logs.slice(-250);rendered.push("ops");}},
 req:path=>{requests.push(path);if(path==="/api/overview"&&deferOverview)return new Promise(resolve=>{pending=resolve;});if(path==="/api/ops"){if(deferOps)return new Promise(resolve=>{pendingOps=resolve;});return Promise.resolve({logs:[{seq:3},{seq:4}],uptime_seconds:777});}return Promise.resolve({status:"rest"});},
 toast:()=>{},
});
env.reqSnapshot = (path, signal) => env.req(path, undefined, signal);
vm.runInContext(app.slice(app.indexOf(" const DASHBOARD_PRIVACY_SETTINGS ="), app.indexOf(" // HTTP Client")), env);
vm.runInContext(app.slice(app.indexOf(" function closeSSE()"),app.indexOf(' window.matchMedia?.("(max-width: 680px)").addEventListener')),env);
(async()=>{
 env.connectSSE();stream.fire("open");
 await env.refresh();
 assert.deepEqual(requests.splice(0),["/api/queue","/api/overview"],"open alone is not a fresh overview event");
 stream.fire("overview",{status:"sse-fresh"});
 await env.refresh();
 assert.deepEqual(requests.splice(0),["/api/queue"],"fresh SSE must avoid duplicate overview request");
 clock+=20000;deferOverview=true;
 const stale=env.refresh();
 assert.deepEqual(requests.splice(0),["/api/queue","/api/overview"]);
 stream.fire("overview",{status:"sse-newer"});
 pending({status:"rest-stale"});await stale;
 assert.equal(chrome.at(-1),"sse-newer","slow REST snapshot cannot overwrite newer streaming chrome");
 state.view="overview";
 const old=env.refresh();
 stream.fire("overview",{status:"live-newer"});
 pending({status:"old-overview"});await old;
 assert.equal(rendered.at(-1),"live-newer","late overview poll must not overwrite newer SSE render");
 const oldStream=stream;env.closeSSE();
 oldStream.fire("overview",{status:"closed-stream"});
 assert.equal(rendered.at(-1),"live-newer","callbacks from closed EventSource must be ignored");
 deferOverview=false;state.view="queue";requests.length=0;
 await env.refresh();
 assert.deepEqual(requests.splice(0),["/api/queue","/api/overview"],"disconnected stream keeps REST fallback");
 // An open EventSource is not proof that telemetry is arriving. Keep a cheap
 // watchdog tick and only issue REST if the latest actual snapshot goes stale.
 state.view="overview"; env.closeSSE(); nextTimer=null; env.connectSSE(); stream.fire("open");
 assert.equal(typeof nextTimer,"function","open without any overview must retain a fallback watchdog");
 stream.fire("heartbeat",{}); // not evidence of a successfully rendered initial snapshot
 await nextTimer();
 assert.deepEqual(requests.splice(0),["/api/overview"],"no stream snapshot falls back to REST");
 stream.fire("overview",{status:"healthy"});
 await nextTimer();
 assert.deepEqual(requests.splice(0),[],"healthy SSE keeps the watchdog network-free");
 const beforeHeartbeat=rendered.length;
 clock+=4000; stream.fire("heartbeat",{uptime_seconds:321}); clock+=4000;
 assert.equal(els["overview-uptime"].textContent,"Uptime 321s");
 assert.equal(els["ops-uptime"].textContent,"321s");
 assert.ok(els["sb-live"].textContent,"heartbeat updates last-live clock");
 assert.equal(rendered.length,beforeHeartbeat,"heartbeat must not rebuild the page");
 await nextTimer();
 assert.deepEqual(requests.splice(0),[],"unchanged but confirmed snapshots also keep the watchdog network-free");
 stream.events.overview({data:"{"});stream.fire("heartbeat",{});
 await nextTimer();
 assert.deepEqual(requests.splice(0),["/api/overview"],"heartbeat must not renew a malformed newer snapshot");
 stream.fire("overview",{status:"healthy-again"});
 clock+=20000;
 await nextTimer();
 assert.deepEqual(requests.splice(0),["/api/overview"],"stalled but open SSE falls back to REST");
 // Ops needs a fallback after disconnection or stalled telemetry, but its
 // file picker, webhook editor and paused log viewport must not be rebuilt.
 state.view="ops"; state.liveLogs=[{seq:2}]; state.opsLogDraw=()=>opsDraws++;
 env.closeSSE(); nextTimer=null; env.schedulePoll();
 assert.equal(typeof nextTimer,"function","Ops must keep a watchdog without SSE");
 await nextTimer();
 assert.deepEqual(requests.splice(0),["/api/ops"],"Ops fallback must load only the log snapshot");
 assert.deepEqual(Array.from(state.liveLogs,r=>r.seq),[3,4]);
 assert.equal(opsDraws,1,"reuse the mounted log renderer");
 assert.equal(els["ops-uptime"].textContent,"777s");
 // A reconnect replay may overlap with the fallback; retain each sequence once.
 stream.fire("logs",{reset:false,entries:[{seq:4},{seq:5}]});
 assert.deepEqual(Array.from(state.liveLogs,r=>r.seq),[3,4,5],"overlapping SSE entries must not duplicate rows");
 stream.fire("overview",{status:"ops-healthy"});
 await nextTimer();
 assert.deepEqual(requests.splice(0),[],"healthy stream keeps Ops watchdog network-free");
 // Never let a response from before a fresh SSE log event overwrite it.
 clock+=20000;deferOps=true;
 const oldOps=nextTimer();
 stream.fire("logs",{reset:false,entries:[{seq:6}]});
 pendingOps({logs:[{seq:3}],uptime_seconds:10});await oldOps;
 assert.deepEqual(Array.from(state.liveLogs,r=>r.seq),[3,4,5,6],"late REST logs cannot replace new streamed logs");
 assert.deepEqual(requests.splice(0),["/api/ops"]);
 // A navigation invalidates a pending Ops request and its next timer.
 const oldDraws=opsDraws;
 const nav=nextTimer();state.view="queue";state.seq++;
 pendingOps({logs:[{seq:999}]});await nav;
 assert.equal(opsDraws,oldDraws,"stale Ops callback must not touch a different view");
 assert.deepEqual(Array.from(state.liveLogs,r=>r.seq),[3,4,5,6]);

 // The same race can occur while manually refreshing the entire Ops view.
 // A late snapshot must not discard events the already-open stream sent.
 state.view="ops"; stream.fire("overview",{status:"ops-reconnected"});
 const wholeView=env.refresh();
 stream.fire("logs",{reset:false,entries:[{seq:7}]});
 pendingOps({logs:[{seq:3},{seq:4},{seq:5},{seq:6}],uptime_seconds:10});await wholeView;
 assert.equal(rendered.at(-1),"ops","the full page still renders its other data");
 assert.deepEqual(Array.from(state.liveLogs,r=>r.seq),[3,4,5,6,7],"full Ops refresh must retain newer SSE events");
 // Without a newer event the REST snapshot is authoritative (e.g. ring reset).
 const manual=env.refresh();pendingOps({logs:[{seq:8}],uptime_seconds:11});await manual;
 assert.deepEqual(Array.from(state.liveLogs,r=>r.seq),[8],"normal refresh still accepts the current log ring");

})().catch(err=>{console.error(err);process.exitCode=1;});
