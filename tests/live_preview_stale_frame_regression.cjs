"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const badges = [], revoked = [];
let stale = true, serial = 0, scheduled = 0;
let now = 1_700_000_000_000;
class TestDate extends Date {
 constructor(...args) { super(...(args.length ? args : [now])); }
 static now() { return now; }
}
const live = {
 mounted:true, active:true, paused:false, jobId:"job", previewId:"attempt",
 gen:0, hasFrame:false, inFlight:false, lastFrameSec:null, lastUpdatedAt:null,
 els:{stage:{style:{}},img:{hidden:true},placeholder:{hidden:false}}
};
const env = vm.createContext({
 LIVE:live,S:{view:"live",liveIntervalMs:5000},document:{hidden:false},AbortController,Date:TestDate,setTimeout,clearTimeout,
 clearLiveTimer(){},scheduleLiveTimer(){scheduled++;},setLiveBadge(label){badges.push(label)},updateLiveFrameMeta(){},
 fetch:async()=>({ok:true,headers:{get(name){
  if(name==="X-Frame-Seconds")return stale?"12":"20";
  if(name==="X-Frame-Stale")return stale?"1":null;
  if(name==="X-Frame-Age-Seconds")return stale?"15":null;
  return null;
 }},blob:async()=>({})}),
 URL:{createObjectURL:()=>`blob:${++serial}`,revokeObjectURL:value=>revoked.push(value)},
 Image:class{constructor(){this.naturalWidth=720;this.naturalHeight=406;} decode(){now += 250; return Promise.resolve();}},
});
vm.runInContext(app.slice(app.indexOf(" async function fetchLiveFrame("),app.indexOf(" function teardownLive(")),env);
(async()=>{
 const start=TestDate.now();
 await env.fetchLiveFrame(false);
 assert.equal(live.hasFrame,true,"a fresh viewer displays the server's last good image");
 assert.equal(live.els.img.hidden,false);
 assert.equal(live.lastFrameSec,12);
 assert.equal(live.lastUpdatedAt.getTime(),start-15000,"stale frame age is anchored to response receipt, not image decode");
 assert.equal(badges.at(-1),"Last frame · retrying…");
 assert.equal(live.errorState,"retrying");
 assert.equal(scheduled,1);

 stale=false;
 await env.fetchLiveFrame(false);
 assert.equal(live.lastFrameSec,20);
 assert.equal(live.lastUpdatedAt.getTime(),TestDate.now());
 assert.equal(badges.at(-1),"Live");
 assert.equal(live.errorState,null);
 assert.deepEqual(revoked,["blob:1"]);

 stale=true; live.paused=true;
 await env.fetchLiveFrame(true);
 assert.equal(badges.at(-1),"Last frame · refresh");
})().catch(error=>{console.error(error);process.exitCode=1;});
