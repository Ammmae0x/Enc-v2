"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(process.argv[2], "utf8");
const env = vm.createContext({});
vm.runInContext(source.slice(source.indexOf("// Formatters"), source.indexOf("const titleCase")) +
 "\nthis.format = {fmtBytes, fmtDur, fmtTime, fmtNum};", env);
const {fmtBytes, fmtDur, fmtTime, fmtNum} = env.format;

for (const unknown of [null, undefined, "", "  ", true, false, [], [1], {}, NaN, Infinity, -Infinity, "N/A"]) {
 assert.equal(fmtBytes(unknown), "—", "unknown size must not look measured: " + String(unknown));
 assert.equal(fmtDur(unknown), "—", "unknown duration must not look measured: " + String(unknown));
 assert.equal(fmtNum(unknown, "×"), "—", "unknown speed must not look measured: " + String(unknown));
}
for (const unknown of [true, false, [], [1], {}, "  ", null, undefined, NaN, Infinity, "N/A"]) {
 assert.equal(fmtTime(unknown), "—", "unknown timestamp must not look like a date: " + String(unknown));
}
assert.equal(fmtBytes(0), "0 B");
assert.equal(fmtBytes("1250000"), "1.25 MB");
assert.equal(fmtBytes(-1250000), "-1.25 MB");
assert.equal(fmtDur(0), "00:00");
assert.equal(fmtDur("3665"), "01:01:05");
assert.equal(fmtDur(-1), "—");
assert.equal(fmtNum(0, "×"), "0.00×");
assert.equal(fmtNum("2.25", "×"), "2.25×");
assert.equal(fmtTime(0), fmtTime("0"));
assert.equal(fmtTime("1800000000"), fmtTime(1800000000));
assert.notEqual(fmtTime("2026-12-24T09:45:00+02:00"), "—");

// The sidebar and overview must render a real zero differently from an
// unavailable sample, while preserving independently measured free bytes.
const path = require("node:path");
const charts = fs.readFileSync(path.join(path.dirname(process.argv[2]), "charts.js"), "utf8");
const router = fs.readFileSync(path.join(path.dirname(process.argv[2]), "router.js"), "utf8");
const elements = new Map();
const node = (tag, attrs = {}) => ({tag, attrs, children: [], append(...args) { this.children.push(...args); }, replaceChildren(...args) { this.children = args; }});
Object.assign(env, {
 $: id => {if (!elements.has(id)) elements.set(id, node(id)); return elements.get(id);},
 el: (tag, cls, text) => Object.assign(node(tag), {className: cls, textContent: text}),
 svg: node,
});
vm.runInContext(source.slice(source.indexOf("const tone = "), source.indexOf("// Pure SVG Charts")) +
 charts.slice(charts.indexOf("const svgGauge ="),charts.indexOf("const svgSpark =")) +
 router.slice(router.indexOf("const badges ="),router.indexOf("const syncNav =")) +
 "\nthis.diskUI={diskDisplayMetrics,svgGauge,updateChrome};",env);
const {diskDisplayMetrics,svgGauge,updateChrome} = env.diskUI;
for(const invalid of [null, {}, {pct: null,used_bytes:null,limit_bytes:null,free_bytes:null},
 {pct:false,used_bytes:false,limit_bytes:100,free_bytes:false}, {pct: "NaN",used_bytes:120,limit_bytes:100}]) {
 const result=diskDisplayMetrics(invalid);
 assert.equal(result.pct,null);
 assert.equal(result.free,null);
}
assert.equal(diskDisplayMetrics({used_bytes:0,limit_bytes:100}).pct,0);
assert.equal(diskDisplayMetrics({used_bytes:0,limit_bytes:100}).free,100);
assert.equal(diskDisplayMetrics({pct:100,free_bytes:0}).free,0);
assert.equal(diskDisplayMetrics({free_bytes:45}).pct,null);
assert.equal(diskDisplayMetrics({free_bytes:45}).free,45);
assert.equal(svgGauge(null).attrs["aria-label"],"Usage unavailable");
assert.equal(svgGauge(null).children.length,2);
assert.equal(svgGauge(0).attrs["aria-label"],"0.0%");
assert.equal(svgGauge(0).children.length,3);
updateChrome({disk:{},memory:{pct:25}});
assert.equal(elements.get("mini-disk-txt").textContent,"— · Free space unavailable");
assert.equal(elements.get("mini-disk-bar").hidden,true);
assert.equal(elements.get("sheet-meters").children[1].textContent,"Disk —");
updateChrome({disk:{pct:100,free_bytes:0},memory:{pct:25}});
assert.equal(elements.get("mini-disk-txt").textContent,"100% · 0 B free");
assert.equal(elements.get("mini-disk-bar").hidden,false);
assert.equal(elements.get("mini-disk-bar").value,100);

// RAM usage is not zero when the sample is absent or invalid, and recovers.
for (const pct of [null, undefined, "", false, true, -1, 101, Infinity, "NaN"]) {
 updateChrome({disk:{pct:30,free_bytes:70},memory:{pct}});
 assert.equal(elements.get("mini-ram-txt").textContent,"— · —");
 assert.equal(elements.get("mini-ram-bar").hidden,true);
 assert.equal(elements.get("sheet-meters").children[0].textContent,"RAM —");
}
updateChrome({disk:{pct:30,free_bytes:70},memory:{pct:0,used_bytes:0}});
assert.equal(elements.get("mini-ram-txt").textContent,"0% · 0 B");
assert.equal(elements.get("mini-ram-bar").hidden,false);
assert.equal(elements.get("mini-ram-bar").value,0);
updateChrome({disk:{pct:30,free_bytes:70},memory:{pct:97,used_bytes:97}});
assert.equal(elements.get("mini-ram-bar").value,97);
assert.ok(elements.get("mini-ram-bar").className.includes("tone-crit"));

// Ordinary views still use minute precision; Timeline can opt into seconds.
assert.equal(fmtTime(1700000000), fmtTime(1700000001));
assert.notEqual(fmtTime(1700000000,true), fmtTime(1700000001,true));
