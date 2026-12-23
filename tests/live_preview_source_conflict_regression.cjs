"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const revoked = [], badges = [];
let scheduled = 0, status = 409;
const live = {
 mounted:true, active:true, paused:false, jobId:"same-job", previewId:"same-attempt",
 gen:0, hasFrame:true, objectUrl:"blob:stale", lastFrameSec:14, lastUpdatedAt:new Date(),
 els:{
  img:{hidden:false,src:"blob:stale",removeAttribute(key){delete this[key]}},
  stage:{style:{aspectRatio:"16 / 9"}},
  placeholder:{hidden:true,textContent:""},
  framePos:{},frameUpdated:{}
 }
};
const env = vm.createContext({
 LIVE:live, S:{view:"live"}, document:{hidden:false}, AbortController, Date, setTimeout, clearTimeout,
 URL:{revokeObjectURL(value){revoked.push(value)}},
 clearLiveTimer(){}, scheduleLiveTimer(){scheduled++},
 setLiveBadge(label){badges.push(label)}, updateLiveFrameMeta(){},
 fetch:async()=>({status,ok:false})
});
vm.runInContext(app.slice(app.indexOf(" const revokeLiveUrl ="),app.indexOf(" const shouldAutoRefreshLive ="))
 + app.slice(app.indexOf(" async function fetchLiveFrame("),app.indexOf(" function teardownLive(")),env);
(async()=>{
 await env.fetchLiveFrame(false);
 assert.equal(live.hasFrame,false,"a source conflict must discard the stale displayed picture");
 assert.deepEqual(revoked,["blob:stale"]);
 assert.equal(live.objectUrl,null);
 assert.equal(live.lastFrameSec,null);
 assert.equal(live.lastUpdatedAt,null);
 assert.equal(live.els.img.hidden,true);
 assert.equal(live.els.placeholder.hidden,false);
 assert.equal(live.inFlight,false);
 assert.equal(scheduled,1,"conflict should preserve automatic retry scheduling");
 assert.equal(badges.at(-1),"Source changed");

 // A transient network failure is different: retain the last valid frame
 // while waiting for a retry, since there is no evidence it is a wrong source.
 live.hasFrame=true;live.els.img.hidden=false;live.objectUrl="blob:valid";
 status=503;
 await env.fetchLiveFrame(false);
 assert.equal(live.hasFrame,true);
 assert.equal(live.objectUrl,"blob:valid");
 assert.equal(badges.at(-1),"Retrying…");
 assert.equal(scheduled,2);

 live.paused=true;
 status=409;
 await env.fetchLiveFrame(true);
 assert.equal(live.hasFrame,false);
 assert.match(live.els.placeholder.textContent,/Refresh to retry/);
 assert.deepEqual(revoked,["blob:stale","blob:valid"]);

 // An old response can arrive after a successor is already displaying a
 // picture. Its conflict must not clear the newer generation's frame.
 live.paused=false;live.hasFrame=true;live.objectUrl="blob:successor";
 live.els.img.hidden=false;
 let resolveConflict;
 env.fetch=()=>new Promise(resolve=>{resolveConflict=resolve});
 const request=env.fetchLiveFrame(false);
 live.gen++;
 resolveConflict({status:409,ok:false});
 await request;
 assert.equal(live.objectUrl,"blob:successor");
 assert.equal(live.hasFrame,true);
 assert.deepEqual(revoked,["blob:stale","blob:valid"]);
})().catch(error=>{console.error(error);process.exitCode=1});
