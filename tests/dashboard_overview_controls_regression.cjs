"use strict";
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const app=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const walk=n=>[n,...n.children.flatMap(walk)];
class Node {
 constructor(tag,cls="",text=""){Object.assign(this,{tag,cls,text,children:[],attributes:{},events:{},value:""});}
 get className(){return this.cls;}
 set className(v){this.cls=v;}
 get textContent(){return this.text;}
 set textContent(v){this.text=v;}
 get firstElementChild(){return this.children[0]??null;}
 get lastElementChild(){return this.children.at(-1)??null;}
 setAttribute(k,v){this.attributes[k]=v;}
 getAttribute(k){return this.attributes[k]??null;}
 addEventListener(k,fn){this.events[k]=fn;}
 remove(){if(this.parent){this.detaches=(this.detaches||0)+1;this.parent.children=this.parent.children.filter(child=>child!==this);this.parent=null;}}
 append(...nodes){for(const node of nodes){node.remove();node.parent=this;this.children.push(node);}}
 insertBefore(node,ref){node.remove();node.parent=this;this.children.splice(this.children.indexOf(ref),0,node);}
 replaceChildren(...nodes){for(const child of [...this.children])child.remove();this.append(...nodes);}
 add(node){this.append(node);}
 querySelector(selector){return walk(this).slice(1).find(n=>selector==="."+n.cls)||null;}
}
const root=new Node("div"),actions=new Node("div");
const el=(...args)=>new Node(...args);
let pollSchedules=0, dailyChartBuilds=0;
const S={pollMs:5000,ramRing:[]};
const env={S,$:id=>id==="view-actions"?actions:root,el,btn:(label,click)=>Object.assign(el("button","",label),{click}),
 updateChrome:()=>{},fmtBytes:String,fmtDur:String,svgGauge:value=>Object.assign(el("svg"),{value}),svgSpark:values=>Object.assign(el("svg"),{values:[...values]}),
 svg:(tag,attrs={})=>Object.assign(el(tag,attrs.class||""),{attributes:attrs}),svgBar:()=>el("svg"),fmtNum:(x,suffix="")=>String(x)+suffix,titleCase:x=>x,mutate:()=>Promise.resolve(),go:()=>{},renderPipelineStage:()=>el("div"),renderTodayOutput:()=>el("div"),
 paintConfirmedProgress:()=>{},stopProgressMotion:()=>{},progressIdentity:()=>null,
 compareFrames:()=>{},refresh:()=>{},schedulePoll:()=>pollSchedules++,
 localStorage:{setItem:()=>{}},Option:function(label,value){return Object.assign(el("option","",label),{value});}};
vm.createContext(env);
vm.runInContext(app.slice(app.indexOf(" const metricNumber ="),app.indexOf(" const fmtBytes ="))+"\nthis.diskDisplayMetrics=diskDisplayMetrics;this.ramUsagePct=ramUsagePct;",env);
const chartSource=app.slice(app.indexOf(" const svgDailyChart ="),app.indexOf(" // Toasts & Confirmation Modal"));
const actualChart=vm.runInContext("(()=>{"+chartSource+";return svgDailyChart;})()",env);
env.svgDailyChart=daily=>{dailyChartBuilds++;return actualChart(daily);};
vm.runInContext(app.slice(app.indexOf(" function nsfwScanLabel("),app.indexOf(" function field(")) + app.slice(app.indexOf(" function renderOverview("),app.indexOf(" function renderTodayOutput("))+"\nthis.draw=renderOverview;",env);
const overview={memory:{pct:22},disk:{pct:5},queue_length:1,uptime_seconds:10};
env.draw(overview);
const before=walk(actions).find(n=>n.tag==="select");
const pause=walk(actions).find(n=>n.text==="Pause");
const quarantine=walk(root).find(n=>n.text==="Quarantine: 0");
const errorRing=walk(root).find(n=>n.text==="Error Ring: 0");
const health=quarantine.parent;
pause.disabled=true; // request currently in flight
env.draw({...overview,queue_length:2,quarantine_count:3,error_ring_count:2,uptime_seconds:11,active_category:"nsfw"});
assert.equal(walk(root).find(n=>n.text==="Quarantine: 3"),quarantine,"health navigation must remain mounted during polling");
assert.equal(walk(root).find(n=>n.text==="Error Ring: 2"),errorRing);
assert.ok(quarantine.className.includes("warn"));
assert.ok(errorRing.className.includes("crit"));
assert.equal(health.detaches||0,0);
assert.equal(quarantine.detaches||0,0);
assert.ok(walk(health).some(n=>n.text==="Uptime 11"));
assert.ok(walk(health).some(n=>n.text==="🔞 NSFW · Active job"));
env.draw(overview);
assert.equal(walk(root).find(n=>n.text==="Quarantine: 0"),quarantine);
assert.ok(!walk(health).some(n=>n.text==="🔞 NSFW · Active job"));
assert.equal(walk(actions).find(n=>n.tag==="select"),before,"live updates must not close the native interval picker");
assert.equal(walk(actions).find(n=>n.text==="Pause"),pause);
assert.equal(pause.disabled,true);
before.value="15000";before.events.change();
assert.equal(S.pollMs,15000);
assert.equal(pollSchedules,1);
actions.replaceChildren(); // navigate away and return
env.draw(overview);
assert.notEqual(walk(actions).find(n=>n.tag==="select"),before);

