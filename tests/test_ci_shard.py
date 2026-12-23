"""The CI matrix must cover every collected module exactly once."""

from collections import Counter

import pytest

from scripts.ci_shard import ShardPlugin, partition_modules


def test_shards_are_disjoint_complete_and_deterministic():
    nodeids = [
        f"tests/test_{module:02d}.py::test_{case:03d}"
        for module in range(45)
        for case in range(1 + module % 7)
    ]
    shards = partition_modules(nodeids, 7)
    assert shards == partition_modules(list(reversed(nodeids)), 7)
    selected = Counter(module for group in shards for module in group)
    assert set(selected) == {nodeid.split("::", 1)[0] for nodeid in nodeids}
    assert all(count == 1 for count in selected.values())
    counts = Counter(nodeid.split("::", 1)[0] for nodeid in nodeids)
    loads = [sum(counts[module] for module in group) for group in shards]
    assert max(loads) - min(loads) <= max(counts.values())


def test_invalid_shard_index_rejected():
    with pytest.raises(ValueError):
        ShardPlugin(0, 7)
    with pytest.raises(ValueError):
        ShardPlugin(8, 7)
    with pytest.raises(ValueError):
        partition_modules([], 0)


def test_runtime_weighting_balances_slow_modules_without_losing_tests():
    from scripts.ci_shard import module_costs

    counts = Counter({f"tests/test_{i:02d}.py": 10 for i in range(21)})
    nodeids = [f"{module}::test_{i}" for module, count in counts.items() for i in range(count)]
    timings = {
        module: {"tests": 10, "seconds": seconds}
        for module, seconds in zip(counts, [70, 60, 45, 40, 30, 20, 15] + [2] * 14)
    }
    counts_only = partition_modules(nodeids, 7)
    weighted = partition_modules(nodeids, 7, timings)
    weights = module_costs(counts, timings)
    loads = lambda groups: [sum(weights[m] for m in group) for group in groups]
    assert max(loads(weighted)) < max(loads(counts_only))
    assert weighted == partition_modules(nodeids[::-1], 7, timings)
    assert Counter(module for group in weighted for module in group) == Counter(counts.keys())


def test_timing_estimates_scale_for_new_tests_and_invalid_data(tmp_path):
    from scripts.ci_shard import load_timings, module_costs

    counts = Counter({"a.py": 20, "b.py": 5, "new.py": 8})
    timings = {"a.py": {"tests": 10, "seconds": 30},
               "b.py": {"tests": 0, "seconds": 9},
               "invalid.py": {"tests": 1, "seconds": float("nan")},
               "overflow.py": {"tests": 1, "seconds": 10**400}}
    assert module_costs(counts, timings) == {"a.py": 60.0, "b.py": 15.0, "new.py": 24.0}
    path = tmp_path / "timings.json"
    assert load_timings(path) == {}
    path.write_text("not JSON", encoding="utf-8")
    assert load_timings(path) == {}
