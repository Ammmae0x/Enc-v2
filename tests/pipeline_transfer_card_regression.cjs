"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = fs.readFileSync(process.argv[2], "utf8");
const el = (tag, className, text = "") => ({
 tag, className, text, attributes: {}, children: [],
 append(...nodes) { this.children.push(...nodes); },
 setAttribute(k, value) { this.attributes[k] = value; },
});
const walk = (node) => [node, ...node.children.flatMap(walk)];
const vars = {
 el, svgBar: (value) => ({...el("svg", "progress"), value}),
 fmtDur: (value) => String(value),
};
vm.createContext(vars);
vm.runInContext(app.slice(app.indexOf(" const fmtBytes"), app.indexOf(" const fmtDur")) +
 app.slice(app.indexOf(" function renderPipelineStage("), app.indexOf(" function queueViewport(")) +
 "\nthis.draw = renderPipelineStage;",vars);
const known = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"prefetch", progress:25, current_bytes:312000000, total_bytes:1248000000, speed:"12.37 MiB/s", eta:80,
}));
assert.ok(known.some(e => e.text === "01 · Prefetch"));
assert.ok(known.some(e => e.text === "312.0 MB of 1.25 GB"));
assert.ok(known.some(e => e.value === 25));
assert.ok(known.some(e => e.text === "ETA 80"));

const unknown = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"prefetch", progress:null, current_bytes:312000000, total_bytes:null, speed:"12.37 MiB/s", eta:null,
}));
assert.ok(unknown.some(e => e.text === "312.0 MB downloaded"));
assert.ok(unknown.some(e => e.text === "Total size unknown"));
assert.ok(unknown.some(e => e.attributes["aria-label"] === "Prefetch progress unknown" && e.value === undefined));
assert.ok(!unknown.some(e => e.value === 100 || e.text === "100.0%"));

const foreground = walk(vars.draw("download", "01", "Download", {
 transfer_kind:"foreground", progress:50, current_bytes:1000000, total_bytes:2000000,
}));
assert.ok(foreground.some(e => e.text === "01 · Download"));
assert.ok(foreground.some(e => e.text === "1.00 MB of 2.00 MB"));
