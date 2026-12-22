"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const shell = new Map();
let scrollY = 0, narrow = true;
const viewport = { width: 390, header: 32, tableTop: 170, rowHeight: 46 };
class Element {
 constructor(tag, cls = "", text = "") {
  Object.assign(this, { tag, className: cls, textContent: text, children: [], parent: null,
   dataset: {}, events: {}, value: "", scrollLeft: 0 });
  this.classList = { add: (name) => { this.className += " " + name; } };
 }
 get firstElementChild() { return this.children[0]; }
 get parentNode() { return this.parent; }
 get childElementCount() { return this.children.length; }
 get rows() { return this.children; }
 setAttribute(key,value) { this[key]=value; }
 focus() { vars.document.activeElement = this; }
 setSelectionRange(start,end) { this.selectionStart=start; this.selectionEnd=end; }
 querySelectorAll(selector) { return walk(this).slice(1).filter(n=>n.matches(selector)); }
 add(option) { this.append(option); }
 addEventListener(name, callback) { this.events[name] = callback; }
 append(...nodes) { for (const node of nodes) { node.parent = this; this.children.push(node); } }
 insertBefore(node, sibling) {
  assert.ok(this.children.includes(sibling));
  node.parent = this; this.children.splice(this.children.indexOf(sibling), 0, node);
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
 Option: function (label, value) { return Object.assign(el("option","",label), {value}); },
 mutate: (...args) => { mutation = args; },
};
const code = fs.readFileSync(process.argv[2], "utf8");
const start = code.includes(" function queueViewport(") ? code.indexOf(" function queueViewport(") : code.indexOf(" function renderQueue(");
vm.createContext(vars);
vm.runInContext(code.slice(code.indexOf(' let selectedJob ='), code.indexOf(" async function sessions(")) +
 code.slice(start, code.indexOf(" function renderPresets(")) + "\nthis.draw = renderQueue;", vars);

const items = Array.from({length:40}, (_, idx) => ({ id:`id${idx}`, name:`Episode ${idx}`, preset:"HEVC" }));
const data = { items, presets:["HEVC"], revision:"old" };
const table = () => $("view-root").querySelector(".table-wrap");
const rows = () => table().querySelector("tbody").rows;
vars.draw(data);
const previous = table();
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
assert.equal(rows()[13],anchor,"unchanged refresh must not rebuild identical rows");
assert.equal($("view-root").querySelector('[data-role="q-search"]'),composingSearch,"refresh must not replace the search input during text composition");
assert.equal(vars.document.activeElement,composingSearch);
assert.equal(composingSearch.value,"typing");
assert.equal(composingSearch.selectionEnd,6);

const newItems = [{id:"inserted",name:"New arrival"}, ...items];
vars.draw({...data,items:newItems,revision:"new"});
assert.equal(table(),previous,"changed refresh must retain the scroll container");
assert.equal(table().scrollLeft,122,"changed refresh must preserve horizontal swipe");
assert.equal(rows()[14].dataset.queueJob,"id13");
assert.equal(rows()[14].getBoundingClientRect().top,top,"same job must remain at the same vertical offset");
walk(rows()[14]).find(n => n.textContent === "Top").click();
assert.equal(mutation[1].revision,"new","kept table must use current revision in actions");

const search = $("view-root").querySelector('[data-role="q-search"]');
search.value = "New arrival";
search.events.input();
assert.equal(rows().length,1);
assert.equal(rows()[0].dataset.queueJob,"inserted","stable search must filter the latest response");
assert.equal(table().scrollLeft,122,"filtering must not reset horizontal scroll");
vars.S.qSearch = "";
vars.S.qLayout = "auto";
narrow = false;
vars.draw({...data,items:newItems,revision:"new"});
assert.equal(table().dataset.queueLayout,"table","auto layout uses the full table on wider screens");
narrow = true;
vars.draw({...data,items:newItems,revision:"new"});
assert.equal(table().dataset.queueLayout,"cards","auto layout responds after narrowing");
(async () => {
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
})().catch(error => { console.error(error); process.exitCode = 1; });
