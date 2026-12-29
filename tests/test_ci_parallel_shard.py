"""Offline tests of nested CI worker isolation and fail-closed results."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts.ci_parallel_shard import available_parallelism, run, snapshot, terminate_workers, worker_indices


pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("git") is None,
    reason="Linux GitHub Actions worker isolation",
)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "tracked.txt").write_text("source")
    (root / "scripts/ci_shard.py").write_text(
        '''import os
from pathlib import Path
import sys
assert Path.cwd() == Path(os.environ["GITHUB_WORKSPACE"])
assert Path("tracked.txt").read_text() == "source"
assert Path(".git").is_dir() and not Path("untracked.txt").exists()
assert Path("temp").is_dir()
index = int(sys.argv[sys.argv.index("--index") + 1])
count = int(sys.argv[sys.argv.index("--count") + 1])
assert count == int(os.environ.get("EXPECTED_COUNT", "14"))
assert "--preselect-files" in sys.argv and "--report-timing" in sys.argv
assert int(sys.argv[sys.argv.index("--local-worker-count") + 1]) == count // 7
assert sys.argv[sys.argv.index("--collection-audit-overhead") + 1] == "11.5"
# Each partition must own an independent relative output path.
Path("temp/same-name").write_text(str(index))
assert Path("temp/same-name").read_text() == str(index)
print(f"worker-index={index}", flush=True)
sys.exit(5 if os.environ.get("FAIL_WORKER") == str(index) else 0)
'''
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
         "commit", "-qm", "fixture"], cwd=root, check=True,
    )
    subprocess.run(
        ["git", "config", "--local", "http.https://example.invalid/.extraheader", "Authorization: synthetic"],
        cwd=root, check=True,
    )
    (root / "untracked.txt").write_text("must not be copied")
    monkeypatch.chdir(root)
    return root


def test_worker_indices_cover_all_partitions_once():
    assert [x for i in range(1, 8) for x in worker_indices(i, 7)] == list(range(1, 15))
    for i in (0, 8):
        with pytest.raises(ValueError):
            worker_indices(i, 7)


def test_snapshot_isolated_and_tracked_only(repo, tmp_path):
    roots = [tmp_path / "a", tmp_path / "b"]
    snapshot(repo, roots)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
    for root in roots:
        assert (root / "tracked.txt").read_text() == "source"
        assert (root / ".git").is_dir()
        assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root) == revision
        assert subprocess.check_output(["git", "remote"], cwd=root) == b""
        assert subprocess.run(
            ["git", "config", "--local", "--get", "http.https://example.invalid/.extraheader"],
            cwd=root, capture_output=True,
        ).returncode == 1
        assert not (root / "untracked.txt").exists()
        assert (root / "temp").is_dir()
    (roots[0] / "temp" / "collision").touch()
    assert not (roots[1] / "temp" / "collision").exists()


@pytest.mark.parametrize("failure,expected", [("", 0), ("5", 1), ("6", 1)])
def test_both_workers_run_and_any_failure_fails_runner(repo, monkeypatch, capfd, failure, expected):
    monkeypatch.setenv("FAIL_WORKER", failure)
    assert run(3, 7, ["-q"]) == expected
    output = capfd.readouterr().out
    assert "worker-index=5" in output and "worker-index=6" in output
    assert "CI runner shard 3/7 exit codes:" in output
    assert not (repo / "temp" / "same-name").exists()


def test_terminate_workers_reaps_process_group():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         start_new_session=True)
    terminate_workers([p])
    assert p.poll() is not None



@pytest.mark.parametrize("local_workers", [2, 3, 4])
def test_configured_local_workers_keep_exact_partition_union(local_workers):
    assert [x for i in range(1, 8) for x in worker_indices(i, 7, local_workers)] == list(range(1, 7 * local_workers + 1))
    for invalid in (0, 1, 5):
        with pytest.raises(ValueError):
            worker_indices(1, 7, invalid)


@pytest.mark.parametrize("cpus,expected", [(1, 1), (2, 2), (4, 4), (8, 4)])
def test_concurrency_bounded_by_available_cpus(monkeypatch, cpus, expected):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(cpus)))
    assert available_parallelism(4) == expected


@pytest.mark.parametrize("cpus,failed", [(4, ""), (2, ""), (2, "9"), (4, "12")])
def test_four_workers_run_every_partition_even_on_smaller_runner(repo, monkeypatch, capfd, cpus, failed):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: set(range(cpus)))
    monkeypatch.setenv("EXPECTED_COUNT", "28")
    monkeypatch.setenv("FAIL_WORKER", failed)
    assert run(3, 7, ["-q"], 4) == bool(failed)
    output = capfd.readouterr().out
    assert f"concurrency={cpus}" in output
    for index in (9, 10, 11, 12):
        assert f"worker-index={index}" in output
    expected = [5 if str(index) == failed else 0 for index in (9, 10, 11, 12)]
    assert f"exit codes: {expected}" in output


def test_snapshot_clone_failure_waits_for_other_preparations(repo, tmp_path, monkeypatch):
    from threading import Event

    roots = [tmp_path / "failed", tmp_path / "completed"]
    real_run = subprocess.run
    started = Event()

    def fail_one_clone(args, *a, **kw):
        if args[:2] == ["git", "clone"]:
            if args[-1] == str(roots[0]):
                assert started.wait(timeout=5)
                raise subprocess.CalledProcessError(1, args)
            if args[-1] == str(roots[1]):
                started.set()
        return real_run(args, *a, **kw)

    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1})
    monkeypatch.setattr(subprocess, "run", fail_one_clone)
    with pytest.raises(subprocess.CalledProcessError):
        snapshot(repo, roots)
    # The other clone has finished (including remote removal and workspace
    # setup) before the exception reaches the caller/temporary-directory cleanup.
    assert (roots[1] / "tracked.txt").read_text() == "source"
    assert (roots[1] / "temp").is_dir()
    assert subprocess.check_output(["git", "remote"], cwd=roots[1]) == b""
