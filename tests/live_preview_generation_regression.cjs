"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const noop = () => {};
const elem = () => ({setAttribute:noop,removeAttribute:noop});
const fields = ["layout","idleCard","refreshBtn","compareBtn","toggleBtn","stateBadge","presetName","presetBadge","codecBadge",
 "categoryBadge","scanBadge","pctVal","videoTs","pbar","pbarFill","fps","speed","bitrate","eta","elapsedVal","sizeVal","sizeRow"];
const live = {mounted:true, active:true, paused:false, jobId:"same-queue-job", previewId:"old-attempt",
 gen:0, hasFrame:true, els:{root:{isConnected:true},...Object.fromEntries(fields.map(k=>[k,elem()]))}};
let reset=0, fetched=[];
const env = vm.createContext({
 LIVE:live, S:{view:"live"}, document:{hidden:false}, AbortController, Date, setTimeout, clearTimeout,
 paintConfirmedProgress:noop,stopProgressMotion:noop,progressIdentity:()=>null,
 resetLiveFrame:()=>{reset++;},discardLiveFrame:()=>{live.hasFrame=false;},setLiveBadge:noop,updateChrome:noop,
 fmtNum:()=>"",fmtDur:()=>"",clearLiveTimer:noop,scheduleLiveTimer:noop,shouldAutoRefreshLive:()=>false,
 fetch:async url=>{fetched.push(url);return {ok:false,status:409};},
});
vm.runInContext(app.slice(app.indexOf(" async function fetchLiveFrame("),app.indexOf(" function teardownLive(")),env);
vm.runInContext(app.slice(app.indexOf(" function nsfwScanLabel("),app.indexOf(" function liveCard(")) + app.slice(app.indexOf(" function updateLive("),app.indexOf(" function renderLive(")),env);
(async()=>{
 await env.fetchLiveFrame(true);
 assert.equal(new URL(fetched[0],"https://local.invalid").searchParams.get("preview_id"),"old-attempt",
  "preview request must identify the actual displayed encode attempt");
 env.updateLive({active_job:{stage:"encode",id:"same-queue-job",preview_id:"new-attempt",name:"Current source.mkv",preset:"fast",nsfw_scan:{status:"no_flag",samples:8}}});
 assert.equal(live.els.scanBadge.textContent,"NSFW scan: no flag · 8 frames");
 assert.equal(live.els.scanBadge.hidden,false);
 assert.equal(reset,1,"a retry with the same queue ID must discard the previous frame");
 assert.equal(live.previewId,"new-attempt");
 assert.equal(live.els.presetName.textContent,"Current source.mkv");
 assert.equal(live.els.presetBadge.textContent,"fast");
 assert.equal(live.els.presetBadge.hidden,false);
 env.updateLive({active_job:{stage:"encode",id:"same-queue-job",preview_id:"new-attempt",preset:"fast"}});
 assert.equal(live.els.presetName.textContent,"fast");
 assert.equal(live.els.presetBadge.hidden,true);
 assert.equal(live.els.scanBadge.hidden,true,"no stale scan status on the next snapshot");
 assert.equal(new URL(fetched[1],"https://local.invalid").searchParams.get("preview_id"),"new-attempt");
})().catch(error=>{console.error(error); process.exitCode=1;});
