"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
class Node {
 constructor(tag, cls = "", text = "") {
  Object.assign(this,{tag,cls,textContent:text,children:[],parentNode:null,scrollTop:0,scrollLeft:0,dataset:{},events:{}});
 }
 setAttribute() {}
 addEventListener(name, fn) { this.events[name]=fn; }
 add(node) { this.append(node); }
 append(...nodes) { for(const n of nodes){n.parentNode=this;this.children.push(n);} }
 replaceChildren(...nodes) { for(const n of this.children)n.parentNode=null;this.children=[];this.append(...nodes); }
 insertBefore(node,before){node.remove();node.parentNode=this;this.children.splice(before?this.children.indexOf(before):this.children.length,0,node);}
 remove(){if(this.parentNode){this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null;}}
 get firstElementChild(){return this.children[0] || null;}
 querySelector(selector){return walk(this).slice(1).find(n=>selector.startsWith(".")&&String(n.cls).split(" ").includes(selector.slice(1)))||null;}
 get scrollHeight(){return this.children.length*40;}
 getBoundingClientRect(){
  if(this.cls==="log-row"){
   const top = 140 + this.parentNode.children.indexOf(this)*40-this.parentNode.scrollTop;
   return {top,bottom:top+40};
  }
  return {top:140,bottom:340};
 }
}
const root=new Node("div"),actions=new Node("div");
const walk=n=>[n,...n.children.flatMap(walk)];
let logRowBuilds=0, tableRowBuilds=0, restoreBuilds=0, logHeadingBuilds=0, actionBuilds=0;
const el=(...args)=>{if(args[1]==="log-row")logRowBuilds++;if(args[0]==="tr")tableRowBuilds++;if(args[0]==="div"&&String(args[1]).split(" ").includes("section-head"))logHeadingBuilds++;return new Node(...args);};
const record=(seq,level="INFO")=>({seq,level,logger:"fixture",message:"line "+seq,ts:seq});
const S={liveLogs:[],opsSearch:"",opsLevel:"ALL",opsAutoScroll:false};
let finishDownload, finishCleanup, downloads=0, cleanups=0;
const downloadWait=new Promise(resolve=>{finishDownload=resolve;});
const cleanupWait=new Promise(resolve=>{finishCleanup=resolve;});
const env={S,$:id=>id==="view-root"?root:actions,el,kpiCard:el,
 restoreCard:()=>{
  restoreBuilds++;
  const card=el("section","ops-restore-card"), picker=el("input"), mode=el("select"), preview=el("button");
  picker.type="file"; picker.files=[]; mode.value="merge";
  card.append(picker,mode,preview); return card;
 },fmtDur:String,fmtTime:String,fmtNum:String,
 sessions:()=>{},downloadBackup:()=>{downloads++;return downloadWait;},
 confirmDialog:async()=>true,mutate:()=>{cleanups++;return cleanupWait;},toast:()=>{},
 Option:function(label,value){return Object.assign(el("option","",label),{value});}};
vm.createContext(env);
vm.runInContext(app.slice(app.indexOf(" const btn ="),app.indexOf(" const makeTable =")).replace("const btn =","const realBtn =")+"\nthis.realBtn=realBtn;",env);
env.btn=(label,fn,cls)=>{
 if (["Sessions","Download .json.gz Backup","Run Safe Cleanup"].includes(label)) actionBuilds++;
 return env.realBtn(label,fn,cls);
};
vm.runInContext(app.slice(app.indexOf(" const makeTable ="), app.indexOf(" const kpiCard =")), env);
vm.runInContext(app.slice(app.indexOf(" const DASHBOARD_PRIVACY_SETTINGS ="), app.indexOf(" // HTTP Client")), env);
vm.runInContext(app.slice(app.indexOf(" const OPS_LOG_SIGNATURES =")>=0?app.indexOf(" const OPS_LOG_SIGNATURES ="):app.indexOf(" function renderOps("),app.indexOf(" function renderSettings("))+"\nthis.draw=renderOps;",env);
env.draw({logs:Array.from({length:250},(_,i)=>record(i+1))});
const list=()=>root.querySelector(".log-list");
const initialList=list(), initialBuilds=logRowBuilds;
const retainedRestore=root.querySelector(".ops-restore-card");
assert.ok(retainedRestore);
const [picker,mode,preview]=retainedRestore.children;
const fixtureFile={name:"synthetic-backup.json"};
picker.files=[fixtureFile]; mode.value="replace"; preview.disabled=true;
const firstRestoreBuilds=restoreBuilds;
const staticHeading=walk(root).find(n=>String(n.cls).split(" ").includes("section-head") && walk(n).some(c=>c.textContent==="Live Bot Log Tail (250)"));
assert.ok(staticHeading);
const staticClear=staticHeading.children[1].children.slice();
const firstLogHeadingBuilds=logHeadingBuilds;
const nativeActions=actions.children.slice(), firstActionBuilds=actionBuilds;
const backupControl=nativeActions.find(n=>n.textContent==="Download .json.gz Backup");
const cleanupControl=nativeActions.find(n=>n.textContent==="Run Safe Cleanup");
assert.ok(backupControl && cleanupControl);
const pendingDownload=backupControl.events.click(), pendingCleanup=cleanupControl.events.click();
assert.equal(backupControl.disabled,true);assert.equal(cleanupControl.disabled,true);
assert.equal(downloads,1);

