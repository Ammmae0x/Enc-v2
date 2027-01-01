"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const css = fs.readFileSync(process.argv[3], "utf8");

let scrollY = 0;
const document = {activeElement:null,querySelector:()=>({getBoundingClientRect:()=>({bottom:56})})};
class Element {
 constructor(tag, cls = "", text = "") {
  Object.assign(this, {tag, className:cls, text, children:[], attributes:{}, events:{}, dataset:{}, scrollLeft:0, value:""});
  this.classList = {add: c => this.className += ` ${c}`};
 }
 get childElementCount() { return this.children.length; }
 focus(options) { document.activeElement = this; this.focusOptions = options; this.focusCalls=(this.focusCalls||0)+1; }
 setSelectionRange(start,end,direction) { Object.assign(this,{selectionStart:start,selectionEnd:end,selectionDirection:direction}); }
 querySelector(selector) { return all(this).slice(1).find(n => selector.startsWith(".") && n.className.split(" ").includes(selector.slice(1))) || null; }
 querySelectorAll(selector) { return selector === "tbody tr" ? all(this).filter(n=>n.tag==="tr") : []; }
 getBoundingClientRect() { return {top:(this.docTop ?? 0)-scrollY,bottom:(this.docBottom ?? 0)-scrollY}; }
 setAttribute(k,v) { this.attributes[k] = v; }
 removeAttribute(k) {delete this.attributes[k]; delete this[k];}
 addEventListener(k,f) { this.events[k] = f; }
 append(...nodes) { for(const n of nodes){n.remove();n.parentNode=this;this.children.push(n);} }
 prepend(...nodes) { for(const n of nodes.slice().reverse()){n.remove();n.parentNode=this;this.children.unshift(n);} }
 insertBefore(node, before) { node.remove();node.parentNode=this;const at=before ? this.children.indexOf(before) : this.children.length;this.children.splice(at,0,node); }
 remove() { if(this.parentNode){this.parentNode.children=this.parentNode.children.filter(n=>n!==this);this.parentNode=null;} }
 replaceChildren(...nodes) { for(const n of this.children.slice())n.remove();this.append(...nodes); }
 add(option) { this.append(option); }
}
const el = (...args) => new Element(...args);
const all = node => [node,...node.children.flatMap(all)];
const withClass = (node, cls) => all(node).filter(e => e.className.split(" ").includes(cls));
const containers = new Map();
const $ = id => {
 if (!containers.has(id)) containers.set(id, el("div"));
 return containers.get(id);
};
let watched, exported, refreshes = 0, tableBuilds = 0, kpiBuilds = 0, chartBuilds = 0;
let timerId=0; const timers=new Map();
const makeTable = (headers,rows) => {
 tableBuilds++;
 const table = el("div","panel table-wrap");
 table.docTop=500; table.docBottom=500+rows.length*120;
 rows.forEach((row,index)=>{row.docTop=560+index*120;row.docBottom=row.docTop+120;});
 table.append(el("thead","",headers.join(" | ")),...rows);
 return table;
};
const state = {hist:{page:1,q:"clip",sort:"newest",preset:"",codec:"",category:"nsfw"}};
const env = vm.createContext({
 $,el,makeTable,S:state,document,setTimeout:fn=>{timers.set(++timerId,fn);return timerId;},clearTimeout:id=>timers.delete(id),window:{get scrollY(){return scrollY;},scrollX:0,scrollTo({top}){scrollY=top;}},fmtBytes:v=>`bytes:${v ?? "—"}`,fmtNum:v=>`num:${v ?? "—"}`,
 fmtDur:v=>`dur:${v ?? "—"}`,fmtTime:v=>`time:${v ?? "—"}`,
 kpiCard:(label,value,meta)=>{kpiBuilds++;return Object.assign(el("div","test-kpi",label),{value,meta})},svgDailyChart:()=>{chartBuilds++;return el("svg")},analyticsCard:()=>el("div"),
 secondaryPanelPlaceholder:()=>el("div","secondary-panel"),Option: function(label,value){return Object.assign(el("option","",label),{value});},
 btn:(label,fn,cls,disabledWhen)=>Object.assign(el("button",cls,label),{click:fn,disabledWhen}),
 pruneHistoryThumbTiles:items=>{const seen=new Map();return items.map(row=>{if(!row.history_id)return null;const n=seen.get(row.history_id)||0;seen.set(row.history_id,n+1);return `${row.history_id}:${n}`;});}, historyThumb:(row,_actions,key)=>Object.assign(el("button","history-thumb-button",row.history_id),{key,click:()=>{watched=row;}}),
 watch:row=>{watched=row;},downloadLink:id=>Object.assign(el("a","btn xs","Download"),{href:`/api/media/stream/${id}?download=1`}),
 historyQueryParams:()=>new URLSearchParams({q:state.hist.q,category:state.hist.category}),
 exportHistoryCsv:(count,query)=>{exported={count,query};},refresh:()=>{refreshes++;},URLSearchParams,
});
vm.runInContext(app.slice(app.indexOf(" const DASHBOARD_PRIVACY_SETTINGS ="), app.indexOf(" // HTTP Client")), env);
vm.runInContext(app.slice(app.indexOf(" const HISTORY_TABLE_SIGNATURES")>=0?app.indexOf(" const HISTORY_TABLE_SIGNATURES"):app.indexOf(" function renderHistory("),app.indexOf(" function renderQuarantine(")),env);
const media={name:"Synthetic long filename "+"x".repeat(100),history_id:"first",auto_sub:{mode:"off",origin:"global",status:"off"},category:"nsfw",preset:"high",codec:"libx265",input_bytes:20,output_bytes:5,saved_pct:75,ssim:.98,encode_seconds:80,timestamp:123};
const legacy={name:"Legacy record",preset:"default"};
env.renderHistory({page:1,total:51,items:[media,legacy]});
const host = withClass($("view-root"),"history-table")[0];
assert.ok(host,"History has its own responsive table scope (not the Analytics leaderboard)");
const [first,second] = all(host).filter(n=>n.tag==="tr");
assert.equal(first.children.length,7,"Desktop retains all seven original columns");
assert.equal(second.children.length,7,"Legacy records retain metrics");
const labels = ["Preset / Codec","Size","Saved","SSIM","Encode Time","Completed"];
for (const row of [first,second]) {
 assert.deepEqual(withClass(row,"history-cell-label").map(n=>n.text),labels);
 assert.ok(withClass(row,"history-cell-label").every(n=>n.attributes["aria-hidden"]==="true"),"Duplicate mobile labels do not override table header semantics");
}
assert.ok(withClass(first,"history-job")[0].className.includes("has-media"));
assert.ok(!withClass(second,"history-job")[0].className.includes("has-media"),"No empty thumbnail column for legacy entries");
assert.equal(withClass(first,"history-name")[0].text,media.name);
assert.equal(withClass(first,"history-thumb-button").length,1);
assert.equal(withClass(second,"history-thumb-button").length,0);
// The actual renderer must supply a separate cache key for each occurrence.
assert.equal(withClass(first,"history-thumb-button")[0].key,"first:0");
env.renderHistory({page:1,total:2,items:[media,{...media,name:"Duplicate"}]});
const duplicateTiles=withClass($( "view-root" ),"history-thumb-button");
assert.deepEqual(duplicateTiles.map(n=>n.key),["first:0","first:1"]);
env.renderHistory({page:1,total:51,items:[media,legacy]});

