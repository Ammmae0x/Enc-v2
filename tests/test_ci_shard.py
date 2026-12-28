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


def test_first_shard_overhead_balanced_without_losing_modules():
    from scripts.ci_shard import module_costs

    nodeids = [f"tests/test_{i:02d}.py::test_case" for i in range(21)]
    timings = {nodeid.split("::")[0]: {"tests": 1, "seconds": 2.0} for nodeid in nodeids}
    counts = Counter(nodeid.split("::")[0] for nodeid in nodeids)
    weights = module_costs(counts, timings)
    unbalanced = partition_modules(nodeids, 7, timings)
    balanced = partition_modules(nodeids, 7, timings, first_shard_overhead=6.0)
    loads = lambda groups: [sum(weights[m] for m in group) + (6.0 if i == 0 else 0.0)
                            for i, group in enumerate(groups)]
    assert max(loads(balanced)) < max(loads(unbalanced))
    assert balanced == partition_modules(nodeids[::-1], 7, timings, first_shard_overhead=6.0)
    assert Counter(m for group in balanced for m in group) == Counter(counts.keys())


@pytest.mark.parametrize("invalid", [None, True, -1, float("nan"), float("inf"), "6", 10**400])
def test_invalid_first_shard_overhead_falls_back(tmp_path, invalid):
    import json

    from scripts.ci_shard import load_timing_plan

    p = tmp_path / "timings.json"
    modules = {"a.py": {"tests": 1, "seconds": 0.5}}
    p.write_text(json.dumps({"modules": modules, "first_shard_overhead_seconds": invalid}), encoding="utf-8")
    assert load_timing_plan(p) == (modules, 0.0)


def test_first_shard_overhead_loaded_from_timing_plan(tmp_path):
    import json

    from scripts.ci_shard import load_timing_plan, load_timings

    p = tmp_path / "timings.json"
    modules = {"a.py": {"tests": 1, "seconds": 0.5}}
    p.write_text(json.dumps({"modules": modules, "first_shard_overhead_seconds": 6}), encoding="utf-8")
    assert load_timing_plan(p) == (modules, 6.0)
    assert load_timings(p) == modules


def test_discover_file_counts_includes_new_and_nested_modules(tmp_path):
    from scripts.ci_shard import discover_file_counts, partition_counts

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "nested").mkdir()
    (tests / "test_known.py").touch()
    (tests / "nested" / "test_new.py").touch()
    (tests / "another_test.py").touch()
    (tests / "helper.py").touch()
    timing = {"tests/test_known.py": {"tests": 3, "seconds": 0.5}, "tests/test_removed.py": {"tests": 10, "seconds": 1}}
    counts = discover_file_counts(tmp_path, timing)
    assert set(counts) == {"tests/test_known.py", "tests/nested/test_new.py", "tests/another_test.py"}
    assert counts["tests/test_known.py"] == 3
    groups = partition_counts(counts, 7, timing, first_shard_overhead=10)
    assert Counter(m for group in groups for m in group) == Counter(counts.keys())


def test_scoped_collection_keeps_unknown_paths_for_full_audit(tmp_path):
    groups = [{"tests/test_first.py"}, {"tests/test_second.py"}]
    full = ShardPlugin(1, 2, file_groups=groups, root=tmp_path)
    scoped = ShardPlugin(2, 2, file_groups=groups, root=tmp_path)
    assert full.pytest_ignore_collect(tmp_path / "tests/test_second.py", None) is None
    assert scoped.pytest_ignore_collect(tmp_path / "tests/test_first.py", None) is True
    assert scoped.pytest_ignore_collect(tmp_path / "tests/test_second.py", None) is None
    assert scoped.pytest_ignore_collect(tmp_path / "tests/test_unplanned.py", None) is None
    assert scoped.pytest_ignore_collect(tmp_path / "tests", None) is None


