"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
class Node {
 constructor(tag, cls = "", text = "") {Object.assign(this,{tag,cls,text,children:[],events:{},value:"",disabled:false});}
 setAttribute(){}
 addEventListener(name,fn){this.events[name]=fn;}
 append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this.children=[...nodes];}
 add(n){this.append(n);}
 querySelectorAll(selector){const tags=selector.split(/,\s*/);return walk(this).slice(1).filter(n=>tags.includes(n.tag));}
}
const walk=n=>[n,...n.children.flatMap(walk)];
const el=(...args)=>new Node(...args);
const root=new Node("div"),actions=new Node("div");
const S={view:"settings",setCat:"general",setSearch:"",pending:{another:true}};
const data={values:{nsfw_visual_mode:"off",another:false},choices:{nsfw_visual_mode:["off","balanced","thorough"]},profiles:[]};
let resolve,requests=[],nextTimer=0;
const timers=new Map();
const env={S,AbortController,
 setTimeout:(fn,ms)=>{const id=++nextTimer;timers.set(id,{fn,ms});return id;},
 clearTimeout:id=>timers.delete(id),
 $:id=>id==="view-root"?root:actions,el,btn:(label,click)=>Object.assign(el("button","",label),{click}),
 GROUPS:[{id:"general",label:"General",keys:["nsfw_visual_mode","another"]}],PREVIEW_SOURCE_SETTINGS:{},PREVIEW_SOURCE_OPTIONS:{},
 titleCase:s=>String(s).replace(/^./,c=>c.toUpperCase()),
 Option:function(label,value){return Object.assign(el("option","",label),{value});},
 req:(...args)=>{requests.push(args);return new Promise(res=>{resolve=res;});},
 toast:()=>{},refresh:async()=>{},confirmDialog:async()=>true};
vm.createContext(env);
vm.runInContext(app.slice(app.indexOf(" const DASHBOARD_PRIVACY_SETTINGS ="), app.indexOf(" // HTTP Client")), env);
vm.runInContext(app.slice(app.indexOf(" let latestSettingsData;"),app.indexOf(" // Polling & Lifecycle"))+"\nthis.draw=renderSettings;",env);
const find=label=>walk(root).find(n=>n.text===label);
const settle=()=>new Promise(r=>setImmediate(r));
(async()=>{
 env.draw(data);
 const test=find("Test Thorough").click();
 await settle();
 assert.deepEqual(JSON.parse(JSON.stringify(requests.map(r=>r.slice(0,2)))),[["/api/settings/nsfw-test",{mode:"thorough"}]]);
 assert.ok(requests[0][2],"probe should use an abort signal");
 assert.equal(timers.size,1);
 assert.equal(S.pending.another,true);
 assert.equal(find("Test Balanced").disabled,true);
 env.draw(data);
 assert.equal(find("Test Thorough").disabled,true);
 resolve({ok:true,status:"ready",mode:"thorough",cap_mib:384}); await test;
 assert.ok(walk(root).some(n=>String(n.text).includes("synthetic inference succeeded")));
 assert.equal(S.pending.another,true);
 assert.equal(data.values.nsfw_visual_mode,"off");
 assert.equal(find("Test Balanced").disabled,false);
 env.draw(data);
 assert.ok(walk(root).some(n=>String(n.text).includes("synthetic inference succeeded")));
 assert.equal(timers.size,0);
 const stalled=find("Test Balanced").click();
 await settle();
 const staleResolve=resolve;
 assert.equal(find("Test Thorough").disabled,true);
 const watchdog=[...timers.values()][0];
 assert.ok(watchdog.ms>=25000&&watchdog.ms<=45000,"client deadline must allow bounded server diagnostic");
 watchdog.fn();
 await stalled;
 assert.equal(requests[1][2].aborted,true);
 assert.equal(timers.size,0);
 assert.ok(walk(root).some(n=>String(n.text).includes("exceeded")));
 assert.equal(find("Test Balanced").disabled,false);
 assert.equal(S.pending.another,true);
 const retry=find("Test Thorough").click();
 await settle();
 staleResolve({ok:true,status:"ready",mode:"balanced",cap_mib:384});
 await settle();
 assert.equal(find("Test Thorough").disabled,true,"late response cannot clear newer in-flight test");
 resolve({ok:true,status:"ready",mode:"thorough",cap_mib:384});
 await retry;
 assert.ok(walk(root).some(n=>String(n.text).includes("Thorough: Runtime ready")));
 assert.equal(S.pending.another,true);
 assert.equal(timers.size,0);
})().catch(e=>{console.error(e);process.exitCode=1;});
