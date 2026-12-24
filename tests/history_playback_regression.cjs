"use strict";
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const vm = require("node:vm");
const source = require("./dashboard_source.cjs").readDashboardSource(process.argv[2]);

function el(tag, cls, text) {
 const n = {tag, cls, textContent:text || "", children:[], events:{}, hidden:false,
  append(...nodes){this.children.push(...nodes);},
  addEventListener(name, cb){this.events[name] = cb;},
  setAttribute(key, value){this[key]=value;},
  removeAttribute(name){delete this[name];},
  pause(){this.paused=true;}, load(){this.loadCalls=(this.loadCalls || 0)+1;this.currentTime=0;},
 };
 n.click = () => n.events.click?.();
 return n;
}
const walk = n => [n, ...n.children.flatMap(walk)];
let dialog;
const checks = [];
const env = vm.createContext({el, AbortController, setTimeout, clearTimeout,
 fetch:(url, options)=>new Promise(resolve=>checks.push({url,options,resolve})),
 btn:(label,fn,cls)=>Object.assign(el("button",cls,label),{click:fn}),
 studio:()=>dialog=el("dialog"),
});
vm.runInContext(source.slice(source.indexOf(" function downloadLink("),source.indexOf(" async function compareFrames(")),env);
(async()=>{
const row = {name:"clip.mkv",history_id:"test-key"};
env.watch(row);
const video = walk(dialog).find(n=>n.tag==="video");
const notice = walk(dialog).find(n=>n.cls==="playback-error");
const button = label=>walk(dialog).find(n=>n.tag==="button"&&n.textContent===label);
const download = walk(dialog).find(n=>n.tag==="a"&&n.href?.includes("download=1"));
assert.equal(video.src,"/api/media/stream/test-key");
assert.equal(video.playsInline,true);
const playback = walk(dialog).find(n=>n.cls==="playback-status");
const statusLabel = () => playback.children[0].textContent;
assert.equal(statusLabel(),"Loading","slow metadata has a visible honest loading state");
video.readyState=1; video.paused=true; video.onloadedmetadata();
assert.equal(statusLabel(),"Ready","paused metadata-only preload is ready for user action, not falsely buffering");
video.seeking=true; video.onseeking();
assert.equal(statusLabel(),"Seeking");
video.seeking=false; video.readyState=1; video.onwaiting();
assert.equal(statusLabel(),"Buffering");
video.onstalled();
assert.equal(statusLabel(),"Waiting for data");
video.readyState=3;video.paused=false;video.oncanplay();
assert.equal(statusLabel(),"Ready","canplay alone does not confirm playback started");
video.onplaying();
assert.equal(statusLabel(),"Playing");
video.onstalled();
assert.equal(statusLabel(),"Playing","a stalled download must not label buffered playback as stalled");
assert.equal(checks.length,0,"native buffering and seeking use no diagnostic requests");
assert.ok(download,"exact encoded download stays available");
const toolbar = walk(dialog).find(n=>n.cls==="toolbar");
assert.ok(walk(toolbar).some(n=>n.textContent==="Retry encoded"),"a stalled player with no error still needs a visible retry");
assert.ok(walk(toolbar).some(n=>n.textContent==="Try compatible copy"),"alternate playback must be reachable before an error");
video.error={code:4};video.onerror();
assert.equal(notice.hidden,false);
assert.equal(playback.hidden,true,"an actual error supersedes the playback status");
video.onwaiting();
assert.equal(playback.hidden,true,"stale waiting events cannot replace a diagnosed error");
assert.ok(button("Try compatible copy"),"unsupported source should offer an alternate playback route");
assert.equal(checks.length,1,"an actual failed playback checks media availability once");
assert.equal(checks[0].options.method,"HEAD");
assert.equal(checks[0].url,"/api/media/stream/test-key");
video.onerror();
assert.equal(checks.length,1,"repeated error while pending must not start another HEAD request");
button("Try compatible copy").click();
assert.equal(video.src,"/api/media/stream/test-key?compatible=1");
assert.equal(notice.hidden,true);
assert.equal(playback.hidden,false);
assert.equal(statusLabel(),"Loading");
assert.equal(checks[0].options.signal.aborted,true);
video.error={code:4};video.onerror();
assert.equal(notice.hidden,false);
assert.ok(walk(notice).some(n=>/compatible/i.test(n.textContent)));
assert.equal(checks[1].url,"/api/media/stream/test-key?compatible=1");
checks[0].resolve({status:404,ok:false});
await new Promise(resolve=>setImmediate(resolve));
assert.ok(!walk(notice).some(n=>/encoded.*unavailable/i.test(n.textContent)),"stale original diagnostic cannot overwrite alternate status");
checks[1].resolve({status:404,ok:false});
await new Promise(resolve=>setImmediate(resolve));
assert.ok(walk(notice).some(n=>/no compatible copy/i.test(n.textContent)));
video.onerror();
assert.equal(checks.length,2,"duplicate errors after a completed diagnostic must not start another HEAD");
assert.ok(walk(notice).some(n=>/no compatible copy/i.test(n.textContent)),"do not replace a specific result with a generic error");
button("Retry encoded").click();
assert.equal(video.src,"/api/media/stream/test-key");
video.error={code:2}; video.onerror();
checks[2].resolve({status:502,ok:false});
await new Promise(resolve=>setImmediate(resolve));
assert.ok(walk(notice).some(n=>/telegram.*unavailable/i.test(n.textContent)));
button("Retry encoded").click();
video.error={code:4}; video.onerror();
dialog.events.close();
assert.equal(checks[3].options.signal.aborted,true);
assert.equal(video.paused,true);
assert.equal(video.src,undefined);

// A network or decoder failure partway through playback should not restart
// a long video at zero. Keep the position even if the first alternate fails.
env.watch(row);
const retryVideo=walk(dialog).find(n=>n.tag==="video");
const retryButton=label=>walk(dialog).find(n=>n.tag==="button"&&n.textContent===label);
retryVideo.duration=180;
retryVideo.currentTime=95;
retryVideo.ontimeupdate?.();
// Some browser media failures reset currentTime before reporting the error.
retryVideo.currentTime=0;
retryVideo.error={code:2};retryVideo.onerror();
retryButton("Try compatible copy").click();
assert.equal(retryVideo.currentTime,0,"loading a different source resets media position");
retryVideo.error={code:4};retryVideo.onerror();
retryButton("Retry encoded").click();
retryVideo.duration=120; retryVideo.onloadedmetadata();
assert.equal(retryVideo.currentTime,95,"resume after retrying a failed alternate");
retryVideo.currentTime=110;
retryVideo.error={code:2};retryVideo.onerror();
retryButton("Try compatible copy").click();
retryVideo.duration=80;retryVideo.onloadedmetadata();
assert.ok(retryVideo.currentTime>79 && retryVideo.currentTime<80,"clamp to the shorter alternate duration");
dialog.events.close();

env.watch(row);
const startVideo=walk(dialog).find(n=>n.tag==="video");
startVideo.duration=180;
startVideo.currentTime=95; startVideo.ontimeupdate?.();
startVideo.currentTime=0; startVideo.onseeked?.();
walk(dialog).find(n=>n.textContent==="Retry encoded").click();
startVideo.duration=180; startVideo.onloadedmetadata();
assert.equal(startVideo.currentTime,0,"intentional seek to the beginning must not restore an old position");
dialog.events.close();

// Some mobile players expose metadata before seeking is usable. A
// failed seek must keep the retry position until canplay or a deliberate seek.
env.watch(row);
const deferredVideo=walk(dialog).find(n=>n.tag==="video");
deferredVideo.currentTime=70; deferredVideo.ontimeupdate();
deferredVideo.error={code:2}; deferredVideo.onerror();
walk(dialog).find(n=>n.textContent==="Try compatible copy").click();
let position=0, seekReady=false;
Object.defineProperty(deferredVideo,"currentTime",{get(){return position;},set(v){if(v>0&&!seekReady)throw Error("not seekable yet");position=v;}});
deferredVideo.duration=150; deferredVideo.error=null;
deferredVideo.onloadedmetadata();
assert.equal(position,0);
seekReady=true; deferredVideo.oncanplay?.();
assert.equal(position,70,"metadata may arrive before the player can restore a seek");
dialog.events.close();

env.watch(row);
const manualVideo=walk(dialog).find(n=>n.tag==="video");
manualVideo.currentTime=85; manualVideo.ontimeupdate();
manualVideo.error={code:2}; manualVideo.onerror();
walk(dialog).find(n=>n.textContent==="Try compatible copy").click();
position=0;seekReady=false;
Object.defineProperty(manualVideo,"currentTime",{get(){return position;},set(v){if(v>0&&!seekReady)throw Error("not seekable yet");position=v;}});
manualVideo.duration=100;manualVideo.error=null;manualVideo.onloadedmetadata();
seekReady=true;manualVideo.currentTime=12;manualVideo.onseeked();
manualVideo.oncanplay?.();
assert.equal(position,12,"a deliberate seek must take precedence over a deferred restoration");
dialog.events.close();

env.watch(row);
const neverReady=walk(dialog).find(n=>n.tag==="video");
neverReady.currentTime=63; neverReady.ontimeupdate();
neverReady.error={code:2};neverReady.onerror();
walk(dialog).find(n=>n.textContent==="Try compatible copy").click();
position=0;seekReady=false;
Object.defineProperty(neverReady,"currentTime",{get(){return position;},set(v){if(v>0&&!seekReady)throw Error("not seekable yet");position=v;}});
neverReady.duration=120;neverReady.error=null;neverReady.onloadedmetadata();neverReady.oncanplay();
assert.equal(position,0);
walk(dialog).find(n=>n.textContent==="Retry encoded").click();
seekReady=true;neverReady.onloadedmetadata();
assert.equal(position,63,"preserve deferred seek across another explicit retry");
dialog.events.close();

// Provisional metadata can transiently report a zero duration. Do not
// clamp a real playback position to zero before the duration becomes known.
for (const readyEvent of ["durationchange", "canplay"]) {
 env.watch(row);
 const provisional=walk(dialog).find(n=>n.tag==="video");
 provisional.duration=180; provisional.currentTime=72; provisional.ontimeupdate();
 provisional.error={code:2}; provisional.onerror();
 walk(dialog).find(n=>n.textContent==="Try compatible copy").click();
 provisional.error=null; provisional.duration=0; provisional.onloadedmetadata();
 assert.equal(provisional.currentTime,0);
 provisional.duration=140; provisional["on"+readyEvent]?.();
 assert.equal(provisional.currentTime,72,`restore only after ${readyEvent} exposes a usable duration`);
 dialog.events.close();
}

// If the original format is unsupported, a transient failure in its
// compatible alternative must be retryable without reopening the original.
env.watch(row);
const compatibleVideo=walk(dialog).find(n=>n.tag==="video");
const compatibleButton=label=>walk(dialog).find(n=>n.tag==="button"&&n.textContent===label);
compatibleVideo.currentTime=48;compatibleVideo.ontimeupdate();
compatibleButton("Try compatible copy").click();
assert.equal(compatibleVideo.src,"/api/media/stream/test-key?compatible=1");
compatibleVideo.error={code:2};compatibleVideo.onerror();
const compatibleCheck=checks.at(-1);
const retryCompatible=compatibleButton("Retry compatible copy");
assert.ok(retryCompatible && !retryCompatible.hidden,"compatible playback can retry its own source");
const compatibleLoads=compatibleVideo.loadCalls;
retryCompatible.click();
assert.equal(compatibleVideo.src,"/api/media/stream/test-key?compatible=1");
assert.equal(compatibleVideo.loadCalls,compatibleLoads+1);
assert.equal(compatibleCheck.options.signal.aborted,true);
compatibleVideo.duration=120;compatibleVideo.error=null;compatibleVideo.onloadedmetadata();
assert.equal(compatibleVideo.currentTime,48,"retrying the compatible source preserves playback time");
compatibleButton("Retry encoded").click();
assert.equal(compatibleVideo.src,"/api/media/stream/test-key");
assert.ok(compatibleButton("Try compatible copy"));
dialog.events.close();

const tile = env.historyThumb(row);
const img = walk(tile).find(n=>n.tag==="img");
const fallback = walk(tile).find(n=>n.cls==="history-thumb-fallback");
assert.equal(img.src,"/api/media/thumb/test-key");
assert.equal(img.loading,"lazy");
img.onerror();
assert.equal(img.hidden,true);
assert.equal(fallback.hidden,false,"thumbnail failure must preserve a visible, stable watch control");
assert.match(tile["aria-label"],/Watch clip.mkv/);
tile.click();
assert.ok(walk(dialog).some(n=>n.tag==="video"));

// Busy Telegram media slots can produce a temporary thumbnail error. A
// deliberate retry must not require navigating away, nor start automatically.
const actions=el("div");
const retryTile=env.historyThumb(row,actions);
const retryImg=walk(retryTile).find(n=>n.tag==="img");
const retryFallback=walk(retryTile).find(n=>n.cls==="history-thumb-fallback");
const retry=walk(actions).find(n=>n.textContent==="Retry preview");
assert.ok(retry,"Manual thumbnail retry is available outside the Watch tile");
assert.equal(retry.hidden,true);
retryImg.onerror();
assert.equal(retry.hidden,false);
assert.equal(retryImg.src,"/api/media/thumb/test-key","An error must not automatically duplicate the request");
// A normal History poll rebuilds the table. Preserve the actual thumbnail and
// retry control across the poll instead of requesting the same failed image.
const refreshedActions=el("div");
const refreshedTile=env.historyThumb({...row,name:"renamed.mkv"},refreshedActions);
assert.equal(refreshedTile,retryTile,"History refresh must retain the failed preview node");
assert.equal(walk(refreshedActions).find(n=>n.textContent==="Retry preview"),retry);
assert.equal(retry.hidden,false);
assert.match(refreshedTile["aria-label"],/renamed.mkv/);
retry.click();
assert.equal(retry.disabled,true);
assert.equal(retryImg.loading,"eager");
const pendingActions=el("div");
assert.equal(env.historyThumb(row,pendingActions),retryTile,"A poll must not interrupt an in-flight manual retry");
assert.equal(retry.disabled,true);
const retryUrl=retryImg.src;
assert.match(retryUrl,/^\/api\/media\/thumb\/test-key\?retry=/);
retry.click(); assert.equal(retryImg.src,retryUrl,"No overlapping retries");
assert.match(retryFallback.textContent,/Retrying/);
retryImg.onerror();
assert.equal(retry.disabled,false);
assert.equal(retry.hidden,false);
retry.click(); assert.notEqual(retryImg.src,retryUrl,"Each explicit retry uses a fresh URL");
retryImg.onload();
assert.equal(retry.hidden,true);
assert.equal(retry.disabled,false);
assert.equal(retryFallback.hidden,true);
assert.equal(retryImg.hidden,false);
retryTile.click(); assert.ok(walk(dialog).some(n=>n.tag==="video"));
// Bound retained nodes: navigating across many pages cannot grow the cache.
for(let i=0;i<101;i++) env.historyThumb({history_id:`other-${i}`,name:"fixture"},el("div"));
const revisited=env.historyThumb(row,el("div"));
assert.notEqual(revisited,retryTile,"Old off-page thumbnails must be evicted");
env.pruneHistoryThumbTiles([row]);assert.equal(env.historyThumb(row,el("div")),revisited);
env.pruneHistoryThumbTiles([]);assert.notEqual(env.historyThumb(row,el("div")),revisited,"Hidden page tiles must be released");
// Duplicate retained records can refer to the same Telegram media, but
// their DOM nodes and retry controls must never be moved between rows.
const duplicates=[row,{...row,name:"Duplicate record"}];
const keys=env.pruneHistoryThumbTiles(duplicates);
assert.equal(keys.length,2);
assert.notEqual(keys[0],keys[1]);
const a1=el("div"),a2=el("div");
const t1=env.historyThumb(duplicates[0],a1,keys[0]);
const t2=env.historyThumb(duplicates[1],a2,keys[1]);
assert.notEqual(t1,t2,"same media ID must not share a live DOM node");
const i1=walk(t1).find(n=>n.tag==="img"),i2=walk(t2).find(n=>n.tag==="img");
assert.equal(i1.src,i2.src,"both rows keep the exact same media URL");
i2.onerror();a2.children[0].click();
assert.notEqual(i2.src,i1.src,"retrying one row must not mutate the other");
const refreshedKeys=env.pruneHistoryThumbTiles(duplicates);
assert.equal(env.historyThumb(duplicates[0],el("div"),refreshedKeys[0]),t1);
assert.equal(env.historyThumb(duplicates[1],el("div"),refreshedKeys[1]),t2,"preserve duplicate row retry state on refresh");
env.pruneHistoryThumbTiles([row]);
const returnedKeys=env.pruneHistoryThumbTiles(duplicates);
assert.notEqual(env.historyThumb(duplicates[1],el("div"),returnedKeys[1]),t2,"removed duplicate row cannot retain a detached tile");


// The same history entry can select either the encoded output or its
// recorded original, without preloading both or mixing retry positions.
env.watch({...row,has_original_source:true});
const variantVideo=walk(dialog).find(n=>n.tag==="video");
const variantButton=label=>walk(dialog).find(n=>n.tag==="button"&&n.textContent===label);
const variantDownload=walk(dialog).find(n=>n.tag==="a"&&n.href?.includes("download=1"));
assert.equal(variantVideo.src,"/api/media/stream/test-key");
assert.equal(variantButton("Original (before encode)").disabled,false);
variantVideo.currentTime=75; variantVideo.ontimeupdate();
variantButton("Original (before encode)").click();
assert.equal(variantVideo.src,"/api/media/stream/test-key?source=original");
assert.equal(variantDownload.href,"/api/media/stream/test-key?source=original&download=1");
assert.equal(variantDownload.textContent,"Download original");
variantVideo.duration=100; variantVideo.onloadedmetadata();
assert.equal(variantVideo.currentTime,0,"switching variants must not apply encoded-file trim offsets");
variantVideo.currentTime=10; variantVideo.ontimeupdate();
variantButton("Try compatible copy").click();
assert.equal(variantVideo.src,"/api/media/stream/test-key?source=original&compatible=1");
variantButton("Retry original").click();
assert.equal(variantVideo.src,"/api/media/stream/test-key?source=original");
variantVideo.duration=100; variantVideo.onloadedmetadata();
assert.equal(variantVideo.currentTime,10,"retrying the same variant preserves position");
variantVideo.error={code:4};variantVideo.onerror();
assert.equal(checks.at(-1).url,"/api/media/stream/test-key?source=original");
const originalDiagnostic=checks.at(-1);
variantButton("Encoded (output)").click();
assert.equal(originalDiagnostic.options.signal.aborted,true,"stale original diagnostic cannot override encoded status");
assert.equal(variantVideo.src,"/api/media/stream/test-key");
assert.equal(variantDownload.href,"/api/media/stream/test-key?download=1");
assert.equal(variantDownload.textContent,"Download encoded");
dialog.events.close();
env.watch(row);
assert.equal(variantButton("Original (before encode)").disabled,true,"legacy output-only entries do not advertise a playable input");
dialog.events.close();

// Reopening a Watch dialog offers an explicit page-local bookmark rather
// than forcing a seek. Encoded and original positions must remain separate.
const bookmarkRow={...row,history_id:"bookmark-demo",has_original_source:true};
const bookmarkButton=()=>walk(dialog).find(n=>n.tag==="button"&&n.textContent.startsWith("Resume"));
const bookmarkVideo=()=>walk(dialog).find(n=>n.tag==="video");
const loadMetadata=video=>{video.duration=180;video.readyState=1;video.paused=true;video.error=null;video.currentTime=0;video.onloadedmetadata();};
env.watch(bookmarkRow);
let markVideo=bookmarkVideo();
loadMetadata(markVideo);
assert.equal(bookmarkButton().hidden,true);
markVideo.currentTime=95;markVideo.ontimeupdate();
walk(dialog).find(n=>n.textContent==="Original (before encode)").click();
loadMetadata(markVideo);
assert.equal(bookmarkButton().hidden,true,"original cannot inherit encoded bookmark");
markVideo.currentTime=25;markVideo.ontimeupdate();
dialog.events.close();
env.watch(bookmarkRow);markVideo=bookmarkVideo();
assert.equal(bookmarkButton().textContent,"Resume @ 01:35");
assert.equal(bookmarkButton().disabled,true,"wait for metadata before explicit resume");
loadMetadata(markVideo);
assert.equal(bookmarkButton().disabled,false);
assert.equal(markVideo.currentTime,0,"opening never starts with a surprise seek");
dialog.events.close(); // a close without playback leaves bookmark intact
env.watch(bookmarkRow);markVideo=bookmarkVideo();loadMetadata(markVideo);
assert.equal(bookmarkButton().textContent,"Resume @ 01:35");
bookmarkButton().click();
assert.equal(markVideo.currentTime,95);
assert.equal(bookmarkButton().hidden,true);
walk(dialog).find(n=>n.textContent==="Original (before encode)").click();
loadMetadata(markVideo);
assert.equal(bookmarkButton().textContent,"Resume @ 00:25");
assert.equal(markVideo.currentTime,0);
bookmarkButton().click();
assert.equal(markVideo.currentTime,25);
markVideo.ended=true;markVideo.onended();
dialog.events.close();
env.watch(bookmarkRow);markVideo=bookmarkVideo();loadMetadata(markVideo);
walk(dialog).find(n=>n.textContent==="Original (before encode)").click();
markVideo.ended=false;loadMetadata(markVideo);
assert.equal(bookmarkButton().hidden,true,"finished original should not offer an end-position bookmark");
dialog.events.close();

// The page-local cache is capped and does not accumulate arbitrary history.
for(let i=0;i<105;i++){
 env.watch({...row,history_id:"bookmark-limit-"+i});
 const v=bookmarkVideo();loadMetadata(v);v.currentTime=10;v.ontimeupdate();dialog.events.close();
}
assert.equal(vm.runInContext("WATCH_POSITIONS.size",env),100);
env.watch({...row,history_id:"bookmark-limit-0"});loadMetadata(bookmarkVideo());
assert.equal(bookmarkButton().hidden,true,"old bookmarks are evicted");
dialog.events.close();
env.watch({...row,history_id:"bookmark-limit-104"});loadMetadata(bookmarkVideo());
assert.equal(bookmarkButton().textContent,"Resume @ 00:10");
dialog.events.close();

// Local SRT preview stays in the browser and belongs only to the exact video variant.
env.VTTCue = class { constructor(startTime,endTime,text){Object.assign(this,{startTime,endTime,text});} };
env.watch({...row,history_id:"caption-demo",has_original_source:true});
const captionVideo=walk(dialog).find(n=>n.tag==="video");
const captionPicker=walk(dialog).find(n=>n["aria-label"]==="Load local SRT subtitles");
const captionClear=walk(dialog).find(n=>n.textContent==="Clear local subtitles");
const track={mode:"disabled",cues:[],addCue(c){this.cues.push(c)},removeCue(c){this.cues=this.cues.filter(x=>x!==c)}};
let tracks=0;
captionVideo.addTextTrack=()=>{tracks++;return track};
const requestsBefore=checks.length;
const srt="1\r\n00:00:01,000 --> 00:00:02,000\r\nHello <world> & friends\r\n";
const attach=async text=>{captionPicker.files=[{name:"local.srt",size:text.length,text:async()=>text}];await captionPicker.onchange()};
await attach(srt);
assert.equal(track.mode,"showing");
assert.equal(track.cues.length,1);
assert.equal(track.cues[0].startTime,1);
assert.equal(track.cues[0].endTime,2);
assert.equal(track.cues[0].text,"Hello &lt;world&gt; &amp; friends");
assert.equal(captionClear.disabled,false);
await attach("1\n00:00:08,000 --> 00:00:07,000\nBad");
assert.equal(track.cues.length,1,"invalid captions cannot overwrite valid local cues");
assert.equal(checks.length,requestsBefore,"local captions do not make network requests");
walk(dialog).find(n=>n.textContent==="Original (before encode)").click();
assert.equal(track.mode,"disabled");
assert.equal(track.cues.length,0,"changing source clears potentially mismatched timestamps");
await attach(srt);
assert.equal(tracks,1,"reuse text track rather than accumulating tracks");
captionClear.click();
assert.equal(track.cues.length,0);
let resolveCaption;
captionPicker.files=[{name:"local.srt",size:srt.length,text:()=>new Promise(resolve=>resolveCaption=resolve)}];
const pendingCaption=captionPicker.onchange();
dialog.events.close();
resolveCaption(srt);
await pendingCaption;
assert.equal(track.cues.length,0,"async file read cannot reattach after dialog closes");

// A busy diagnostic HEAD does not establish why the original media GET failed.
for (const status of [429,503]) {
 env.watch(row);
 const busyVideo=walk(dialog).find(n=>n.tag==="video");
 busyVideo.error={code:2};busyVideo.onerror();
 checks.at(-1).resolve({status,ok:false});
 await new Promise(resolve=>setImmediate(resolve));
 const busyNotice=walk(dialog).find(n=>n.cls==="playback-error");
 assert.match(walk(busyNotice).find(n=>n.tag==="p").textContent,/availability check is temporarily busy/);
 dialog.events.close();
}
})().catch(error=>{console.error(error);process.exitCode=1;});
