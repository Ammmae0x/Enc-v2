"""Run bounded isolated local test partitions within one hosted CI job.

Each worker gets an independent local clone with fresh Git configuration,
no remotes or checkout credentials, and no generated state. Each worker uses its own cwd and the same test interpreter.
The existing shard collector remains the authority for test selection.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import BinaryIO


def worker_indices(index: int, count: int, local_workers: int = 2) -> tuple[int, ...]:
    if not 1 <= index <= count:
        raise ValueError("runner shard index out of range")
    if not 2 <= local_workers <= 4:
        raise ValueError("local workers must be between 2 and 4")
    return tuple(range(local_workers * (index - 1) + 1, local_workers * index + 1))


def available_parallelism(local_workers: int) -> int:
    # Every runner selects the same partition count. If its available CPUs
    # are unexpectedly limited, execute the partitions in smaller waves;
    # never silently select a different subset or skip a partition.
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 1
    return max(1, min(local_workers, cpus))


def snapshot(source: Path, roots: list[Path]) -> None:
    # A local clone keeps revision-dependent tests on the same code path as
    # normal checkout. It creates fresh local config rather than copying
    # the source checkout's config, hooks, or untracked/generated files.
    # Use a local-path pack transfer (no network) rather than hardlinking
    # or sharing writable Git state; match the hosted shallow checkout.
    source = source.resolve()
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=source, text=True,
    ).strip()
    def prepare(root: Path) -> None:
        subprocess.run(
            ["git", "clone", "--no-local", "--depth", "1", "--no-checkout",
             "--no-tags", "--quiet", "--", str(source), str(root)],
            check=True,
        )
        subprocess.run(
            ["git", "checkout", "--detach", "--quiet", revision], cwd=root, check=True,
        )
        # The clone needs Git metadata, not a remote or credentials.
        subprocess.run(["git", "remote", "remove", "origin"], cwd=root, check=True)
        (root / "temp").mkdir(exist_ok=True)
    # The source is read-only during preparation, and workers write only to
    # their own independent clones. Wait for running preparations before
    # returning or propagating a failure, so teardown cannot race a clone.
    if roots:
        with ThreadPoolExecutor(max_workers=available_parallelism(min(4, len(roots)))) as pool:
            list(pool.map(prepare, roots))


def terminate_workers(workers: list[subprocess.Popen]) -> None:
    for proc in workers:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    for proc in workers:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


def _interrupt(_signum, _frame):
    raise KeyboardInterrupt


def run(index: int, count: int, pytest_args: list[str], local_workers: int = 2) -> int:
    indices = worker_indices(index, count, local_workers)
    partitions = count * local_workers
    parallelism = available_parallelism(local_workers)
    source = Path.cwd()
    workers: list[subprocess.Popen] = []
    handles: list[BinaryIO] = []
    with tempfile.TemporaryDirectory(prefix="enc-ci-partitions-") as location:
        workspace = Path(location)
        roots = [workspace / f"worker-{i}" for i in indices]
        logs = [workspace / f"worker-{i}.log" for i in indices]
        prepare_started = time.perf_counter()
        snapshot(source, roots)
        print(f"CI isolated workspace preparation: {time.perf_counter() - prepare_started:.3f}s", flush=True)
        print(f"CI runner shard {index}/{count}: isolated local partitions {indices}; concurrency={parallelism}", flush=True)
        try:
            jobs = list(zip(roots, logs, indices, strict=True))
            statuses = []
            for start in range(0, len(jobs), parallelism):
                wave = []
                for root, log, worker in jobs[start:start + parallelism]:
                    handle = log.open("wb")
                    handles.append(handle)
                    env = dict(os.environ, GITHUB_WORKSPACE=str(root))
                    proc = subprocess.Popen(
                        [sys.executable, "scripts/ci_shard.py", "--index", str(worker),
                         "--count", str(partitions), "--preselect-files",
                         "--local-worker-count", str(local_workers),
                         "--collection-audit-overhead", "11.5", "--report-timing",
                         "--", *pytest_args],
                        cwd=root, env=env, stdout=handle, stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                    workers.append(proc)
                    wave.append(proc)
                statuses.extend(proc.wait() for proc in wave)
        finally:
            terminate_workers(workers)
            for handle in handles:
                handle.close()
            for i, log in zip(indices, logs, strict=True):
                if log.exists():
                    print(f"CI local partition {i}/{partitions} output:", flush=True)
                    with log.open("rb") as stream:
                        for line in stream:
                            sys.stdout.buffer.write(line)
                    sys.stdout.flush()
        print(f"CI runner shard {index}/{count} exit codes: {statuses}", flush=True)
        # Never treat failure, cancellation, or an empty test collection as success.
        return 0 if all(status == 0 for status in statuses) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--workers", type=int, choices=(2, 3, 4), default=2)
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not 1 <= args.index <= args.count:
        parser.error("--index must be between 1 and --count")
    pytest_args = args.pytest_args
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        return run(args.index, args.count, pytest_args, args.workers)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
