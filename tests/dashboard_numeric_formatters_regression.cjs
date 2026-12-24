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
