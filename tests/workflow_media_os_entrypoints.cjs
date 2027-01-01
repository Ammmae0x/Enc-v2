"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const root = path.resolve(__dirname, "../bot/web/js");
const queue = fs.readFileSync(path.join(root, "views/queue.js"), "utf8");
const settings = fs.readFileSync(path.join(root, "views/settings.js"), "utf8");
const openapi = fs.readFileSync(path.join(__dirname, "../docs/openapi.yaml"), "utf8");
for (const [route, source, fields] of [
 ["/api/queue/bulk_remove", queue, ["preview_token"]],
 ["/api/queue/enqueue_bulk", queue, ["expand_collections", "partial"]],
 ["/api/backup/restore", settings, ["confirm_empty"]],
]) {
 const start = openapi.indexOf("  " + route + ":");
 assert.ok(start >= 0 && source.includes(route), route);
 const end = openapi.indexOf("\n  /api/", start + 2);
 const contract = openapi.slice(start, end < 0 ? undefined : end);
 for (const name of fields) {
  assert.ok(contract.includes(name) && source.includes(name), route + " " + name);
 }
}
const workflows = fs.readFileSync(path.join(root, "views/workflows.js"), "utf8");
const store = fs.readFileSync(path.join(root, "store.js"), "utf8");
const fake = (tag, cls, text = "") => ({
 tag, cls, textContent: text, children: [], events: {}, disabled: false,
 append(...children) { this.children.push(...children); },
 replaceChildren(...children) { this.children = children; },
 setAttribute() {},
 addEventListener(type, handler) { this.events[type] = handler; },
});
const requests = [];
const privacy = { dashboard_hide_filenames: true };
const env = vm.createContext({
 el: fake, btn: (text, click, cls) => Object.assign(fake("button", cls, text), {click}),
 AbortController, DASHBOARD_PRIVACY: privacy,
 req: (endpoint, body, signal) => new Promise((resolve, reject) => {
  requests.push({endpoint, body, signal, resolve, reject});
 }),
});
vm.runInContext(workflows.slice(workflows.indexOf("async function openWorkflowSimulator("), workflows.indexOf("\nexport {")), env);
vm.runInContext(store.slice(store.indexOf("const GROUPS ="), store.indexOf("const PREVIEW_SOURCE_SETTINGS ="))+"\nthis.groups=GROUPS;",env);
const media = env.groups.find(g => g.id === "media_os");
assert.equal(media.keys.length, 17);
for (const key of ["wrapped_report_enabled", "workflow_engine_enabled", "alerts_hub_enabled", "rbac_enabled", "telegram_webapp_enabled", "studio_auto_sub_mode"]) {
 assert.ok(media.keys.includes(key), `Missing Media OS setting ${key}`);
}
assert.equal(new Set(media.keys).size, media.keys.length);
assert.ok(env.groups.filter(g => g.id !== "media_os").every(g => g.keys.every(k => !media.keys.includes(k))));
function descendants(node) {
 return [node, ...node.children.flatMap(descendants)];
}
const jobs = [
 { id: "fj-a", origin: "https://media.example", name: "private-title-a", store: "failed_jobs", allowlisted: true },
 { id: "fj-b", origin: "https://media.example", name: "private-title-b", store: "failed_jobs", allowlisted: true },
 { id: "q-c", origin: "https://other.example", name: "private-title-c", store: "quarantine", allowlisted: false },
 { id: "q-d", origin: "", name: "private-title-d", store: "quarantine", allowlisted: false }
];
async function verifySourceAccessPanel(settings) {
 const calls = [];
 const context = vm.createContext({
  el: fake,
  btn: (label, click, cls) => Object.assign(fake("button", cls, label), {click}),
  field: (label, control) => { const node = fake("label", "", label); node.append(control); return node; },
  DASHBOARD_PRIVACY: {dashboard_hide_filenames: true},
  req: async (route, body) => {
   calls.push({route, body});
   if (route === "/api/settings/source-access") return {legacy_cookie_file:"not_configured"};
   if (route === "/api/settings/source-sessions") return context.snapshot;
   throw Error("Unexpected mutation: " + route);
  },
 });
 const start = settings.indexOf("function sourceAccessSummary(");
 vm.runInContext(settings.slice(start >= 0 ? start : settings.indexOf("async function sourceAccessPanel("), settings.indexOf("\nfunction renderSettings(")), context);
 const view = async (enabled, jobRows, sessions = []) => {
  context.snapshot = {enabled, status: "unauthorized_source", blocked_jobs: jobRows, sessions,
    max_profile_bytes:32768, max_ttl_seconds:3600, allowlisted_origins:enabled ? ["https://media.example"] : []};
  const nodes = descendants(await context.sourceAccessPanel());
  return {nodes, text: nodes.map(n => n.textContent).join("\n")};
 };
 let r = await view(false, [...jobs, null]);
 assert.match(r.text, /Not configured/);
 assert.match(r.text, /4 blocked job\(s\) across 3 origin group\(s\)/);
 assert.match(r.text, /https:\/\/media\.example\n2 blocked\nNot allowlisted/);
 assert.match(r.text, /Unsupported or missing HTTPS origin\n1 blocked/);
 assert.ok(!r.text.includes("private-title"));
 assert.equal(r.nodes.filter(n => n.tag === "input" || n.tag === "button").length, 0);
 r = await view(true, jobs, [{session_id:"bounded-test-session",origin:"https://media.example",job_id:"fj-a",status:"authorized_supported_session"}]);
 assert.match(r.text, /2 eligible for owner review/);
 assert.ok(!r.text.includes("private-title"));
 assert.equal(r.nodes.filter(n => n.textContent === "File name hidden").length, 4);
 assert.equal(r.nodes.filter(n => n.textContent === "Authorize selected job").length, 1);
 assert.equal(r.nodes.filter(n => n.textContent === "Replay selected job").length, 1);
 assert.equal(r.nodes.filter(n => n.textContent === "Revoke").length, 1);
 r = await view(false, []);
 assert.match(r.text, /0 blocked job\(s\) across 0 origin group\(s\)/);
 assert.equal(calls.length, 6);
 assert.ok(calls.every(c => c.body === undefined));
 console.log("Source Access: disabled read-only origin grouping, enabled controls, privacy, empty state, no mutation PASS");
}
(async () => {
 await verifySourceAccessPanel(settings);
 const dialog = fake("dialog");
 const card = await env.openWorkflowSimulator(dialog);
 const [,select,button,status,results] = card.children;
 select.value = "history";
 const pending = button.click();
 await button.click();
 assert.equal(requests.length, 1);
 assert.equal(requests[0].endpoint, "/api/workflows/dry_run");
 assert.equal(requests[0].body.source, "history");
 assert.equal(button.disabled, true);
 assert.equal(select.disabled, true);
 requests[0].resolve({matched_count:25,total_items:50,matches:Array.from({length:25},()=>({name:"Example clip",matched_workflows:["rule-1"]}))});
 await pending;
 assert.equal(button.disabled, false);
 assert.equal(select.disabled, false);
 assert.equal(results.children.length, 20);
 assert.match(status.textContent, /25 of 50 history.*first 20/);
 assert.ok(results.children.every(r => r.textContent === "File name hidden → rule-1"));
 privacy.dashboard_hide_filenames = false;
 select.value = "queue";
 const again = button.click();
 assert.equal(requests[1].body.source,"queue");
 requests[1].reject(new Error("Temporary failure"));
 await again;
 assert.equal(status.textContent,"Temporary failure");
 assert.equal(button.disabled,false);
 const last = button.click();
 dialog.events.close();
 assert.equal(requests[2].signal.aborted,true);
 requests[2].resolve({matched_count:1,total_items:1,matches:[{name:"Stale result",matched_workflows:[]}]});
 await last;
 assert.equal(results.children.length,0);
 console.log("Media OS settings and simulator: duplicate gating, source, result cap, privacy, failure and close tested");
})().catch(e => {console.error(e); process.exitCode=1;});