list().scrollTop=413;
for(let i=0;i<10;i++)env.draw({logs:S.liveLogs.map(r=>({...r}))});
console.log("Ten Ops polls: action buttons constructed="+(actionBuilds-firstActionBuilds));
assert.equal(actionBuilds-firstActionBuilds,0,"polling must not create fresh enabled backup/cleanup controls");
assert.ok(actions.children.every((n,i)=>n===nativeActions[i]),"keep mounted header actions during an in-flight request");
assert.equal(backupControl.disabled,true);
assert.equal(cleanupControl.disabled,true);
assert.equal(downloads,1);
console.log("250 unchanged records, ten polls: log rows constructed="+(logRowBuilds-initialBuilds));
assert.equal(logRowBuilds-initialBuilds,0,"identical projected log snapshots do not require row rebuilds");
assert.equal(list(),initialList);
const polledHeading=walk(root).find(n=>String(n.cls).split(" ").includes("section-head") && walk(n).some(c=>c.textContent==="Live Bot Log Tail (250)"));
console.log("Ten Ops polls: log headings constructed="+(logHeadingBuilds-firstLogHeadingBuilds));
assert.equal(logHeadingBuilds-firstLogHeadingBuilds,0);
assert.ok(polledHeading===staticHeading,"REST polls must keep the mounted log heading");
assert.equal(polledHeading.children[1].children.length,staticClear.length);
assert.ok(polledHeading.children[1].children.every((node,i)=>node===staticClear[i]),"native clear controls must retain identity during polling");

console.log("Ten Ops polls: backup forms constructed="+(restoreBuilds-firstRestoreBuilds));
assert.equal(restoreBuilds-firstRestoreBuilds,0,"polling must not recreate the backup form");
assert.equal(root.querySelector(".ops-restore-card"),retainedRestore);
assert.equal(picker.files[0],fixtureFile);
assert.equal(mode.value,"replace");
assert.equal(preview.disabled,true,"in-flight preview button remains busy on refresh");
assert.equal(list().scrollTop,413);
// Same sequence with corrected visible content must still redraw.
S.liveLogs[0]={...S.liveLogs[0],message:"corrected text"};
S.opsLogDraw();
assert.ok(walk(list().children[0]).some(n=>n.textContent==="corrected text"));
S.liveLogs[0]=record(1);
S.opsLogDraw();
list().scrollTop=413; // view record 11, 13 px inside the row
S.liveLogs=[...S.liveLogs.slice(2),record(251),record(252)];
S.opsLogDraw();
assert.equal(list().scrollTop,333,"auto-scroll off should preserve the visible message across ring eviction");
assert.ok(walk(root).some(n=>n.textContent==="Live Bot Log Tail (250)"));
S.liveLogs.push(record(253));
S.opsLogDraw();
assert.equal(list().scrollTop,333,"appending entries must not move a paused viewport");
const pausedHost=list().parentNode;
const filter=walk(root).find(n=>n.tag==="input" && n.type==="search");
const level=root.querySelector(".ops-level-select");
assert.ok(filter && level);
filter.value="line ";filter.events.input();
filter.selectionStart=2;filter.selectionEnd=4;
list().scrollTop=333;
// A full REST Ops refresh (not just an SSE redraw) should use the same
// scroll viewport. Drop two older records and append two newer ones.
const nextRing=[...S.liveLogs.slice(3),record(254),record(255)];
env.draw({logs:nextRing});
assert.equal(list().parentNode,pausedHost,"full polling must keep the mounted log host");
assert.equal(list().scrollTop,213,"full polling keeps the same visible message after three rows leave");
assert.equal(walk(root).find(n=>n.tag==="input" && n.type==="search"),filter,"full polling must keep the native search control");
assert.equal(root.querySelector(".ops-level-select"),level,"full polling must keep the native level selector");
assert.equal(filter.value,"line ");
assert.deepEqual([filter.selectionStart,filter.selectionEnd],[2,4]);
filter.value='"line 2"';filter.events.input();
assert.ok(list().children.every(n=>walk(n).find(c=>c.cls==="log-msg").textContent.includes("line 2")),"retained control must target the newest log snapshot");
filter.value="";filter.events.input();
S.liveLogs=[record(1,"ERROR"),record(2,"CRITICAL"),record(3,"WARNING")];
S.opsLevel="ERROR"; S.opsLogDraw();
assert.deepEqual(list().children.map(n=>walk(n).find(c=>c.cls==="log-msg").textContent),["line 1","line 2"]);
S.opsLevel="ALL"; S.opsAutoScroll=true; S.opsLogDraw();
assert.equal(list().scrollTop,list().scrollHeight,"auto-scroll still follows the newest message");
S.liveLogs=[]; S.opsLogDraw();
assert.equal(list(),null);
assert.ok(walk(root).some(n=>n.textContent==="Live Bot Log Tail (0)"));

