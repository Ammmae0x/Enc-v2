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
let buttonBuilds=0, rowBuilds=0;
const mutations=[], confirmations=[];
const ctx=vm.createContext({
 S:{rssAddOpen:false,view:"rss"}, $:id=>id==="view-root"?root:actions,
 el:(...args)=>{if(args[0]==="tr")rowBuilds++;return new Node(...args);}, btn:(label,click)=>{buttonBuilds++;return Object.assign(new Node("button","",label),{click});},
 mutate:async(path,body)=>{mutations.push({path,body});return {};},toast:()=>{},confirmDialog:async opts=>{confirmations.push(opts);return true;},
 refresh:async()=>{},fmtTime:x=>String(x),makeTable:(_headers,rows)=>Object.assign(new Node("div","panel table-wrap"),{children:rows}),
});
const slice=(start,end,tail)=>vm.runInContext(app.slice(app.indexOf(start),app.indexOf(end,app.indexOf(start)))+tail,ctx);
slice(" const AUTORULE_EDITORS ="," let latestRssSnapshot;","\nthis.rules=renderAutorules;");
slice(" let latestRssSnapshot;"," async function exportHistoryCsv(","\nthis.rss=renderRss;");
const quarantineStateStart=app.indexOf(" const QUARANTINE_RENDER_SIGNATURES =");
assert.ok(quarantineStateStart>=0);
vm.runInContext(app.slice(quarantineStateStart,app.indexOf("\n",quarantineStateStart)),ctx);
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

