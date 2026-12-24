"use strict";
const assert=require("node:assert/strict"), vm=require("node:vm");
const src=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const start=src.indexOf(" function analyticsCard("), end=src.indexOf(" function renderQuarantine(",start);
assert.ok(start>=0 && end>start);
const el=(tag,cls="",textContent="")=>({tag,cls,textContent,children:[],dataset:{},append(...nodes){this.children.push(...nodes)}});
const env=vm.createContext({el,titleCase:s=>s,svgSpark:()=>el("svg"),fmtNum:(n,suffix="",dig=2)=>n==null?"—":Number(n).toFixed(dig)+suffix,
 makeTable:(headers,rows)=>({headers,rows,dataset:{}})});
vm.runInContext(src.slice(start,end)+"\nthis.render=analyticsCard;",env);
const base={jobs:2,completed:2,savings_samples:0,measured_size_jobs:0,avg_saved_pct:null,saved_gb:null,avg_ssim:null,success_rate:100,quarantine_rate:0,efficiency:40};
const card=env.render({categories:{},trends:{},codecs:[],presets:[
 {...base,name:"remux only",avg_speed:0,speed_samples:0},
 {...base,name:"one measured",avg_speed:2,speed_samples:1},
 {...base,name:"known slow",avg_speed:0,speed_samples:1},
 {...base,name:"legacy",avg_speed:1.5},
]});
const table=card.children.find(c=>c.dataset?.analyticsTable==="Preset");
assert.equal(table.rows[0].children[4].textContent,"— (0/2)");
assert.equal(table.rows[1].children[4].textContent,"2.00× (1/2)");
assert.equal(table.rows[2].children[4].textContent,"0.00× (1/2)");
assert.equal(table.rows[3].children[4].textContent,"1.50×");