assert.ok(all(first).some(n=>n.text==="🔞 NSFW"));
assert.ok(all(first).some(n=>n.text==="Auto-Sub off (global)"));
assert.ok(!all(second).some(n=>String(n.text).includes("Auto-Sub")||String(n.text).includes("SoftSub")));
assert.ok(all(first).some(n=>n.text==="bytes:20 → bytes:5"));
const watch = all(first).find(n=>n.text==="Watch"); watch.click(); assert.equal(watched,media);
withClass(first,"history-thumb-button")[0].click(); assert.equal(watched,media);
assert.equal(all(first).find(n=>n.tag==="a").href,"/api/media/stream/first?download=1");
assert.equal(all(second).filter(n=>n.tag==="a").length,0);
$("view-actions").children[0].click(); assert.equal(exported.count,51); assert.equal(exported.query,"q=clip&category=nsfw");
const next=all($("view-root")).find(n=>n.text==="Next"); next.focus();
env.renderHistory({page:1,total:52,items:[media,legacy]});
assert.equal(all($("view-root")).find(n=>n.text==="Next"),next,"history refresh must retain native pager controls");
assert.equal(document.activeElement,next);
next.click(); assert.equal(state.hist.page,2); assert.equal(refreshes,1);
// The visible page is still 1 while the new snapshot is pending. A rapid
// second tap (or a callback already queued by the browser) must not skip it.
next.click(); assert.equal(state.hist.page,2,"pager targets the rendered page, not an uncommitted request");
assert.equal(refreshes,1,"duplicate navigation must not start a second refresh");
// A clamped response must update the same controls with the latest bounds.
env.renderHistory({page:2,total:52,items:[media,legacy]});
assert.equal(all($("view-root")).find(n=>n.text==="Next"),next);
assert.equal(next.disabled,true,"last page disables the retained Next control");
assert.equal(all($("view-root")).find(n=>n.text==="Previous").disabled,false);
assert.ok(all($("view-root")).some(n=>n.textContent==="Page 2 of 2 (52 total)" && n.attributes["aria-live"]==="polite"));
// Jump directly to any retained page rather than requesting each intervening page.
env.renderHistory({page:2,total:2000,items:[media,legacy]});
const jump = withClass($("view-root"),"history-page-jump")[0];
const goPage = withClass($("view-root"),"history-page-go")[0];
assert.equal(jump.attributes["aria-label"],"Jump to history page");
assert.equal(jump.max,"40");
assert.equal(jump.value,"2");
assert.ok(goPage.disabled);
const jumpRefreshes=refreshes;
for (const invalid of ["","0","41","3.5","1e1","-2"]) {
 jump.value=invalid; jump.events.input();
 assert.equal(goPage.disabled,true);
 goPage.click();
}
assert.equal(refreshes,jumpRefreshes,"invalid drafts never request a page");
jump.value="40"; jump.events.input(); jump.focus();
env.renderHistory({page:2,total:2000,items:[media,legacy]});
assert.equal(withClass($("view-root"),"history-page-jump")[0],jump);
assert.equal(document.activeElement,jump);
assert.equal(jump.value,"40");
assert.equal(goPage.disabled,false);
jump.events.keydown({key:"Enter",isComposing:true});
assert.equal(refreshes,jumpRefreshes);
jump.events.keydown({key:"Enter",isComposing:false});
assert.equal(state.hist.page,40);
assert.equal(refreshes,jumpRefreshes+1);
goPage.click();
assert.equal(refreshes,jumpRefreshes+1,"one refresh directly to page 40");
env.renderHistory({page:5,total:240,items:[media,legacy]});
assert.equal(jump.value,"5","server clamped page reconciles input");
assert.equal(jump.max,"5");
assert.ok(goPage.disabled);
env.renderHistory({page:1,total:2,items:[media,legacy]});
assert.ok(jump.disabled);
assert.ok(goPage.disabled);
env.renderHistory({page:2,total:52,items:[media,legacy]});