// Real-time memory and encoding progress change frequently, but daily
// savings only change when the retained history changes. Reuse the mounted
// chart and build it again only for a genuinely different chart snapshot.
const daily = Array.from({length:14}, (_,i)=>({date:"2026-12-"+String(i+1).padStart(2,"0"),saved_gb:i/10,jobs:i}));
env.draw({...overview,daily});
const chart=walk(root).find(n=>n.cls==="chart-wrap");
const builds=dailyChartBuilds;
assert.equal(walk(chart).length,56,"synthetic 14-day chart should contain its actual SVG nodes");
for(let i=0;i<30;i++){
 env.draw({...overview,daily:daily.map(row=>({...row})),memory:{pct:i},uptime_seconds:i});
}
assert.equal(dailyChartBuilds,builds,"unchanged day rows must not recreate the SVG during frequent telemetry");
assert.equal(walk(root).find(n=>n.cls==="chart-wrap"),chart);
assert.equal(chart.parent.detaches||0,0,"the mounted chart and browser hover must survive a telemetry update");
const updated=daily.map((row,i)=>i===13?{...row,jobs:row.jobs+1,saved_gb:-0.2}:row);
env.draw({...overview,daily:updated});
assert.equal(dailyChartBuilds,builds+1,"a real daily change must rebuild the chart");
const updatedChart=walk(root).find(n=>n.cls==="chart-wrap");
assert.notEqual(updatedChart,chart);
assert.ok(walk(updatedChart).some(n=>n.textContent.includes("-0.20 GB net savings (output grew) (14 jobs)")));
env.draw({...overview,daily:[]});
assert.equal(dailyChartBuilds,builds+2,"empty snapshots must clear old chart data");
walk(root).find(n=>n.cls==="chart-wrap").parent.remove();
env.draw({...overview,daily:[]});
assert.equal(dailyChartBuilds,builds+3,"returning from another view recreates the chart");
assert.ok(walk(root).some(n=>n.text==="No daily compression data yet."));

// Static KPI cards must not churn while only the live RAM samples change.
env.renderTodayOutput=vm.runInContext("(()=>{"+app.slice(app.indexOf(" function renderTodayOutput("),app.indexOf(" function renderPipelineStage("))+";return renderTodayOutput;})()",env);
const stableKpi={...overview,disk:{pct:10,used_bytes:10,limit_bytes:100,free_bytes:90},today:{jobs:4,saved_bytes:20,output_bytes:100,avg_savings_pct:20},active_preset:{name:"Test",summary:"Neutral"}};
env.draw(stableKpi);
const grid=walk(root).find(n=>n.cls==="kpi-grid");
const diskRef=grid.children[1],queueRef=grid.children[2],todayRef=grid.children[3];
for(let i=0;i<30;i++){
 env.draw({...stableKpi,memory:{pct:i},uptime_seconds:i,
  disk:{...stableKpi.disk},today:{...stableKpi.today},active_preset:{...stableKpi.active_preset}});
}
assert.equal(walk(root).find(n=>n.cls==="kpi-grid"),grid,"telemetry must retain the KPI grid");
assert.equal(grid.children[1],diskRef);
assert.equal(grid.children[2],queueRef);
assert.equal(grid.children[3],todayRef);
for(const node of [grid,diskRef,queueRef,todayRef])assert.equal(node.detaches||0,0,"unchanged cards remain mounted");
env.draw({...stableKpi,queue_length:3});
assert.equal(grid.children[1],diskRef);
assert.notEqual(grid.children[2],queueRef);
assert.equal(grid.children[3],todayRef);
assert.ok(walk(grid.children[2]).some(n=>n.text==="3 jobs"));
env.draw({...stableKpi,today:{...stableKpi.today,jobs:5}});
assert.notEqual(grid.children[3],todayRef);
assert.ok(walk(grid.children[3]).some(n=>n.text==="5 done"));

