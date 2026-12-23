"use strict";
// Optional real-browser test; install Playwright, then run with Node.
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
const picture=(w,h,color)=>"data:image/svg+xml;base64,"+Buffer.from(`<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}"><rect width="${w}" height="${h}" fill="${color}"/><circle cx="${w/2}" cy="${h/2}" r="${Math.min(w,h)/4}" fill="#34d399"/></svg>`).toString("base64");
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 for(const theme of ["dark","light"]) for(const width of [320,390,1363]){
  const page=await browser.newPage({viewport:{width,height:850}});
  let requests=0,posts=0,mismatch=false,scope=[];
  await page.addInitScript(theme=>{localStorage.setItem("enc_poll_ms","0");localStorage.setItem("enc_theme",theme);},theme);
  await page.route("**/*",route=>{
   const req=route.request(),url=new URL(req.url()),p=url.pathname;
   if(req.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
   const asset=assets[p];
   if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
   if(p==="/api/encode/compare"){requests++;scope.push([url.searchParams.get("live"),url.searchParams.get("preview_id")]);return route.fulfill({contentType:"application/json",body:JSON.stringify({before:picture(540,720,"#34506f"),after:mismatch?picture(640,360,"#1a3344"):picture(360,480,"#1a3344"),...(mismatch?{}:{frame_times:{before_seconds:61.4,after_seconds:1.333,alignment_error_ms:67}})})});}
   if(p==="/api/overview")return route.fulfill({contentType:"application/json",body:JSON.stringify({active_job:{stage:"encode",id:"job",preview_id:"attempt-one",name:"Synthetic video",preset:"fast",codec:"libx265",progress_pct:32,processed_seconds:64,duration_seconds:200}})});
   if(p==="/api/encode/preview")return route.fulfill({contentType:"image/svg+xml",body:Buffer.from(picture(540,720,"#34506f").split(",")[1],"base64")});
   return route.fulfill({contentType:"application/json",body:"{}"});
  });
  await page.goto("http://enc-dashboard-fixture.test/");
  await page.locator("button:visible").filter({hasText:/^Live( Preview)?$/}).click();
  const open=page.getByRole("button",{name:"Compare frames",exact:true});
  await open.click();
  const dialog=page.locator(".compare-dialog"), stage=dialog.locator(".split-view"), range=dialog.getByRole("slider");
  await stage.waitFor({state:"visible"});
  assert.equal(await dialog.getByRole("button",{name:"Slider",exact:true}).getAttribute("aria-pressed"),"true");
  assert.equal(await dialog.locator(".compare-info-card strong").first().textContent(),"540 × 720");
  assert.equal(await dialog.locator(".compare-info-card strong").last().textContent(),"360 × 480");
  assert.deepEqual(await dialog.locator(".compare-frame-time").allTextContents(),["Frame @ 01:01.400","Frame @ 00:01.333"]);
  assert.match(await dialog.locator(".compare-timing-note").textContent(),/67 ms/);
  const shortcuts=dialog.locator(".split-shortcuts");
  await shortcuts.getByRole("button",{name:"Original",exact:true}).click();
  assert.equal(await range.inputValue(),"100");
  assert.equal(await range.getAttribute("aria-valuetext"),"100% Original · 0% Encoded");
  await shortcuts.getByRole("button",{name:"50 / 50",exact:true}).click();assert.equal(await range.inputValue(),"50");
  await shortcuts.getByRole("button",{name:"Encoded",exact:true}).click();assert.equal(await range.inputValue(),"0");
  await range.focus();await page.keyboard.press("End");assert.equal(await range.inputValue(),"100");
  assert.equal(await stage.evaluate(e=>getComputedStyle(e).touchAction),"pan-y");
  await dialog.getByRole("button",{name:"Side by side",exact:true}).click();
  const both=dialog.locator(".split-stacked");assert.ok(await both.isVisible());assert.equal(await stage.isVisible(),false);
  assert.equal(await both.evaluate(e=>getComputedStyle(e).display),"grid");
  await dialog.getByRole("button",{name:"Stacked",exact:true}).click();assert.equal(await both.evaluate(e=>getComputedStyle(e).display),"flex");
  await dialog.getByRole("button",{name:"Flip",exact:true}).click();assert.ok(await stage.isVisible());
  const flip=dialog.locator(".split-flip-btn");await flip.focus();await page.keyboard.press("Enter");
  assert.equal(await flip.getAttribute("aria-pressed"),"true");
  const initialWidth=(await dialog.boundingBox()).width;
  await dialog.getByRole("button",{name:"Expand view",exact:true}).click();
  const expandedWidth=(await dialog.boundingBox()).width;
  if(width>600)assert.ok(expandedWidth>initialWidth);
  assert.equal(await dialog.getByRole("button",{name:"Normal view",exact:true}).getAttribute("aria-pressed"),"true");
  assert.equal(requests,1,"mode, split and view-size changes must not re-extract frames");
  assert.ok(await dialog.getByText("Captured frames",{exact:true}).isVisible());
  // Refreshing the same active encode should preserve deliberate viewing
  // choices rather than force the operator back to the default slider.
  await dialog.getByRole("button",{name:"Refresh pair",exact:true}).click();
  await dialog.locator(".split-mode-btn").first().waitFor({state:"visible"});
  assert.equal(await dialog.getByRole("button",{name:"Flip",exact:true}).getAttribute("aria-pressed"),"true");
  assert.equal(await dialog.locator(".split-flip-btn").getAttribute("aria-pressed"),"true");
  assert.equal(await dialog.getByRole("button",{name:"Normal view",exact:true}).getAttribute("aria-pressed"),"true");
  await dialog.getByRole("button",{name:"Slider",exact:true}).click();
  assert.equal(await range.inputValue(),"100");
  assert.equal(requests,2);
  mismatch=true;await dialog.getByRole("button",{name:"Refresh pair",exact:true}).click();
  await dialog.locator(".split-stacked").waitFor({state:"visible"});
  assert.equal(await dialog.getByRole("button",{name:"Side by side",exact:true}).getAttribute("aria-pressed"),"true");
  assert.ok(await dialog.locator(".compare-geometry-note").isVisible());
  assert.equal(await dialog.locator(".compare-frame-time").count(),0);
  assert.equal(await dialog.locator(".compare-timing-note").isVisible(),false);
  assert.equal(await dialog.locator(".compare-info-card strong").last().textContent(),"640 × 360");
  const layout=await dialog.evaluate(d=>({overflow:d.scrollWidth-d.clientWidth,modeButtons:[...d.querySelectorAll(".split-mode-btn")].map(e=>Math.round(e.getBoundingClientRect().height)),fits:[...d.querySelectorAll(".split-stack-item img")].map(e=>getComputedStyle(e).objectFit)}));
  assert.ok(layout.overflow<=1);
  if(width<=600)assert.ok(layout.modeButtons.every(h=>h>=44));
  assert.deepEqual(layout.fits,["contain","contain"]);assert.equal(requests,3);assert.deepEqual(scope,[["1","attempt-one"],["1","attempt-one"],["1","attempt-one"]]);assert.equal(posts,0);
  await page.close();console.log(`Comparison studio passed at ${width}px · ${theme}`);
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
