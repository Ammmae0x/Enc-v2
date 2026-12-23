"use strict";
// Optional real-browser test; install Playwright, then run this file with Node.
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
let pct=12,dl=25,ul=16,preview="attempt1",transfer="owned-transfer",uploadToken="owned-upload",paused=false,estimated=false,transferState=null,part=null,parts=null;
const data=()=>({queue_length:2,memory:{pct:20},disk:{pct:30},active_job:{
 stage:"encode",id:"job",preview_id:preview,name:"Synthetic clip",progress_pct:pct,is_paused:paused,elapsed_seconds:30,eta_seconds:20,
 },stages:{encode:{progress:pct,preview_id:preview,name:"Synthetic clip",is_paused:paused},
 download:{progress:dl,progress_token:transfer,display_name:"Download",current_bytes:dl,total_bytes:100,progress_estimated:estimated,eta:estimated?33:null,transfer_state:transferState,fragment_index:part,fragment_count:parts},
 upload:{progress:ul,progress_token:uploadToken,display_name:"Upload",current_bytes:ul,total_bytes:100}}});
const image='<svg xmlns="http://www.w3.org/2000/svg" width="540" height="720"><rect width="540" height="720" fill="#34506f"/></svg>';
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 const page=await browser.newPage({viewport:{width:390,height:850}});
 await page.addInitScript(()=>{localStorage.setItem("enc_poll_ms","0");localStorage.setItem("enc_live_interval_ms","0");});
 let posts=0;
 await page.route("**/*",route=>{
  const req=route.request(),p=new URL(req.url()).pathname;
  if(req.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
  const asset=assets[p];
  if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
  if(p==="/api/encode/preview")return route.fulfill({contentType:"image/svg+xml",body:image});
  return route.fulfill({contentType:"application/json",body:JSON.stringify(p==="/api/overview"?data():{})});
 });
 await page.goto("http://enc-dashboard-fixture.test/");
 const active=".live-job .stage-pbar";
 const download=".stage-grid .stage-card:nth-child(1) .stage-pbar";
 const encode=".stage-grid .stage-card:nth-child(2) .stage-pbar";
 const upload=".stage-grid .stage-card:nth-child(3) .stage-pbar";
 const waitActual=(selector,n)=>page.waitForFunction(({selector,n})=>Number(document.querySelector(selector)?.getAttribute("aria-valuenow"))===n,{selector,n});
 const visible=selector=>page.locator(selector+" .pbar-fill").getAttribute("width").then(Number);
 const refresh=()=>page.getByRole("button",{name:"Refresh",exact:true}).click();
 await waitActual(active,12);
 assert.equal(await visible(active),12);
 pct=50;dl=70;ul=63;await refresh();await waitActual(active,50);
 assert.ok(await visible(active)<50);assert.ok(await visible(download)<70);assert.ok(await visible(encode)<50);assert.ok(await visible(upload)<63);
 await page.waitForTimeout(400);
 const mid=await visible(active);assert.ok(mid>12&&mid<50);
 await refresh();await waitActual(active,50);assert.ok(await visible(active)>=mid-0.1);
 await page.waitForFunction(sel=>Number(document.querySelector(sel+" .pbar-fill").getAttribute("width"))===50,active);
 assert.equal(await visible(encode),50);
 assert.equal(await visible(download),70);assert.equal(await visible(upload),63);
 // Metadata estimates are apparent in the numeric label and accessible name.
 estimated=true;dl=75;await refresh();await waitActual(download,75);
 assert.equal(await page.locator(download).getAttribute("aria-valuetext"),"Estimated 75.0 percent");
 assert.match(await page.locator(".stage-grid .stage-card:nth-child(1) .card-label .pill").textContent(),/^≈75\.0%$/);
 assert.match(await page.locator(".stage-grid .stage-card:nth-child(1) .stage-foot").textContent(),/Est\. ETA/);
 estimated=false;dl=60;await refresh();await waitActual(download,60);
 assert.equal(await visible(download),60,"authoritative size correction snaps");
 assert.equal(await page.locator(download).getAttribute("aria-valuetext"),null);
 // An actual replacement with the same filename must never inherit the old bar.
 pct=5;dl=10;ul=4;preview="attempt2";transfer="other-transfer";uploadToken="new-upload";
 await refresh();await waitActual(active,5);
 assert.equal(await visible(active),5);assert.equal(await visible(download),10);assert.equal(await visible(upload),4);
 pct=25;paused=true;await refresh();await waitActual(active,25);
 assert.equal(await visible(active),25);
 assert.equal(await page.locator(encode+" .pbar-fill").evaluate(e=>e.classList.contains("active")),false);
 paused=false;await refresh();
 await page.emulateMedia({reducedMotion:"reduce"});
 pct=60;await refresh();await waitActual(active,60);assert.equal(await visible(active),60);
 await page.emulateMedia({reducedMotion:"no-preference"});
 // Part metadata is a label, never an invented byte percentage.
 const downloadCard=page.locator(".stage-grid .stage-card:nth-child(1)");
 dl=null;part=2;parts=5;await refresh();
 await downloadCard.getByText("Part 2 of 5",{exact:true}).waitFor();
 assert.equal(await downloadCard.locator("progress.stage-unknown-progress").count(),1);
 transferState="stale";await refresh();
 await downloadCard.getByText("No recent update",{exact:true}).waitFor();
 assert.equal(await downloadCard.locator("progress.stage-unknown-progress").count(),0);
 assert.ok(await downloadCard.locator(".stage-unknown-idle").isVisible());
 transferState=null;part=6;parts=5;await refresh();
 await downloadCard.locator("progress.stage-unknown-progress").waitFor();
 assert.equal(await downloadCard.getByText(/^Part /).count(),0);
 // The dedicated Live view also retains a truthful confirmed accessible value.
 await page.getByRole("button",{name:"Live Preview",exact:true}).click();
 const live=".live-telemetry-card .stage-pbar";await waitActual(live,60);
 pct=85;await page.getByRole("button",{name:"Live Preview",exact:true}).click();await waitActual(live,85);
 assert.ok(await visible(live)<85);await page.waitForFunction(sel=>Number(document.querySelector(sel+" .pbar-fill").getAttribute("width"))===85,live);
 assert.equal(await page.locator(".live-pct").textContent(),"85.0%");
 assert.equal(await page.locator(".live-quick-stats strong").first().textContent(),"85.0%");
 assert.equal(posts,0);
 await page.close();console.log("Confirmed progress: Overview, pipeline transfers and Live (real Chromium) passed");
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
