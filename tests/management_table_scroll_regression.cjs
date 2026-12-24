"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
class Node {
 constructor(tag, cls="", text="") {
  Object.assign(this,{tag,cls,text,children:[],parentNode:null,value:"",events:{},scrollLeft:0,disabled:false});
 }
 get textContent() { return this.text; }
 set textContent(value) { this.text = value; }
 setAttribute() {}
 addEventListener(event, fn) { this.events[event]=fn; }
 add(value) { this.append(value); }
 append(...items) { for(const n of items) { n.parentNode=this; this.children.push(n); } }
 insertBefore(node, sibling) {
  if (node.parentNode) node.remove();
  node.parentNode=this;
  this.children.splice(this.children.indexOf(sibling),0,node);
 }
 prepend(...items) { for(const n of items)n.parentNode=this;this.children.unshift(...items); }
 remove() { this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null; }
 replaceChildren(...items) { for(const n of this.children)n.parentNode=null; this.children=[];this.append(...items); }
 querySelector(selector) {
  const cls=selector.split(".").at(-1);
  return this.children.find(n=>n.cls.split(" ").includes(cls)) || null;
 }
 get childElementCount() {return this.children.length;}
}
const root=new Node("div"), actions=new Node("div");
const ctx=vm.createContext({
 S:{rssAddOpen:false,view:"rss"}, $:id=>id==="view-root"?root:actions,
 el:(...args)=>new Node(...args), btn:(label,click)=>Object.assign(new Node("button","",label),{click}),
 refresh:async()=>{},fmtTime:x=>String(x),makeTable:(_headers,rows)=>Object.assign(new Node("div","panel table-wrap"),{children:rows}),
});
const slice=(start,end,tail)=>vm.runInContext(app.slice(app.indexOf(start),app.indexOf(end,app.indexOf(start)))+tail,ctx);
slice(" const AUTORULE_EDITORS ="," let latestRssSnapshot;","\nthis.rules=renderAutorules;");
slice(" let latestRssSnapshot;"," async function exportHistoryCsv(","\nthis.rss=renderRss;");
slice(" function renderQuarantine("," async function downloadBackup(","\nthis.quarantine=renderQuarantine;");
const samples={
 rss:{running:false,rss_chat_configured:true,presets:[],items:[{title:"Feed",link:"https://example.com/rss",paused:false}]},
 rules:{total:1,revision:"a",items:[{index:1,summary:"height>=1080 -> preset=720",needs_probe:true}]},
 quarantine:{revision:"a",items:[{id:"a",name:"video.mkv",count:4,error_group:"Other"}]},
};
const cases=process.argv[3]?[process.argv[3]]:Object.keys(samples);
for(const view of cases) {
 root.replaceChildren();ctx.S.view=view==="rules"?"autorules":view;
 ctx[view](samples[view]);
 const before=root.querySelector(":scope > .table-wrap");
 assert.ok(before,view+" has a table");
 before.scrollLeft=165;
 ctx[view]({...samples[view],revision:"b"});
 const after=root.querySelector(":scope > .table-wrap");
 if(view==="rss"){
  assert.equal(after,before,"identical RSS rows keep their actual controls mounted");
  ctx.rss({...samples.rss,items:[{...samples.rss.items[0],paused:true}]});
  const changed=root.querySelector(":scope > .table-wrap");
  assert.notEqual(changed,before,"changed RSS data refreshes the table");
  assert.equal(changed.scrollLeft,165);
 } else assert.notEqual(after,before,view+" snapshot should replace displayed data");
 assert.equal(after.scrollLeft,165,view+" must keep horizontally scrolled position through refresh");
 root.replaceChildren();
 ctx[view](samples[view]);
 assert.equal(root.querySelector(":scope > .table-wrap").scrollLeft,0,view+" on fresh navigation starts at left");
}
