"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const app=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const doc={activeElement:null}, walk=n=>[n,...n.children.flatMap(walk)];
class Node {
 constructor(tag,cls="",text=""){Object.assign(this,{tag,cls,text,children:[],value:"",dataset:{},events:{},disabled:false,parent:null});}
 get parentNode(){return this.parent;}
 setAttribute(){}
 addEventListener(k,f){this.events[k]=f;}
 append(...nodes){for(const n of nodes){if(n.parent)n.remove();n.parent=this;this.children.push(n);}}
 insertBefore(node,sibling){assert.ok(this.children.includes(sibling));if(node.parent)node.remove();node.parent=this;this.children.splice(this.children.indexOf(sibling),0,node);}
 remove(){this.parent.children=this.parent.children.filter(n=>n!==this);this.parent=null;}
 replaceChildren(...nodes){for(const n of this.children)n.parent=null;this.children=[];this.append(...nodes);}
 focus(options){doc.activeElement=this;this.focusOptions=options;this.focusCalls=(this.focusCalls||0)+1;}
 setSelectionRange(a,b,d){Object.assign(this,{selectionStart:a,selectionEnd:b,selectionDirection:d});}
 querySelector(s){const role=s.match(/data-role="([^"]+)"/)?.[1];return walk(this).find(n=>n.dataset.role===role)||null;}
 querySelectorAll(s){const tags=s.split(/,\s*/);return walk(this).filter(n=>tags.includes(n.tag));}
}
const root=new Node("div"),actions=new Node("div"),el=(...args)=>new Node(...args);
const S={view:"presets",preForm:false,preEdit:null};
const initial={active:{},catalog:[{name:"fast",description:"old",command:"old cmd",active:false,custom:true}]};
let resolve,reject,requests=[],toasts=[],allowDiscard=true,confirmations=0,composerBase=null;
const env={S,openPresetComposer:command=>{composerBase=command;},$:id=>id==="view-root"?root:actions,el,document:doc,window:{scrollTo(){}},
 btn:(label,click,cls)=>Object.assign(el("button",cls,label),{click}),
 fmtNum:v=>String(v),toast:(...args)=>toasts.push(args),
 req:(path,body)=>{requests.push({path,body});return new Promise((res,rej)=>{resolve=res;reject=rej;});},
 refresh:async()=>env.draw(initial),mutate:async()=>{},confirmDialog:async()=>{confirmations++;return allowDiscard;}};
vm.createContext(env);
const start=app.includes(" let latestPresetsData;")?app.indexOf(" let latestPresetsData;"):app.indexOf(" function renderPresets(");
vm.runInContext(app.slice(start,app.indexOf(" function renderAutorules("))+"\nthis.draw=renderPresets;",env);
const find=text=>walk(root).find(n=>n.text===text), fields=()=>walk(root).filter(n=>["input","textarea"].includes(n.tag));
const type=(n,value)=>{n.value=value;n.events.input?.();};
(async()=>{
 env.draw({...initial,active:{command:"ffmpeg -i {} -c:v libx265 {}"}});
 assert.equal(actions.children[1].text,"Preset Composer");actions.children[1].click();
 assert.equal(composerBase,"ffmpeg -i {} -c:v libx265 {}");
 actions.children[0].click();
 let f=fields(); assert.equal(f.length,3);
 const labels=walk(root).filter(n=>n.tag==="label");
 assert.equal(labels.length,3);
 assert.equal(new Set(f.map(n=>n.id)).size,3,"each editor field needs a unique native label target");
 for(let i=0;i<f.length;i++) {
  assert.ok(f[i].id && labels[i].htmlFor===f[i].id,"visible label must identify its input");
 }
 type(f[0],"mobile-test");type(f[1],"new description");type(f[2],"ffmpeg -i {} -c:v libx265 {}");
 const beforeFields=f.slice();
 f[2].focus(); f[2].setSelectionRange(7,12,"backward");f[2].scrollTop=120;
 const focusCalls=f[2].focusCalls;
 env.draw({...initial,active:{name:"updated",summary:"new active config"}}); f=fields();
 assert.deepEqual(f.map(n=>n.value),["mobile-test","new description","ffmpeg -i {} -c:v libx265 {}"]);
 for(let i=0;i<f.length;i++)assert.equal(f[i],beforeFields[i],"refresh keeps native preset inputs mounted");
 assert.equal(doc.activeElement,f[2]);assert.equal(f[2].focusCalls,focusCalls,"do not refocus an active composing textarea");
 assert.equal(f[2].scrollTop,120,"preserve the multiline command's internal scroll");
 assert.deepEqual([f[2].selectionStart,f[2].selectionEnd,f[2].selectionDirection],[7,12,"backward"]);
 assert.ok(find("new active config"),"overview still reflects the latest preset metadata");
 const pending=find("Validate & Save").click();
 assert.equal(requests.length,1); assert.equal(fields().every(n=>n.disabled),true);
 assert.equal(fields()[2],beforeFields[2],"saving must not replace the native command editor");
 assert.equal(fields()[2].scrollTop,120);
 env.draw(initial); assert.equal(fields().every(n=>n.disabled),true);
 assert.equal(find("Validate & Save").disabled,true);
 assert.equal(actions.children[0].disabled,true);
 await find("Validate & Save").click();assert.equal(requests.length,1);
 reject(new Error("Temporary failure"));await assert.rejects(pending,/Temporary failure/);
 assert.deepEqual(fields().map(n=>n.value),["mobile-test","new description","ffmpeg -i {} -c:v libx265 {}"]);
 assert.equal(fields().every(n=>!n.disabled),true);
 assert.equal(fields()[2],beforeFields[2],"failed save keeps the native editor");
 assert.equal(fields()[2].scrollTop,120);
 assert.deepEqual([fields()[2].selectionStart,fields()[2].selectionEnd,fields()[2].selectionDirection],[7,12,"backward"]);
 assert.equal(find("Validate & Save").disabled,false);
 const beforeHide=fields()[2];beforeHide.scrollTop=77;
 actions.children[0].click();assert.equal(fields().length,0);
 actions.children[0].click();assert.equal(fields()[0].value,"mobile-test");
 assert.equal(fields()[2],beforeHide,"resuming the same draft retains its native editor");
 assert.equal(fields()[2].scrollTop,77);
 allowDiscard=false;await find("Edit").click();assert.equal(confirmations,1);assert.equal(fields()[0].value,"mobile-test");
 allowDiscard=true;
 find("Cancel").click();actions.children[0].click();assert.equal(fields()[0].value,"");
 find("Cancel").click();find("Edit").click();assert.equal(fields()[0].value,"fast");
 type(fields()[2],"updated cmd");const saved=find("Validate & Save").click();resolve({ok:true});
 await saved;assert.equal(requests.length,2);assert.equal(fields().length,0);
 assert.equal(requests[1].body.name,"fast");assert.equal(requests[1].body.command,"updated cmd");
 actions.children[0].click();assert.equal(fields()[2].value,"");
})().catch(e=>{console.error(e);process.exitCode=1;});
