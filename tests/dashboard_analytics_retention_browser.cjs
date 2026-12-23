"use strict";
// Isolated real Chromium regression; no external service or media required.
const assert=require("node:assert/strict"), fs=require("node:fs"), path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
const app=process.env.ANALYTICS_FIXTURE_APP||path.join(web,"app.js");
const entries=Array.from({length:50},(_,i)=>({name:`fixture-preset-${i}`,jobs:i+1,avg_saved_pct:42,saved_gb:2.4,avg_speed:1.8,avg_ssim:0.97,success_rate:100,quarantine_rate:0,efficiency:80}));
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 for(const width of [320,390,1363]){
  const page=await browser.newPage({viewport:{width,height:850}});
  let analyticsRequests=0, unavailable=false, changed=false, posts=0;
  await page.addInitScript(()=>localStorage.setItem("enc_poll_ms","0"));
  await page.route("**/*",async route=>{
   const request=route.request(),p=new URL(request.url()).pathname;
   if(request.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
   const asset=assets[p];
   if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(p==="/app.js"?app:path.join(web,asset[0]))});
   if(p==="/api/history")return route.fulfill({contentType:"application/json",body:JSON.stringify({page:1,total:1,items:[{name:"Synthetic job",input_bytes:2000,output_bytes:1000}],summary:{total_jobs:1}})});
   if(p==="/api/analytics"){
    analyticsRequests++;
    return route.fulfill({status:unavailable?503:200,contentType:"application/json",body:JSON.stringify(unavailable?{}:{categories:{},trends:{},presets:changed?[{...entries[0],jobs:123},...entries.slice(1)]:entries,codecs:entries})});
   }
   return route.fulfill({contentType:"application/json",body:"{}"});
  });
  await page.goto("http://enc-dashboard-fixture.test/");
  await page.getByRole("button",{name:"Analytics",exact:true}).first().click();
  const table=page.locator('[data-analytics-table="Preset"]'),slot=page.locator(".secondary-panel");
  await table.waitFor();
  assert.equal(await slot.locator("tbody tr").count(),100);
  const refresh=page.getByRole("button",{name:"Refresh History",exact:true});
  await table.evaluate(t=>{t.dataset.fixtureIdentity="original";t.scrollLeft=180;});
  const left=await table.evaluate(t=>t.scrollLeft);
  for(let i=0;i<5;i++){
   const response=page.waitForResponse(r=>new URL(r.url()).pathname==="/api/analytics");
   await refresh.click();await response;await page.waitForFunction(()=>!document.querySelector(".history-refresh").disabled);
   assert.equal(await table.getAttribute("data-fixture-identity"),"original","unchanged response replaced the table");
   assert.equal(await table.evaluate(t=>t.scrollLeft),left);
  }
  unavailable=true;
  await refresh.click();
  await slot.getByText("Preset efficiency refresh failed. Showing the last successful results.").waitFor();
  assert.equal(await slot.locator("tbody tr").count(),100);
  assert.equal(await table.getAttribute("data-fixture-identity"),"original");
  unavailable=false;
  await slot.getByRole("button",{name:"Retry",exact:true}).click();
  await slot.getByText("Preset efficiency refresh failed. Showing the last successful results.").waitFor({state:"hidden"});
  await page.waitForFunction(()=>document.querySelector(".secondary-panel")?.children.length===1);
  assert.equal(await table.getAttribute("data-fixture-identity"),"original");
  assert.equal(await table.evaluate(t=>t.scrollLeft),left);
  changed=true;
  await refresh.click();await table.getByText("123",{exact:true}).waitFor();
  assert.equal(await table.getAttribute("data-fixture-identity"),null);
  assert.equal(await table.evaluate(t=>t.scrollLeft),left);
  assert.equal(analyticsRequests,9);assert.equal(posts,0);
  console.log(`${width}px: 100 rows kept through 5 unchanged refreshes and a failed/retried refresh; changed data displayed, scroll=${left}px.`);
  await page.close();
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
