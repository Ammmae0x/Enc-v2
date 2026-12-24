import { mutate, req } from "../api.js";
import { refresh } from "../router.js";
import { S } from "../store.js";
import { $, btn, confirmDialog, el, field, makeTable, toast } from "../ui.js";
import { queuePresetOptions } from "./queue.js";

let latestRssSnapshot;
const RSS_FORMS = new WeakMap();
const RSS_HEADERS = new WeakMap();
const RSS_TABLES = new WeakMap();
function syncRssForm(form, presets) {
 const controls = form && RSS_FORMS.get(form);
 if (!controls) return;
 const { fields, submit, cancel } = controls;
 const preset = fields.preset;
 const choice = queuePresetOptions(presets, preset.value, "Default preset (/l)");
 const optionsKey = JSON.stringify(choice.options);
 if (optionsKey !== controls.optionsKey) {
  preset.replaceChildren(...choice.options.map(([value, label]) => new Option(label, value)));
  preset.value = choice.value;
  S.rssDraft.preset = choice.value;
  controls.optionsKey = optionsKey;
 }
 for (const field of Object.values(fields)) field.disabled = Boolean(S.rssAddBusy);
 submit.disabled = cancel.disabled = Boolean(S.rssAddBusy);
 submit.textContent = S.rssAddBusy ? "Adding…" : "Add RSS Feed";
}
function renderRss(d) {
 latestRssSnapshot = d;
 const root = $("view-root");
 const oldTable = root.querySelector(":scope > .table-wrap");
 const tableScrollLeft = oldTable?.scrollLeft || 0;
 let form = S.rssAddOpen ? root.querySelector(":scope > .rss-add-form") : null;
 S.rssDraft ||= {};
 const items = d.items || [], presets = d.presets || [];
 S.rssRunning = Boolean(d.running);
 const actionRoot = $("view-actions");
 let header = RSS_HEADERS.get(root);
 if (!header) {
  header = { data: d, checking: false };
  header.add = btn("Add Feed", () => {
   if (S.rssAddBusy) return;
   S.rssAddOpen = !S.rssAddOpen;
   renderRss(latestRssSnapshot);
  }, "btn sm primary", () => Boolean(S.rssAddBusy));
  const checkDisabled = () => Boolean(header.checking || header.data.running || !header.data.rss_chat_configured);
  header.sync = () => {
   header.add.textContent = S.rssAddOpen ? "Hide Form" : "Add Feed";
   header.add.disabled = Boolean(S.rssAddBusy) || header.add.dataset?.queueBusy === "true";
   header.check.textContent = header.checking || header.data.running ? "Checking…" : "Check Feeds Now";
   header.check.disabled = checkDisabled() || header.check.dataset?.queueBusy === "true";
  };
  header.check = btn("Check Feeds Now", async () => {
   if (checkDisabled()) return;
   header.checking = true;
   header.sync();
   try {
    const res = await req("/api/rss/check", {});
    toast(res.message || (res.started ? "RSS poll started in background" : "RSS check skipped"), res.started ? "ok" : "info");
    await refresh();
   } finally {
    header.checking = false;
    header.sync();
   }
  }, "btn sm", checkDisabled);
  header.refresh = btn("Refresh", refresh, "btn sm ghost");
  RSS_HEADERS.set(root, header);
 }
 header.data = d;
 header.sync();
 if ([header.add, header.check, header.refresh].some(node => node.parentNode !== actionRoot)) {
  actionRoot.replaceChildren(header.add, header.check, header.refresh);
 }
 const nodes = [];
 if (!d.rss_chat_configured || d.running) {
  const strip = el("div", "health-strip");
  if (!d.rss_chat_configured) strip.append(el("span", "pill warn", "RSS_CHAT not configured — automatic/manual polls require RSS_CHAT"));
  if (d.running) strip.append(el("span", "pill info", "RSS poll currently running…"));
  nodes.push(strip);
 }
 const formPosition = nodes.length;
 if (S.rssAddOpen && !form) {
  const fc = el("section", "card spacer-bot rss-add-form");
  fc.append(el("div", "card-label", "Subscribe New RSS Feed"));
  const g1 = el("div", "form-grid");
  const tIn = el("input"); tIn.type = "text"; tIn.placeholder = "e.g. SubPlease_1080p";
  const uIn = el("input"); uIn.type = "url"; uIn.placeholder = "https://feeds.example.com/rss.xml";
  const fT = el("div", "field"); fT.append(el("label", "", "Feed Title (unique key)"), tIn);
  const fU = el("div", "field"); fU.append(el("label", "", "RSS Feed URL (http/https)"), uIn);
  g1.append(fT, fU);
  const g2 = el("div", "form-grid");
  const pSel = el("select"); pSel.setAttribute("aria-label", "RSS feed preset");
  const initialChoice = queuePresetOptions(presets, S.rssDraft.preset, "Default preset (/l)");
  for (const [value, label] of initialChoice.options) pSel.add(new Option(label, value));
  pSel.value = initialChoice.value;
  const iIn = el("input"); iIn.type = "text"; iIn.placeholder = "Optional: 1080p|HEVC or x265";
  const eIn = el("input"); eIn.type = "text"; eIn.placeholder = "Optional: CAM|TS";
  const fP = el("div", "field"); fP.append(el("label", "", "Preset (optional)"), pSel);
  const fI = el("div", "field"); fI.append(el("label", "", "Include Filter (a or b|c)"), iIn);
  const fE = el("div", "field"); fE.append(el("label", "", "Exclude Filter (a or b|c)"), eIn);
  g2.append(fP, fI, fE);
  const fields = { title: tIn, url: uIn, preset: pSel, inf: iIn, exf: eIn };
  for (const [key, field] of Object.entries(fields)) {
   if (key !== "preset") field.value = S.rssDraft[key] || "";
   field.addEventListener(key === "preset" ? "change" : "input", () => { S.rssDraft[key] = field.value; });
  }
  const fa = el("div", "toolbar");
  const syncMountedForm = () => {
   if (S.view === "rss" && S.rssAddOpen) {
    syncRssForm(root.querySelector(":scope > .rss-add-form"), latestRssSnapshot?.presets || []);
    RSS_HEADERS.get(root)?.sync();
   }
  };
  const submit = btn("Add RSS Feed", async () => {
   if (S.rssAddBusy) return;
   const title = tIn.value.trim(), url = uIn.value.trim();
   if (!title || !url) { toast("Title and RSS URL are required.", "err"); return; }
   const choice = queuePresetOptions(latestRssSnapshot?.presets || [], pSel.value);
   if (choice.unavailable) { toast("Choose an available preset or the default.", "err"); return; }
   for (const [key, field] of Object.entries(fields)) S.rssDraft[key] = field.value;
   const payload = { title, url };
   if (choice.value) payload.preset = choice.value;
   if (iIn.value.trim()) payload.inf = iIn.value.trim();
   if (eIn.value.trim()) payload.exf = eIn.value.trim();
   S.rssAddBusy = true;
   syncMountedForm();
   try {
    await req("/api/rss/add", payload);
    S.rssDraft = {};
    S.rssAddOpen = false;
    toast(`Subscribed "${title}"`, "ok");
    if (S.view === "rss") await refresh();
   } finally {
    S.rssAddBusy = false;
    RSS_HEADERS.get(root)?.sync();
    syncMountedForm();
   }
  }, "btn primary");
  const cancel = btn("Cancel", () => {
   if (S.rssAddBusy) return;
   S.rssDraft = {};
   S.rssAddOpen = false;
   renderRss(latestRssSnapshot);
  }, "btn ghost");
  fa.append(submit, cancel);
  fc.append(g1, g2, fa);
  RSS_FORMS.set(fc, { fields, submit, cancel, optionsKey: JSON.stringify(initialChoice.options) });
  form = fc;
 }
 if (form) syncRssForm(form, presets);
 const tableKey = JSON.stringify(items);
 const retainedTable = oldTable && RSS_TABLES.get(oldTable) === tableKey;
 if (!items.length) {
  nodes.push(el("div", "empty-state", 'No RSS feeds configured yet. Click "Add Feed" to subscribe.'));
 } else if (retainedTable) {
  nodes.push(oldTable);
 } else {
  const newTable = makeTable(["Feed", "Status", "Routing & Filters", "Last Entry", "Actions"], items.map((it) => {
   const tr = el("tr"), fd = el("td", "cell-name"), st = el("td"), rt = el("td"), le = el("td", "cell-name"), act = el("td"), bx = el("div", "cell-actions");
   fd.append(el("div", "", it.title), el("div", "kpi-meta mono", it.link));
   st.append(el("span", "pill " + (it.paused ? "warn" : "ok"), it.paused ? "Paused" : "Active"));
   rt.append(el("div", "mono", it.command || "/l"));
   const fl = el("div", "cell-sub");
   if (it.preset) fl.append(el("span", "pill info", it.preset));
   if (it.inf) fl.append(el("span", "pill ok", `+ ${it.inf}`));
   if (it.exf) fl.append(el("span", "pill warn", `- ${it.exf}`));
   if (fl.childElementCount) rt.append(fl);
   le.append(el("div", "", it.last_title || "—"));
   if (it.last_feed) le.append(el("div", "kpi-meta mono", it.last_feed));
   bx.append(
    btn(it.paused ? "Resume" : "Pause", async () => { const res = await mutate("/api/rss/toggle", { title: it.title, paused: !it.paused }); toast(res.paused ? `Paused ${it.title}` : `Resumed ${it.title}`, "ok"); }, it.paused ? "btn xs primary" : "btn xs"),
    btn("Delete", async () => {
     if (await confirmDialog({ title: `Delete RSS feed "${it.title}"?`, body: it.link, confirmText: "Delete", danger: true })) {
      await mutate("/api/rss/delete", { title: it.title, confirm: true }, `Deleted ${it.title}`);
     }
    }, "btn xs danger")
   );
   act.append(bx);
   tr.append(fd, st, rt, le, act);
   return tr;
  }));
  RSS_TABLES.set(newTable, tableKey);
  nodes.push(newTable);
 }
 if (form) nodes.splice(formPosition, 0, form);
 // Keep unchanged feed controls and the edit form mounted. A poll must not
 // dismiss focus or create a second actionable button while one is pending.
 const wanted = new Set(nodes);
 for (const child of Array.from(root.children)) if (!wanted.has(child)) child.remove();
 nodes.forEach((node, index) => {
  if (root.children[index] === node) return;
  const next = root.children[index];
  if (next) root.insertBefore(node, next);
  else root.append(node);
 });
 const table = root.querySelector(":scope > .table-wrap");
 if (table) table.scrollLeft = tableScrollLeft;
}

export { latestRssSnapshot, RSS_FORMS, syncRssForm, renderRss };