S.liveLogs=[record(1,"INFO"),record(2,"WARNING"),record(3,"WARN"),record(4,"ERROR"),record(5,"CRITICAL"),record(6,"DEBUG")];
S.opsLevel="ALL";S.opsLogDraw();
const chips=walk(root).filter(n=>n.dataset.level);
const chip=level=>chips.find(n=>n.dataset.level===level);
assert.ok(chip("ALL"),"quick severity counts should be mounted");
assert.equal(chip("ALL").children[1].textContent,"6");
assert.equal(chip("ISSUES").children[1].textContent,"4");
assert.equal(chip("WARN").children[1].textContent,"2");
assert.equal(chip("ERROR").children[1].textContent,"2");
assert.equal(chip("INFO").children[1].textContent,"1");
assert.ok(walk(root).some(n=>n.textContent==="fixture · 4 issues"));
chip("ISSUES").events.click();
assert.equal(S.opsLevel,"ISSUES");assert.equal(level.value,"ISSUES");
assert.equal(list().children.length,4);
chip("WARN").events.click();assert.equal(list().children.length,2);
chip("ERROR").events.click();assert.equal(list().children.length,2);
env.draw({logs:S.liveLogs.map(r=>({...r}))});
assert.equal(walk(root).find(n=>n.dataset.level==="ERROR"),chip("ERROR"),"quick filter retains its native node while polling");

// Search by several terms (logger, error text and level) without requiring
// them to be adjacent in the formatted message. Counts distinguish the
// retained log tail from the number of currently visible rows.
S.liveLogs=[
 {seq:10,level:"ERROR",logger:"worker.fixture",message:"Task failed: timeout",ts:10},
 {seq:11,level:"WARNING",logger:"worker.fixture",message:"Task timeout",ts:11},
 {seq:12,level:"ERROR",logger:"other",message:"Task cancelled",ts:12},
];
S.opsLevel="ALL"; S.opsAutoScroll=false;
filter.value="timeout error worker";filter.events.input();
assert.ok(list(),"multi-term search must find a non-adjacent logger/level/message match");
assert.deepEqual(list().children.map(n=>n.dataset.logSeq),["10"]);
assert.equal(root.querySelector(".ops-log-match-count").textContent,"Showing 1 of 3 entries");
filter.value='"task failed" error';filter.events.input();
assert.deepEqual(list().children.map(n=>n.dataset.logSeq),["10"]);
filter.value='"timeout error"';filter.events.input();
assert.equal(list(),null,"quoted terms retain exact phrase matching");
filter.value="missing term";filter.events.input();
assert.equal(list(),null);
assert.equal(root.querySelector(".ops-log-match-count").textContent,"Showing 0 of 3 entries");
filter.value="";filter.events.input();
chip("ERROR").events.click();
assert.equal(root.querySelector(".ops-log-match-count").textContent,"Showing 2 of 3 entries");
S.liveLogs.push({seq:13,level:"ERROR",logger:"worker.fixture",message:"Task failed again",ts:13});
S.opsLogDraw();
assert.equal(root.querySelector(".ops-log-match-count").textContent,"Showing 3 of 4 entries");

