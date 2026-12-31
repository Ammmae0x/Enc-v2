"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const src = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const nodes = new Map(), requests = [], timers = new Map();
let timerId = 0;
const el = (tag, cls = "", textContent = "") => ({
 tag, cls, textContent, hidden: false, children: [], focus(){},
 append(...children){this.children.push(...children);},
 replaceChildren(...children){this.children = children;},
});
const $ = id => {
 if (!nodes.has(id)) nodes.set(id, el(id));
 return nodes.get(id);
};
const env = vm.createContext({
 $, el, AbortController, fmtDur: String, fmtBytes: String, document:{querySelectorAll:()=>[]},
 btn: (label, click) => Object.assign(el("button", "", label), {click}),
 setTimeout: (fn, ms) => { const id=++timerId; timers.set(id,{fn,ms}); return id; },
 clearTimeout: id => timers.delete(id),
 req: (path, body, signal) => new Promise(resolve => requests.push({path,body,signal,resolve})),
});
const overlays = src.slice(src.indexOf(" const overlayHomes"), src.indexOf(" let modalRes"));
vm.runInContext(overlays+"\nlet inspectController, inspectOpener;"+src.slice(src.indexOf(" async function openInspectModal("),src.indexOf(" // Theme"))+
 "\nthis.cancelInspect = () => { inspectController?.abort(); $('inspect-modal').hidden=true; };", env);
(async () => {
 const old = env.openInspectModal("old");
 assert.equal(timers.size,1,"read-only inspector has a bounded request");
 const current = env.openInspectModal("new");
 assert.equal(requests[0].signal.aborted,true);
 await old;
 assert.equal(timers.size,1,"obsolete request releases its timer");
 requests[1].resolve({name:"New job",preset:"user_custom",inspection:{recommendation:{
  preset:"hevc720_railway",crf:26,av1_alternative:{
   preset:"av1_railway720_fast",crf:38,reason:"Measured SDR source",
   comparison:"Local comparison",caveat:"Not a production prediction",
   other_presets:[
    {preset:"av1_railway720",crf:40,label:"Compression",comparison:"Smaller neutral output"},
    {preset:"av1_railway720_hq",crf:38,label:"Fidelity",comparison:"Higher measured quality"},
   ],
  },
 }}});
 await current;
 assert.equal($("inspect-title").textContent,"New job");
 const collect = node => [node.textContent,...(node.children||[]).flatMap(collect)];
 const inspectorText=collect($("inspect-body")).join("\n");
 assert.match(inspectorText,/Assigned: user_custom/);
 assert.match(inspectorText,/AV1 alternative \(optional\)/);
 assert.match(inspectorText,/av1_railway720_fast/);
 assert.match(inspectorText,/Not a production prediction/);
 assert.match(inspectorText,/AV1 choices \(optional\)/);
 assert.match(inspectorText,/Compression: av1_railway720/);
 assert.match(inspectorText,/Fidelity: av1_railway720_hq/);
 assert.equal(timers.size,0);
 requests[0].resolve({name:"Wrong stale job"});
 await Promise.resolve();
 assert.equal($("inspect-title").textContent,"New job");

 const hanging = env.openInspectModal("same");
 const [{fn,ms}]=timers.values();
 assert.equal(ms,30000);
 fn();
 await hanging;
 assert.equal(requests.at(-1).signal.aborted,true);
 assert.equal(timers.size,0);
 const body = $("inspect-body");
 assert.match(body.children[0].textContent,/timed out/i);
 const retry = body.children.find(x=>x.tag==="button"&&x.textContent==="Retry");
 assert.ok(retry,"retry button is available after a timeout");
 const retried = retry.click();
 assert.match(requests.at(-1).path,/id=same$/);
 assert.equal(timers.size,1);
 env.cancelInspect();
 await retried;
 assert.equal($("inspect-modal").hidden,true);
 assert.equal(timers.size,0);
 assert.equal(requests.at(-1).signal.aborted,true);
 assert.ok(!body.children.some(x=>x.textContent==="Retry"),"closing does not flash a spurious error");
})().catch(error=>{console.error(error);process.exitCode=1;});
