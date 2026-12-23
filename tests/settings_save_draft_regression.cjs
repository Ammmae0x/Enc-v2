"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
let focused;
class Node {
 constructor(tag,cls="",text=""){Object.assign(this,{tag,cls,text,children:[],value:"",events:{},attrs:{},disabled:false});}
 setAttribute(name,value){this.attrs[name]=String(value);}
 focus(options){focused=this;this.focusOptions=options;}
 get textContent(){return this.text;}
 set textContent(value){this.text=value;}
 addEventListener(name,fn){this.events[name]=fn;}
 append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this.children=[...nodes];}
 add(node){this.append(node);}
 querySelectorAll(selector){const tags=selector.split(/,\s*/);return walk(this).slice(1).filter(n=>tags.includes(n.tag));}
}
const root=new Node("div"),actions=new Node("div");
const walk=n=>[n,...n.children.flatMap(walk)];
const el=(...args)=>new Node(...args);
let reject,resolve,requests=[],dialog;
const S={view:"settings",setCat:"general",setSearch:"",pending:{b:true}};
const data={values:{a:"original",b:false},choices:{a:["original","encoded"]},profiles:["balanced"]};
const req=(...args)=>{requests.push(args);return new Promise((res,rej)=>{resolve=res;reject=rej;});};
const env={S,$:id=>id==="view-root"?root:actions,el,btn:(label,click)=>Object.assign(el("button","",label),{click}),
 GROUPS:[{id:"general",label:"General",keys:["a","b","c","d"]},{id:"privacy",label:"Dashboard Privacy",keys:["dashboard_hide_filenames","dashboard_hide_nsfw_badges"]}],PREVIEW_SOURCE_SETTINGS:{},PREVIEW_SOURCE_OPTIONS:{},
 titleCase:String,Option:function(label,value){return Object.assign(el("option","",label),{value});},req,
 confirmDialog:async d=>{dialog=d;return true;},toast:()=>{},refresh:async()=>{env.draw({...data,values:{a:"encoded",b:true}});},
 mutate:async(path,payload)=>req(path,payload)};
