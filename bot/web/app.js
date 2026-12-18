"use strict";
const $ = id => document.getElementById(id);
const el = (tag, text) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  return node;
};
const button = (label, run, css = "") => {
  const node = el("button", label);
  node.className = css;
  node.onclick = async () => {
    node.disabled = true;
    try { await run(); } catch (e) { $("alert").textContent = e.message; }
    finally { node.disabled = false; }
  };
  return node;
};
const fmt = (v, suffix="", digits=2) => v == null ? "—" : Number(v).toFixed(digits) + suffix;
const gb = v => fmt(v / 1e9, " GB");
const title = text => text.replaceAll("_"," ").replace(/^./, c=>c.toUpperCase());
let view = "overview", seq = 0, page = 1, search = "", delay = 5000, timer;
async function request(path, body) {
  const options = body ? {method:"POST", headers:{"Content-Type":"application/json","X-Enc-Dashboard":"1"}, body:JSON.stringify(body)} : {};
  const res = await fetch(path,options);
  if (res.status === 401) { location.replace("/login"); throw Error("Session expired"); }
  if (!res.ok) throw Error(res.status === 409 ? "This job changed. Refresh and try again." : "Request failed (" + res.status + "). Check the values and try again.");
  return res.json();
}
async function change(path, body={}) {
  await request("/api/"+path,body);
  await refresh();
}
$("logout").onclick = async () => { await request("/logout",{}); location.replace("/login"); };
for (const action of ["pause","drain","resume"]) {
  $("controls").append(button(title(action),()=>change("queue/"+action)));
}
function card(label, value, percent, note) {
  const a = el("article");
  a.append(el("span",label), el("strong",value));
  if (percent != null) {
    const meter = el("progress");
    meter.setAttribute("aria-label", label);
    meter.max = 100; meter.value = percent; a.append(meter);
  }
  if (note) a.append(el("p",note));
  return a;
}
function overview(d) {
  const resource = (name,r)=>card(name,fmt(100*r.used_bytes/r.limit_bytes,"%",1),100*r.used_bytes/r.limit_bytes,gb(r.used_bytes)+" / "+gb(r.limit_bytes));
  $("hud").replaceChildren(resource("Memory",d.memory),resource("Disk",d.disk),
    card("Queue",String(d.queue_length),null,d.draining?"Draining":d.paused?"Paused":"Running"),
    card("Saved today",gb(d.daily_saved_bytes)));
  $("stages").replaceChildren(...["download","encode","upload"].map((key,i)=>{
    const s=d.stages[key];
    const label="0"+(i+1)+"  ·  "+title(key);
    return s ? card(label,fmt(s.progress,"%",1),s.progress,[s.filename,s.speed,s.eta!=null?"ETA "+s.eta+"s":""].filter(Boolean).join(" · ")) : card(label,"Idle");
  }));
}
function table(headers, rows) {
  const panel=el("div"), t=el("table"), head=el("tr");
  panel.className="panel";
  headers.forEach(h=>head.append(el("th",h))); t.append(head);
  for (const row of rows) {
    const tr=el("tr");
    for (const v of row) {
      const td=el("td");
      if (Array.isArray(v)) td.append(...v); else td.textContent=v??"—";
      tr.append(td);
    }
    t.append(tr);
  }
  panel.append(t);
  $("content").replaceChildren(rows.length?panel:el("p","No entries to display."));
}
function render(d) {
  $("tools").replaceChildren();
  if (view==="overview") return overview(d);
  if (view==="queue" || view==="quarantine") {
    const q=view==="queue";
    table(q?["Job","Preset","Actions"]:["Job","Reason","Actions"], d.items.map(item=>{
      const act=(name,destructive=false)=>button(title(name),async()=>{
        if (destructive && !confirm(title(name)+" "+item.name+"?")) return;
        await change(view+"/"+name,{id:item.id,revision:d.revision,confirm:destructive});
      },destructive?"danger":"");
      return [item.name,q?item.preset:item.reason+" ×"+item.count,item.active?"Active":q?[act("promote"),act("remove",true)]:[act("replay"),act("clear",true)]];
    }));
  } else if (view==="history") {
    const input=el("input"); input.placeholder="Search name, codec or preset"; input.value=search;
    const find=()=>{search=input.value;page=1;return refresh();};
    input.onkeydown=e=>{if(e.key==="Enter")find();};
    $("tools").append(input,button("Search",find),el("b",d.total+" results"));
    if(page>1)$("tools").append(button("Previous",()=>{page--;return refresh();}));
    if(page*50<d.total)$("tools").append(button("Next",()=>{page++;return refresh();}));
    table(["Job","Preset","Codec","Saved","SSIM","Completed"],d.items.map(r=>[r.name,r.preset,r.codec,fmt(r.saved_pct,"%"),fmt(r.ssim,"",3),new Date(r.timestamp*1000).toLocaleString()]));
  } else if (view==="presets") {
    $("tools").append(el("p",d.presets.join(" · ")));
    table(["Preset","Jobs","Speed","Saved","SSIM","Net GB"],d.items.map(r=>[r.preset,r.jobs,fmt(r.speed,"×"),fmt(r.savings,"%"),fmt(r.ssim,"",3),fmt(r.saved_gb)]));
  } else {
    const changes={},panel=el("div"); panel.className="panel";
    const select=options=>{const s=el("select");for(const v of options)s.add(new Option(title(v),v));return s;};
    const profile=select(d.profiles);
    $("tools").append(profile,button("Apply profile",()=>confirm("Apply "+profile.value+" and reset profile settings?")&&change("settings/profile",{profile:profile.value})),
      button("Save changes",()=>Object.keys(changes).length&&change("settings",changes),"primary"));
    for (const [key,value] of Object.entries(d.values)) {
      const label=el("label",title(key)), field=d.choices[key]?select(d.choices[key]):el("input");
      if(typeof value==="boolean"){field.type="checkbox";field.checked=value;}
      else {if(typeof value==="number"){field.type="number";field.step="any";}field.value=value;}
      field.onchange=()=>{changes[key]=field.type==="checkbox"?field.checked:field.value;};
      label.append(field); panel.append(label);
    }
    $("content").replaceChildren(panel);
  }
}
async function refresh() {
  clearTimeout(timer);
  const id=++seq;
  try {
    const data=await request("/api/"+view+(view==="history"?"?page="+page+"&q="+encodeURIComponent(search):""));
    if (seq!==id) return;
    render(data); delay=5000; $("alert").textContent="";
    $("live").textContent="Updated "+new Date().toLocaleTimeString();
  } catch(e) {
    if(seq!==id)return;
    $("alert").textContent=e.message; $("live").textContent="Offline"; delay=Math.min(delay*2,60000);
  }
  if(["overview","queue"].includes(view)&&!document.hidden)timer=setTimeout(refresh,delay);
}
for(const key of ["overview","queue","quarantine","history","presets","settings"]){
  const tab=button(title(key),()=>{
    view=key; $("overview").hidden=view!=="overview"; $("detail").hidden=view==="overview";
    $("title").textContent=title(key); $("tools").replaceChildren(); $("content").textContent="Loading…";
    for(const other of document.querySelectorAll("nav button"))other.setAttribute("aria-current",String(other===tab));
    return refresh();
  });
  document.querySelector("nav").append(tab);
}
document.addEventListener("visibilitychange",()=>{clearTimeout(timer);if(!document.hidden&&["overview","queue"].includes(view))refresh();});
document.querySelector("nav button").click();
