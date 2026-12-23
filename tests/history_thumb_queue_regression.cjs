"use strict";
const assert=require("node:assert/strict"), fs=require("node:fs"), vm=require("node:vm");
const app=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const requests=[], timers=new Map();
let observer, dialog, seq=0;
function el(tag,cls,text) {
 const node={tag,cls,textContent:text||"",children:[],events:{},isConnected:true,hidden:false,
  append(...x){this.children.push(...x)},setAttribute(k,v){this[k]=v},removeAttribute(k){if(k==="src"&&tag==="img") this.clearSrc(); else delete this[k]},
  addEventListener(k,fn){this.events[k]=fn},pause(){},load(){}};
 if(tag==="img") {
  let src;
  node.clearSrc=()=>{src=undefined};
  Object.defineProperty(node,"src",{get(){return src},set(v){src=v;requests.push(v)},configurable:true});
 }
 return node;
}
const env=vm.createContext({
 el,AbortController,Date,
 IntersectionObserver:class{constructor(cb){this.cb=cb;this.seen=new Set();observer=this} observe(x){this.seen.add(x)} unobserve(x){this.seen.delete(x)} disconnect(){this.seen.clear()}},
 setTimeout(fn){const key=++seq;timers.set(key,fn);return key},clearTimeout(key){timers.delete(key)},
 btn:(label,click,cls)=>Object.assign(el("button",cls,label),{click}),studio:()=>dialog=el("dialog")
});
vm.runInContext(app.slice(app.indexOf(" function downloadLink("),app.indexOf(" async function compareFrames(")),env);
const rows=Array.from({length:50},(_,i)=>({name:"Clip "+i,history_id:"id"+i}));
const tiles=rows.map(r=>env.historyThumb(r,el("div")));
const images=tiles.map(t=>t.children[0]);
assert.equal(requests.length,0,"off-screen or not-yet-observed jobs do not fetch");
observer.cb(tiles.slice(0,10).map(target=>({target,isIntersecting:true})));
assert.equal(requests.length,1,"ten visible/prefetched rows share one pending fetch");
images[0].onload();
assert.equal(requests.length,2);
env.watch(rows[1]);
assert.equal(dialog.children.find(x=>x.tag==="video").poster,undefined,"uncached poster must not rival playback");
images[1].onload();
assert.equal(requests.length,2,"background thumbs pause while the player is open");
dialog.events.close();
assert.equal(requests.length,3,"interrupted thumbnail resumes after playback closes");
for(let active=1;active<10;active++) images[active].onload();
assert.equal(requests.length,11);
assert.equal(timers.size,0);
observer.cb([{target:tiles[10],isIntersecting:true},{target:tiles[11],isIntersecting:true}]);
assert.equal(requests.length,12);
observer.cb([{target:tiles[11],isIntersecting:false}]);
images[10].onload();
assert.equal(requests.length,12,"rapid scrolling does not start an offscreen queued image");
observer.cb([{target:tiles[12],isIntersecting:true}]);
assert.equal(requests.length,13);
env.stopHistoryThumbWork();
assert.equal(timers.size,0);
assert.equal(observer.seen.size,0);
assert.equal(requests.length,13,"navigating away clears pending requests");
const retryHost=el("div");
assert.equal(env.historyThumb(rows[12],retryHost),tiles[12],"return reuses interrupted tile");
observer.cb([{target:tiles[12],isIntersecting:true}]);
assert.equal(requests.length,14);
images[12].onerror();
const retry=retryHost.children.find(n=>n.textContent==="Retry preview");
assert.equal(retry.hidden,false);
env.historyThumb(rows[13],el("div"));
env.historyThumb(rows[14],el("div"));
observer.cb([{target:tiles[13],isIntersecting:true},{target:tiles[14],isIntersecting:true}]);
assert.equal(requests.length,15);
retry.events.click();
assert.equal(requests.length,15);
images[13].onload();
assert.match(requests.at(-1),/id12\?retry=/,"an explicit retry is serviced before background work");
images[12].onload();
assert.match(requests.at(-1),/id14$/);
images[14].onload();
assert.equal(timers.size,0);
const more=rows.slice(15,19).map(r=>env.historyThumb(r,el("div")));
const moreImages=more.map(t=>t.children[0]);
observer.cb([{target:more[0],isIntersecting:true}]);
assert.match(requests.at(-1),/id15$/);
const beforeScroll=requests.length;
observer.cb([{target:more[0],isIntersecting:false}]);
assert.equal(requests.length,beforeScroll,"no other demand: let active thumbnail finish");
observer.cb([{target:more[1],isIntersecting:true}]);
assert.equal(moreImages[0].src,undefined,"offscreen background thumbnail must be interrupted");
assert.match(requests.at(-1),/id16$/,"newly visible row is not blocked by offscreen load");
moreImages[1].onload();
observer.cb([{target:more[0],isIntersecting:true}]);
assert.match(requests.at(-1),/id15$/,"thumbnail restarts only when the reader scrolls back");
moreImages[0].onerror();
const retryHost2=el("div");env.historyThumb(rows[15],retryHost2);
const retry2=retryHost2.children.find(n=>n.textContent==="Retry preview");
retry2.events.click();
assert.match(requests.at(-1),/id15\?retry=/);
const retries=requests.length;
observer.cb([{target:more[0],isIntersecting:false},{target:more[2],isIntersecting:true}]);
assert.equal(requests.length,retries,"explicit retry survives scrolling offscreen");
// Watching interrupts all thumb work, but resume must preserve the explicit
// retry's priority even when the row isn't visible.
env.watch(rows[16]);
assert.equal(moreImages[0].src,undefined);
dialog.events.close();
assert.match(requests.at(-1),/id15\?retry=/,"explicit retry resumes after Watch");
observer.cb([{target:more[3],isIntersecting:true}]);
assert.match(requests.at(-1),/id15\?retry=/,"another visible row cannot cancel the explicit retry");
moreImages[0].onload();moreImages[2].onload();moreImages[3].onload();
assert.equal(timers.size,0);
