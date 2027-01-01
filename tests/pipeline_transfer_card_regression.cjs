"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const el = (tag, className, text = "") => ({
 tag, className, text, attributes: {}, children: [],
 append(...nodes) { this.children.push(...nodes); },
 setAttribute(k, value) { this.attributes[k] = value; },
});
const walk = (node) => [node, ...node.children.flatMap(walk)];
const vars = {
 el, svgBar: (value) => ({...el("svg", "progress"), value}),
 fmtDur: (value) => String(value),paintConfirmedProgress(){},stopProgressMotion(){},progressIdentity(){return null;},
};
vm.createContext(vars);
vm.runInContext(app.slice(app.indexOf(" const metricNumber"), app.indexOf(" const fmtDur")) +
 app.slice(app.indexOf(" function nsfwScanLabel("),app.indexOf(" function liveCard(")) +
 app.slice(app.indexOf(" function renderTodayOutput("), app.indexOf(" function queueViewport(")) +
 "\nthis.draw = renderPipelineStage; this.today = renderTodayOutput;",vars);
const known = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"prefetch", display_name:"Episode 05.mkv", progress:25, current_bytes:312000000, total_bytes:1248000000, speed:"12.37 MiB/s", eta:80,
}));
assert.ok(known.some(e => e.text === "01 · Prefetch"));
assert.ok(known.some(e => e.className === "stage-file" && e.text === "Episode 05.mkv"));
assert.ok(known.some(e => e.text === "312.0 MB of 1.25 GB"));
assert.ok(known.some(e => e.value === 25));
assert.ok(known.some(e => e.text === "ETA 80"));

const unknown = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"prefetch", progress:null, current_bytes:312000000, total_bytes:null, speed:"12.37 MiB/s", eta:null,
}));
assert.ok(unknown.some(e => e.text === "312.0 MB downloaded"));
assert.ok(unknown.some(e => e.text === "Total size unknown"));
assert.ok(unknown.some(e => e.attributes["aria-label"] === "Prefetch progress unknown" && e.value === undefined));
assert.ok(!unknown.some(e => e.value === 100 || e.text === "100.0%"));
const waitingPrefetch = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"prefetch", progress:null, display_name:"Next.mkv", total_bytes:1250000000,
}));
assert.ok(waitingPrefetch.some(e=>e.text==="Total 1.25 GB"),"known prefetch size is shown before the first byte callback");
assert.ok(waitingPrefetch.some(e=>e.attributes["aria-label"]==="Prefetch progress unknown"));
assert.ok(!waitingPrefetch.some(e=>/0 B of/.test(e.text||"")),"do not invent a downloaded byte count");
const waitingState=walk(vars.draw("download","01","Download",{transfer_kind:"prefetch",progress:null,transfer_state:"waiting",total_bytes:10}));
assert.ok(waitingState.some(e=>e.text==="Waiting"));
assert.ok(waitingState.some(e=>e.text==="Waiting for progress"));
const staleState=walk(vars.draw("download","01","Download",{transfer_kind:"prefetch",progress:null,transfer_state:"stale",total_bytes:10}));
assert.ok(staleState.some(e=>e.text==="No recent update"&&e.className.includes("warn")));
assert.ok(staleState.some(e=>e.text==="No recent progress"));



const foreground = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"foreground", progress:50, current_bytes:1000000, total_bytes:2000000,
}));
assert.ok(foreground.some(e => e.text === "01 · Download"));
assert.ok(foreground.some(e => e.text === "1.00 MB of 2.00 MB"));

const savings = walk(vars.today({
 jobs:1, input_bytes:1580000000, output_bytes:190000000, saved_bytes:1390000000, avg_savings_pct:88.0,
}));
assert.ok(savings.some(e => e.text === "Today's Output"));
assert.ok(savings.some(e => e.className === "kpi-val num" && e.text === "190.0 MB"));
assert.ok(savings.some(e => e.text === "Saved 1.39 GB (88.0%)"));
const grew = walk(vars.today({
 jobs:2, input_bytes:100000000, output_bytes:120000000, saved_bytes:-20000000, avg_savings_pct:-20,
}));
assert.ok(grew.some(e => e.className === "kpi-val num" && e.text === "120.0 MB"));
assert.ok(grew.some(e => e.text === "Output grew by 20.00 MB (20.0%)"));

