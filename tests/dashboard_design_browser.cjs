"use strict";
// Optional local design regression: npm install --no-save playwright
// npx playwright install chromium; node tests/dashboard_design_browser.cjs
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require("playwright");
const web=path.resolve(__dirname,"../bot/web");
const assets={"/":["index.html","text/html"],"/app.js":["app.js","application/javascript"],"/app.css":["app.css","text/css"]};
const overview={queue_length:265,uptime_seconds:3910,quarantine_count:2,error_ring_count:3,memory:{pct:46,used_bytes:463600000,limit_bytes:1000000000,free_bytes:536400000},disk:{pct:11,used_bytes:3000000000,limit_bytes:27000000000,free_bytes:24000000000},today:{jobs:9,output_bytes:1390000000,saved_bytes:3100000000,avg_savings_pct:69},active_preset:{name:"hevc720_railway",summary:"HEVC · CRF 28 · Opus"},active_job:{stage:"encode",id:"job",preview_id:"attempt",name:"Example · Episode 04.mp4",preset:"hevc720_railway",codec:"libx265",progress_pct:61.7,processed_seconds:123,duration_seconds:200,eta_seconds:50,elapsed_seconds:110,speed:"1.8x",fps:48,bitrate:"689 kbit/s",input_mb:384,est_output_mb:182},stages:{download:{transfer_kind:"prefetch",progress:16.4,progress_estimated:true,progress_token:"synthetic",display_name:"Example · Episode 05.mp4",current_bytes:126900000,total_bytes:775900000,speed:"0.59 MiB/s",eta:1049},encode:{progress:61.7,preview_id:"attempt",name:"Example · Episode 04.mp4",codec:"libx265",speed:"1.8x",eta:50}},daily:Array.from({length:14},(_,i)=>({date:`12-${10+i}`,saved_gb:(i%5+1)*0.7}))};
const catalog=[
 {name:"hevc720_railway",summary:"HEVC · CRF 28 · Opus",active:true,description:"Balanced preset for Railway",metrics:{jobs:73,speed:1.8,savings:71.4,ssim:.963,saved_gb:12.4}},
 {name:"very_long_valid_preset_name_12345",summary:"HEVC · 10-bit · quality · subtitle-copy",custom:true,description:"Long preset names must stay inside their cards on every screen."},
];
const responses={
 "/api/overview":overview,
 "/api/queue":{items:[{id:"1:1",name:"Example · Episode 04.mp4",stage:"encode",preset:"hevc720_railway",active:true},{id:"1:2",name:"Example · Episode 05.mp4",stage:"queued",preset:"hevc720_railway",active:false}],presets:["hevc720_railway"],revision:1},
 "/api/presets":{active:{name:"hevc720_railway",summary:"HEVC · CRF 28",command:'ffmpeg -i "{}" -c:v libx265 "{}"'},catalog},
 "/api/autorules":{items:[],total:0},
 "/api/rss":{items:[],presets:["hevc720_railway"],rss_chat_configured:true,running:false},
 "/api/history":{page:1,total:2,items:[{name:"Example · Episode 03.mkv",preset:"hevc720_railway",codec:"libx265",input_bytes:380000000,output_bytes:120000000,saved_pct:68.4,ssim:.971,category:"animation",encode_seconds:110},{name:"Example · Episode 02.mkv",preset:"hevc720_railway",codec:"libx265",input_bytes:500000000,output_bytes:180000000,saved_pct:64,ssim:.965}],summary:{total_jobs:2},facets:{presets:["hevc720_railway"],codecs:["libx265"],categories:["animation"]}},
 "/api/quarantine":{items:[],total:0},
 "/api/ops":{logs:[{level:"INFO",logger:"bot",message:"Synthetic encode started"},{level:"WARNING",logger:"bot",message:"Synthetic transfer retry"}],error_count:1,quarantine_count:0,uptime_seconds:1234},
 "/api/settings":{values:{quiet_mode:false,smart_frame_avoid_black:true,nsfw_visual_mode:"off",screenshot_source:"original",contact_sheet_source:"original"},choices:{nsfw_visual_mode:["off","balanced","thorough"],screenshot_source:["original","encoded"],contact_sheet_source:["original","encoded"]},profiles:["balanced","fast"],profile_details:{balanced:{},fast:{very_long_setting_name_for_validation:true}}},
};
const image='<svg xmlns="http://www.w3.org/2000/svg" width="540" height="720"><rect width="540" height="720" fill="#34506f"/></svg>';
const sections=[["overview","Overview",true],["live","Live Preview",true],["queue","Queue",true],["presets","Presets",false],["autorules","Autorules",false],["rss","RSS",false],["history","Analytics",true],["quarantine","Quarantine",false],["ops","Operations",false],["settings","Settings",true]];
const luminance=hex=>{
 let s=hex.trim().replace("#","");if(s.length===3)s=[...s].map(x=>x+x).join("");const vals=[0,2,4].map(i=>parseInt(s.slice(i,i+2),16)/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4);
 return .2126*vals[0]+.7152*vals[1]+.0722*vals[2];
};
const contrast=(a,b)=>{const x=luminance(a),y=luminance(b);return (Math.max(x,y)+.05)/(Math.min(x,y)+.05);};
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||undefined});
 try{
 for(const width of [320,390,768,1024,1363,1920]){
  const page=await browser.newPage({viewport:{width,height:900}});let posts=0;
  await page.addInitScript(()=>{localStorage.setItem("enc_poll_ms","0");localStorage.setItem("enc_live_interval_ms","0");});
  await page.route("**/*",route=>{
   const request=route.request(),p=new URL(request.url()).pathname;
   if(request.method()!=="GET"){posts++;return route.fulfill({status:400,body:"{}"});}
   const asset=assets[p];if(require("./dashboard_source.cjs").serveJsAsset(route,p,web))return;if(asset)return route.fulfill({contentType:asset[1],body:fs.readFileSync(path.join(web,asset[0]))});
   if(p==="/api/encode/preview")return route.fulfill({contentType:"image/svg+xml",body:image});
   return route.fulfill({contentType:"application/json",body:JSON.stringify(responses[p]||{})});
  });
  await page.goto("http://enc-dashboard-fixture.test/");
  const display=page.getByRole("button",{name:"Display",exact:true});
  await display.click();
  const appearance=page.getByRole("dialog",{name:"Workspace appearance"});
  await appearance.getByRole("button",{name:/Dusk/}).click();
  await appearance.getByRole("button",{name:/Compact/}).click();
  await appearance.getByRole("button",{name:/Wide/}).click();
  assert.equal(await page.locator("html").getAttribute("data-theme"),"dusk");
  assert.equal(await page.locator("html").getAttribute("data-density"),"compact");
  assert.equal(await page.locator("html").getAttribute("data-workspace-width"),"wide");
  if(width>=900)assert.equal(await page.locator(".content-area").evaluate(e=>getComputedStyle(e).maxWidth),"none");
  else assert.equal(await page.locator(".display-trigger").evaluate(e=>e.getBoundingClientRect().height)>=44,true);
  await appearance.getByRole("button",{name:"Reset appearance"}).click();
  assert.equal(await page.locator("html").getAttribute("data-density"),"comfortable");
  assert.equal(await page.locator("html").getAttribute("data-theme"),"dark");
  await appearance.getByRole("button",{name:"Close",exact:true}).click();
  assert.equal(await appearance.isVisible(),false);
  const quick=page.getByRole("button",{name:"Jump to",exact:true});
  await quick.click();
  const dialog=page.getByRole("dialog",{name:"Jump to a section"});
  await dialog.getByRole("searchbox").fill("logs error");
  assert.equal(await dialog.locator(".quick-nav-result").count(),1);
  await dialog.getByRole("searchbox").press("Enter");
  await page.waitForFunction(()=>document.querySelector("#view-title")?.textContent==="Operations");
  assert.equal(await dialog.isVisible(),false);
  await quick.click();
  await dialog.getByRole("searchbox").fill("overview");
  await dialog.getByRole("searchbox").press("Escape");
  assert.equal(await dialog.isVisible(),false);
  assert.equal(await quick.evaluate(el=>document.activeElement===el),true);
  const go=async(id,label,primary)=>{
   const desktop=width>=900;
   if(!desktop&&!primary)await page.getByRole("button",{name:"More",exact:true}).click();
   await page.locator((desktop?"#sidebar-nav":primary?"#bottom-nav":"#more-nav")+` [data-nav="${id}"]`).click();
   await page.waitForFunction(label=>document.querySelector("#view-title")?.textContent===label&&!/^Loading /.test(document.querySelector("#view-root")?.textContent||"")&&document.querySelector("#view-root")?.childElementCount>0,label);
  };
  for(const theme of ["dark","light","dusk"]){
   if(theme!=="dark")await page.getByRole("button",{name:"Toggle color theme"}).click();
   assert.equal(await page.locator("html").getAttribute("data-theme"),theme);
   const tokens=await page.evaluate(()=>{const s=getComputedStyle(document.documentElement);return Object.fromEntries(["--surface","--surface-2","--muted","--ink","--accent","--accent-ink","--warn","--crit","--info","--success"].map(k=>[k,s.getPropertyValue(k).trim()]));});
   for(const color of ["--muted","--ink","--accent","--warn","--crit","--info","--success"])assert.ok(contrast(tokens[color],tokens["--surface"])>=4.5,`${theme} ${color} contrast`);
   assert.ok(contrast(tokens["--accent"],tokens["--accent-ink"])>=4.5);
   assert.equal(await page.locator("#sidebar-nav .nav-group-title").count(),4);
   assert.equal(await page.locator("#sidebar-nav .nav-item").count(),10);
   assert.equal(await page.locator("#bottom-nav .bnav-btn").count(),6);
   const gear=page.locator((width>=900?"#sidebar-nav":"#bottom-nav")+' [data-nav="settings"] svg');
   assert.equal(await gear.isVisible(),true,"Settings has a visible navigation icon");
   const geometry=await gear.evaluate(svg=>{
    const path=svg.querySelector("path"), box=path.getBBox(), stroke=parseFloat(getComputedStyle(path).strokeWidth);
    return {x:box.x,y:box.y,w:box.width,h:box.height,stroke,view:svg.getAttribute("viewBox"),hidden:svg.getAttribute("aria-hidden")};
   });
   assert.equal(geometry.view,"0 0 24 24");
   assert.equal(geometry.hidden,"true");
   assert.ok(Math.abs(geometry.x+geometry.w/2-12)<.25&&Math.abs(geometry.y+geometry.h/2-12)<.25,
    `Settings gear centered: ${JSON.stringify(geometry)}`);
   assert.ok(geometry.w>=17&&geometry.h>=17&&Math.abs(geometry.w-geometry.h)<=1.5,"Gear fills the icon without distortion");
   assert.ok(geometry.x-geometry.stroke/2>=1&&geometry.y-geometry.stroke/2>=1&&
    geometry.x+geometry.w+geometry.stroke/2<=23&&geometry.y+geometry.h+geometry.stroke/2<=23,"Gear stroke fits inside SVG");
   for(const [id,label,primary] of sections){
    await go(id,label,primary);
    const dimensions=await page.evaluate(()=>{
     const header=document.querySelector(".view-head");
     return {page:Math.max(0,document.documentElement.scrollWidth-innerWidth),head:Math.max(0,header.scrollWidth-header.clientWidth),error:/^Could not load /i.test(document.querySelector("#view-root").innerText),
      presetOverflow:Math.max(0,...[...document.querySelectorAll(".preset-card")].map(e=>e.scrollWidth-e.clientWidth))};
    });
    assert.equal(dimensions.error,false,`${label} loads`);
    assert.equal(dimensions.page,0,`${width}px ${theme}: ${label} page overflow`);
    assert.equal(dimensions.head,0,`${width}px ${theme}: ${label} header overflow`);
    assert.equal(dimensions.presetOverflow,0,`${width}px ${theme}: preset cards fit`);
   }
  }
  assert.equal(posts,0);
  await page.close();console.log(`Workspace design: 10 views, ${width}px, three themes and AA text contrast`);
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
