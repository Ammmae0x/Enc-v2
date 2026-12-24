"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
class Node {
 constructor(tag, cls = "", text = "") {
  Object.assign(this,{tag,cls,text,children:[],parentNode:null,value:"",events:{}});
 }
 get textContent() { return this.text; }
 set textContent(value) { this.text = value; }
 setAttribute() {}
 addEventListener(event, fn) { this.events[event]=fn; }
 fire(event) { this.events[event]?.({target:this}); }
 add(value) { this.append(value); }
 append(...nodes) { for(const n of nodes){n.parentNode=this;this.children.push(n);} }
 insertBefore(node, sibling) {
  if (node.parentNode) node.remove();
  node.parentNode=this;
  this.children.splice(this.children.indexOf(sibling),0,node);
 }
 prepend(...nodes) { for(const n of nodes)n.parentNode=this;this.children.unshift(...nodes); }
 remove() { this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null; }
 replaceChildren(...nodes) { for(const n of this.children)n.parentNode=null;this.children=[];this.append(...nodes); }
 querySelector() { return this.children.find(n=>n.cls.split(" ").includes("rss-add-form")) || null; }
}
const root = new Node("div"), actions=new Node("div");
const walk = n => [n,...n.children.flatMap(walk)];
let submitted;
const env = {S:{rssAddOpen:true,view:"rss"},$:(id)=>id==="view-root"?root:actions, el:(...args)=>new Node(...args),
 btn:(label,click)=>Object.assign(new Node("button","",label),{click}),
 refresh:async()=>{},toast:()=>{},req:async(...args)=>{submitted=args;},
 Option:function(label,value){return Object.assign(new Node("option","",label),{value});}};
vm.createContext(env);
const helperStart=app.indexOf(" function queuePresetOptions(");
vm.runInContext(app.slice(helperStart,app.indexOf(" function choices(",helperStart)),env);
const start=app.includes(" let latestRssSnapshot;")?app.indexOf(" let latestRssSnapshot;"):app.indexOf(" function renderRss(");
vm.runInContext(app.slice(start,app.indexOf(" async function exportHistoryCsv("))+"\nthis.draw=renderRss;",env);
const view={running:true,rss_chat_configured:true,presets:["HEVC"],items:[]};
env.draw(view);
assert.equal(walk(actions).find(n=>n.text==="Checking…").disabled,true);
assert.ok(walk(root).some(n=>n.text==="RSS poll currently running…"),"running status must also describe scheduled polls");
const form=()=>root.children.find(n=>walk(n).some(c=>c.text==="Subscribe New RSS Feed"));
const before=form();
const inputs=walk(before).filter(n=>n.tag==="input");
inputs[0].value="Evening series";
inputs[1].value="https://example.invalid/feed";
inputs[2].value="1080p";
for (const input of inputs.slice(0,3)) input.fire("input");
env.draw({...view,running:false});
assert.equal(form(),before,"poll replaces the RSS form and drops the draft");
assert.equal(walk(root).includes(inputs[1]),true);
assert.equal(inputs[0].value,"Evening series");
assert.ok(!walk(root).some(n=>n.text==="RSS poll currently running…"));
assert.equal(walk(actions).find(n=>n.text==="Check Feeds Now").disabled,false);
env.draw({...view,running:false,rss_chat_configured:false});
assert.equal(walk(actions).find(n=>n.text==="Check Feeds Now").disabled,true,"unconfigured RSS must not offer a request that always fails");
assert.ok(walk(root).some(n=>n.text.includes("RSS_CHAT not configured")));
env.draw({...view,running:false,rss_chat_configured:true});
assert.equal(walk(actions).find(n=>n.text==="Check Feeds Now").disabled,false);
assert.equal(form(),before,"configuration refresh must preserve the subscription draft");
(async()=>{
 const check=walk(actions).find(n=>n.text==="Check Feeds Now");
 let requests=0, release;
 env.req=async(path)=>{assert.equal(path,"/api/rss/check");requests++;return new Promise(resolve=>{release=resolve;});};
 const inflight=check.click();
 assert.equal(check.disabled,true);
 env.draw({...view,running:false,rss_chat_configured:true});
 assert.equal(walk(actions).find(n=>n.text==="Checking…"),check,"refresh must keep the busy check control mounted");
 assert.equal(check.disabled,true);
 await check.click();
 assert.equal(requests,1,"a refresh cannot launch another check while the first is pending");
 release({started:true});
 await inflight;
 assert.equal(check.disabled,false);
 assert.equal(check.text,"Check Feeds Now");
 env.req=async(...args)=>{submitted=args;};
 await walk(form()).find(n=>n.text==="Add RSS Feed").click();
 assert.equal(JSON.stringify(submitted),JSON.stringify(["/api/rss/add",{title:"Evening series",url:"https://example.invalid/feed",inf:"1080p"}]));
})().catch(error=>{console.error(error);process.exitCode=1;});
