"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const section = (start,end) => app.slice(app.indexOf(start),app.indexOf(end));
function build(response) {
 const nodes = [];
 const dialog = element("dialog");
 function element(tag, cls="", textContent="") {
  const n = {
   tag, cls, textContent, style:{}, dataset:{}, children:[], events:{}, attrs:{},
   classList:{add(){},remove(){},toggle(){}}, complete:true, naturalWidth:640, naturalHeight:360,
   addEventListener(name, fn){this.events[name]=fn;},
   removeEventListener(name, fn){if(this.events[name]===fn)delete this.events[name];},
   setAttribute(k,v){this.attrs[k]=v;}, append(...children){this.children.push(...children);},
   replaceWith(...children){this.replacement=children;}, close(){this.events.close?.();},
  };
  if(tag==="img") Object.defineProperty(n,"src",{get(){return this.url;},set(v){this.url=v;if(v==="bad"){this.naturalWidth=0;this.naturalHeight=0;}if(v==="pending"){this.complete=false;this.naturalWidth=0;this.naturalHeight=0;}if(v==="tall"){this.naturalWidth=360;this.naturalHeight=800;} }});
  nodes.push(n);return n;
 }
 let requestCount=0, signal, timerId=0;
 const timers=new Map();
 const env=vm.createContext({AbortController,FormData:class{},el:element,svg:element,studio:()=>dialog,
  btn:(text,click)=>Object.assign(element("button","btn",text),{click}),
  fetch:async(_url,opts)=>{requestCount++;signal=opts.signal;if(response instanceof Error)throw response;
   if(response.stallFetch)return new Promise(()=>{});
   return {ok:response.ok,status:response.status,json:async()=>response.stallBody?new Promise(()=>{}):response.data};},
  setTimeout:(fn,ms)=>{const id=++timerId;timers.set(id,{fn,ms});return id;},
  clearTimeout:id=>timers.delete(id),
  location:{replace(){}},
 });
 vm.runInContext(section(" const DASHBOARD_PRIVACY_SETTINGS =", " // HTTP Client"), env);
 vm.runInContext(section(" async function req("," async function mutate(")+section(" async function compareFrames("," const LIVE ="),env);
 return {env,nodes,dialog,status:()=>nodes.find(n=>n.cls==="kpi-meta"),button:text=>nodes.find(n=>n.tag==="button"&&n.textContent===text),requests:()=>requestCount,signal:()=>signal,timers};
}
(async()=>{
 const unavailable=build({ok:false,status:503,data:{error:"unavailable"}});
 await unavailable.env.compareFrames(true);
 assert.match(unavailable.status().textContent,/Could not load the saved comparison/);
 assert.ok(!/No comparison is saved/.test(unavailable.status().textContent));
 assert.ok(unavailable.button("Try again"));
 await unavailable.button("Try again").click();
 assert.equal(unavailable.requests(),2,"retry requests the same saved comparison");
 const missing=build({ok:false,status:404,data:null});
 await missing.env.compareFrames(true);
 assert.match(missing.status().textContent,/No comparison is saved yet/);
 const failed=build(new Error("network"));
 await failed.env.compareFrames(false);
 assert.match(failed.status().textContent,/Could not load the comparison/);
 assert.ok(failed.button("Try again"));
 assert.ok(failed.button("Last saved comparison"));
 const bad=build({ok:true,status:200,data:{before:"good",after:"bad"}});
 await bad.env.compareFrames(false);
 assert.match(bad.status().textContent,/Could not decode both comparison images/);
 assert.equal(bad.status().replacement,undefined);
 assert.ok(bad.button("Try again"));
 const malformed=build({ok:true,status:200,data:{before:"good"}});
 await malformed.env.compareFrames(false);
 assert.match(malformed.status().textContent,/Could not load the comparison/);
 assert.equal(malformed.status().replacement,undefined);
 const pending=build({ok:true,status:200,data:{before:"pending",after:"good"}});
 const loading=pending.env.compareFrames(false);
 await new Promise(resolve=>setImmediate(resolve));
 pending.dialog.close();
 await loading;
 assert.equal(pending.status().replacement,undefined,"closing while loading never renders a detached dialog");
 assert.ok(!pending.button("Try again"),"closing does not surface a spurious error");
 // A newer encode can appear while the original request's JPEGs are decoding.
 let activeAttempt="first";
 const switched=build({ok:true,status:200,data:{before:"pending",after:"good"}});
 const comparing=switched.env.compareFrames(false,()=>activeAttempt);
 await new Promise(resolve=>setImmediate(resolve));
 activeAttempt="second";
 const pendingImage=switched.nodes.find(n=>n.tag==="img"&&n.url==="pending");
 pendingImage.naturalWidth=640;pendingImage.naturalHeight=360;
 pendingImage.events.load();
 await comparing;
 assert.equal(switched.status().replacement,undefined,"never render old current frames after attempt changes mid-decode");
 assert.match(switched.status().textContent,/changed/);
 assert.ok(switched.button("Try again"));
 assert.equal(switched.requests(),1,"no automatic retry when the active encode changes");
 for(const [saved,reply] of [
  [true,{stallFetch:true}],
  [false,{ok:true,status:200,stallBody:true}],
  [false,{ok:true,status:200,data:{before:"pending",after:"good"}}],
 ]){
  const hanging=build(reply);
  const running=hanging.env.compareFrames(saved);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(hanging.timers.size,1,"comparison has one end-to-end deadline");
  const [{fn,ms}]=hanging.timers.values();
  assert.equal(ms,saved?15000:30000);
  fn();
  await running;
  assert.equal(hanging.signal().aborted,true);
  assert.match(hanging.status().textContent,/timed out/i);
  assert.equal(hanging.status().replacement,undefined);
  assert.ok(hanging.button("Try again"));
  assert.equal(!!hanging.button("Last saved comparison"),!saved);
  assert.equal(hanging.timers.size,0);
 }
 const closedFetch=build({stallFetch:true});
 const fetching=closedFetch.env.compareFrames(false);
 await new Promise(resolve=>setImmediate(resolve));
 closedFetch.dialog.close();
 await fetching;
 assert.equal(closedFetch.signal().aborted,true);
 assert.equal(closedFetch.timers.size,0);
 assert.ok(!closedFetch.button("Try again"));
 const good=build({ok:true,status:200,data:{before:"good",after:"good"}});
 await good.env.compareFrames(false);
 assert.ok(good.status().replacement?.some(n=>n.cls==="split-view"));
 const matchingMode=good.nodes.find(n=>n.dataset.mode==="slider");
 assert.equal(matchingMode.attrs["aria-pressed"],"true");
 assert.ok(good.nodes.some(n=>n.textContent==="640 × 360"),"decoded preview dimensions are visible");
 assert.ok(good.nodes.some(n=>n.dataset.mode==="side"),"side-by-side mode is available without another request");
 const shortcuts=good.nodes.find(n=>n.cls==="split-shortcuts"), slider=good.nodes.find(n=>n.cls==="split-range");
 shortcuts.children[0].events.click();
 assert.equal(slider.value,"100");assert.equal(slider.attrs["aria-valuetext"],"100% Original · 0% Encoded");
 shortcuts.children[1].events.click();assert.equal(slider.value,"50");
 shortcuts.children[2].events.click();assert.equal(slider.value,"0");
 assert.equal(good.requests(),1,"comparison controls must reuse the decoded frames");
 // View preferences are scoped to the exact live attempt, not a later job.
 const previousView={attempt:"first",mode:"stacked",splitPct:25,flipSide:"original",expanded:true};
 const sameAttempt=build({ok:true,status:200,data:{before:"good",after:"good"}});
 await sameAttempt.env.compareFrames(false,()=>"first",previousView);
 assert.equal(sameAttempt.nodes.find(n=>n.dataset.mode==="stacked").attrs["aria-pressed"],"true");
 assert.ok(sameAttempt.button("Normal view"));
 sameAttempt.nodes.find(n=>n.dataset.mode==="slider").events.click();
 assert.equal(sameAttempt.nodes.find(n=>n.cls==="split-range").value,"25");
 const newAttempt=build({ok:true,status:200,data:{before:"good",after:"good"}});
 await newAttempt.env.compareFrames(false,()=>"second",previousView);
 assert.equal(newAttempt.nodes.find(n=>n.dataset.mode==="slider").attrs["aria-pressed"],"true");
 assert.equal(newAttempt.nodes.find(n=>n.cls==="split-range").value,"50");
 assert.ok(newAttempt.button("Expand view"));
 const mismatch=build({ok:true,status:200,data:{before:"tall",after:"good"}});
 await mismatch.env.compareFrames(false);
 assert.equal(mismatch.nodes.find(n=>n.dataset.mode==="side").attrs["aria-pressed"],"true");
 assert.equal(mismatch.nodes.find(n=>n.cls==="compare-geometry-note").hidden,false);
 assert.equal(mismatch.nodes.find(n=>n.cls==="split-view").hidden,true);
 assert.ok(!good.button("Try again"));
 assert.equal(good.timers.size,0,"successful comparison clears deadline");
 assert.equal(good.nodes.find(n=>n.cls==="kpi-meta compare-timing-note").hidden,true,"legacy or saved comparisons have no invented timestamp");
 const measured=build({ok:true,status:200,data:{before:"good",after:"good",frame_times:{before_seconds:61.4,after_seconds:1.333,alignment_error_ms:67}}});
 await measured.env.compareFrames(false);
 assert.deepEqual(measured.nodes.filter(n=>n.cls==="kpi-meta compare-frame-time").map(n=>n.textContent),["Frame @ 01:01.400","Frame @ 00:01.333"]);
 assert.match(measured.nodes.find(n=>n.cls==="kpi-meta compare-timing-note").textContent,/67 ms/);
 const invalid=build({ok:true,status:200,data:{before:"good",after:"good",frame_times:{before_seconds:null,after_seconds:1.333,alignment_error_ms:0}}});
 await invalid.env.compareFrames(false);
 assert.equal(invalid.nodes.filter(n=>n.cls==="kpi-meta compare-frame-time").length,0,"partial timings must not display a fake zero");
})().catch(e=>{console.error(e);process.exitCode=1;});