def test_full_discovery_audit_fails_closed_on_unplanned_collected_module(tmp_path):
    from types import SimpleNamespace

    plugin = ShardPlugin(1, 2, file_groups=[{"tests/test_known.py"}, set()], root=tmp_path)
    items = [SimpleNamespace(nodeid="tests/test_unplanned.py::test_case")]
    with pytest.raises(pytest.exit.Exception, match="outside the shard plan"):
        plugin.pytest_collection_modifyitems(None, items)


def test_paired_runner_accounts_for_strict_suite_on_both_partitions():
    from scripts.ci_shard import module_costs, partition_counts

    counts = Counter({f"tests/test_{i:02d}.py": 1 for i in range(140)})
    timings = {m: {"tests": 1, "seconds": 2.0} for m in counts}
    weights = module_costs(counts, timings)
    old = partition_counts(counts, 14, timings, first_shard_overhead=19)
    new = partition_counts(counts, 14, timings, first_shard_overhead=19, second_shard_overhead=7.5)

    def actual_peak(groups):
        return max(sum(weights[m] for m in group) + (19 if i == 0 else 7.5 if i == 1 else 0)
                   for i, group in enumerate(groups))

    assert actual_peak(new) < actual_peak(old)
    assert Counter(m for group in new for m in group) == Counter(counts.keys())
    assert new == partition_counts(Counter(dict(reversed(list(counts.items())))), 14, timings,
                                   first_shard_overhead=19, second_shard_overhead=7.5)



def test_four_partitions_with_large_fixed_audit_work_all_run_nonempty():
    from scripts.ci_shard import partition_counts

    counts = Counter({f"tests/test_{i:03d}.py": 1 for i in range(112)})
    timings = {m: {"tests": 1, "seconds": 0.5} for m in counts}
    groups = partition_counts(counts, 28, timings, first_shard_overhead=20,
                             second_shard_overhead=8, first_runner_workers=4)
    assert len(groups) == 28 and all(groups)
    assert Counter(m for group in groups for m in group) == Counter(counts.keys())
    assert groups == partition_counts(Counter(dict(reversed(list(counts.items())))), 28, timings,
                                      first_shard_overhead=20, second_shard_overhead=8, first_runner_workers=4)



def test_strict_suite_and_full_collection_can_use_separate_hosted_runners():
    from scripts.ci_shard import fixed_runner_overheads, partition_counts

    counts = Counter({f"tests/test_{i:03d}.py": 1 for i in range(700)})
    timings = {m: {"tests": 1, "seconds": 0.4} for m in counts}
    same_host = fixed_runner_overheads(4, 1, 7.5, 11.5)
    separate = fixed_runner_overheads(4, 2, 7.5, 11.5)
    assert same_host == {0: 19.0, 1: 7.5, 2: 7.5, 3: 7.5}
    assert separate == {0: 11.5, 4: 7.5, 5: 7.5, 6: 7.5, 7: 7.5}
    old = partition_counts(counts, 28, timings, fixed_overheads=same_host)
    new = partition_counts(counts, 28, timings, fixed_overheads=separate)
    assert all(new) and all(old)
    assert Counter(m for g in new for m in g) == Counter(counts.keys())
    peak = lambda g, offsets: max(len(group) * 0.4 + offsets.get(i, 0) for i, group in enumerate(g))
    assert peak(new, separate) < peak(old, same_host)



def test_reported_estimate_includes_only_the_correct_partition_overhead():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from scripts.ci_shard import fixed_runner_overheads

    module = "tests/test_example.py"
    reporter = MagicMock()
    config = SimpleNamespace(hook=MagicMock(), pluginmanager=MagicMock())
    config.pluginmanager.get_plugin.return_value = reporter
    groups = [set() for _ in range(8)]
    groups[4] = {module}
    plugin = ShardPlugin(5, 8, {module: {"tests": 1, "seconds": 2.0}},
                         file_groups=groups,
                         fixed_overheads=fixed_runner_overheads(4, 2, 7.5, 11.5))
    plugin.pytest_collection_modifyitems(config, [SimpleNamespace(nodeid=module + "::test_a")])
    reporter.write_line.assert_any_call("Estimated measured-runtime load: 9.5s")
