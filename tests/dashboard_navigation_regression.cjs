"use strict";
const assert=require("node:assert/strict");
const fs=require("node:fs"),vm=require("node:vm");
const app=fs.readFileSync(process.argv[2],"utf8");
const make=(tag,cls,text)=>({tag,cls,text,children:[],setAttribute(k,v){this[k]=v;},append(...nodes){this.children.push(...nodes);},replaceChildren(...nodes){this.children=nodes;}});
const nodes={"view-root":make("div"),"view-actions":make("div"),"more-sheet":make("div")};
let scrollY=240,refreshes=0,teardowns=0,thumbnailStops=0;
const S={view:"queue",seq:0};
const window={get scrollY(){return scrollY},scrollX:0,scrollTo({top}){scrollY=top;}};
const labels=[{id:"queue",label:"Queue"},{id:"history",label:"Analytics"},{id:"ops",label:"Ops"},{id:"live",label:"Live"}];
const env=vm.createContext({S,window,VIEWS:labels,$:id=>nodes[id],el:make,
 btn:(label,handler)=>({label,handler}),syncNav:()=>{},refresh:()=>{refreshes++},teardownLive:()=>{teardowns++},stopHistoryThumbWork:()=>{thumbnailStops++}});
const root=nodes["view-root"],actions=nodes["view-actions"];
root.append(make("button","","Remove queue job"));actions.append(make("button","","Clear idle"));
vm.runInContext(app.slice(app.indexOf(" const go ="),app.indexOf("\n (() => {",app.indexOf(" const go =")))+"\nthis.navigate=go;",env);
env.navigate("history");
assert.equal(S.view,"history");
assert.equal(root.children.length,1);
assert.match(root.children[0].text||"",/loading.*analytics/i,"Old queue controls must immediately disappear while History loads");
assert.equal(actions.children.length,0,"Old view toolbar must not remain clickable");
assert.equal(scrollY,0);
assert.equal(refreshes,1);
vm.runInContext(app.slice(app.indexOf(" function restoreNavigationScroll("),app.indexOf(" async function refresh(")),env);
root.replaceChildren(make("div","","History result"));
env.restoreNavigationScroll("history");
assert.equal(S.pendingViewScroll,null);
scrollY=525;env.navigate("queue");
assert.equal(thumbnailStops,1,"leaving History stops queued thumbnail downloads");
assert.equal(scrollY,0);
root.replaceChildren(make("div","","Queue result"));
env.restoreNavigationScroll("queue");
assert.equal(scrollY,240,"Returning to queue restores its previous viewport");
const finished=root.children[0];
env.navigate("queue");
assert.equal(root.children[0],finished,"Same-view refresh must not clear the user's queue");
assert.equal(scrollY,240);
scrollY=360;env.navigate("history");
assert.equal(S.pendingViewScroll.top,525);
env.navigate("ops");
assert.equal(S.viewScroll.get("history"),525,"A navigation abandoned during loading must not overwrite its previous scroll position");
env.renderNavigationError("ops");
assert.match(root.children[0].children[0].text,/could not load/i);
const retry=root.children[0].children[1];
const n=refreshes;retry.handler();assert.equal(refreshes,n+1);
env.navigate("history");
assert.equal(S.pendingViewScroll.top,525);
root.replaceChildren(make("div","","History result"));
env.restoreNavigationScroll("history");
assert.equal(scrollY,525);
scrollY=600;env.restoreNavigationScroll("history");assert.equal(scrollY,600,"Polling must not restore old navigation scroll repeatedly");
S.view="live";env.navigate("queue");assert.equal(teardowns,1);

// Actual refresh failure on a new view leaves a localized retry, not stale content.
root.querySelector=()=>null;
Object.assign(S,{pollMs:0,backoffMs:5000,sseLive:false,sseOverviewVersion:0});
let fail=true;
Object.assign(env,{
 LIVE:{mounted:false}, document:{hidden:false}, AbortController, performance:{now:()=>100},
 clearTimeout:()=>{},setTimeout:()=>1,endpoint:()=>"/api/"+S.view,
 req:path=>path==="/api/overview"?Promise.resolve(null):fail?Promise.reject(new Error("offline")):Promise.resolve({items:[1]}),
 RENDERERS:{history:d=>root.replaceChildren(make("div","","History result "+d.items[0]))},
 updateChrome:()=>{},toast:()=>{},renderOverview:()=>{},updateLive:()=>{},
});
env.reqSnapshot = (path, signal) => env.req(path, undefined, signal);
vm.runInContext(app.slice(app.indexOf(" function closeSSE()"),app.indexOf(' window.matchMedia?.("(max-width: 680px)").addEventListener')),env);
(async()=>{
 S.view="history";S.pendingViewScroll={view:"history",top:525};scrollY=0;
 await env.refresh();
 assert.match(root.children[0].children[0].text,/could not load analytics/i);
 assert.equal(S.pendingViewScroll.top,525);
 fail=false;
 await root.children[0].children[1].handler();
 assert.equal(root.children[0].text,"History result 1");
 assert.equal(scrollY,525);
 assert.equal(S.pendingViewScroll,null);
})().catch(err=>{console.error(err);process.exitCode=1;});