const savingsOnly = walk(vars.today({
 jobs:3, input_bytes:null, output_bytes:null, saved_bytes:1000000, avg_savings_pct:null,
}));
assert.ok(savingsOnly.some(e => e.className === "kpi-val num" && e.text === "—"));
assert.ok(savingsOnly.some(e => e.text === "Saved 1.00 MB"));
assert.ok(!savingsOnly.some(e => /100\.0%/.test(e.text)));


const upload = walk(vars.draw("upload", "03", "Upload", {
 progress:50, current_bytes:150000000, total_bytes:300000000, speed:"5.00 MiB/s", eta:30,
}));
assert.ok(upload.some(e=>e.text==="150.0 MB of 300.0 MB"),"upload should show the available byte totals");
assert.ok(upload.some(e=>e.text==="ETA 30"));
const unknownUpload = walk(vars.draw("upload", "03", "Upload", {
 progress:null, current_bytes:150000000, total_bytes:null,
}));
assert.ok(unknownUpload.some(e=>e.text==="150.0 MB uploaded"));
assert.ok(unknownUpload.some(e=>e.text==="Total size unknown"));
const noUploadSample = walk(vars.draw("upload", "03", "Upload", {progress:null}));
assert.ok(!noUploadSample.some(e=>e.className==="stage-transfer num"));
const waitingUpload = walk(vars.draw("upload", "03", "Upload", {progress:null,total_bytes:300000000}));
assert.ok(waitingUpload.some(e=>e.text==="Total 300.0 MB"),"known part size is visible during upload setup");
assert.ok(!waitingUpload.some(e=>/0 B of/.test(e.text||"")),"no invented uploaded byte count");


const encoding = walk(vars.draw("encode", "02", "Encode", {
 name:"Current source & episode.mkv", progress:30, preset:"Fast", codec:"libx265",
}));
assert.ok(encoding.some(e=>e.className==="stage-file" && e.text==="Current source & episode.mkv"));
assert.ok(encoding.some(e=>e.text==="Fast"));
assert.ok(encoding.some(e=>e.text==="libx265"));

const namedDownload = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"foreground", display_name:"Source.mkv", progress:20,
}));
assert.ok(namedDownload.some(e=>e.className==="stage-file" && e.text==="Source.mkv"));
const namedUpload = walk(vars.draw("upload", "03", "Upload", {
 display_name:"Output.mkv", progress:20,
}));
assert.ok(namedUpload.some(e=>e.className==="stage-file" && e.text==="Output.mkv"));

vm.runInContext(app.slice(app.indexOf(" function liveCard("), app.indexOf(" function field(")) +
 "\nthis.activeCard = liveCard;",
 Object.assign(vars, {titleCase:x=>x, fmtNum:(x,suffix)=>x == null ? "—" : String(x)+suffix, btn:label=>el("button","",label)}));
const waitingActive = walk(vars.activeCard({stage:"download",progress_pct:null,display_name:"Current.mkv",elapsed_seconds:2}));
assert.ok(waitingActive.some(e=>e.text==="Active"),"unknown active progress must not look idle");
assert.ok(waitingActive.some(e=>e.className==="stage-file"&&e.text==="Current.mkv"));
assert.ok(waitingActive.some(e=>e.tag==="progress"&&e.value===undefined&&e.attributes["aria-label"]==="download progress unknown"));
assert.ok(!waitingActive.some(e=>e.tag==="svg"&&e.value===null));
const waitingKnown = walk(vars.activeCard({stage:"download",progress_pct:null,display_name:"Current.mkv",total_bytes:1250000000,elapsed_seconds:2}));
assert.ok(waitingKnown.some(e=>e.text==="Total 1.25 GB"));
assert.ok(!waitingKnown.some(e=>/0 B of/.test(e.text||"")));
const activeKnown = walk(vars.activeCard({stage:"download",progress_pct:20,current_bytes:250000000,total_bytes:1250000000,elapsed_seconds:2}));
assert.ok(activeKnown.some(e=>e.text==="250.0 MB of 1.25 GB"));
const activePart = walk(vars.activeCard({stage:"download",progress_pct:30,current_bytes:30,total_bytes:100,fragment_index:2,fragment_count:5,elapsed_seconds:2}));
assert.ok(activePart.some(e=>e.text==="Part 2 of 5"),"foreground Active Job must report the same measured part as its Pipeline card");
assert.ok(activePart.some(e=>e.text==="30%"),"the overall measured byte percentage is not replaced by part progress");
const activePartUnknown = walk(vars.activeCard({stage:"download",progress_pct:null,fragment_index:0,fragment_count:5}));
assert.ok(activePartUnknown.some(e=>e.text==="Part 0 of 5"));
assert.ok(activePartUnknown.some(e=>e.tag==="progress"),"a part count must not invent overall percentage");
for(const [fragment_index,fragment_count] of [[6,5],[true,5],[1.5,5],[2,null],[0,0],[1,Number.MAX_VALUE]]){
 const invalid=walk(vars.activeCard({stage:"download",progress_pct:null,fragment_index,fragment_count}));
 assert.ok(!invalid.some(e=>/^Part /.test(e.text||"")));
}
const unrelatedPart = walk(vars.activeCard({stage:"encode",progress_pct:20,fragment_index:2,fragment_count:5}));
assert.ok(!unrelatedPart.some(e=>/^Part /.test(e.text||"")));