// A blank search should not stringify every message for a search that
// accepts every severity-matching row. The visible projection still reads
// each matching log message exactly once.
let messageReads=0;
S.liveLogs=Array.from({length:250},(_,i)=>({
 seq:i+1000,level:i%5===0?"WARNING":"INFO",logger:"neutral.fixture",ts:i,
 get message(){messageReads++;return "Synthetic log "+i;},
}));
S.opsSearch="";S.opsLevel="ALL";S.opsLogDraw();
assert.equal(list().children.length,250);
assert.equal(messageReads,250,"blank search must skip building searchable text");
messageReads=0;S.opsSearch="   ";S.opsLevel="WARN";S.opsLogDraw();
assert.equal(list().children.length,50);
assert.equal(messageReads,50,"severity-only filter must skip searchable text");
S.opsSearch="";S.opsLevel="ALL";

// The server already supplies a separate warning/error ring (newest first),
// so an older issue that fell out of the INFO-heavy live tail remains visible.
const ringErrors=[
 {level:"ERROR",logger:"encoder",message:"Synthetic historical failure",ts:7},
 {level:"WARNING",logger:"worker",message:"Synthetic earlier warning",ts:6},
];
env.draw({logs:[record(50,"INFO")],errors:ringErrors,error_count:4});
const ring=()=>root.querySelector(".ops-error-ring");
assert.ok(ring(),"existing error-ring payload needs a readable dashboard panel");
assert.match(ring().querySelector(".ops-error-summary").textContent,/2 of 4/);
assert.equal(ring().querySelector(".ops-error-list").children.length,2);
assert.ok(walk(ring()).some(n=>n.textContent==="Synthetic historical failure"));
const panel=ring(),oldRows=ring().querySelector(".ops-error-list").children.slice();
panel.open=true;
env.draw({logs:[record(51,"INFO")],errors:ringErrors.map(r=>({...r})),error_count:4});
assert.equal(ring(),panel,"snapshot refresh keeps the native disclosure open");
assert.equal(ring().open,true);
assert.deepEqual(ring().querySelector(".ops-error-list").children,oldRows,"unchanged ring does not recreate rows");
env.draw({logs:[],errors:[],error_count:0});
assert.match(ring().querySelector(".ops-error-summary").textContent,/0 of 0/);
assert.ok(walk(ring()).some(n=>n.textContent==="No warnings or errors in this snapshot."));
env.draw({logs:[],errors:Array.from({length:60},(_,i)=>({level:"WARNING",logger:"worker",message:"Synthetic issue "+i,ts:i})),error_count:60});
assert.match(ring().querySelector(".ops-error-summary").textContent,/50 of 60/);
assert.equal(ring().querySelector(".ops-error-list").children.length,50);
env.draw({logs:[],error_count:4});
assert.match(ring().querySelector(".ops-error-summary").textContent,/unavailable/);
assert.ok(walk(ring()).some(n=>n.textContent==="Error ring details unavailable in this snapshot."));

// The read-only health table must retain its viewport on ordinary polling.
const health={event_count:80,max_events:200,hosts:Array.from({length:40},(_,i)=>({host:`fixture-${i}`,success_count:2,attempts:2,success_rate_pct:100,avg_speed_mbs:1,max_speed_mbs:2,last_mode:"fixture",last_seen_ts:1}))};
const healthCard=()=>root.querySelector(".ops-host-health");
const table=()=>healthCard().querySelector(".table-wrap");
env.draw({logs:[],host_health:health});
const firstHealth=healthCard(),firstTable=table();
firstTable.scrollLeft=138;
const initialTableBuilds=tableRowBuilds;
for(let i=0;i<20;i++)env.draw({logs:[],host_health:JSON.parse(JSON.stringify(health))});
console.log("40 unchanged telemetry rows, twenty polls: table rows constructed="+(tableRowBuilds-initialTableBuilds));
assert.equal(tableRowBuilds-initialTableBuilds,0);
assert.equal(healthCard(),firstHealth,"unchanged telemetry must retain the mounted card");
assert.equal(table(),firstTable,"unchanged telemetry must retain the mounted table");
assert.equal(table().scrollLeft,138);
health.hosts[0].avg_speed_mbs=3;
env.draw({logs:[],host_health:health});
assert.equal(healthCard(),firstHealth);
assert.equal(table().scrollLeft,138,"updated telemetry keeps horizontal viewport");
assert.ok(walk(table()).some(n=>n.textContent==="3.00 MB/s"));
env.draw({logs:[],host_health:{event_count:0,hosts:[]}});
assert.equal(table(),null);
assert.ok(walk(healthCard()).some(n=>n.textContent==="No download telemetry recorded yet."));