// Distinct mounted media volumes must remain visible on narrow and wide
// layouts; the workspace disk's free bytes should be explicitly labeled.
env.draw({...overview,disk:{pct:60,used_bytes:60,limit_bytes:100,free_bytes:40,volumes:[
 {name:"Downloads / Prefetch",free_bytes:2,limit_bytes:10},
 {name:"Encode",free_bytes:15,limit_bytes:20}
]}});
assert.ok(walk(root).some(n=>n.text==="Disk Space · App"));
assert.ok(walk(root).some(n=>n.text==="Downloads / Prefetch: 2 free / 10"));
assert.ok(walk(root).some(n=>n.text==="Encode: 15 free / 20"));
env.draw({...overview,disk:{pct:5,volumes:[]}});
assert.ok(walk(root).some(n=>n.text==="Disk Space"));
assert.ok(!walk(root).some(n=>n.text==="Disk Space · App"));
// Missing filesystem telemetry must never fabricate a full disk or a 0% gauge.
env.draw({...overview,disk:{pct:null,used_bytes:null,limit_bytes:null,free_bytes:null,volumes:[]}});
const diskCard=walk(root).find(n=>n.text==="Disk Space").parent;
assert.ok(walk(diskCard).some(n=>n.tag==="svg"&&n.value===null));
assert.ok(walk(diskCard).some(n=>n.text==="Free space unavailable"));
env.draw({...overview,disk:{pct:null,used_bytes:0,limit_bytes:100}});
const recovered=walk(root).find(n=>n.text==="Disk Space").parent;
assert.ok(walk(recovered).some(n=>n.tag==="svg"&&n.value===0));
assert.ok(walk(recovered).some(n=>n.text==="100 free"));
// Cgroup charge can include inactive cache while the working-set gauge excludes it.
env.draw({...overview,memory:{source:"cgroup_v2",explicit_limit:true,pct:64.1,used_bytes:641,raw_used_bytes:884,limit_bytes:1000,free_bytes:359}});
const rawCard=walk(root).find(n=>n.text==="Container Memory").parent.parent;
assert.ok(walk(rawCard).some(n=>n.tag==="svg"&&n.value===64.1));
assert.ok(walk(rawCard).some(n=>n.text==="Working set (cache-adjusted) · of 1000"));
assert.ok(walk(rawCard).some(n=>n.text==="Raw cgroup charge: 884 (88.4%)"));
assert.ok(walk(rawCard).some(n=>n.text==="Raw limit margin: 116"));
// A missing cap, malformed raw bytes, or host fallback must not invent a margin.
for (const memory of [
 {source:"cgroup_v2",explicit_limit:false,pct:64.1,used_bytes:641,raw_used_bytes:884,limit_bytes:1000},
 {source:"cgroup_v2",explicit_limit:true,pct:64.1,used_bytes:641,raw_used_bytes:null,limit_bytes:1000},
 {source:"host",explicit_limit:true,pct:64.1,used_bytes:641,raw_used_bytes:884,limit_bytes:1000},
 {source:"cgroup_v2",explicit_limit:true,pct:64.1,used_bytes:641,raw_used_bytes:600,limit_bytes:1000},
]) {
 env.draw({...overview,memory});
 assert.ok(!walk(root).some(n=>n.text.startsWith("Raw limit margin:")));
}
// A missing RAM snapshot must not be plotted as a sudden 0% measurement.
env.draw({...overview,memory:{pct:97,used_bytes:97,limit_bytes:100,free_bytes:3}});
env.draw({...overview,memory:{pct:null,used_bytes:null,limit_bytes:null,free_bytes:null}});
const missingRam=walk(root).find(n=>n.text==="Container Memory").parent.parent;
assert.ok(walk(missingRam).some(n=>n.tag==="svg"&&n.value===null));
assert.ok(walk(missingRam).some(n=>n.text==="Memory usage unavailable"));
assert.equal(S.ramRing.length,0,"unknown samples must break the RAM trace");
env.draw({...overview,memory:{pct:96,used_bytes:96,limit_bytes:100,free_bytes:4}});
assert.deepEqual(S.ramRing,[96],"recover only with fresh measured samples");
assert.ok(walk(root).some(n=>n.values?.length===1&&n.values[0]===96));



env.draw({...overview,prefetch_ready:{count:2,bytes:500}});
assert.ok(walk(root).some(n=>n.text==="Cache ready: 2 · 500"));
env.draw({...overview,prefetch_ready:{count:0,bytes:0}});
assert.ok(!walk(root).some(n=>n.text.startsWith("Cache ready:")));

