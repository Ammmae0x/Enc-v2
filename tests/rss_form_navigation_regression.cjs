"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
class Node {
 constructor(tag, cls="", text="") {
  Object.assign(this,{tag,cls,text,children:[],parentNode:null,value:"",events:{},disabled:false});
 }
 get textContent() { return this.text; }
 set textContent(value) { this.text = value; }
 setAttribute() {}
 addEventListener(event, fn) { this.events[event]=fn; }
 fire(event) { this.events[event]?.({target:this}); }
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
 querySelector() { return this.children.find(n=>n.cls.split(" ").includes("rss-add-form")) || null; }
 get childElementCount() {return this.children.length;}
}
const root=new Node("div"), actions=new Node("div");
const walk=n=>[n,...n.children.flatMap(walk)];
const calls=[], toasts=[], requests=[], env=vm.createContext({
 S:{rssAddOpen:true,view:"rss"}, $:id=>id==="view-root"?root:actions, el:(...args)=>new Node(...args),
 btn:(label,click)=>Object.assign(new Node("button","",label),{click}),
 makeTable:(_headers,rows)=>Object.assign(new Node("table"),{children:rows}),
 refresh:async()=>{}, toast:(...args)=>toasts.push(args),
 req:async(path,body)=>{requests.push([path,body]);return new Promise((resolve,reject)=>calls.push({resolve,reject}));},
 mutate:async(path,body)=>{requests.push([path,body]);return{paused:body.paused};},
 Option:function(label,value){return Object.assign(new Node("option","",label),{value});},
});
const start=app.indexOf(" function queuePresetOptions(");
vm.runInContext(app.slice(start,app.indexOf(" function choices(",start)),env);
vm.runInContext(app.slice(app.indexOf(" let latestRssSnapshot;"),app.indexOf(" async function exportHistoryCsv("))+"\nthis.draw=renderRss;",env);
const base={running:false,rss_chat_configured:true,presets:["A","B"],
 items:[{title:"test",link:"https://example.invalid/feed",paused:false}]};
const fields=()=>walk(root).filter(n=>n.tag==="input"||n.tag==="select");
const button=label=>walk(root).find(n=>n.tag==="button"&&(n.textContent??n.text)===label);
const assign=(node,value,event="input")=>{node.value=value;node.fire(event);};
(async()=>{
 env.draw(base);
 let [title,url,preset,inf,exf]=fields();
 assign(title,"Series");assign(url,"https://example.invalid/rss");assign(preset,"A","change");assign(inf,"HEVC");assign(exf,"CAM");
 // Navigation removes the form from the DOM and later recreates it.
 root.replaceChildren();
 env.draw({...base,presets:["B","C"]});
 [title,url,preset,inf,exf]=fields();
 assert.deepEqual([title.value,url.value,preset.value,inf.value,exf.value],["Series","https://example.invalid/rss","A","HEVC","CAM"]);
 assert.ok(preset.children.some(n=>n.value==="A"&&n.text.includes("Unavailable")));
 await button("Add RSS Feed").click();
 assert.equal(requests.length,0,"unavailable preset must not silently submit a default or stale override");
 assign(preset,"C","change");
 const pending=button("Add RSS Feed").click();
 // A refresh while awaiting the response must not permit duplicate submission.
 root.replaceChildren();env.draw({...base,presets:["B","C"]});
 await button("Adding…").click();
 assert.equal(requests.length,1);
 assert.ok(fields().every(n=>n.disabled));
 calls[0].reject(new Error("temporary failure"));
 await assert.rejects(pending,/temporary failure/);
 assert.equal(fields()[0].value,"Series");
 assert.ok(fields().every(n=>!n.disabled));
 const retry=button("Add RSS Feed").click();
 assert.equal(requests.length,2);calls[1].resolve({ok:true});await retry;
 env.draw(base);
 assert.equal(fields().length,0);
 // Both clicks on a stale active row express Pause rather than toggling twice.
 await button("Pause").click();await button("Pause").click();
 assert.equal(requests[2][1].paused,true);
 assert.equal(requests[3][1].paused,true);
})().catch(error=>{console.error(error);process.exitCode=1;});
