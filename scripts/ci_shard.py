"""Run one deterministic, module-preserving shard of the repository test suite."""
from __future__ import annotations

import argparse
from collections import Counter

import pytest


def partition_modules(nodeids: list[str], shard_count: int) -> list[set[str]]:
    """Greedily balance collected test counts, without splitting test modules."""
    if shard_count < 1:
        raise ValueError("shard count must be positive")
    counts = Counter(nodeid.split("::", 1)[0] for nodeid in nodeids)
    groups: list[set[str]] = [set() for _ in range(shard_count)]
    loads = [0] * shard_count
    for module, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
        idx = min(range(shard_count), key=lambda i: (loads[i], i))
        groups[idx].add(module)
        loads[idx] += count
    return groups


class ShardPlugin:
    def __init__(self, shard_index: int, shard_count: int):
        if not 1 <= shard_index <= shard_count:
            raise ValueError("shard index must be between 1 and shard count")
        self.index = shard_index
        self.count = shard_count

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        # Respect normal pytest.ini selection (including slow/integration
        # markers) before splitting. Keep the collected order within a shard.
        selected_modules = partition_modules(
            [item.nodeid for item in items], self.count
        )[self.index - 1]
        selected, deselected = [], []
        for item in items:
            target = selected if item.nodeid.split("::", 1)[0] in selected_modules else deselected
            target.append(item)
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if reporter:
            reporter.write_line(
                f"CI shard {self.index}/{self.count}: {len(selected)} selected tests "
                f"from {len(selected_modules)} modules ({len(selected) + len(deselected)} total)"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not 1 <= args.index <= args.count:
        parser.error("--index must be between 1 and --count")
    pytest_args = args.pytest_args
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]
    return int(pytest.main(pytest_args, plugins=[ShardPlugin(args.index, args.count)]))


if __name__ == "__main__":
    raise SystemExit(main())
