"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const web=path.resolve(__dirname,"../bot/web");
const router=fs.readFileSync(path.join(web,"js/router.js"),"utf8");
const store=fs.readFileSync(path.join(web,"js/store.js"),"utf8");
const html=fs.readFileSync(path.join(web,"index.html"),"utf8");
class Node {
 constructor(tag,cls="",text=""){Object.assign(this,{tag,cls,text,textContent:text,attrs:{},children:[],value:"",events:{},isConnected:true,open:false,hidden:true});}
 append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this.children=nodes;}
 setAttribute(k,v){this.attrs[k]=v;}
 addEventListener(k,fn){this.events[k]=fn;}
 focus(){document.activeElement=this;}
 click(){this.events.click?.({target:this});}
 showModal(){this.open=true;}
 close(){this.open=false;this.events.close?.({target:this});}
 matches(selector){return selector.split(",").includes(this.tag);}
 fire(k,e={}){return this.events[k]?.(e);}
}
const ids=["quick-nav-toggle","quick-nav-dialog","quick-nav-search","quick-nav-results","quick-nav-count","quick-nav-close","confirm-modal","inspect-modal","more-sheet"];
const nodes=Object.fromEntries(ids.map(id=>[id,new Node(id==="quick-nav-search"?"input":id==="quick-nav-dialog"?"dialog":"button")]));
const trigger=nodes["quick-nav-toggle"],dialog=nodes["quick-nav-dialog"],input=nodes["quick-nav-search"],results=nodes["quick-nav-results"],count=nodes["quick-nav-count"];
const document={activeElement:trigger,events:{},otherDialog:null,querySelector:s=>s==="dialog[open]"&&(dialog.open?dialog:document.otherDialog),addEventListener(k,fn){this.events[k]=fn;}};
const state={view:"overview"},navigations=[],requests=[],mutations=[],timers=new Map();
let sequence=0;
const setTimer=fn=>{const id=++sequence;timers.set(id,fn);return id;};
const request=async url=>{
 requests.push(url);
 if(url.startsWith("/api/queue?"))return {items:[{id:"queue-123",name:"Test episode",position:66}]};
 return {paused:false,drain_state:"running"};
};
const env=vm.createContext({document,S:state,setTimeout:setTimer,clearTimeout:id=>timers.delete(id), reqSnapshot:request, AbortController, mutate:async (...args)=>mutations.push(args), toast:()=>{},$:id=>nodes[id],el:(...args)=>new Node(...args),icon:id=>new Node("svg","",id),go:id=>{navigations.push(id);state.view=id;}});
vm.runInContext(store.slice(store.indexOf("const VIEWS ="),store.indexOf("const GROUPS =")),env);
vm.runInContext(router.slice(router.indexOf("function initQuickNav("),router.indexOf("function initNav("))+"\nthis.init=initQuickNav;",env);
env.init();
assert.match(html,/id="quick-nav-toggle"[^>]*aria-haspopup="dialog"[^>]*aria-controls="quick-nav-dialog"/);
assert.match(html,/id="quick-nav-dialog"[^>]*aria-labelledby="quick-nav-title"/);
assert.equal(document.activeElement,trigger);
trigger.click();
assert.equal(dialog.open,true);assert.equal(input,document.activeElement);
assert.equal(trigger.attrs["aria-expanded"],"true");
assert.equal(results.children.length,14);
assert.equal(results.children[0].attrs["aria-current"],"page");
const textOf=n=>[n.textContent,...n.children.flatMap(textOf)].join(" ");
function search(value){input.value=value;input.fire("input");}
function key(target,key,extras={}){const e={key,target,preventDefault(){this.defaultPrevented=true;},...extras};target.fire("keydown",e);return e;}
search("HISTORY compression");
assert.equal(results.children.length,1);assert.match(textOf(results.children[0]),/Analytics/);
key(input,"ArrowDown");assert.equal(document.activeElement,results.children[0]);
key(results,"ArrowUp");assert.equal(document.activeElement,input);
const select=key(input,"Enter");assert.equal(select.defaultPrevented,true);
assert.deepEqual(navigations,["history"]);assert.equal(dialog.open,false);
assert.equal(document.activeElement,trigger);assert.equal(trigger.attrs["aria-expanded"],"false");
// Same view is a no-op, not an extra network refresh.
trigger.click();search("analytics");key(input,"Enter");assert.deepEqual(navigations,["history"]);
// No matches cannot accidentally trigger navigation.
trigger.click();search("not a dashboard section");assert.equal(results.children.length,0);
assert.match(count.textContent,/No matches/);key(input,"Enter");assert.equal(dialog.open,true);
assert.equal(key(dialog,"Escape").defaultPrevented,true);assert.equal(dialog.open,false);assert.equal(document.activeElement,trigger);
// Control/Command K is available from ordinary dashboard navigation only.
function globalShortcut(target,extras={}){const e={key:"k",ctrlKey:true,target,preventDefault(){this.defaultPrevented=true;},...extras};document.events.keydown(e);return e;}
const editor=new Node("textarea");document.activeElement=editor;
assert.equal(globalShortcut(editor).defaultPrevented,undefined);assert.equal(dialog.open,false);
document.activeElement=trigger;
nodes["confirm-modal"].hidden=false;assert.equal(globalShortcut(trigger).defaultPrevented,undefined);
nodes["confirm-modal"].hidden=true;document.otherDialog={};assert.equal(globalShortcut(trigger).defaultPrevented,undefined);document.otherDialog=null;
assert.equal(globalShortcut(trigger,{isComposing:true}).defaultPrevented,undefined);
assert.equal(globalShortcut(trigger,{ctrlKey:false,metaKey:true}).defaultPrevented,true);
assert.equal(dialog.open,true);
assert.equal(input.value,"");assert.equal(results.children.length,14);
search("logs error");assert.equal(results.children.length,1);assert.match(textOf(results.children[0]),/Operations/);
results.children[0].click();assert.deepEqual(navigations,["history","ops"]);assert.equal(document.activeElement,trigger);

async function checkActionsAndJobs(){
 trigger.click();search("tggl drn");
 assert.equal(results.children.length,1);
 await results.children[0].events.click();
 assert.deepEqual(JSON.parse(JSON.stringify(mutations)),[["/api/ops/drain",{enabled:true},"Drain enabled"]]);
 trigger.click();search("job Test episode");
 for(const run of [...timers.values()])await run();
 assert.match(requests.at(-1),/page_size=12&q=Test%20episode/);
 assert.match(textOf(results.children.at(-1)),/Queue position 66/);
 key(input,"ArrowUp");
 assert.equal(document.activeElement,results.children.at(-1));
 assert.equal(key(dialog,"Tab").defaultPrevented,true);
 assert.equal(document.activeElement,nodes["quick-nav-close"]);
 assert.equal(key(dialog,"Tab",{shiftKey:true}).defaultPrevented,true);
 assert.equal(document.activeElement,results.children.at(-1));
 await results.children.at(-1).events.click();
 assert.equal(state.qJump,"queue-123");
 assert.equal(navigations.at(-1),"queue");
}
checkActionsAndJobs().catch(error=>{console.error(error);process.exitCode=1;});
