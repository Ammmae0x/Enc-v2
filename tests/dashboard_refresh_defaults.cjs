"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const code=app.slice(app.indexOf(" const S = {"),app.indexOf(" // HTTP Client"))+"\nthis.state = S;";
function init(values){
 const env = {localStorage:{getItem:key=>Object.hasOwn(values,key)?values[key]:null}};
 vm.runInNewContext(code,env);
 return env.state;
}
const fresh=init({});
assert.equal(fresh.pollMs,5000,"missing preference must not be interpreted as explicit Off");
assert.equal(fresh.liveIntervalMs,5000);
for (const v of ["0","3000","5000","15000"]) assert.equal(init({enc_poll_ms:v}).pollMs,Number(v));
for (const v of ["0","3000","5000","10000"]) assert.equal(init({enc_live_interval_ms:v}).liveIntervalMs,Number(v));
for (const v of [""," ","bad","5001"]) {
 assert.equal(init({enc_poll_ms:v}).pollMs,5000);
 assert.equal(init({enc_live_interval_ms:v}).liveIntervalMs,5000);
}
