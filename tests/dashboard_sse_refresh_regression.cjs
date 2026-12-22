"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = fs.readFileSync(process.argv[2],"utf8");
let clock=100, stream, deferOverview=false, pending, nextTimer;
const requests=[], chrome=[], rendered=[];
const els={"sb-live":{},"overview-uptime":{},"ops-uptime":{}};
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
 RENDERERS:{queue:()=>{},overview:data=>rendered.push(data.status)},
 req:path=>{requests.push(path);if(path==="/api/overview"&&deferOverview)return new Promise(resolve=>{pending=resolve;});return Promise.resolve({status:"rest"});},
 toast:()=>{},
});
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
})().catch(err=>{console.error(err);process.exitCode=1;});