// Scope rules must leave the normal desktop table unchanged and activate
// the two-column cards only on the same narrow breakpoint as Queue.
assert.match(css,/\.history-cell-label\{display:none\}/);
assert.match(css,/@media\(max-width:680px\)\{[^}]*\}[^}]*\.history-table\{overflow:visible/);
assert.match(css,/\.history-table tr\{display:grid;grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
assert.match(css,/\.history-table td\{min-width:0;[^}]*overflow-wrap:anywhere/);
assert.match(css,/\.history-table \.history-job\{grid-column:1\/-1/);
assert.match(css,/\.history-table \.history-job\.has-media\{grid-template-columns:auto minmax\(0,1fr\)/);
assert.match(css,/\.history-table \.history-actions \.btn\.xs\{min-height:44px;min-width:44px/);
assert.match(css,/\.history-table \.history-cell-label\{display:block/);

// A user may edit the query while a filter/page response is still pending.
// Rendering that response must not overwrite the draft or move the caret.
const search = () => all($("view-root")).find(n=>n.tag==="input" && n.type==="search");
const filter = label => all($("view-root")).find(n=>n.attributes["aria-label"]===label);
let input = search(); input.focus(); input.value="unsubmitted Arabic عمار";
input.setSelectionRange(4,11,"forward"); input.events.input?.();
const previousInput=input, initialFocusCalls=input.focusCalls;
env.renderHistory({page:2,total:51,items:[media,legacy]});
input = search();
assert.equal(input,previousInput,"ordinary refresh retains native search input");
assert.equal(input.focusCalls,initialFocusCalls,"refresh must not refocus the composing search input");
assert.equal(input.value,"unsubmitted Arabic عمار","A response must preserve an unsubmitted search draft");
assert.equal(state.hist.q,"clip","The results and CSV still describe the last committed query");
assert.equal(document.activeElement,input,"Typing resumes in the same search field");
assert.deepEqual([input.selectionStart,input.selectionEnd,input.selectionDirection],[4,11,"forward"]);
assert.equal(input.attributes["aria-label"],"Search encode history");
$("view-actions").children[0].click(); assert.equal(exported.query,"q=clip&category=nsfw");
// History does not continuously poll; requesting the latest results must
// preserve the active page and unsubmitted search instead of running Search.
const refreshHistory=all($("view-actions")).find(n=>n.text==="Refresh History");
assert.ok(refreshHistory,"History needs a manual refresh without changing filters");
const beforeManual=refreshes;
refreshHistory.click();
assert.equal(refreshes,beforeManual+1);
assert.equal(state.hist.page,2);
assert.equal(state.hist.q,"clip");
assert.equal(state.hist.searchDraft,"unsubmitted Arabic عمار");
refreshHistory.focus();
env.renderHistory({page:2,total:52,items:[media,legacy]});
assert.equal(all($("view-actions")).find(n=>n.text==="Refresh History"),refreshHistory,"refresh keeps its own native control mounted");
assert.equal(document.activeElement,refreshHistory);
$("view-actions").children[0].click();
assert.equal(exported.count,52,"export uses the refreshed snapshot count");
// Choosing a filter or sort commits the visible search draft with that action.
const preset=filter("All presets"); preset.focus();
env.renderHistory({page:2,total:51,items:[media,legacy]});
assert.equal(filter("All presets"),preset,"native filter popup survives an ordinary refresh");
assert.equal(document.activeElement,preset);
preset.value="high"; preset.events.change();
assert.equal(state.hist.q,"unsubmitted Arabic عمار"); assert.equal(state.hist.preset,"high"); assert.equal(state.hist.page,1);
env.renderHistory({page:1,total:51,items:[media,legacy]});
input=search(); input.value="last edit"; input.events.input?.();
const sort=filter("Sort order"); sort.focus(); sort.value="size"; sort.events.change();
assert.equal(state.hist.q,"last edit"); assert.equal(state.hist.sort,"size");
env.renderHistory({page:1,total:51,items:[media,legacy]});
input=search(); input.value="中"; input.events.input?.();
const previousRefreshes=refreshes; input.events.keydown({key:"Enter",isComposing:true});
assert.equal(refreshes,previousRefreshes,"Enter during IME composition must not submit");
input.events.keydown({key:"Enter",isComposing:false}); assert.equal(state.hist.q,"中");

// When retention drops the final item for a selected preset, the active
// filter must not masquerade as All presets while the result set is empty.
state.hist.preset="removed preset";
env.renderHistory({page:1,total:0,items:[],facets:{presets:["other"]}});
const removed=filter("All presets");
assert.ok(removed.children.some(o=>o.value==="removed preset"),"An active filter outside the facets must remain visible and clearable");
assert.equal(removed.value,"removed preset");
removed.value=""; removed.events.change(); assert.equal(state.hist.preset,"");
assert.ok(withClass($("view-root"),"history-toolbar").length===1);
assert.ok(all($("view-actions")).some(n=>n.text==="Refresh History" && !n.disabled),"Empty History must remain refreshable");
assert.match(css,/\.history-toolbar select\{min-width:0;max-width:100%\}/);
assert.match(css,/\.history-toolbar select,\.history-toolbar input,\.history-toolbar button\{min-height:44px\}/);
assert.match(css,/\.history-refresh,\.history-export\{min-height:44px\}/,"History header actions have mobile-sized tap targets");

// One action resets every History control, including a stale facet and draft.
state.hist = {page:2,q:"committed",searchDraft:"draft",preset:"removed preset",codec:"libx265",category:"nsfw",sort:"size"};
env.renderHistory({page:2,total:51,items:[media],facets:{presets:["other"]}});
const reset = () => withClass($("view-root"),"history-reset")[0];
assert.equal(reset().disabled,false);
const beforeReset = refreshes;
reset().click();
assert.deepEqual(state.hist,{page:1,q:"",searchDraft:"",preset:"",codec:"",category:"",sort:"newest"});
assert.equal(search().value,"");
for (const name of ["All presets","All codecs","All categories"]) assert.equal(filter(name).value,"");
assert.equal(filter("Sort order").value,"newest");
assert.equal(reset().disabled,true);
assert.equal(reset().disabledWhen(),true,"real async button helper keeps the completed reset disabled");
assert.equal(refreshes,beforeReset+1);
reset().click();
assert.equal(refreshes,beforeReset+1,"duplicate reset cannot start a second refresh");
$("view-actions").children[0].click();
assert.equal(exported.query,"q=committed&category=nsfw","in-flight reset retains the old displayed export snapshot");
env.renderHistory({page:1,total:51,items:[media]});
assert.equal(reset().disabled,true);
input=search(); input.value="unsubmitted"; input.events.input();
assert.equal(reset().disabled,false);
reset().click();
assert.equal(refreshes,beforeReset+1,"draft-only clear does not request or replace the results");
assert.equal(state.hist.searchDraft,"");
assert.equal(reset().disabled,true);

// The aggregate may save bytes while the unweighted average job grows.
// Missing legacy sizes must not be counted as real zero-byte files.
const summary={total_jobs:6,total_input_bytes:11110,total_output_bytes:5130,total_saved_bytes:5980,
 avg_savings_pct:-55,measured_size_jobs:2,measured_input_bytes:1010, measured_output_bytes:130,measured_saved_bytes:880};
env.renderHistory({page:1,total:6,items:[media],summary});
const netCard=()=>withClass($("view-root"),"test-kpi").find(n=>n.text==="Net Saved" || n.text==="Net Growth");
assert.equal(netCard().value,"bytes:880");
assert.ok(netCard().meta.includes("87.1% reduction"));
assert.ok(netCard().meta.includes("2/6 jobs with both sizes"));
assert.ok(!netCard().meta.includes("-55"));
env.renderHistory({page:1,total:2,items:[media],summary:{...summary,total_jobs:2,measured_size_jobs:2,measured_input_bytes:100,measured_output_bytes:300,measured_saved_bytes:-200}});
assert.equal(netCard().text,"Net Growth");
assert.equal(netCard().value,"bytes:200");
assert.ok(netCard().meta.includes("200.0% growth"));
env.renderHistory({page:1,total:1,items:[legacy],summary:{...summary,total_jobs:1,measured_size_jobs:0,measured_input_bytes:null,measured_output_bytes:null,measured_saved_bytes:null}});
assert.equal(netCard().value,"bytes:—");
assert.ok(netCard().meta.includes("0/1 jobs with both sizes"));

// Refreshing the same page must not throw a reader back to the beginning of
// a wide table, or move the visible old row when a new encode arrives above.
state.hist.page=1; state.hist.q="viewport";
const rowA={...media,history_id:"anchor-a",name:"Older A"};
const rowB={...media,history_id:"anchor-b",name:"Older B"};
const rowN={...media,history_id:"newer",name:"New encode"};
env.renderHistory({page:1,total:2,items:[rowA,rowB]});
let scrollingTable=withClass($("view-root"),"history-table")[0];
scrollingTable.scrollLeft=193;
scrollY=650;
env.renderHistory({page:1,total:3,items:[rowN,rowA,rowB]});
scrollingTable=withClass($("view-root"),"history-table")[0];
assert.equal(scrollingTable.scrollLeft,193,"background refresh preserves horizontal table scroll");
assert.equal(scrollY,770,"visible History row stays in place after insertion");
state.hist.q="new search";
env.renderHistory({page:1,total:2,items:[rowA,rowB]});
assert.equal(withClass($("view-root"),"history-table")[0].scrollLeft,0,"new filter must not inherit old table scroll");
assert.equal(scrollY,770,"new filter does not restore the previous query's row anchor");

// An unchanged retained page is the normal polling case. Do not allocate
// another table or unmount its native Watch/thumbnail controls.
scrollY=0;
state.hist.q="same-history";
const fifty=Array.from({length:50},(_,i)=>({...media,history_id:"id-"+i,name:"Record "+i}));
env.renderHistory({page:1,total:50,items:fifty});
const unchangedTable=withClass($("view-root"),"history-table")[0];
const unchangedRows=all(unchangedTable).filter(n=>n.tag==="tr");
const watchControl=all(unchangedRows[3]).find(n=>n.text==="Watch");
watchControl.focus();
const beforeBuild=tableBuilds;
const cloned=fifty.map(row=>({...row}));
for(let i=0;i<10;i++)env.renderHistory({page:1,total:50,items:cloned});
assert.equal(tableBuilds,beforeBuild,"unchanged history polls must not rebuild 50 rows");
assert.equal(withClass($("view-root"),"history-table")[0],unchangedTable);
assert.equal(all(unchangedTable).filter(n=>n.tag==="tr")[3],unchangedRows[3]);
assert.equal(document.activeElement,watchControl);
const changed=cloned.map((row,i)=>i===3?{...row,saved_pct:42}:row);
env.renderHistory({page:1,total:50,items:changed});
assert.equal(tableBuilds,beforeBuild+1,"actual row changes invalidate the table");
assert.notEqual(withClass($("view-root"),"history-table")[0],unchangedTable);
assert.ok(all(withClass($("view-root"),"history-table")[0]).some(n=>n.text==="num:42"));

// Privacy is applied before row rendering, retaining the Watch and Download controls.
env.setDashboardPrivacy("dashboard_hide_filenames",true);
env.setDashboardPrivacy("dashboard_hide_nsfw_badges",true);
const maskedPage=env.dashboardPrivacyProjection("/api/history?page=1",{
 page:1,total:1,items:[{...media,name:"private-history.mkv",category:"nsfw"}],
 facets:{categories:["nsfw"]},
});
env.renderHistory(maskedPage);
const privacyNodes=all($("view-root"));
assert.ok(privacyNodes.some(n=>n.text==="File name hidden"));
assert.ok(!privacyNodes.some(n=>/private-history|🔞 NSFW/.test(n.text||"")));
assert.ok(privacyNodes.some(n=>n.text==="Watch"));
env.setDashboardPrivacy("dashboard_hide_filenames",false);
env.setDashboardPrivacy("dashboard_hide_nsfw_badges",false);

// A primary History poll must leave the loaded auxiliary analytics panel in
// place while its independent secondary request is still in flight.
env.renderHistory({page:1,total:1,items:[legacy],secondaryPending:true});
const analyticsSlot=$("view-root").querySelector(".secondary-panel");
assert.ok(analyticsSlot);
const loadedContent=el("div","analytics-loaded");
analyticsSlot.append(loadedContent);
env.renderHistory({page:1,total:1,items:[legacy],secondaryPending:true});
assert.equal($("view-root").querySelector(".secondary-panel"),analyticsSlot);
assert.equal(analyticsSlot.children[0],loadedContent);

// Live feature switches affect controls even when the history rows did not change.
const flagPage={page:1,total:1,items:[media]};
env.renderHistory(flagPage);
const flagOffTable=withClass($("view-root"),"history-table")[0];
env.renderHistory({...flagPage,job_timeline_enabled:true,storyboard_enabled:true});
const flagOnTable=withClass($("view-root"),"history-table")[0];
assert.notEqual(flagOnTable,flagOffTable);
assert.ok(all(flagOnTable).some(n=>n.text==="Timeline"));
const storyboardJob=withClass(flagOnTable,"history-job")[0];
assert.equal(typeof storyboardJob.events.pointerenter,"function");
const storyboardButton=all(storyboardJob).find(n=>n.text==="Storyboard");
assert.ok(storyboardButton,"Storyboard is explicitly accessible on phones and by keyboard");
assert.equal(storyboardButton.attributes["aria-expanded"],"false");
assert.equal(withClass(storyboardJob,"storyboard-strip").length,0,"render must not eagerly load a strip");
storyboardJob.events.pointerenter({pointerType:"touch"});
assert.equal(withClass(storyboardJob,"storyboard-strip").length,0,"touch hover cannot open a transient strip");
storyboardButton.click();
let strip=withClass(storyboardJob,"storyboard-strip")[0];
assert.ok(strip);
assert.equal(strip.src,"/api/history/storyboard/first");
assert.equal(storyboardButton.attributes["aria-expanded"],"true");
storyboardJob.events.pointerleave({pointerType:"touch"});
assert.equal(withClass(storyboardJob,"storyboard-strip")[0],strip,"a pinned strip remains visible after touch ends");
env.renderHistory({...flagPage,job_timeline_enabled:true,storyboard_enabled:true});
assert.equal(withClass($("view-root"),"history-table")[0],flagOnTable);
assert.equal(withClass(storyboardJob,"storyboard-strip")[0],strip,"ordinary refresh retains pinned strip");
storyboardButton.click();
assert.equal(withClass(storyboardJob,"storyboard-strip").length,0);
assert.equal(storyboardButton.attributes["aria-expanded"],"false");
storyboardJob.events.pointerenter({pointerType:"mouse"});
assert.equal(withClass(storyboardJob,"storyboard-strip")[0],strip,"desktop hover reuses the existing strip");
strip.events.error();
assert.equal(withClass(storyboardJob,"storyboard-strip").length,0);
assert.ok(all(storyboardJob).some(n=>n.text==="Could not load storyboard."));
const retryStoryboard=all(storyboardJob).find(n=>n.text==="Retry storyboard");
assert.ok(retryStoryboard);
retryStoryboard.click();
const retryStrip=withClass(storyboardJob,"storyboard-strip")[0];
assert.ok(retryStrip && retryStrip!==strip);
retryStrip.events.load();
assert.ok(!all(storyboardJob).some(n=>n.text==="Could not load storyboard."));
assert.equal(timers.size,0,"successful storyboard load clears deadline");
retryStrip.events.error();
all(storyboardJob).find(n=>n.text==="Retry storyboard").click();
const slowStrip=withClass(storyboardJob,"storyboard-strip")[0];
assert.ok(slowStrip);
const [slowId, slowTimeout]=[...timers.entries()][0];
timers.delete(slowId); slowTimeout();
assert.equal(slowStrip.src,undefined,"timeout releases old image request");
assert.ok(all(storyboardJob).some(n=>n.text==="Retry storyboard"));
slowStrip.events.load();
assert.ok(all(storyboardJob).some(n=>n.text==="Retry storyboard"),"stale image cannot clear retry UI");


storyboardJob.events.pointerleave({pointerType:"mouse"});
assert.equal(withClass(storyboardJob,"storyboard-strip").length,0);
assert.match(css,/\.storyboard-strip\{[^}]*max-width:100%[^}]*height:auto[^}]*grid-column:1\/-1/,"storyboard strip stays within the mobile card");
env.renderHistory(flagPage);
const flagRestoredTable=withClass($("view-root"),"history-table")[0];
assert.ok(!all(flagRestoredTable).some(n=>n.text==="Timeline"||n.text==="Storyboard"));
assert.equal(withClass(flagRestoredTable,"history-job")[0].events.pointerenter,undefined);

// Pinned storyboard remains open (including the same pending request) when a
// background poll inserts another job. Transient hover is not persisted.
const storyboardPage={...flagPage,job_timeline_enabled:true,storyboard_enabled:true};
env.renderHistory(storyboardPage);
const oldPinnedJob=withClass($("view-root"),"history-job")[0];
all(oldPinnedJob).find(n=>n.text==="Storyboard").click();
const pendingPinned=withClass(oldPinnedJob,"storyboard-strip")[0];
const pendingDeadline=[...timers.keys()][0];
const extraMedia={...media,history_id:"new-job",timestamp:124};
env.renderHistory({...storyboardPage,total:2,items:[extraMedia,media]});
const [newJob,newPinnedJob]=withClass($("view-root"),"history-job");
assert.equal(withClass(newPinnedJob,"storyboard-strip")[0],pendingPinned,"same-page inserted row must not discard a pinned strip");
assert.equal(timers.size,1,"same request and timeout must be reused");
assert.ok(timers.has(pendingDeadline));
assert.equal(withClass(newJob,"storyboard-strip").length,0,"new rows stay lazy");
oldPinnedJob.events.pointerleave({pointerType:"mouse"});
assert.equal(withClass(newPinnedJob,"storyboard-strip")[0],pendingPinned);
pendingPinned.events.load();
assert.equal(timers.size,0);
const pinButton=all(newPinnedJob).find(n=>n.text==="Storyboard");
assert.equal(pinButton.attributes["aria-pressed"],"true");
env.renderHistory({...storyboardPage,total:2,items:[extraMedia,{...media,saved_pct:76}]});
const [,updatedPinnedJob]=withClass($("view-root"),"history-job");
assert.equal(withClass(updatedPinnedJob,"storyboard-strip")[0],pendingPinned,"loaded image survives metric refresh");
assert.equal(all(updatedPinnedJob).find(n=>n.text==="Storyboard"),pinButton);
pendingPinned.events.error();
assert.ok(all(updatedPinnedJob).some(n=>n.text==="Retry storyboard"));
env.renderHistory({...storyboardPage,total:2,items:[extraMedia,{...media,saved_pct:77}]});
const [lastNewJob,lastPinnedJob]=withClass($("view-root"),"history-job");
assert.ok(all(lastPinnedJob).some(n=>n.text==="Retry storyboard"),"failed pin remains explicitly retryable after refresh");
assert.equal(timers.size,0,"failed pin does not silently retry on poll");
pinButton.click();
assert.equal(withClass(lastPinnedJob,"storyboard-strip").length,0);
lastNewJob.events.pointerenter({pointerType:"mouse"});
const transient=withClass(lastNewJob,"storyboard-strip")[0];
assert.ok(transient);
env.renderHistory({...storyboardPage,total:2,items:[extraMedia,{...media,saved_pct:78}]});
assert.equal(timers.size,0,"detached hover request must clear its deadline");
assert.equal(transient.src,undefined,"detached hover request must release source");
assert.equal(withClass($("view-root"),"storyboard-strip").length,0);
const freshJob=withClass($("view-root"),"history-job")[0];
all(freshJob).find(n=>n.text==="Storyboard").click();
const stalePending=withClass(freshJob,"storyboard-strip")[0];
env.renderHistory({...storyboardPage,page:2,total:51,items:[extraMedia]});
assert.equal(timers.size,0,"new page cancels previous pending storyboard");
assert.equal(stalePending.src,undefined);
assert.equal(withClass($("view-root"),"storyboard-strip").length,0);
stalePending.events.error();
assert.equal(withClass($("view-root"),"storyboard-notice").length,0);
all($("view-root")).find(n=>n.text==="Storyboard").click();
env.renderHistory({...flagPage,page:2,items:[extraMedia]});
assert.equal(timers.size,0,"disabling Storyboard cancels pending request");
env.renderHistory({...storyboardPage,page:2,items:[extraMedia]});
all($("view-root")).find(n=>n.text==="Storyboard").click();
const leavingStrip=withClass($("view-root"),"storyboard-strip")[0];
env.stopHistoryStoryboards();
assert.equal(timers.size,0,"route teardown clears pending deadline");
assert.equal(leavingStrip.src,undefined);
leavingStrip.events.load();
assert.equal(withClass($("view-root"),"storyboard-notice").length,0);
// Restore page for subsequent unrelated tests.
state.hist.page=1;

// Keep the rendered chart and summary mounted on an unchanged History poll.
const metricPage={page:1,total:1,items:[media],summary:{total_jobs:1,total_input_bytes:20,total_output_bytes:5,total_saved_bytes:15,avg_ssim:.98},
 daily:Array.from({length:14},(_,i)=>({date:"2026-12-"+String(i+1).padStart(2,"0"),saved_gb:i,jobs:1}))};
env.renderHistory(metricPage);
const kpiBefore=$("view-root").querySelector(".history-kpi-grid"), chartBefore=$("view-root").querySelector(".history-daily-chart");
const initialKpis=kpiBuilds,initialCharts=chartBuilds;
for(let i=0;i<30;i++) env.renderHistory({...metricPage,daily:metricPage.daily.map(d=>({...d,unrelated:i}))});
assert.equal(kpiBuilds,initialKpis,"30 stable polls must not recreate 120 summary cards");
assert.equal(chartBuilds,initialCharts,"30 stable polls must not recreate 30 chart trees");
assert.equal($("view-root").querySelector(".history-kpi-grid"),kpiBefore);
assert.equal($("view-root").querySelector(".history-daily-chart"),chartBefore);
env.renderHistory({...metricPage,summary:{...metricPage.summary,total_saved_bytes:-5}});
assert.notEqual($("view-root").querySelector(".history-kpi-grid"),kpiBefore);
assert.ok(all($("view-root")).some(n=>n.text==="Net Growth"));
assert.equal($("view-root").querySelector(".history-daily-chart"),chartBefore);
const changedKpi=$("view-root").querySelector(".history-kpi-grid");
env.renderHistory({...metricPage,summary:{...metricPage.summary,total_saved_bytes:-5},daily:metricPage.daily.map((d,i)=>i?d:{...d,saved_gb:-.5,jobs:2})});
assert.equal($("view-root").querySelector(".history-kpi-grid"),changedKpi);
assert.notEqual($("view-root").querySelector(".history-daily-chart"),chartBefore);

// A pending export must remain disabled on History polls, with the next click
// using the new snapshot rather than changing the in-flight export.
(async () => {
 const ui = fs.readFileSync(require("node:path").join(require("node:path").dirname(process.argv[2]), "js", "ui.js"), "utf8");
 const realBtn = vm.runInContext(ui.slice(ui.indexOf("const btn = "),ui.indexOf("const makeTable = ")) + "\nbtn;",env);
 const mockBtn = env.btn;
 env.btn = (label,fn,cls,disabledWhen) => cls === "btn sm history-export"
  ? realBtn(label,fn,cls,disabledWhen) : mockBtn(label,fn,cls,disabledWhen);
 let finish, calls = [];
 env.exportHistoryCsv = (count,query) => {
  calls.push({count,query});
  return new Promise(resolve => { finish = resolve; });
 };
 $("view-actions").replaceChildren();
 state.hist.q="first"; state.hist.category="";
 env.renderHistory({page:1,total:51,items:[media]});
 const exportButton = $("view-actions").querySelector(".history-export");
 exportButton.focus();
 for (let i=0;i<30;i++) env.renderHistory({page:1,total:51,items:[media]});
 assert.equal($("view-actions").querySelector(".history-export"),exportButton,"stable polls preserve the focused export button");
 assert.equal(document.activeElement,exportButton);
 const pending = exportButton.events.click();
 assert.equal(exportButton.disabled,true);
 assert.equal(calls[0].count,51);
 assert.equal(calls[0].query,"q=first&category=");
 state.hist.q="second";
 env.renderHistory({page:1,total:62,items:[media]});
 assert.equal($("view-actions").querySelector(".history-export"),exportButton,"poll must not replace in-flight export control");
 assert.equal(exportButton.disabled,true,"poll must not re-enable an in-flight export");
 assert.equal(calls.length,1,"poll must not start a new export");
 finish();
 await pending;
 assert.equal(exportButton.disabled,false);
 const next = exportButton.events.click();
 assert.deepEqual(calls[1],{count:62,query:"q=second&category="},"next click uses latest rendered snapshot");
 env.renderHistory({page:1,total:0,items:[]});
 finish();
 await next;
 assert.equal(exportButton.disabled,true,"empty new snapshot remains disabled after export completion");
 env.renderHistory({page:1,total:1,items:[media]});
 assert.equal(exportButton.disabled,false,"new results enable the same button");
 assert.equal($("view-actions").querySelector(".history-export"),exportButton);
})().catch(error => { console.error(error); process.exitCode = 1; });