vm.createContext(env);
vm.runInContext(app.slice(app.indexOf(" const DASHBOARD_PRIVACY_SETTINGS ="), app.indexOf(" // HTTP Client")), env);
const start=app.includes(" let latestSettingsData;")?app.indexOf(" let latestSettingsData;"):app.indexOf(" function renderSettings(");
vm.runInContext(app.slice(start,app.indexOf(" // Polling & Lifecycle"))+"\nthis.draw=renderSettings;",env);
const find=label=>walk(root).find(n=>n.text===label);
const input=()=>walk(root).find(n=>n.tag==="select");
const settle=()=>new Promise(r=>setImmediate(r));
const assertSettingLabels=()=>{
 const fields=walk(root).filter(n=>n.cls==="setting-row"||n.cls==="setting-row dirty");
 const ids=new Set();
 for(const row of fields){
  const label=walk(row).find(n=>n.tag==="label");
  const ctrl=walk(row.children[1]).find(n=>["input","select"].includes(n.tag));
  assert.ok(label?.attrs.for,"visible setting text must be a native label");
  assert.equal(label.attrs.for,ctrl.attrs.id);
  assert.ok(!ids.has(ctrl.attrs.id),"setting IDs must be unique");
  ids.add(ctrl.attrs.id);
  const help=walk(row).find(n=>n.attrs.id===ctrl.attrs["aria-describedby"]);
  assert.equal(help?.tag,"small","each control must expose its visible help text");
 }
 assert.ok(fields.length);
};
(async()=>{
 env.draw(data);
 assertSettingLabels();
 const tabs=walk(root).find(n=>n.cls==="subtabs");
 assert.equal(tabs.attrs.role,"group");
 assert.equal(tabs.attrs["aria-label"],"Settings categories");
 assert.equal(tabs.children[0].attrs["aria-pressed"],"true");
 const privacyTab=walk(root).find(n=>n.cls==="subtab" && n.text.startsWith("Dashboard Privacy"));
 privacyTab.events.click();
 assertSettingLabels();
 assert.equal(focused?.attrs["aria-pressed"],"true","category focus survives rebuilding the controls");
 assert.equal(focused?.focusOptions.preventScroll,true);
 const hideName=walk(root).filter(n=>n.tag==="input"&&n.type==="checkbox")[0];
 const hideNsfw=walk(root).filter(n=>n.tag==="input"&&n.type==="checkbox")[1];
 hideName.checked=true;hideName.events.change();
 assert.equal(env.dashboardPrivacyProjection("/api/queue",{items:[{name:"secret.mkv",category:"nsfw"}]}).items[0].name,"File name hidden");
 assert.equal(env.dashboardPrivacyProjection("/api/queue",{items:[{name:"secret.mkv",category:"nsfw"}]}).items[0].category,"nsfw");
 hideNsfw.checked=true;hideNsfw.events.change();
 assert.equal(env.dashboardPrivacyProjection("/api/queue",{items:[{name:"secret.mkv",category:"nsfw"}]}).items[0].category,null);
 assert.equal(requests.length,0,"browser-only toggles must not POST server settings");
 assert.deepEqual(S.pending,{b:true},"privacy controls must not alter pending runtime settings");
 hideName.checked=false;hideName.events.change();
 hideNsfw.checked=false;hideNsfw.events.change();
 walk(root).find(n=>n.cls==="subtab" && n.text.startsWith("General")).events.click();
 const search=()=>walk(root).find(n=>n.tag==="input"&&n.type==="search");
 const profileHost=()=>root.children[2];
 const category=()=>walk(root).find(n=>n.cls==="subtab");
 assert.equal(Boolean(profileHost().hidden),false);
 assert.ok(find("Apply Profile"));
 search().value="a";search().events.input();
 assert.equal(Boolean(profileHost().hidden),true,"Typing a filter must hide the unrelated profile grid immediately");
 const searchNode=search();
 search().value="";search().events.input();
 assert.equal(Boolean(profileHost().hidden),false,"Clearing the filter must restore profiles immediately");
 assert.equal(search(),searchNode,"Typing must retain the same search input/focus");
 S.setSearch="a";env.draw(data);
 assert.equal(Boolean(profileHost().hidden),true);
 search().value="";search().events.input();
 assert.equal(Boolean(profileHost().hidden),false,"Clearing an initially active filter restores profiles too");
 assert.ok(find("Apply Profile"));
 assert.match(category().text,/•/,"Unsaved category should have a marker");
 const checkbox=()=>walk(root).find(n=>n.tag==="input"&&n.type==="checkbox");
 checkbox().checked=false;checkbox().events.change();
 assert.doesNotMatch(category().text,/•/,"Reverting a field must immediately clear the category marker");
 checkbox().checked=true;checkbox().events.change();
 assert.match(category().text,/•/,"New edit must immediately show the category marker");
 const apply=find("Apply Profile").click();
 await settle();
 assert.equal(S.pending.b,true,"profile request must not discard pending edits before success");
 assert.match(dialog.body,/unsaved/i);
 assert.equal(input().disabled,true,"settings must not accept changes while a mutation is running");
 reject(new Error("Temporary failure"));
 await assert.rejects(apply,/Temporary failure/);
 assert.equal(S.pending.b,true);
 assert.equal(input().disabled,false);
 input().value="encoded";input().events.change();
 assert.equal(S.pending.a,"encoded");
 const failedSave=find("Save Changes").click();
 assert.equal(input().disabled,true);
 assert.equal(requests.length,2);
 reject(new Error("Save failed"));
 await assert.rejects(failedSave,/Save failed/);
 assert.equal(S.pending.a,"encoded");
 assert.equal(S.pending.b,true);
 assert.equal(input().disabled,false);
 const save=find("Save Changes").click();
 assert.equal(requests.length,3);
 env.draw(data); // navigate back / refresh while request still outstanding
 assert.equal(input().disabled,true);
 resolve({ok:true});await save;
 assert.equal(Object.keys(S.pending).length,0);
 assert.equal(input().value,"encoded");
 assert.equal(input().disabled,false);

 // Typing into a native text/number setting does not fire change until
 // blur. Tab-return/runtime refresh must not discard these unblurred edits.
 const editable={...data,values:{...data.values,c:"old",d:42}};
 env.draw(editable);
 assertSettingLabels();
 const textSetting=()=>walk(root).find(n=>n.tag==="input"&&n.type==="text");
 const numberSetting=()=>walk(root).find(n=>n.tag==="input"&&n.type==="number");
 textSetting().value="new value";textSetting().events.input?.();
 numberSetting().value="37";numberSetting().events.input?.();
 assert.equal(S.pending.c,"new value","text draft captured before blur");
 assert.equal(S.pending.d,37,"numeric draft captured before blur");
 const saveButton=find("Save Changes");
 textSetting().value="new value!";textSetting().events.input?.();
 assert.equal(S.pending.c,"new value!");
 assert.equal(find("Save Changes"),saveButton,"editing an already-dirty setting does not remount the save controls");
 env.draw(editable);
 assertSettingLabels();
 assert.equal(textSetting().value,"new value!");
 assert.equal(numberSetting().value,"37");
 numberSetting().value="42";numberSetting().events.input?.();
 assert.ok(!Object.hasOwn(S.pending,"d"),"reverting numeric draft clears pending entry");
 textSetting().value="old";textSetting().events.input?.();
 assert.ok(!Object.hasOwn(S.pending,"c"),"reverting text draft clears pending entry");
})().catch(e=>{console.error(e);process.exitCode=1;});
