"use strict";
const assert=require("node:assert/strict"),vm=require("node:vm");
const src=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
class Node {
 constructor(tag,cls="",text=""){Object.assign(this,{tag,cls,textContent:text,children:[],attrs:{},events:{},value:""});}
 setAttribute(k,v){this.attrs[k]=String(v);}
 addEventListener(k,v){this.events[k]=v;}
 append(...ns){this.children.push(...ns);}
 replaceChildren(...ns){this.children=[...ns];}
 add(n){this.append(n);}
}
const root=new Node("div"),actions=new Node("div");
const walk=n=>[n,...n.children.flatMap(walk)];
const el=(...args)=>new Node(...args);
const S={view:"settings",setCat:"previews",setSearch:"",pending:{}};
const env=vm.createContext({S,$:id=>id==="view-root"?root:actions,el,btn:(label,click)=>Object.assign(el("button","",label),{click}),
 GROUPS:[{id:"previews",label:"Media Previews",keys:["screenshot_source","contact_sheet_source","auto_sheet"]},
  {id:"video",label:"Video & Encoding",keys:["auto_crop"]}],
 PREVIEW_SOURCE_SETTINGS:{screenshot_source:"Screenshots Source",contact_sheet_source:"Contact Sheet Source"},
 PREVIEW_SOURCE_OPTIONS:{original:"Original video",encoded:"Encoded output"},DASHBOARD_PRIVACY:{},DASHBOARD_PRIVACY_SETTINGS:{},
 titleCase:s=>String(s).replaceAll("_"," ").replace(/\b\w/g,c=>c.toUpperCase()),Option:function(label,value){return Object.assign(el("option","",label),{value});}});
const start=src.indexOf(" let latestSettingsData;"),end=src.indexOf(" // Polling & Lifecycle",start);
vm.runInContext(src.slice(start,end)+"\nthis.draw=renderSettings;",env);
env.draw({values:{screenshot_source:"original",contact_sheet_source:"original",auto_sheet:false,auto_crop:false},
 stt_readiness:{status:"prerequisites_present",automatic_available:false,model_loaded:false},
 choices:{screenshot_source:["original","encoded"],contact_sheet_source:["original","encoded"]}});
const search=()=>walk(root).find(n=>n.tag==="input"&&n.type==="search");
const labels=()=>walk(root).filter(n=>n.tag==="label").map(n=>n.textContent);
const filter=q=>{const input=search();input.value=q;input.events.input();assert.equal(search(),input);return labels()};
assert.deepEqual(filter("Screenshots Source"),["Screenshots Source"]);
assert.deepEqual(filter("screenshot_source"),["Screenshots Source"]);
assert.deepEqual(filter("Media Previews"),["Screenshots Source","Contact Sheet Source","Auto Sheet"]);
assert.deepEqual(filter("Video & Encoding"),["Auto Crop"]);
assert.deepEqual(S.pending,{});

assert.deepEqual(filter("speech to text"),[]);
assert.ok(walk(root).some(n=>n.textContent==="Automatic STT unavailable"));
assert.ok(walk(root).some(n=>n.textContent.includes("inference not verified")));
assert.ok(!walk(root).some(n=>n.textContent==="No settings match your filter."));
filter("Screenshots Source");
assert.ok(!walk(root).some(n=>n.textContent==="Automatic STT unavailable"));
