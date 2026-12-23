"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
let width = 360, height = 800, objectId = 0;
const stage = {style:{aspectRatio:""}};
const img = {hidden:true, removeAttribute(){this.src="";}};
const placeholder = {hidden:false};
const live = {mounted:true, active:true, paused:false, jobId:"job", previewId:"attempt",
 gen:0, inFlight:false, hasFrame:false, els:{stage,img,placeholder}};
const environment = vm.createContext({
 LIVE:live, S:{view:"live"}, AbortController, Date,
 document:{hidden:false}, clearTimeout:()=>{}, setTimeout:()=>0,
 updateLiveFrameMeta:()=>{}, setLiveBadge:()=>{}, scheduleLiveTimer:()=>{},
 fetch:async()=>({ok:true, headers:{get:()=>"1"},blob:async()=>({})}),
 URL:{createObjectURL:()=>`blob:${++objectId}`,revokeObjectURL:()=>{}},
 Image:class {constructor(){this.naturalWidth=width;this.naturalHeight=height;} async decode(){}},
});
vm.runInContext(app.slice(app.indexOf(" const clearLiveTimer ="),app.indexOf(" const shouldAutoRefreshLive =")), environment);
vm.runInContext(app.slice(app.indexOf(" async function fetchLiveFrame("),app.indexOf(" function teardownLive(")),environment);
(async()=>{
 await environment.fetchLiveFrame(true);
 assert.equal(stage.style.aspectRatio,"360 / 800","portrait stage must adapt to decoded frame");
 assert.equal(img.hidden,false);
 width=1280; height=720;
 await environment.fetchLiveFrame(true);
 assert.equal(stage.style.aspectRatio,"1280 / 720","landscape frame restores landscape ratio");
 vm.runInContext("resetLiveFrame()",environment);
 assert.equal(stage.style.aspectRatio,"","new job starts with default stage geometry");
 assert.equal(img.hidden,true);
 width=800; height=800;
 await environment.fetchLiveFrame(true);
 assert.equal(stage.style.aspectRatio,"800 / 800","square frame also uses its real ratio");
})().catch(error=>{console.error(error); process.exitCode=1;});
