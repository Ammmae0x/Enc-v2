"use strict";
const assert=require("node:assert/strict");
const fs=require("node:fs"),vm=require("node:vm");
const app=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
// Exercise the shared SVG builder used by both desktop and mobile navigation.
{
 const ui=fs.readFileSync(require("node:path").join(__dirname,"../bot/web/js/ui.js"),"utf8");
 const start=ui.indexOf("const ICONS ="),end=ui.indexOf("// Formatters",start);
 assert.ok(start>=0&&end>start);
 const ctx=vm.createContext({svg:(tag,attrs)=>({tag,attrs,children:[],append(child){this.children.push(child);}})});
 vm.runInContext(ui.slice(start,end)+"\nthis.settingsIcon=icon('settings');",ctx);
 const gear=ctx.settingsIcon, path=gear.children[0].attrs;
 assert.equal(gear.attrs.viewBox,"0 0 24 24");
 assert.equal(gear.attrs["aria-hidden"],"true");
 assert.equal(path.fill,"none");
 assert.equal(path.stroke,"currentColor");
 assert.equal(path["stroke-linejoin"],"round");
 // The closed outline has pairs of coordinates reflected across both axes.
 // Verify its centered bounds and the stroke margin independently of CSS.
 const outline=path.d.split("Z")[0];
 assert.match(outline,/^M[\d. L]+$/,"Gear outline is a single closed polygon");
 const points=[...outline.matchAll(/([\d.]+) ([\d.]+)/g)].map(m=>[Number(m[1]),Number(m[2])]);
 assert.equal(points.length,24,"Six evenly spaced teeth");
 for(const [x,y] of points){
  assert.ok(points.some(([a,b])=>Math.abs(a-(24-x))<.03&&Math.abs(b-y)<.03),"Horizontal symmetry");
  assert.ok(points.some(([a,b])=>Math.abs(a-x)<.03&&Math.abs(b-(24-y))<.03),"Vertical symmetry");
  const half=Number(path["stroke-width"])/2;
  assert.ok(x-half>=1&&x+half<=23&&y-half>=1&&y+half<=23,"Stroke stays within the SVG");
 }
 assert.match(path.d,/ZM12 8\.7a3\.3 3\.3 0 1 0 0 6\.6 3\.3 3\.3 0 0 0 0-6\.6Z$/,"Centered open hub");
}
// The mobile More modal must own keyboard focus while visible, then restore
// the opener. Short viewports can scroll inside the sheet, not behind it.
{
 let focused; const mkButton=()=>({attrs:{},isConnected:true,getClientRects:()=>[{}],
  setAttribute(k,v){this.attrs[k]=v;},focus(){focused=this;}});
 const opener=mkButton(),close=mkButton(),first=mkButton(),last=mkButton();
 const sheet={hidden:true,querySelectorAll:()=>[close,first,last]};
 const nodes={"more-sheet":sheet,"more-close":close,"confirm-modal":{hidden:true},"inspect-modal":{hidden:true}};
 const doc={get activeElement(){return focused}};
 const modal=vm.createContext({$:id=>nodes[id],document:doc,opener});
 const start=app.indexOf(" // The mobile More sheet"),end=app.indexOf(' document.addEventListener("keydown",',start);
 assert.ok(start>=0&&end>start,"More modal must manage keyboard focus");
 const trap = app.slice(app.indexOf(" function trapOverlayFocus("), app.indexOf(" let modalRes"));
 vm.runInContext(trap + app.slice(start,end)+"\nmoreTrigger=opener; this.open=setMoreOpen; this.trap=trapMoreFocus;",modal);
 modal.open(true);
 assert.equal(sheet.hidden,false);assert.equal(opener.attrs["aria-expanded"],"true");assert.equal(focused,close);
 const tab=(shiftKey=false)=>{let stopped=false;modal.trap({key:"Tab",shiftKey,preventDefault(){stopped=true;}});return stopped;};
 assert.equal(tab(true),true);assert.equal(focused,last);
 assert.equal(tab(),true);assert.equal(focused,close);
 focused=first;assert.equal(tab(),false,"native tab order works inside the modal");
 focused=opener;assert.equal(tab(),true);assert.equal(focused,close);
 nodes["confirm-modal"].hidden=false;focused=opener;assert.equal(tab(),false,"a higher confirmation owns its own focus");
 nodes["confirm-modal"].hidden=true;
 modal.open(false);assert.equal(sheet.hidden,true);assert.equal(opener.attrs["aria-expanded"],"false");assert.equal(focused,opener);
 opener.getClientRects=()=>[];modal.open(true);modal.open(false);
 assert.equal(focused,close,"hidden desktop opener is not focused");
}
const make=(tag,cls,text)=>({tag,cls,text,children:[],setAttribute(k,v){this[k]=v;},append(...nodes){this.children.push(...nodes);},replaceChildren(...nodes){this.children=nodes;}});
const nodes={"view-root":make("div"),"view-actions":make("div"),"more-sheet":make("div")};
let scrollY=240,refreshes=0,teardowns=0,thumbnailStops=0,storyboardStops=0;
const S={view:"queue",seq:0};
const window={get scrollY(){return scrollY},scrollX:0,scrollTo({top}){scrollY=top;}};
const labels=[{id:"queue",label:"Queue"},{id:"history",label:"Analytics"},{id:"ops",label:"Ops"},{id:"live",label:"Live"}];
const env=vm.createContext({S,window,VIEWS:labels,$:id=>nodes[id],el:make,
 btn:(label,handler)=>({label,handler}),syncNav:()=>{},clearProgressMotion:()=>{},setMoreOpen:open=>{nodes["more-sheet"].hidden=!open;},refresh:()=>{refreshes++},teardownLive:()=>{teardowns++},stopHistoryThumbWork:()=>{thumbnailStops++},stopHistoryStoryboards:()=>{storyboardStops++}});
