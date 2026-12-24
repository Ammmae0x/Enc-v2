"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../bot/web/js/views/history.js"), "utf8");
const el = (tag, cls = "", text = "") => ({
 tag, cls, text, children: [], append(...items) { this.children.push(...items); },
});
const requested = [];
const env = vm.createContext({
 el, studio: () => el("dialog"), btn: label => el("button", "", label),
 req: async url => {
  requested.push(url);
  return {enabled:true, items:[{job_id:"job", meta:{history_id:"later", history_ids:["first/id", "later"]}, events:[{stage:"delivered"}]}]};
 }, encodeURIComponent,
});
vm.runInContext(source.slice(source.indexOf("async function openTimelineModal("), source.indexOf("async function openWrappedModal(")), env);
(async () => {
 const dialog = await env.openTimelineModal("first/id");
 assert.deepEqual(requested, ["/api/timelines?job_id=first%2Fid"]);
 assert.match(dialog.children[0].children[0].text, /^delivered/);
})().catch(error => {console.error(error); process.exitCode=1;});
