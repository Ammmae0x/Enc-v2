"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const src=require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);
const start=src.indexOf(" // Visual interpolation is bounded"),end=src.indexOf(" const svgDailyChart =",start);
assert.ok(start>=0 && end>start,"confirmed progress animation must exist");
let clock=0,serial=0,reduced=false;
const scheduled=new Map(),document={hidden:false};
const env=vm.createContext({
 safePct:n=>Math.max(0,Math.min(100,Number(n))),performance:{now:()=>clock},document,
 window:{matchMedia:()=>({matches:reduced})},
 requestAnimationFrame:fn=>{scheduled.set(++serial,fn);return serial;},
 cancelAnimationFrame:id=>scheduled.delete(id),
});
vm.runInContext(src.slice(start,end)+"\nthis.draw=paintConfirmedProgress;this.stop=stopProgressMotion;this.clear=clearProgressMotion;this.identity=progressIdentity;",env);
const nodes=()=>{
 const fill={attrs:{},getAttribute(k){return this.attrs[k]},setAttribute(k,v){this.attrs[k]=v}};
 const bar={attrs:{},classList:{add(){}},isConnected:true,querySelector:()=>fill,setAttribute(k,v){this.attrs[k]=v},removeAttribute(k){delete this.attrs[k]}};
 const text={textContent:""};
 return {bar,fill,text};
};
const draw=(key,identity,pct,active=true,n=nodes(),estimated=false)=>{
 env.draw(key,identity,pct,active,n.bar,[n.text],n.fill,estimated);
 return n;
};
const tick=ms=>{clock+=ms;const callbacks=[...scheduled.values()];scheduled.clear();callbacks.forEach(fn=>fn(clock));};
const visual=n=>Number(n.fill.attrs.width);
let n=draw("live:encode","attempt1",10);
assert.equal(visual(n),10);
assert.equal(scheduled.size,0);
n=draw("live:encode","attempt1",40,true,n);
assert.equal(n.bar.attrs["aria-valuenow"],"40","confirmed accessible value is immediate");
assert.equal(visual(n),10,"forward progress must not jump at receipt");
tick(700);assert.ok(visual(n)>10&&visual(n)<40);
const previous=visual(n);
const replacement=draw("live:encode","attempt1",40);
assert.equal(visual(replacement),previous,"rebuilding the Overview nodes retains the current tween");
assert.equal(scheduled.size,1);
tick(700);assert.equal(visual(replacement),40);assert.equal(replacement.text.textContent,"40.0%");
assert.equal(scheduled.size,0);
n=draw("live:encode","attempt1",70);
tick(300);const midway=visual(n);
const retarget=draw("live:encode","attempt1",80);
assert.equal(visual(retarget),midway);
tick(700);assert.ok(visual(retarget)>midway&&visual(retarget)<80);
tick(700);assert.equal(visual(retarget),80);
tick(5000);assert.equal(visual(retarget),80,"no extrapolation beyond the last confirmed sample");
n=draw("live:encode","attempt2",12);assert.equal(visual(n),12,"new attempt starts at actual progress");
n=draw("live:encode","attempt2",4);assert.equal(visual(n),4,"a regressing sample snaps instead of showing old progress");
n=draw("live:encode","attempt2",15,false);assert.equal(visual(n),15,"paused snapshots are not animated");
n=draw("live:encode","attempt2",25,true);assert.equal(visual(n),25,"resuming does not animate from a paused still");
reduced=true;n=draw("live:encode","attempt2",50);assert.equal(visual(n),50);assert.equal(scheduled.size,0);
reduced=false;n=draw("live:encode","attempt2",70);tick(100);document.hidden=true;tick(100);assert.equal(visual(n),70);
assert.equal(scheduled.size,0);
document.hidden=false;draw("overview:upload",null,40);n=draw("overview:upload",null,80);assert.equal(visual(n),80,"unproven legacy identity never animates across transfers");
assert.equal(env.identity({progress_token:"opaque"}),"transfer:opaque");
assert.equal(env.identity({preview_id:"actual-attempt",progress_token:"opaque"}),"encode:actual-attempt");
assert.equal(env.identity({display_name:"same filename"}),null);
n=draw("overview:download","transfer:x",10);n=draw("overview:download","transfer:x",20);assert.equal(scheduled.size,1);
env.clear();assert.equal(scheduled.size,0);

const estimate=draw("overview:download",env.identity({progress_token:"t",total_bytes:100,progress_estimated:true}),15,true,nodes(),true);
assert.equal(estimate.text.textContent,"≈15.0%");
assert.equal(estimate.bar.attrs["aria-valuetext"],"Estimated 15.0 percent");
const corrected=draw("overview:download",env.identity({progress_token:"t",total_bytes:80}),18,true,estimate);
assert.equal(visual(corrected),18,"authoritative total replaces estimate instantly");
assert.equal(corrected.text.textContent,"18.0%");
assert.equal(corrected.bar.attrs["aria-valuetext"],undefined);


// A preview can change estimate provenance while an in-flight tween has the
// same identity and target. Reuse the frame but update its visible qualifier.
env.clear();
const ident=env.identity({preview_id:"estimate-switch"});
draw("live:encode",ident,10,true,nodes(),false);
draw("live:encode",ident,40,true,nodes(),true);
tick(300);
const measured=draw("live:encode",ident,40,true,nodes(),false);
const stillAnimating=visual(measured);
assert.ok(stillAnimating>10 && stillAnimating<40);
assert.equal(measured.text.textContent,stillAnimating.toFixed(1)+"%");
assert.equal(measured.bar.attrs["aria-valuetext"],undefined);
assert.equal(scheduled.size,1);
const estimatedAgain=draw("live:encode",ident,40,true,nodes(),true);
assert.equal(visual(estimatedAgain),stillAnimating);
assert.equal(estimatedAgain.text.textContent,"≈"+stillAnimating.toFixed(1)+"%");
assert.equal(estimatedAgain.bar.attrs["aria-valuetext"],"Estimated 40.0 percent");
assert.equal(scheduled.size,1);
tick(1400);
assert.equal(estimatedAgain.text.textContent,"≈40.0%");
assert.equal(visual(estimatedAgain),40);
assert.equal(scheduled.size,0);
