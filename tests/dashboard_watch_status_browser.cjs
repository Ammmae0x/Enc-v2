"use strict";
// Optional local browser fixture; requires FFmpeg and Playwright.
const assert=require("node:assert/strict"),fs=require("node:fs"),os=require("node:os"),path=require("node:path");
const {execFileSync}=require("node:child_process"),{chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
const folder=fs.mkdtempSync(path.join(os.tmpdir(),"enc-watch-status-")),file=path.join(folder,"synthetic.webm");
(async()=>{
 execFileSync("ffmpeg",["-v","error","-f","lavfi","-i","testsrc2=size=320x180:rate=10","-t","5","-an","-c:v","libvpx","-deadline","realtime","-threads","1",file]);
 const media=fs.readFileSync(file);
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 for(const width of [320,390,1363]){
  const page=await browser.newPage({viewport:{width,height:850}});
  let held=true,release,head=0,posts=0;
  const hold=new Promise(resolve=>{release=resolve;});
  await page.addInitScript(()=>localStorage.setItem("enc_poll_ms","0"));
  await page.route("**/*",async route=>{
   const req=route.request(),p=new URL(req.url()).pathname;
   if(req.method()==="HEAD"){head++;return route.fulfill({status:200,body:""});}
   if(req.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
   const asset=assets[p];
   if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
   if(p==="/api/history")return route.fulfill({contentType:"application/json",body:JSON.stringify({page:1,total:1,items:[{name:"Synthetic video.webm",history_id:"fixture-key",has_original_source:true,input_bytes:2000,output_bytes:1000}],summary:{total_jobs:1}})});
   if(p==="/api/media/stream/fixture-key"){
    if(held){held=false;await hold;}
    const match=/^bytes=(\d+)-(\d*)$/.exec(req.headers().range||"");
    const start=match?Number(match[1]):0,end=match&&match[2]?Math.min(media.length-1,Number(match[2])):media.length-1;
    return route.fulfill({status:match?206:200,contentType:"video/webm",headers:{"Accept-Ranges":"bytes",...(match?{"Content-Range":`bytes ${start}-${end}/${media.length}`}:{})},body:media.subarray(start,end+1)});
   }
   if(p.startsWith("/api/media/thumb/"))return route.fulfill({status:404,body:""});
   return route.fulfill({contentType:"application/json",body:"{}"});
  });
  await page.goto("http://enc-dashboard-fixture.test/");
  await page.getByRole("button",{name:"Analytics",exact:true}).first().click();
  await page.getByRole("button",{name:"Watch",exact:true}).click();
  const dialog=page.locator("dialog"),badge=dialog.locator(".playback-status .pill"),video=dialog.locator("video");
  await badge.waitFor();assert.equal(await badge.textContent(),"Loading");
  release();
  await page.waitForFunction(()=>document.querySelector("dialog video")?.readyState>=2,{timeout:10000});
  await badge.getByText("Ready",{exact:true}).waitFor({timeout:5000});
  // Load a local generated-style caption, verify native cue rendering data
  // and no extra request to the server. The synthetic video has no audio.
  const captionPicker=dialog.getByLabel("Load local SRT subtitles");
  await captionPicker.setInputFiles({name:"test.srt",mimeType:"text/plain",
   buffer:Buffer.from("1\n00:00:00,100 --> 00:00:02,000\nLocal subtitle\n")});
  await page.waitForFunction(()=>document.querySelector("dialog video")?.textTracks[0]?.cues?.length===1);
  assert.equal(await video.evaluate(v=>v.textTracks[0].mode),"showing");
  assert.equal(await video.evaluate(v=>v.textTracks[0].cues[0].text),"Local subtitle");
  assert.equal(posts,0,"local caption loading must not upload files");
  await video.evaluate(v=>v.play());
  await badge.getByText("Playing",{exact:true}).waitFor({timeout:5000});
  await page.waitForFunction(()=>document.querySelector("dialog video")?.textTracks[0]?.activeCues?.length===1);
  await video.evaluate(v=>{v.pause();v.currentTime=3;});
  await page.waitForFunction(()=>{const v=document.querySelector("dialog video");return v&&!v.seeking&&v.currentTime>=2.9;});
  assert.equal(await badge.textContent(),"Ready");
  const layout=await dialog.evaluate(d=>({overflow:d.scrollWidth-d.clientWidth,status:d.querySelector(".playback-status").getBoundingClientRect().height}));
  assert.ok(layout.overflow<=1);assert.ok(layout.status>=42);
  assert.equal(head,0,"normal buffering and seeking make no diagnostic HEAD");
  assert.equal(posts,0);
  await dialog.getByRole("button",{name:"Close",exact:true}).click();
  await page.getByRole("button",{name:"Watch",exact:true}).click();
  const resume=dialog.getByRole("button",{name:"Resume @ 00:03",exact:true});
  await resume.waitFor();
  await page.waitForFunction(()=>document.querySelector("dialog video")?.readyState>=1);
  assert.ok(await video.evaluate(v=>v.currentTime<0.05&&v.paused),"reopening does not automatically seek or play");
  await resume.click();
  await page.waitForFunction(()=>{const v=document.querySelector("dialog video");return v&&!v.seeking&&v.currentTime>=2.9;});
  assert.equal(await video.evaluate(v=>v.paused),true);
  assert.equal(await resume.isVisible(),false);
  await dialog.getByRole("button",{name:"Original (before encode)",exact:true}).click();
  await page.waitForFunction(()=>{const v=document.querySelector("dialog video");return v&&v.readyState>=1&&v.currentSrc.includes("source=original");});
  assert.equal(await dialog.getByRole("button",{name:/Resume @/}).count(),0,"original has no encoded bookmark");
  assert.equal(head,0);
  await dialog.getByRole("button",{name:"Close",exact:true}).click();
  await page.close();console.log(`Playback status and optional resume verified at ${width}px with actual synthetic video`);
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(()=>fs.rmSync(folder,{recursive:true,force:true}));
