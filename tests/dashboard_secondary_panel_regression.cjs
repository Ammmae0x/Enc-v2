"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const deferred = () => { let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}; };
const requests=[], views=[], chrome=[], notices=[], timers=[];
const state={view:"history",seq:0,pollMs:5000,backoffMs:5000,sseLive:true,sseOverviewAt:100,sseOverviewVersion:0,es:{},qAddOpen:false};
const makeNode=(tag,cls,text)=>({tag,cls,text,children:[],dataset:{},scrollLeft:0,
 querySelectorAll(selector){return selector==="[data-analytics-table]"?this.children.flatMap(n=>n.dataset?.analyticsTable?[n]:n.querySelectorAll?.(selector)||[]):[];},
 setAttribute(k,v){this[k]=v;},append(...nodes){for(const n of nodes){n.remove?.();n.parentNode=this;this.children.push(n);}},
 remove(){if(this.parentNode){this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null;}},
 replaceChildren(...nodes){for(const n of this.children)n.parentNode=null;this.children=[];this.append(...nodes);}});
let slot=null, scrollY=0, maxScroll=1000;
const window={get scrollY(){return scrollY;},scrollTo({top}){scrollY=Math.min(top,maxScroll);}};
const render=(view,data)=>{
 const previous=views.at(-1)?.view;
 views.push({view,data});
 if(view==="history" && previous==="history" && slot) return;
 slot=(view==="history"||view==="ops")?makeNode("section","secondary-panel"):null;
};
const env=vm.createContext({
 S:state, window, LIVE:{mounted:false},performance:{now:()=>100},document:{hidden:false}, AbortController,
 clearTimeout:()=>{},setTimeout:(fn,ms)=>{timers.push({fn,ms});return timers.length;},endpoint:()=>"/api/"+state.view,
 RENDERERS:{history:d=>render("history",d),ops:d=>render("ops",d),queue:d=>render("queue",d)},
 updateChrome:(d,offline)=>chrome.push({d,offline}),toast:t=>notices.push(t),
 el:makeNode,btn:(label,handler)=>({label,handler}),analyticsCard:data=>{maxScroll=1000;const card=makeNode("section","analytics",data.tag);
  for(const key of (data.tables||[])){const t=makeNode("div","table-wrap");t.dataset.analyticsTable=key;card.append(t);}return card;},
 webhookCard:data=>makeNode("section","webhooks",data.tag),$:()=>({querySelector:()=>slot}),
 req:(path,body,signal)=>{
  const d=deferred();requests.push({path,d,signal});
  signal?.addEventListener("abort",()=>d.reject(Object.assign(new Error("aborted"),{name:"AbortError"})));
  return d.promise;
 },
});
env.reqSnapshot = (path, signal) => env.req(path, undefined, signal);
vm.runInContext(app.slice(app.indexOf(" function closeSSE()"),app.indexOf(' window.matchMedia?.("(max-width: 680px)").addEventListener')),env);
const flush=async()=>{for(let i=0;i<6;i++)await Promise.resolve();};
const get=(path)=>requests.filter(r=>r.path===path).at(-1);
(async()=>{
 const history=env.refresh();
 get("/api/history").d.resolve({items:[{name:"test.mkv"}]});await flush();
 assert.equal(views.at(-1)?.view,"history","History should render before secondary analytics resolves");
 assert.equal(views.at(-1).data.items[0].name,"test.mkv");
 const initialSlot=slot;
 get("/api/analytics").d.reject(new Error("503"));await history;
 assert.equal(views.length,1,"Auxiliary failure must not replace the History table");
 assert.equal(slot,initialSlot);
 assert.match(slot.children[0].children[0].text,/unavailable/i);
 assert.equal(chrome.some(x=>x.offline),false,"Optional endpoint failure must not label the dashboard offline");
 assert.equal(notices.length,0);
 const retry=slot.children[0].children[1];
 const retried=retry.handler();
 get("/api/analytics").d.resolve({tag:"fresh"});await retried;
 assert.equal(slot.children[0].text,"fresh");
 assert.equal(views.length,1,"Retry should only update the optional panel");
 const stable=env.refresh();
 get("/api/history").d.resolve({items:[{name:"test.mkv"}]});await flush();
 get("/api/analytics").d.resolve({tag:"tables",tables:["Preset","Codec"]});await stable;
 const mounted=slot;
 const [preset,codec]=slot.querySelectorAll("[data-analytics-table]");
 preset.scrollLeft=170;codec.scrollLeft=95;
 const polling=env.refresh();
 get("/api/history").d.resolve({items:[{name:"test.mkv"}]});await flush();
 assert.equal(slot,mounted);
 assert.equal(slot.querySelectorAll("[data-analytics-table]")[0],preset);
 // The user can keep scrolling while the analytics request is loading.
 preset.scrollLeft=210;
 get("/api/analytics").d.resolve({tag:"updated tables",tables:["Codec","Preset"]});await polling;
 const [newCodec,newPreset]=slot.querySelectorAll("[data-analytics-table]");
 assert.equal(newCodec.scrollLeft,95);
 assert.equal(newPreset.scrollLeft,210);
 const retainedCard=slot.children[0];
 // Reopening or manually refreshing History with identical analytics should
 // keep the exact chart/table nodes mounted, not recreate them.
 for(let i=0;i<15;i++){
  const unchanged=env.refresh();
  get("/api/history").d.resolve({items:[{name:"test.mkv"}]});await flush();
  get("/api/analytics").d.resolve({tag:"updated tables",tables:["Codec","Preset"]});await unchanged;
  assert.equal(slot.children[0],retainedCard);
  assert.equal(slot.querySelectorAll("[data-analytics-table]")[1],newPreset);
  assert.equal(newPreset.scrollLeft,210);
 }
 const failedRefresh=env.refresh();
 get("/api/history").d.resolve({items:[{name:"test.mkv"}]});await flush();
 get("/api/analytics").d.reject(new Error("503"));await failedRefresh;
 assert.equal(slot.children[0],retainedCard,"Transient failure retains last successful results");
 assert.match(slot.children[1].children[0].text,/last successful results/i);
 const refreshRetry=slot.children[1].children[1].handler();
 assert.equal(slot.children[0],retainedCard,"Retry must not remove the retained card");
 get("/api/analytics").d.resolve({tag:"updated tables",tables:["Codec","Preset"]});await refreshRetry;
 assert.equal(slot.children.length,1,"A successful retry clears the stale warning");
 assert.equal(slot.children[0],retainedCard);
 assert.equal(newPreset.scrollLeft,210);
 state.view="ops";
 const ops=env.refresh();
 get("/api/ops").d.resolve({logs:[1]});await flush();
 assert.equal(views.at(-1)?.view,"ops","Logs should render independently of webhooks");
 const oldSlot=slot;
 const pending=get("/api/webhooks");
 state.view="queue";
 const queue=env.refresh();
 assert.equal(pending.signal.aborted,true);
 get("/api/queue").d.resolve({items:[1]});await Promise.all([queue,ops]);
 assert.equal(views.at(-1).view,"queue");
 assert.equal(oldSlot.children.length,0,"Stale webhook result cannot replace another view");
 // Returning to a deep History viewport must wait for the delayed chart if
 // the shorter primary table initially clamps the saved scroll position.
 state.view="history";state.pendingViewScroll={view:"history",top:850};
 scrollY=0;maxScroll=300;
 const deepHistory=env.refresh();
 get("/api/history").d.resolve({items:[{name:"test.mkv"}]});await flush();
 assert.equal(scrollY,300,"Primary render should restore as far as possible");
 get("/api/analytics").d.resolve({tag:"long chart"});await deepHistory;
 assert.equal(scrollY,850,"Secondary panel should restore the remainder of the saved viewport");
 assert.equal(state.pendingViewScroll,null);
 // A reader who scrolls while the optional panel is loading owns the viewport.
 state.pendingViewScroll={view:"history",top:850};scrollY=0;maxScroll=300;
 const movingHistory=env.refresh();
 get("/api/history").d.resolve({items:[{name:"test.mkv"}]});await flush();
 scrollY=190;
 get("/api/analytics").d.resolve({tag:"updated long chart"});await movingHistory;
 assert.equal(scrollY,190,"Delayed chart must not override a new user scroll");
 // A slow independent chrome snapshot must not hold the primary History route either.
 state.view="history";state.sseLive=false;state.sseOverviewAt=null;
 const secondHistory=env.refresh();
 get("/api/history").d.resolve({items:[{name:"new.mkv"}]});await flush();
 assert.equal(views.at(-1)?.data.items[0].name,"new.mkv","Slow chrome overview should not block History");
 get("/api/analytics").d.resolve({tag:"new analytics"});
 get("/api/overview").d.resolve({status:"running"});await secondHistory;
 assert.equal(slot.children[0].text,"new analytics");
 // Queue refresh cadence must continue even if chrome remains stalled.
 state.view="queue";state.sseLive=false;state.sseOverviewAt=null;
 const n=timers.length;
 const slowChrome=env.refresh();
 get("/api/queue").d.resolve({items:[2]});await flush();
 assert.equal(views.at(-1).data.items[0],2);
 assert(timers.length>n,"Queue poll must be scheduled before independent chrome request resolves");
 get("/api/overview").d.resolve({status:"running"});await slowChrome;
})().catch(err=>{console.error(err);process.exitCode=1;});
