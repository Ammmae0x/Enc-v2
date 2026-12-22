"use strict";
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const app=fs.readFileSync(process.argv[2],"utf8");
const walk=n=>[n,...n.children.flatMap(walk)];
class Node {
 constructor(tag,cls="",text=""){Object.assign(this,{tag,cls,text,children:[],attributes:{},events:{},value:""});}
 setAttribute(k,v){this.attributes[k]=v;}
 addEventListener(k,fn){this.events[k]=fn;}
 append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this.children=[...nodes];}
 add(node){this.append(node);}
 querySelector(selector){return walk(this).slice(1).find(n=>selector==="."+n.cls)||null;}
}
const root=new Node("div"),actions=new Node("div");
const el=(...args)=>new Node(...args);
let pollSchedules=0;
const S={pollMs:5000,ramRing:[]};
const env={S,$:id=>id==="view-actions"?actions:root,el,btn:(label,click)=>Object.assign(el("button","",label),{click}),
 updateChrome:()=>{},fmtBytes:String,fmtDur:String,svgGauge:()=>el("svg"),svgSpark:()=>el("svg"),
 svgDailyChart:()=>el("svg"),renderPipelineStage:()=>el("div"),renderTodayOutput:()=>el("div"),
 compareFrames:()=>{},refresh:()=>{},schedulePoll:()=>pollSchedules++,
 localStorage:{setItem:()=>{}},Option:function(label,value){return Object.assign(el("option","",label),{value});}};
vm.createContext(env);
vm.runInContext(app.slice(app.indexOf(" function renderOverview("),app.indexOf(" function renderTodayOutput("))+"\nthis.draw=renderOverview;",env);
const overview={memory:{pct:22},disk:{pct:5},queue_length:1,uptime_seconds:10};
env.draw(overview);
const before=walk(actions).find(n=>n.tag==="select");
const pause=walk(actions).find(n=>n.text==="Pause");
pause.disabled=true; // request currently in flight
env.draw({...overview,queue_length:2});
assert.equal(walk(actions).find(n=>n.tag==="select"),before,"live updates must not close the native interval picker");
assert.equal(walk(actions).find(n=>n.text==="Pause"),pause);
assert.equal(pause.disabled,true);
before.value="15000";before.events.change();
assert.equal(S.pollMs,15000);
assert.equal(pollSchedules,1);
actions.replaceChildren(); // navigate away and return
env.draw(overview);
assert.notEqual(walk(actions).find(n=>n.tag==="select"),before);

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

env.draw({...overview,prefetch_ready:{count:2,bytes:500}});
assert.ok(walk(root).some(n=>n.text==="Cache ready: 2 · 500"));
env.draw({...overview,prefetch_ready:{count:0,bytes:0}});
assert.ok(!walk(root).some(n=>n.text.startsWith("Cache ready:")));
