"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
class Node {
 constructor(tag, cls="", text="") {
  Object.assign(this,{tag,cls,text,children:[],parentNode:null,value:"",events:{},disabled:false,open:false});
 }
 setAttribute() {}
 addEventListener(event,fn){this.events[event]=fn;}
 fire(event){this.events[event]?.({target:this});}
 focus(){this.focused=true;}
 append(...nodes){for(const n of nodes){n.parentNode=this;this.children.push(n);}}
 remove(){this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null;}
 replaceChildren(...nodes){for(const n of this.children)n.parentNode=null;this.children=[];this.append(...nodes);}
 querySelector(selector){return this.children.find(n=>n.cls.split(" ").includes(selector.split(".").pop()))||null;}
}
const root=new Node("div"),actions=new Node("div");
const walk=n=>[n,...n.children.flatMap(walk)];
let calls=[],requests=[],openedDialog;
const env=vm.createContext({
 S:{view:"autorules"},studio:title=>{openedDialog=new Node("dialog","",title);return openedDialog;},$:id=>id==="view-root"?root:actions,
 el:(...args)=>new Node(...args),btn:(label,click)=>Object.assign(new Node("button","",label),{click}),
 makeTable:(_h,rows)=>Object.assign(new Node("table"),{children:rows}),
 req:async(...args)=>{requests.push(args);return new Promise((resolve,reject)=>calls.push({resolve,reject}));},
 mutate:async(...args)=>{requests.push(args);return new Promise((resolve,reject)=>calls.push({resolve,reject}));},
 refresh:async()=>{},toast:()=>{},
});
const start=app.indexOf(" const AUTORULE_EDITORS =");
vm.runInContext(app.slice(start,app.indexOf(" let latestRssSnapshot;"))+"\nthis.draw=renderAutorules;",env);
const snapshot={revision:"a",items:[],total:0};
const input=()=>walk(root).find(n=>n.tag==="input");
const details=()=>walk(root).find(n=>n.tag==="details");
const button=label=>walk(root).find(n=>n.tag==="button"&&(n.textContent??n.text)===label);
(async()=>{
 env.draw(snapshot);
 assert.equal(actions.children[0].text,"Workflow Simulator");
 await actions.children[0].click();
 assert.equal(openedDialog.text,"DAG Workflow Simulator");
 assert.equal(openedDialog.children.length,1);
 const first=input();first.value="re:example -> preset=fast720";first.fire("input");first.focus();
 const reference=details();reference.open=true;reference.fire("toggle");
 env.draw({...snapshot,revision:"b"});
 assert.equal(input(),first,"poll should not detach a typing field");
 assert.equal(details(),reference,"poll should not close syntax reference");
 assert.equal(first.focused,true);
 root.replaceChildren();env.draw(snapshot);
 assert.equal(input().value,"re:example -> preset=fast720");
 assert.equal(details().open,true);
 const pending=button("Add Rule").click();
 root.replaceChildren();env.draw(snapshot);
 assert.equal(input().disabled,true);
 await button("Adding…").click();
 assert.equal(requests.length,1);
 calls[0].reject(new Error("temporary failure"));
 await assert.rejects(pending,/temporary failure/);
 assert.equal(input().value,"re:example -> preset=fast720");
 assert.equal(input().disabled,false);
 const retried=button("Add Rule").click();calls[1].resolve({ok:true});await retried;
 assert.equal(input().value,"");
 assert.equal(input().disabled,false);
 assert.equal(requests.length,2);
})().catch(error=>{console.error(error);process.exitCode=1;});