const unavailableScan = walk(vars.draw("encode", "02", "Encode", {progress:25,nsfw_scan:{status:"unavailable",reason:"runtime"}}));
assert.ok(unavailableScan.some(e=>e.text==="NSFW scan unavailable · model runtime"));
const partialScan = walk(vars.draw("encode","02","Encode",{progress:25,nsfw_scan:{status:"unavailable",reason:"incomplete",samples:3}}));
assert.ok(partialScan.some(e=>e.text==="NSFW scan unavailable · incomplete · 3 frames"));
assert.ok(!partialScan.some(e=>/no flag|safe/i.test(e.text??"")));
const coverageScan = walk(vars.draw("encode","02","Encode",{progress:25,nsfw_scan:{status:"unavailable",reason:"incomplete",mode:"balanced",samples:3,planned:8}}));
assert.ok(coverageScan.some(e=>e.text==="NSFW scan unavailable · incomplete · 3/8 frames"));
const malformedCoverage = walk(vars.draw("encode","02","Encode",{nsfw_scan:{status:"unavailable",reason:"incomplete",mode:"balanced",samples:3,planned:16}}));
assert.ok(malformedCoverage.some(e=>e.text==="NSFW scan unavailable · incomplete · 3 frames"));
const cleanScan = walk(vars.activeCard({stage:"encode",progress_pct:25,nsfw_scan:{status:"no_flag",samples:8}}));
assert.ok(cleanScan.some(e=>e.text==="NSFW scan: no flag · 8 frames"));
assert.ok(!cleanScan.some(e=>/safe/i.test(e.text??"")));

const standalone = walk(vars.activeCard({stage:"encode",progress_pct:20,can_cancel:false,id:"manual-attempt"}));
assert.ok(standalone.some(e=>e.text==="pause encode"));
assert.ok(!standalone.some(e=>e.text==="Cancel job"||e.text==="Cancel & requeue"));
const owned=walk(vars.activeCard({stage:"encode",progress_pct:20,can_cancel:true,id:"queue-attempt"}));
assert.ok(owned.some(e=>e.text==="Cancel job")&&owned.some(e=>e.text==="Cancel & requeue"));

// Exercise the actual cards with the same projection used by REST and SSE.
vm.runInContext(app.slice(app.indexOf(" const DASHBOARD_PRIVACY_SETTINGS ="), app.indexOf(" // HTTP Client")),vars);
const secretJob = {stage:"encode",id:"job-secret",name:"private-video.mkv",category:"nsfw",
 progress_pct:52,progress:52,nsfw_scan:{status:"flagged",samples:8},preset:"fast"};
const hidden = vars.dashboardPrivacyProjection("/api/overview",{active_job:secretJob,stages:{encode:secretJob}},
 {dashboard_hide_filenames:true,dashboard_hide_nsfw_badges:true});
