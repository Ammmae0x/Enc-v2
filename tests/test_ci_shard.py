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
    shards = partition_modules(nodeids, 20)
    assert shards == partition_modules(list(reversed(nodeids)), 20)
    selected = Counter(module for group in shards for module in group)
    assert set(selected) == {nodeid.split("::", 1)[0] for nodeid in nodeids}
    assert all(count == 1 for count in selected.values())
    counts = Counter(nodeid.split("::", 1)[0] for nodeid in nodeids)
    loads = [sum(counts[module] for module in group) for group in shards]
    assert max(loads) - min(loads) <= max(counts.values())


def test_invalid_shard_index_rejected():
    with pytest.raises(ValueError):
        ShardPlugin(0, 20)
    with pytest.raises(ValueError):
        ShardPlugin(21, 20)
    with pytest.raises(ValueError):
        partition_modules([], 0)
