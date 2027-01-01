"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../bot/web/js/views/history.js"), "utf8");
const el = (tag, cls = "", text = "") => ({
 tag, cls, text, children: [], events:{}, attrs:{},
 append(...items) { this.children.push(...items); },
 replaceChildren(...items) {this.children=items;},
 addEventListener(event,fn){this.events[event]=fn;},
 setAttribute(key,value){this.attrs[key]=value;},
});
const requested = [], dialogs=[];
const env = vm.createContext({
 el, studio: () => {const d=el("dialog");dialogs.push(d);return d;},
 btn: (label,click) => Object.assign(el("button", "", label),{click}),
 req: async url => {throw new Error("Unexpected direct request: "+url);},
 reqSnapshot: (url, signal) => new Promise((resolve,reject)=>requested.push({url,signal,resolve,reject})),
 AbortController, encodeURIComponent, fmtTime:(value,seconds)=>"time:"+value+(seconds?" (seconds)":""),
});
vm.runInContext(source.slice(source.indexOf("const HISTORY_AUTOSUB_TAGS"), source.indexOf("function renderHistory(")), env);
vm.runInContext(source.slice(source.indexOf("async function openTimelineModal("), source.indexOf("async function openWrappedModal(")), env);
const data={enabled:true, items:[{job_id:"job", meta:{history_id:"later", history_ids:["first/id", "later"],preset:"preset-b",crf:27}, events:[
 {stage:"encoded",duration_ms:111}, {stage:"delivered",history_id:"first/id",duration_ms:10},
 {stage:"encoded",duration_ms:999}, {stage:"delivered",history_id:"later",duration_ms:20},
]}]};
const descendants = node => [node, ...node.children.flatMap(descendants)];
const texts = node => descendants(node).map(n=>n.text).join("\n");
(async () => {
 assert.equal(env.historyQualityWarning({quality_below_threshold:true,ssim:.9239,quality_warning_threshold:.93}), "Low SSIM · 0.9239 < 0.93");
 assert.equal(env.historyQualityWarning({quality_below_threshold:true,ssim:.93,quality_warning_threshold:.93}), null);
 assert.equal(env.historyQualityWarning({quality_below_threshold:true,ssim:.95,quality_warning_threshold:.93}), null);
 assert.equal(env.historyQualityWarning({quality_below_threshold:true,ssim:.9,quality_warning_threshold:"https://private.example"}), "Low SSIM");
 assert.equal(env.historyQualityWarning({quality_below_threshold:true,ssim:.9}), "Low SSIM");
 assert.equal(env.historyQualityWarning({quality_below_threshold:false,ssim:.8,quality_warning_threshold:.93}), null);
 assert.equal(env.historyQualityWarning({quality_below_threshold:false,ssim:.963114,quality_warning_threshold:.93,quality_worst_ssim:.889343,quality_local_below_threshold:true,quality_low_window_count:1,quality_sample_windows:3}), "Local SSIM · 0.889343 < 0.93 (1/3 windows)");
 assert.equal(env.historyQualityWarning({quality_below_threshold:false,ssim:.963114,quality_warning_threshold:.93,quality_worst_ssim:.889343,quality_local_below_threshold:true,quality_low_window_count:9,quality_sample_windows:3}), null);
 assert.equal(env.historyAutosubBadge(null), null);
 assert.equal(env.historyAutosubBadge({mode:"off",status:"off",origin:"global"})[1], "Auto-Sub off (global)");
 assert.equal(env.historyAutosubBadge({mode:"soft",status:"planned",output_tag_status:"matching_track_present"})[1],
              "SoftSub: EN subtitle tag present");
 assert.equal(env.historyAutosubBadge({mode:"soft",status:"planned",output_tag_status:"tag_absent"})[1],
              "SoftSub: expected EN tag absent");
 assert.equal(env.historyAutosubBadge({mode:"soft",status:"not_generated",output_tag_status:"matching_track_present"})[1],
              "SoftSub: no generated SRT");
 assert.equal(env.historyAutosubBadge({mode:"hard",status:"planned"})[1], "HardSub planned (output unverified)");
 assert.ok(!env.historyAutosubBadge({mode:"soft",status:"<script>secret</script>"})[1].includes("secret"));
 const opening=env.openTimelineModal("first/id", {history_id:"first/id",preset:"preset-a",crf:23,
  auto_sub:{mode:"soft",status:"planned",output_tag_status:"matching_track_present"}});
 assert.equal(requested[0]?.url,"/api/timelines?job_id=first%2Fid");
 assert.match(dialogs[0].children[0].children[0].text,/Loading timeline/);
 requested[0].resolve(data);
 const dialog=await opening;
 assert.match(texts(dialog), /Selected History result/);
 assert.match(texts(dialog), /preset-a/);
 assert.match(texts(dialog), /CRF 23/);
 assert.match(texts(dialog), /SoftSub: EN subtitle tag present/);
 assert.match(texts(dialog), /delivered · 10ms/);
 assert.doesNotMatch(texts(dialog), /999ms|delivered · 20ms|preset-b|CRF 27|Replay with/);
 const whole=descendants(dialog).find(n=>n.text==="Show whole job");
 assert.ok(whole);
 whole.click();
 assert.match(texts(dialog), /Whole job/);
 assert.doesNotMatch(texts(dialog), /EN subtitle tag present/);
 assert.match(texts(dialog), /999ms/);
 assert.ok(descendants(dialog).some(n=>n.text==="Replay with Preset/CRF"));
 descendants(dialog).find(n=>n.text==="Show selected result").click();
 assert.doesNotMatch(texts(dialog), /999ms|Replay with/);

 const another=env.openTimelineModal("first/id");
 requested[1].reject(new Error("Dashboard update timed out"));
 const failed=await another;
 const body=failed.children[0];
 assert.match(body.children[0].text,/timed out/);
 const retry=body.children.find(x=>x.text==="Retry");
 assert.ok(retry);
 const retried=retry.click();
 assert.match(body.children[0].text,/Loading timeline/);
 requested[2].resolve(data);
 await retried;
 assert.match(texts(body),/delivered · 10ms/);
 const closing=env.openTimelineModal("first/id");
 const closed=dialogs[2];
 closed.events.close();
 assert.equal(requested[3].signal.aborted,true);
 requested[3].resolve(data);
 await closing;
 assert.equal(closed.children.length,1,"no replay controls mounted on a closed dialog");
 const aged=env.openTimelineModal("first/id");
 requested[4].resolve({enabled:true,items:[{...data.items[0],events:[{stage:"encoded",duration_ms:999},{stage:"delivered",history_id:"later",duration_ms:20}]}]});
 const agedDialog=await aged;
 assert.match(texts(agedDialog),/delivery event is no longer retained/i);
 assert.doesNotMatch(texts(agedDialog),/999ms|20ms|preset-b|CRF 27|Replay with/);
 assert.equal(descendants(agedDialog).filter(n=>n.tag==="input").length,0);
 const direct=env.openTimelineModal("job");
 requested[5].resolve({enabled:true,items:[{...data.items[0],events:[
  {stage:"downloaded",detail:"Cached input reused",ts:90},
  {stage:"qa_checked",detail:"Final output validation passed",ts:100},
  {stage:"gallery",detail:"sent"},
  {stage:"gallery",detail:"degraded"},
  {stage:"gallery",detail:"skipped:quiet_mode"},
  {stage:"gallery",detail:"skipped:missing_output"},
  {stage:"gallery",detail:"skipped:ram_gate_deferred"},
  {stage:"gallery",detail:"failed:empty_extraction"},
  {stage:"gallery",detail:"failed:upload_failed"},
  {stage:"gallery",detail:"failed:exception"},
  {stage:"gallery",detail:"arbitrary hidden fixture"},
  {stage:"failed",detail:"arbitrary hidden fixture"},
  ...data.items[0].events
 ]}]});
 const wholeText=texts(await direct);
 assert.match(wholeText,/999ms/,"explicit whole job identity still shows all events");
 assert.match(wholeText,/Cached input reused/);
 assert.match(wholeText,/Final output validation passed/);
 assert.doesNotMatch(wholeText,/arbitrary hidden fixture/);
 for (const label of ["Gallery sent", "Gallery sent (low-memory mode)", "Skipped: quiet mode",
  "Skipped: output unavailable", "Skipped: memory pressure", "Failed: no screenshots",
  "Failed: gallery upload", "Failed: gallery processing", "Gallery outcome unknown"]) {
  assert.ok(wholeText.includes(label), "Missing gallery receipt label: "+label);
 }
 const unavailable=env.openTimelineModal("first/id");
 requested[6].resolve({enabled:true,available:false,items:[]});
 const unavailableDialog=await unavailable;
 assert.match(texts(unavailableDialog),/temporarily unavailable/i);
 const recover=descendants(unavailableDialog).find(n=>n.text==="Retry");
 assert.ok(recover);
 const retrying=recover.click();
 requested[7].resolve({enabled:true,available:true,items:[{...data.items[0],events:[
  null,{stage:"delivered",history_id:"first/id",duration_ms:10,ts:1234}
 ]}]});
 await retrying;
 assert.match(texts(unavailableDialog),/time:1234/);
 assert.doesNotMatch(texts(unavailableDialog),/undefined|—ms/);
 const recovered=env.openTimelineModal("first/id");
 requested[8].resolve({enabled:true,available:true,items:[
  {job_id:"wrong",meta:{history_ids:["first/id"]},events:[{stage:"encoded",duration_ms:999}]},
  {job_id:"old",meta:{},events:[{stage:"delivered",history_id:"first/id",duration_ms:13},{stage:"encoded",duration_ms:444}]}
 ]});
 const recoveredDialog=await recovered;
 assert.match(texts(recoveredDialog),/delivered · 13ms/,"retained receipt is stronger evidence than stale metadata");
 assert.doesNotMatch(texts(recoveredDialog),/999ms|444ms/);
 const noMeta=env.openTimelineModal("first/id");
 requested[9].resolve({enabled:true,items:[{job_id:"old",events:[{stage:"delivered",history_id:"first/id",duration_ms:14}]}]});
 assert.match(texts(await noMeta),/delivered · 14ms/,"retained exact delivery does not require metadata");
 const notDelivery=env.openTimelineModal("first/id");
 requested[10].resolve({enabled:true,items:[{job_id:"old",events:[{stage:"encoded",history_id:"first/id",duration_ms:444}]}]});
 assert.match(texts(await notDelivery),/No retained timeline/,"non-delivery events cannot establish result identity");

 const chron=env.openTimelineModal("job");
 requested[11].resolve({enabled:true,items:[{job_id:"job",events:[
  {stage:"delivered",ts:1700000006,duration_ms:7204125},
  {stage:"downloaded",ts:1700000001,duration_ms:2500},
  {stage:"encoded",ts:"1700000003",duration_ms:15},
  {stage:"qa_checked",ts:1700000003,duration_ms:0}
 ]}]});
 const chronText=texts(await chron);
 assert.ok(chronText.indexOf("downloaded ·") < chronText.indexOf("encoded ·"));
 assert.ok(chronText.indexOf("encoded ·") < chronText.indexOf("qa_checked ·"),"ties preserve recorded order");
 assert.ok(chronText.indexOf("qa_checked ·") < chronText.indexOf("delivered ·"));
 assert.match(chronText,/downloaded · 2\.5s/);
 assert.match(chronText,/delivered · 2h 0m 4\.125s/);
 assert.match(chronText,/qa_checked · 0ms/);
 assert.match(chronText,/time:1700000001 \(seconds\)/);
 assert.match(chronText,/Chronological order/);
 const partial=env.openTimelineModal("job");
 requested[12].resolve({enabled:true,items:[{job_id:"job",events:[
  {stage:"encoded",ts:1700000005,duration_ms:1e300},
  {stage:"gallery",ts:-1},
  {stage:"probed",ts:1700000001,duration_ms:-1}
 ]}]});
 const partialText=texts(await partial);
 assert.ok(partialText.indexOf("encoded ·") < partialText.indexOf("gallery ·"));
 assert.ok(partialText.indexOf("gallery ·") < partialText.indexOf("probed ·"));
 assert.match(partialText,/Recorded order/);
 assert.match(partialText,/Timestamp unavailable/);
 assert.match(partialText,/encoded · — · RAM/);
 assert.doesNotMatch(partialText,/time:-1|1e\+300/);

})().catch(error => {console.error(error); process.exitCode=1;});