// A genuine navigation removes the form and returns to a fresh one.
root.replaceChildren();
actions.replaceChildren();
env.draw({logs:[]});
assert.notEqual(root.querySelector(".ops-restore-card"),retainedRestore);
const reopenedHeading=walk(root).find(n=>String(n.cls).split(" ").includes("section-head") && walk(n).some(c=>c.textContent==="Live Bot Log Tail (0)"));
assert.ok(reopenedHeading);
assert.ok(reopenedHeading!==staticHeading,"navigation creates fresh heading and actions");
assert.ok(actions.children.every((n,i)=>n!==nativeActions[i]),"returning to Ops after navigation creates fresh header actions");

assert.equal(root.querySelector(".ops-restore-card").children[0].files.length,0);

// Exercise the actual restore form with mocked requests and confirmations.
// A successful restore clears the completed selection, but neither a
// declined preview nor a newer selection made in-flight should be cleared.
(async()=>{
 finishDownload();finishCleanup({files_removed:0,reclaimed_mb:0});
 await Promise.all([pendingDownload,pendingCleanup]);
 assert.equal(downloads,1);assert.equal(cleanups,1);
 assert.equal(backupControl.disabled,false);assert.equal(cleanupControl.disabled,false);
 const calls=[];
 const fixture={name:"fixture.json"}, later={name:"newer.json"};
 let selectedFile=fixture, confirmed=false, selectionChanged=false;
 const restoreEnv={
  el:(tag,cls,text)=>{
   const n=new Node(tag,cls,text);
   if(tag==="input"){
    Object.defineProperties(n,{
     files:{get:()=>selectedFile?[selectedFile]:[]},
     value:{set:v=>{if(v==="")selectedFile=null;}}
    });
   }
   if(tag==="select")n.value="merge";
   return n;
  },
  field:(name,node)=>{const n=new Node("label","",name);n.append(node);return n;},
  btn:(label,fn)=>Object.assign(new Node("button","",label),{fn}),
  Option:function(){return new Node("option");},
  FormData:class{ constructor(){this.fields=new Map();} set(k,v){this.fields.set(k,v);} },
  req:async(path,form)=>{
   calls.push([path,form.fields.get("dry_run"),form.fields.get("file"),form.fields.get("mode")]);
   if(form.fields.get("dry_run")==="true")return {preview:{queue:{added:1,replaced:0,skipped:0,removed:0}},empty_replace:false};
   if(selectionChanged)selectedFile=later;
   return {summary:{queue_total:1}};
  },
  titleCase:String,confirmDialog:async()=>confirmed,toast:()=>{},refresh:async()=>{}
 };
 vm.createContext(restoreEnv);
 vm.runInContext(app.slice(app.indexOf(" function restoreCard("),app.indexOf(" let latestSettingsData;"))+"\nthis.drawRestore=restoreCard;",restoreEnv);
 const card=restoreEnv.drawRestore(), mode=walk(card).find(n=>n.tag==="select");
 const preview=walk(card).find(n=>n.tag==="button");
 assert.ok(card.cls.includes("ops-restore-card"));
 mode.value="replace";
 await preview.fn();
 assert.equal(calls.length,1); assert.equal(selectedFile,fixture);assert.equal(mode.value,"replace");
 confirmed=true;
 await preview.fn();
 assert.deepEqual(calls.at(-1),["/api/backup/restore","false",fixture,"replace"]);
 assert.equal(selectedFile,null);assert.equal(mode.value,"merge");
 selectedFile=fixture;mode.value="replace";selectionChanged=true;
 await preview.fn();
 assert.equal(selectedFile,later);assert.equal(mode.value,"replace");
})().catch(e=>{console.error(e);process.exitCode=1;});
