"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const src = fs.readFileSync(path.join(__dirname, "../bot/web/js/views/history.js"), "utf8");
class Element {
 constructor(tag, cls = "", text = "") { Object.assign(this,{tag,cls,textContent:text,children:[],events:{},attrs:{},hidden:false}); }
 append(...nodes) { this.children.push(...nodes); }
 replaceChildren(...nodes) { this.children = nodes; }
 addEventListener(name, fn) { this.events[name] = fn; }
 setAttribute(name,value) { this.attrs[name] = value; }
 removeAttribute(name) { if (name === "src") delete this.src; else delete this.attrs[name]; }
}
const el = (...args) => new Element(...args);
const timers = new Map(); let seq = 0;
const env = vm.createContext({
 el, studio: () => el("dialog"), btn: (label,click,cls) => Object.assign(el("button",cls,label),{click}),
 DASHBOARD_PRIVACY:{dashboard_hide_filenames:true}, URLSearchParams,
 setTimeout:(fn,ms) => {timers.set(++seq,{fn,ms});return seq;}, clearTimeout:id=>timers.delete(id),
});
vm.runInContext(src.slice(src.indexOf("async function openWrappedModal("), src.indexOf("function attachStoryboardHover(")),env);
(async()=>{
 const modal=await env.openWrappedModal(), [actions,status,body]=modal.children;
 const [weekly,monthly,retry]=actions.children;
 const first=body.children[0], firstTimer=[...timers.values()][0];
 assert.equal(timers.size,1,"a hung image has a deadline");
 assert.ok(firstTimer.ms>0&&firstTimer.ms<=30000);
 monthly.click();
 const second=body.children[0];
 assert.equal(first.src,undefined);
 assert.equal(timers.size,1,"switching cancels the prior timer");
 first.events.load();
 firstTimer.fn();
 assert.equal(status.textContent,"Preparing report…","stale callback cannot change current state");
 assert.equal(second.hidden,true);
 const secondTimer=[...timers.entries()][0];timers.delete(secondTimer[0]);secondTimer[1].fn();
 assert.match(status.textContent,/timed out/i);
 assert.equal(retry.hidden,false);
 assert.equal(second.src,undefined);
 second.events.error();
 assert.match(status.textContent,/timed out/i,"removed image must not replace deadline message");
 retry.click();
 const third=body.children[0];
 assert.match(third.src,/period=monthly&hide_filename=1/);
 assert.equal(timers.size,1);
 const thirdTimer=[...timers.values()][0];
 third.events.load();
 thirdTimer.fn();
 assert.equal(third.hidden,false);
 assert.equal(status.textContent,"");
 assert.equal(timers.size,0);
 weekly.click();
 assert.equal(timers.size,1);
 body.children[0].events.error();
 assert.equal(timers.size,0);
 assert.equal(status.textContent,"Could not load Wrapped report.");
 assert.equal(retry.hidden,false);
 retry.click();
 assert.equal(timers.size,1);
 modal.events.close();
 assert.equal(timers.size,0);
 assert.equal(body.children[0].src,undefined);
 console.log("Wrapped deadline, stale events, retry and close verified");
})().catch(error=>{console.error(error);process.exitCode=1;});
