"""Run two isolated local test partitions within one hosted CI job.

The repository's tracked snapshot is copied without checkout credentials or
generated state. Each worker uses its own cwd and the same test interpreter.
The existing shard collector remains the authority for test selection.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import tarfile
import tempfile
from typing import BinaryIO


def worker_indices(index: int, count: int) -> tuple[int, int]:
    if not 1 <= index <= count:
        raise ValueError("runner shard index out of range")
    return (2 * index - 1, 2 * index)


def snapshot(source: Path, archive: Path, roots: list[Path]) -> None:
    # Only tracked files from the tested commit; no .git, environment files
    # created at runtime, or untracked output from the strict test stage.
    subprocess.run(
        ["git", "archive", "--format=tar", "-o", str(archive), "HEAD"],
        cwd=source, check=True,
    )
    for root in roots:
        root.mkdir()
        with tarfile.open(archive, "r") as stream:
            stream.extractall(root, filter="data")
        (root / "temp").mkdir(exist_ok=True)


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


def run(index: int, count: int, pytest_args: list[str]) -> int:
    indices = worker_indices(index, count)
    source = Path.cwd()
    workers: list[subprocess.Popen] = []
    handles: list[BinaryIO] = []
    with tempfile.TemporaryDirectory(prefix="enc-ci-partitions-") as location:
        workspace = Path(location)
        roots = [workspace / f"worker-{i}" for i in indices]
        logs = [workspace / f"worker-{i}.log" for i in indices]
        snapshot(source, workspace / "source.tar", roots)
        print(f"CI runner shard {index}/{count}: isolated local partitions {indices}", flush=True)
        try:
            for root, log, worker in zip(roots, logs, indices, strict=True):
                handle = log.open("wb")
                handles.append(handle)
                env = dict(os.environ, GITHUB_WORKSPACE=str(root))
                workers.append(subprocess.Popen(
                    [sys.executable, "scripts/ci_shard.py", "--index", str(worker),
                     "--count", str(2 * count), "--preselect-files", "--report-timing",
                     "--", *pytest_args],
                    cwd=root, env=env, stdout=handle, stderr=subprocess.STDOUT,
                    start_new_session=True,
                ))
            statuses = [proc.wait() for proc in workers]
        finally:
            terminate_workers(workers)
            for handle in handles:
                handle.close()
            for i, log in zip(indices, logs, strict=True):
                if log.exists():
                    print(f"CI local partition {i}/{2 * count} output:", flush=True)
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
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not 1 <= args.index <= args.count:
        parser.error("--index must be between 1 and --count")
    pytest_args = args.pytest_args
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        return run(args.index, args.count, pytest_args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
