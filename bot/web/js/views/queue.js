import { mutate, req } from "../api.js";
import { refresh, schedulePoll } from "../router.js";
import { DASHBOARD_PRIVACY, S } from "../store.js";
import { $, btn, choices, confirmDialog, el, field, fmtBytes, fmtDur, makeTable, openInspectModal, studio, toast } from "../ui.js";
import { previewExportedMediaList } from "./history.js";

function queuePresetOptions(presets, selected, defaultLabel = "Default") {
 const requested = String(selected || "");
 const available = presets.map(p => String(p));
 const match = requested && available.find(p => p.toLowerCase() === requested.toLowerCase());
 const options = [["", defaultLabel], ...available.map(p => [p, p])];
 const unavailable = Boolean(requested && !match);
 if (unavailable) options.push([requested, `Unavailable preset · ${requested}`]);
 return { options, value: match || requested, unavailable };
}
async function configureJob(it, d) {
 const dialog = studio("Configure · " + it.name), grid = el("div", "studio-grid");
 const presetState = queuePresetOptions(d.presets || [], it.preset);
 const preset = choices(presetState.options, presetState.value);
 const spoiler = choices([["","Default"],["true","On"],["false","Off"]], it.spoiler);
 const autoSubInitial = ["off", "soft", "hard"].includes(it.auto_sub_mode) ? it.auto_sub_mode : "";
 const autoSub = choices([["","Inherit default"],["off","Off"],["soft","Soft (selectable English subtitles)"],["hard","Hard (burned-in English subtitles)"]], autoSubInitial);
 const asProfileInitial = ["low_ram","ultra_low_ram"].includes(it.auto_sub_profile) ? it.auto_sub_profile : "";
 const asProfile = choices([["","Standard (configured model)"],["low_ram","Low RAM (Tiny.en)"],["ultra_low_ram","Ultra Low RAM (native Tiny.en)"]], asProfileInitial);
 const rename = el("input"), target = el("input"), ladder = el("input");
 if (DASHBOARD_PRIVACY.dashboard_hide_filenames) rename.type = "password";
 rename.value = it.rename || ""; target.value = it.target_size || it.target_size_label || "";
 ladder.value = (it.ladder || []).map(n => n + "p").join(",");
 target.placeholder = "150MB"; ladder.placeholder = "720p,480p";
 grid.append(field("Preset",preset),field("Rename",rename),field("Target size",target),field("Ladder",ladder),field("Spoiler",spoiler),field("Auto-Sub",autoSub),field("Auto-Sub profile",asProfile));
 const tracks = el("section","card","Inspecting tracks…"), maps = {};
 dialog.append(grid,tracks,btn("Save changes", async () => {
  const body = {id:it.id, rename:rename.value, ladder:ladder.value, spoiler:spoiler.value === "" ? null : spoiler.value === "true", ...maps};
  // Keep an unavailable or legacy override intact unless the user explicitly changes it.
  if (preset.value !== presetState.value) body.preset = preset.value;
  if (target.value !== (it.target_size || it.target_size_label || "")) body.target_size = target.value;
  if (autoSub.value !== autoSubInitial) body.auto_sub_mode = autoSub.value || null;
  if (asProfile.value !== asProfileInitial) body.auto_sub_profile = asProfile.value || null;
  // A queue can advance while this dialog is open. Retry against its current
  // revision only if the same pending job still has the settings we inspected.
  const latest = await req("/api/queue");
  if (!dialog.open) return;
  const current = (latest.items || []).find(item => item.id === it.id);
  if (!current || current.active) throw new Error("This job is no longer pending.");
  const fields = ["name", "preset", "rename", "target_size", "target_size_label", "ladder", "spoiler", "audio_map", "sub_map", "subtitle_mode", "auto_sub_mode", "auto_sub_profile"];
  if (fields.some(key => JSON.stringify(current[key] ?? null) !== JSON.stringify(it[key] ?? null))) {
   throw new Error("Job settings changed while this dialog was open. Reopen Configure to review them.");
  }
  body.revision = latest.revision;
  await mutate("/api/queue/configure",body,"Job updated");
  dialog.close();
 }, "btn primary"));
 const inspectCtrl = new AbortController();
 const closeInspection = () => inspectCtrl.abort();
 dialog.addEventListener("close", closeInspection, { once: true });
 let timedOut = false, onAbort;
 const stopped = new Promise((_, reject) => {
  onAbort = () => reject(Object.assign(new Error("Inspection interrupted"), { name: "AbortError" }));
  inspectCtrl.signal.addEventListener("abort", onAbort, { once: true });
 });
 const deadline = setTimeout(() => { timedOut = true; inspectCtrl.abort(); }, 30000);
 try {
  const {inspection} = await Promise.race([req("/api/queue/inspect?id=" + encodeURIComponent(it.id), undefined, inspectCtrl.signal), stopped]);
  if (!dialog.open || inspectCtrl.signal.aborted) return;
  tracks.replaceChildren();
  for (const [key,label,streams] of [["audio_map","Audio",inspection.audio],["sub_map","Subtitles",inspection.subtitles]]) {
   if (!streams?.length) continue;
   const boxes = [];
   tracks.append(el("div","card-label",label));
   for (const track of streams) {
    const box = el("input"); box.type = "checkbox"; box.value = track.index;
    box.checked = it[key]?.includes(track.index) ?? true;
    boxes.push(box);
    box.onchange = () => { maps[key] = boxes.filter(b => b.checked).map(b => Number(b.value)); };
    tracks.append(field("#" + track.index + " · " + track.language + " · " + track.codec, box));
   }
   tracks.append(btn("Reset " + label, () => { maps[key] = null; boxes.forEach(b => { b.checked = true; }); }, "btn xs"));
  }
  if (!tracks.childElementCount) tracks.textContent = "Track selection becomes available once the source is downloaded.";
 } catch (_) {
  if (dialog.open) tracks.textContent = timedOut ? "Track inspection timed out. Reopen Configure to retry." : "Track information unavailable.";
 } finally {
  clearTimeout(deadline);
  dialog.removeEventListener("close", closeInspection);
  inspectCtrl.signal.removeEventListener("abort", onAbort);
 }
}
let selectedJob = "", selectedMode = "softsub";
const QUEUE_UPLOAD_STATE = new WeakMap();
function updateUploadJobs(state, d) {
 state.revision = d.revision;
 const items = d.items || [];
 const previous = state.pendingOptions;
 if (previous) {
  // Compare the two displayed fields directly on ordinary polls. The
  // revision still advances, and names/order/active state still invalidate
  // the options, without a temporary pair array and serialized JSON key.
  let offset = 0, unchanged = true;
  for (const item of items) {
   if (item.active) continue;
   if (offset >= previous.length || previous[offset] !== item.id || previous[offset + 1] !== item.name) {
    unchanged = false; break;
   }
   offset += 2;
  }
  if (unchanged && offset === previous.length) return;
 }
 const jobs = state.jobs;
 const old = jobs.value || selectedJob;
 const pending = [];
 const wanted = new Set();
 for (const item of items) {
  if (item.active) continue;
  pending.push(item.id, item.name);
  wanted.add(String(item.id));
 }
 // A completed/started job or one new arrival used to recreate every
 // native option. Reconcile by ID so routine queue progress preserves the
 // surviving choices. Remove obsolete options before moving survivors.
 const keyed = previous && jobs.children.length === previous.length / 2 + 1 &&
  wanted.size === pending.length / 2 && !wanted.has("");
 let existing = null;
 if (keyed) {
  existing = new Map();
  for (let index = 1; index < jobs.children.length; index++) {
   const option = jobs.children[index];
   if (!option.value || existing.has(option.value)) { existing = null; break; }
   existing.set(option.value, option);
  }
 }
 if (existing) {
  for (const [id, option] of existing) {
   if (!wanted.has(id)) {
    option.remove();
    existing.delete(id);
   }
  }
  // A large reorder could otherwise perform a native move per row. For
  // reordered survivors keep their nodes but batch the DOM replacement.
  const oldOrder = existing.keys();
  let ordered = true;
  for (let offset = 0; offset < pending.length; offset += 2) {
   const id = String(pending[offset]);
   if (existing.has(id) && oldOrder.next().value !== id) { ordered = false; break; }
  }
  const reordered = ordered ? null : [jobs.children[0]];
  for (let offset = 0; offset < pending.length; offset += 2) {
   const id = String(pending[offset]), name = pending[offset + 1];
   const option = existing.get(id) || new Option(name, id);
   if (option.textContent !== String(name)) option.textContent = name;
   if (reordered) {
    reordered.push(option);
   } else {
    const current = jobs.children[offset / 2 + 1];
    if (option !== current) jobs.insertBefore(option, current || null);
   }
  }
  if (reordered) jobs.replaceChildren(...reordered);
 } else {
  // Initial render (or malformed duplicate IDs) retains the original
  // ordering and placeholder behavior.
  const options = [new Option("Select subtitle job", "")];
  for (let offset = 0; offset < pending.length; offset += 2) {
   options.push(new Option(pending[offset + 1], pending[offset]));
  }
  jobs.replaceChildren(...options);
 }
 selectedJob = wanted.has(old) ? old : "";
 jobs.value = selectedJob;
 state.pendingOptions = pending;
}
function uploadZone(d, previous) {
 const existing = previous && QUEUE_UPLOAD_STATE.get(previous);
 if (existing) {
  updateUploadJobs(existing, d);
  return previous;
 }
 const zone = el("section", "drop-zone spacer-bot queue-upload-zone");
 const jobs = el("select");
 jobs.setAttribute("aria-label", "Pending job for subtitles");
 const state = { jobs, revision: d.revision, pendingOptions: null };
 QUEUE_UPLOAD_STATE.set(zone, state);
 updateUploadJobs(state, d);
 const mode = choices([["softsub", "Soft subtitles"], ["hardsub", "Burn in"]], selectedMode);
 mode.setAttribute("aria-label", "Subtitle mode");
 jobs.onchange = () => { selectedJob = jobs.value; };
 mode.onchange = () => { selectedMode = mode.value; };
 const picker = el("input"); picker.type = "file"; picker.accept = ".srt,.ass,.ssa,.vtt,.torrent";
 picker.setAttribute("aria-label", "Upload a subtitle or torrent file");
 let uploading = false;
 async function upload(file) {
  if (!file || uploading) return;
  if (file.size > 5242880) return toast("Maximum file size is 5 MiB.", "err");
  if (!jobs.value && !/\.torrent$/i.test(file.name)) return toast("Select a pending job first.", "err");
  const body = new FormData();
  body.append("job_id", jobs.value); body.append("mode", mode.value);
  body.append("revision", state.revision); body.append("file", file);
  uploading = true; picker.disabled = true;
  try { await mutate("/api/queue/upload_aux", body, "Upload saved"); }
  catch (e) { toast(e.message, "err"); }
  finally { uploading = false; picker.disabled = false; }
 }
 picker.onchange = () => {
  const file = picker.files[0];
  picker.value = "";
  return upload(file);
 };
 zone.ondragover = e => { e.preventDefault(); zone.classList.add("dragging"); };
 zone.ondragleave = () => zone.classList.remove("dragging");
 zone.ondrop = e => { e.preventDefault(); zone.classList.remove("dragging"); upload(e.dataTransfer.files[0]); };
 zone.append(el("strong", "", "Drop subtitles or a torrent · 5 MiB max"), jobs, mode, picker);
 return zone;
}
function queueViewport(scroller) {
 if (!scroller) return null;
 const viewportTop = Math.max(0, document.querySelector(".mobile-bar")?.getBoundingClientRect().bottom || 0);
 const rect = scroller.getBoundingClientRect();
 const rows = scroller.querySelector("tbody")?.rows || [];
 let anchor = null;
 if (rect.top <= viewportTop && rect.bottom > viewportTop) {
  // Rows are ordered vertically; locate the first one below the sticky header.
  let lo = 0, hi = rows.length;
  while (lo < hi) {
   const mid = (lo + hi) >> 1;
   if (rows[mid].getBoundingClientRect().bottom <= viewportTop) lo = mid + 1;
   else hi = mid;
  }
  if (rows[lo]?.dataset.queueJob) {
   anchor = {
    id: rows[lo].dataset.queueJob, top: rows[lo].getBoundingClientRect().top,
    // Keep the old order so a completed/deleted anchor can be replaced by
    // the closest surviving neighbor, even when many rows above it vanish.
    index: lo, ids: Array.from(rows, row => row.dataset.queueJob),
   };
  }
 }
 return { left: scroller.scrollLeft, layout: scroller.dataset.queueLayout, top: window.scrollY, anchor };
}
function restoreQueueViewport(host, viewport) {
 if (!viewport) return;
 const scroller = host.querySelector(".queue-table");
 if (!scroller) return;
 const toolbar = QUEUE_TOOLBARS.get(host);
 const layout = scroller.dataset.queueLayout;
 if (layout === "cards") {
  if (toolbar && viewport.layout === "table") toolbar.tableScrollLeft = viewport.left;
  // Card layout has no horizontal range. Keep the last table position
  // separately so the browser's native clamp cannot discard it.
  scroller.scrollLeft = 0;
 } else if (viewport.layout === "cards" && toolbar?.tableScrollLeft != null) {
  scroller.scrollLeft = toolbar.tableScrollLeft;
  toolbar.tableScrollLeft = null;
 } else {
  scroller.scrollLeft = viewport.left;
 }
 let top = viewport.top;
 if (viewport.anchor) {
  const { id, index, ids } = viewport.anchor;
  const rows = Array.from(scroller.querySelector("tbody")?.rows || []);
  let row = rows.find(r => r.dataset.queueJob === id);
  if (!row) {
   const byId = new Map(rows.filter(r => r.dataset.queueJob).map(r => [r.dataset.queueJob, r]));
   // Prefer the next job the reader would have encountered. If the end of
   // the queue was removed, fall back to the nearest preceding survivor.
   for (let i = index + 1; !row && i < ids.length; i++) row = byId.get(ids[i]);
   for (let i = index - 1; !row && i >= 0; i--) row = byId.get(ids[i]);
  }
  if (row) top = window.scrollY + row.getBoundingClientRect().top - viewport.anchor.top;
 }
 if (Math.abs(window.scrollY - top) > 0.5) window.scrollTo({ left: window.scrollX, top, behavior: "instant" });
}
const QUEUE_TABLE_DATA = new WeakMap();
const QUEUE_TOOLBARS = new WeakMap();
const QUEUE_HEADER_ACTIONS = new WeakMap();
const QUEUE_ADD_FORMS = new WeakMap();
const QUEUE_MAINT_BARS = new WeakMap();
const QUEUE_STAGE_LABELS = {
 reserved: "Reserved", download: "Downloading", encode: "Encoding", delivery: "Delivering",
 delivery_pending: "Awaiting delivery", queued: "Queued", active: "Active"
};
const queueStage = it => Object.hasOwn(QUEUE_STAGE_LABELS, it.stage) ? it.stage : it.active ? "active" : "queued";
let latestQueueData, pauseGeneration = 0;
function applyQueueLayout(scroller) {
 if (!scroller) return;
 const cards = S.qLayout === "cards" ||
  (S.qLayout === "auto" && window.matchMedia?.("(max-width: 680px)").matches);
 scroller.dataset.queueLayout = cards ? "cards" : "table";
}
function renderQueue(d) {
 if (Boolean(latestQueueData?.paused) !== Boolean(d.paused)) pauseGeneration++;
 latestQueueData = d;
 const root = $("view-root");
 const previousHost = root.querySelector(":scope > .queue-table-host");
 const viewport = queueViewport(previousHost?.querySelector(".queue-table"));
 const host = previousHost || el("div", "queue-table-host");
 const items = d.items || [], presets = d.presets || [];
 // Match the API's minimum movable destination after the last protected slot,
 // including non-adjacent protected jobs. Count idle jobs in the same pass.
 let idleN = 0, movableStart = 0;
 for (let idx = 0; idx < items.length; idx++) {
  if (items[idx].active) movableStart = idx + 1;
  else idleN++;
 }
 let header = QUEUE_HEADER_ACTIONS.get(host);
 if (!header) {
  header = { data: d, idleN };
  header.add = btn("Add Job", () => {
   if (S.qAddBusy) return;
   S.qAddOpen = !S.qAddOpen; renderQueue(header.data); schedulePoll();
  }, "btn sm primary", () => Boolean(S.qAddBusy));
  header.sort = btn("Sort Episodes", () => mutate("/api/queue/sort", { mode: "natural", revision: header.data.revision }, "Episodes sorted"), "btn sm", () => false);
  header.pauseAfter = btn("Pause After Current", async () => {
   const next = !Boolean(header.data.pause_after_current);
   // mutate refreshes the authoritative queue snapshot before it returns.
   // An armed request may already have completed the pause by then; never
   // replace the newer rendered state with the older action response.
   await mutate("/api/queue/pause_after_current", { enabled: next }, next ? "Pause armed after current job" : "Pause after current disarmed");
  }, "btn sm", () => false);
  header.pauseBadge = el("span", "pill warn", "Pause Armed");
  header.clear = btn("Clear Idle", async () => {
   // Freeze the confirmed queue revision/count at click time. A refresh
   // during confirmation must not expand the action to newly added jobs.
   const snapshot = header.data, count = header.idleN;
   if (!count || !(await confirmDialog({ title: "Clear idle queue?", body: `Remove ${count} idle job(s) from the entire queue, regardless of filters? Protected jobs remain untouched.`, confirmText: "Clear idle", danger: true }))) return;
   const res = await mutate("/api/queue/clear_idle", { revision: snapshot.revision, confirm: true });
   toast(`Removed ${res.removed ?? 0} idle job(s)`, "ok");
  }, "btn sm danger", () => !header.idleN);
  QUEUE_HEADER_ACTIONS.set(host, header);
 }
 header.data = d;
 header.idleN = idleN;
 const { add: addToggle, sort: sortBtn, pauseAfter: pauseAfterBtn, pauseBadge, clear: clearBtn } = header;
 const pauseArmed = Boolean(d.pause_after_current);
 addToggle.textContent = S.qAddOpen ? "Hide Add Job" : "Add Job";
 pauseAfterBtn.textContent = pauseArmed ? "Cancel Pause After" : "Pause After Current";
 pauseAfterBtn.className = pauseArmed ? "btn sm warn" : "btn sm";
 pauseAfterBtn.setAttribute("aria-pressed", String(pauseArmed));
 pauseBadge.hidden = !pauseArmed;
 clearBtn.textContent = `Clear Idle (${idleN})`;
 // Native taps and focus survive polling; do not enable a pending action.
 addToggle.disabled = Boolean(S.qAddBusy) || addToggle.dataset.queueBusy === "true";
 sortBtn.disabled = sortBtn.dataset.queueBusy === "true";
 pauseAfterBtn.disabled = pauseAfterBtn.dataset.queueBusy === "true";
 clearBtn.disabled = !idleN || clearBtn.dataset.queueBusy === "true";
 const actionRoot = $("view-actions");
 if ([addToggle, sortBtn, pauseAfterBtn, pauseBadge, clearBtn].some(node => node.parentNode !== actionRoot)) {
  actionRoot.replaceChildren(addToggle, sortBtn, pauseAfterBtn, pauseBadge, clearBtn);
 }
 const activeEl = document.activeElement;
 const activeRole = activeEl?.dataset?.role;
 const wasFocused = ["q-url", "q-bulk-urls", "q-rename", "q-ladder", "q-target", "q-preset", "q-limit"].includes(activeRole);
 const selection = wasFocused && typeof activeEl.selectionStart === "number"
  ? [activeEl.selectionStart, activeEl.selectionEnd ?? activeEl.selectionStart, activeEl.selectionDirection || "none"]
  : null;
 const nodes = [];
 const addForm = QUEUE_ADD_FORMS.get(host);
 const addFormKey = JSON.stringify([presets, Boolean(S.qAddBusy), Boolean(S.qDraft?.bulkMode), S.qDraft?.bulkSummary || null]);
 if (S.qAddOpen && addForm?.draft === S.qDraft && addForm.key === addFormKey) {
  // Tab-return/queue refreshes must not dismiss mobile selectors or input
  // composition. Only rebuild when the draft, preset catalog, or busy state changes.
  nodes.push(addForm.node);
 } else if (S.qAddOpen) {
  if (!S.qDraft) S.qDraft = { url: "", preset: "", rename: "", bulkMode: false, bulkText: "", bulkForce: false, bulkExpandCollections: false, bulkSummary: null };
  const fc = el("section", "card spacer-bot");
  fc.append(el("div", "card-label", "Enqueue Any Media, Playlist, Profile, or Filehost URL"));
  const modeBar = el("div", "toolbar");
  const singleTab = el("button", S.qDraft.bulkMode ? "btn sm ghost" : "btn sm primary", "Single URL");
  singleTab.type = "button";
  singleTab.setAttribute("aria-pressed", String(!S.qDraft.bulkMode));
  singleTab.addEventListener("click", () => {
   if (S.qAddBusy || !S.qDraft.bulkMode) return;
   S.qDraft.bulkMode = false;
   renderQueue(latestQueueData || d);
  });
  const bulkTab = el("button", S.qDraft.bulkMode ? "btn sm primary" : "btn sm ghost", "Bulk Paste");
  bulkTab.type = "button";
  bulkTab.setAttribute("aria-pressed", String(Boolean(S.qDraft.bulkMode)));
  bulkTab.addEventListener("click", () => {
   if (S.qAddBusy || S.qDraft.bulkMode) return;
   S.qDraft.bulkMode = true;
   renderQueue(latestQueueData || d);
  });
  modeBar.append(singleTab, bulkTab);
  fc.append(modeBar);
  const pSel = el("select"); pSel.dataset.role = "q-preset"; pSel.setAttribute("aria-label", "Preset override");
  const presetState = queuePresetOptions(presets, S.qDraft.preset, "Default active preset");
  for (const [value, label] of presetState.options) pSel.add(new Option(label, value));
  pSel.value = presetState.value;
  pSel.addEventListener("change", () => { S.qDraft.preset = pSel.value; });
  const limitIn = el("input");
  limitIn.dataset.role = "q-limit";
  limitIn.type = "text"; limitIn.inputMode = "numeric"; limitIn.placeholder = "50 (or all, up to 2000)";
  limitIn.value = S.qDraft.limit || "";
  limitIn.addEventListener("input", () => { S.qDraft.limit = limitIn.value; });
  const parseLimit = () => {
   const lim = limitIn.value.trim();
   if (!lim) return undefined;
   if (lim.toLowerCase() === "all") return "all";
   const num = Number(lim);
   return Number.isInteger(num) && num >= 1 ? num : undefined;
  };
  const resetDraft = () => ({ url: "", preset: "", rename: "", bulkMode: false, bulkText: "", bulkForce: false, bulkExpandCollections: false, bulkSummary: null });
  const f2 = el("div", "field"); f2.append(el("label", "", "Preset (optional)"), pSel);
  const cancelBtn = btn("Cancel", () => {
   if (S.qAddBusy) return;
   S.qDraft.probe?.controller?.abort();
   S.qAddOpen = false; S.qDraft = resetDraft(); renderQueue(latestQueueData || d); schedulePoll();
  }, "btn ghost");
  if (S.qDraft.bulkMode) {
   const bulkArea = el("textarea");
   bulkArea.dataset.role = "q-bulk-urls";
   bulkArea.rows = 6;
   bulkArea.placeholder = "One HTTP/HTTPS URL per line (max 100).\nBlank lines and # comments are ignored.";
   bulkArea.value = S.qDraft.bulkText || "";
   bulkArea.setAttribute("aria-label", "Bulk URLs (one per line)");
   bulkArea.addEventListener("input", () => { S.qDraft.bulkText = bulkArea.value; });
   const fBulk = el("div", "field");
   fBulk.append(el("label", "", "URLs (one per line, max 100)"), bulkArea);
   const forceWrap = el("label", "check");
   const forceChk = el("input");
   forceChk.type = "checkbox";
   forceChk.checked = Boolean(S.qDraft.bulkForce);
   forceChk.addEventListener("change", () => { S.qDraft.bulkForce = Boolean(forceChk.checked); });
   forceWrap.append(forceChk, document.createTextNode(" Force duplicates (bypass queue & history dedup)"));
   const expandWrap = el("label", "check");
   const expandChk = el("input");
   expandChk.type = "checkbox";
   expandChk.checked = Boolean(S.qDraft.bulkExpandCollections);
   expandChk.addEventListener("change", () => { S.qDraft.bulkExpandCollections = Boolean(expandChk.checked); });
   expandWrap.append(expandChk, document.createTextNode(" Expand collections (albums & playlists)"));
   const grBulk = el("div", "form-grid");
   grBulk.append(f2);
   fc.append(el("p", "kpi-meta", "Recognized single media URLs are queued individually. Collections stay in the draft for review unless Expand collections is checked; unverified URLs always stay for review."));
   const faBulk = el("div", "toolbar");
   const bulkSubmitBtn = btn(S.qAddBusy ? "Queuing…" : "Enqueue Bulk", async () => {
    if (S.qAddBusy) return;
    const raw = bulkArea.value;
    if (!raw.trim()) { toast("Paste one or more HTTP/HTTPS URLs first.", "err"); return; }
    const payload = { urls: raw, force: Boolean(forceChk.checked), expand_collections: Boolean(expandChk.checked) };
    if (pSel.value) {
     const selection = queuePresetOptions((latestQueueData || d).presets || [], pSel.value);
     if (selection.unavailable) { toast("Selected preset is unavailable. Choose another preset or Default.", "err"); return; }
     payload.preset = selection.value;
    }
    S.qAddBusy = true;
    try {
     renderQueue(latestQueueData || d);
     const res = await req("/api/queue/enqueue_bulk", payload);
     const enq = Number(res.enqueued ?? 0);
     const dup = Number(res.duplicates_skipped ?? 0);
     const inv = Number(res.invalid_count ?? 0);
     const colExp = Number(res.collections_expanded ?? 0);
     const review = Array.isArray(res.review) ? res.review : [];
     const errors = Array.isArray(res.errors) ? res.errors : [];
     const pending = Number(res.review_count ?? review.length);
     const colSuffix = colExp > 0 ? ` (${colExp} collection${colExp === 1 ? "" : "s"})` : "";
     const partial = review.filter(item => item.partial === true).length;
     const partialSuffix = partial ? " · " + partial + " partially expanded" : "";
     const summaryText = `Queued ${enq}${colSuffix} · ${dup} duplicates skipped · ${inv} invalid · ${pending} need review${partialSuffix}`;
     S.qDraft.bulkSummary = { text: summaryText, errors, review, invalid_count: inv };
     if (inv === 0 && pending === 0) S.qDraft.bulkText = "";
     else {
      // Preserve original, untruncated unresolved lines only, even with Force.
      // Older server responses without indices retain the whole draft.
      const lines = raw.split(/[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]+/).map(line => line.trim()).filter(line => line && !line.startsWith("#"));
      const unresolved = [...errors, ...review];
      if (Number(res.total_submitted) === lines.length && unresolved.length === inv + pending && unresolved.every(item => Number.isInteger(item.index) && item.index >= 0 && item.index < lines.length)) {
       const indices = new Set(unresolved.map(item => item.index));
       S.qDraft.bulkText = lines.filter((_, index) => indices.has(index)).join("\n");
      }
     }
     toast(summaryText, inv + pending > 0 ? "info" : "ok");
     await refresh();
    } finally {
     S.qAddBusy = false;
     if (S.view === "queue") renderQueue(latestQueueData || d);
     schedulePoll();
    }
   }, "btn primary");
   faBulk.append(bulkSubmitBtn, cancelBtn);
   for (const control of [bulkArea, pSel, forceChk, expandChk, bulkSubmitBtn, cancelBtn]) {
    control.disabled = Boolean(S.qAddBusy);
   }
   fc.append(fBulk, grBulk, forceWrap, expandWrap, faBulk);
   const summary = S.qDraft.bulkSummary;
   if (summary) {
    const sumBox = el("div", "probe-result");
    sumBox.setAttribute("aria-live", "polite");
    sumBox.append(el("strong", "", summary.text));
    if (Array.isArray(summary.errors) && summary.errors.length) {
     const list = el("div", "kpi-meta");
     for (const err of summary.errors.slice(0, 20)) {
      const label = [err?.url, err?.reason].filter(Boolean).join(" — ");
      list.append(el("div", "", label || "Invalid URL"));
     }
     if (summary.errors.length > 20) {
      list.append(el("div", "", `…and ${summary.errors.length - 20} more error(s)`));
     }
     sumBox.append(list);
    }
    if (Array.isArray(summary.review) && summary.review.length) {
     const list = el("div", "kpi-meta");
     for (const item of summary.review.slice(0, 20)) {
      list.append(el("div", "", `Input ${Number(item.index) + 1}: ${item.reason || "Needs review"}`));
     }
     if (summary.review.length > 20) list.append(el("div", "", `…and ${summary.review.length - 20} more`));
     sumBox.append(list);
    }
    fc.append(sumBox);
   }
   QUEUE_ADD_FORMS.set(host, { draft: S.qDraft, key: addFormKey, node: fc });
   nodes.push(fc);
  } else {
  const uIn = el("input"); uIn.type = "url"; uIn.dataset.role = "q-url"; uIn.placeholder = "Paste any video, playlist, profile, filehost, or direct URL…"; uIn.value = S.qDraft.url;
  const rIn = el("input"); rIn.type = DASHBOARD_PRIVACY.dashboard_hide_filenames ? "password" : "text"; rIn.dataset.role = "q-rename"; rIn.placeholder = "Optional custom filename (e.g. Episode_01.mkv)"; rIn.value = S.qDraft.rename;
  rIn.addEventListener("input", () => { S.qDraft.rename = rIn.value; });
  const f1 = el("div", "field"); f1.append(el("label", "", "URL (auto-detected at best quality)"), uIn);
  const gr = el("div", "form-grid");
  const f3 = el("div", "field"); f3.append(el("label", "", "Rename (optional)"), rIn);
  const ladder = el("input"), target = el("input"), probe = el("div", "probe-result");
  ladder.dataset.role = "q-ladder"; target.dataset.role = "q-target";
  ladder.placeholder = "720p,480p"; target.placeholder = "150MB";
  for (const [input, key] of [[ladder, "ladder"], [target, "target_size"]]) {
   input.value = S.qDraft[key] || "";
   input.oninput = () => { S.qDraft[key] = input.value; };
  }
  gr.append(f2, f3, field("Resolution ladder", ladder), field("Target size", target), field("Item limit (albums/profiles)", limitIn));
  const fa = el("div", "toolbar");
  const paintProbe = (panel, button) => {
   if (!panel || !button) return;
   const state = S.qDraft.probe;
   const r = state?.inspection;
   const c = state?.collection;
   const pending = Boolean(state && !r && !c);
   button.disabled = Boolean(S.qAddBusy || pending);
   button.textContent = pending ? "Probing…" : "Probe First";
   panel.replaceChildren();
   if (pending) panel.append(el("div", "kpi-meta", "Inspecting media…"));
   if (c) {
    const kindLbl = c.kind === "profile" ? "Profile / Channel" : c.kind === "playlist" ? "Playlist" : "Single video";
    const truncNote = c.truncated ? " (limit reached — enter 'all' or raise limit up to 2000)" : "";
    panel.append(
     el("strong", "", [kindLbl, c.title || c.extractor || "Collection"].filter(Boolean).join(" · ")),
     el("div", "", `Discovered ${c.total_discovered}${truncNote} · ${c.new_count} new · ${c.duplicate_count} duplicate(s) skipped`),
    );
    if (Array.isArray(c.sample) && c.sample.length) {
     panel.append(el("div", "kpi-meta", "Next up · " + c.sample.slice(0, 3).map(s => s.title).join(" · ")));
    }
    return;
   }
   if (!r) return;
   const v = r.video, rec = r.recommendation;
   panel.append(el("strong", "", [v.resolution, v.codec, v.hdr_label, fmtDur(r.duration)].join(" · ")),
    el("div", "", "Audio · " + (r.audio.map(a => [a.language, a.codec, a.channels + "ch"].join(" ")).join(", ") || "None")),
    el("div", "", "Subtitles · " + (r.subtitles.map(s => s.language + " " + s.codec).join(", ") || "None") + " · " + r.chapters.count + " chapters"),
    el("div", "kpi-meta", "Recommended · " + rec.preset + " · " + rec.reason));
  };
  const updateMountedProbe = () => {
   if (S.view === "queue" && S.qAddOpen) {
    paintProbe(root.querySelector(".probe-result"), root.querySelector('[data-role="q-probe"]'));
   }
  };
  probe.setAttribute("aria-live", "polite");
  const probeBtn = el("button", "btn", "Probe First");
  probeBtn.type = "button";
  probeBtn.addEventListener("click", async () => {
   const draft = S.qDraft, url = draft.url.trim();
   if (S.qAddBusy || (draft.probe && !draft.probe.inspection && !draft.probe.collection)) return;
   if (!url) { toast("Enter an HTTP/HTTPS URL first.", "err"); return; }
   const controller = new AbortController();
   const state = { url, inspection: null, collection: null, controller };
   draft.probe = state;
   updateMountedProbe();
   // The read-only media probe may need up to 30s for bounded ranges and
   // 15s for local inspection. Leave room for that work, but allow a retry
   // when the network or response body stalls indefinitely.
   let timedOut = false, onAbort;
   const stopped = new Promise((_, reject) => {
    onAbort = () => reject(Object.assign(new Error("Media probe interrupted"), { name: "AbortError" }));
    controller.signal.addEventListener("abort", onAbort, { once: true });
   });
   const probePayload = { url };
   const lim = parseLimit();
   if (lim !== undefined) probePayload.limit = lim;
   const deadline = setTimeout(() => { timedOut = true; controller.abort(); }, 60000);
   try {
    const res = await Promise.race([req("/api/queue/probe_url", probePayload, controller.signal), stopped]);
    if (draft !== S.qDraft || draft.probe !== state) return;
    if (res.collection) {
     state.collection = res.collection;
    } else if (res.inspection) {
     state.inspection = res.inspection;
    } else {
     throw new Error("No media inspection returned.");
    }
   } catch (e) {
    if (draft !== S.qDraft || draft.probe !== state) return;
    draft.probe = null;
    if (timedOut || !controller.signal.aborted) toast(timedOut ? "Media probe timed out. Try again." : (e.message || "Media inspection failed."), "err");
   } finally {
    clearTimeout(deadline);
    controller.signal.removeEventListener("abort", onAbort);
    if (draft === S.qDraft) updateMountedProbe();
   }
  });
  probeBtn.dataset.role = "q-probe";
  uIn.addEventListener("input", () => {
   S.qDraft.url = uIn.value;
   if (S.qDraft.probe?.url !== S.qDraft.url.trim()) {
    S.qDraft.probe?.controller?.abort();
    S.qDraft.probe = null;
   }
   paintProbe(probe, probeBtn);
  });
  const submitBtn = btn(S.qAddBusy ? "Queuing…" : "Enqueue URL", async () => {
    if (S.qAddBusy) return;
    const url = uIn.value.trim();
    if (!url) { toast("Enter an HTTP/HTTPS URL first.", "err"); return; }
    const payload = { url };
    if (ladder.value.trim()) payload.ladder = ladder.value.trim();
    if (target.value.trim()) payload.target_size = target.value.trim();
    const rawLim = limitIn.value.trim();
    if (rawLim) {
     const lim = parseLimit();
     if (lim === undefined) { toast("Item limit must be a positive integer or 'all'.", "err"); return; }
     payload.limit = lim;
    }
    if (pSel.value) {
     const selection = queuePresetOptions((latestQueueData || d).presets || [], pSel.value);
     if (selection.unavailable) { toast("Selected preset is unavailable. Choose another preset or Default.", "err"); return; }
     payload.preset = selection.value;
    }
    if (rIn.value.trim()) payload.rename = rIn.value.trim();
    S.qAddBusy = true;
    try {
     renderQueue(latestQueueData || d);
     const res = await req("/api/queue/enqueue", payload);
     // Submission clears the completed draft, not the user's Add Job panel.
     // Only the explicit Hide Add Job or Cancel controls close it.
     S.qDraft.probe?.controller?.abort();
     S.qDraft = resetDraft();
     if (res.duplicate) {
      toast(res.message || "Duplicate URL skipped — already in queue or history", "info");
     } else if (res.collection) {
      toast(`Queued ${res.enqueued ?? 0} video(s) (${res.duplicates_skipped ?? 0} duplicate(s) skipped)`, "ok");
     } else {
      toast(`Queued ${res.name || "media URL"}`, "ok");
     }
     await refresh();
    } finally {
     S.qAddBusy = false;
     if (S.view === "queue") renderQueue(latestQueueData || d);
     schedulePoll();
    }
   }, "btn primary");
  const previewList = btn("Bulk URL preview", () => previewExportedMediaList(url => {
   if (S.qAddBusy || S.view !== "queue" || !S.qAddOpen) return false;
   S.qDraft.probe?.controller?.abort();
   S.qDraft = { ...resetDraft(), url, preset: S.qDraft.preset || "" };
   renderQueue(latestQueueData || d);
   return true;
  }), "btn sm");
  fa.append(probeBtn, submitBtn, previewList, cancelBtn);
  for (const control of [uIn, rIn, pSel, ladder, target, limitIn, submitBtn, previewList, cancelBtn]) {
   control.disabled = Boolean(S.qAddBusy);
  }
  paintProbe(probe, probeBtn);
  fc.append(f1, gr, fa, el("p", "kpi-meta", "Add Job stays open after queuing. Bulk URL preview lets you paste or open a list of authorized direct video-file links and review them before preparing a job."), probe);
  QUEUE_ADD_FORMS.set(host, { draft: S.qDraft, key: addFormKey, node: fc });
  nodes.push(fc);
  }
 } else {
  QUEUE_ADD_FORMS.delete(host);
 }
 let toolbar = QUEUE_TOOLBARS.get(host);
 if (!toolbar) {
  const bar = el("div", "toolbar"), search = el("input", "grow"), count = el("span", "pill num");
  search.type = "search"; search.dataset.role = "q-search"; search.placeholder = "Filter queue by filename, preset, or category…"; search.value = S.qSearch;
  search.setAttribute("aria-label", "Filter queue by filename, preset, or category");
  const stageFilter = el("select", "queue-layout");
  stageFilter.setAttribute("aria-label", "Filter queue by stage");
  for (const [value, label] of [["all", "All stages"], ["protected", "Protected jobs"], ...Object.entries(QUEUE_STAGE_LABELS).filter(([value]) => value !== "active")]) {
   stageFilter.add(new Option(label, value));
  }
  stageFilter.value = S.qStage || "all";
  const layout = el("select", "queue-layout");
  layout.setAttribute("aria-label", "Queue layout");
  for (const [value, label] of [["auto", "Auto layout"], ["cards", "Cards"], ["table", "Table"]]) {
   layout.add(new Option(label, value));
  }
  layout.value = S.qLayout || "auto";
  const pageSize = el("select", "queue-layout");
  pageSize.setAttribute("aria-label", "Queue page size");
  for (const [value, label] of [["auto", "Auto rows"], ["100", "100 per page"], ["250", "250 per page"], ["all", "All rows"]]) {
   pageSize.add(new Option(label, value));
  }
  pageSize.value = S.qPageSize || "all";
  const pageNav = el("div", "queue-pages"), pageLabel = el("span", "pill num");
  pageLabel.setAttribute("aria-live", "polite");
  toolbar = { bar, count, draw: null, hiddenScrollLeft: null, tableScrollLeft: null, pageNav, pageLabel,
   pageIds: [], pageCount: 1, explicitPage: false };
  const pagePrev = btn("Previous page", () => {
   S.qPage = Math.max(1, (S.qPage || 1) - 1); toolbar.explicitPage = true; toolbar.draw();
  }, "btn sm", () => (S.qPage || 1) <= 1);
  const pageNext = btn("Next page", () => {
   S.qPage = Math.min(toolbar.pageCount, (S.qPage || 1) + 1); toolbar.explicitPage = true; toolbar.draw();
  }, "btn sm", () => (S.qPage || 1) >= toolbar.pageCount);
  toolbar.pagePrev = pagePrev; toolbar.pageNext = pageNext;
  pageNav.append(pagePrev, pageLabel, pageNext);
  QUEUE_TOOLBARS.set(host, toolbar);
  const resetPage = () => { S.qPage = 1; toolbar.explicitPage = true; toolbar.draw(); };
  search.addEventListener("input", () => { S.qSearch = search.value; resetPage(); });
  stageFilter.addEventListener("change", () => { S.qStage = stageFilter.value; resetPage(); });
  pageSize.addEventListener("change", () => {
   S.qPageSize = pageSize.value;
   try { localStorage.setItem("enc_queue_page_size", S.qPageSize); } catch (_) {}
   resetPage();
  });
  layout.addEventListener("change", () => {
   S.qLayout = layout.value;
   try { localStorage.setItem("enc_queue_layout", S.qLayout); } catch (_) {}
   const table = host.querySelector(".queue-table"), viewport = queueViewport(table);
   applyQueueLayout(table);
   restoreQueueViewport(host, viewport);
  });
  bar.append(search, stageFilter, layout, pageSize, pageNav, count);
 }
 const { bar, count } = toolbar;
 count.textContent = `${items.length} total`;
 const draw = () => {
  const q = S.qSearch.trim().toLowerCase(), stage = S.qStage || "all";
  const mode = S.qPageSize || "all";
  const limit = mode === "auto" && items.length > 200 ? 100 :
   (mode === "100" || mode === "250" ? Number(mode) : Infinity);
  const paginated = Number.isFinite(limit);
  // Filtered pages retain numeric positions until the page is chosen.
  // All mode keeps its original one-pass row projection.
  const filtered = Boolean(q || stage !== "all");
  let matches = null;
  if (filtered) {
   matches = [];
   items.forEach((it, idx) => {
    if ((stage === "all" || (stage === "protected" ? it.active : queueStage(it) === stage)) &&
        (!q || `${it._search_name || it.name} ${it.preset || ""} ${it._search_category || it.category || ""}`.toLowerCase().includes(q))) {
     matches.push(paginated ? idx : { it, idx });
    }
   });
  }
  const matchCount = matches ? matches.length : items.length;
  const pages = Math.max(1, Math.ceil(matchCount / limit));
  let page = S.qPage || 1;
  // Follow the current reader's visible job through background completion
  // and insertion, including when its new absolute position crosses pages.
  // Never override an explicit filter or page navigation.
  if (pages > 1 && !toolbar.explicitPage && toolbar.pageIds.length) {
   const ids = viewport?.anchor?.ids || toolbar.pageIds;
   const anchor = viewport?.anchor?.id || toolbar.pageIds[0];
   const index = Math.max(0, ids.indexOf(anchor));
   // The usual surviving anchor needs only a scan, not a full Map.
   let found = matches ? matches.findIndex(idx => items[idx].id === anchor) :
    items.findIndex(it => it.id === anchor);
   if (found < 0) {
    const byId = new Map();
    if (matches) matches.forEach((idx, i) => byId.set(items[idx].id, i));
    else items.forEach((it, i) => byId.set(it.id, i));
    for (let i = index + 1; found < 0 && i < ids.length; i++) found = byId.get(ids[i]) ?? -1;
    for (let i = index - 1; found < 0 && i >= 0; i--) found = byId.get(ids[i]) ?? -1;
   }
   if (found >= 0) page = Math.floor(found / limit) + 1;
  }
  page = Math.min(pages, Math.max(1, page));
  S.qPage = page; toolbar.explicitPage = false; toolbar.pageCount = pages;
  const first = paginated ? (page - 1) * limit : 0;
  const list = matches ? (paginated ? matches.slice(first, first + limit).map(idx => ({ it: items[idx], idx })) : matches) :
   (paginated ? items.slice(first, first + limit) : items).map((it, idx) => ({ it, idx: first + idx }));
  toolbar.pageIds = list.map(({it}) => it.id);
  toolbar.pageLabel.textContent = `Page ${page} of ${pages}`;
  toolbar.pageNav.hidden = pages <= 1;
  toolbar.pagePrev.disabled = page <= 1 || toolbar.pagePrev.dataset.queueBusy === "true";
  toolbar.pageNext.disabled = page >= pages || toolbar.pageNext.dataset.queueBusy === "true";
  count.textContent = pages > 1 ? `${first + 1}–${first + list.length} of ${matchCount}${q || stage !== "all" ? " matches · " + items.length + " total" : " jobs"}` :
   q || stage !== "all" ? `${matchCount} of ${items.length} jobs` : `${items.length} total`;
  const oldTable = host.querySelector(".queue-table");
  if (!list.length) {
   const message = items.length ? "No jobs match your filter." : "Queue is empty.";
   // A filter with no matches temporarily unmounts the scroll container.
   // Preserve a user's horizontal position until a result returns, but
   // do not carry it over into an entirely different, newly filled queue.
   if (!items.length) {
    toolbar.hiddenScrollLeft = null;
    toolbar.tableScrollLeft = null;
   } else if (oldTable?.dataset.queueLayout === "table") {
    toolbar.hiddenScrollLeft = oldTable.scrollLeft;
   }
   if (host.firstElementChild?.textContent !== message) host.replaceChildren(el("div", "empty-state", message));
   return;
  }
  const catalogKey = JSON.stringify(presets);
  const key = JSON.stringify([catalogKey, list, movableStart, items.length]);
  applyQueueLayout(oldTable);
  const previousState = oldTable && QUEUE_TABLE_DATA.get(oldTable);
  const updateRowState = (state) => {
   state.revision = d.revision;
   state.data = d;
  };
  if (previousState?.key === key) {
   // The revision can change without altering any visible row or action.
   // Update only the retained controls' revision, leaving native inputs open.
   for (const state of previousState.rows.values()) updateRowState(state);
   return;
  }
  const updatePosition = (state, it, idx) => {
   const label = `#${it.position ?? idx + 1}`;
   if (state.positionCell.textContent !== label) state.positionCell.textContent = label;
   if (state.moveButtons) {
    const cannotTopOrUp = idx <= movableStart;
    const cannotDown = idx + 1 < movableStart || idx >= items.length - 1;
    state.cannotTopOrUp = cannotTopOrUp;
    state.cannotDown = cannotDown;
    state.moveButtons.top.disabled = cannotTopOrUp || state.moveButtons.top.dataset.queueBusy === "true";
    state.moveButtons.up.disabled = cannotTopOrUp || state.moveButtons.up.dataset.queueBusy === "true";
    state.moveButtons.down.disabled = cannotDown || state.moveButtons.down.dataset.queueBusy === "true";
   }
  };
  const updatePresentation = (state, it) => {
   // Media probes and prefetch completion can update badges in the same row
   // while a native mobile preset selector is open. Refresh read-only cells,
   // not the row's interactive controls.
   const presentation = JSON.stringify([it.size_bytes, it.cached_bytes, it.media_seconds,
    it.category, it.codec, it.height, it.ladder, it.target_size_label, it.stage, it.source_kind, it.source_host]);
   if (state.presentation === presentation) return;
   state.presentation = presentation;
   const name = el("div", "", it.name);
   const sub = el("div", "cell-sub");
   const source = it.source_kind;
   if (source === "telegram") sub.append(el("span", "pill queue-source queue-source-tg", "Telegram"));
   else if (source === "website") sub.append(el("span", "pill queue-source queue-source-web", it.source_host ? `Website · ${it.source_host}` : "Website"));
   else if (source === "torrent") sub.append(el("span", "pill queue-source queue-source-other", "Torrent"));
   else if (source === "unknown") sub.append(el("span", "pill queue-source queue-source-other", "Source unknown"));
   if (it.size_bytes) sub.append(el("span", "pill num", fmtBytes(it.size_bytes)));
   if (Number.isFinite(it.cached_bytes) && it.cached_bytes > 0) {
    sub.append(el("span", "pill ok num", `Cached · ${fmtBytes(it.cached_bytes)}`));
   }
   if (it.media_seconds) sub.append(el("span", "pill num", fmtDur(it.media_seconds)));
   if (it.category) sub.append(it.category === "nsfw" ? el("span", "pill crit", "🔞 NSFW") : el("span", "pill info", it.category));
   if (it.codec) sub.append(el("span", "pill mono", it.codec));
   if (it.height) sub.append(el("span", "pill num", `${it.height}p`));
   if (Array.isArray(it.ladder) && it.ladder.length) sub.append(el("span", "pill info", `Ladder ${it.ladder.map((h) => `${h}p`).join("/")}`));
   if (it.target_size_label) sub.append(el("span", "pill warn", `Target ${it.target_size_label}`));
   state.nameCell.replaceChildren(name, ...(sub.childElementCount ? [sub] : []));
   const stageLabel = QUEUE_STAGE_LABELS[queueStage(it)];
   const stageStyle = ["reserved", "delivery_pending"].includes(it.stage) ? "warn" : it.active ? "ok" : "";
   state.statusCell.replaceChildren(el("span", "pill " + stageStyle, stageLabel));
  };
  // Catalog identity is shared across the page, not repeated in every row key.
  const reusableRows = previousState?.catalogKey === catalogKey ? previousState.rows : null;
  const rowStates = new Map();
  const rows = list.map(({ it, idx }) => {
   // Rebuild only when the actual controls or their identity/labels change.
   // Renumbering, read-only badges, or configuration metadata can update in place.
   const rowKey = JSON.stringify([it.id, it.name, it.active, it.preset, it.id == null ? idx : null]);
   const retained = reusableRows?.get(rowKey);
   if (retained) {
    updateRowState(retained);
    retained.item = it;
    updatePosition(retained, it, idx);
    updatePresentation(retained, it);
    rowStates.set(rowKey, retained);
    return retained.node;
   }
   const tr = el("tr");
   const rowState = { node: tr, item: it, positionCell: el("td", "num queue-position"),
    nameCell: el("td", "cell-name"), statusCell: el("td", "queue-status") };
   updateRowState(rowState);
   rowStates.set(rowKey, rowState);
   if (it.id != null) tr.dataset.queueJob = String(it.id);
   tr.setAttribute("role", "row");
   tr.append(rowState.positionCell, rowState.nameCell, rowState.statusCell);
   updatePresentation(rowState, it);
   const pre = el("td", "queue-preset");
   if (it.active) pre.append(el("span", "pill", it.preset || "Default"));
   else {
    const sel = el("select"); sel.setAttribute("aria-label", `Preset for ${it.name}`);
    const presetState = queuePresetOptions(presets, it.preset);
    for (const [value, label] of presetState.options) sel.add(new Option(label, value));
    sel.value = presetState.value;
    sel.addEventListener("change", async () => {
     if (sel.disabled) return;
     const requested = sel.value;
     sel.disabled = true;
     try {
      await mutate("/api/queue/preset", { id: it.id, preset: requested, revision: rowState.revision }, requested ? `Preset: ${requested}` : "Preset cleared");
     } catch (e) {
      toast(e.message, "err");
      // A refresh may retain this row when its saved preset is unchanged.
      // Restore the last authoritative value instead of leaving a rejected
      // optimistic selection displayed as if it had been saved.
      sel.value = queuePresetOptions(rowState.data.presets || [], rowState.item.preset).value;
      await refresh();
     } finally {
      sel.disabled = false;
     }
    });
    pre.append(sel);
   }
   tr.append(pre);
   const act = el("td", "queue-actions");
   const bx = el("div", "cell-actions");
   bx.append(btn("Inspect", () => openInspectModal(it.id), "btn xs ghost"));
   if (it.active) {
    bx.append(el("span", "pill", "Protected"));
   } else {
    bx.append(btn("Configure", () => configureJob(rowState.item,rowState.data), "btn xs primary"));
    const bTop = btn("Top", () => mutate("/api/queue/promote", { id: it.id, revision: rowState.revision }, "Promoted to top"), "btn xs", () => rowState.cannotTopOrUp);
    const bUp = btn("↑", () => mutate("/api/queue/move", { id: it.id, direction: "up", revision: rowState.revision }, "Moved up"), "btn xs", () => rowState.cannotTopOrUp);
    const bDn = btn("↓", () => mutate("/api/queue/move", { id: it.id, direction: "down", revision: rowState.revision }, "Moved down"), "btn xs", () => rowState.cannotDown);
    bTop.setAttribute("aria-label", `Move ${it.name} to top`);
    bUp.setAttribute("aria-label", `Move ${it.name} up`);
    bDn.setAttribute("aria-label", `Move ${it.name} down`);
    rowState.moveButtons = { top: bTop, up: bUp, down: bDn };
    const bRm = btn("Remove", async () => {
     const revision = rowState.revision;
     if (await confirmDialog({ title: "Remove job?", body: `Remove "${it.name}" from queue?`, confirmText: "Remove", danger: true })) {
      await mutate("/api/queue/remove", { id: it.id, revision }, "Job removed");
     }
    }, "btn xs danger");
    bx.append(bTop, bUp, bDn, bRm);
   }
   act.append(bx);
   tr.append(act);
   for (const cell of tr.children) cell.setAttribute("role", "cell");
   updatePosition(rowState, it, idx);
   return tr;
  });
  if (oldTable) {
   // Keep the native scroll element mounted, including across changed queue responses.
   const left = oldTable.scrollLeft, body = oldTable.querySelector("tbody");
   const keep = new Set(rows);
   for (const row of Array.from(body.rows)) if (!keep.has(row)) row.remove();
   rows.forEach((row, index) => {
    const current = body.rows[index];
    if (current === row) return;
    if (row.parentNode === body) row.remove();
    if (current) body.insertBefore(row, current);
    else body.append(row);
   });
   oldTable.scrollLeft = left;
   QUEUE_TABLE_DATA.set(oldTable, { key, catalogKey, rows: rowStates });
  } else {
   const table = makeTable(["#", "Job", "Status", "Preset", "Actions"], rows);
   table.classList.add("queue-table");
   table.tabIndex = 0;
   table.setAttribute("role", "region");
   table.setAttribute("aria-label", "Queue jobs");
   table.querySelector("table")?.setAttribute("role", "table");
   table.querySelector("tbody")?.setAttribute("role", "rowgroup");
   table.querySelector("thead")?.setAttribute("role", "rowgroup");
   table.querySelector("thead tr")?.setAttribute("role", "row");
   for (const header of table.querySelectorAll("th")) header.setAttribute("role", "columnheader");
   applyQueueLayout(table);
   QUEUE_TABLE_DATA.set(table, { key, catalogKey, rows: rowStates });
   host.replaceChildren(table);
   if (toolbar.hiddenScrollLeft != null) {
    if (table.dataset.queueLayout === "table") table.scrollLeft = toolbar.hiddenScrollLeft;
    else toolbar.tableScrollLeft = toolbar.hiddenScrollLeft;
    toolbar.hiddenScrollLeft = null;
   }
   if (table.dataset.queueLayout === "table" && toolbar.tableScrollLeft != null) {
    table.scrollLeft = toolbar.tableScrollLeft;
    toolbar.tableScrollLeft = null;
   }
  }
 };
 toolbar.draw = draw;
 draw();
 let maint = QUEUE_MAINT_BARS.get(host);
 if (!maint) {
  const wrap = el("div", "queue-maint");
  const mBar = el("div", "toolbar");
  const sortSel = el("select", "queue-layout");
  sortSel.dataset.role = "q-sort-by";
  sortSel.setAttribute("aria-label", "Sort queue by");
  for (const [val, lbl] of [["series", "Series / Episode"], ["size", "Size"], ["dur", "Duration"], ["name", "Name"]]) {
   sortSel.add(new Option(lbl, val));
  }
  sortSel.value = S.qSortBy || "series";
  sortSel.addEventListener("change", () => { S.qSortBy = sortSel.value; });
  const orderBtn = el("button", "btn sm ghost", (S.qSortOrder || "asc") === "desc" ? "Desc ↓" : "Asc ↑");
  orderBtn.type = "button";
  orderBtn.setAttribute("aria-label", "Toggle sort order");
  orderBtn.addEventListener("click", () => {
   S.qSortOrder = (S.qSortOrder || "asc") === "desc" ? "asc" : "desc";
   orderBtn.textContent = S.qSortOrder === "desc" ? "Desc ↓" : "Asc ↑";
  });
  const applySortBtn = btn("Sort Queue", () => {
   const by = S.qSortBy || "series";
   const order = S.qSortOrder || "asc";
   return mutate("/api/queue/sort", { by, order, revision: maint.data.revision }, `Sorted by ${by} (${order})`);
  }, "btn sm", () => false);
  const dedupBtn = btn("Deduplicate", async () => {
   const res = await mutate("/api/queue/dedup", {});
   toast(`Removed ${res.removed ?? 0} duplicate(s)`, "ok");
  }, "btn sm", () => false);
  const fdToggle = el("button", "btn sm ghost", "Filter Delete");
  fdToggle.type = "button";
  fdToggle.setAttribute("aria-expanded", String(Boolean(S.qFilterDelOpen)));
  const fdPanel = el("section", "card spacer-bot");
  fdPanel.hidden = !S.qFilterDelOpen;
  const fdHost = el("input"); fdHost.type = "text"; fdHost.dataset.role = "q-fd-host"; fdHost.placeholder = "e.g. example.com";
  const fdContains = el("input"); fdContains.type = "text"; fdContains.dataset.role = "q-fd-contains"; fdContains.placeholder = "Filename/URL substring";
  const fdMin = el("input"); fdMin.type = "number"; fdMin.min = "0"; fdMin.step = "any"; fdMin.dataset.role = "q-fd-min"; fdMin.placeholder = "0";
  const fdMax = el("input"); fdMax.type = "number"; fdMax.min = "0"; fdMax.step = "any"; fdMax.dataset.role = "q-fd-max"; fdMax.placeholder = "e.g. 500";
  const fdState = S.qFilterDel || (S.qFilterDel = { host: "", contains: "", min_size_mb: "", max_size_mb: "", preview: null });
  fdHost.value = fdState.host || "";
  fdContains.value = fdState.contains || "";
  fdMin.value = fdState.min_size_mb || "";
  fdMax.value = fdState.max_size_mb || "";
  const fdPreviewBox = el("div", "probe-result");
  fdPreviewBox.setAttribute("aria-live", "polite");
  const buildFilterPayload = () => {
   const body = {};
   if (fdHost.value.trim()) body.host = fdHost.value.trim();
   if (fdContains.value.trim()) body.contains = fdContains.value.trim();
   if (fdMin.value.trim() !== "") body.min_size_mb = Number(fdMin.value);
   if (fdMax.value.trim() !== "") body.max_size_mb = Number(fdMax.value);
   return body;
  };
  let fdConfirmBtn, previewGeneration = 0;
  const currentRevision = () => maint?.data?.revision ?? d.revision;
  const validPreview = p => p && Number.isInteger(p.result?.revision)
   && p.pauseGeneration === pauseGeneration && Boolean(p.result.preview_token)
   && p.result.revision === currentRevision()
   && JSON.stringify(p.payload) === JSON.stringify(buildFilterPayload());
  const canDelete = () => validPreview(fdState.preview)
   && Number(fdState.preview.result.matched_count ?? 0) > 0;
  const paintFdPreview = () => {
   const p = fdState.preview;
   fdPreviewBox.replaceChildren();
   if (!validPreview(p)) {
    if (p) fdState.preview = null;
    fdConfirmBtn.disabled = true;
    return;
   }
   const n = Number(p.result.matched_count ?? 0);
   fdConfirmBtn.disabled = !canDelete() || fdConfirmBtn.dataset.queueBusy === "true";
   fdPreviewBox.append(el("strong", "", `Matched ${n} idle job(s)`));
   if (Array.isArray(p.result.sample_names) && p.result.sample_names.length) {
    const sample = el("div", "kpi-meta");
    for (const name of p.result.sample_names.slice(0, 8)) sample.append(el("div", "", String(name)));
    fdPreviewBox.append(sample);
   }
  };
  for (const [inp, key] of [[fdHost, "host"], [fdContains, "contains"], [fdMin, "min_size_mb"], [fdMax, "max_size_mb"]]) {
   inp.addEventListener("input", () => {
    fdState[key] = inp.value;
    previewGeneration += 1;
    fdState.preview = null;
    paintFdPreview();
   });
  }
  const fdPreviewBtn = btn("Preview", async () => {
   const generation = ++previewGeneration, pauseAtRequest = pauseGeneration;
   const payload = buildFilterPayload();
   fdState.preview = null;
   paintFdPreview();
   const result = await req("/api/queue/bulk_remove", { dry_run: true, ...payload });
   const next = {result, payload, pauseGeneration: pauseAtRequest};
   if (generation !== previewGeneration || !validPreview(next)) return;
   fdState.preview = next;
   paintFdPreview();
  }, "btn sm", () => false);
  fdConfirmBtn = btn("Delete Matched", async () => {
   const p = fdState.preview;
   if (!canDelete()) return;
   const n = Number(p.result.matched_count);
   const ok = await confirmDialog({
    title: "Delete matched idle jobs?",
    body: `Remove ${n} matched idle job(s)? Protected, active, and in-flight jobs are excluded.`,
    confirmText: "Delete matched",
    danger: true,
   });
   if (!ok) return;
   if (fdState.preview !== p || !validPreview(p)) {
    toast("Queue or filters changed. Preview again before deleting.", "info");
    return;
   }
   // Use the reviewed filter and existing server-side revision guard, not
   // mutable form fields or a newer queue captured during confirmation.
   fdState.preview = null;
   paintFdPreview();
   const res = await mutate("/api/queue/bulk_remove", { dry_run: false, ...p.payload, preview_token: p.result.preview_token, revision: p.result.revision });
   toast(`Removed ${res.removed ?? 0} job(s)`, "ok");
  }, "btn sm danger", () => !canDelete());
  paintFdPreview();
  const mkField = (lbl, inp) => { const w = el("div", "field"); w.append(el("label", "", lbl), inp); return w; };
  const fdGrid = el("div", "form-grid");
  fdGrid.append(mkField("Host", fdHost), mkField("Contains", fdContains), mkField("Min size (MB)", fdMin), mkField("Max size (MB)", fdMax));
  const fdActions = el("div", "toolbar");
  fdActions.append(fdPreviewBtn, fdConfirmBtn);
  fdPanel.append(fdGrid, fdActions, el("p", "kpi-meta", "Protected, active, and in-flight jobs are always excluded. Preview before deleting."), fdPreviewBox);
  fdToggle.addEventListener("click", () => {
   S.qFilterDelOpen = !S.qFilterDelOpen;
   fdPanel.hidden = !S.qFilterDelOpen;
   fdToggle.setAttribute("aria-expanded", String(Boolean(S.qFilterDelOpen)));
  });
  mBar.append(sortSel, orderBtn, applySortBtn, dedupBtn, fdToggle);
  wrap.append(mBar, fdPanel);
  maint = { node: wrap, data: d, sortSel, orderBtn, fdToggle, fdPanel, paintFdPreview };
  QUEUE_MAINT_BARS.set(host, maint);
 }
 maint.data = d;
 maint.sortSel.value = S.qSortBy || "series";
 maint.orderBtn.textContent = (S.qSortOrder || "asc") === "desc" ? "Desc ↓" : "Asc ↑";
 maint.fdPanel.hidden = !S.qFilterDelOpen;
 maint.fdToggle.setAttribute("aria-expanded", String(Boolean(S.qFilterDelOpen)));
 maint.paintFdPreview();
 const upload = uploadZone(d, root.querySelector(":scope > .queue-upload-zone"));
 if (previousHost) {
  // Keep the scroller, search focus/composition, and native picker mounted.
  const keep = new Set([host, upload, bar, maint.node, ...nodes]);
  for (const child of Array.from(root.children)) if (!keep.has(child)) child.remove();
  if (maint.node.parentNode !== root) root.insertBefore(maint.node, host);
  if (bar.parentNode !== root) root.insertBefore(bar, maint.node);
  if (upload.parentNode !== root) root.insertBefore(upload, bar);
  for (const node of nodes) if (node.parentNode !== root) root.insertBefore(node, upload);
 } else {
  root.replaceChildren(...nodes, upload, bar, maint.node, host);
 }
 if (wasFocused && activeRole) {
  const targetEl = root.querySelector(`[data-role="${activeRole}"]`);
  if (targetEl && targetEl !== activeEl && !targetEl.disabled) {
   targetEl.focus({ preventScroll: true });
   if (selection && targetEl.setSelectionRange) targetEl.setSelectionRange(...selection);
  }
 }
 restoreQueueViewport(host, viewport);
}

export { queuePresetOptions, configureJob, selectedJob, selectedMode, QUEUE_UPLOAD_STATE, updateUploadJobs, uploadZone, queueViewport, restoreQueueViewport, QUEUE_TABLE_DATA, QUEUE_TOOLBARS, QUEUE_HEADER_ACTIONS, QUEUE_ADD_FORMS, QUEUE_MAINT_BARS, QUEUE_STAGE_LABELS, queueStage, latestQueueData, applyQueueLayout, renderQueue };
