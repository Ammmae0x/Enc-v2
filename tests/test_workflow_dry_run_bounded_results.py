"""Keep the report prefix bounded without changing full simulation counts."""

import gc
import tracemalloc

from bot.utils import workflow_engine


def _rules():
    condition = {"field": "height", "op": ">=", "value": 720}
    return [
        {"id": f"native-{i}", "condition": condition, "actions": [
            {"type": "select_preset", "params": {"preset": "balanced"}},
        ], "trigger": "on_probe"}
        for i in range(8)
    ] + [{
        "id": "legacy", "condition": condition, "trigger": "on_probe",
        "legacy_actions": {"preset": "balanced", "pri": 1, "target": "500M",
                           "tonemap": "off", "autocrop": True},
    }]


def _items(n):
    return [{"id": str(i), "name": f"neutral-{i}.mkv", "height": 1080 if i % 3 else 480,
             "explicit_fields": ["preset"] if i % 2 else []}
            for i in range(n)]


def test_dry_run_keeps_exact_first_200_matches_and_complete_count():
    items = _items(1331)
    rules = _rules()
    full = workflow_engine.dry_run(rules, items, trigger="on_probe")
    expected = [item for item in items if item["height"] >= 720]
    prefix = workflow_engine.dry_run(rules, expected[:200], trigger="on_probe")
    assert full == {
        "total_items": len(items), "matched_count": len(expected), "matches": prefix["matches"],
    }
    assert [r["id"] for r in full["matches"]] == [i["id"] for i in expected[:200]]
    assert full["matches"][0]["legacy_planned_actions"] == {
        "pri": 1, "target": "500M", "tonemap": "off", "autocrop": True,
    }


def test_dry_run_result_memory_does_not_scale_with_hidden_matches():
    rules = _rules()
    items = _items(6000)
    prefix = items[:400]

    def measure(rows):
        gc.collect()
        tracemalloc.start()
        try:
            result = workflow_engine.dry_run(rules, rows, trigger="on_probe")
            assert len(result["matches"]) == 200
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    small, large = measure(prefix), measure(items)
    # Both return the same 200 rows. Allow generous headroom for allocator
    # noise, while rejecting retention of thousands of invisible report rows.
    assert large <= small * 2 + 128 * 1024
