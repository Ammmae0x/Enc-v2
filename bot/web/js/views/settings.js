import { req } from "../api.js";
import { refresh } from "../router.js";
import { DASHBOARD_PRIVACY, DASHBOARD_PRIVACY_SETTINGS, GROUPS, PREVIEW_SOURCE_OPTIONS, PREVIEW_SOURCE_SETTINGS, S, setDashboardPrivacy } from "../store.js";
import { $, btn, confirmDialog, el, field, fmtTime, studio, titleCase, toast } from "../ui.js";

async function sessions() {
 const data = await req("/api/auth/sessions"), dialog = studio("Dashboard sessions");
 for (const row of data.sessions) {
  const card = el("section","card");
  card.append(el("strong","", (row.is_current ? "This device · " : "") + row.ip), el("p","kpi-meta",row.ua),
   el("p","kpi-meta",fmtTime(row.created_at) + " – " + fmtTime(row.expires_at)),
   btn("Revoke",async () => {
    if (!await confirmDialog({title:"Revoke this session?", body:row.is_current
     ? "This device will be signed out." : "This device will need to sign in again.", confirmText:"Revoke", danger:true})) return;
    await req("/api/auth/revoke",{session_id:row.id});
    if (row.is_current) location.replace("/login");
    card.remove();
   },"btn sm danger"));
  dialog.append(card);
 }
 dialog.append(btn("Revoke all sessions",async () => {
  if (!await confirmDialog({title:"Revoke all sessions?", body:"Every device will need to sign in again.", confirmText:"Revoke all", danger:true})) return;
  await req("/api/auth/revoke",{all:true}); location.replace("/login");
 },"btn danger"));
}
// --- Renderers ---
function restoreCard() {
 const card = el("section", "card spacer-bot ops-restore-card"), picker = el("input"), mode = el("select");
 picker.type = "file"; picker.accept = ".json,.json.gz";
 mode.add(new Option("Merge", "merge")); mode.add(new Option("Replace", "replace"));
 const grid = el("div", "form-grid");
 grid.append(field("Backup · up to 8 MiB", picker), field("Mode", mode));
 card.append(el("h2", "", "Restore Backup"), grid, btn("Dry-Run Preview", async () => {
  const file = picker.files[0], selected = mode.value;
  if (!file) throw new Error("Choose a JSON or gzip backup.");
  const send = (preview, empty = false) => {
   const form = new FormData();
   if (empty) form.set("confirm_empty", "true");
   form.set("file", file); form.set("mode", selected);
   form.set("dry_run", String(preview)); form.set("confirm", String(!preview));
   return req("/api/backup/restore", form);
  };
  const { preview, empty_replace } = await send(true);
  const warnings = Array.isArray(preview.warnings) ? preview.warnings : [];
  const counts = Object.entries(preview)
   .filter(([key]) => key !== "warnings")
   .map(([key, row]) => titleCase(key) + " · " + row.added + " new, " + row.replaced + " replaced, " + row.skipped + " skipped, " + row.removed + " removed")
   .join("\n");
  const body = warnings.length
   ? counts + "\n\nWarnings:\n" + warnings.map((w) => "• " + w).join("\n")
   : counts;
  if (await confirmDialog({ title: "Restore preview · " + selected, body, confirmText: "Confirm Restore", danger: true })) {
   if (empty_replace && !await confirmDialog({ title: "Clear all idle jobs?", body: "The backup queue is empty. Active and uploading jobs will be preserved.", confirmText: "Clear idle jobs", danger: true })) return;
   const { summary } = await send(false, empty_replace);
   const count = summary.warnings?.length || 0;
   toast("Restore complete · " + summary.queue_total + " queued" +
     (count ? " · " + count + " missing or unsafe subtitles removed" : ""), count ? "warn" : "ok");
   // Ordinary polls retain the native file input. Reset after a successful
   // restore only if the user has not selected a different file or mode.
   if (picker.files[0] === file && mode.value === selected) {
    picker.value = "";
    mode.value = "merge";
   }
   await refresh();
  }
 }, "btn primary"));
 return card;
}

