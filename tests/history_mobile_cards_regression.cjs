"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = fs.readFileSync(process.argv[2], "utf8");
const css = fs.readFileSync(process.argv[3], "utf8");

class Element {
 constructor(tag, cls = "", text = "") {
  Object.assign(this, {tag, className:cls, text, children:[], attributes:{}, events:{}, value:""});
  this.classList = {add: c => this.className += ` ${c}`};
 }
 get childElementCount() { return this.children.length; }
 setAttribute(k,v) { this.attributes[k] = v; }
 addEventListener(k,f) { this.events[k] = f; }
 append(...nodes) { this.children.push(...nodes); }
 prepend(...nodes) { this.children.unshift(...nodes); }
 replaceChildren(...nodes) { this.children = nodes; }
 add(option) { this.append(option); }
}
const el = (...args) => new Element(...args);
const all = node => [node,...node.children.flatMap(all)];
const withClass = (node, cls) => all(node).filter(e => e.className.split(" ").includes(cls));
const containers = new Map();
const $ = id => {
 if (!containers.has(id)) containers.set(id, el("div"));
 return containers.get(id);
};
let watched, exported, refreshes = 0;
const makeTable = (headers,rows) => {
 const table = el("div","panel table-wrap");
 table.append(el("thead","",headers.join(" | ")),...rows);
 return table;
};
const state = {hist:{page:1,q:"clip",sort:"newest",preset:"",codec:"",category:"nsfw"}};
const env = vm.createContext({
 $,el,makeTable,S:state,fmtBytes:v=>`bytes:${v ?? "—"}`,fmtNum:v=>`num:${v ?? "—"}`,
 fmtDur:v=>`dur:${v ?? "—"}`,fmtTime:v=>`time:${v ?? "—"}`,
 kpiCard:()=>el("div"),svgDailyChart:()=>el("svg"),analyticsCard:()=>el("div"),
 secondaryPanelPlaceholder:()=>el("div"),Option: function(label,value){return Object.assign(el("option","",label),{value});},
 btn:(label,fn,cls)=>Object.assign(el("button",cls,label),{click:fn}),
 historyThumb:row=>Object.assign(el("button","history-thumb-button",row.history_id),{click:()=>{watched=row;}}),
 watch:row=>{watched=row;},downloadLink:id=>Object.assign(el("a","btn xs","Download"),{href:`/api/media/stream/${id}?download=1`}),
 historyQueryParams:()=>new URLSearchParams({q:state.hist.q,category:state.hist.category}),
 exportHistoryCsv:(count,query)=>{exported={count,query};},refresh:()=>{refreshes++;},URLSearchParams,
});
vm.runInContext(app.slice(app.indexOf(" function renderHistory("),app.indexOf(" function renderQuarantine(")),env);
const media={name:"Synthetic long filename "+"x".repeat(100),history_id:"first",category:"nsfw",preset:"high",codec:"libx265",input_bytes:20,output_bytes:5,saved_pct:75,ssim:.98,encode_seconds:80,timestamp:123};
const legacy={name:"Legacy record",preset:"default"};
env.renderHistory({page:1,total:51,items:[media,legacy]});
const host = withClass($("view-root"),"history-table")[0];
assert.ok(host,"History has its own responsive table scope (not the Analytics leaderboard)");
const [first,second] = all(host).filter(n=>n.tag==="tr");
assert.equal(first.children.length,7,"Desktop retains all seven original columns");
assert.equal(second.children.length,7,"Legacy records retain metrics");
const labels = ["Preset / Codec","Size","Saved","SSIM","Encode Time","Completed"];
for (const row of [first,second]) {
 assert.deepEqual(withClass(row,"history-cell-label").map(n=>n.text),labels);
 assert.ok(withClass(row,"history-cell-label").every(n=>n.attributes["aria-hidden"]==="true"),"Duplicate mobile labels do not override table header semantics");
}
assert.ok(withClass(first,"history-job")[0].className.includes("has-media"));
assert.ok(!withClass(second,"history-job")[0].className.includes("has-media"),"No empty thumbnail column for legacy entries");
assert.equal(withClass(first,"history-name")[0].text,media.name);
assert.equal(withClass(first,"history-thumb-button").length,1);
assert.equal(withClass(second,"history-thumb-button").length,0);
assert.ok(all(first).some(n=>n.text==="🔞 NSFW"));
assert.ok(all(first).some(n=>n.text==="bytes:20 → bytes:5"));
const watch = all(first).find(n=>n.text==="Watch"); watch.click(); assert.equal(watched,media);
withClass(first,"history-thumb-button")[0].click(); assert.equal(watched,media);
assert.equal(all(first).find(n=>n.tag==="a").href,"/api/media/stream/first?download=1");
assert.equal(all(second).filter(n=>n.tag==="a").length,0);
$("view-actions").children[0].click(); assert.equal(exported.count,51); assert.equal(exported.query,"q=clip&category=nsfw");
const next=all($("view-root")).find(n=>n.text==="Next"); next.click(); assert.equal(state.hist.page,2); assert.equal(refreshes,1);
// Scope rules must leave the normal desktop table unchanged and activate
// the two-column cards only on the same narrow breakpoint as Queue.
assert.match(css,/\.history-cell-label\{display:none\}/);
assert.match(css,/@media\(max-width:680px\)\{\s*\.history-table\{overflow:visible/);
assert.match(css,/\.history-table tr\{display:grid;grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
assert.match(css,/\.history-table td\{min-width:0;[^}]*overflow-wrap:anywhere/);
assert.match(css,/\.history-table \.history-job\{grid-column:1\/-1/);
assert.match(css,/\.history-table \.history-job\.has-media\{grid-template-columns:auto minmax\(0,1fr\)/);
assert.match(css,/\.history-table \.history-actions \.btn\.xs\{min-height:44px;min-width:44px/);
assert.match(css,/\.history-table \.history-cell-label\{display:block/);
