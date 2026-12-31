import { reqSnapshot } from "../api.js";
import { btn, el, fmtNum, kpiCard, makeTable, svg } from "../ui.js";

function throughputChart(rows) {
 const maximum = Math.max(1, ...rows.map(row => Math.max(row.jobs, row.failed)));
 const chart = svg("svg", {
  viewBox: "0 0 540 112", class: "ops-throughput", role: "img",
  "aria-label": "Daily completed and failed jobs",
 });
 const step = 540 / Math.max(1, rows.length);
 rows.forEach((row, index) => {
  for (const [series, count, offset] of [["completed", row.jobs, .08], ["failed", row.failed, .52]]) {
   const height = 100 * count / maximum;
   const bar = svg("rect", {
    x: (index + offset) * step, y: 105 - height, width: .4 * step,
    height, class: "ops-throughput-" + series,
   });
   const title = svg("title");
   title.textContent = `${row.date} · ${count} ${series}`;
   bar.append(title);
   chart.append(bar);
  }
 });
 const legend = el("div", "toolbar ops-analytics-legend");
 legend.append(el("span", "ops-completed-key", "Completed"), el("span", "ops-failed-key", "Failed"));
 const dates = el("div", "toolbar ops-analytics-dates");
 dates.append(el("span", "num", rows[0]?.date || ""), el("span", "num", rows.at(-1)?.date || ""));
 const figure = el("figure", "ops-throughput-figure");
 figure.append(chart, dates, legend);
 return figure;
}

function analyticsResults(data) {
 const result = el("div", "ops-analytics-results");
 const metrics = el("div", "kpi-grid");
 metrics.append(
  kpiCard("Net saved", fmtNum(data.saved_gib, " GiB", 2), "Daily history"),
  kpiCard("Average compression ratio", fmtNum(data.compression_ratio, "×", 2), `${data.ratio_samples} measured encodes`),
  kpiCard("Completed", String(data.completed), `${data.jobs_per_day} per day`),
  kpiCard("Failed", String(data.failed), "Retained failure records"),
 );
 const breakdown = el("div", "ops-analytics-breakdowns");
 for (const [label, rows] of [
  ["Presets", data.presets], ["Codecs", data.codecs], ["Source hosts", data.hosts],
  ["Failure categories", data.failure_categories],
 ]) {
  const section = el("section", "card");
  section.append(el("h3", "", label));
  if (rows.length) {
   section.append(makeTable(["Name", "Jobs"], rows.map(row => {
    const tr = el("tr");
    tr.append(el("td", "", row.label), el("td", "num", String(row.count)));
    return tr;
   })));
  } else section.append(el("p", "kpi-meta", "No records in this window"));
  breakdown.append(section);
 }
 result.append(metrics, throughputChart(data.daily), breakdown);
 return result;
}

function operationsAnalyticsCard() {
 const card = el("details", "card operations-analytics");
 const summary = el("summary", "", "Operations analytics");
 const controls = el("div", "toolbar ops-analytics-windows");
 controls.setAttribute("aria-label", "Analytics date window");
 const result = el("div");
 const status = el("p", "kpi-meta");
 status.setAttribute("role", "status");
 let selection = "7d";
 let controller;
 let loaded = false;
 const buttons = new Map();
 const load = async window => {
  selection = window;
  controller?.abort();
  const request = new AbortController();
  controller = request;
  for (const [value, button] of buttons) button.setAttribute("aria-pressed", String(window === value));
  status.textContent = "Loading analytics…";
  result.replaceChildren();
  try {
   const data = await reqSnapshot("/api/analytics?window=" + window, request.signal);
   if (request.signal.aborted || !card.isConnected) return;
   result.replaceChildren(analyticsResults(data));
   status.textContent = `Breakdowns cover ${data.detail_completed} retained completed jobs and recorded failures.`;
   loaded = true;
  } catch (error) {
   if (error?.name !== "AbortError") status.textContent = "Analytics unavailable. Select a window to retry.";
  }
 };
 for (const window of ["7d", "30d", "90d"]) {
  const option = btn(window, () => load(window), "btn subtab");
  option.setAttribute("aria-pressed", String(window === selection));
  buttons.set(window, option);
  controls.append(option);
 }
 card.addEventListener("toggle", () => {
  if (card.open) {
   if (!loaded) load(selection);
  } else {
   controller?.abort();
   loaded = false;
  }
 });
 card.append(summary, controls, status, result);
 return card;
}

export { operationsAnalyticsCard };
