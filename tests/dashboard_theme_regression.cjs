"use strict";
const assert = require("node:assert/strict"), fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const web = path.resolve(__dirname, "../bot/web");
const css = fs.readFileSync(path.join(web, "app.css"), "utf8");
const ui = fs.readFileSync(path.join(web, "js/ui.js"), "utf8");
const buttons = {"theme-toggle":{}, "mb-theme-toggle":{}};
const root = {dataset:{}};
const meta = {setAttribute(k,v){this[k]=v;}};
const saved = new Map();
const document = {documentElement:root, querySelector:()=>meta};
const env = vm.createContext({document, $:id=>buttons[id], localStorage:{setItem:(k,v)=>saved.set(k,v)}});
const store = fs.readFileSync(path.join(web,"js/store.js"),"utf8");
const telegramTheme = store.slice(store.indexOf("const TELEGRAM_THEME_PROPERTIES"), store.indexOf("function syncTelegramTheme"));
vm.runInContext(telegramTheme + ui.slice(ui.indexOf("// Theme"),ui.indexOf("function studio("))+"\nthis.set=setTheme;this.flip=flipTheme;",env);
env.set("invalid");
for (const [theme,next,chrome] of [["dark","Light","#10182c"],["light","Dusk","#ffffff"],["dusk","Dark","#201823"],["dark","Light","#10182c"]]) {
 assert.equal(root.dataset.theme,theme);
 assert.equal(saved.get("enc_theme"),theme);
 assert.equal(meta.content,chrome);
 assert.ok(Object.values(buttons).every(b=>b.textContent===next && b.title.includes("Current theme:")));
 env.flip();
}
env.set("dusk");
assert.equal(saved.get("enc_theme"),"dusk","the optional theme must survive a saved preference");
const lum = h => {
 let x=h.slice(1);if(x.length===3)x=[...x].map(c=>c+c).join("");
 const rgb=[0,2,4].map(i=>parseInt(x.slice(i,i+2),16)/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4);
 return rgb.reduce((s,v,i)=>s+v*[.2126,.7152,.0722][i],0);
};
const contrast=(a,b)=>(Math.max(lum(a),lum(b))+.05)/(Math.min(lum(a),lum(b))+.05);
for(const theme of ["dark","light","dusk"]){
 const selector=theme==="dark"?":root{":`:root[data-theme="${theme}"]{`;
 const i=css.indexOf(selector);assert.ok(i>=0,theme+" palette exists");
 const block=css.slice(i+selector.length).split("}")[0];
 const colors=Object.fromEntries([...block.matchAll(/(--[a-z0-9-]+):(#(?:[0-9a-f]{6}|[0-9a-f]{3}))(?:;|$)/gi)].map(m=>[m[1],m[2]]));
 for(const foreground of ["--ink","--muted","--accent","--success","--warn","--crit","--info"]){
  for(const background of ["--surface","--surface-2"]){
   assert.ok(contrast(colors[foreground],colors[background])>=4.5,`${theme} ${foreground} on ${background}`);
  }
 }
 assert.ok(contrast(colors["--accent"],colors["--accent-ink"])>=4.5);
 assert.notEqual(colors["--success"],colors["--accent"],"success must keep its semantic color");
}
