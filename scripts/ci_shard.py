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


def load_timing_plan(path: Path) -> tuple[dict[str, Any], float]:
    """Load advisory timings and the fixed work already assigned to shard 1."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, 0.0
    if not isinstance(payload, dict):
        return {}, 0.0
    modules = payload.get("modules")
    overhead = payload.get("first_shard_overhead_seconds", 0.0)
    if type(overhead) not in (int, float):
        overhead = 0.0
    try:
        overhead = float(overhead)
    except (ValueError, OverflowError):
        overhead = 0.0
    if not math.isfinite(overhead) or overhead < 0:
        overhead = 0.0
    return modules if isinstance(modules, dict) else {}, overhead


def load_timings(path: Path) -> dict[str, Any]:
    """Retain the original modules-only timing reader for callers."""
    return load_timing_plan(path)[0]


def partition_modules(
    nodeids: list[str], shard_count: int, timings: dict[str, Any] | None = None,
    *, first_shard_overhead: float = 0.0,
) -> list[set[str]]:
    """Greedily balance predicted runtime without splitting modules or changing coverage."""
    counts = Counter(nodeid.split("::", 1)[0] for nodeid in nodeids)
    return partition_counts(counts, shard_count, timings, first_shard_overhead=first_shard_overhead)


def partition_counts(
    counts: Counter[str], shard_count: int, timings: dict[str, Any] | None = None,
    *, first_shard_overhead: float = 0.0, second_shard_overhead: float = 0.0,
    first_runner_workers: int = 2, fixed_overheads: dict[int, float] | None = None,
) -> list[set[str]]:
    if shard_count < 1:
        raise ValueError("shard count must be positive")
    weights = module_costs(counts, timings)
    groups: list[set[str]] = [set() for _ in range(shard_count)]
    loads = [0.0] * shard_count
    # Shard 1 also runs the separate strict dashboard suite. Account for
    # that existing fixed work without changing any test's assignment rules.
    loads[0] = first_shard_overhead
    for i in range(1, min(shard_count, first_runner_workers)):
        loads[i] = second_shard_overhead
    if fixed_overheads is not None:
        loads = [fixed_overheads.get(i, 0.0) for i in range(shard_count)]
    test_counts = [0] * shard_count
    for module in sorted(counts, key=lambda name: (-weights[name], -counts[name], name)):
        idx = min(range(shard_count), key=lambda i: (loads[i], test_counts[i], i))
        groups[idx].add(module)
        loads[idx] += weights[module]
        test_counts[idx] += counts[module]
    # With more local workers, the first partition's fixed full-discovery
    # cost can exceed the target load before it gets any modules. Reassign
    # a small measured module from a populated partition so pytest still
    # performs the full audit AND executes tests instead of exiting empty.
    if len(counts) >= shard_count:
        known = {m for m, v in (timings or {}).items()
                 if isinstance(v, dict) and type(v.get("tests")) is int and v["tests"] > 0}
        for i, group in enumerate(groups):
            if group:
                continue
            donor = max((j for j, g in enumerate(groups) if len(g) > 1),
                        key=lambda j: (loads[j], test_counts[j], -j))
            module = min(groups[donor], key=lambda m: (m not in known, weights[m], counts[m], m))
            groups[donor].remove(module)
            group.add(module)
            loads[donor] -= weights[module]
            loads[i] += weights[module]
            test_counts[donor] -= counts[module]
            test_counts[i] += counts[module]
    return groups


def fixed_runner_overheads(local_workers: int, strict_host: int, strict_seconds: float,
                           audit_seconds: float) -> dict[int, float]:
    """Reserve collector and strict-suite costs on the actual hosted runners."""
    offsets = {0: max(0.0, audit_seconds)}
    for i in range((strict_host - 1) * local_workers, strict_host * local_workers):
        offsets[i] = offsets.get(i, 0.0) + strict_seconds
    return offsets


def discover_file_counts(root: Path, timings: dict[str, Any]) -> Counter[str]:
    """Discover default pytest module names, including new unmeasured files."""
    modules = set()
    for pattern in ("test_*.py", "*_test.py"):
        for file in (root / "tests").rglob(pattern):
            if file.is_file():
                modules.add(file.relative_to(root).as_posix())
    known_counts = [
        v["tests"] for v in timings.values()
        if isinstance(v, dict) and type(v.get("tests")) is int and v["tests"] > 0
    ]
    fallback = max(1, int(median(known_counts))) if known_counts else 1
    counts = Counter()
    for module in modules:
        actual = timings.get(module)
        count = actual.get("tests") if isinstance(actual, dict) else None
        counts[module] = count if type(count) is int and count > 0 else fallback
    return counts


class ShardPlugin:
    def __init__(
        self, shard_index: int, shard_count: int, timings: dict[str, Any] | None = None,
        report_timing: bool = False, *, first_shard_overhead: float = 0.0,
        file_groups: list[set[str]] | None = None, root: Path | None = None,
        fixed_overheads: dict[int, float] | None = None,
    ):
        if not 1 <= shard_index <= shard_count:
            raise ValueError("shard index must be between 1 and shard count")
        self.index = shard_index
        self.count = shard_count
        self.timings = timings or {}
        self.report_timing = report_timing
        self.first_shard_overhead = first_shard_overhead
        self.fixed_overheads = fixed_overheads
        self.durations = defaultdict(float)
        self.executed = Counter()
        self.file_groups = file_groups
        self.root = root
        self.planned_modules = set().union(*file_groups) if file_groups else set()

    def pytest_ignore_collect(self, collection_path, config):
        # Shard 1 always performs the full discovery audit. Other shards
        # let pytest discover as usual except for known, assigned-elsewhere
        # module files. Unexpected collectors are never silently ignored.
        if self.file_groups is None or self.index == 1 or self.root is None:
            return None
        try:
            module = collection_path.relative_to(self.root).as_posix()
        except ValueError:
            return None
        if module in self.planned_modules and module not in self.file_groups[self.index - 1]:
            return True
        return None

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
        if self.file_groups is None:
            selected_modules = partition_modules(
                nodeids, self.count, self.timings, first_shard_overhead=self.first_shard_overhead,
            )[self.index - 1]
        else:
            actual = {nodeid.split("::", 1)[0] for nodeid in nodeids}
            if not actual <= self.planned_modules:
                pytest.exit("CI discovery audit found a module outside the shard plan", returncode=2)
            selected_modules = self.file_groups[self.index - 1]
        weights = module_costs(Counter(nodeid.split("::", 1)[0] for nodeid in nodeids), self.timings)
        selected, deselected = [], []
        for item in items:
            target = selected if item.nodeid.split("::", 1)[0] in selected_modules else deselected
            target.append(item)
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if reporter:
            collection_kind = "scoped" if self.file_groups is not None and self.index != 1 else "full"
            reporter.write_line(
                f"CI shard {self.index}/{self.count}: {len(selected)} selected tests "
                f"from {len(selected_modules)} modules ({len(selected) + len(deselected)} {collection_kind} collection)"
            )
            if self.timings or self.first_shard_overhead or self.fixed_overheads:
                overhead = (self.fixed_overheads.get(self.index - 1, 0.0) if self.fixed_overheads is not None
                            else self.first_shard_overhead if self.index == 1 else 0.0)
                reporter.write_line(
                    f"Estimated measured-runtime load: {sum(weights.get(m, 0.0) for m in selected_modules) + overhead:.1f}s"
                )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--timings", type=Path, default=Path(__file__).with_name("ci_shard_timings.json"))
    parser.add_argument("--report-timing", action="store_true")
    parser.add_argument("--preselect-files", action="store_true", help="Skip known files assigned to other shards, with full discovery audit on shard 1")
    parser.add_argument("--collection-audit-overhead", type=float, default=10.0)
    parser.add_argument("--paired-local-workers", action="store_true",
                        help="Legacy alias for --local-worker-count 2")
    parser.add_argument("--local-worker-count", type=int, choices=(1, 2, 3, 4), default=1,
                        help="Local partitions per hosted runner")
    parser.add_argument("--strict-host-shard", type=int, default=1,
                        help="Hosted runner assigned the separate strict suite")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not 1 <= args.index <= args.count:
        parser.error("--index must be between 1 and --count")
    pytest_args = args.pytest_args
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]
    timings, overhead = load_timing_plan(args.timings)
    root = Path.cwd()
    file_groups = None
    fixed_overheads = None
    local_workers = max(args.local_worker_count, 2 if args.paired_local_workers else 1)
    if local_workers > 1 and (not args.preselect_files or args.count % local_workers):
        parser.error("Local workers require --preselect-files and an evenly divisible partition count")
    if not 1 <= args.strict_host_shard <= args.count // local_workers:
        parser.error("Strict hosted runner index out of range")
    if args.strict_host_shard != 1 and not args.preselect_files:
        parser.error("Moving the strict suite requires --preselect-files")
    if args.preselect_files:
        counts = discover_file_counts(root, timings)
        if counts:
            fixed_overheads = fixed_runner_overheads(local_workers, args.strict_host_shard, overhead,
                                                     args.collection_audit_overhead)
            file_groups = partition_counts(counts, args.count, timings, fixed_overheads=fixed_overheads)
    plugin = ShardPlugin(
        args.index, args.count, timings, args.report_timing, first_shard_overhead=overhead,
        file_groups=file_groups, root=root, fixed_overheads=fixed_overheads,
    )
    return int(pytest.main(pytest_args, plugins=[plugin]))


if __name__ == "__main__":
    raise SystemExit(main())
