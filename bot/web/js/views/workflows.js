import { mutate, req } from "../api.js";
import { refresh } from "../router.js";
import { DASHBOARD_PRIVACY, S } from "../store.js";
import { $, btn, confirmDialog, el, fmtNum, makeTable, studio, toast } from "../ui.js";

import { openPresetComposer } from "./studio.js";

let latestPresetsData;
const PRESET_EDITORS = new WeakMap();
const PRESET_CATALOGS = new WeakMap();
function renderPresets(d) {
 latestPresetsData = d;
 const root = $("view-root"), activeEl = document.activeElement, activeRole = activeEl?.dataset?.role;
 const focused = ["pre-name", "pre-description", "pre-command"].includes(activeRole);
 const selection = focused && typeof activeEl.selectionStart === "number"
  ? [activeEl.selectionStart, activeEl.selectionEnd ?? activeEl.selectionStart, activeEl.selectionDirection || "none"] : null;
 const active = d.active || {}, cat = d.catalog || [];
 const toggle = btn(S.preForm ? "Hide Editor" : S.preEdit ? "Resume Editor" : "New Preset", () => {
  if (S.preBusy) return;
  S.preForm = !S.preForm; renderPresets(latestPresetsData || d);
 }, "btn sm primary");
 toggle.disabled = Boolean(S.preBusy);
 const composer = btn("Preset Composer", () => openPresetComposer(active.command || ""), "btn sm ghost");
 composer.disabled = Boolean(S.preBusy);
 $("view-actions").replaceChildren(toggle, composer);
 const nodes = [];
 const ac = el("section", "card"), aTop = el("div", "card-label");
 aTop.append(el("span", "", "Active FFmpeg Configuration"), el("span", "pill ok", active.name || "Custom"));
 ac.append(aTop, el("div", "kpi-meta mono", active.summary || "(empty)"), el("pre", "cmd-block", active.command || "(none)"));
 nodes.push(ac);
 let ed = S.preEdit;
 if (S.preForm && !ed) ed = S.preEdit = { name: "", description: "", command: "", originalName: null, dirty: false };
 const cachedEditor = PRESET_EDITORS.get(root);
 if (S.preForm && cachedEditor?.draft === ed) {
  // Keep the native multiline editor and mobile text composition alive
  // while unrelated cards refresh or a save is pending.
  // Only the editor controls are re-enabled after a failed save.
  for (const control of cachedEditor.node.querySelectorAll("button, input, textarea, select")) {
   control.disabled = Boolean(S.preBusy);
  }
  nodes.push(cachedEditor.node);
 } else if (S.preForm) {
  const fc = el("section", "card spacer-top");
  fc.append(el("div", "card-label", ed.originalName ? `Edit Preset · ${ed.originalName}` : "Create Preset"));
  const gr = el("div", "form-grid");
  const nIn = el("input"); nIn.type = "text"; nIn.placeholder = "hevc720_custom"; nIn.value = ed.name || "";
  const dIn = el("input"); dIn.type = "text"; dIn.placeholder = "Short description"; dIn.value = ed.description || "";
  nIn.id = "preset-editor-name"; dIn.id = "preset-editor-description";
  const nLabel = el("label", "", "Preset Name ([a-z0-9_-])"); nLabel.htmlFor = nIn.id;
  const dLabel = el("label", "", "Description"); dLabel.htmlFor = dIn.id;
  const f1 = el("div", "field"); f1.append(nLabel, nIn);
  const f2 = el("div", "field"); f2.append(dLabel, dIn);
  gr.append(f1, f2);
  const cIn = el("textarea"); cIn.placeholder = 'ffmpeg -i "{}" -c:v libx265 -preset fast -crf 28 "{}" -y'; cIn.value = ed.command || "";
  for (const [input, key] of [[nIn, "name"], [dIn, "description"], [cIn, "command"]]) {
   input.dataset.role = "pre-" + key;
   input.addEventListener("input", () => { ed[key] = input.value; ed.dirty = true; });
  }
  cIn.id = "preset-editor-command";
  const cLabel = el("label", "", "FFmpeg Command Template (dry-run validated)"); cLabel.htmlFor = cIn.id;
  const f3 = el("div", "field"); f3.append(cLabel, cIn);
  const fa = el("div", "toolbar");
  fa.append(
   btn("Validate & Save", async () => {
    if (S.preBusy) return;
    const payload = { name: nIn.value.trim(), description: dIn.value.trim(), command: cIn.value.trim() };
    S.preBusy = true;
    try {
     renderPresets(latestPresetsData || d);
     const res = await req("/api/presets/save", payload);
     S.preForm = false; S.preEdit = null;
     if (res.durability === "pending") toast("Saved locally. MongoDB acknowledgement pending.", "warn");
     else toast(res.validation ? `Saved · ${res.validation}` : "Preset saved", "ok");
     if (S.view === "presets") await refresh();
    } finally {
     S.preBusy = false;
     if (S.view === "presets") renderPresets(latestPresetsData || d);
    }
   }, "btn primary"),
   btn("Cancel", () => {
    if (S.preBusy) return;
    S.preForm = false; S.preEdit = null; renderPresets(latestPresetsData || d);
   }, "btn ghost")
  );
  fc.append(gr, f3, fa);
  PRESET_EDITORS.set(root, { draft: ed, node: fc });
  nodes.push(fc);
 } else if (!ed) {
  PRESET_EDITORS.delete(root);
 }
 const hd = el("div", "section-head"); hd.append(el("h2", "", `Presets (${cat.length})`));
 nodes.push(hd);
 if (!cat.length) {
  PRESET_CATALOGS.delete(root);
  nodes.push(el("div", "empty-state", "No presets configured."));
 } else {
  // Preset cards include native action controls. Unrelated polling must not
  // rebuild them or discard focus and the button's pending state. Include
  // the full editor source as well as visible metadata in the cache key.
  const signature = JSON.stringify([Boolean(S.preBusy), cat.map(p => ({
   name:p.name, description:p.description, command:p.command, summary:p.summary,
   active:p.active, custom:p.custom, metrics:p.metrics,
  }))]);
  const cached = PRESET_CATALOGS.get(root);
  if (cached?.signature === signature && cached.node.parentNode === root) nodes.push(cached.node);
  else {
   const grid = el("section", "card-grid");
   for (const p of cat) {
    const card = el("article", "card preset-card" + (p.active ? " is-active" : ""));
    const top = el("div", "preset-top"), tb = el("div"), bg = el("div", "cell-actions");
    tb.append(el("strong", "", p.name), el("div", "kpi-meta mono", p.summary));
    if (p.active) bg.append(el("span", "pill ok", "Active"));
    bg.append(el("span", "pill", p.custom ? "Custom" : "Built-in"));
    top.append(tb, bg); card.append(top);
    if (p.description) card.append(el("div", "kpi-meta", p.description));
    const m = p.metrics, ms = el("div", "preset-metrics num");
    for (const [l, v] of [["Jobs", m ? String(m.jobs) : "0"], ["Speed", m ? fmtNum(m.speed, "×", 2) : "—"], ["Savings", m ? fmtNum(m.savings, "%", 1) : "—"], ["SSIM / GB", m ? `${fmtNum(m.ssim, "", 3)} · ${fmtNum(m.saved_gb, "G", 2)}` : "—"]]) {
     const c = el("div"); c.append(el("span", "", l), el("strong", "", v)); ms.append(c);
    }
    card.append(ms);
    const ft = el("div", "preset-foot");
    const bAct = btn(p.active ? "Active" : "Activate", () => mutate("/api/presets/activate", { name: p.name }, `Activated ${p.name}`), p.active ? "btn sm" : "btn sm primary");
    bAct.disabled = p.active;
    ft.append(
     bAct,
     btn("Edit", async () => {
      if (S.preBusy) return;
      if (S.preEdit?.originalName === p.name) {
       S.preForm = true; renderPresets(latestPresetsData || d); window.scrollTo({ top: 0, behavior: "smooth" }); return;
      }
      if (S.preEdit?.dirty && !(await confirmDialog({ title: "Discard unsaved preset edits?", body: "Open another preset instead?", confirmText: "Discard edits", danger: true }))) return;
      if (S.preBusy || S.view !== "presets") return;
      S.preEdit = { name: p.name, description: p.description || "", command: p.command, originalName: p.name, dirty: false };
      S.preForm = true; renderPresets(latestPresetsData || d); window.scrollTo({ top: 0, behavior: "smooth" });
     }, "btn sm ghost"),
     btn("Delete", async () => {
      if (await confirmDialog({ title: `Delete preset "${p.name}"?`, body: "Removes this preset from storage.", confirmText: "Delete", danger: true })) {
       const result = await mutate("/api/presets/delete", { name: p.name, confirm: true });
       if (result.durability === "pending") toast("Deleted locally. MongoDB acknowledgement pending.", "warn");
       else toast( `Deleted ${p.name}`, "ok");
      }
     }, "btn sm danger")
    );
    card.append(ft);
    grid.append(card);
   }
   PRESET_CATALOGS.set(root, {signature, node:grid});
   nodes.push(grid);
  }
 }
 const keep = new Set(nodes);
 for (const child of Array.from(root.children)) if (!keep.has(child)) child.remove();
 nodes.forEach((node, index) => {
  const current = root.children[index];
  if (current === node) return;
  if (current) root.insertBefore(node, current);
  else root.append(node);
 });
 if (S.preBusy) {
  for (const control of root.querySelectorAll("button, input, textarea, select")) control.disabled = true;
 } else if (focused) {
  const input = root.querySelector(`[data-role="${activeRole}"]`);
  if (input && input !== activeEl) {
   input.focus({ preventScroll: true });
   if (selection && input.setSelectionRange) input.setSelectionRange(...selection);
  }
 }
}
const AUTORULE_EDITORS = new WeakMap();
const AUTORULE_TABLES = new WeakMap();
const AUTORULE_HEADERS = new WeakMap();
function syncAutoruleEditor(editor) {
 const state = editor && AUTORULE_EDITORS.get(editor);
 if (!state) return;
 state.input.disabled = state.add.disabled = Boolean(S.autoruleBusy);
 state.add.textContent = S.autoruleBusy ? "Adding…" : "Add Rule";
 for (const chip of state.chips) chip.disabled = Boolean(S.autoruleBusy);
}
function renderAutorules(d) {
 const root = $("view-root");
 const oldTable = root.querySelector(":scope > .table-wrap");
 const tableScrollLeft = oldTable?.scrollLeft || 0;
 const viewActions = $("view-actions");
 let header = AUTORULE_HEADERS.get(viewActions);
 if (!header || header.button.parentNode !== viewActions || header.pill.parentNode !== viewActions) {
  const button = btn("Workflow Simulator", async () => {
   const dlg = studio("DAG Workflow Simulator");
   dlg.append(await openWorkflowSimulator(dlg));
  }, "btn sm ghost");
  const pill = el("span", "pill num", `${d.total || 0} rules`);
  header = {button, pill};
  AUTORULE_HEADERS.set(viewActions, header);
  viewActions.replaceChildren(button, pill);
 } else {
  const label = `${d.total || 0} rules`;
  if (header.pill.textContent !== label) header.pill.textContent = label;
 }
 let editor = root.querySelector(":scope > .autorule-editor");
 if (!editor) {
  editor = el("div", "autorule-editor");
  const ac = el("section", "card");
  ac.append(el("div", "card-label", "Add Routing Rule"));
  const bar = el("div", "toolbar spacer-top"), sp = el("input", "grow mono");
  sp.type = "text"; sp.placeholder = "category=anime -> preset=hevc720_railway";
  sp.setAttribute("aria-label", "Autorule specification");
  sp.value = S.autoruleDraft || "";
  sp.addEventListener("input", () => { S.autoruleDraft = sp.value; });
  const mountedEditor = () => S.view === "autorules" ? root.querySelector(":scope > .autorule-editor") : null;
  const addB = btn("Add Rule", async () => {
   if (S.autoruleBusy) return;
   const spec = sp.value.trim();
   if (!spec) { toast("Enter a rule spec first.", "err"); return; }
   S.autoruleDraft = sp.value;
   S.autoruleBusy = true;
   syncAutoruleEditor(mountedEditor());
   try {
    await req("/api/autorules/add", { spec });
    S.autoruleDraft = "";
    const mounted = AUTORULE_EDITORS.get(mountedEditor());
    if (mounted) mounted.input.value = "";
    toast("Autorule added", "ok");
    if (S.view === "autorules") await refresh();
   } finally {
    S.autoruleBusy = false;
    syncAutoruleEditor(mountedEditor());
   }
  }, "btn primary");
  sp.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.isComposing && !S.autoruleBusy) addB.click(); });
  bar.append(sp, addB); ac.append(bar);
  const ref = el("details", "syntax-ref");
  ref.open = Boolean(S.autoruleSyntaxOpen);
  ref.addEventListener("toggle", () => { S.autoruleSyntaxOpen = ref.open; });
  ref.append(el("summary", "", "Autorule Syntax Reference & Examples"));
  const sb = el("div", "syntax-body");
  sb.append(
   el("div", "", "Format: <matchers> -> <actions>. Post-probe matchers run after ffprobe."),
   el("div", "mono", "Matchers: *, category:anime, chat:<id>, re:<regex>, size>2G, height>=1080, dur>45m, vcodec:hevc, hdr:true, fps>50, kbps>4500, alang:jpn, slang:ara"),
   el("div", "mono", "Actions: preset=<name>, target=500M|tg2g, pri=high|normal|low, autocrop=on|off, tonemap=auto|hable|mobius|off, norm=on|off, spoiler=on|off, video_cover_mode=smart_frame|source|grid_4x4|custom, telegram_caption_above_media=on|off, caption_template='{title} | {res}', skip=compact|copy")
  );
  const chips = el("div", "chip-row"), chipButtons = [];
  for (const ex of ["category=anime -> preset=hevc720_railway", "height>=1080 size>2G -> preset=hevc720_10bit pri=low", "hdr:true -> tonemap=hable preset=hevc720_10bit", "re:1080p -> preset=fast720 autocrop=on"]) {
   const c = el("button", "chip", ex); c.type = "button";
   c.addEventListener("click", () => { if (S.autoruleBusy) return; S.autoruleDraft = sp.value = ex; sp.focus(); });
   chipButtons.push(c); chips.append(c);
  }
  sb.append(chips); ref.append(sb);
  editor.append(ac, ref);
  AUTORULE_EDITORS.set(editor, {input: sp, add: addB, chips: chipButtons});
 }
 syncAutoruleEditor(editor);
 const items = d.items || [];
 // Delete closures must retain the exact revision displayed when clicked.
 // Only reuse the mounted table if both the revision and visible rows match.
 const signature = JSON.stringify([d.revision, items.map(r => [r.index, r.summary, !!r.needs_probe])]);
 const cached = AUTORULE_TABLES.get(root);
 if (cached?.signature === signature && cached.node.parentNode === root && editor.parentNode === root) return;
 const list = items.length ? makeTable(["#", "Rule Specification", "Stage", "Actions"], items.map((r) => {
  const tr = el("tr"), st = el("td"), act = el("td");
  st.append(el("span", "pill " + (r.needs_probe ? "info" : "ok"), r.needs_probe ? "Post-probe" : "Pre-probe"));
  act.append(btn("Delete", async () => {
   if (await confirmDialog({ title: `Delete autorule #${r.index}?`, body: r.summary, confirmText: "Delete", danger: true })) {
    await mutate("/api/autorules/delete", { index: r.index, revision: d.revision, confirm: true }, "Autorule deleted");
   }
  }, "btn xs danger"));
  tr.append(el("td", "num", `#${r.index}`), el("td", "cell-name mono", r.summary), st, act);
  return tr;
 })) : el("div", "empty-state", "No autorules defined yet.");
 if (editor.parentNode === root) {
  // Keep the text field, caret, mobile keyboard, and expanded reference alive
  // across background polls; replace only the displayed ordered rules.
  for (const child of Array.from(root.children)) if (child !== editor) child.remove();
  root.append(list);
 } else root.replaceChildren(editor, list);
 if (items.length) list.scrollLeft = tableScrollLeft;
 AUTORULE_TABLES.set(root, {signature, node:list});
}

