"use strict";
// Optional real-browser test. Install Playwright locally and run
// node tests/live_preview_controls_browser.cjs (CHROMIUM_EXECUTABLE optional).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const web = path.resolve(__dirname, "../bot/web");
const fixture = {active_job:{stage:"encode",id:"job",preview_id:"attempt",name:"Synthetic image",preset:"fast",
    codec:"libx265",progress_pct:32,processed_seconds:64,duration_seconds:200,eta_seconds:90,fps:40}};
const assets = {
    "/":["index.html","text/html"], "/app.js":["app.js","application/javascript"],
    "/app.css":["app.css","text/css"], "/icon.svg":["icon.svg","image/svg+xml"],
};
const picture = '<svg xmlns="http://www.w3.org/2000/svg" width="540" height="720"><rect width="540" height="720" fill="#34506f"/><circle cx="270" cy="360" r="110" fill="#34d399"/></svg>';
(async()=>{
    const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
    try{
        for(const width of [320,390,1363]){
            const page=await browser.newPage({viewport:{width,height:850}});
            let frames=0,posts=0,hold=false,stale=false,release;
            await page.addInitScript(()=>{localStorage.setItem("enc_poll_ms","0");localStorage.setItem("enc_live_interval_ms","3000");});
            await page.route("**/*",async route=>{
                const req=route.request(),url=new URL(req.url()),p=url.pathname;
                if(req.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
                if(p==="/api/encode/preview"){
                    const n=++frames;
                    if(hold){hold=false;await new Promise(r=>{release=r;});}
                    try{await route.fulfill({contentType:"image/svg+xml",
                        headers:{"X-Frame-Seconds":String(n*10),"X-Frame-Stale":stale?"1":"0","X-Frame-Age-Seconds":stale?"15":"0"},
                        body:picture});}catch(_){/* an intentionally cancelled browser request */}
                    return;
                }
                const asset=assets[p];
                if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
                return route.fulfill({contentType:"application/json",body:JSON.stringify(p==="/api/overview"?fixture:{})});
            });
            await page.goto("http://enc-dashboard-fixture.test/");
            await page.locator("button:visible").filter({hasText:/^Live( Preview)?$/}).click();
            const frame=page.locator(".live-frame-xl"), badge=page.locator(".live-viewport-card .card-label .pill"), age=page.locator(".live-frame-age");
            const select=page.getByRole("combobox",{name:"Live preview auto-refresh interval"});
            await frame.waitFor({state:"visible"});
            assert.equal(await badge.textContent(),"Live");
            const ready=await frame.evaluate(e=>({w:e.naturalWidth,h:e.naturalHeight,fit:getComputedStyle(e).objectFit}));
            assert.deepEqual(ready,{w:540,h:720,fit:"contain"});
            const geometry=await page.evaluate(()=>({overflow:document.documentElement.scrollWidth-innerWidth,
                controls:[...document.querySelectorAll(".live-preview-control")].map(e=>Math.round(e.getBoundingClientRect().height)),
                quick:document.querySelector(".live-quick-stats").getBoundingClientRect().height,
                quickPct:document.querySelector(".live-quick-stats strong").textContent}));
            assert.ok(geometry.overflow<=0);
            assert.equal(geometry.controls.length,4,"the current Pause/Resume action keeps its responsive touch target");
            assert.equal(geometry.quickPct,"32.0%");
            if(width<=680){assert.ok(geometry.controls.every(h=>h>=44)); assert.ok(geometry.quick>0);}
            else assert.equal(geometry.quick,0,"desktop telemetry already provides the summary");
            // Hold the next automatic request, then turn Off while it is in flight.
            const before=await frame.getAttribute("src");
            hold=true;
            await page.waitForRequest(r=>new URL(r.url()).pathname==="/api/encode/preview",{timeout:8000});
            await select.selectOption("0");
            assert.equal(await badge.textContent(),"Auto off");
            assert.equal(await frame.getAttribute("src"),before);
            if(release)release();
            const frozen=frames;
            await page.waitForTimeout(1200);
            assert.equal(frames,frozen);
            assert.match(await age.textContent(),/^Age (?:[1-9]\d*)s$/);
            // Manual refresh is permitted while Off and must not imply auto mode.
            const manual=page.waitForRequest(r=>new URL(r.url()).searchParams.get("fresh")==="1");
            await page.getByRole("button",{name:"Refresh Now",exact:true}).click();
            await manual;
            await page.waitForFunction(src=>document.querySelector(".live-frame-xl").getAttribute("src")!==src,before);
            assert.equal(await badge.textContent(),"Auto off");
            assert.match(await age.textContent(),/^Age [01]s$/);
            // A stale cached response retains the age and an explicit warning.
            stale=true;
            const last=await frame.getAttribute("src");
            await page.getByRole("button",{name:"Refresh Now",exact:true}).click();
            await page.waitForFunction(src=>document.querySelector(".live-frame-xl").getAttribute("src")!==src,last);
            assert.equal(await badge.textContent(),"Last frame · refresh");
            assert.match(await age.textContent(),/^Age 1[5-9]s$/);
            stale=false;
            // Re-enabling Auto must immediately obtain one good frame.
            await select.selectOption("10000");
            await page.waitForFunction(()=>document.querySelector(".live-viewport-card .card-label .pill").textContent==="Live");
            assert.equal(await select.inputValue(),"10000");
            assert.equal(posts,0,"changing refresh cadence is browser-local");
            await page.close();
            console.log(`Live Preview verified at ${width}px`);
        }
    }finally{await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
