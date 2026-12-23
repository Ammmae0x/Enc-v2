"""Run one deterministic, module-preserving shard of the repository test suite."""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from typing import Any

import pytest


def module_costs(counts: Counter[str], timings: dict[str, Any] | None = None) -> dict[str, float]:
    """Estimate elapsed time per module, scaling old measurements to the current collection."""
    seconds_per_test = {}
    for module, value in (timings or {}).items():
        if not isinstance(value, dict) or type(value.get("tests")) is not int or value["tests"] <= 0:
            continue
        raw_seconds = value.get("seconds")
        if type(raw_seconds) not in (int, float):
            continue
        try:
            seconds = float(raw_seconds)
        except (ValueError, OverflowError):
            continue
        if not math.isfinite(seconds) or seconds <= 0:
            continue
        seconds_per_test[module] = max(0.001, seconds / value["tests"])
    fallback = median(seconds_per_test.values()) if seconds_per_test else 1.0
    return {module: count * seconds_per_test.get(module, fallback) for module, count in counts.items()}


def load_timings(path: Path) -> dict[str, Any]:
    """Timing data is advisory; missing or malformed estimates fall back to count balancing."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    modules = payload.get("modules") if isinstance(payload, dict) else None
    return modules if isinstance(modules, dict) else {}


def partition_modules(
    nodeids: list[str], shard_count: int, timings: dict[str, Any] | None = None,
) -> list[set[str]]:
    """Greedily balance predicted runtime without splitting modules or changing coverage."""
    if shard_count < 1:
        raise ValueError("shard count must be positive")
    counts = Counter(nodeid.split("::", 1)[0] for nodeid in nodeids)
    weights = module_costs(counts, timings)
    groups: list[set[str]] = [set() for _ in range(shard_count)]
    loads = [0.0] * shard_count
    test_counts = [0] * shard_count
    for module in sorted(counts, key=lambda name: (-weights[name], -counts[name], name)):
        idx = min(range(shard_count), key=lambda i: (loads[i], test_counts[i], i))
        groups[idx].add(module)
        loads[idx] += weights[module]
        test_counts[idx] += counts[module]
    return groups


class ShardPlugin:
    def __init__(
        self, shard_index: int, shard_count: int, timings: dict[str, Any] | None = None,
        report_timing: bool = False,
    ):
        if not 1 <= shard_index <= shard_count:
            raise ValueError("shard index must be between 1 and shard count")
        self.index = shard_index
        self.count = shard_count
        self.timings = timings or {}
        self.report_timing = report_timing
        self.durations = defaultdict(float)
        self.executed = Counter()

    def pytest_runtest_logreport(self, report):
        if self.report_timing:
            module = report.nodeid.split("::", 1)[0]
            self.durations[module] += report.duration
            if report.when == "setup":
                self.executed[module] += 1

    def pytest_terminal_summary(self, terminalreporter):
        if self.report_timing:
            for module, seconds in sorted(self.durations.items()):
                if self.executed[module]:
                    terminalreporter.write_line("CI module timing: " + json.dumps({
                        "module": module, "tests": self.executed[module], "seconds": round(seconds, 3),
                    }, sort_keys=True))

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        # Respect normal pytest.ini selection (including slow/integration
        # markers) before splitting. Keep the collected order within a shard.
        nodeids = [item.nodeid for item in items]
        selected_modules = partition_modules(nodeids, self.count, self.timings)[self.index - 1]
        weights = module_costs(Counter(nodeid.split("::", 1)[0] for nodeid in nodeids), self.timings)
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
            if self.timings:
                reporter.write_line(f"Estimated measured-runtime load: {sum(weights[m] for m in selected_modules):.1f}s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--timings", type=Path, default=Path(__file__).with_name("ci_shard_timings.json"))
    parser.add_argument("--report-timing", action="store_true")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not 1 <= args.index <= args.count:
        parser.error("--index must be between 1 and --count")
    pytest_args = args.pytest_args
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]
    plugin = ShardPlugin(args.index, args.count, load_timings(args.timings), args.report_timing)
    return int(pytest.main(pytest_args, plugins=[plugin]))


if __name__ == "__main__":
    raise SystemExit(main())