let latestSettingsData;
const nsfwRuntimeTest = { running: null, result: null };
function nsfwRuntimeTestControls() {
 const box = el("div", "nsfw-test-controls"), actions = el("div", "cell-actions");
 const info = el("small", "", "Test with a synthetic image, without enabling detection or processing a video. Pause the queue and let active jobs finish first.");
 box.append(info);
 const test = async (mode) => {
  if (S.settingsBusy || nsfwRuntimeTest.running) return;
  nsfwRuntimeTest.running = mode;
  nsfwRuntimeTest.result = null;
  if (S.view === "settings") renderSettings(latestSettingsData);
  const ctrl = new AbortController();
  let timedOut = false, deadline;
  // The server diagnostic has a bounded 25-second budget. Give the
  // response some network margin, but do not strand the Settings controls
  // indefinitely if a mobile connection or request adapter stalls.
  const stopped = new Promise((_, reject) => {
   deadline = setTimeout(() => {
    timedOut = true;
    ctrl.abort();
    reject(new Error("Runtime test timed out"));
   }, 35000);
  });
  try {
   const result = await Promise.race([req("/api/settings/nsfw-test", { mode }, ctrl.signal), stopped]);
   nsfwRuntimeTest.result = { mode, ...result };
  } catch (err) {
   nsfwRuntimeTest.result = timedOut ? { mode, status: "timeout" }
    : { mode, status: "failed", error: err.message || "Request failed" };
  } finally {
   clearTimeout(deadline);
   nsfwRuntimeTest.running = null;
   if (S.view === "settings") renderSettings(latestSettingsData);
  }
 };
 for (const mode of ["balanced", "thorough"]) {
  const b = btn("Test " + titleCase(mode), () => test(mode), "btn xs ghost");
  b.disabled = Boolean(nsfwRuntimeTest.running || S.settingsBusy);
  actions.append(b);
 }
 box.append(actions);
 if (nsfwRuntimeTest.running) {
  const running = el("small", "kpi-meta", `Testing ${titleCase(nsfwRuntimeTest.running)}…`);
  running.setAttribute("role", "status");
  box.append(running);
 } else if (nsfwRuntimeTest.result) {
  const r = nsfwRuntimeTest.result;
  const messages = {
   ready: `Runtime ready · synthetic inference succeeded (${r.cap_mib ?? "—"} MiB cap).`,
   busy: "Pause the queue and wait for active jobs to finish before testing.",
   memory: "Not enough confirmed memory headroom. No test was started.",
   runtime_missing: "ONNX Runtime is unavailable.",
   cache_unavailable: "The model cache could not be prepared. Try again later.",
   incomplete: "The runtime returned no usable inference result.",
   timeout: "The test exceeded its time budget.",
   failed: r.error || `Runtime test failed (${r.reason || "unknown"} · ${r.stage || "unknown"} · ${r.error_kind || "unknown"}). See Ops logs.`
  };
  const result = el("small", r.status === "ready" ? "pill ok" : "pill warn", `${titleCase(r.mode)}: ${messages[r.status] || "Test incomplete."}`);
  result.setAttribute("role", "status");
  box.append(result);
 }
 return box;
}
function openConfigBackup() {
 const dialog = studio("Configuration backup");
 const upload = el("input"), diff = el("section");
 upload.type = "file";
 upload.accept = ".json,application/json";
 const exportButton = btn("Download configuration", async () => {
  const response = await fetch("/api/settings/backup");
  if (response.status === 401) { location.replace("/login"); return; }
  if (!response.ok) throw new Error("Configuration export failed.");
  const excluded = Number(response.headers.get("X-Backup-Excluded")) || 0;
  const url = URL.createObjectURL(await response.blob());
  const link = el("a");
  link.href = url; link.download = "enc-v2-config.json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  if (excluded) toast(`Downloaded configuration · ${excluded} non-portable entries excluded`, "warn");
 }, "btn sm");
 upload.addEventListener("change", () => diff.replaceChildren());
 const preview = btn("Preview restore", async () => {
  const selected = upload.files[0];
  if (!selected || selected.size > 256 * 1024) throw new Error("Choose a configuration JSON file up to 256 KiB.");
  const backup = JSON.parse(await selected.text());
  const result = await req("/api/settings/restore", {backup});
  if (!dialog.open || upload.files[0] !== selected) return;
  const groups = Object.entries(result.diff).map(([status, paths]) => {
   const group = el("details", "card");
   group.open = status === "added" || status === "changed" || status === "removed";
   const list = el("ul");
   for (const parts of paths) list.append(el("li", "mono", parts.join(" / ")));
   group.append(el("summary", "", `${titleCase(status)} (${paths.length})`), list);
   return group;
  });
  diff.replaceChildren(...groups, btn("Apply reviewed configuration", async () => {
   if (!await confirmDialog({
    title: "Restore reviewed configuration?",
    body: "Applies the changes shown in the preview.", confirmText: "Restore",
   })) return;
   await req("/api/settings/restore", {backup, review: result.review});
   S.pending = {};
   dialog.close();
   toast("Configuration restored", "ok");
   await refresh(false, true);
  }, "btn sm primary"));
 }, "btn sm primary");
 dialog.append(exportButton, field("Configuration JSON", upload), preview, diff);
}

function sourceAccessSummary(blockedJobs, enabled, originGroups) {
 const summary = el("section", "sa-section spacer-top");
 const groups = new Map();
 for (const job of blockedJobs) {
  const origin = job.origin || "Unsupported or missing HTTPS origin";
  const prior = groups.get(origin) || { total: 0, allowed: 0, quarantine: 0, failed: 0, reason: "", guidance: "" };
  prior.total += 1;
  if (enabled && job.allowlisted === true) prior.allowed += 1;
  if (job.store === "failed_jobs") prior.failed += 1;
  else prior.quarantine += 1;
  if (!prior.reason && job.sanitized_reason) prior.reason = String(job.sanitized_reason);
  if (!prior.guidance && job.guidance_text) prior.guidance = String(job.guidance_text);
  groups.set(origin, prior);
 }
 if (Array.isArray(originGroups)) {
  for (const g of originGroups) {
   const key = g?.origin || "Unsupported or missing HTTPS origin";
   const prior = groups.get(key);
   if (prior) {
    if (!prior.reason && g.sanitized_reason) prior.reason = String(g.sanitized_reason);
    if (!prior.guidance && g.guidance_text) prior.guidance = String(g.guidance_text);
   }
  }
 }
 summary.append(
  el("h3", "", "Source access review"),
  el("p", "kpi-meta", `${blockedJobs.length} blocked job(s) across ${groups.size} origin group(s). Nothing is automatically retried.`)
 );
 for (const [origin, counts] of [...groups].sort((a, b) => b[1].total - a[1].total || a[0].localeCompare(b[0]))) {
  const card = el("div", "sa-origin-card");
  const row = el("div", "sa-badges");
  row.append(
   el("span", "mono", origin),
   el("span", "pill", `${counts.total} blocked`),
   el("span", counts.allowed ? "pill warn" : "pill crit", counts.allowed ? `${counts.allowed} eligible for owner review` : "Not allowlisted")
  );
  card.append(row);
  if (counts.reason) card.append(el("p", "sa-reason", `Reason: ${counts.reason}`));
  if (counts.guidance) card.append(el("p", "sa-guidance", counts.guidance));
  summary.append(card);
 }
 return summary;
}

