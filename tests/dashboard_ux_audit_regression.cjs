"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = file => fs.readFileSync(path.join(__dirname, "../bot/web", file), "utf8");
const moduleBody = file => source(file).replace(/^(?:import|export) .*$/gm, "");

function node() {
 return {
  dataset: {}, children: [],
  setAttribute(key, value) { this[key] = value; },
  add(option) {
   this.children.push(option);
   if (!this.value) { this.value = option.value; this.selectedOptions = [option]; }
  },
  append(...items) { this.children.push(...items); },
  replaceChildren(...items) { this.children = items; },
 };
}

async function bulkReview() {
 const S = {qSearch:"initial",qStage:"waiting",qHost:"origin.test"};
 const toolbar = {bar:node()};
 let resolveReview, reviewBody, confirmation, committed;
 const env = vm.createContext({
  S, DASHBOARD_PRIVACY:{}, el:node,
  Option:class { constructor(text,value) { this.text=text; this.value=value; } },
  btn:(label, click) => ({label,click}),
  req:(_, payload) => { reviewBody = structuredClone(payload); return new Promise(r => { resolveReview = r; }); },
  confirmDialog:options => { confirmation=options; return true; },
  mutate:(_, body) => { committed = structuredClone(body); },
 });
 vm.runInContext(moduleBody("js/views/queue_controls.js") + "\nthis.controls=queueControls;this.selected=selected;",env);
 const row = {id:"chosen",active:false};
 env.controls(toolbar, {revision:7, items:[row], presets:[], queue_total:1});
 const group = toolbar.controls;
 const action = group.children.find(n => n["aria-label"] === "Bulk action");
 const review = group.children.find(n => n.label === "Review");
 env.selected.add("chosen");
 const promise = review.click();
 assert.equal(action.disabled,true);
 env.controls(toolbar, {revision:8, items:[row], presets:[], queue_total:1});
 assert.equal(env.selected.has("chosen"),true);
 action.value = "pause";
 action.selectedOptions = [{text:"Pause jobs"}];
 S.qSearch = "later";
 resolveReview({count:1, review:"ticket"});
 await promise;
 assert.equal(confirmation.title,"Move to front");
 assert.deepEqual(reviewBody,{action:"top",revision:7,filters:{},priority:undefined,ids:["chosen"]});
 assert.deepEqual(committed,{review:"ticket"});
 assert.equal(action.disabled,false);
}

function telegramThemeAndPrivacy() {
 const styles = new Map();
 const root = {dataset:{},style:{setProperty:(k,v)=>styles.set(k,v),removeProperty:k=>styles.delete(k)}};
 const events = new Map();
 const wa = {colorScheme:"light",themeParams:{bg_color:"#fff",text_color:"#123456",
  button_color:"#234567",button_text_color:"#ffffff",section_bg_color:"#eeeeee"},
 viewportStableHeight:572,onEvent:(k,v)=>events.set(k,v)};
 const env = vm.createContext({window:{Telegram:{WebApp:wa}},document:{documentElement:root}});
 vm.runInContext(moduleBody("js/store.js") + "\nthis.apply=syncTelegramTheme;this.clear=clearTelegramTheme;this.project=dashboardPrivacyProjection;",env);
 assert.ok(env.apply());
 assert.equal(root.dataset.theme,"light");
 assert.equal(styles.get("--ink"),"#123456");
 assert.equal(styles.get("--accent-ink"),"#ffffff");
 assert.match(styles.get("--surface-top"),/color-mix/);
 wa.colorScheme="dark";
 wa.themeParams={bg_color:"#121212",text_color:"#fefefe",button_text_color:"#222222"};
 events.get("themeChanged")();
 assert.equal(root.dataset.theme,"dark");
 assert.equal(styles.get("--ink"),"#fefefe");
 assert.equal(styles.has("--accent"),false);
 root.dataset.telegramTheme="manual";
 env.clear();
 events.get("viewportChanged")();
 assert.equal(styles.has("--ink"),false);
 assert.equal(styles.get("--tg-viewport-height"),"572px");

 const privateView = env.project("/api/queue?page=1", {hosts:["private.test"],items:[
  {name:"neutral",title:"secret title",host:"private.test",source_host:"private.test"},
 ]}, {dashboard_hide_filenames:true});
 assert.equal("hosts" in privateView,false);
 assert.equal(privateView.items[0].source_host,null);
 assert.equal(privateView.items[0].host,null);
 assert.equal(privateView.items[0].title,"File name hidden");
}

async function refreshGuards() {
 const refreshes = [];
 const api = source("js/api.js");
 const env = vm.createContext({
  req:async () => { throw Object.assign(new Error("failure"),{status:409}); },
  refresh:(...args)=>refreshes.push(args),
 });
 vm.runInContext(api.slice(api.indexOf("async function mutate("),api.indexOf("// Chrome & Nav")) + "\nthis.call=mutate;",env);
 await assert.rejects(env.call("/api/queue/remove"), /refreshed/);
 assert.deepEqual(refreshes,[[false,true]]);

 const router = source("js/router.js");
 const observed = [];
 const S = {pollMs:5000,view:"overview",sseOverviewVersion:0,overviewSampleStarted:20};
 class EventSource {
  constructor(){this.handlers={};}
  addEventListener(key, handler){this.handlers[key]=handler;}
 }
 const stream = vm.createContext({
  S, EventSource, document:{hidden:false}, performance:{now:()=>1},
  dashboardPrivacyProjection:(_,value)=>value, renderOverview:ov=>observed.push(ov.sample_started),
  restoreNavigationScroll(){}, $:()=>null,
 });
 vm.runInContext(router.slice(router.indexOf("function closeSSE("),router.indexOf("function hasFreshStreamOverview("))+"\nconnectSSE();",stream);
 S.es.handlers.overview({data:JSON.stringify({sample_started:19})});
 S.es.handlers.overview({data:JSON.stringify({sample_started:21})});
 assert.deepEqual(observed,[21]);
}

(async () => {
 await bulkReview();
 telegramThemeAndPrivacy();
 await refreshGuards();
})().catch(error => { console.error(error); process.exitCode = 1; });
