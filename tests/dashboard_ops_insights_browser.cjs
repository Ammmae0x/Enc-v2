"use strict";
// Optional real-browser test; install Playwright, then run with Node.
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
const logs=[
 {seq:1,level:"INFO",logger:"encoder",message:"encode started",ts:1700000000},
 {seq:2,level:"WARNING",logger:"telegram.transport",message:"transfer retry",ts:1700000001},
 {seq:3,level:"WARN",logger:"telegram.transport",message:"transfer retry",ts:1700000002},
 {seq:4,level:"ERROR",logger:"encoder",message:"synthetic error",ts:1700000003},
 {seq:5,level:"CRITICAL",logger:"telegram.transport",message:"synthetic error",ts:1700000004},
 {seq:6,level:"DEBUG",logger:"encoder",message:"diagnostic",ts:1700000005},
];
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 for(const width of [320,390,1363]){
  const page=await browser.newPage({viewport:{width,height:850}});
  let posts=0;await page.addInitScript(()=>localStorage.setItem("enc_poll_ms","0"));
  await page.route("**/*",route=>{
   const req=route.request(),p=new URL(req.url()).pathname;
   if(req.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
   const asset=assets[p];if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
   return route.fulfill({contentType:"application/json",body:JSON.stringify(p==="/api/ops"?{logs,error_count:4}:{})});
  });
  await page.goto("http://enc-dashboard-fixture.test/");
  if(width<900)await page.getByRole("button",{name:"More",exact:true}).click();
  await page.locator((width<900?"#more-nav":"#sidebar-nav")+' [data-nav="ops"]').click();
  await page.locator(".ops-log-insights").waitFor();
  const chip=level=>page.locator(`.ops-log-filter[data-level="${level}"]`);
  for(const [level,count] of [["ALL",6],["ISSUES",4],["WARN",2],["ERROR",2],["INFO",1]])assert.equal(await chip(level).locator("strong").textContent(),String(count));
  assert.ok(await page.getByText("telegram.transport · 3 issues",{exact:true}).isVisible());
  await chip("ISSUES").click();assert.equal(await page.locator(".log-row").count(),4);
  assert.equal(await page.getByLabel("Log level filter").inputValue(),"ISSUES");
  await page.getByLabel("Filter logs by logger or message").fill("telegram.transport");
  assert.equal(await page.locator(".log-row").count(),3);
  await chip("WARN").click();assert.equal(await page.locator(".log-row").count(),2);
  await chip("ERROR").click();assert.equal(await page.locator(".log-row").count(),1);
  await page.getByLabel("Filter logs by logger or message").fill("");
  assert.equal(await page.locator(".log-row").count(),2);
  const layout=await page.evaluate(()=>({overflow:Math.max(0,document.documentElement.scrollWidth-innerWidth),heights:[...document.querySelectorAll(".ops-log-filter")].map(e=>e.getBoundingClientRect().height)}));
  assert.equal(layout.overflow,0);if(width<=680)assert.ok(layout.heights.every(h=>h>=44));
  assert.equal(posts,0,"filtering logs must not mutate or clear them");
  await page.close();console.log(`Operations issue filters verified at ${width}px`);
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
