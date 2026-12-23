"use strict";
// Optional real-browser regression (no live service or media):
// npm install --no-save playwright && npx playwright install chromium
// node tests/settings_layout_browser.cjs
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const web = path.resolve(__dirname, "../bot/web");
const source = require("./dashboard_source.cjs").readDashboardSource(path.join(web, "app.js"));
const groups = JSON.parse(JSON.stringify(require("node:vm").runInNewContext(
    source.slice(source.indexOf(" const GROUPS ="), source.indexOf(" const PREVIEW_SOURCE_SETTINGS =")) + "\nGROUPS"
)));
const values = Object.fromEntries(groups.flatMap(g => g.keys)
    .filter(k => !k.startsWith("dashboard_hide_"))
    .map((k, i) => [k, i % 3 === 0 ? false : i % 3 === 1 ? 25 : "sample"]));
const choices = {
    screenshot_source: ["original", "encoded"],
    contact_sheet_source: ["original", "encoded"],
    nsfw_visual_mode: ["off", "balanced", "thorough"],
};
for (const [key, options] of Object.entries(choices)) values[key] = options[0];
const details = {
    balanced: {},
    fast: {quality_guard_enabled: true, low_bitrate_1080p_kbps: 7200},
    accurate: {one_setting_with_a_very_long_unbroken_identifier: "abcdefghijklmnopqrstuvwxyz"},
    archive: {some_config_for_railway: "balanced"},
};
const settings = {values, choices, profiles: Object.keys(details), profile_details: details};
const assets = {
    "/": ["index.html", "text/html"], "/app.js": ["app.js", "application/javascript"],
    "/app.css": ["app.css", "text/css"], "/icon.svg": ["icon.svg", "image/svg+xml"],
    "/manifest.webmanifest": ["manifest.webmanifest", "application/json"],
};
(async () => {
    const browser = await chromium.launch({
        executablePath: process.env.CHROMIUM_EXECUTABLE || undefined,
        headless: true,
    });
    try {
        for (const width of [320, 390, 768, 900, 1024, 1363, 1920]) {
            const page = await browser.newPage({viewport: {width, height: 900}});
            let posts = 0;
            await page.addInitScript(() => localStorage.setItem("enc_poll_ms", "0"));
            // Fulfil every request from in-memory fixtures or the local checked-out assets.
            await page.route("**/*", route => {
                const request = route.request(), pathname = new URL(request.url()).pathname;
                if (request.method() !== "GET") { posts++; return route.fulfill({status: 400, body: "{}"}); }
                const asset = assets[pathname];
                if (require("./dashboard_source.cjs").serveJsAsset(route, pathname, web)) return; if (asset) return route.fulfill({contentType: asset[1], body: fs.readFileSync(path.join(web, asset[0]))});
                if (pathname.startsWith("/api/")) return route.fulfill({contentType: "application/json",
                    body: JSON.stringify(pathname === "/api/settings" ? settings : {})});
                return route.fulfill({status: 404, body: ""});
            });
            await page.goto("http://enc-dashboard-fixture.test/");
            await page.locator("button:visible").filter({hasText: /^Settings$/}).click();
            await page.locator(".profile-card").first().waitFor();
            for (const theme of ["dark", "light"]) {
                if (theme === "light") await page.getByRole("button", {name: "Toggle color theme"}).click();
                const layout = await page.evaluate(() => {
                    const cards = [...document.querySelectorAll(".profile-card")];
                    const tags = [...document.querySelectorAll(".profile-tags")];
                    return {
                        overflow: Math.max(0, ...cards.concat(tags).map(e => e.scrollWidth-e.clientWidth)),
                        pageOverflow: Math.max(0, document.documentElement.scrollWidth-innerWidth),
                        buttonHeights: cards.map(c => Math.round(c.querySelector("button").getBoundingClientRect().height)),
                        buttonOffsets: cards.map(c => Math.round(c.getBoundingClientRect().bottom-c.querySelector("button").getBoundingClientRect().bottom)),
                    };
                });
                assert.equal(layout.overflow, 0, `${width}px ${theme}: profile text must fit`);
                assert.equal(layout.pageOverflow, 0, `${width}px ${theme}: no page overflow`);
                assert.ok(layout.buttonOffsets.every(n => n === layout.buttonOffsets[0]), "profile actions align at the card bottom");
                if (width < 900) assert.ok(layout.buttonHeights.every(n => n >= 44));
            }
            let count = 0;
            for (const group of groups) {
                await page.locator(".subtab").filter({hasText: group.label}).click();
                const fields = await page.evaluate(() => {
                    const controls = [...document.querySelectorAll(".setting-ctrl input,.setting-ctrl select")];
                    return {
                        count: controls.length,
                        unlabelled: controls.filter(c => !c.labels.length).length,
                        noHelp: controls.filter(c => !document.getElementById(c.getAttribute("aria-describedby"))).length,
                        small: controls.filter(c => c.type !== "checkbox" && c.getBoundingClientRect().height < 43.5).length,
                        focus: document.activeElement?.getAttribute("aria-pressed"),
                    };
                });
                count += fields.count;
                assert.equal(fields.unlabelled, 0);
                assert.equal(fields.noHelp, 0);
                assert.equal(fields.focus, "true");
                if (width < 900) assert.equal(fields.small, 0);
            }
            assert.equal(count, groups.flatMap(g => g.keys).length);
            assert.equal(posts, 0, "navigation and inspection must not save settings");
            await page.close();
            console.log(`Settings layout passed at ${width}px (${count} fields, both themes)`);
        }
    } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
