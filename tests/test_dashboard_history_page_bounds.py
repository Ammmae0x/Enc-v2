"""A dashboard on a page removed by history retention keeps showing results."""

from bot.config import _bot
from bot.web.ops import history_snapshot


def test_history_snapshot_clamps_page_after_history_shrinks(monkeypatch):
    records = [
        {"name": f"Completed {i:02d}.mkv", "timestamp": 1_800_000_000 + i}
        for i in range(51)
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": records})
    query = {"page": "2"}
    before = history_snapshot(query, ("name",))
    assert before["page"] == 2 and len(before["items"]) == 1

    records.pop(0)
    after = history_snapshot(query, ("name",))
    assert after["page"] == 1 and len(after["items"]) == 50

    records.clear()
    empty = history_snapshot(query, ("name",))
    assert empty["page"] == 1 and empty["items"] == []


def test_dashboard_previous_uses_the_server_clamped_page():
    import shutil
    import subprocess
    from pathlib import Path

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is not installed")

    subprocess.run(
        [node, "-e", """
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const app = require("./tests/dashboard_source.cjs").readDashboardSource("bot/web/app.js");
const noop = () => {};
const el = () => ({dataset: {}, add: noop, append: noop, setAttribute: noop,
                   addEventListener: noop, replaceChildren: noop, querySelector: () => null});
const buttons = {};
const S = {hist: {page: 3, q: "", sort: "newest"}};
const context = {
  S, el, $: el, kpiCard: el, fmtBytes: noop, svgDailyChart: el,
  Option: function () {}, historyQueryParams: () => new URLSearchParams(),
  btn: (name, action) => { buttons[name] = action; return el(); },
  refresh: noop,
};
vm.runInNewContext(
  app.slice(app.indexOf("const HISTORY_THUMB_TILES"), app.indexOf("function historyThumb")) +
  app.slice(app.indexOf("const HISTORY_TABLE_SIGNATURES"), app.indexOf("function renderQuarantine")),
  context,
);
context.renderHistory({page: 2, total: 80, items: []});
assert.equal(S.hist.page, 2);
buttons.Previous();
assert.equal(S.hist.page, 1);
"""],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=10,
    )