const SA_STATE_META = {
 public_access: { label: "Public access", cls: "pill ok" },
 authorization_required: { label: "Login required", cls: "pill warn" },
 authorized_supported_session: { label: "Session active", cls: "pill ok" },
 expired: { label: "Expired", cls: "pill warn" },
 revoked: { label: "Revoked", cls: "pill warn" },
 unsupported: { label: "Unsupported", cls: "pill crit" },
 policy_restricted: { label: "Policy restricted", cls: "pill crit" },
 unauthorized_source: { label: "Policy restricted", cls: "pill crit" }
};
const SA_BLOCKER_LABELS = {
 already_queued: "Already queued",
 duplicate_uid: "Duplicate file ID",
 needs_batch_selection: "Needs batch selection",
 snapshot_unavailable: "Snapshot unavailable",
 origin_unsupported: "Origin unsupported",
 policy_restricted: "Policy restricted"
};
const SA_TEST_LABELS = {
 verified: { label: "Verified", cls: "pill ok" },
 untested: { label: "Untested", cls: "pill warn" },
 auth_blocked: { label: "Auth blocked", cls: "pill crit" },
 session_expired: { label: "Expired", cls: "pill warn" },
 session_revoked: { label: "Revoked", cls: "pill warn" },
 unsupported: { label: "Unsupported", cls: "pill crit" },
 failed: { label: "Test failed", cls: "pill crit" }
};

function saField(labelText, control) {
 const node = field(labelText, control);
 if (node && node.classList && typeof node.classList.add === "function") node.classList.add("sa-field");
 return node;
}

function saFormatExpiry(expiresAt) {
 const ts = Number(expiresAt);
 if (!Number.isFinite(ts) || ts <= 0) return "";
 const rem = Math.max(0, Math.round(ts - Date.now() / 1000));
 if (rem <= 0) return "expired";
 if (rem < 60) return `expires in ${rem}s`;
 return `expires in ${Math.ceil(rem / 60)}m`;
}

