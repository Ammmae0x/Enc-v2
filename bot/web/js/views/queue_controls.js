import { mutate, req } from "../api.js";
import { refresh } from "../router.js";
import { DASHBOARD_PRIVACY, S } from "../store.js";
import { btn, confirmDialog, el, toast } from "../ui.js";

function queueFilters() {
 return {q: S.qSearch.trim().slice(0, 256), status: S.qStage || "all",
  host: S.qHost || "", preset: S.qPreset || "", priority: S.qPriority || ""};
}

function queueUrl() {
 const size = ["100", "250"].includes(S.qPageSize) ? Number(S.qPageSize)
  : window.matchMedia?.("(max-width: 680px)").matches ? 30 : 50;
 const query = new URLSearchParams({page: S.qPage || 1, page_size: size});
 for (const [key, value] of Object.entries(queueFilters())) if (value && value !== "all") query.set(key, value);
 if (S.qJump) query.set("anchor", S.qJump);
 else if (S.qAnchor && S.qPage > 1) query.set("anchor", S.qAnchor);
 return "/api/queue?" + query;
}

const selected = new Set();
function selectionBox(it, toolbar) {
 const box = el("input", "select-job");
 box.type = "checkbox";
 box.setAttribute("aria-label", "Select job " + it.position);
 box.checked = selected.has(it.id);
 box.onchange = () => {
  if (box.checked && selected.size >= 500) {
   box.checked = false;
   return toast("Select up to 500 jobs or use all matches", "warn");
  }
  if (box.checked) selected.add(it.id); else selected.delete(it.id);
  toolbar.updateSelection();
 };
 return box;
}

function queueControls(toolbar, d) {
 const visible = new Set(d.items.filter(it => !it.active || it.stage === "paused").map(it => it.id));
 const complete = d.items.length === d.queue_total;
 for (const it of d.items) if (!visible.has(it.id)) selected.delete(it.id);
 if (complete) for (const id of selected) if (!visible.has(id)) selected.delete(id);
 toolbar.data = d;
 if (!toolbar.controls) {
  const group = toolbar.controls = el("div", "queue-controls");
  toolbar.bar.append(group);
  const select = (title, options, callback) => {
   const field = el("select", "queue-layout");
   field.setAttribute("aria-label", title);
   for (const [v, name] of options) field.add(new Option(name, v));
   field.onchange = () => callback(field.value);
   group.append(field);
   return field;
  };
  const filter = key => value => {
   S[key] = value; S.qPage = 1; toolbar.draw();
  };
  toolbar.scheduler = select("Scheduler", [["fifo","FIFO"],["sjf","SJF"],["smart_hybrid","Smart Hybrid"]], async value => {
   toolbar.scheduler.disabled = true;
   try { await mutate("/api/settings", {queue_scheduler: value}, "Scheduler updated"); }
   catch (e) { toast(e.message, "err"); toolbar.scheduler.value = toolbar.data.scheduler; }
   finally { toolbar.scheduler.disabled = false; }
  });
  toolbar.host = select("Filter by host", [], filter("qHost"));
  toolbar.preset = select("Filter by preset", [], filter("qPreset"));
  select("Filter by priority", [["","All priorities"],["2","High"],["1","Normal"],["0","Low"]], filter("qPriority")).value = S.qPriority || "";
  const action = select("Bulk action", [["top","Move to front"],["pri-high","High priority"],["pri-normal","Normal priority"],
    ["pri-low","Low priority"],["pause","Pause jobs"],["resume","Resume jobs"],["dedup","Remove duplicates"],
    ["retry_transient","Retry failed transfers"]], () => toolbar.updateSelection());
  const review = btn("Review", async () => {
   const actionLabel = action.selectedOptions[0].text;
   const [op, priority] = action.value.split("-");
   const retry = op === "retry_transient";
   const filters = queueFilters();
   if (retry) delete filters.status;
   const payload = {action: op, revision: toolbar.data.revision, filters, priority};
   if (selected.size && !retry) { payload.ids = Array.from(selected); payload.filters = {}; }
   action.disabled = true;
   try {
    const summary = await req("/api/queue/bulk", payload);
    if (!summary.count) return toast("No eligible jobs", "warn");
    if (!await confirmDialog({title: actionLabel, body: "Apply to " + summary.count +
      (retry ? " matching transient failures?" : payload.ids ? " selected pending jobs?" : " matching pending jobs across all pages?"),
      danger: op === "dedup", confirmText: "Apply"})) return;
    await mutate("/api/queue/bulk", {review: summary.review}, "Queue updated");
   } finally {
    action.disabled = false;
   }
  }, "btn sm primary");
  const clear = btn("Clear selection", () => {
   selected.clear();
   for (const box of document.querySelectorAll(".select-job")) box.checked = false;
   toolbar.updateSelection();
  }, "btn sm");
  toolbar.updateSelection = () => {
   review.textContent = action.value === "retry_transient" ? "Review failures" : selected.size ? "Review " + selected.size + " selected" : "Review all matches";
   clear.hidden = !selected.size;
  };
  group.append(review, clear);
 }
 toolbar.host.hidden = DASHBOARD_PRIVACY.dashboard_hide_filenames || DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges;
 toolbar.updateSelection();
 toolbar.scheduler.value = d.scheduler;
 for (const [node, label, values, current] of [[toolbar.host,"All hosts",d.hosts,S.qHost],[toolbar.preset,"All presets",["default",...d.presets],S.qPreset]]) {
  const choices = [...new Set([...(values || []),current].filter(Boolean))];
  const key = JSON.stringify(choices);
  if (node.dataset.key !== key) {
   node.replaceChildren(new Option(label, ""), ...choices.map(v => new Option(v,v)));
   node.value = current || "";
   node.dataset.key = key;
  }
 }
 toolbar.draw = () => { S.qAnchor = ""; return refresh(); };
}
export { queueUrl, queueControls, selectionBox };
