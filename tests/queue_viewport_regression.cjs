"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const shell = new Map();
let scrollY = 0, narrow = true, createdRows = 0, createdOptions = 0;
const viewport = { width: 390, header: 32, tableTop: 170, rowHeight: 46 };
class Element {
 constructor(tag, cls = "", text = "") {
  if (tag === "tr") createdRows++;
  Object.assign(this, { tag, className: cls, textContent: text, children: [], parent: null,
   dataset: {}, events: {}, value: "", scrollLeft: 0 });
  this.classList = { add: (name) => { this.className += " " + name; } };
 }
 get firstElementChild() { return this.children[0]; }
 get parentNode() { return this.parent; }
 get childElementCount() { return this.children.length; }
 get rows() { return this.children; }
 setAttribute(key,value) { this[key]=value; }
 focus() { this.focusCalls=(this.focusCalls||0)+1; vars.document.activeElement = this; }
 setSelectionRange(start,end,direction="none") { this.selectionStart=start; this.selectionEnd=end; this.selectionDirection=direction; }
 querySelectorAll(selector) { return walk(this).slice(1).filter(n=>n.matches(selector)); }
 add(option) { this.append(option); }
 addEventListener(name, callback) { this.events[name] = callback; }
 click() { if (!this.disabled) return this.events.click?.(); }
 append(...nodes) { for (const node of nodes) { node.parent = this; this.children.push(node); } }
 insertBefore(node, sibling) {
  assert.ok(sibling === null || this.children.includes(sibling));
  if (node === sibling) return;
  if (node.parent) node.remove();
  node.parent = this;
  this.children.splice(sibling === null ? this.children.length : this.children.indexOf(sibling), 0, node);
 }
 prepend(...nodes) { for (const node of nodes) node.parent = this; this.children.unshift(...nodes); }
 replaceChildren(...nodes) { for (const node of this.children) node.parent = null; this.children = []; this.append(...nodes); }
 remove() { this.parent.children = this.parent.children.filter(node => node !== this); this.parent = null; }
 querySelector(selector) {
  if (selector.startsWith(":scope > ")) return this.children.find(node => node.matches(selector.slice(9))) || null;
  return walk(this).slice(1).find(node => node.matches(selector)) || null;
 }
 matches(selector) {
  if (selector.startsWith(".")) return this.className.split(" ").includes(selector.slice(1));
  if (selector.startsWith("[data-role=")) return selector === `[data-role="${this.dataset.role}"]`;
  return this.tag === selector;
 }
 getBoundingClientRect() {
  const top = this.tag === "tr"
   ? viewport.tableTop + viewport.rowHeight * this.parent.rows.indexOf(this) - scrollY
   : viewport.tableTop - scrollY;
  const height = this.tag === "tr" ? viewport.rowHeight : viewport.rowHeight * (this.querySelector("tbody")?.rows.length || 0);
  return { top, bottom: top + height, width: viewport.width };
 }
}
const walk = (node) => [node, ...node.children.flatMap(walk)];
const el = (...args) => new Element(...args);
const $ = (id) => {
 if (!shell.has(id)) shell.set(id, el("div"));
 return shell.get(id);
};
const btn = (label, fn, cls) => {
 const n = el("button", cls, label);
 n.click = fn;
 return n;
};
let mutation, notice;
const vars = {
 $, el, btn, S: {qSearch:"",qAddOpen:false,qLayout:"auto"}, fmtBytes:String, fmtDur:String,
 document: {activeElement: null, querySelector: () => ({getBoundingClientRect: () => ({bottom: viewport.header})})},
 window: {matchMedia:()=>({matches:narrow}),scrollX:0, get scrollY(){ return scrollY; }, scrollTo({top}){scrollY = top;}},
 choices: (options, current) => {
  const choice = el("select"); choice.value = current;
  for (const [value, label] of options) choice.append(Object.assign(el("option", "", label), {value}));
  return choice;
 },
 toast: (message) => { notice = message; },
 FormData: class { constructor() { this.body = {}; } append(k, v) { this.body[k] = v; } },
 makeTable: (_headers, rows) => {
  const wrapper = el("div","table-wrap"), table = el("table"), tbody = el("tbody");
  tbody.append(...rows); table.append(tbody); wrapper.append(table); return wrapper;
 },
 Option: function (label, value) { createdOptions++;return Object.assign(el("option","",label), {value}); },
 mutate: (...args) => { mutation = args; return Promise.resolve({}); },
};
const code = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const start = code.includes(" function queueViewport(") ? code.indexOf(" function queueViewport(") : code.indexOf(" function renderQueue(");
vm.createContext(vars);
vm.runInContext(code.slice(code.indexOf(" const DASHBOARD_PRIVACY_SETTINGS ="), code.indexOf(" // HTTP Client")), vars);
if(code.includes(" function queuePresetOptions(")) vm.runInContext(code.slice(code.indexOf(" function queuePresetOptions("),code.indexOf(" function choices(")),vars);
vm.runInContext(code.slice(code.indexOf(' let selectedJob ='), code.indexOf(" async function sessions(")) +
 code.slice(start, code.indexOf(" function renderPresets(")) + "\nthis.draw = renderQueue;", vars);

