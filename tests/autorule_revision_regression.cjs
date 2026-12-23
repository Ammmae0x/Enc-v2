"use strict";
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const source = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const fake = () => ({append(){},replaceChildren(){},addEventListener(){},focus(){},setAttribute(){},querySelector(){return null;}});
let deletion, resolveConfirmation;
const mutations = [];
const context = vm.createContext({
  S: {}, el: fake, $: fake, toast(){},
  btn(name, callback) { if (name === "Delete") deletion = callback; return fake(); },
  makeTable(_headers, items) { return items; },
  confirmDialog: () => new Promise(resolve => { resolveConfirmation = resolve; }),
  mutate: async (...args) => mutations.push(args),
});
vm.runInContext(source.slice(source.indexOf(" const AUTORULE_EDITORS ="),source.indexOf(" let latestRssSnapshot;")),context);
(async () => {
  const first = {total:1,revision:"shown-revision",items:[{index:1,summary:"first",needs_probe:false}]};
  context.renderAutorules(first);
  const confirm = deletion();
  context.renderAutorules({total:1,revision:"other-revision",items:[{index:1,summary:"second",needs_probe:false}]});
  resolveConfirmation(true);
  await confirm;
  assert.equal(mutations[0][0],"/api/autorules/delete");
  assert.equal(mutations[0][1].revision,"shown-revision");
})().catch(error => { console.error(error); process.exitCode=1; });
