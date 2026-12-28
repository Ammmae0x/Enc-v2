"""Offline checks for once-per-job signed index refresh and recovery."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci_apt_index_refresh.sh"
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or any(shutil.which(cmd) is None for cmd in ("bash", "flock", "timeout")),
    reason="Linux hosted runner shell",
)


@pytest.fixture
def fake_refresh(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sudo = bin_dir / "sudo"
    sudo.write_text(
        '''#!/usr/bin/env bash
set -eu
[[ "$*" == "apt-get -o Acquire::Languages=none update" ]]
printf 'update\n' >> "$CALLS"
sleep 0.15
[[ "${FAIL_UPDATE:-}" != yes ]] || exit 17
printf 'Signed indexes refreshed\n'
'''
    )
    sudo.chmod(0o755)
    work = tmp_path / "enc-apt-index-fixture"
    work.mkdir()
    calls = tmp_path / "calls"
    env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], CALLS=str(calls))
    return work, calls, env


def invoke(mode, work, env):
    return subprocess.run(["bash", str(SCRIPT), mode, str(work)], env=env,
                          capture_output=True, text=True, timeout=10)


def test_overlapping_prewarm_and_ensure_share_one_signed_refresh(fake_refresh):
    work, calls, env = fake_refresh
    proc = subprocess.Popen(["bash", str(SCRIPT), "prewarm", str(work)], env=env)
    try:
        result = invoke("ensure", work, env)
        assert result.returncode == 0, result.stderr
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
    assert calls.read_text().splitlines() == ["update"]
    assert (work / "ready").is_file()
    assert "Signed indexes refreshed" in result.stdout
    assert invoke("ensure", work, env).returncode == 0
    assert calls.read_text().splitlines() == ["update"]


def test_failed_prewarm_retries_normal_signed_refresh(fake_refresh):
    work, calls, env = fake_refresh
    result = invoke("prewarm", work, dict(env, FAIL_UPDATE="yes"))
    assert result.returncode == 17
    assert not (work / "ready").exists()
    result = invoke("ensure", work, env)
    assert result.returncode == 0
    assert "early refresh did not succeed" in result.stdout
    assert "Signed indexes refreshed" in result.stdout
    assert calls.read_text().splitlines() == ["update", "update"]


def test_failed_ensure_never_publishes_success(fake_refresh):
    work, calls, env = fake_refresh
    result = invoke("ensure", work, dict(env, FAIL_UPDATE="yes"))
    assert result.returncode == 17
    assert not (work / "ready").exists()
    assert calls.read_text().splitlines() == ["update"]


def test_new_job_cannot_reuse_previous_job_marker(fake_refresh, tmp_path):
    work, calls, env = fake_refresh
    assert invoke("ensure", work, env).returncode == 0
    another = tmp_path / "enc-apt-index-other"
    another.mkdir()
    assert invoke("ensure", another, env).returncode == 0
    assert calls.read_text().splitlines() == ["update", "update"]


def test_dependency_install_reuses_only_successful_same_job_refresh(fake_refresh, tmp_path):
    work, calls, env = fake_refresh
    assert invoke("prewarm", work, env).returncode == 0
    sudo = tmp_path / "bin/sudo"
    sudo.write_text(
        '''#!/usr/bin/env bash
set -eu
case "$*" in
    "apt-get -o Acquire::Languages=none update")
        printf 'update\n' >> "$CALLS"
        ;;
    "apt-get install -y --no-install-recommends ffmpeg mediainfo libmediainfo0v5")
        [[ -f "$CI_APT_INDEX_DIR/ready" ]]
        printf 'install\n' >> "$CALLS"
        ;;
    *) exit 99 ;;
esac
'''
    )
    python = tmp_path / "bin/python"
    python.write_text('#!/usr/bin/env bash\nexit 0\n')
    python.chmod(0o755)
    result = subprocess.run(
        ["bash", "scripts/ci_install_dependencies.sh"], cwd=ROOT,
        env=dict(env, RUNNER_TEMP=str(tmp_path), CI_APT_INDEX_DIR=str(work), CI_APT_CACHE="", CI_PY_VENV=""),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result
    assert "CI APT index refresh reused within this job" in result.stdout
    assert calls.read_text().splitlines() == ["update", "install"]


def test_workflow_prewarm_state_is_scoped_to_dependency_install(fake_refresh, tmp_path):
    """The real hosted step must not leak its ready marker into pytest."""
    import textwrap

    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    step = workflow.split("      - name: Start signed APT index refresh while restoring dependencies\n", 1)[1]
    step = step.split("\n      - name:", 1)[0]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1])
    _, calls, env = fake_refresh
    github_env, github_output = tmp_path / "github-env", tmp_path / "github-output"
    github_env.touch()
    github_output.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", script], cwd=ROOT,
        env=dict(env, RUNNER_TEMP=str(tmp_path), GITHUB_ENV=str(github_env),
                 GITHUB_OUTPUT=str(github_output)),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result
    # Wait for the background process before fixture cleanup, even if the
    # scope assertion fails. Neither file is read by the fake installer.
    work = next(p for p in tmp_path.glob("enc-apt-index-*") if p.name != "enc-apt-index-fixture")
    assert invoke("ensure", work, env).returncode == 0
    assert calls.read_text().splitlines() == ["update"]
    assert github_env.read_text() == ""
    assert github_output.read_text() == f"directory={work}\n"
    assert "        id: apt-index\n" in step
    install = workflow.split("      - name: Install system and Python dependencies concurrently\n", 1)[1]
    install = install.split("\n      - name:", 1)[0]
    assert "          CI_APT_INDEX_DIR: ${{ steps.apt-index.outputs.directory }}" in install
