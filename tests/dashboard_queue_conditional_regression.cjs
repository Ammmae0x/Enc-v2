"use strict";
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const source = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const seen = [], rendered = [];
let scheduled = 0, token = "one", items = ["first"], malformed = false;
const env = vm.createContext({
 AbortController, encodeURIComponent, S: {view:"queue",seq:0,pollMs:5000,backoffMs:5000},
 LIVE:{mounted:false}, clearTimeout(){}, hasFreshStreamOverview:()=>true,
 endpoint:()=>"/api/queue", restoreNavigationScroll:()=>null,
 schedulePoll:()=>{scheduled++;}, renderOverview(){}, updateChrome(){}, toast(){},
 renderNavigationError(){}, RENDERERS:{queue:d=>rendered.push(d.items)},
 reqSnapshot:async(path)=>{
  seen.push(path);
  if (malformed) return {unchanged:true,snapshot_token:"wrong"};
  return path.endsWith("since="+token)?{unchanged:true,snapshot_token:token}:{items,snapshot_token:token};
 },
});
vm.runInContext(source.slice(source.indexOf(" async function refresh("),
 source.indexOf(' window.matchMedia?.("(max-width: 680px)").addEventListener')),env);
(async()=>{
 await env.refresh();assert.deepEqual(rendered,[["first"]]);
 await env.refresh(true);assert.deepEqual(seen,["/api/queue","/api/queue?since=one"]);
 assert.deepEqual(rendered,[["first"]],"unchanged background response must not redraw queue");
 token="two";items=["changed"];
 await env.refresh(true);assert.equal(seen.at(-1),"/api/queue?since=one");
 assert.deepEqual(rendered,[["first"],["changed"]]);
 await env.refresh(true);assert.equal(seen.at(-1),"/api/queue?since=two");
 assert.deepEqual(rendered,[["first"],["changed"]]);
 // A manual refresh is always unconditional, even with an unchanged token.
 await env.refresh();assert.equal(seen.at(-1),"/api/queue");
 assert.deepEqual(rendered,[["first"],["changed"],["changed"]]);
 assert.equal(scheduled,5);
 // A pending navigation must restore its view from a full snapshot.
 env.S.pendingViewScroll={view:"queue",top:80};
 await env.refresh(true);assert.equal(seen.at(-1),"/api/queue");
 env.S.pendingViewScroll=null;
 // A broken conditional response must not empty or redraw the existing queue.
 malformed=true;const prior=rendered.length;
 await env.refresh(true);assert.equal(rendered.length,prior);
 assert.equal(env.S.queueSnapshotToken,null);
 malformed=false;
 await env.refresh(true);assert.equal(seen.at(-1),"/api/queue");
 assert.equal(rendered.length,prior+1);
})().catch(err=>{console.error(err);process.exitCode=1;});