async function sourceAccessPanel() {
 const card = el("section", "card sa-panel");
 const refreshInto = async () => {
  const parent = card.parentNode;
  if (parent && parent.open === false) return;
  const fresh = await sourceAccessPanel();
  card.replaceWith(fresh);
 };
 const snap = await req("/api/settings/source-access");
 const statuses = {
  readable: "Legacy deployment cookie file: readable (validity and site access not verified).",
  unavailable: "Legacy deployment cookie file: configured but unavailable.",
  not_configured: "Legacy deployment cookie file: not configured."
 };
 card.append(
  el("h2", "", "Source access"),
  el("p", "kpi-meta", statuses[snap.legacy_cookie_file] || "Legacy configuration status unavailable."),
  el("p", "", "The bot supports public, non-paywalled media by default. Signing in to this dashboard is separate from signing in to a source website. Never share passwords or cookies in chat, logs, GitHub, or bot configuration."),
 );
 let sessSnap = null;
 try {
  sessSnap = await req("/api/settings/source-sessions");
 } catch (err) {
  const code = err?.status ? ` (HTTP ${err.status})` : "";
  card.append(el("p", "kpi-meta", `Authorized source session status unavailable${code}.`));
  return card;
 }
 const enabled = sessSnap.enabled === true;
 const meta = SA_STATE_META[sessSnap.status] || { label: sessSnap.status_label || "Policy restricted", cls: "pill warn" };
 const statusRow = el("div", "sa-badges");
 const blockedJobs = Array.isArray(sessSnap.blocked_jobs) ? sessSnap.blocked_jobs.filter(job => job && typeof job === "object") : [];
 const originGroups = Array.isArray(sessSnap.origin_groups) ? sessSnap.origin_groups : null;
 statusRow.append(el("span", enabled ? meta.cls : "pill warn", enabled ? (sessSnap.status_label || meta.label) : "Not configured"));
 if (enabled && typeof sessSnap.active_count === "number") {
  statusRow.append(el("span", "pill", `${sessSnap.active_count}/${sessSnap.max_sessions || 16} active`));
 }
 if (!enabled) {
  card.append(
   statusRow,
   el("p", "sa-note-banner", "No allowlisted supported source method is configured. Authorized session execution is disabled by default; do not paste cookies, tokens, or passwords into queue links, settings, logs, GitHub, or backups."),
   el("p", "sa-guidance", "For media you are authorized to process, use the source's native download/export option and upload the file directly."),
   sourceAccessSummary(blockedJobs, false, originGroups)
  );
  return card;
 }
 card.append(
  statusRow,
  el("p", "kpi-meta", `Allowlisted exact HTTPS origins: ${(sessSnap.allowlisted_origins || []).join(", ") || "none"} · max TTL ${sessSnap.max_ttl_seconds || 3600}s · ephemeral in-memory only (never saved to queue, logs, or backups).`)
 );
 const allSessions = Array.isArray(sessSnap.sessions) ? sessSnap.sessions : [];
 const activeSessions = Array.isArray(sessSnap.active_sessions)
  ? sessSnap.active_sessions
  : allSessions.filter(s => s && s.status === "authorized_supported_session");
 const recentEvents = Array.isArray(sessSnap.recent_events)
  ? sessSnap.recent_events
  : allSessions.filter(s => s && s.status !== "authorized_supported_session");

 if (activeSessions.length) {
  const list = el("div", "sa-section spacer-top");
  const head = el("div", "sa-row-head");
  head.append(el("h3", "", "Active sessions"));
  if (activeSessions.length > 1) {
   head.append(btn("Revoke all", async () => {
    if (!await confirmDialog({ title: "Revoke all active sessions?", body: "Immediately invalidate all in-memory authorized source sessions and terminate any active authorized worker.", confirmText: "Revoke All" })) return;
    await req("/api/settings/source-sessions/revoke", { all: true });
    toast("All authorized sessions revoked", "ok");
    await refreshInto();
   }, "btn xs danger"));
  }
  list.append(head);
  for (const s of activeSessions) {
   const row = el("div", "sa-session-row");
   const top = el("div", "sa-row-head");
   const badges = el("div", "sa-badges");
   const sMeta = SA_STATE_META[s.status] || { label: s.status_label || s.status, cls: "pill warn" };
   badges.append(
    el("span", sMeta.cls, s.status_label || sMeta.label),
    el("span", "mono", `${s.origin} · job ${s.job_id}`)
   );
   const tMeta = SA_TEST_LABELS[s.test_status || "untested"] || SA_TEST_LABELS.untested;
   badges.append(el("span", tMeta.cls, tMeta.label));
   const expText = saFormatExpiry(s.expires_at);
   if (expText) badges.append(el("span", "pill", expText));
   top.append(badges);
   const actions = el("div", "sa-actions");
   if (s.status === "authorized_supported_session") {
    actions.append(btn("Revoke", async () => {
     if (typeof confirmDialog === "function") {
      const ok = await confirmDialog({ title: "Revoke session?", body: "Immediately invalidate this in-memory session and terminate any worker using it.", confirmText: "Revoke" });
      if (!ok) return;
     }
     await req("/api/settings/source-sessions/revoke", { session_id: s.session_id });
     if (typeof toast === "function") toast("Authorized session revoked", "ok");
     await refreshInto();
    }, "btn xs danger"));
   }
   top.append(actions);
   row.append(top);
   if (s.status === "authorized_supported_session" && !s.bound) {
    const sampleInput = el("input");
    sampleInput.type = "url";
    sampleInput.placeholder = `${s.origin}/authorized-sample`;
    const testRow = el("div", "sa-actions");
    testRow.append(
     sampleInput,
     btn("Test connection", async () => {
      const sample_url = String(sampleInput.value || "").trim();
      if (!sample_url) throw new Error("Enter an authorized sample HTTPS URL on the exact same origin.");
      const res = await req("/api/settings/source-sessions/test", { session_id: s.session_id, sample_url });
      if (typeof toast === "function") toast(res.ok ? `Connection verified (${res.latency_ms}ms)` : `Test returned: ${res.status}`, res.ok ? "ok" : "warn");
      await refreshInto();
     }, "btn xs")
    );
    row.append(saField("Authorized sample URL (verify before replay)", testRow));

    const renewPicker = el("input");
    renewPicker.type = "file";
    renewPicker.accept = ".txt,text/plain";
    const renewTtl = el("input");
    renewTtl.type = "number";
    renewTtl.min = "1";
    renewTtl.step = "1";
    renewTtl.max = String(sessSnap.max_ttl_seconds || 3600);
    renewTtl.value = "900";
    const renewActions = el("div", "sa-actions");
    renewActions.append(
     renewPicker,
     renewTtl,
     btn("Renew session", async () => {
      const file = renewPicker.files && renewPicker.files[0];
      const maxBytes = sessSnap.max_profile_bytes || 32768;
      if (!file || file.size <= 0 || file.size > maxBytes) {
       renewPicker.value = "";
       throw new Error("Choose a non-empty cookie export up to 32 KiB.");
      }
      const ttlVal = Number(renewTtl.value);
      if (!Number.isInteger(ttlVal) || ttlVal <= 0 || ttlVal > (sessSnap.max_ttl_seconds || 3600)) {
       throw new Error("Enter a positive integer lifetime within the allowed maximum.");
      }
      try {
       const cookie_export = await file.text();
       await req("/api/settings/source-sessions/renew", { session_id: s.session_id, ttl_seconds: ttlVal, cookie_export });
       if (typeof toast === "function") toast("Session renewed", "ok");
       await refreshInto();
      } finally {
       renewPicker.value = "";
      }
     }, "btn xs")
    );
    row.append(saField("Renew with refreshed exact-origin cookie file", renewActions));
   }
   list.append(row);
  }
  card.append(list);
 }

 if (recentEvents.length) {
  const hist = el("div", "sa-section spacer-top");
  hist.append(el("h3", "", "Recent expired / revoked events"));
  for (const s of recentEvents.slice(0, 6)) {
   const sMeta = SA_STATE_META[s.status] || { label: s.status_label || s.status, cls: "pill warn" };
   const row = el("div", "sa-badges");
   row.append(el("span", sMeta.cls, s.status_label || sMeta.label), el("span", "mono", `${s.origin} · job ${s.job_id}`));
   hist.append(row);
  }
  card.append(hist);
 }

 card.append(sourceAccessSummary(blockedJobs, enabled, originGroups));
 if (!blockedJobs.length) {
  card.append(el("p", "kpi-meta", "No source-access blocked jobs awaiting selective replay."));
  return card;
 }

 for (const job of blockedJobs) {
  const box = el("section", "sa-job-card spacer-top");
  const liveMatch = activeSessions.find(s => s.status === "authorized_supported_session" && s.job_id === job.id && s.origin === job.origin);
  const storeLabel = job.store === "failed_jobs" ? "Failed Jobs" : "Quarantine";
  const jobLabel = DASHBOARD_PRIVACY.dashboard_hide_filenames ? "File name hidden" : (job.name || job.id);
  const jMeta = SA_STATE_META[job.state || job.status] || { label: job.state_label || job.status_label || job.status, cls: "pill warn" };
  const head = el("div", "sa-row-head");
  head.append(el("strong", "", jobLabel), el("span", jMeta.cls, jMeta.label));
  box.append(
   head,
   el("p", "kpi-meta mono", `${storeLabel} · ${job.origin || "unsupported origin"} · ${job.status_label || job.status}`)
  );
  if (job.sanitized_reason) box.append(el("p", "sa-reason", job.sanitized_reason));
  const blockers = Array.isArray(job.eligibility?.blockers) ? job.eligibility.blockers : [];
  if (blockers.length) {
   const bRow = el("div", "sa-badges");
   for (const b of blockers) {
    bRow.append(el("span", "pill warn", SA_BLOCKER_LABELS[b] || b));
   }
   box.append(bRow);
  }
  if (!job.allowlisted) {
   box.append(
    el("span", "pill crit", "unauthorized source"),
    el("p", "sa-guidance", job.guidance_text || "Use the source's native download/export feature and upload the file directly.")
   );
  } else if (liveMatch) {
   const actions = el("div", "sa-actions");
   actions.append(el("span", "pill ok", "authorized supported session"));
   if (liveMatch.test_status !== "verified") {
    actions.append(el("span", "pill warn", "Test connection recommended"));
   }
   actions.append(btn("Replay selected job", async () => {
    const blockedMsg = blockers.length ? ` Blockers detected: ${blockers.map(b => SA_BLOCKER_LABELS[b] || b).join(", ")}.` : "";
    if (!await confirmDialog({ title: "Replay selected job?", body: `Requeue only "${jobLabel}" from ${storeLabel} using the bound short-lived exact-origin session?${blockedMsg}`, confirmText: "Replay Job" })) return;
    await req("/api/settings/source-sessions/replay", { id: job.id, store: job.store || "quarantine", session_id: liveMatch.session_id, revision: job.revision });
    toast("Selected job requeued with ephemeral session", "ok");
    await refreshInto();
   }, "btn xs primary"));
   box.append(actions);
  } else {
   const picker = el("input");
   picker.type = "file";
   picker.accept = ".txt,text/plain";
   const ttl = el("input");
   ttl.type = "number";
   ttl.min = "1";
   ttl.step = "1";
   ttl.max = String(sessSnap.max_ttl_seconds || 3600);
   ttl.value = "900";
   box.append(
    el("p", "sa-guidance", "Import an exact-origin Netscape cookie file (owner-only, in-memory). Official account OAuth is not supported for this origin."),
    saField("Exact-origin Netscape cookie file (host-only, Secure, ≤32 KiB)", picker),
    saField("Lifetime (seconds)", ttl),
    btn("Authorize selected job", async () => {
     const file = picker.files && picker.files[0];
     const maxBytes = sessSnap.max_profile_bytes || 32768;
     if (!file || file.size <= 0 || file.size > maxBytes) {
      picker.value = "";
      throw new Error("Choose a non-empty valid cookie file up to 32 KiB.");
     }
     const ttlVal = Number(ttl.value);
     if (!Number.isInteger(ttlVal) || ttlVal <= 0 || ttlVal > (sessSnap.max_ttl_seconds || 3600)) {
      throw new Error("Enter a positive integer lifetime in seconds.");
     }
     try {
      const cookie_export = await file.text();
      await req("/api/settings/source-sessions/create", {
       origin: job.origin,
       job_id: job.id,
       store: job.store || "quarantine",
       ttl_seconds: ttlVal,
       cookie_export
      });
      toast("Ephemeral session authorized", "ok");
      await refreshInto();
     } finally {
      picker.value = "";
     }
    }, "btn xs primary")
   );
  }
  card.append(box);
 }
 return card;
}

