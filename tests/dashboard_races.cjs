"use strict";
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const vm = require("node:vm");
const source = name => readFileSync(join(__dirname, "../bot/web", name), "utf8");
const app = require("./dashboard_source.cjs").readDashboardSource();
function section(start, end) {
  const i = app.indexOf(start);
  const j = app.indexOf(end, i);
  assert(i >= 0 && j > i);
  return app.slice(i, j);
}
const noop = () => {};
const elements = [];
function el(tag, cls, textContent) {
  const events = {};
  const node = {
    tag, cls, textContent, style: {}, dataset: {}, classList: {add:noop,remove:noop,toggle:noop},
    append:noop, replaceWith:noop, replaceChildren:noop, setAttribute:noop, focus:noop,
    complete:true, naturalWidth:640, naturalHeight:360,
    addEventListener(name, cb) { events[name] = cb; },
    fire(name, pointerId) { events[name]({pointerId, pointerType:"touch"}); },
  };
  elements.push(node);
  return node;
}
const ids = {};
const $ = id => ids[id] ??= el(id);
const env = vm.createContext({el, $, AbortController, URLSearchParams, setTimeout, clearTimeout});
async function decode() {
  const revoked = [];
  Object.assign(env, {
    LIVE:{mounted:true,active:true,gen:0}, S:{view:"live"}, document:{hidden:false},
    clearLiveTimer:noop, scheduleLiveTimer:noop, setLiveBadge:noop,
    URL:{createObjectURL:()=>"blob:bad", revokeObjectURL:url=>revoked.push(url)},
    Image:class {complete=true; naturalWidth=0; async decode(){throw Error("bad");}},
    fetch:async()=>({ok:true,headers:{get:noop},blob:async()=>({})}),
  });
  vm.runInContext(section("async function fetchLiveFrame", "function teardownLive"), env);
  await Promise.race([env.fetchLiveFrame(), new Promise((_,reject)=>
    setTimeout(()=>reject(Error("decode hung")),500).unref())]);
  assert.deepEqual(revoked,["blob:bad"]);
  assert.equal(env.LIVE.inFlight,false);
  assert.equal(env.LIVE.errorState,"retrying");
}
async function flip() {
  Object.assign(env,{studio:el,svg:el,req:async()=>({before:"data:a",after:"data:b"})});
  vm.runInContext(section("async function compareFrames", "const LIVE ="),env);
  await env.compareFrames();
  const stage = elements.find(n=>n.cls==="split-view");
  const button = elements.find(n=>String(n.cls).includes("split-flip-btn"));
  assert.equal(stage.style.aspectRatio,"640 / 360");
  elements.find(n=>n.dataset.mode==="flip").fire("click");
  stage.fire("pointerdown",1);
  button.fire("pointerdown",2);
  button.fire("pointerup",2);
  assert.match(button.textContent,/Showing Original/);
  stage.fire("pointercancel",1);
  assert.match(button.textContent,/Showing Encoded/);
}
async function stale() {
  const responses = [];
  Object.assign(env,{fmtDur:noop,fmtBytes:noop,document:{querySelectorAll:()=>[]},
    req:()=>new Promise(resolve=>responses.push(resolve))});
  const overlays = section("const overlayHomes", "let modalRes");
  vm.runInContext(overlays+"\nlet inspectController, inspectOpener;"+section("async function openInspectModal","// Theme"),env);
  const old = env.openInspectModal(1), current = env.openInspectModal(2);
  responses[1]({name:"latest"});
  await current;
  responses[0]({name:"older"});
  await old;
  assert.equal($("inspect-title").textContent,"latest");

  let poll, finish, id=0;
  Object.assign(env,{
    document:{getElementById:$},location:{search:""},clearTimeout:noop,
    setTimeout(fn,ms){if(ms===2500) poll=fn;},
    fetch:path=>path === "/login/poll" ? new Promise(resolve=>{finish=resolve;})
      : Promise.resolve({ok:true,json:async()=>({challenge_id:++id})}),
  });
  vm.runInContext(source("login.js"),env);
  await $("send").onclick();
  const pending = poll();
  await $("send").onclick();
  finish({status:410,ok:false});
  await pending;
  assert.equal(id,2);
  assert.equal($("login-error").textContent,"");
}
const timeout = setTimeout(()=>{throw Error("unresolved dashboard request");},2000);
({decode,flip,stale})[process.argv[2]]().then(()=>clearTimeout(timeout));
