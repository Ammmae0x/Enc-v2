"use strict";
// Optional local design regression: npm install --no-save playwright
// npx playwright install chromium; node tests/dashboard_design_browser.cjs
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
(async () => {
 const browser = await chromium.launch({executablePath: process.env.CHROMIUM_EXECUTABLE || undefined});
 try {
  const page = await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.setDefaultTimeout(8000);
  const ov = {governor:"PRESSURE", cpu_pct:40, memory:{pct:76,stat:{anon:456000000,file:125000000}},
   circuits:[{host:"example.org",state:"OPEN",cooldown_s:30}],queue_length:2501, uptime_seconds:10, disk:{pct:2},
   stages:{encode:{fps:24,ram:{ram_launch_tier:"BALANCED",ram_pools:2,ram_effective_threads:3,ram_frame_threads:1}}}};
  await page.addInitScript(() => {localStorage.setItem("enc_poll_ms","0");});
  await page.route("**/*", route => {
   const url = new URL(route.request().url()), p = url.pathname, asset = assets[p];
   if (require("./dashboard_source.cjs").serveJsAsset(route,p,web)) return;
   if (asset) return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
   if (p === "/api/queue") {
    const current = Number(url.searchParams.get("page")), limit = Number(url.searchParams.get("page_size"));
    assert.equal(limit,30);
    const items = Array.from({length:limit}, (_,i) => {
     const position = (current-1)*limit+i+1;
     return {id:String(position),name:"Episode "+position,position,stage:"queued"};
    });
    return route.fulfill({json:{items,revision:1,page:current,page_size:limit,scheduler:"fifo",hosts:["example.org"],
     total:2501,queue_total:2501,movable_start:0,idle_count:2501,presets:["small"]}});
   }
   return route.fulfill({json: p === "/api/overview" ? ov : {}});
  });
  await page.goto("http://enc-dashboard-fixture.test/");
  await page.locator(".cockpit-hosts button").waitFor();
  assert.equal(await page.locator(".cockpit-plots svg").count(),3);
  assert.match(await page.locator(".cockpit").textContent(),/BALANCED.*PRESSURE/);
  await page.evaluate(async ov => {
   const {cockpit} = await import("/js/views/cockpit.js");
   for (let i=0;i<75;i++) cockpit(document.getElementById("view-root"), ov);
  }, ov);
  assert.equal(await page.locator(".cockpit-plots polyline").first().evaluate(n=>n.points.length),60);
  await page.evaluate(async () => (await import("/js/router.js")).go("queue"));
  await page.getByLabel("Select job 1",{exact:true}).check();
  await page.getByText("Next page",{exact:true}).click();
  await page.getByLabel("Select job 31",{exact:true}).check();
  assert.equal(await page.locator(".queue-table tbody tr").count(),30);
  await page.getByText("Review 2 selected").waitFor();
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth),true);
  const elapsed = await page.evaluate(async () => {
   const start = performance.now();
   for (let i=0;i<30;i++) {
    await new Promise(requestAnimationFrame);
    window.scrollBy(0,45);
   }
   return performance.now()-start;
  });
  console.log("390px Chromium, 30 mounted rows, scroll frames/s",Math.round(30000/elapsed));
  assert.deepEqual(errors,[]);
 } finally { await browser.close(); }
})();