(async () => {
const items = Array.from({length:40}, (_, idx) => ({ id:`id${idx}`, name:`Episode ${idx}`, preset:"HEVC" }));
const data = { items, presets:["HEVC"], revision:"old" };
const table = () => $("view-root").querySelector(".table-wrap");
const rows = () => table().querySelector("tbody").rows;
vars.draw(data);
const previous = table();
const cacheItems=items.map((it,i)=>i===2?{...it,cached_bytes:40}:it);
vars.draw({...data,items:cacheItems,revision:"cache-ready"});
assert.ok(walk(rows()[2]).some(n=>n.textContent==="Cached · 40"));
vars.draw(data);
assert.ok(!walk(rows()[2]).some(n=>n.textContent==="Cached · 40"),"claiming cache removes the badge");
const composingSearch = $("view-root").querySelector('[data-role="q-search"]');
composingSearch.focus();
composingSearch.value = "typing";
composingSearch.setSelectionRange(0, 6);
const findControl = (label) => {
 const nodes = walk($("view-root"));
 const named = nodes.find(n => n["aria-label"] === label);
 if (named) return named;
 const zone = nodes.find(n => n.className.includes("drop-zone"));
 return zone?.children.find(n => label === "Upload a subtitle or torrent file" ? n.type === "file" : n.tag === "select");
};
const picker = findControl("Upload a subtitle or torrent file");
const pending = findControl("Pending job for subtitles");
assert.ok(picker && pending);
pending.value = "id13";
pending.onchange();
const file = {name:"captions.srt",size:100};
picker.files = [file];
assert.equal(previous.dataset.queueLayout,"cards","auto layout chooses cards at phone width");
const switcher = walk($("view-root")).find(n => n["aria-label"] === "Queue layout");
switcher.value = "table";
switcher.events.change();
assert.equal(previous.dataset.queueLayout,"table");
assert.equal(table(),previous,"changing view must keep queue controls and rows");
const anchor = rows()[13];
scrollY = anchor.getBoundingClientRect().top - 21;
const top = anchor.getBoundingClientRect().top;
previous.scrollLeft = 122;
vars.draw(data);
assert.equal(table().scrollLeft,122,"unchanged refresh must preserve horizontal swipe");
assert.equal(table(),previous,"unchanged refresh must not remount the scroll container");
assert.equal(table().dataset.queueLayout,"table","manual layout must survive refresh");
switcher.value = "cards";
switcher.events.change();
assert.equal(table().dataset.queueLayout,"cards");
assert.equal(table().scrollLeft,0,"cards should not retain a table swipe");
vars.draw(data);
switcher.value = "table";
switcher.events.change();
assert.equal(table().scrollLeft,122,"switching back to table restores the previous swipe after cards refresh");
assert.equal(rows()[13],anchor,"unchanged refresh must not rebuild identical rows");
assert.equal($("view-root").querySelector('[data-role="q-search"]'),composingSearch,"refresh must not replace the search input during text composition");
assert.equal(vars.document.activeElement,composingSearch);
assert.equal(composingSearch.value,"typing");
assert.equal(composingSearch.selectionEnd,6);

// A queue revision can advance without changing the rows currently visible.
// Keep a native select open and refresh the optimistic revision for its row.
const originalPreset = walk(anchor).find(n=>n["aria-label"] === "Preset for Episode 13");
const staleTop = walk(anchor).find(n=>n.textContent === "Top");
originalPreset.focus();
const previousRowCount = createdRows;
vars.draw({...data,revision:"revision-only"});
assert.equal(rows()[13],anchor,"a revision-only update must not rebuild visible rows");
assert.equal(walk(rows()[13]).find(n=>n["aria-label"] === "Preset for Episode 13"),originalPreset);
assert.equal(createdRows,previousRowCount);
staleTop.click();
assert.equal(mutation[1].revision,"revision-only","retained controls use the latest unchanged-row revision");
originalPreset.value = "";
await originalPreset.events.change();
assert.equal(mutation[0],"/api/queue/preset");
assert.equal(mutation[1].id,"id13");
assert.equal(mutation[1].revision,"revision-only","an open native preset selector uses the latest revision");

// Cache availability and media classification can change on the very row
// whose native mobile picker is open. Update the badges without replacing it.
const sameRowUpdate = items.map((it,index)=>index===13?{...it,cached_bytes:256,category:"animation",media_seconds:27,rename:"new target",target_size:"400M",source_kind:"website",source_host:"example.com"}:it);
const beforeSameUpdate = createdRows;
vars.draw({...data,items:sameRowUpdate,revision:"same-row-badges"});
assert.equal(rows()[13],anchor,"same-job cache/metadata refresh must not remount the row");
assert.equal(walk(rows()[13]).find(n=>n["aria-label"]==="Preset for Episode 13"),originalPreset);
assert.equal(vars.document.activeElement,originalPreset);
assert.equal(createdRows,beforeSameUpdate);
assert.ok(walk(anchor).some(n=>n.textContent==="Cached · 256"));
assert.ok(walk(anchor).some(n=>n.textContent==="animation"));
assert.ok(walk(anchor).some(n=>n.textContent==="27"));
assert.ok(walk(anchor).some(n=>n.textContent==="Website · example.com"));
assert.ok(walk(anchor).some(n=>n.className.includes("queue-source-web")));

await originalPreset.events.change();
assert.equal(mutation[1].revision,"same-row-badges");
const configureBefore = vars.configureJob;
let currentConfig;
vars.configureJob = (item,snapshot)=>{currentConfig={item,snapshot};};
walk(anchor).find(n=>n.textContent==="Configure").click();
assert.equal(currentConfig.item.rename,"new target");
assert.equal(currentConfig.item.target_size,"400M");
assert.equal(currentConfig.snapshot.revision,"same-row-badges");
vars.configureJob = configureBefore;

// An unrelated row's metadata can change during a mobile preset selection.
const otherRow = rows()[1];
const beforeUnrelated = createdRows;
const changedItems = items.map((it, index) => index === 1 ? {...it, size_bytes: 1024} : it);
vars.draw({...data, items: changedItems, revision: "unrelated"});
assert.equal(rows()[1], otherRow, "read-only metadata updates retain unrelated row controls too");
assert.equal(createdRows, beforeUnrelated, "metadata changes should not create any rows");
assert.ok(walk(otherRow).some(n=>n.textContent==="1024"));
assert.equal(rows()[13], anchor, "unrelated updates must keep the open preset row mounted");
assert.equal(walk(rows()[13]).find(n=>n["aria-label"] === "Preset for Episode 13"), originalPreset);
await originalPreset.events.change();
assert.equal(mutation[1].revision, "unrelated", "retained selector still uses the current optimistic revision");

// Protection is different from read-only badges: controls must be replaced
// when the job becomes active, and never remain actionable in the old row.
const protectedItems = changedItems.map((it,index)=>index===1?{...it,active:true,stage:"download"}:it);
vars.draw({...data,items:protectedItems,revision:"protected"});
const protectedRow=rows()[1];
assert.notEqual(protectedRow,otherRow);
assert.ok(walk(protectedRow).some(n=>n.textContent==="Protected"));
assert.ok(!walk(protectedRow).some(n=>n.textContent==="Remove"));
const encodingItems = protectedItems.map((it,index)=>index===1?{...it,stage:"encode"}:it);
vars.draw({...data,items:encodingItems,revision:"encoding"});
assert.equal(rows()[1],protectedRow,"protected stage updates can keep the read-only row");
assert.ok(walk(protectedRow).some(n=>n.textContent==="Encoding"));
vars.draw({...data,items:changedItems,revision:"unrelated"});

const newItems = [{id:"inserted",name:"New arrival"}, ...changedItems]
 .map((it, idx) => ({...it,position:idx + 1}));
const beforeInsertion = createdRows;
vars.draw({...data,items:newItems,revision:"new"});
assert.equal(createdRows, beforeInsertion + 1, "inserting a head job should create only its new row");
assert.equal(rows()[14], anchor, "renumbering must keep the existing job and its native controls mounted");
assert.equal(walk(rows()[14]).find(n => n.className.includes("queue-position")).textContent, "#15");
assert.equal(table(),previous,"changed refresh must retain the scroll container");
assert.equal(table().scrollLeft,122,"changed refresh must preserve horizontal swipe");
assert.equal(rows()[14].dataset.queueJob,"id13");
assert.equal(rows()[14].getBoundingClientRect().top,top,"same job must remain at the same vertical offset");
staleTop.click();
assert.equal(mutation[1].revision,"new","renumbered retained controls must use the latest revision");
walk(rows()[14]).find(n => n.textContent === "Top").click();
assert.equal(mutation[1].revision,"new","kept table must use current revision in actions");

// When a top-visible job finishes along with earlier jobs, preserve the
// nearest surviving old neighbor instead of jumping far down the queue.
const neighborRow = id => rows().find(row => row.dataset.queueJob === id);
scrollY += neighborRow("id13").getBoundingClientRect().top - 21;
const removedAnchorTop = neighborRow("id13").getBoundingClientRect().top;
const removed = new Set(["inserted", ...Array.from({length:11}, (_,i)=>"id"+i), "id13"]);
vars.draw({...data,items:newItems.filter(it=>!removed.has(it.id)),revision:"removed-anchor"});
assert.equal(neighborRow("id14").getBoundingClientRect().top,removedAnchorTop,
 "when visible job disappears, preserve the following surviving job despite removals above it");
assert.equal(table().scrollLeft,122);
vars.draw({...data,items:newItems,revision:"new"});
scrollY += neighborRow("id15").getBoundingClientRect().top - 21;
vars.draw({...data,items:newItems.slice(0,16),revision:"removed-tail"});
assert.equal(neighborRow("id14").getBoundingClientRect().top,21,
 "when there is no surviving following job, preserve the nearest preceding job");
vars.draw({...data,items:newItems,revision:"new"});
pending.value = "id13";
pending.onchange();
const search = $("view-root").querySelector('[data-role="q-search"]');
search.value = "New arrival";
search.events.input();
assert.equal(rows().length,1);
assert.ok(walk($("view-root")).some(n=>n.textContent==="1 of 41 jobs"),"show matching and total queue jobs");
assert.equal(rows()[0].dataset.queueJob,"inserted","stable search must filter the latest response");
assert.equal(vars.queuePresetOptions(["HEVC"],"hevc").value,"HEVC");
assert.equal(vars.queuePresetOptions(["HEVC"],"hevc").unavailable,false);
assert.equal(table().scrollLeft,122,"filtering must not reset horizontal scroll");
// A temporary empty filter unmounts the table; returning to a matching
// result should still preserve horizontal swiping in mobile table mode.
search.value="no such matching job";search.events.input();
assert.equal(table(),null);
vars.draw({...data,items:newItems,revision:"still-no-match"});
assert.equal(table(),null);
search.value="New arrival";search.events.input();
assert.equal(rows().length,1);
assert.equal(table().scrollLeft,122,"an empty filter must not discard the remembered table position");
vars.S.qSearch = "";
vars.S.qLayout = "auto";
narrow = false;
vars.draw({...data,items:newItems,revision:"new"});
assert.equal(table().dataset.queueLayout,"table","auto layout uses the full table on wider screens");
narrow = true;
vars.draw({...data,items:newItems,revision:"new"});
assert.equal(table().dataset.queueLayout,"cards","auto layout responds after narrowing");

 assert.equal(findControl("Upload a subtitle or torrent file"),picker,"poll must not remount the phone file picker");
 assert.equal(findControl("Pending job for subtitles").value,"id13");
 await picker.onchange();
 assert.equal(mutation[0],"/api/queue/upload_aux");
 assert.equal(mutation[1].body.revision,"new","file selected before refresh must use the new queue revision");
 assert.equal(mutation[1].body.file,file);
 assert.equal(mutation[1].body.job_id,"id13");
 const beforeEmpty = scrollY;
 vars.draw({...data,items:[],revision:"empty"});
 assert.equal(table(),null);
 assert.equal(scrollY,beforeEmpty,"transition to empty queue must not resurrect an anchor");
 assert.equal(findControl("Upload a subtitle or torrent file"),picker);
 assert.equal(findControl("Pending job for subtitles").value,"");
 await picker.onchange();
 assert.match(notice,/Select a pending job/);
 assert.equal(mutation[1].body.job_id,"id13","removed job must not receive another upload");
 // A direct-URL request may be slow, including yt-dlp intake. A refresh
 // must not enable a second submission or destroy the draft on failure.
 vars.S.view = "queue";
 vars.S.qAddOpen = true;
 vars.S.qDraft = {url:"https://example.invalid/first.mkv",rename:"first",preset:"HEVC"};
 vars.field = (label, input) => { const f=el("div","field"); f.append(el("label","",label),input); return f; };
 vars.schedulePoll = () => {};
 let requests = [], complete, fail;
 const probeTimers = new Map();
 let nextTimer = 0;
 vars.AbortController = AbortController;
 vars.setTimeout = (fn,ms) => { const id=++nextTimer; probeTimers.set(id,{fn,ms}); return id; };
 vars.clearTimeout = id => probeTimers.delete(id);
 vars.req = (path, payload, signal) => { requests.push({path,payload,signal}); return new Promise((resolve,reject)=>{complete=resolve;fail=reject;}); };
 vars.refresh = async () => vars.draw({...data,items:newItems,revision:"submitted"});
 vars.draw(data);
 const findButton = label => walk($("view-root")).find(n=>n.tag==="button"&&n.textContent===label);
 const urlField = () => $("view-root").querySelector('[data-role="q-url"]');
 // Tab-return refresh must preserve both ends of an in-progress edit, and
 // must not strand mobile focus on a detached ladder/target field.
 const originalUrlField=urlField();
 originalUrlField.focus();
 originalUrlField.setSelectionRange(8, 16, "backward");
 const beforeFocus=originalUrlField.focusCalls;
 vars.draw({...data,revision:"editing-url"});
 assert.equal(urlField(),originalUrlField,"mobile URL editing must keep the native input mounted");
 assert.equal(originalUrlField.focusCalls,beforeFocus,"a refresh must not refocus a composing input");
 assert.equal(vars.document.activeElement,urlField());
 assert.equal(urlField().selectionStart,8);
 assert.equal(urlField().selectionEnd,16,"refresh must preserve the selected text, not collapse it");
 assert.equal(urlField().selectionDirection,"backward");
 for (const [placeholder, value, key] of [["720p,480p","1080p,720p","ladder"],["150MB","250MB","target_size"]]) {
  const findField=()=>walk($("view-root")).find(n=>n.placeholder===placeholder);
  const before=findField();
  before.value=value; before.oninput(); before.focus(); before.setSelectionRange(0,2);
  vars.draw({...data,revision:"editing-" + key});
  const after=findField();
  assert.equal(after,before,"mobile "+key+" editor remains mounted during refresh");
  assert.equal(after.value,value);
  assert.equal(vars.document.activeElement,after,"focus must follow the mounted "+key+" editor");
  assert.equal(after.selectionEnd,2);
  after.value=""; after.oninput();
 }
 const presetField=()=>$("view-root").querySelector('[data-role="q-preset"]');
 const oldPresetField=presetField();
 oldPresetField.focus();
 vars.draw({...data,revision:"editing-preset"});
 assert.equal(presetField(),oldPresetField,"the native preset popup must not remount");
 assert.equal(vars.document.activeElement,presetField());
 assert.equal(presetField().value,"HEVC");
 assert.equal($("view-root").querySelector('[data-role="q-extractor"]'),null,"manual Download method dropdown must be removed");
 const limitField=()=>$("view-root").querySelector('[data-role="q-limit"]');
 const oldLimit=limitField();
 oldLimit.value="all"; oldLimit.events.input(); oldLimit.focus();
 vars.draw({...data,revision:"editing-limit"});
 assert.equal(limitField(),oldLimit,"item limit input remains mounted");
 assert.equal(vars.document.activeElement,limitField());
 assert.equal(limitField().value,"all");
 limitField().value=""; limitField().events.input();
 const beforeCatalogChange=presetField();
 vars.draw({...data,presets:["AV1"],revision:"preset-deleted"});
 assert.notEqual(presetField(),beforeCatalogChange,"actual catalog changes must refresh native options");
 assert.equal(presetField().value,"HEVC","deleted draft preset stays visible, not silently reset");
 assert.ok(walk(presetField()).some(n=>n.textContent==="Unavailable preset · HEVC"));
 vars.draw({...data,revision:"preset-restored"});
 assert.equal(presetField().value,"HEVC");
 // A tab return can refresh Queue while Probe First is awaiting metadata.
 const resultPanel = () => $("view-root").querySelector(".probe-result");
 const inspection = name => ({video:{resolution:name,codec:"h264",hdr_label:"SDR"},
  duration:30,audio:[],subtitles:[],chapters:{count:0},
  recommendation:{preset:"HEVC",reason:"Matched"}});
 const firstProbe = findButton("Probe First").click();
 const oldProbePanel=resultPanel();
 vars.draw({...data,items:newItems,revision:"probe-refresh"});
 assert.equal(resultPanel(),oldProbePanel,"pending probe remains on the same live form");
 complete({inspection:inspection("1920x1080")});
 await firstProbe;
 assert.match(resultPanel().children[0]?.textContent || "",/1920x1080/,
  "a result received after refresh must appear in the mounted form");
 vars.draw({...data,items:newItems,revision:"probe-next-refresh"});
 assert.match(resultPanel().children[0]?.textContent || "",/1920x1080/,
  "a subsequent refresh must retain the result for the same URL");
 const oldProbe = findButton("Probe First").click();
 const oldResolve = complete;
 const pendingProbe = findButton("Probing…");
 assert.equal(pendingProbe.disabled,true);
 await pendingProbe.click();
 assert.equal(requests.length,2,"duplicate pending probe must not start a request");
 assert.equal(probeTimers.size,1,"pending read-only probe has a bounded lifetime");
 assert.equal([...probeTimers.values()][0].ms,60000);
 const supersededSignal = requests[1].signal;
 urlField().value = "https://example.invalid/new.mkv";
 urlField().events.input();
 assert.equal(resultPanel().children.length,0,"editing the URL must discard the old result");
 assert.equal(supersededSignal.aborted,true,"editing the URL cancels the previous read-only probe");
 const newProbe = findButton("Probe First").click();
 oldResolve({inspection:inspection("320x240")});
 await oldProbe;
 assert.equal(findButton("Probing…").disabled,true,"superseded request must not unlock a newer probe");
 assert.match(resultPanel().children[0]?.textContent || "",/Inspecting media/);
 complete({inspection:inspection("1280x720")});
 await newProbe;
 assert.match(resultPanel().children[0]?.textContent || "",/1280x720/,
  "out-of-order response must not overwrite metadata for the new URL");
 const failureProbe = findButton("Probe First").click();
 fail(new Error("probe failed"));
 await failureProbe;
 assert.match(notice,/probe failed/);
 assert.equal(findButton("Probe First").disabled,false,"failed probe can be retried");
 assert.equal(probeTimers.size,0);
 const hungProbe = findButton("Probe First").click();
 const timeoutSignal = requests.at(-1).signal;
 assert.equal(probeTimers.size,1);
 [...probeTimers.values()][0].fn();
 await hungProbe;
 assert.equal(timeoutSignal.aborted,true);
 assert.match(notice,/timed out/i);
 assert.equal(findButton("Probe First").disabled,false,"timeout allows retry of the same URL");
 assert.equal(probeTimers.size,0);
 const pendingDiscard = findButton("Probe First").click();
 const discardSignal = requests.at(-1).signal;
 findButton("Cancel").click();
 await pendingDiscard;
 assert.equal(discardSignal.aborted,true,"discarding draft cancels its probe");
 assert.equal(probeTimers.size,0);
 vars.S.qAddOpen=true;
 vars.S.qDraft={url:"https://example.invalid/first.mkv",rename:"first",preset:"HEVC"};
 vars.draw(data);
 urlField().value = "https://example.invalid/first.mkv";
 urlField().events.input();
 requests = [];
 const submit = findButton("Enqueue URL").click();
 assert.equal(urlField().disabled,true,"the draft must be locked while submission is pending");
 vars.draw({...data,items:newItems,revision:"during"});
 assert.equal(urlField().disabled,true,"a background refresh must not unlock pending submission");
 const second = findButton("Queuing…");
 assert.equal(second.disabled,true);
 await second.click();
 assert.equal(requests.length,1,"a pending submission must not send a duplicate request");
 fail(new Error("temporary failure"));
 await assert.rejects(submit,/temporary failure/);
 assert.equal(vars.S.qDraft.url,"https://example.invalid/first.mkv");
 assert.equal(urlField().disabled,false);
 assert.equal(urlField().value,"https://example.invalid/first.mkv");
 const retry = findButton("Enqueue URL").click();
 assert.equal(requests.length,2);
 assert.equal(requests[1].payload.rename,"first");
 complete({name:"first"});
 await retry;
 assert.equal(vars.S.qAddOpen,true,"a successful submission keeps Add Job open");
 assert.equal(vars.S.qDraft.url,"");
 assert.equal(urlField().value,"");
 assert.equal(urlField().disabled,false);
 assert.equal(vars.S.qDraft.rename,"");
 assert.equal(vars.S.qDraft.preset,"");
 assert.ok(findButton("Bulk URL preview"),"existing authorized direct-file list preview remains available");
 vars.draw({...data,items:newItems,revision:"after-success"});
 assert.equal(vars.S.qAddOpen,true,"polling does not hide the open form");
 assert.equal(urlField().value,"");
 urlField().value = "https://example.invalid/second.mkv";
 urlField().events.input();
 const next = findButton("Enqueue URL").click();
 assert.equal(requests.length,3,"the next explicit submission uses the same open panel");
 assert.equal(requests[2].payload.url,"https://example.invalid/second.mkv");
 assert.equal(requests[2].payload.rename,undefined,"completed job metadata is not carried forward");
 complete({name:"second"});
 await next;
 assert.equal(vars.S.qAddOpen,true);
 assert.equal(urlField().value,"");
 const hide = walk($("view-actions")).find(n=>n.textContent==="Hide Add Job");
 assert.ok(hide);
 hide.click();
 assert.equal(vars.S.qAddOpen,false);
 assert.equal(urlField(),null,"only an explicit hide closes the form");
 // Mixed bulk outcomes retain only unqueued, original input lines.
 vars.document.createTextNode = text => el("span", "", text);
 vars.S.qAddOpen = true;
 vars.S.qDraft = {url:"", preset:"", rename:"", bulkMode:true, bulkForce:true, bulkText:""};
 vars.draw(data);
 const bulkField = () => $( "view-root").querySelector('[data-role="q-bulk-urls"]');
 const collection = "https://example.invalid/course/playlist?signature=" + "x".repeat(250);
 const invalid = "not-a-url";
 bulkField().value = "# comment\nhttps://example.invalid/lesson.mp4\n" + collection + "\n" + invalid;
 bulkField().events.input();
 const bulkSubmit = findButton("Enqueue Bulk").click();
 assert.equal(bulkField().disabled,true);
 assert.equal(requests.at(-1).path,"/api/queue/enqueue_bulk");
 assert.equal(requests.at(-1).payload.force,true);
 assert.equal(requests.at(-1).payload.expand_collections,false);
 complete({total_submitted:3,enqueued:1,duplicates_skipped:0,collections_expanded:0,invalid_count:1,errors:[{index:2,url:invalid,reason:"Invalid URL"}],
  review_count:1,review:[{index:1,mode:"collection",partial:true,selected:1,remaining:{start:2,end:null},reason:"Selected 1 collection item"}]});
 await bulkSubmit;
 assert.equal(vars.S.qAddOpen,true);
 assert.equal(bulkField().value,collection+"\n"+invalid,"only unresolved lines are retained, without truncation");
 assert.match(notice,/1 need review/);
 assert.ok(walk($( "view-root")).some(n=>n.textContent.includes("Selected 1 collection item")));
 // Opt-in Expand collections sends expand_collections:true, disables while busy, and summarizes expanded collections.
 const expandCheckboxes = () => walk($("view-root")).filter(n=>n.tag==="input" && n.type==="checkbox");
 assert.equal(expandCheckboxes().length,2);
 const expandChk = expandCheckboxes()[1];
 assert.equal(expandChk.checked,false);
 expandChk.checked = true;
 expandChk.events.change();
 assert.equal(vars.S.qDraft.bulkExpandCollections,true);
 bulkField().value = "https://www.erome.com/a/one\nhttps://www.erome.com/a/two";
 bulkField().events.input();
 const bulkExpandSubmit = findButton("Enqueue Bulk").click();
 assert.equal(expandCheckboxes()[1].disabled,true);
 assert.equal(requests.at(-1).payload.expand_collections,true);
 complete({total_submitted:2,enqueued:5,duplicates_skipped:1,collections_expanded:2,invalid_count:0,errors:[],review_count:0,review:[]});
 await bulkExpandSubmit;
 assert.equal(expandCheckboxes()[1].disabled,false);
 assert.equal(bulkField().value,"");
 assert.match(notice,/Queued 5 \(2 collections\)/);
 findButton("Cancel").click();
 // Reusing a form must not keep its initial queue snapshot in Cancel.
 vars.S.qAddOpen=true;
 vars.S.qDraft={url:"https://example.invalid/cancel.mkv",rename:"",preset:""};
 vars.draw(data);
 const originalCancel=findButton("Cancel");
 vars.draw({...data,items:newItems,revision:"latest-before-cancel"});
 assert.equal(findButton("Cancel"),originalCancel);
 originalCancel.click();
 assert.equal(urlField(),null);
 assert.equal(rows().length,newItems.length,"Cancel keeps the latest queue snapshot");

 // The revision used for a destructive confirmation remains the one visible
 // when the user chose Remove, even if unchanged rows received a new revision.
 vars.draw({...data,items:newItems,revision:"before-confirm"});
 let confirm;
 vars.confirmDialog=()=>new Promise(resolve=>{confirm=resolve;});
 const remove=walk(rows()[14]).find(n=>n.textContent==="Remove").click();
 vars.draw({...data,items:newItems,revision:"while-confirm"});
 confirm(true);
 await remove;
 assert.equal(mutation[1].revision,"before-confirm");

 // Representative large queue: repeated revision-only responses need no new
 // native table rows (prior behavior built all 925 again on every response).
 const large=Array.from({length:925},(_,i)=>({id:"large"+i,name:"Episode "+i,preset:"HEVC",position:i+1,active:i===0}));
 vars.draw({...data,items:large,revision:"large0"});
 const count=createdRows;
 for(let i=1;i<=5;i++) vars.draw({...data,items:large,revision:"large"+i});
 assert.equal(createdRows,count,"revision-only updates must not allocate another 925 rows");
 const largeAnchor=rows()[500];
 const largePreset=walk(largeAnchor).find(n=>n.tag==="select");
 largePreset.focus();
 const completedHead=large.slice(1).map((it,i)=>({...it,position:i+1,active:i===0}));
 vars.draw({...data,items:completedHead,revision:"large-head-completed"});
 assert.equal(createdRows,count+1,"925-job queue head completion must create only the newly active row");
 assert.equal(rows()[499],largeAnchor);
 assert.equal(walk(largeAnchor).find(n=>n.tag==="select"),largePreset);
 assert.equal(vars.document.activeElement,largePreset);
 assert.equal(walk(largeAnchor).find(n=>n.className.includes("queue-position")).textContent,"#500");
 assert.ok(walk(rows()[0]).some(n=>n.textContent==="Protected"));
 assert.equal(walk(rows()[1]).find(n=>n.textContent==="Top").disabled,true);
 assert.equal(walk(rows()[2]).find(n=>n.textContent==="Top").disabled,false);
 assert.equal(walk(rows().at(-1)).find(n=>n.textContent==="↓").disabled,true);
 // A large preset catalog is shared by every row. Serializing the whole
 // catalog in each row key wastes allocations on a metadata-only refresh.
 const catalog = ["HEVC", ...Array.from({length:25}, (_,i)=>"Preset "+i)];
 let catalogSerializations = 0;
 vars.JSON = {
  parse: JSON.parse,
  stringify(value,...args) {
   if (value === catalog || (Array.isArray(value) && value[0] === catalog)) catalogSerializations++;
   return JSON.stringify(value,...args);
  },
 };
 vars.draw({...data,items:large,presets:catalog,revision:"catalog-start"});
 const catalogRow=rows()[500], nativePreset=walk(catalogRow).find(n=>n.tag==="select");
 const catalogRows=createdRows;
 catalogSerializations=0;
 const catalogUpdate=large.map((it,i)=>i===501?{...it,cached_bytes:64}:it);
 vars.draw({...data,items:catalogUpdate,presets:catalog,revision:"catalog-badge"});
 assert.equal(rows()[500],catalogRow,"metadata updates retain rows with an unchanged preset catalog");
 assert.equal(walk(rows()[500]).find(n=>n.tag==="select"),nativePreset);
 assert.equal(createdRows,catalogRows);
 assert.ok(catalogSerializations <= 3,"catalog must not be serialized once per visible queue row");
 const changedCatalog=[...catalog,"New preset"];
 vars.draw({...data,items:catalogUpdate,presets:changedCatalog,revision:"catalog-change"});
 assert.notEqual(rows()[500],catalogRow,"a changed catalog invalidates old row controls");
 assert.ok(walk(rows()[500]).find(n=>n.tag==="select").children.some(o=>o.value==="New preset"));
 delete vars.JSON;
 const missingPreset={id:"old",name:"Old job",preset:"gone"};
 vars.draw({items:[missingPreset],presets:["HEVC"],revision:"missing-preset"});
 const rowPreset=walk(rows()[0]).find(n=>n.tag==="select");
 assert.ok(rowPreset.children.some(o=>o.value==="gone"&&/unavailable/i.test(o.textContent)));
 assert.equal(rowPreset.value,"gone");
 vars.S.qAddOpen=true;
 vars.S.qDraft={url:"https://example.invalid/next.mkv",rename:"",preset:"gone"};
 vars.draw({items:[missingPreset],presets:["HEVC"],revision:"draft-missing"});
 assert.ok(presetField().children.some(o=>o.value==="gone"&&/unavailable/i.test(o.textContent)));
 assert.equal(presetField().value,"gone");
 const oldRequests=requests.length;
 await findButton("Enqueue URL").click();
 assert.equal(requests.length,oldRequests,"deleted preset cannot silently become default on enqueue");
 assert.match(notice,/unavailable/i);
 assert.equal(vars.S.qDraft.preset,"gone");

 // An earlier retry-delayed job can sit between protected pipeline slots.
 // Disabled controls must agree with the server's last protected boundary,
 // including when another job becomes active without changing this row.
 vars.S.qAddOpen=false;
 vars.S.qSearch="";
 const gap=Array.from({length:5},(_,i)=>({id:"gap"+i,name:"Gap "+i,preset:"HEVC",active:i===0||i===2}));
 vars.draw({...data,items:gap,revision:"protected-gap"});
 const ctl=(i,label)=>walk(rows()[i]).find(n=>n.textContent===label);
 assert.equal(ctl(1,"↓").disabled,true,"idle job before a protected slot cannot move into it");
 assert.equal(ctl(3,"↑").disabled,true,"first idle after the last protected slot cannot move up");
 assert.equal(ctl(3,"Top").disabled,true);
 assert.ok(!ctl(4,"↑").disabled,"ordinary pending jobs can still move up");
 const oldRow=rows()[3];
 vars.draw({...data,items:gap.map((r,i)=>i===2?{...r,active:false}:r),revision:"protected-released"});
 assert.equal(rows()[3],oldRow,"row buttons update in place when another job's protection ends");
 assert.ok(!ctl(3,"↑").disabled,"move becomes available once protection ends");
 const stages = ["reserved","download","encode","delivery","delivery_pending","queued",null];
 const staged = stages.map((stage,i)=>({id:"stage"+i,name:"Stage "+i,preset:"HEVC",stage,active:i!==5}));
 vars.draw({...data,items:staged,revision:"stages"});
 const labels=()=>rows().map(row=>row.querySelector(".queue-status").firstElementChild.textContent);
 assert.deepEqual(labels(),["Reserved","Downloading","Encoding","Delivering","Awaiting delivery","Queued","Active"]);
 assert.ok(ctl(0,"Protected"),"reserved item must stay protected");
 assert.ok(ctl(4,"Protected"),"pending delivery must stay protected");
 assert.ok(ctl(5,"Remove"),"queued item must stay editable");
 vars.draw({...data,items:staged.map((r,i)=>i===1?{...r,stage:"encode"}:r),revision:"stages"});
 assert.equal(labels()[1],"Encoding","worker stage changes update even without queue mutation");
 const stageFilter=walk($("view-root")).find(n=>n["aria-label"]==="Filter queue by stage");
 assert.ok(stageFilter,"provide a dedicated accessible stage filter");
 stageFilter.value="encode";
 stageFilter.events.change();
 assert.deepEqual(rows().map(r=>r.dataset.queueJob),["stage1","stage2"]);
 assert.ok(walk($("view-root")).some(n=>n.textContent==="2 of 7 jobs"));
 // Stage filters and name filters intersect, without changing actual queue positions.
 const nameFilter=$("view-root").querySelector('[data-role="q-search"]');
 assert.equal(nameFilter["aria-label"],"Filter queue by filename, preset, or category");
 nameFilter.value="Stage 2";nameFilter.events.input();
 assert.equal(rows().length,1);
 assert.equal(rows()[0].dataset.queueJob,"stage2");
 assert.equal(rows()[0].querySelector(".queue-position").textContent,"#3");
 vars.draw({...data,items:staged,revision:"live-update"});
 assert.equal(stageFilter.value,"encode","the filter survives a live refresh");
 assert.equal($("view-root").querySelector('[data-role="q-search"]'),nameFilter);
 assert.equal(rows()[0].dataset.queueJob,"stage2");
 nameFilter.value="";nameFilter.events.input();
 stageFilter.value="protected";stageFilter.events.change();
 assert.deepEqual(rows().map(r=>r.dataset.queueJob),["stage0","stage1","stage2","stage3","stage4","stage6"]);
 stageFilter.value="queued";stageFilter.events.change();
 assert.deepEqual(rows().map(r=>r.dataset.queueJob),["stage5"]);
 assert.ok(ctl(0,"Remove"),"the filter cannot change action eligibility");
 let clearScope;
 vars.confirmDialog=async options=>{clearScope=options.body;return false;};
 const clearAll=walk($("view-actions")).find(n=>n.textContent==="Clear Idle (1)");
 assert.ok(clearAll,"clear-idle count remains queue-wide");
 await clearAll.click();
 assert.match(clearScope,/entire queue, regardless of filters/);
 const headerButton = label => walk($("view-actions")).find(n=>n.tag==="button"&&n.textContent===label);
 const headerAdd=headerButton("Add Job"), headerSort=headerButton("Sort Episodes");
 assert.ok(headerAdd && headerSort);
 vars.draw({...data,items:staged,revision:"header-updated"});
 assert.equal(headerButton("Add Job"),headerAdd,"queue refresh must keep Add Job control mounted");
 assert.equal(headerButton("Sort Episodes"),headerSort,"queue refresh must keep Sort control mounted");
 assert.equal(headerButton("Clear Idle (1)"),clearAll,"queue refresh must keep Clear control mounted");
 await headerSort.click();
 assert.equal(mutation[0],"/api/queue/sort");
 assert.equal(mutation[1].revision,"header-updated","retained Sort must use latest queue revision");

 stageFilter.value="all";stageFilter.events.change();
 assert.equal(rows().length,7);

 // Exercise the real asynchronous button helper: moving a retained row to
 // the first idle position must not re-enable Top after its request returns.
 vars.btn=vm.runInContext("(()=>{"+code.slice(code.indexOf(" const btn ="),code.indexOf(" const makeTable ="))+";return btn;})()",vars);
 const movable = [0,1,2].map(i=>({id:"move"+i,name:"Move "+i,active:i===0,position:i+1}));
 vars.draw({...data,items:movable,revision:"move-start"});
 const moveRow=rows()[2];
 const moveTop=walk(moveRow).find(n=>n.textContent==="Top");
 let finishMove;
 vars.mutate=()=>new Promise(resolve=>{finishMove=resolve;});
 const moving=moveTop.click();
 assert.equal(moveTop.disabled,true);
 vars.draw({...data,items:movable.map((it,i)=>i===1?{...it,size_bytes:40}:it),revision:"move-pending"});
 assert.equal(moveTop.disabled,true,"unrelated refresh cannot enable an in-flight move");
 const moved=[movable[0],movable[2],movable[1]].map((it,i)=>({...it,position:i+1}));
 vars.draw({...data,items:moved,revision:"move-complete"});
 assert.equal(rows()[1],moveRow);
 assert.equal(moveTop.disabled,true);
 finishMove({});
 await moving;
 assert.equal(moveTop.disabled,true,"completed action must retain the new movement bound");
 assert.equal(walk(rows()[2]).find(n=>n.textContent==="Top").disabled,false);

 // An actually emptied queue is a new context, not a temporary filter.
 // Layout changes while no row matches must also respect the new layout.
 vars.S.qLayout="table";vars.draw({...data,items:moved,revision:"table"});
 table().scrollLeft=77;
 nameFilter.value="missing";nameFilter.events.input();
 assert.equal(table(),null);
 vars.draw({...data,items:[],revision:"empty-while-filtered"});
 nameFilter.value="";nameFilter.events.input();
 vars.draw({...data,items:movable,revision:"new-queue"});
 assert.equal(table().scrollLeft,0,"new queue starts at its normal horizontal position");
 table().scrollLeft=55;
 nameFilter.value="missing";nameFilter.events.input();
 switcher.value="cards";switcher.events.change();
 nameFilter.value="";nameFilter.events.input();
 assert.equal(table().dataset.queueLayout,"cards");
 assert.equal(table().scrollLeft,0,"do not restore a table swipe into cards mode");
 switcher.value="table";switcher.events.change();
 assert.equal(table().scrollLeft,55,"restore table scroll after an empty filter and a temporary card layout");

 // Exercise header buttons constructed with the real busy-state helper.
 $("view-root").replaceChildren();
 vars.draw({...data,items:movable,revision:"header-sort-start"});
 const realSort=headerButton("Sort Episodes");
 let finishSort;
 vars.mutate=(...args)=>{mutation=args;return new Promise(resolve=>{finishSort=resolve;});};
 const sorting=realSort.click();
 assert.equal(realSort.disabled,true);
 vars.draw({...data,items:movable,revision:"header-sort-refresh"});
 assert.equal(headerButton("Sort Episodes"),realSort);
 assert.equal(realSort.disabled,true,"refresh must not re-enable a pending Sort request");
 finishSort({});await sorting;
 assert.equal(realSort.disabled,false);
 let answerClear;
 vars.confirmDialog=()=>new Promise(resolve=>{answerClear=resolve;});
 vars.mutate=(...args)=>{mutation=args;return Promise.resolve({removed:2});};
 const realClear=headerButton("Clear Idle (2)");
 const clearing=realClear.click();
 vars.draw({...data,items:movable.slice(0,2),revision:"changed-during-confirmation"});
 assert.equal(headerButton("Clear Idle (1)"),realClear);
 assert.equal(realClear.disabled,true,"refresh must not re-enable a pending confirmation");
 answerClear(true);await clearing;
 assert.equal(mutation[0],"/api/queue/clear_idle");
 assert.equal(mutation[1].revision,"header-sort-refresh","confirmation remains tied to the original revision");
 assert.equal(realClear.disabled,false);

 // Rejected preset updates must restore actual state, even when the
 // refresh keeps the original row. A pending action locks its own select.
 vars.draw({...data,items:[{id:"preset-fail",name:"Preset failure",preset:"HEVC"}],presets:["HEVC","AV1"],revision:"preset-start"});
 const failSelect=walk(rows()[0]).find(n=>n.tag==="select");
 let rejectPreset, presetRequests=0;
 vars.mutate=(...args)=>{mutation=args;presetRequests++;return new Promise((_resolve,reject)=>{rejectPreset=reject;});};
 vars.refresh=async()=>vars.draw({...data,items:[{id:"preset-fail",name:"Preset failure",preset:"HEVC"}],presets:["HEVC","AV1"],revision:"preset-rejected"});
 failSelect.value="AV1";
 const changingPreset=failSelect.events.change();
 assert.equal(failSelect.disabled,true,"prevent competing preset requests");
 vars.draw({...data,items:[{id:"preset-fail",name:"Preset failure",preset:"HEVC",size_bytes:123}],presets:["HEVC","AV1"],revision:"preset-in-flight"});
 assert.equal(walk(rows()[0]).find(n=>n.tag==="select"),failSelect);
 assert.equal(failSelect.disabled,true,"polling cannot unlock in-flight preset");
 failSelect.events.change();
 assert.equal(presetRequests,1);
 rejectPreset(new Error("Queue revision changed"));
 await changingPreset;
 assert.equal(walk(rows()[0]).find(n=>n.tag==="select"),failSelect);
 assert.equal(failSelect.value,"HEVC","rejected optimistic choice must not masquerade as saved");
 assert.equal(failSelect.disabled,false);
 assert.equal(notice,"Queue revision changed");
 let finishPreset;
 vars.mutate=(...args)=>{mutation=args;return new Promise(resolve=>{finishPreset=resolve;});};
 failSelect.value="AV1";
 const savingPreset=failSelect.events.change();
 assert.equal(mutation[1].revision,"preset-rejected");
 vars.draw({...data,items:[{id:"preset-fail",name:"Preset failure",preset:"AV1"}],presets:["HEVC","AV1"],revision:"preset-saved"});
 const newSelect=walk(rows()[0]).find(n=>n.tag==="select");
 assert.notEqual(newSelect,failSelect);
 assert.equal(newSelect.value,"AV1");
 finishPreset({});await savingPreset;
 assert.ok(!newSelect.disabled,"new authoritative selector must remain actionable");

 // Large queues default to an optional 100-row window, not 925 mounted
 // controls. Search and stage filtering still cover the complete queue.
 $("view-root").replaceChildren();
 vars.S.qPageSize="auto"; vars.S.qPage=1; vars.S.qSearch=""; vars.S.qStage="all";
 vars.S.qAddOpen=false;
 const pagedBefore=createdRows;
 const measuredLarge = large.slice();
 let wholeQueueMapItems = 0;
 measuredLarge.map = function(callback, thisArg) {
  return Array.prototype.map.call(this, (item, idx, source) => {
   wholeQueueMapItems++;
   return callback.call(thisArg, item, idx, source);
  });
 };
 vars.draw({...data,items:measuredLarge,revision:"paged0"});
 assert.equal(wholeQueueMapItems, 0, "unfiltered paginated rendering must not wrap every queued job");
 assert.equal(rows().length,100,"auto layout bounds the DOM for a large queue");
 assert.equal(createdRows-pagedBefore,100);
 const pageSize=walk($("view-root")).find(n=>n["aria-label"]==="Queue page size");
 const pageNext=walk($("view-root")).find(n=>n.textContent==="Next page");
 const pagePrev=walk($("view-root")).find(n=>n.textContent==="Previous page");
 assert.equal(pagePrev.disabled,true);
 const jumpInput = walk($("view-root")).find(n => n["aria-label"] === "Queue page number");
 const submitJump = page => {
  jumpInput.valueAsNumber = page;
  let prevented = false;
  jumpInput.parent.events.submit({preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
 };
 assert.equal(jumpInput.max, "10");
 for (const invalid of [NaN, 0, 1.5, 11]) submitJump(invalid);
 assert.equal(vars.S.qPage, 1, "invalid page entries cannot change the queue view");
 submitJump(10);
 assert.equal(rows()[0].dataset.queueJob, "large900");
 submitJump(1);
 await pageNext.click();
 assert.equal(rows()[0].dataset.queueJob,"large100");
 assert.equal(rows()[0].querySelector(".queue-position").textContent,"#101");
 const visibleAnchor=rows()[13];
 scrollY=visibleAnchor.getBoundingClientRect().top+scrollY-21;
 const visibleTop=visibleAnchor.getBoundingClientRect().top;
 table().scrollLeft=64;
 const pagedCompleted=large.slice(12).map((it,i)=>({...it,position:i+1,active:i===0}));
 vars.draw({...data,items:pagedCompleted,revision:"paged-head-completed"});
 const stillVisible=rows().find(r=>r.dataset.queueJob==="large113");
 assert.equal(stillVisible,visibleAnchor,"background queue churn keeps the visible job mounted");
 assert.equal(stillVisible.getBoundingClientRect().top,visibleTop);
 assert.equal(table().scrollLeft,64);
 const searchPaged=$("view-root").querySelector('[data-role="q-search"]');
 // A broad filter should retain only visible row objects, not wrap every match.
 vm.runInContext(`
  this.filterWrappers = 0;
  this.originalPush = Array.prototype.push;
  Array.prototype.push = function(...values) {
   for (const v of values) if(v && typeof v === "object" && v.it && Number.isInteger(v.idx)) filterWrappers++;
   return originalPush.apply(this, values);
  };
 `, vars);
 try {
  searchPaged.value="Episode"; searchPaged.events.input();
  assert.equal(rows().length,100);
  assert.equal(rows()[0].dataset.queueJob,"large12");
  assert.ok(vars.filterWrappers <= 100, "filtered pagination must not wrap every matching job");
  await pageNext.click();
  assert.equal(rows()[0].dataset.queueJob,"large112");
  assert.equal(rows()[0].querySelector(".queue-position").textContent,"#101");
  const filteredAnchor=rows()[10], neighbor=rows()[11];
  scrollY=filteredAnchor.getBoundingClientRect().top+scrollY-21;
  vars.draw({...data,items:pagedCompleted.filter(it=>it.id!==filteredAnchor.dataset.queueJob),revision:"filtered-anchor-removed"});
  assert.equal(vars.S.qPage,2,"removed filtered anchor falls back to a surviving neighbor");
  assert.equal(rows().find(r=>r.dataset.queueJob===neighbor.dataset.queueJob),neighbor);
  vars.draw({...data,items:pagedCompleted,revision:"filtered-anchor-restored"});
 } finally {
  vm.runInContext("Array.prototype.push = originalPush;",vars);
 }
 searchPaged.value="Episode 900"; searchPaged.events.input();
 assert.equal(rows().length,1,"search includes jobs outside the displayed page");
 assert.equal(rows()[0].dataset.queueJob,"large900");
 searchPaged.value=""; searchPaged.events.input();
 assert.equal(rows().length,100);
 assert.equal(rows()[0].dataset.queueJob,"large12");
 const stagePaged=walk($("view-root")).find(n=>n["aria-label"]==="Filter queue by stage");
 stagePaged.value="protected";stagePaged.events.change();
 assert.equal(rows().length,1);
 assert.equal(rows()[0].dataset.queueJob,"large12");
 stagePaged.value="all";stagePaged.events.change();
 pageSize.value="250";pageSize.events.change();
 assert.equal(rows().length,250);
 await pageNext.click();
 assert.equal(rows()[0].dataset.queueJob,"large262");
 assert.equal(rows()[0].querySelector(".queue-position").textContent,"#251");
 await pageNext.click(); await pageNext.click();
 assert.equal(rows().length,163);
 assert.equal(pageNext.disabled,true);
 const reduced=pagedCompleted.slice(0,201);
 vars.draw({...data,items:reduced,revision:"paged-clamp"});
 assert.equal(rows().length,201,"page clamps when the final page disappears");
 assert.equal(pagePrev.disabled,true);
 assert.equal(pageNext.disabled,true);
 vars.draw({...data,items:pagedCompleted,revision:"paged-restored"});
 pageSize.value="all";pageSize.events.change();
 assert.equal(rows().length,pagedCompleted.length,"All mode keeps the existing full-list behavior");

 // Filter Delete must never reuse an outdated preview or change its filter
 // while confirmation is pending. All requests are local mocks.
 vars.draw({...data,items:movable,revision:101});
 const fdHost= $( "view-root" ).querySelector('[data-role="q-fd-host"]');
 const filterDelete=walk($("view-root")).find(n=>n.textContent==="Filter Delete");
 filterDelete.click();
 const panel=walk($("view-root")).find(n=>n.className==="queue-maint");
 const preview=walk(panel).find(n=>n.textContent==="Preview");
 const del=walk(panel).find(n=>n.textContent==="Delete Matched");
 const setHost=value=>{fdHost.value=value;fdHost.events.input();};
 let finishPreview;
 vars.req=()=>new Promise(resolve=>{finishPreview=resolve;});
 setHost("first.invalid");
 const firstPreview=preview.click();
 setHost("second.invalid");
 finishPreview({matched_count:2,revision:101});
 await firstPreview;
 assert.equal(del.disabled,true,"a late preview cannot enable deletion for edited filters");

 vars.req=async()=>({preview_token:"token",matched_count:1,revision:101});
 await preview.click();
 assert.equal(del.disabled,false);
 let confirmDelete;
 vars.confirmDialog=()=>new Promise(resolve=>{confirmDelete=resolve;});
 let deletions=[];
 vars.mutate=(...args)=>{deletions.push(args);return Promise.resolve({removed:1});};
 const confirmed=del.click();
 setHost("third.invalid");
 confirmDelete(true);await confirmed;
 assert.equal(deletions.length,0,"edited filters invalidate a pending confirmation");

 vars.req=async()=>({preview_token:"token",matched_count:1,revision:101});
 await preview.click();
 const changed=del.click();
 vars.draw({...data,items:movable,revision:102});
 assert.equal(del.disabled,true,"poll cannot re-enable pending confirmation");
 confirmDelete(true);await changed;
 assert.equal(deletions.length,0,"changed queue requires a fresh preview");

 vars.req=async()=>({preview_token:"token",matched_count:1,revision:102});
 await preview.click();
 assert.equal(del.disabled,false);
 vars.draw({...data,items:movable,revision:102,paused:true});
 assert.equal(del.disabled,true);
 await preview.click();
 const valid=del.click();
 confirmDelete(true);await valid;
 assert.equal(deletions.length,1);
 assert.equal(deletions[0][0],"/api/queue/bulk_remove");
 assert.equal(deletions[0][1].preview_token,"token");
 assert.equal(deletions[0][1].host,"third.invalid");
 assert.equal(deletions[0][1].revision,102,"apply is bound to the confirmed preview revision");
 assert.equal(del.disabled,true,"completed operation clears preview");

 // The pause action may complete the pause itself before mutate() finishes
 // its refresh; the response to the action predates the displayed snapshot.
 const pauseSnapshot={...data,items:movable,revision:103,pause_after_current:false};
 vars.draw(pauseSnapshot);
 const pauseAfter=headerButton("Pause After Current");
 assert.ok(pauseAfter);
 let pauseCalls=[];
 vars.mutate=async(path,payload)=>{
  pauseCalls.push({path,payload});
  // The authoritative refresh has already observed automatic completion.
  vars.draw({...pauseSnapshot,revision:104,pause_after_current:false});
  return {pause_after_current:true};
 };
 await pauseAfter.click();
 assert.equal(pauseAfter["aria-pressed"],"false");
 await pauseAfter.click();
 assert.deepEqual(pauseCalls.map(v=>v.payload.enabled),[true,true],
  "a stale action response must not reverse the next visible pause toggle");

const sourceExamples = [
 {id:"source-tg",name:"Message media",source_kind:"telegram"},
 {id:"source-web",name:"Web media",source_kind:"website",source_host:"example.com"},
 {id:"source-hidden",name:"Hidden media",source_kind:"website",source_host:null},
 {id:"source-unknown",name:"Legacy media",source_kind:"unknown"},
];
vars.S.qSearch=""; vars.S.qStage="all"; vars.S.qPage=1;
vars.draw({items:sourceExamples,presets:["HEVC"],revision:"source-badges"});
const sourceRows=walk($("view-root")).filter(n=>n.tag==="tr");
assert.ok(sourceRows.some(n=>walk(n).some(el=>el.textContent==="Telegram")));
assert.ok(sourceRows.some(n=>walk(n).some(el=>el.textContent==="Website · example.com")));
assert.ok(sourceRows.some(n=>walk(n).some(el=>el.textContent==="Website")));
assert.ok(sourceRows.some(n=>walk(n).some(el=>el.textContent==="Source unknown")));

{
// Polling changes the revision even when the subtitle choices do not change.
// Avoid allocating and serializing the entire pending-job projection again.
vm.runInContext("this.updateUpload = updateUploadJobs;", vars);
const uploadState = {jobs:el("select"), revision:0};
const large = Array.from({length:1331}, (_, i) => ({id:"job"+i, name:"Neutral clip "+i}));
vars.updateUpload(uploadState, {items:large, revision:1});
uploadState.jobs.value = "job20";
const originalChoices = uploadState.jobs.children;
const originalOptions = [...originalChoices];
const initialOptions = createdOptions;
const unchanged = large.map(row=>({...row}));
unchanged.filter = () => {throw new Error("unchanged options should not rebuild the projection");};
vars.updateUpload(uploadState, {items:unchanged, revision:2});
assert.equal(uploadState.jobs.children, originalChoices);
assert.equal(uploadState.jobs.value, "job20");
assert.equal(uploadState.revision, 2);
const renamed = large.map((row,i)=>i===20?{...row,name:"Renamed clip"}:row);
vars.updateUpload(uploadState, {items:renamed, revision:3});
assert.equal(uploadState.jobs.value, "job20");
assert.equal(uploadState.jobs.children[21].textContent, "Renamed clip");
assert.equal(createdOptions,initialOptions,"renaming must create no native options");
assert.ok(uploadState.jobs.children[21] === originalOptions[21], "rename updates the existing option");
assert.ok(uploadState.jobs.children[1000] === originalOptions[1000], "rename keeps unrelated native options");
const reordered = [renamed[20], ...renamed.slice(0,20), ...renamed.slice(21)];
vars.updateUpload(uploadState, {items:reordered, revision:4});
assert.equal(uploadState.jobs.children[1].value,"job20");
assert.ok(uploadState.jobs.children[1] === originalOptions[21], "reordering moves rather than recreates the option");
assert.equal(uploadState.jobs.value,"job20");
assert.equal(createdOptions,initialOptions,"reordering must create no native options");
vars.updateUpload(uploadState, {items:reordered.map(row=>row.id==="job20"?{...row,active:true}:row),revision:5});
assert.equal(uploadState.jobs.value,"");
assert.equal(uploadState.jobs.children.length,large.length);
assert.equal(uploadState.revision,5);
const remaining = large.slice(30);
const prior = new Map(uploadState.jobs.children.map(node=>[node.value,node]));
const changed = [...remaining,{id:"new-job",name:"New neutral clip"}];
vars.updateUpload(uploadState,{items:changed,revision:6});
assert.deepEqual(uploadState.jobs.children.map(node=>node.value),["",...changed.map(row=>row.id)]);
for(const row of remaining) assert.ok(uploadState.jobs.children.find(n=>n.value===row.id) === prior.get(row.id), "queue progress must retain surviving options");
assert.equal(uploadState.jobs.children.at(-1).textContent,"New neutral clip");
assert.equal(uploadState.revision,6);
assert.equal(createdOptions,initialOptions+1,"many removed jobs plus one arrival create only one native option");
const duplicate = [{id:"duplicate",name:"First"},{id:"duplicate",name:"Second"}];
vars.updateUpload(uploadState,{items:duplicate,revision:7});
assert.deepEqual(uploadState.jobs.children.map(n=>[n.value,n.textContent]),[["","Select subtitle job"],["duplicate","First"],["duplicate","Second"]]);
vars.updateUpload(uploadState,{items:[{id:"duplicate",name:"Second"}],revision:8});
assert.deepEqual(uploadState.jobs.children.map(n=>[n.value,n.textContent]),[["","Select subtitle job"],["duplicate","Second"]]);
}
})().catch(error => { console.error(error); process.exitCode = 1; });