function renderSettings(d, focusCategory = null) {
 latestSettingsData = d;
 $("view-actions").replaceChildren(
  btn("Alerts Hub", async () => {
   const dlg = studio("Alerts Hub");
   dlg.append(await alertsHubPanel());
  }, "btn sm ghost"),
  btn("API Keys", async () => {
   const dlg = studio("Scoped API Keys & RBAC");
   dlg.append(await apiKeysPanel());
  }, "btn sm ghost")
 );
 if (d.source_access_owner === true || d.config_backup === true) {
  $("view-actions").append(btn("Source Access", async () => {
   const dlg = studio("Source Access");
   dlg.append(await sourceAccessPanel());
  }, "btn sm ghost"));
 }
 const saveSettings = async (path, payload, message) => {
  if (S.settingsBusy) return;
  S.settingsBusy = true;
  try {
   renderSettings(d);
   await req(path, payload);
   S.pending = {};
   toast(message, "ok");
   await refresh();
  } finally {
   S.settingsBusy = false;
   if (S.view === "settings") renderSettings(latestSettingsData);
  }
 };
 const vals = {...(d.values || {}), ...DASHBOARD_PRIVACY}, choices = d.choices || {}, limits = d.limits || {}, profiles = d.profiles || [], details = {...d.profile_details, ...d.workflow_profiles};
 const seen = new Set();
 const groups = GROUPS.map((g) => {
  const keys = g.keys.filter((k) => Object.prototype.hasOwnProperty.call(vals, k));
  keys.forEach((k) => seen.add(k));
  return { ...g, keys };
 });
 const extra = Object.keys(vals).filter((k) => !seen.has(k));
 if (extra.length) groups[0].keys.push(...extra);
 const telegramVideoHelp = {
  video_cover_grid_layout: ["Cover grid layout", "Applies when using the original screenshot grid."],
  video_cover_grid_timestamps: ["Grid timestamps", "Label tiles with their seek times."],
  video_cover_grid_header: ["Grid metadata header", "Show source resolution, duration, and codec."],
  video_cover_companion_hd_photo: ["Send grid as an HD photo", "Also send the cover grid alongside the video."],
  preferred_audio_languages: ["Audio language priority", "Enter codes in order, such as orig,ar,en."],
  preferred_subtitle_languages: ["Subtitle language priority", "Enter codes in order, such as ar,en,ja."],
  preferred_keep_only: ["Keep preferred and original tracks", "Filter the track types that have a language list."],
  preferred_default_subtitle: ["Default subtitle", "Mark the first selected subtitle track as default."],
  disk_min_free_mb: ["Disk headroom minimum (MiB)", "Use 0 to inherit DISK_MIN_FREE_GB, which defaults to 2 GiB."],
  size_guard_policy: ["Size guard policy", "Choose how to handle encodes that miss the savings target."],
  size_guard_min_savings_pct: ["Minimum space saved (%)", "Triggers the size guard below this target or when the result is no smaller."],
  workflow_preset: ["Workflow encoding preset", "Enter an existing preset name."],
  workflow_delivery_chat: ["Workflow Telegram destination", "Enter a numeric chat ID or leave blank to reply in the source chat."],
  video_cover_mode: ["HD video cover", "Choose an encoded frame, original source artwork, a grid from the original video, or your saved Telegram thumbnail."],
  telegram_video_chapters: ["Jump to chapters", "Add seek times to the caption. Longer videos without chapters get time markers."],
  telegram_expandable_details: ["Expandable encode details", "Add a collapsible panel for codec, resolution, bitrate and track counts."],
  telegram_caption_above_media: ["Caption above video", "Place the caption and jump times above the Telegram player."],
  telegram_start_at_chapter: ["Start at first content chapter", "Open the player at the first chapter after any opening material when the file has chapter markers."],
 };
 const settingLabel = k => DASHBOARD_PRIVACY_SETTINGS[k]?.[0] || telegramVideoHelp[k]?.[0] ||
  (k === "nsfw_visual_mode" ? "NSFW visual detection" : PREVIEW_SOURCE_SETTINGS[k] || titleCase(k));
 const categoryLabels = new Map(groups.flatMap(g => g.keys.map(k => [k, g.label])));
 const tabs = el("div", "subtabs"), categoryButtons = new Map();
 tabs.setAttribute("role", "group");
 tabs.setAttribute("aria-label", "Settings categories");
 const categoryLabel = g => {
  const dirty = g.keys.some((k) => Object.prototype.hasOwnProperty.call(S.pending, k));
  return `${g.label} (${g.keys.length})${dirty ? " •" : ""}`;
 };
 for (const g of groups) {
  const b = el("button", "subtab", categoryLabel(g));
  b.type = "button"; b.setAttribute("aria-pressed", String(S.setCat === g.id));
  b.addEventListener("click", () => { S.setCat = g.id; renderSettings(d, g.id); });
  categoryButtons.set(g.id, b);
  tabs.append(b);
 }
 const syncCategoryBadges = () => {
  for (const g of groups) {
   const b = categoryButtons.get(g.id), label = categoryLabel(g);
   if (b.textContent !== label) b.textContent = label;
  }
 };
 const bar = el("div", "toolbar"), sr = el("input", "grow");
 sr.type = "search"; sr.placeholder = "Filter settings by name…"; sr.value = S.setSearch;
 sr.setAttribute("aria-label", "Filter settings by name");
 bar.append(sr);
 const profHost = el("div");
 const syncProfileVisibility = () => {
  profHost.hidden = S.setCat !== "general" || Boolean(S.setSearch.trim());
 };
 if (S.setCat === "general") {
  const ph = el("div", "section-head"); ph.append(el("h2", "", "Preset Profiles"));
  const pg = el("div", "profile-grid");
  for (const nm of profiles) {
   const card = el("article", "card profile-card"), tags = el("div", "profile-tags");
   const ent = Object.entries(details[nm] || {});
   if (!ent.length) tags.append(el("span", "pill", "Resets intelligence toggles to safe defaults"));
   else {
    for (const [k, v] of ent.slice(0, 6)) tags.append(el("span", "pill mono", `${k}=${v}`));
    if (ent.length > 6) tags.append(el("span", "pill", `+${ent.length - 6} more`));
   }
   card.append(el("strong", "", titleCase(nm)), tags, btn("Apply Profile", async () => {
    if (S.settingsBusy) return;
    const unsaved = Object.keys(S.pending).length;
    const discard = unsaved ? ` This will discard ${unsaved} unsaved change(s) if the profile is applied successfully.` : "";
    if (await confirmDialog({ title: `Apply "${titleCase(nm)}"?`, body: "Updates profile-managed settings to this profile's tuned values." + discard, confirmText: "Apply" })) {
     await saveSettings("/api/settings/profile", { profile: nm }, `Applied ${titleCase(nm)}`);
    }
   }, "btn sm primary"));
   pg.append(card);
  }
  profHost.append(ph, pg);
  if (d.workflow_profiles) {
   const controls = el("div", "toolbar workflow-profile-tools");
   const name = el("input"); name.maxLength = 24;
   const picker = el("input"); picker.type = "file"; picker.accept = ".json,application/json";
   const changeProfiles = async (payload, message) => {
    if (S.settingsBusy) return;
    await req("/api/settings/workflow-profiles", payload);
    toast(message, "ok");
    await refresh();
   };
   controls.append(field("Workflow name", name), btn("Save current workflow", async () => {
    if (Object.keys(S.pending).length) throw new Error("Save your settings changes first.");
    await changeProfiles({action: "save", name: name.value.trim()}, "Workflow saved");
   }, "btn sm"), btn("Export workflows", () => {
    const blob = new Blob([JSON.stringify(d.workflow_profiles, null, 2)], {type: "application/json"});
    const path = URL.createObjectURL(blob), link = el("a");
    link.href = path; link.download = "workflow-profiles.json"; link.click();
    setTimeout(() => URL.revokeObjectURL(path), 1000);
   }, "btn sm"), field("Workflow JSON file", picker), btn("Import workflows", async () => {
    const file = picker.files[0];
    if (!file || file.size > 256 * 1024) throw new Error("Choose a workflow JSON file up to 256 KiB.");
    await changeProfiles({action: "import", profiles: JSON.parse(await file.text())}, "Workflows imported");
   }, "btn sm"));
   profHost.append(controls);
  }
 }
 const fHost = el("div"), uHost = el("div");
 const drawUnsaved = () => {
  syncCategoryBadges();
  const n = Object.keys(S.pending).length;
  if (S.settingsBusy) {
   const status = el("div", "unsaved-bar", "Saving settings…");
   status.setAttribute("role", "status");
   uHost.replaceChildren(status);
   return;
  }
  if (!n) { uHost.replaceChildren(); return; }
  const ub = el("div", "unsaved-bar"), acts = el("div", "cell-actions");
  acts.append(
   btn("Discard", () => { S.pending = {}; renderSettings(d); }, "btn sm ghost"),
   btn("Save Changes", async () => {
    const payload = { ...S.pending };
    await saveSettings("/api/settings", payload, `Saved ${Object.keys(payload).length} setting(s)`);
   }, "btn sm primary")
  );
  ub.append(el("strong", "", `${n} unsaved change${n === 1 ? "" : "s"}`), acts);
  uHost.replaceChildren(ub);
 };
 const drawFields = () => {
  const q = S.setSearch.trim().toLowerCase();
  const grp = groups.find((g) => g.id === S.setCat) || groups[0];
  // Search exactly what the user sees, as well as technical setting names
  // and category labels, so visible labels are not impossible to find.
  const keys = q ? Object.keys(vals).filter((k) => `${k} ${titleCase(k)} ${settingLabel(k)} ${categoryLabels.get(k) || ""}`.toLowerCase().includes(q)) : grp.keys;
  if (!keys.length) { fHost.replaceChildren(el("div", "empty-state", "No settings match your filter.")); return; }
  const list = el("div", "setting-list");
  for (const k of keys) {
   const orig = vals[k], isD = Object.prototype.hasOwnProperty.call(S.pending, k), cur = isD ? S.pending[k] : orig;
   const row = el("div", "setting-row" + (isD ? " dirty" : "")), info = el("div", "setting-info"), ctrl = el("div", "setting-ctrl");
   const lim = limits[k];
   const sourceLabel = PREVIEW_SOURCE_SETTINGS[k];
   const localSetting = DASHBOARD_PRIVACY_SETTINGS[k];
   const fieldId = "setting-" + encodeURIComponent(k);
   const label = el("label", "", settingLabel(k));
   label.setAttribute("for", fieldId);
   const help = localSetting || telegramVideoHelp[k]
    ? el("small", "", (localSetting || telegramVideoHelp[k])[1]) : sourceLabel
    ? el("small", "", "Defaults to the original. Uses the delivered video if the original is no longer available.")
    : k === "nsfw_visual_mode"
     ? el("small", "", "Requires Content Classifier Detect Only or Auto Tune. Balanced: 8 frames; Thorough: 16 with a higher-capacity model. Skips under memory or time pressure; media stays on this server.")
     : k === "studio_auto_sub_mode"
      ? el("small", "", "Opt-in offline English speech-to-text subtitles. Soft muxes SRT/mov_text without re-encoding video; Hard burns subtitles. Skips cleanly when memory, audio, or model is unavailable.")
      : k === "smart_auto_thumb_enabled"
       ? el("small", "", "Samples 5 frames across 15%–85% of duration and picks the sharpest, well-exposed frame as thumbnail. Skipped when a custom or per-job thumbnail is set.")
       : el("small", "mono", lim ? `${k} · range ${lim.min}–${lim.max}` : choices[k] ? `${k} · ${choices[k].join(" | ")}` : k);
   help.setAttribute("id", fieldId + "-help");
   info.append(label, help);
   const attachControl = control => {
    control.setAttribute("id", fieldId);
    control.setAttribute("aria-describedby", fieldId + "-help");
    ctrl.append(control);
   };
   if (k === "nsfw_visual_mode") info.append(nsfwRuntimeTestControls());
   const setV = (nv) => {
    if (S.settingsBusy) return;
    if (localSetting) {
     setDashboardPrivacy(k, nv);
     vals[k] = Boolean(nv);
     return;
    }
    const wasDirty = Object.prototype.hasOwnProperty.call(S.pending, k);
    if (nv === orig) delete S.pending[k]; else S.pending[k] = nv;
    const dirty = Object.prototype.hasOwnProperty.call(S.pending, k);
    if (wasDirty !== dirty) {
     row.className = "setting-row" + (dirty ? " dirty" : "");
     drawUnsaved();
    }
   };
   if (d.template_presets?.[k]) {
    const input = el("textarea"); input.value = String(cur ?? ""); input.rows = 3; input.maxLength = 2048;
    const preview = el("pre", "template-preview");
    preview.setAttribute("aria-live", "polite");
    let timer, requestId = 0;
    const update = () => {
     const id = ++requestId;
     clearTimeout(timer);
     timer = setTimeout(async () => {
      if (!input.isConnected) return;
      try {
       const result = await req("/api/settings/template-preview", {key: k, value: input.value});
       if (id === requestId && input.isConnected) preview.textContent = result.preview;
      } catch (err) {
       if (id === requestId && input.isConnected) preview.textContent = err.message;
      }
     }, 320);
    };
    const capture = () => { setV(input.value); update(); };
    input.addEventListener("input", capture);
    attachControl(input);
    const presets = el("div", "cell-actions");
    for (const [label, template] of Object.entries(d.template_presets[k])) {
     presets.append(btn(label, () => { input.value = template; capture(); }, "btn sm"));
    }
    ctrl.append(presets, preview);
    update();
   } else if (choices[k]) {
    const s = el("select");
    for (const o of choices[k]) {
     const label = k === "video_cover_mode" && o === "grid_4x4" ? "Original screenshot grid" : titleCase(o);
     s.add(new Option((sourceLabel && PREVIEW_SOURCE_OPTIONS[o]) || label, o));
    }
    s.value = String(cur); s.addEventListener("change", () => setV(s.value)); attachControl(s);
   } else if (typeof orig === "boolean") {
    const cb = el("input"); cb.type = "checkbox"; cb.checked = Boolean(cur);
    cb.addEventListener("change", () => setV(cb.checked)); attachControl(cb);
   } else if (typeof orig === "number") {
    const inp = el("input"); inp.type = "number"; inp.step = "any"; inp.value = String(cur);
    if (lim) { inp.min = String(k === "prefetch_max_ram_pct" ? 0 : lim.min); inp.max = String(lim.max); }
    const capture = () => {
     if (inp.value.trim() === "") { setV(""); return; }
     const p = Number(inp.value);
     setV(Number.isFinite(p) ? p : inp.value);
    };
    inp.addEventListener("input", capture);
    inp.addEventListener("change", capture);
    attachControl(inp);
   } else {
    const inp = el("input"); inp.type = "text"; inp.value = String(cur ?? "");
    const capture = () => setV(inp.value);
    inp.addEventListener("input", capture);
    inp.addEventListener("change", capture);
    attachControl(inp);
   }
   row.append(info, ctrl); list.append(row);
  }
  fHost.replaceChildren(list);
 };
 sr.addEventListener("input", () => {
  S.setSearch = sr.value;
  syncProfileVisibility();
  drawFields();
 });
 syncProfileVisibility();
 drawFields(); drawUnsaved();
 const root = $("view-root");
 const backup = d.config_backup ? btn("Configuration backup", openConfigBackup, "btn sm") : null;
 if (backup) bar.append(backup);
 root.replaceChildren(tabs, bar, profHost, fHost, uHost);
 if (focusCategory) categoryButtons.get(focusCategory)?.focus?.({ preventScroll: true });
 if (S.settingsBusy) {
  for (const control of root.querySelectorAll("button, input, select")) control.disabled = true;
 }
}