(async()=>{
 if(!process.argv[3] || process.argv[3]==="rules"){
 root.replaceChildren();actions.replaceChildren();ctx.S.view="autorules";
 const data={total:80,revision:"r1",items:Array.from({length:80},(_,i)=>({index:i+1,summary:"height>=720 -> preset=balanced "+i,needs_probe:true}))};
 ctx.rules(data);
 const table=root.querySelector(":scope > .table-wrap"), simulator=actions.children[0], pill=actions.children[1];
 const first=table.children[0], remove=first.children[3].children[0];
 table.scrollLeft=180;
 remove.disabled=true;
 const oldRows=rowBuilds, oldButtons=buttonBuilds;
 for(let i=0;i<15;i++)ctx.rules(JSON.parse(JSON.stringify(data)));
 console.log("80 unchanged autorules, 15 polls: rows="+(rowBuilds-oldRows)+", buttons="+(buttonBuilds-oldButtons));
 assert.equal(rowBuilds-oldRows,0,"unchanged rules must not rebuild rows");
 assert.equal(buttonBuilds-oldButtons,0,"unchanged rules must not rebuild controls");
 assert.equal(root.querySelector(":scope > .table-wrap"),table);
 assert.equal(table.children[0],first);
 assert.equal(remove.disabled,true);
 assert.equal(actions.children[0],simulator);
 assert.equal(actions.children[1],pill);
 assert.equal(table.scrollLeft,180);

 const revised={...data,revision:"r2"};
 ctx.rules(revised);
 const next=root.querySelector(":scope > .table-wrap");
 assert.notEqual(next,table,"revision changes must replace old deletion closures");
 assert.equal(next.scrollLeft,180);
 assert.equal(actions.children[0],simulator);
 await next.children[0].children[3].children[0].click();
 assert.equal(mutations.at(-1).path,"/api/autorules/delete");
 assert.equal(mutations.at(-1).body.revision,"r2");
 const changed={...revised,items:revised.items.map((r,i)=>i===0?{...r,summary:"different"}:r)};
 ctx.rules(changed);
 assert.notEqual(root.querySelector(":scope > .table-wrap"),next);
 assert.equal(root.querySelector(":scope > .table-wrap").scrollLeft,180);
 root.replaceChildren();actions.replaceChildren();
 ctx.rules(changed);
 assert.notEqual(root.querySelector(":scope > .table-wrap"),next);
 assert.equal(root.querySelector(":scope > .table-wrap").scrollLeft,0);
 const empty={total:0,revision:"empty",items:[]};
 ctx.rules(empty);
 const emptyNode=root.children[1], header=actions.children.slice();
 ctx.rules(empty);
 assert.equal(root.children[1],emptyNode);
 assert.deepEqual(actions.children,header);
 }
 if(process.argv[3] && process.argv[3]!=="quarantine")return;
 root.replaceChildren();actions.replaceChildren();ctx.S.view="quarantine";
 const snapshot={revision:"r1",items:Array.from({length:80},(_,i)=>({id:"fixture-"+i,name:"Fixture "+i,count:1,error_group:"Other",error_message:"Example problem"}))};
 ctx.quarantine(snapshot);
 const table=root.children[0],replayAll=actions.children[0],clearAll=actions.children[1];
 table.scrollLeft=184;
 // A pending action must stay disabled on identical polling snapshots.
 replayAll.disabled=true;
 const firstRow=table.children[0], oldRows=rowBuilds, oldButtons=buttonBuilds;
 for(let i=0;i<15;i++)ctx.quarantine(JSON.parse(JSON.stringify(snapshot)));
 console.log("80 unchanged quarantine rows, 15 polls: rows="+(rowBuilds-oldRows)+", buttons="+(buttonBuilds-oldButtons));
 assert.equal(rowBuilds-oldRows,0,"unchanged snapshots must not rebuild the rows");
 assert.equal(buttonBuilds-oldButtons,0,"unchanged snapshots must not rebuild the controls");
 assert.equal(root.children[0],table);assert.equal(table.children[0],firstRow);
 assert.equal(actions.children[0],replayAll);assert.equal(actions.children[1],clearAll);
 assert.equal(replayAll.disabled,true);assert.equal(table.scrollLeft,184);

 // A different revision must rebuild even when the visible rows match:
 // mutation controls may never retain an earlier revision.
 const newer={...snapshot,revision:"r2"};
 ctx.quarantine(newer);
 assert.notEqual(root.children[0],table);assert.equal(root.children[0].scrollLeft,184);
 const nextReplay=actions.children[0];assert.notEqual(nextReplay,replayAll);
 await nextReplay.click();
 assert.equal(mutations.at(-1).path,"/api/quarantine/replay_all");
 assert.equal(mutations.at(-1).body.revision,"r2");
 assert.equal(mutations.at(-1).body.confirm,true);
 const rowReplay=root.children[0].children[0].children[4].children[0].children[0];
 await rowReplay.click();
 assert.equal(mutations.at(-1).path,"/api/quarantine/replay");
 assert.equal(mutations.at(-1).body.id,"fixture-0");
 assert.equal(mutations.at(-1).body.revision,"r2");

 const displayed=root.children[0];
 // Visible metadata may change without changing a server revision.
 const changed={...newer,items:newer.items.map((r,i)=>i===0?{...r,name:"File name hidden"}:r)};
 ctx.quarantine(changed);
 assert.notEqual(root.children[0],displayed);
 assert.equal(root.children[0].children[0].children[0].children[0].text,"File name hidden");
 assert.equal(root.children[0].scrollLeft,184);

 // Navigation detaches old DOM/control nodes. Returning with the same data
 // must render fresh nodes instead of treating the detached view as current.
 const previous=root.children[0];
 root.replaceChildren(new Node("div","loading"));actions.replaceChildren();
 ctx.quarantine(changed);
 assert.notEqual(root.children[0],previous);
 assert.equal(root.children[0].scrollLeft,0);
 // The projection's explicit replay guard is authoritative, not the display category.
 const blocked={...snapshot.items[0],source_access_blocked:true,recovery_category:"auth_or_policy"};
 const eligible={...snapshot.items[1],source_access_blocked:false,recovery_category:"auth_or_policy"};
 const mixed={revision:"mixed",items:[blocked,eligible]};
 ctx.quarantine(mixed);
 assert.equal(actions.children[0].text,"Replay Eligible (1)");
 assert.equal(actions.children[0].disabled,false);
 const blockedButton=root.children[0].children[0].children[4].children[0].children[0];
 const eligibleButton=root.children[0].children[1].children[4].children[0].children[0];
 assert.equal(blockedButton.text,"Source blocked");
 assert.equal(blockedButton.disabled,true);
 assert.equal(eligibleButton.disabled,false);
 const beforeBlocked=mutations.length;
 await blockedButton.click();
 assert.equal(mutations.length,beforeBlocked,"blocked replay must not send mutation");
 await actions.children[0].click();
 assert.match(confirmations.at(-1).body,/1 source-access blocked job\(s\) will remain held/);
 assert.equal(mutations.at(-1).path,"/api/quarantine/replay_all");
 const mixedTable=root.children[0];
 ctx.quarantine({...mixed,items:[blocked,{...eligible,source_access_blocked:true}]});
 assert.notEqual(root.children[0],mixedTable,"changed access guard must invalidate unchanged-revision rendering");
 assert.equal(actions.children[0].text,"Replay Eligible (0)");
 assert.equal(actions.children[0].disabled,true);
 assert.equal(actions.children[1].disabled,false,"clear remains explicit and independent");
 const beforeBulk=mutations.length;
 await actions.children[0].click();
 assert.equal(mutations.length,beforeBulk,"all blocked bulk replay must not send mutation");
 ctx.quarantine({revision:"empty",items:[]});
 const empty=root.children[0], emptyActions=actions.children.slice();
 ctx.quarantine({revision:"empty",items:[]});
 assert.equal(root.children[0],empty);
 assert.deepEqual(actions.children,emptyActions);
 assert.ok(actions.children.every(n=>n.disabled));
})().catch(err=>{console.error(err);process.exitCode=1;});