async function openWorkflowSimulator(dialog = null) {
 const card = el("div", "card");
 card.append(el("div", "card-label", "DAG Workflow Dry-Run Simulator"));
 const srcSel = el("select");
 for (const v of ["queue", "history"]) srcSel.append(Object.assign(el("option", "", v), { value: v }));
 const out = el("p", "kpi-meta", "Preview exact workflow matches before activating.");
 out.setAttribute("role", "status");
 const results = el("div", "wf-results");
 let active = null, closed = false;
 dialog?.addEventListener("close", () => {
  closed = true;
  active?.abort();
 }, {once: true});
 const runBtn = btn("Run Dry-Run", async () => {
  if (active || closed) return;
  const source = srcSel.value;
  const controller = new AbortController();
  active = controller;
  runBtn.disabled = srcSel.disabled = true;
  out.textContent = "Checking workflow matches…";
  results.replaceChildren();
  try {
   const res = await req("/api/workflows/dry_run", { source }, controller.signal);
   if (closed || controller.signal.aborted) return;
   const matches = Array.isArray(res.matches) ? res.matches.slice(0, 20) : [];
   out.textContent = `Matched ${res.matched_count || 0} of ${res.total_items || 0} ${source} item(s).`;
   if ((res.matched_count || 0) > matches.length) out.textContent += ` Showing first ${matches.length}.`;
   results.replaceChildren(...matches.map((m) => {
    const name = DASHBOARD_PRIVACY.dashboard_hide_filenames ? "File name hidden" : (m.name || "Media");
    const workflows = Array.isArray(m.matched_workflows) ? m.matched_workflows.join(", ") : "";
    return el("div", "wf-match", `${name} → ${workflows}`);
   }));
  } catch (error) {
   if (!closed && !controller.signal.aborted) out.textContent = error.message || "Dry-run failed. Try again.";
  } finally {
   if (active === controller) active = null;
   if (!closed) runBtn.disabled = srcSel.disabled = false;
  }
 }, "btn sm primary");
 card.append(srcSel, runBtn, out, results);
 return card;
}

export { latestPresetsData, PRESET_EDITORS, renderPresets, AUTORULE_EDITORS, syncAutoruleEditor, renderAutorules, openWorkflowSimulator };