for (const [nodes, expectedPreset] of [
 [walk(vars.activeCard(hidden.active_job)), "Preset: fast"],
 [walk(vars.draw("encode","02","Encode",hidden.stages.encode)), "fast"],
]) {
 assert.ok(nodes.some(e=>e.text==="File name hidden"));
 assert.ok(!nodes.some(e=>/private-video|NSFW/i.test(e.text||"")));
 assert.ok(nodes.some(e=>e.text===expectedPreset),"preserve useful preset details");
}
assert.ok(walk(vars.activeCard(hidden.active_job)).some(e=>e.text==="Actual codec: Unknown"),
 "missing actual codec must not be inferred from the preset");

const withParts = walk(vars.draw("download", "01", "Download", {
 progress:30, current_bytes:30, total_bytes:100, fragment_index:2, fragment_count:5,
}));
assert.ok(withParts.some(e=>e.text==="Part 2 of 5"));
assert.ok(withParts.some(e=>e.text==="30.0%"));
for(const [index,count] of [[6,5],[true,5],[1.5,5],[2,null],[0,0],[1,Number.MAX_VALUE]]){
 const invalid=walk(vars.draw("download","01","Download",{progress:null,fragment_index:index,fragment_count:count}));
 assert.ok(!invalid.some(e=>/^Part /.test(e.text||"")));
}
for(const state of [{transfer_state:"waiting"},{transfer_state:"stale"},{is_paused:true}]){
 const stopped=walk(vars.draw("download","01","Download",{progress:null,...state}));
 assert.ok(!stopped.some(e=>e.tag==="progress"),"unknown inactive transfer must not animate as if moving");
 assert.ok(stopped.some(e=>e.className==="stage-unknown-idle"));
}

// The prominent Active Job card must agree with its corresponding Pipeline
// card: no moving bar for a waiting, stale, or paused unknown measurement.
for (const [state,label] of [
 [{transfer_state:"waiting"},"Waiting"],
 [{transfer_state:"stale"},"No recent update"],
 [{is_paused:true},"Paused"],
]) {
 const stopped=walk(vars.activeCard({stage:"download",progress_pct:null,...state}));
 assert.ok(stopped.some(e=>e.text===label));
 assert.ok(!stopped.some(e=>e.tag==="progress"||e.tag==="svg"),"unknown inactive job must not show animation or an invented percentage");
 assert.ok(stopped.some(e=>e.className==="stage-unknown-idle"&&e.attributes["aria-hidden"]==="true"));
}

 
// The legacy concatenated source helper strips module imports. Exercise the real
// Overview drain click callback and require its UI dependency in the ESM scope.
(async function checkOverviewDrainFeedback() {
 const webDir = require("node:path").dirname(process.argv[2] || require("node:path").join(__dirname,"../bot/web/app.js"));
 const source = fs.readFileSync(require("node:path").join(webDir,"js/views/overview.js"),"utf8");
 const uiImport = source.match(/^import\s*\{([^}]+)\}\s*from\s*"\.\.\/ui\.js";/m);
 assert.ok(uiImport && uiImport[1].split(",").map(x=>x.trim()).includes("toast"),
  "Overview drain needs its own ESM toast import; a successful request must not show a ReferenceError");
 const callback = source.match(/btn\("Drain",\s*(async\s*\(\)\s*=>\s*\{[\s\S]*?\})\s*,\s*"btn sm warn ops-drain-toggle"\)/);
 assert.ok(callback,"actual Overview drain control must be exercised");
 let enabled = false;
 let reject = false;
 const requests = [], notices = [];
 const click = vm.runInNewContext("(" + callback[1] + ")", {
  actions: {querySelector: selector => {
   assert.equal(selector,".ops-drain-toggle");
   return {getAttribute: key => {assert.equal(key,"aria-pressed"); return String(enabled);}};
  }},
  mutate: async (path,body) => {
   requests.push([path,body.enabled]);
   if (reject) throw new Error("failed request");
   enabled=body.enabled;
   return {message: enabled ? "Drain enabled" : "Drain disabled"};
  },
  toast: (message,kind) => notices.push([message,kind]),
 });
 await click();
 await click();
 assert.deepEqual(requests,[["/api/ops/drain",true],["/api/ops/drain",false]]);
 assert.deepEqual(notices,[["Drain enabled","ok"],["Drain disabled","ok"]]);
 reject=true;
 await assert.rejects(click(),/failed request/);
 assert.equal(notices.length,2,"a failed request must not show success");
})().catch(error => { console.error(error); process.exitCode=1; });
