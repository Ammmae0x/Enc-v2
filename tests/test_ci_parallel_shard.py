"""Offline tests of nested CI worker isolation and fail-closed results."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts.ci_parallel_shard import run, snapshot, terminate_workers, worker_indices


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
assert count == 14 and "--preselect-files" in sys.argv and "--report-timing" in sys.argv
assert "--paired-local-workers" in sys.argv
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
