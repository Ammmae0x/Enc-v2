"use strict";
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const vm = require("node:vm");
const source = readFileSync(process.argv[2], "utf8");

function el(tag, cls, text) {
 const n = {tag, cls, textContent:text || "", children:[], events:{}, hidden:false,
  append(...nodes){this.children.push(...nodes);},
  addEventListener(name, cb){this.events[name] = cb;},
  setAttribute(key, value){this[key]=value;},
  removeAttribute(name){delete this[name];},
  pause(){this.paused=true;}, load(){this.loadCalls=(this.loadCalls || 0)+1;},
 };
 n.click = () => n.events.click?.();
 return n;
}
const walk = n => [n, ...n.children.flatMap(walk)];
let dialog;
const checks = [];
const env = vm.createContext({el, AbortController, setTimeout, clearTimeout,
 fetch:(url, options)=>new Promise(resolve=>checks.push({url,options,resolve})),
 btn:(label,fn,cls)=>Object.assign(el("button",cls,label),{click:fn}),
 studio:()=>dialog=el("dialog"),
});
vm.runInContext(source.slice(source.indexOf(" function downloadLink("),source.indexOf(" async function compareFrames(")),env);
(async()=>{
const row = {name:"clip.mkv",history_id:"test-key"};
env.watch(row);
const video = walk(dialog).find(n=>n.tag==="video");
const notice = walk(dialog).find(n=>n.cls==="playback-error");
const button = label=>walk(dialog).find(n=>n.tag==="button"&&n.textContent===label);
const download = walk(dialog).find(n=>n.tag==="a"&&n.href?.includes("download=1"));
assert.equal(video.src,"/api/media/stream/test-key");
assert.equal(video.playsInline,true);
assert.ok(download,"exact original download stays available");
video.error={code:4};video.onerror();
assert.equal(notice.hidden,false);
assert.ok(button("Try compatible copy"),"unsupported source should offer an alternate playback route");
assert.equal(checks.length,1,"an actual failed playback checks media availability once");
assert.equal(checks[0].options.method,"HEAD");
assert.equal(checks[0].url,"/api/media/stream/test-key");
video.onerror();
assert.equal(checks.length,1,"repeated error while pending must not start another HEAD request");
button("Try compatible copy").click();
assert.equal(video.src,"/api/media/stream/test-key?compatible=1");
assert.equal(notice.hidden,true);
assert.equal(checks[0].options.signal.aborted,true);
video.error={code:4};video.onerror();
assert.equal(notice.hidden,false);
assert.ok(walk(notice).some(n=>/compatible/i.test(n.textContent)));
assert.equal(checks[1].url,"/api/media/stream/test-key?compatible=1");
checks[0].resolve({status:404,ok:false});
await new Promise(resolve=>setImmediate(resolve));
assert.ok(!walk(notice).some(n=>/original.*unavailable/i.test(n.textContent)),"stale original diagnostic cannot overwrite alternate status");
checks[1].resolve({status:404,ok:false});
await new Promise(resolve=>setImmediate(resolve));
assert.ok(walk(notice).some(n=>/no compatible copy/i.test(n.textContent)));
button("Retry original").click();
assert.equal(video.src,"/api/media/stream/test-key");
video.error={code:2}; video.onerror();
checks[2].resolve({status:502,ok:false});
await new Promise(resolve=>setImmediate(resolve));
assert.ok(walk(notice).some(n=>/telegram.*unavailable/i.test(n.textContent)));
video.error={code:4}; video.onerror();
dialog.events.close();
assert.equal(checks[3].options.signal.aborted,true);
assert.equal(video.paused,true);
assert.equal(video.src,undefined);

const tile = env.historyThumb(row);
const img = walk(tile).find(n=>n.tag==="img");
const fallback = walk(tile).find(n=>n.cls==="history-thumb-fallback");
assert.equal(img.src,"/api/media/thumb/test-key");
assert.equal(img.loading,"lazy");
img.onerror();
assert.equal(img.hidden,true);
assert.equal(fallback.hidden,false,"thumbnail failure must preserve a visible, stable watch control");
assert.match(tile["aria-label"],/Watch clip.mkv/);
tile.click();
assert.ok(walk(dialog).some(n=>n.tag==="video"));

})().catch(error=>{console.error(error);process.exitCode=1;});
