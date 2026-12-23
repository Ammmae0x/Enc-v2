"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const state = {
 view:"rss", seq:0, pollMs:5000, backoffMs:5000, sseBackoffMs:5000,
 es:null, sseLive:false, sseErrs:0, sseOverviewAt:null, sseOverviewVersion:0,
 rssRunning:true,
};
const requests = [], timers = new Map();
let timerId = 0, visibilityChange, running = true;
const document = {hidden:false, addEventListener(name, fn) {
 if (name === "visibilitychange") visibilityChange = fn;
}};
const env = vm.createContext({
 S:state, LIVE:{mounted:false}, document, AbortController, performance,
 clearLiveTimer:()=>{}, clearLiveAgeTimer:()=>{}, syncLiveAgeTimer:()=>{}, clearProgressMotion:()=>{}, abortLiveFetch:()=>{}, updateChrome:()=>{}, toast:()=>{},
 setTimeout(fn){timers.set(++timerId, fn); return timerId;},
 clearTimeout(id){timers.delete(id);},
 endpoint:()=>"/api/"+state.view,
 RENDERERS:{rss(data){state.rssRunning = data.running;}},
 req:async path=>{requests.push(path); return {running};},
});
env.reqSnapshot = (path, signal) => env.req(path, undefined, signal);
vm.runInContext(app.slice(app.indexOf(" function closeSSE()"),
 app.indexOf(' window.matchMedia?.("(max-width: 680px)").addEventListener')),env);
vm.runInContext(app.slice(app.indexOf(' document.addEventListener("visibilitychange"'),
 app.indexOf(" syncNav();",app.indexOf(' document.addEventListener("visibilitychange"'))),env);
const settled = ()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
 await env.refresh();
 assert.ok(timers.has(state.timer),"active RSS must have a completion poll");
 requests.length=0;
 document.hidden=true; visibilityChange();
 assert.equal(timers.size,0,"backgrounding cancels the poll");
 document.hidden=false; visibilityChange();
 await settled();
 assert.ok(requests.includes("/api/rss"),"returning to RSS refreshes the interrupted status");
 assert.ok(timers.has(state.timer),"an unfinished check resumes its completion poll");
 requests.length=0; running=false;
 const poll = timers.get(state.timer); await poll();
 assert.ok(requests.includes("/api/rss"));
 assert.equal(state.rssRunning,false);
 assert.equal(timers.size,0,"idle RSS does not poll continuously");
 requests.length=0;
 document.hidden=true; visibilityChange();
 document.hidden=false; visibilityChange();
 await settled();
 assert.ok(requests.includes("/api/rss"),"returning to idle RSS updates the snapshot once");
 assert.equal(timers.size,0);
})().catch(error=>{console.error(error);process.exitCode=1;});
