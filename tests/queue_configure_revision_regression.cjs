"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = fs.readFileSync(process.argv[2], "utf8");
const make = (tag, cls="", text="") => ({
 tag, cls, text, value:"", children:[], append(...xs){this.children.push(...xs);},
 replaceChildren(...xs){this.children=xs;}, get childElementCount(){return this.children.length;},
 close(){this.closed=true;this.open=false;},
});
const walk = n=>[n,...n.children.flatMap(walk)];
let dialog, current, sent=[], requests=[], conflictOnce=false, deferQueue=false, resolveQueue;
const env=vm.createContext({
 studio:()=>dialog=Object.assign(make("dialog"),{open:true}),el:make,
 choices:(options,value)=>Object.assign(make("select"),{options,value:String(value??"")}),
 field:(label,control)=>{const n=make("field","",label);n.append(control);return n;},
 btn:(label,click)=>Object.assign(make("button","",label),{click}),
 req:async path=>{
  requests.push(path);
  if(path.startsWith("/api/queue/inspect")) return {inspection:{audio:[],subtitles:[]}};
  if(path==="/api/queue") return deferQueue ? new Promise(resolve=>{resolveQueue=resolve;}) : current;
  throw Error("Unexpected endpoint "+path);
 },
 mutate:async(path,body)=>{
  sent.push({path,body:{...body}});
  if(conflictOnce){conflictOnce=false;current={...current,revision:current.revision+1};throw Error("State changed");}
  if(body.revision!==current.revision)throw Error("State changed");
 },
});
if(app.includes(" function queuePresetOptions(")) vm.runInContext(app.slice(app.indexOf(" function queuePresetOptions("),app.indexOf(" function choices(")),env);
vm.runInContext(app.slice(app.indexOf(" async function configureJob("),app.indexOf(' let selectedJob =')),env);
const item={id:"job-id",name:"episode.mkv",active:false,preset:"fast",rename:"",ladder:null,
 target_size:"150MB",target_size_label:"150 MiB",spoiler:null,audio_map:null,sub_map:null,subtitle_mode:null};
const open=async(state)=>{
 current=state;sent=[];requests=[];
 await env.configureJob(item,{presets:["fast","slow"],items:[item],revision:10});
 const rename=walk(dialog).find(n=>n.tag==="field"&&n.text==="Rename").children[0];
 rename.value="my-title.mkv";
 return {save:walk(dialog).find(n=>n.tag==="button"&&n.text==="Save changes").click,rename};
};
(async()=>{
 let form=await open({revision:11,items:[{...item,position:7,size_bytes:100}, {id:"other"}]});
 await form.save();
 assert.equal(sent[0].body.revision,11,"unrelated queue movement must not invalidate the unchanged job draft");
 assert.equal(sent[0].body.rename,"my-title.mkv");
 assert.equal(dialog.closed,true);
 form=await open({revision:12,items:[{...item,preset:"slow"}]});
 await assert.rejects(form.save(),/settings changed/i);
 assert.equal(sent.length,0,"never overwrite a concurrent edit using a refreshed revision");
 assert.equal(form.rename.value,"my-title.mkv");
 for(const items of [[],[{...item,active:true}]]){
  form=await open({revision:13,items});
  await assert.rejects(form.save(),/no longer pending/i);
  assert.equal(sent.length,0);
 }
 form=await open({revision:20,items:[{...item}]});
 conflictOnce=true;
 await assert.rejects(form.save(),/State changed/);
 assert.equal(form.rename.value,"my-title.mkv");
 await form.save();
 assert.equal(sent[1].body.revision,21,"retry must read the new revision without losing a draft");
 assert.equal(sent[1].body.rename,"my-title.mkv");
 form=await open({revision:30,items:[{...item}]});
 deferQueue=true;
 const pending=form.save();
 dialog.close();resolveQueue(current);await pending;
 assert.equal(sent.length,0,"closing during the new read must not submit a delayed change");
 deferQueue=false;
 const missing={...item,preset:"removed-preset"};
 current={revision:40,items:[missing]};
 await env.configureJob(missing,{presets:["fast"],revision:40});
 const stale=walk(dialog).find(n=>n.tag==="field"&&n.text==="Preset").children[0];
 assert.ok(stale.options.some(([v,label])=>v==="removed-preset"&&/unavailable/i.test(label)));
 assert.equal(stale.value,"removed-preset");
 await walk(dialog).find(n=>n.tag==="button"&&n.text==="Save changes").click();
 assert.equal("preset" in sent.at(-1).body,false,"saving another field must not submit the missing preset or silently clear it");
 await env.configureJob(missing,{presets:["fast"],revision:40});
 walk(dialog).find(n=>n.tag==="field"&&n.text==="Preset").children[0].value="";
 await walk(dialog).find(n=>n.tag==="button"&&n.text==="Save changes").click();
 assert.equal(sent.at(-1).body.preset,"","explicitly choosing Default clears the missing override");
})().catch(error=>{console.error(error);process.exitCode=1;});
