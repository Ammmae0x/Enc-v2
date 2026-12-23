"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
let nextTimer = 0, nextUrl = 0, scheduled = 0, fetchCount = 0, fetchMode = "hang", decodeMode = "ready";
const timers = new Map(), revoked = [], badges = [];
let visibilityChange, lastUrl;
const document = {hidden:false,addEventListener(name,fn){if(name==="visibilitychange") visibilityChange=fn;}};
const state = {view:"live",liveIntervalMs:0};
const never = () => new Promise(() => {});
const live = {mounted:true, active:true, paused:false, jobId:"job", previewId:"attempt",
 gen:0, inFlight:false, hasFrame:false, els:{stage:{style:{}},img:{hidden:true,removeAttribute(){delete this.src}},placeholder:{hidden:false}}};
const env = vm.createContext({
 LIVE:live,S:state,document,AbortController,Date,
 closeSSE(){},connectSSE(){},refresh(){},clearLiveAgeTimer(){},syncLiveAgeTimer(){},clearProgressMotion(){},shouldAutoRefreshLive:()=>false,
 setTimeout(fn,ms){const id=++nextTimer;timers.set(id,{fn,ms});return id;},
 clearTimeout(id){timers.delete(id);},
 scheduleLiveTimer(){scheduled++;},setLiveBadge(label){badges.push(label)},updateLiveFrameMeta(){},
 fetch:url=>{fetchCount++;lastUrl=url;return fetchMode==="hang"?never():Promise.resolve({ok:true,headers:{get:()=>"1"},blob:()=>fetchMode==="body"?never():Promise.resolve({})});},
 URL:{createObjectURL:()=>`blob:${++nextUrl}`,revokeObjectURL:value=>revoked.push(value)},
 Image:class {constructor(){this.naturalWidth=360;this.naturalHeight=800;} decode(){return decodeMode==="hang"?never():Promise.resolve();}}
});
vm.runInContext(app.slice(app.indexOf(" const clearLiveTimer ="),app.indexOf(" const shouldAutoRefreshLive ="))
 + app.slice(app.indexOf(" async function fetchLiveFrame("),app.indexOf(" function teardownLive(")),env);
vm.runInContext(app.slice(app.indexOf(' document.addEventListener("visibilitychange"'),
 app.indexOf(" syncNav();",app.indexOf(' document.addEventListener("visibilitychange"'))),env);
async function flush(){for(let i=0;i<12;i++)await Promise.resolve();}
function expire(){
 const entry=[...timers.values()].find(x=>x.ms>=5000);
 assert.ok(entry,"in-flight request needs a bounded deadline");
 entry.fn();
}
(async()=>{
 // Even a fetch implementation that never settles must release its slot.
 const stuck=env.fetchLiveFrame(false); await flush(); expire(); await stuck;
 assert.equal(live.inFlight,false); assert.equal(badges.at(-1),"Retrying…"); assert.equal(scheduled,1);
 assert.equal(timers.size,0);

 // A valid image can replace the failed request.
 fetchMode="ready";
 await env.fetchLiveFrame(true);
 assert.equal(live.objectUrl,"blob:1");assert.equal(live.hasFrame,true);

 fetchMode="body";
 const body=env.fetchLiveFrame(false);await flush();expire();await body;
 assert.equal(live.objectUrl,"blob:1");assert.equal(nextUrl,1);assert.equal(live.inFlight,false);
 assert.equal(timers.size,0);
 fetchMode="ready";

 // Decode may stall after the bytes have arrived. Release the unused URL
 // while preserving the last valid picture and scheduling another attempt.
 decodeMode="hang";
 const decode=env.fetchLiveFrame(false); await flush();
 assert.equal(nextUrl,2);expire();await decode;
 assert.deepEqual(revoked,["blob:2"]);assert.equal(live.objectUrl,"blob:1");assert.equal(live.inFlight,false);
 assert.equal(timers.size,0);

 // Changing source/visibility should revoke a pending decode immediately,
 // not wait for its deadline or clear the existing displayed frame.
 const aborted=env.fetchLiveFrame(false);await flush();
 assert.equal(nextUrl,3);vm.runInContext("abortLiveFetch()",env);await aborted;
 assert.deepEqual(revoked,["blob:2","blob:3"]);assert.equal(live.objectUrl,"blob:1");
 assert.equal(timers.size,0);assert.equal(live.inFlight,false);

 // A REST snapshot can finish after the tab goes into the background.
 // Do not start FFmpeg work from that hidden snapshot. The interrupted
 // initial frame should still load once on return, even with Auto Off.
 decodeMode="ready";fetchMode="ready";
 vm.runInContext("resetLiveFrame()",env);
 document.hidden=true;visibilityChange();
 const beforeHidden=fetchCount;
 await env.fetchLiveFrame(false);
 assert.equal(fetchCount,beforeHidden,"hidden tab must not start another frame extraction");
 assert.equal(live.hasFrame,false);
 live.paused=true;
 document.hidden=false;visibilityChange();await flush();
 assert.equal(fetchCount,beforeHidden+1,"returning to an interrupted initial preview loads one frame even when paused or Auto Off");
 assert.equal(live.hasFrame,true);
 assert.equal(live.inFlight,false);
 document.hidden=true;visibilityChange();
 document.hidden=false;visibilityChange();await flush();
 assert.equal(fetchCount,beforeHidden+1,"Auto Off with an existing picture must not restart frame extraction");

 // A manual request queued behind an automatic extraction belongs to the
 // user, even if they temporarily background the tab before it can run.
 fetchMode="hang";
 const active=env.fetchLiveFrame(false);await flush();
 await env.fetchLiveFrame(true);assert.equal(live.pendingManual,true);
 document.hidden=true;visibilityChange();await active;
 fetchMode="ready";
 const beforePending=fetchCount;
 document.hidden=false;visibilityChange();await flush();
 assert.equal(fetchCount,beforePending+1,"queued manual refresh resumes once with Auto Off");
 assert.match(lastUrl,/fresh=1/);
 assert.equal(live.pendingManual,false);
})().catch(error=>{console.error(error);process.exitCode=1;});
