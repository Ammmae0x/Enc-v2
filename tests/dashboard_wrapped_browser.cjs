"use strict";
// Optional real browser regression: no production traffic, only synthetic report images.
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
const image='<svg xmlns="http://www.w3.org/2000/svg" width="960" height="540"><rect width="960" height="540" fill="#123456"/></svg>';
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
  for(const theme of ["dark","light"])for(const width of [390,1363]){
   const page=await browser.newPage({viewport:{width,height:820}});
   let enabled=false,monthlyFail=true,requests=[],posts=0;
   await page.addInitScript(theme=>{
    localStorage.setItem("enc_poll_ms","0");
    localStorage.setItem("enc_theme",theme);
    localStorage.setItem("enc_dashboard_hide_filenames","1");
   },theme);
   await page.route("**/*",route=>{
    const request=route.request(),url=new URL(request.url()),p=url.pathname;
    if(request.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
    if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;
    if(assets[p])return route.fulfill({contentType:assets[p][1],body:fs.readFileSync(path.join(web,assets[p][0]))});
    if(p==="/api/wrapped.png"){
     const period=url.searchParams.get("period");
     requests.push([period,url.searchParams.get("hide_filename")]);
     if(period==="monthly"&&monthlyFail){monthlyFail=false;return route.fulfill({status:503,body:"unavailable"});}
     return route.fulfill({contentType:"image/svg+xml",body:image});
    }
    const value=p==="/api/history"?{page:1,total:0,items:[],summary:{},wrapped_report_enabled:enabled}:{};
    return route.fulfill({contentType:"application/json",body:JSON.stringify(value)});
   });
   await page.goto("http://enc-dashboard-fixture.test/");
   await page.locator((width<900?"#bottom-nav":"#sidebar-nav")+" [data-nav='history']").click();
   const refresh=page.getByRole("button",{name:"Refresh History",exact:true});
   await refresh.waitFor();
   assert.equal(await page.getByRole("button",{name:"Wrapped",exact:true}).count(),0);
   assert.equal(requests.length,0);
   enabled=true;await refresh.click();
   const open=page.getByRole("button",{name:"Wrapped",exact:true});
   await open.waitFor();assert.equal(requests.length,0);
   await open.click();
   const dialog=page.getByRole("dialog");
   const report=dialog.locator("img.wrapped-card-img");
   await report.waitFor({state:"visible"});
   assert.deepEqual(requests,[["weekly","1"]]);
   await dialog.getByRole("button",{name:"Monthly",exact:true}).click();
   await dialog.getByText("Could not load Wrapped report.",{exact:true}).waitFor();
   await dialog.getByRole("button",{name:"Retry",exact:true}).click();
   await report.waitFor({state:"visible"});
   assert.deepEqual(requests,[["weekly","1"],["monthly","1"],["monthly","1"]]);
   assert.equal(await dialog.getByRole("button",{name:"Monthly",exact:true}).getAttribute("aria-pressed"),"true");
   assert.ok(await dialog.evaluate(e=>e.scrollWidth<=e.clientWidth+1));
   await dialog.getByRole("button",{name:"Close",exact:true}).click();
   enabled=false;await refresh.click();
   await open.waitFor({state:"detached"});
   assert.equal(posts,0);assert.equal(requests.length,3);
   await page.close();
   console.log(`Wrapped opt-in, redacted reports and retry at ${width}px • ${theme}`);
  }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
