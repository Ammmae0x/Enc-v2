"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const start = source.indexOf(" const LIVE = {");
const end = source.indexOf(" function mountLive()", start);
assert.ok(source.includes(" const setLiveInterval ="), "Live Preview must update state when its interval changes");
let now = 1_700_000_000_000, id = 0, urlId = 0, mode = "ready", stale = false;
const timers = new Map(), intervals = new Map(), requests = [], revoked = [];
const never = () => new Promise(() => {});
class Clock extends Date {
 constructor(...args) { super(...(args.length ? args : [now])); }
 static now() { return now; }
}
const document = {hidden:false,addEventListener(){}};
const S = {view:"live",liveIntervalMs:5000};
const env = vm.createContext({
 S, document, Date:Clock, AbortController, fmtDur:s=>String(s), localStorage:{setItem(){}},
 closeSSE(){},location:{replace(){}},
 setTimeout(fn,ms){timers.set(++id,{fn,ms});return id;},clearTimeout(i){timers.delete(i);},
 setInterval(fn,ms){intervals.set(++id,{fn,ms});return id;},clearInterval(i){intervals.delete(i);},
 fetch(url,{signal}){requests.push({url,signal});return mode==="hang"?never():Promise.resolve({
  ok:true,status:200,headers:{get(k){return k==="X-Frame-Seconds"?"12":k==="X-Frame-Stale"&&stale?"1":k==="X-Frame-Age-Seconds"&&stale?"15":null;}},
  blob:async()=>({}),
 });},
 Image:class{constructor(){this.naturalWidth=540;this.naturalHeight=720;}async decode(){}},
 URL:{createObjectURL:()=>`blob:${++urlId}`,revokeObjectURL:value=>revoked.push(value)}
});
vm.runInContext(source.slice(start,end)+`
 this.live=LIVE;this.interval=setLiveInterval;this.frame=fetchLiveFrame;this.show=setLiveBadge;
 this.age=syncLiveAgeTimer;this.clearAge=clearLiveAgeTimer;this.teardown=teardownLive;`,env);
const L=env.live;
Object.assign(L,{mounted:true,active:true,jobId:"job",previewId:"attempt",els:{
 frameBadge:{},framePos:{},frameUpdated:{},frameAge:{},stage:{style:{}},
 img:{hidden:true,removeAttribute(){delete this.src;}},placeholder:{hidden:true}
}});
const badge=()=>L.els.frameBadge.textContent;
const age=()=>L.els.frameAge.textContent;
const settle=async()=>{for(let i=0;i<20;i++)await Promise.resolve();};
(async()=>{
 await env.frame(false);
 assert.equal(badge(),"Live");assert.equal(age(),"Age 0s");assert.equal(intervals.size,1);
 now+=12000;[...intervals.values()][0].fn();assert.equal(age(),"Age 12s");assert.equal(badge(),"Live");
 now+=1000;[...intervals.values()][0].fn();assert.equal(age(),"Age 13s");assert.equal(badge(),"Delayed frame");
 assert.equal([...timers.values()].filter(x=>x.ms===5000).length,1);

 // Off must stop an automatic extraction which is already in flight,
 // without replacing the still or refreshing its timestamp.
 mode="hang";
 const old=L.objectUrl, request=env.frame(false);await settle();
 const automatic=requests.at(-1);
 env.interval(0);await request;
 assert.equal(automatic.signal.aborted,true);assert.equal(L.objectUrl,old);
 assert.equal(L.inFlight,false);assert.equal(badge(),"Auto off");
 assert.equal(timers.size,0);assert.equal(intervals.size,1);
 now+=7000;[...intervals.values()][0].fn();assert.equal(age(),"Age 20s");assert.equal(badge(),"Auto off");

 // Manual refresh while Off is still allowed and stays Off on success.
 mode="ready";await env.frame(true);
 assert.match(requests.at(-1).url,/fresh=1/);
 assert.equal(badge(),"Auto off");assert.equal(age(),"Age 0s");assert.equal(timers.size,0);
 assert.equal(intervals.size,1);
 stale=true;await env.frame(true);
 assert.equal(badge(),"Last frame · refresh");assert.equal(age(),"Age 15s");
 stale=false;

 // Resume auto-refresh; starting a single request immediately and then
 // changing its interval leaves only one follow-up timer.
 env.interval(10000);await settle();
 assert.equal(badge(),"Live");assert.equal([...timers.values()].filter(x=>x.ms===10000).length,1);
 env.interval(3000);assert.equal([...timers.values()].filter(x=>x.ms===3000).length,1);
 assert.equal(timers.size,1);
 // Turning Off during a manual request must not cancel it.
 mode="hang";const explicit=env.frame(true);await settle();const manual=requests.at(-1);
 env.interval(0);assert.equal(manual.signal.aborted,false);assert.equal(badge(),"Refreshing…");
 env.teardown();await explicit;
 assert.equal(manual.signal.aborted,true);assert.equal(intervals.size,0);assert.equal(timers.size,0);

 // Returning to a still while hidden must not run the age ticker.
 Object.assign(L,{mounted:true,active:true,hasFrame:true,lastUpdatedAt:new Clock(now-3500),els:{frameAge:{}}});
 document.hidden=true;env.age();assert.equal(intervals.size,0);
 document.hidden=false;env.age();assert.equal(intervals.size,1);assert.equal(age(),"Age 3s");
 env.clearAge();assert.equal(intervals.size,0);
})().catch(e=>{console.error(e);process.exitCode=1;});
