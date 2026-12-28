"""Exercise dependency-setup overlap and failure propagation without network."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_install_dependencies.sh"
pytestmark = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bash"), reason="Linux CI shell")


FAKE_INSTALLER = r"""#!/usr/bin/env bash
set -eu
tool=${0##*/}
case "$tool $*" in
    "sudo apt-get -o Acquire::Languages=none update")
        touch "$STATE/system_started"
        for i in {1..200}; do
            [[ -e "$STATE/python_started" ]] && break
            sleep .01
        done
        [[ -e "$STATE/python_started" ]]
        [[ "${FAIL_STAGE:-}" != system_update ]] || exit 17
        ;;
    "python -m pip --disable-pip-version-check install -r requirements.txt pytest pytest-asyncio")
        touch "$STATE/python_started"
        for i in {1..200}; do
            [[ -e "$STATE/system_started" ]] && break
            sleep .01
        done
        [[ -e "$STATE/system_started" ]]
        [[ "${FAIL_STAGE:-}" != python_missing ]] || exit 127
        [[ "${FAIL_STAGE:-}" != python_install ]] || exit 20
        touch "$STATE/python_finished"
        ;;
    "sudo apt-get install -y --no-install-recommends ffmpeg mediainfo libmediainfo0v5")
        touch "$STATE/system_second"
        [[ "${FAIL_STAGE:-}" != system_install ]] || exit 19
        ;;
    *) exit 99 ;;
esac
"""


@pytest.mark.parametrize("failure", ["", "system_update", "python_missing", "system_install", "python_install"])
def test_ci_setup_runs_both_chains_and_fails_closed(tmp_path, failure):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command in ("sudo", "python", "pip"):
        target = bin_dir / command
        target.write_text(FAKE_INSTALLER)
        target.chmod(0o755)
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env=dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], STATE=str(tmp_path), FAIL_STAGE=failure),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == bool(failure), result
    assert (tmp_path / "system_started").exists()
    assert (tmp_path / "python_started").exists()
    assert (tmp_path / "system_second").exists() == (failure != "system_update")
    assert (tmp_path / "python_finished").exists() == (failure not in ("python_missing", "python_install"))
    assert "CI dependency timing: system" in result.stdout
    assert "CI dependency timing: python" in result.stdout
    assert "CI dependency timing: total" in result.stdout
    assert ("Dependency setup failed" in result.stderr) == bool(failure)
