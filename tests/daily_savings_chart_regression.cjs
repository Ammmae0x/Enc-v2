"use strict";
const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const src=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const el=(tag,cls="",textContent="")=>({tag,cls,textContent,attrs:{},children:[],append(...xs){this.children.push(...xs);}});
const svg=(tag,attrs={})=>Object.assign(el(tag),{attrs});
const env={el,svg};
vm.createContext(env);
vm.runInContext(src.slice(src.indexOf(" const svgDailyChart ="),src.indexOf(" // Toasts & Confirmation Modal"))+"\nthis.draw=svgDailyChart;",env);
const signed=env.draw([
 {date:"2026-01-01",saved_gb:4,jobs:2},
 {date:"2026-01-02",saved_gb:-2,jobs:1},
 {date:"2026-01-03",saved_gb:0,jobs:0},
]).children[0];
const zero=signed.children.find(c=>c.attrs.class==="chart-zero");
assert.ok(zero,"daily savings chart must have a signed zero baseline");
const bars=signed.children.filter(c=>c.tag==="rect");
const [positive,negative,neutral]=bars;
assert.equal(negative.attrs.class,"chart-bar negative","growth must not be presented as zero savings");
assert.ok(Math.abs(Number(positive.attrs.y)+Number(positive.attrs.height)-Number(zero.attrs.y1))<0.2);
assert.ok(Math.abs(Number(negative.attrs.y)-Number(zero.attrs.y1))<0.2);
assert.match(negative.children[0].textContent,/-2\.00 GB/);
assert.match(negative.children[0].textContent,/grew/);
assert.equal(neutral.attrs.class,"chart-bar empty");
assert.ok(signed.children.some(c=>c.textContent==="-2.0"));
const allGrowth=env.draw([{date:"2026-01-01",saved_gb:-5,jobs:1}]).children[0];
assert.ok(allGrowth.children.some(c=>c.attrs.class==="chart-bar negative"));
const invalid=JSON.stringify(env.draw([{saved_gb:NaN},{saved_gb:Infinity},{saved_gb:null}]));
assert.ok(!invalid.includes("NaN")&&!invalid.includes("Infinity"));
