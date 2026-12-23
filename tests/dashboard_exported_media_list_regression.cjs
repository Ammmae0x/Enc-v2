"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const app=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]),env=vm.createContext({URL});
vm.runInContext(app.slice(app.indexOf(" function parseExportedMediaList("),app.indexOf(" function previewExportedMediaList(")),env);
const parse=text=>JSON.parse(JSON.stringify(env.parseExportedMediaList(text)));
const list=Array.from({length:100},(_,i)=>`https://media.example.test/clip${i}.mp4`);
const result=parse(["#EXTM3U",...list,"# comment",list[0]+"#t=3","https://media.example.test/profile","https://media.example.test/live.m3u8","file:///tmp/clip.mp4","https://user:secret@media.example.test/clip.mp4","not a URL"].join("\r\n"));
assert.equal(result.entries.length,100);assert.deepEqual(result.entries.map(x=>x.url),list);
assert.equal(result.duplicates,1);assert.equal(result.invalid,5);
assert.deepEqual(parse("https://media.example.test/a%20b.WEBM?format=hd#fragment").entries,[{url:"https://media.example.test/a%20b.WEBM?format=hd",name:"a b.WEBM"}]);
assert.throws(()=>parse("x".repeat(65537)),/too large/);
assert.throws(()=>parse(Array.from({length:201},(_,i)=>`https://media.example.test/${i}.mkv`).join("\n")),/200/);

// Run the local selection lifecycle without a browser as part of ordinary CI.
const el=(tag,cls,text)=>({tag,cls,textContent:text||"",children:[],events:{},value:"",open:true,
 append(...nodes){this.children.push(...nodes)},replaceChildren(...nodes){this.children=nodes},
 setAttribute(k,v){this[k]=v},addEventListener(k,fn){this.events[k]=fn},close(){this.open=false;this.events.close?.()}});
let dialog, prepared=[];
Object.assign(env,{el,studio:()=>dialog=el("dialog"),DASHBOARD_PRIVACY:{dashboard_hide_filenames:false}});
vm.runInContext(app.slice(app.indexOf(" function previewExportedMediaList("),app.indexOf(" function downloadLink(")),env);
const walk=(node)=>[node,...node.children.flatMap(walk)];
const find=(key,value)=>walk(dialog).find(n=>n[key]===value);
(async()=>{
 env.previewExportedMediaList(url=>{prepared.push(url);return true;});
 const source=find("aria-label","Exported direct media URLs"),file=find("aria-label","Open exported media list");
 const prepare=find("textContent","Prepare one job"),output=find("aria-label","Selected direct media URLs");
 const checks=()=>walk(dialog).filter(n=>n.type==="checkbox");
 source.value=list.slice(0,3).join("\n");source.events.input();
 checks()[1].checked=true;checks()[1].events.change();
 assert.equal(output.value,list[1]);
 source.value=[list[1],list[0],list[3]].join("\n");source.events.input();
 assert.equal(checks()[0].checked,true,"editing must keep selection by URL rather than index");
 assert.equal(output.value,list[1]);
 let resolveRead;file.files=[{size:100,text:()=>new Promise(resolve=>{resolveRead=resolve})}];
 const pending=file.events.change();
 assert.equal(prepare.disabled,true,"reading blocks selection preparation");
 assert.equal(output.value,"");assert.equal(checks()[0].disabled,true);
 prepare.events.click();assert.equal(prepared.length,0);
 source.value=[list[1],list[4]].join("\n");source.events.input();
 assert.equal(prepare.disabled,false);
 resolveRead(list[0]);await pending;
 assert.equal(source.value,[list[1],list[4]].join("\n"),"late read cannot overwrite newer manual edit");
 assert.equal(output.value,list[1]);
 // File replacement intentionally clears selection, even if it repeats URL.
 file.files=[{size:100,text:async()=>list[1]}];await file.events.change();
 assert.equal(output.value,"");assert.equal(prepare.disabled,true);
 checks()[0].checked=true;checks()[0].events.change();prepare.events.click();
 assert.deepEqual(prepared,[list[1]]);
})().catch(e=>{console.error(e);process.exitCode=1;});
