"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../bot/web/js/views/history.js"), "utf8");
const el = (tag, cls = "", text = "") => ({
 tag, cls, text, children: [], events:{}, attrs:{},
 append(...items) { this.children.push(...items); },
 replaceChildren(...items) {this.children=items;},
 addEventListener(event,fn){this.events[event]=fn;},
 setAttribute(key,value){this.attrs[key]=value;},
});
const requested = [], dialogs=[];
const env = vm.createContext({
 el, studio: () => {const d=el("dialog");dialogs.push(d);return d;},
 btn: (label,click) => Object.assign(el("button", "", label),{click}),
 req: async url => {throw new Error("Unexpected direct request: "+url);},
 reqSnapshot: (url, signal) => new Promise((resolve,reject)=>requested.push({url,signal,resolve,reject})),
 AbortController, encodeURIComponent,
});
vm.runInContext(source.slice(source.indexOf("async function openTimelineModal("), source.indexOf("async function openWrappedModal(")), env);
const data={enabled:true, items:[{job_id:"job", meta:{history_id:"later", history_ids:["first/id", "later"]}, events:[{stage:"delivered"}]}]};
(async () => {
 const opening=env.openTimelineModal("first/id");
 assert.equal(requested[0]?.url,"/api/timelines?job_id=first%2Fid");
 assert.match(dialogs[0].children[0].children[0].text,/Loading timeline/);
 requested[0].resolve(data);
 const dialog=await opening;
 assert.match(dialog.children[0].children[0].text, /^delivered/);
 const another=env.openTimelineModal("first/id");
 requested[1].reject(new Error("Dashboard update timed out"));
 const failed=await another;
 const body=failed.children[0];
 assert.match(body.children[0].text,/timed out/);
 const retry=body.children.find(x=>x.text==="Retry");
 assert.ok(retry);
 const retried=retry.click();
 assert.match(body.children[0].text,/Loading timeline/);
 requested[2].resolve(data);
 await retried;
 assert.match(body.children[0].text,/^delivered/);
 const closing=env.openTimelineModal("first/id");
 const closed=dialogs[2];
 closed.events.close();
 assert.equal(requested[3].signal.aborted,true);
 requested[3].resolve(data);
 await closing;
 assert.equal(closed.children.length,1,"no replay controls mounted on a closed dialog");
})().catch(error => {console.error(error); process.exitCode=1;});
