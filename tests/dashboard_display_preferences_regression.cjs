"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const web=path.resolve(__dirname,"../bot/web");
const ui=fs.readFileSync(path.join(web,"js/ui.js"),"utf8"),html=fs.readFileSync(path.join(web,"index.html"),"utf8"),css=fs.readFileSync(path.join(web,"app.css"),"utf8");
class Node {
 constructor(dataset={}){this.dataset=dataset;this.attrs={};this.events={};this.hidden=true;this.open=false;}
 addEventListener(k,fn){this.events[k]=fn;}
 setAttribute(k,v){this.attrs[k]=v;}
 click(){this.events.click?.();}
 focus(){document.activeElement=this;}
 showModal(){this.open=true;}
 close(){this.open=false;this.events.close?.();}
}
const nodes=Object.fromEntries(["theme-toggle","mb-theme-toggle","display-toggle","display-dialog","display-close","display-status","display-reset","confirm-modal","inspect-modal","more-sheet"].map(id=>[id,new Node()]));
const controls={
 "[data-display-theme]":["dark","light","dusk"].map(v=>new Node({displayTheme:v})),
 "[data-display-density]":["comfortable","compact"].map(v=>new Node({displayDensity:v})),
 "[data-display-width]":["standard","wide"].map(v=>new Node({displayWidth:v})),
};
const dialog=nodes["display-dialog"],trigger=nodes["display-toggle"];
dialog.querySelectorAll=s=>controls[s]||[];
const root={dataset:{theme:"light"}};
const prefs=new Map([["enc_density","compact"],["enc_workspace_width","wide"],["enc_theme","light"],["enc_poll_ms","3000"],["enc_dashboard_hide_filenames","1"]]);
const meta={setAttribute(){}};
const document={documentElement:root,activeElement:trigger,other:null,querySelector:s=>s==='meta[name="theme-color"]'?meta:s==="dialog[open]"?(dialog.open?dialog:document.other):null};
const env=vm.createContext({document,$:id=>nodes[id],localStorage:{getItem:k=>prefs.get(k),setItem:(k,v)=>prefs.set(k,v)}});
const store = fs.readFileSync(path.join(web,"js/store.js"),"utf8");
const telegramTheme = store.slice(store.indexOf("const TELEGRAM_THEME_PROPERTIES"), store.indexOf("function syncTelegramTheme"));
vm.runInContext(telegramTheme + ui.slice(ui.indexOf("// Theme"),ui.indexOf("function studio("))+"\nthis.init=initDisplayPreferences;",env);
env.init();
assert.equal(root.dataset.density,"compact");assert.equal(root.dataset.workspaceWidth,"wide");
trigger.click();assert.equal(dialog.open,true);assert.equal(trigger.attrs["aria-expanded"],"true");
assert.equal(document.activeElement,nodes["display-close"]);
const [dark,light,dusk]=controls["[data-display-theme]"],[comfortable,compact]=controls["[data-display-density]"],[standard,wide]=controls["[data-display-width]"];
assert.equal(light.attrs["aria-pressed"],"true");assert.equal(compact.attrs["aria-pressed"],"true");assert.equal(wide.attrs["aria-pressed"],"true");
dusk.click();comfortable.click();standard.click();
assert.equal(root.dataset.theme,"dusk");assert.equal(root.dataset.density,"comfortable");assert.equal(root.dataset.workspaceWidth,"standard");
assert.equal(prefs.get("enc_theme"),"dusk");assert.equal(prefs.get("enc_density"),"comfortable");assert.equal(prefs.get("enc_workspace_width"),"standard");
assert.equal(dusk.attrs["aria-pressed"],"true");assert.equal(light.attrs["aria-pressed"],"false");assert.equal(comfortable.attrs["aria-pressed"],"true");assert.equal(standard.attrs["aria-pressed"],"true");
compact.click();wide.click();nodes["display-reset"].click();
assert.equal(root.dataset.theme,"dark");assert.equal(root.dataset.density,"comfortable");assert.equal(root.dataset.workspaceWidth,"standard");
assert.equal(dark.attrs["aria-pressed"],"true");assert.equal(compact.attrs["aria-pressed"],"false");assert.equal(wide.attrs["aria-pressed"],"false");
assert.equal(prefs.get("enc_poll_ms"),"3000");assert.equal(prefs.get("enc_dashboard_hide_filenames"),"1");
nodes["display-close"].click();assert.equal(dialog.open,false);assert.equal(trigger.attrs["aria-expanded"],"false");assert.equal(document.activeElement,trigger);
// The appearance dialog must not open above a confirmation or other modal.
nodes["confirm-modal"].hidden=false;trigger.click();assert.equal(dialog.open,false);
nodes["confirm-modal"].hidden=true;document.other={};trigger.click();assert.equal(dialog.open,false);document.other=null;
// Invalid saved display values recover independently. They don't change the selected color theme.
prefs.set("enc_density","corrupt");prefs.set("enc_workspace_width","corrupt");env.init();
assert.equal(root.dataset.density,"comfortable");assert.equal(root.dataset.workspaceWidth,"standard");assert.equal(root.dataset.theme,"dark");
assert.match(html,/id="display-toggle"[^>]*aria-haspopup="dialog"[^>]*aria-controls="display-dialog"/);
assert.match(html,/id="display-dialog"[^>]*aria-labelledby="display-title"/);
assert.match(css,/@media\(min-width:900px\)\{\s*:root\[data-workspace-width="wide"\] \.content-area\{max-width:none\}/);
assert.match(css,/\.display-trigger,\.display-dialog \.btn\{min-height:44px\}/);