async function alertsHubPanel() {
 const card = el("div", "card");
 card.append(el("div", "card-label", "Alerts Hub"));
 const list = el("div", "alerts-list");
 try {
  const snap = await req("/api/alerts");
  const status = snap.enabled ? "Enabled" : "Disabled (enable alerts_hub_enabled)";
  card.append(el("p", "kpi-meta", status));
  for (const item of snap.items || []) {
   list.append(el("div", "alert-row", `${item.name} · ${item.channel} · ${(item.events || []).join(", ")}`));
  }
 } catch (e) {
  list.append(el("p", "kpi-meta", e.message || "Unavailable"));
 }
 card.append(list);
 return card;
}

async function apiKeysPanel() {
 const card = el("div", "card");
 card.append(el("div", "card-label", "Scoped API Keys & RBAC"));
 const list = el("div", "keys-list");
 try {
  const snap = await req("/api/keys");
  card.append(el("p", "kpi-meta", snap.enabled ? "RBAC enforced on scoped keys" : "Disabled (enable rbac_enabled)"));
  for (const item of snap.items || []) {
   const row = el("div", "key-row");
   const labelSpan = el("span", "", `${item.label} (${item.role})${item.revoked ? " [revoked]" : ""}`);
   row.append(labelSpan);
   if (!item.revoked) {
    const revokeBtn = btn("Revoke", async () => {
     if (!await confirmDialog({title:"Revoke API key?", body:`Requests using ${item.label} will lose access.`, confirmText:"Revoke", danger:true})) return;
     revokeBtn.disabled = true;
     try {
      await req("/api/keys/revoke", { id: item.id });
      item.revoked = true;
      labelSpan.textContent = `${item.label} (${item.role}) [revoked]`;
      revokeBtn.remove();
      toast("Key revoked", "ok");
     } catch (err) {
      revokeBtn.disabled = false;
      toast(err?.message || "Failed to revoke key", "err");
     }
    }, "btn xs");
    row.append(revokeBtn);
   }
   list.append(row);
  }
 } catch (e) {
  list.append(el("p", "kpi-meta", e.message || "Unavailable"));
 }
 card.append(list);
 return card;
}

export { sessions, restoreCard, latestSettingsData, nsfwRuntimeTest, nsfwRuntimeTestControls, renderSettings, alertsHubPanel, apiKeysPanel };