const root=nodes["view-root"],actions=nodes["view-actions"];
root.append(make("button","","Remove queue job"));actions.append(make("button","","Clear idle"));
vm.runInContext(app.slice(app.indexOf(" const go ="),app.indexOf("\n (() => {",app.indexOf(" const go =")))+"\nthis.navigate=go;",env);
env.navigate("history");
assert.equal(S.view,"history");
assert.equal(root.children.length,1);
assert.match(root.children[0].text||"",/loading.*analytics/i,"Old queue controls must immediately disappear while History loads");
assert.equal(actions.children.length,0,"Old view toolbar must not remain clickable");
assert.equal(scrollY,0);
assert.equal(refreshes,1);
vm.runInContext(app.slice(app.indexOf(" function restoreNavigationScroll("),app.indexOf(" async function refresh(")),env);
root.replaceChildren(make("div","","History result"));
env.restoreNavigationScroll("history");
assert.equal(S.pendingViewScroll,null);
scrollY=525;env.navigate("queue");
assert.equal(thumbnailStops,1,"leaving History stops queued thumbnail downloads");
assert.equal(storyboardStops,1,"leaving History releases storyboard requests");
assert.equal(scrollY,0);
root.replaceChildren(make("div","","Queue result"));
env.restoreNavigationScroll("queue");
assert.equal(scrollY,240,"Returning to queue restores its previous viewport");
const finished=root.children[0];
env.navigate("queue");
assert.equal(root.children[0],finished,"Same-view refresh must not clear the user's queue");
assert.equal(scrollY,240);
scrollY=360;env.navigate("history");
assert.equal(S.pendingViewScroll.top,525);
env.navigate("ops");
assert.equal(S.viewScroll.get("history"),525,"A navigation abandoned during loading must not overwrite its previous scroll position");
env.renderNavigationError("ops");
assert.match(root.children[0].children[0].text,/could not load/i);
const retry=root.children[0].children[1];
const n=refreshes;retry.handler();assert.equal(refreshes,n+1);
env.navigate("history");
assert.equal(S.pendingViewScroll.top,525);
root.replaceChildren(make("div","","History result"));
env.restoreNavigationScroll("history");
assert.equal(scrollY,525);
scrollY=600;env.restoreNavigationScroll("history");assert.equal(scrollY,600,"Polling must not restore old navigation scroll repeatedly");
S.view="live";env.navigate("queue");assert.equal(teardowns,1);

// Actual refresh failure on a new view leaves a localized retry, not stale content.
root.querySelector=()=>null;
Object.assign(S,{pollMs:0,backoffMs:5000,sseLive:false,sseOverviewVersion:0});
let fail=true;
Object.assign(env,{
 LIVE:{mounted:false}, document:{hidden:false}, AbortController, performance:{now:()=>100},
 clearTimeout:()=>{},setTimeout:()=>1,endpoint:()=>"/api/"+S.view,
 req:path=>path==="/api/overview"?Promise.resolve(null):fail?Promise.reject(new Error("offline")):Promise.resolve({items:[1]}),
 RENDERERS:{history:d=>root.replaceChildren(make("div","","History result "+d.items[0]))},
 updateChrome:()=>{},toast:()=>{},renderOverview:()=>{},updateLive:()=>{},
});
env.reqSnapshot = (path, signal) => env.req(path, undefined, signal);
vm.runInContext(app.slice(app.indexOf(" function closeSSE()"),app.indexOf(' window.matchMedia?.("(max-width: 680px)").addEventListener')),env);
(async()=>{
 S.view="history";S.pendingViewScroll={view:"history",top:525};scrollY=0;
 await env.refresh();
 assert.match(root.children[0].children[0].text,/could not load analytics/i);
 assert.equal(S.pendingViewScroll.top,525);
 fail=false;
 await root.children[0].children[1].handler();
 assert.equal(root.children[0].text,"History result 1");
 assert.equal(scrollY,525);
 assert.equal(S.pendingViewScroll,null);
})().catch(err=>{console.error(err);process.exitCode=1;});
