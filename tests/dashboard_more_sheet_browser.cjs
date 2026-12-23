"use strict";
// Optional browser regression. Install Playwright locally and run with
// node tests/dashboard_more_sheet_browser.cjs (CHROMIUM_EXECUTABLE optional).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const web = path.resolve(__dirname, "../bot/web");
const assets = {
    "/": ["index.html", "text/html"], "/app.js": ["app.js", "application/javascript"],
    "/app.css": ["app.css", "text/css"], "/icon.svg": ["icon.svg", "image/svg+xml"],
};
(async () => {
    const browser = await chromium.launch({executablePath: process.env.CHROMIUM_EXECUTABLE || undefined});
    try {
        for (const [width, height] of [[320,568], [390,844], [640,360], [480,270], [320,240]]) {
            const page = await browser.newPage({viewport: {width, height}});
            let posts = 0;
            await page.addInitScript(() => localStorage.setItem("enc_poll_ms", "0"));
            await page.route("**/*", route => {
                const request = route.request(), pathname = new URL(request.url()).pathname;
                if (request.method() !== "GET") { posts++; return route.fulfill({status:400,body:"{}"}); }
                if (require("./dashboard_source.cjs").serveJsAsset(route, pathname, web)) return;
                const asset = assets[pathname];
                return asset ? route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))})
                    : route.fulfill({contentType:"application/json",body:"{}"});
            });
            await page.goto("http://enc-dashboard-fixture.test/");
            const more = page.getByRole("button", {name:"More",exact:true});
            await more.focus();
            await page.keyboard.press("Enter");
            const sheet = page.locator("#more-sheet");
            await sheet.waitFor({state:"visible"});
            assert.equal(await more.getAttribute("aria-expanded"),"true");
            assert.equal(await page.evaluate(()=>document.activeElement.id),"more-close");
            const bounds = await page.locator(".sheet-panel").boundingBox();
            assert.ok(bounds.y>=-1 && bounds.y+bounds.height<=height+1,"sheet fits the viewport");
            for (let i=0;i<9;i++) {
                await page.keyboard.press("Tab");
                assert.ok(await page.evaluate(()=>{
                    const e=document.activeElement,p=document.querySelector(".sheet-panel");
                    if (!p.contains(e)) return false;
                    const r=e.getBoundingClientRect(),pr=p.getBoundingClientRect(),head=p.querySelector(".sheet-head").getBoundingClientRect();
                    const top=e.id==="more-close"?pr.top:Math.max(pr.top,head.bottom);
                    return r.top>=top-1&&r.bottom<=pr.bottom+1;
                }),"keyboard focus stays in the visible sheet");
            }
            for(let i=0;i<9;i++){
                await page.keyboard.press("Shift+Tab");
                assert.ok(await page.evaluate(()=>document.querySelector(".sheet-panel").contains(document.activeElement)));
            }
            await page.keyboard.press("Escape");
            await sheet.waitFor({state:"hidden"});
            assert.equal(await more.getAttribute("aria-expanded"),"false");
            assert.equal(await page.evaluate(()=>document.activeElement.dataset.nav),"__more");
            // Selecting a different section and resizing to desktop also dismiss it.
            await page.keyboard.press("Enter");
            await sheet.getByRole("button",{name:"Presets",exact:true}).click();
            await sheet.waitFor({state:"hidden"});
            assert.equal(await page.locator("#view-title").textContent(),"Presets");
            await more.click();
            await page.setViewportSize({width:1024,height:768});
            await sheet.waitFor({state:"hidden"});
            assert.equal(posts,0,"navigation must not issue mutation requests");
            console.log(`More sheet passed at ${width}×${height}`);
            await page.close();
        }
    } finally { await browser.close(); }
})().catch(err=>{console.error(err);process.exitCode=1;});
