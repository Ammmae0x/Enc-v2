"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../bot/web/js/views/studio.js"), "utf8");
class Element {
 constructor(tag, cls = "", text = "") {
  Object.assign(this, {tag, cls, textContent:text, value:"", children:[], events:{}, disabled:false});
 }
 addEventListener(name, handler) { this.events[name] = handler; }
 append(...items) {
  this.children.push(...items);
  if (this.tag === "select" && !this.value) this.value = items[0]?.value || "";
 }
}
const all = node => [node,...node.children.flatMap(all)];
const el = (...args) => new Element(...args);
const calls = [], timers = new Map(), clipboard = [];
let seq = 0;
const env = vm.createContext({
 el, studio: () => el("dialog"), btn: (label, handler) => Object.assign(el("button","",label), {handler}),
 navigator: {clipboard:{writeText:text=>clipboard.push(text)}},
 AbortController, setTimeout: fn => { timers.set(++seq, fn); return seq; }, clearTimeout: id => timers.delete(id),
 req: (url, body, signal) => new Promise((resolve,reject) => calls.push({url,body,signal,resolve,reject})),
});
vm.runInContext(source.slice(source.indexOf("function openPresetComposer("), source.indexOf("\nexport {")), env);
const flush = () => new Promise(resolve => setImmediate(resolve));
function runTimers() { const pending = [...timers.values()]; timers.clear(); pending.forEach(fn => fn()); }
async function test() {
 const dialog = env.openPresetComposer();
 const elements = all(dialog);
 const slider = elements.find(x => x.type === "range");
 const preview = elements.find(x => x.cls === "cmd-preview");
 const copy = elements.find(x => x.textContent === "Copy Command");
 const copyTemplate = elements.find(x => x.textContent === "Copy Preset Template");
 assert.ok(copyTemplate,"copy a reusable template without losing the original command button");
 const dropdown = label => elements.find(x => x.tag === "label" && x.children[0]?.textContent === label).children[1];
 assert.equal(calls.length, 1);
 for (let i = 0; i < 30; i++) { slider.value = String(14+i%22); slider.events.input(); }
 assert.equal(calls.length, 1);
 assert.equal(timers.size, 0);
 assert.match(preview.textContent, new RegExp("-crf " + slider.value));
 assert.equal(copy.disabled, true);
 assert.equal(copyTemplate.disabled,true);
 copyTemplate.handler(); assert.equal(clipboard.length,0);
 calls[0].resolve({ffmpeg_args:[], plan:{warnings:[]}});
 await flush();
 assert.equal(copy.disabled, false);
 const codec = dropdown("Codec"), speed = dropdown("Preset Speed");
 const originalCrf = slider.value;
 assert.equal(slider.min,"14"); assert.equal(slider.max,"36");
 codec.value = "libsvtav1"; codec.events.change();
 assert.equal(slider.min,"0"); assert.equal(slider.max,"63");
 assert.equal(slider.value,"38"); assert.equal(speed.value,"9");
 assert.match(preview.textContent,/-c:v libsvtav1 -preset 9 -crf 38 /);
 slider.value = "57"; slider.events.input();
 assert.match(preview.textContent,/-crf 57 /);
 assert.ok(speed.children.find(x=>x.value==="9") && !speed.children.find(x=>x.value==="9").hidden);
 for (const [label,numeric] of [["fast",8],["medium",6],["slow",4],["9",9],["10",10]]) {
  speed.value = label; speed.events.change();
  assert.match(preview.textContent,new RegExp("-c:v libsvtav1 -preset " + numeric + " "));
 }
 codec.value = "libx264"; codec.events.change();
 assert.equal(slider.min,"14"); assert.equal(slider.max,"36"); assert.equal(slider.value,originalCrf);
 assert.equal(speed.value,"medium","AV1 numeric speed must not leak to x264");
 assert.ok(speed.children.find(x=>x.value==="9").hidden);
 assert.match(preview.textContent,/-c:v libx264 -preset medium /);
 speed.value = "slow"; speed.events.change();
 codec.value = "libx265"; codec.events.change();
 assert.match(preview.textContent,/-c:v libx265 -preset slow /);
 codec.value = "libsvtav1"; codec.events.change();
 assert.equal(slider.value,"57"); assert.equal(speed.value,"10");
 assert.match(preview.textContent,/-c:v libsvtav1 -preset 10 -crf 57 /);
 codec.value = "libx265"; codec.events.change();
 assert.equal(slider.value,originalCrf); assert.equal(speed.value,"slow");
 assert.equal(calls.length,1,"codec and speed are local edits");

 const scale = dropdown("Scale");
 scale.value = "-2:1080"; scale.events.change();
 scale.value = "-2:720"; scale.events.change();
 scale.value = "-2:480"; scale.events.change();
 assert.equal(timers.size, 1);
 assert.equal(calls.length, 1);
 runTimers();
 assert.equal(calls.length, 2);
 assert.equal(calls[1].body.scale_filter, "-2:480");
 const lufs = dropdown("Audio LUFS");
 lufs.value = "voice"; lufs.events.change();
 assert.equal(calls[1].signal.aborted, true);
 runTimers();
 assert.equal(calls.length, 3);
 calls[2].resolve({ffmpeg_args:["-af","aeval='if(1,0,1)'","-metadata","comment=input.mkv output.mkv"],plan:{warnings:[]}});
 await flush();
 const latest = preview.textContent;
 assert.equal(copyTemplate.disabled,false);
 copy.handler();
 assert.equal(clipboard.at(-1),latest);
 copyTemplate.handler();
 const template = clipboard.at(-1);
 assert.equal(template,latest.replace("input.mkv",'"{}"').replace(/output\.mkv$/,'"{}"'));
 assert.equal((template.match(/"\{\}"/g)||[]).length,2);
 assert.ok(template.includes("comment=input.mkv output.mkv"),"literal option text must remain unchanged");
 assert.ok(latest.includes("aeval="));
 assert.ok(latest.includes("'\\''"), "literal quotes in filter argv are shell-escaped");
 assert.equal(copy.disabled, false);
 calls[1].resolve({ffmpeg_args:["-vf","old-filter"]});
 await flush();
 assert.equal(preview.textContent, latest, "old planner result cannot roll back the command");

 scale.value = "-2:1080"; scale.events.change();
 runTimers();
 assert.equal(calls.length,4);
 dialog.events.close();
 assert.equal(calls[3].signal.aborted,true);
 calls[3].resolve({ffmpeg_args:["-vf","closed-dialog"]});
 await flush();
 assert.ok(!preview.textContent.includes("closed-dialog"));
 // Failure while a requested filter is selected cannot produce a complete command.
 const retryDialog = env.openPresetComposer();
 const controls = all(retryDialog);
 const retryCopy = controls.find(x => x.textContent === "Copy Command");
 const retryTemplate = controls.find(x => x.textContent === "Copy Preset Template");
 const retry = controls.find(x => x.textContent === "Retry planner");
 const retryScale = controls.find(x => x.tag === "label" && x.children[0]?.textContent === "Scale").children[1];
 const retryPreview = controls.find(x => x.cls === "cmd-preview");
 calls[4].resolve({ffmpeg_args:[]});
 await flush();
 retryScale.value = "-2:720"; retryScale.events.change(); runTimers();
 calls[5].reject(new Error("temporary failure"));
 await flush();
 assert.equal(retryCopy.disabled, true, "failed planner must not offer an incomplete filtered command");
 assert.equal(retryTemplate.disabled,true);
 const beforeCopy = clipboard.length; retryTemplate.handler(); assert.equal(clipboard.length,beforeCopy);
 assert.ok(retry && !retry.hidden, "failure should expose a retry for the same selected options");
 retry.handler();
 assert.equal(calls.length,7);
 assert.equal(calls[6].body.scale_filter,"-2:720");
 calls[6].resolve({ffmpeg_args:["-vf","scale=-2:720"]});
 await flush();
 assert.equal(retryCopy.disabled,false);
 assert.equal(retryTemplate.disabled,false);
 retryTemplate.handler(); assert.match(clipboard.at(-1),/scale=-2:720 "\{\}"$/);
 assert.equal(retry.hidden,true);
 assert.match(retryPreview.textContent,/scale=-2:720/);
 retryScale.value = "keep"; retryScale.events.change(); runTimers();
 calls[7].reject(new Error("temporary failure"));
 await flush();
 assert.equal(retryCopy.disabled,false,"base-only local command remains available");
 assert.equal(retryTemplate.disabled,false);
 assert.equal(retry.hidden,false);
 retryScale.value = "-2:480"; retryScale.events.change(); runTimers();
 calls[8].resolve({ffmpeg_args:null});
 await flush();
 assert.equal(retryCopy.disabled,true,"invalid planner responses also block incomplete copy");
 assert.equal(retry.hidden,false);
 const retrySlider = controls.find(x => x.type === "range");
 retrySlider.value = "30"; retrySlider.events.input();
 assert.equal(calls.length,9,"local edits do not silently retry a failed planner");
 assert.equal(timers.size,0);
 assert.equal(retryCopy.disabled,true);
 retryDialog.events.close();
 console.log("Composer: local updates, stale results, close, planner failure and retry verified");
}
test().catch(error => { console.error(error); process.exitCode=1; });
