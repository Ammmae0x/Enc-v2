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
const env = vm.createContext({el,
 btn:(label,fn,cls)=>Object.assign(el("button",cls,label),{click:fn}),
 studio:()=>dialog=el("dialog"),
});
vm.runInContext(source.slice(source.indexOf(" function downloadLink("),source.indexOf(" async function compareFrames(")),env);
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
button("Try compatible copy").click();
assert.equal(video.src,"/api/media/stream/test-key?compatible=1");
assert.equal(notice.hidden,true);
video.error={code:4};video.onerror();
assert.equal(notice.hidden,false);
assert.ok(walk(notice).some(n=>/compatible/i.test(n.textContent)));
button("Retry original").click();
assert.equal(video.src,"/api/media/stream/test-key");
dialog.events.close();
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
