"use strict";
// Local UI fixture using synthetic URLs; no remote profile or media access.
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 for(const width of [320,390,1363]){
  const page=await browser.newPage({viewport:{width,height:850}});let posts=[],external=0;
  await page.addInitScript(()=>localStorage.setItem("enc_poll_ms","0"));
  await page.route("**/*",route=>{
   const req=route.request(),u=new URL(req.url()),p=u.pathname;
   if(u.hostname!=="enc-dashboard-fixture.test"){external++;return route.abort();}
   if(req.method()!=="GET"){posts.push({p,data:req.postDataJSON()});return route.fulfill({contentType:"application/json",body:JSON.stringify({ok:true,name:"Synthetic job"})});}
   const asset=assets[p];if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
   if(p==="/api/queue")return route.fulfill({contentType:"application/json",body:JSON.stringify({items:[],presets:[],revision:1})});
   return route.fulfill({contentType:"application/json",body:"{}"});
  });
  await page.goto("http://enc-dashboard-fixture.test/");
  await page.locator((width>=900?"#sidebar-nav":"#bottom-nav")+' [data-nav="queue"]').click();
  await page.getByRole("button",{name:"Add Job",exact:true}).click();
  await page.getByRole("button",{name:"Preview exported list",exact:true}).click();
  const dialog=page.locator("dialog"),input=dialog.getByLabel("Exported direct media URLs"),checks=dialog.getByRole("checkbox");
  const urls=Array.from({length:50},(_,i)=>`https://media.example.test/clip${i}.mp4`);
  await dialog.getByLabel("Open exported media list").setInputFiles({name:"export.m3u",mimeType:"text/plain",buffer:Buffer.from(["#EXTM3U",...urls,urls[0],"https://media.example.test/profile"].join("\n"))});
  await dialog.getByRole("status").getByText("50 direct video file(s) · 1 duplicate(s) skipped · 1 unsupported line(s)").waitFor();
  assert.equal(await checks.count(),50);
  await dialog.getByRole("button",{name:"Select all",exact:true}).click();assert.ok(await dialog.getByText("50 of 50 selected").isVisible());
  assert.equal(await dialog.getByRole("button",{name:"Prepare one job"}).isEnabled(),false);
  await dialog.getByText("Show selected links to copy",{exact:true}).click();
  assert.equal(await dialog.getByLabel("Selected direct media URLs").inputValue(),urls.join("\n"));
  assert.equal(await dialog.evaluate(d=>d.scrollWidth-d.clientWidth),0);
  await dialog.getByRole("button",{name:"Clear selection",exact:true}).click();
  await checks.nth(29).check();assert.equal(await dialog.getByRole("button",{name:"Prepare one job"}).isEnabled(),true);
  await dialog.getByRole("button",{name:"Prepare one job"}).click();
  assert.equal(await page.locator('[data-role="q-url"]').inputValue(),urls[29]);
  assert.equal(await page.locator('[data-role="q-extractor"]').inputValue(),"");
  assert.equal(posts.length,0,"selection only prepares a single job; it does not enqueue it");
  assert.equal(external,0,"preview cannot access any media host");
  await page.getByRole("button",{name:"Enqueue URL",exact:true}).click();
  await page.waitForFunction(()=>!document.querySelector('[data-role="q-url"]'));
  assert.deepEqual(posts,[{p:"/api/queue/enqueue",data:{url:urls[29]}}]);
  await page.close();console.log(`${width}px: 50 local preview rows, duplicate/unsupported filtering, selection and manual one-job confirmation; zero media-host requests.`);
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
