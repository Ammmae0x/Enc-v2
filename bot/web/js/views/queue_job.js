import { mutate, req } from "../api.js";
import { DASHBOARD_PRIVACY } from "../store.js";
import { $, btn, choices, el, field, studio, toast } from "../ui.js";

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
 const cover = choices([["","Inherit default"],["smart_frame","Smart frame"],["source","Source artwork"],["grid_4x4","Screenshot grid"],["custom","Custom thumbnail"]], it.video_cover_mode);
 const captionAbove = choices([["","Inherit default"],["true","Above video"],["false","Below video"]], it.telegram_caption_above_media);
 const priority = choices([["0","Low"],["1","Normal"],["2","High"]], it.priority ?? 1);
 const caption = el("textarea"), destination = el("input");
 const captionMode = choices([["inherit","Inherit default"],["standard","Standard caption"],["custom","Custom template"]], it.caption_template == null ? "inherit" : it.caption_template ? "custom" : "standard");
 caption.rows = 2; caption.maxLength = 2048; caption.value = it.caption_template || "";
 destination.inputMode = "numeric"; destination.value = it.delivery_chat_id || "";
 destination.placeholder = "Inherit Telegram destination";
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
 grid.append(field("Priority", priority), field("HD video cover", cover), field("Caption placement", captionAbove),
  field("Caption format", captionMode), field("Caption template", caption), field("Telegram destination chat ID", destination));
 const tracks = el("section","card","Inspecting tracks…"), maps = {};
 dialog.append(grid,tracks,btn("Save changes", async () => {
  const body = {id:it.id, rename:rename.value, ladder:ladder.value, spoiler:spoiler.value === "" ? null : spoiler.value === "true", ...maps};
  // Keep an unavailable or legacy override intact unless the user explicitly changes it.
  if (preset.value !== presetState.value) body.preset = preset.value;
  if (target.value !== (it.target_size || it.target_size_label || "")) body.target_size = target.value;
  if (autoSub.value !== autoSubInitial) body.auto_sub_mode = autoSub.value || null;
  if (asProfile.value !== asProfileInitial) body.auto_sub_profile = asProfile.value || null;
  if (cover.value !== (it.video_cover_mode || "")) body.video_cover_mode = cover.value || null;
  const placement = captionAbove.value ? captionAbove.value === "true" : null;
  if (placement !== (it.telegram_caption_above_media ?? null)) body.telegram_caption_above_media = placement;
  if (priority.value !== String(it.priority ?? 1)) body.priority = Number(priority.value);
  if (destination.value.trim() !== (it.delivery_chat_id || "")) body.delivery_chat_id = destination.value.trim() || null;
  const captionValue = captionMode.value === "inherit" ? null : captionMode.value === "standard" ? "" : caption.value.trim();
  if (captionMode.value === "custom" && !captionValue) throw new Error("Enter a caption template.");
  if (captionValue !== (it.caption_template ?? null)) body.caption_template = captionValue;
  // A queue can advance while this dialog is open. Retry against its current
  // revision only if the same pending job still has the settings we inspected.
  const latest = await req(d.page ? "/api/queue?id=" + encodeURIComponent(it.id) : "/api/queue");
  if (!dialog.open) return;
  const current = (latest.items || []).find(item => item.id === it.id);
  if (!current || current.active) throw new Error("This job is no longer pending.");
  const fields = ["name", "preset", "rename", "target_size", "target_size_label", "ladder", "spoiler", "audio_map", "sub_map", "subtitle_mode", "auto_sub_mode", "auto_sub_profile", "priority", "video_cover_mode", "telegram_caption_above_media", "caption_template", "delivery_chat_id"];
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
   if (item.active && item.stage !== "needs_subtitle") continue;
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
  if (item.active && item.stage !== "needs_subtitle") continue;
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
 state.chooseSubtitle = (id, requestedMode) => {
  if (!Array.from(jobs.options).some(option => option.value === String(id))) {
   jobs.add(new Option("Selected recovery job", id));
  }
  jobs.value = id;
  selectedJob = id;
  if (requestedMode === "hardsub" || requestedMode === "softsub") {
   mode.value = requestedMode;
   selectedMode = requestedMode;
  }
  picker.focus();
  picker.click();
 };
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

export { queuePresetOptions, configureJob, selectedJob, selectedMode, QUEUE_UPLOAD_STATE, updateUploadJobs, uploadZone };