(async()=>{
env.btn=vm.runInContext("(()=>{"+app.slice(app.indexOf(" const btn ="),app.indexOf(" const makeTable ="))+";return btn;})()",env);
let finishAction, sent;
env.mutate=(path,body)=>{sent={path,body};return new Promise(resolve=>{finishAction=resolve;});};
const active = {id:"active-attempt",stage:"encode",progress_pct:10,elapsed_seconds:2,can_cancel:true,
 preset:"av1_railway720_vmaf_trial",codec:"libx265",
 av1_trial:{fallback:"source_not_qualified",reason:"frame_rate"},
 nsfw_scan:{status:"unavailable",mode:"thorough",reason:"incomplete",samples:0,planned:16}};
env.draw({...overview,active_job:active,active_preset:{name:"av1_railway720_vmaf_trial",summary:"libsvtav1"}});
const activeCard=root.firstElementChild;
assert.ok(walk(activeCard).some(n=>n.text==="Actual codec: libx265"));
assert.ok(walk(activeCard).some(n=>n.text==="Preset: av1_railway720_vmaf_trial"));
assert.ok(walk(activeCard).some(n=>n.text==="HEVC fallback · frame rate outside measured scope"));
assert.ok(walk(activeCard).some(n=>n.text==="NSFW scan unavailable · incomplete · 0/16 frames"));
env.draw({...overview,active_job:{...active,av1_trial:{fallback:"source_not_qualified",reason:"https://private.example/secret"}}});
assert.ok(walk(activeCard).some(n=>n.text==="HEVC fallback · source not qualified"));
assert.ok(!walk(activeCard).some(n=>String(n.text).includes("private.example")));
env.draw({...overview,active_job:{...active,codec:"libsvtav1"},active_preset:{name:"av1_railway720_vmaf_trial",summary:"libsvtav1"}});
assert.ok(!walk(activeCard).some(n=>n.text.startsWith("HEVC fallback")));
assert.ok(walk(root).some(n=>n.text==="Configured preset: av1_railway720_vmaf_trial"));
env.draw({...overview,active_job:{...active,codec:null}});
assert.equal(root.firstElementChild,activeCard);
assert.ok(walk(activeCard).some(n=>n.text==="Actual codec: Unknown"));
assert.ok(!walk(activeCard).some(n=>n.text==="Actual codec: libsvtav1"));
assert.ok(!walk(activeCard).some(n=>n.text.startsWith("HEVC fallback")));
env.draw({...overview,active_job:active});
// Final size prediction is optional; do not show impossible zero/negative
// estimates or round small positive files to a fabricated zero.
const oldFmtNum=env.fmtNum;
env.fmtNum=vm.runInContext("(()=>{"+app.slice(app.indexOf(" const fmtNum ="),app.indexOf(" const titleCase ="))+";return fmtNum;})()",env);
for(const estimate of [null,undefined,0,-12,NaN,Infinity,"",false,"not measured"]){
 env.draw({...overview,active_job:{...active,input_mb:500,est_output_mb:estimate}});
 assert.ok(walk(activeCard).some(n=>n.text==="500.0 MiB input · Output estimate unavailable"),String(estimate));
}
for(const [input,estimate,label] of [
 [500,0.02,"500.0 MiB input · <0.1 MiB estimated output"],
 [500,700,"500.0 MiB input · 700.0 MiB estimated output"],
 [null,2,"2.0 MiB estimated output"],
 [0.02,0,"<0.1 MiB input · Output estimate unavailable"],
 ["500","250","500.0 MiB input · 250.0 MiB estimated output"],
]){
 env.draw({...overview,active_job:{...active,input_mb:input,est_output_mb:estimate}});
 assert.ok(walk(activeCard).some(n=>n.text===label),label);
}
env.draw({...overview,active_job:{...active,input_mb:-1,est_output_mb:-2}});
assert.ok(!walk(activeCard).some(n=>n.text.includes("MiB input")||n.text.includes("estimated output")));
// Invalid percentage telemetry must stay indeterminate on both Overview cards.
const pipeline=vm.runInContext("(()=>{"+app.slice(app.indexOf(" function renderPipelineStage("),app.indexOf(" function queueViewport("))+";return renderPipelineStage;})()",env);
for(const invalid of ["", " ", false, true, [], [25], -5, 105, null, NaN, Infinity]){
 env.draw({...overview,active_job:{...active,progress_pct:invalid}});
 assert.ok(walk(activeCard).some(n=>n.tag==="progress"),String(invalid));
 assert.ok(walk(activeCard).some(n=>n.text==="Active"),String(invalid));
 const stage=pipeline("encode","02","Encode",{progress:invalid});
 assert.ok(walk(stage).some(n=>n.tag==="progress"),String(invalid));
 assert.ok(walk(stage).some(n=>n.text==="Active"),String(invalid));
}
for(const [value,label] of [[0,"0.0%"],[100,"100.0%"],["23.5","23.5%"]]){
 env.draw({...overview,active_job:{...active,progress_pct:value}});
 assert.ok(walk(activeCard).some(n=>n.text===label),label);
 assert.ok(!walk(activeCard).some(n=>n.tag==="progress"));
 const stage=pipeline("encode","02","Encode",{progress:value});
 assert.ok(walk(stage).some(n=>n.text===label),label);
}
env.fmtNum=oldFmtNum;
env.draw({...overview,active_job:active});
const action=walk(activeCard).find(n=>n.text==="pause encode");
const pending=action.events.click();
assert.equal(action.disabled,true);
assert.equal(sent.path,"/api/encode/pause");
assert.equal(sent.body.id,"active-attempt");
env.draw({...overview,active_job:{...active,progress_pct:20}});
assert.equal(root.firstElementChild,activeCard,"telemetry must retain the mounted active card");
assert.equal(walk(activeCard).find(n=>n.text==="pause encode"),action);
assert.equal(action.disabled,true,"telemetry must not unlock an in-flight action");
assert.ok(walk(activeCard).some(n=>n.text==="20%"));
finishAction({});await pending;
assert.equal(action.disabled,false);
// Removing an active encode is distinct from stopping and keeping it queued.
// The dialog must explain that partial encode work will be lost in either case.
const removeJob=walk(activeCard).find(n=>n.text==="Cancel job");
const requeueJob=walk(activeCard).find(n=>n.text==="Cancel & requeue");
let cancelDialog;
env.confirmDialog=async opts=>{cancelDialog=opts;return false;};
sent=undefined;
await removeJob.events.click();
assert.match(cancelDialog.body,/removed from the queue/);
assert.match(cancelDialog.body,/encode progress will be lost/i);
assert.match(cancelDialog.body,/Cancel & requeue/);
assert.equal(sent,undefined,"declining destructive confirmation must not cancel");
await requeueJob.events.click();
assert.match(cancelDialog.body,/end of the queue/);
assert.match(cancelDialog.body,/encode progress will be lost/i);
assert.equal(sent,undefined);
env.confirmDialog=async opts=>{cancelDialog=opts;return true;};
env.mutate=async(path,body)=>{sent={path,body};};
await requeueJob.events.click();
assert.equal(sent.path,"/api/encode/cancel");assert.equal(sent.body.id,"active-attempt");
assert.equal(sent.body.confirm,true);assert.equal(sent.body.requeue,true);
await removeJob.events.click();
assert.equal(sent.path,"/api/encode/cancel");assert.equal(sent.body.id,"active-attempt");
assert.equal(sent.body.confirm,true);assert.equal(sent.body.requeue,false);

env.draw({...overview,active_job:{...active,is_paused:true}});
assert.notEqual(root.firstElementChild,activeCard,"actual pause changes action semantics");
assert.equal(walk(root).find(n=>n.text==="Quarantine: 0"),quarantine);
assert.equal(health.detaches||0,0,"active job transitions must not detach navigation");
assert.ok(walk(root.firstElementChild).some(n=>n.text==="resume encode"));
env.draw({...overview,active_job:{...active,stage:"download",is_paused:false}});
env.confirmDialog=async opts=>{cancelDialog=opts;return false;};
await walk(root.firstElementChild).find(n=>n.text==="Cancel job").events.click();
assert.doesNotMatch(cancelDialog.body,/encode progress will be lost/i);
assert.match(cancelDialog.body,/Cancel & requeue/);
env.draw({...overview,active_job:{...active,is_paused:true}});
const previousAttempt=root.firstElementChild;
env.draw({...overview,active_job:{...active,id:"next-attempt",is_paused:true}});
assert.notEqual(root.firstElementChild,previousAttempt,"a new attempt requires new action ownership");
env.draw(overview);
assert.ok(!walk(root).some(n=>n.text==="resume encode"));
assert.equal(walk(root).find(n=>n.text==="Error Ring: 0"),errorRing);
assert.equal(health.detaches||0,0);

})().catch(error=>{console.error(error);process.exitCode=1;});
