"use strict";
// Isolated browser test: synthetic history and deliberately held image responses.
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
const app=process.env.THUMB_FIXTURE_APP||path.join(web,"app.js");
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 for(const width of [320,390,1363]){
  const page=await browser.newPage({viewport:{width,height:850}}),requests=[];
  let release,arrived,visibleArrived;const hold=new Promise(resolve=>{release=resolve;});
  const firstRequest=new Promise(resolve=>{arrived=resolve;});
  const visibleRequest=new Promise(resolve=>{visibleArrived=resolve;});
  const withDeadline=async (p,ms)=>{let timer;try{return await Promise.race([p,new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error("Timed out waiting for visible thumbnail")),ms);})]);}finally{clearTimeout(timer);}};
  const rows=Array.from({length:50},(_,i)=>({name:`Synthetic clip ${i}`,history_id:`id${i}`,input_bytes:2000,output_bytes:1000}));
  await page.addInitScript(()=>localStorage.setItem("enc_poll_ms","0"));
  await page.route("**/*",async route=>{
   const req=route.request(),p=new URL(req.url()).pathname;
   const asset=assets[p];
   if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(p==="/app.js"?app:path.join(web,asset[0]))});
   if(p==="/api/history")return route.fulfill({contentType:"application/json",body:JSON.stringify({page:1,total:50,items:rows,summary:{total_jobs:50}})});
   if(p==="/api/analytics")return route.fulfill({contentType:"application/json",body:JSON.stringify({categories:{},trends:{},presets:[],codecs:[]})});
   if(p.startsWith("/api/media/thumb/")){
    const id=Number(p.split("id").at(-1));requests.push(id);arrived(id);if(id>=30)visibleArrived(id);
    await hold;
    return route.fulfill({contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90"><rect width="160" height="90" fill="#458"/></svg>'}).catch(()=>{});
   }
   return route.fulfill({contentType:"application/json",body:"{}"});
  });
  try{
   await page.goto("http://enc-dashboard-fixture.test/");
   await page.getByRole("button",{name:"Analytics",exact:true}).first().click();
   const tiles=page.locator(".history-thumb-button");
   await tiles.first().waitFor({state:"attached"});
   await tiles.first().scrollIntoViewIfNeeded();
   await withDeadline(firstRequest,5000);
   // The response is still held; scrolling far enough must start one new
   // visible request before that old thumbnail completes.
   const first=requests[0];assert.ok(Number.isInteger(first)&&first<10);
   const start=Date.now();
   await tiles.nth(40).scrollIntoViewIfNeeded();
   await withDeadline(visibleRequest,2000);
   assert.equal(requests.length,2,"only one replacement request is started");
   assert.ok(await tiles.nth(first).locator("img").getAttribute("src")===null,"offscreen source released");
   console.log(`${width}px: held thumbnail ${first} replaced by visible ${requests[1]} after ${Date.now()-start}ms, without waiting for held response.`);
  } finally{release();await page.close();}
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
