"""Test cache integrity and fail-safe CI Python setup without network."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts.ci_python_env import fingerprint


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "scripts/ci_python_env.py"


@pytest.fixture
def synthetic_env(tmp_path):
    root = tmp_path / "env"
    (root / "bin").mkdir(parents=True)
    (root / "lib").mkdir()
    python = Path(sys.executable).resolve()
    (root / "bin/python").symlink_to(python)
    (root / "lib/package.py").write_text("answer = 42\n")
    return root, python


def run_manifest(operation, root, python, key="exact-key"):
    return subprocess.run(
        [sys.executable, "-I", str(TOOL), operation, str(root), str(python), key],
        capture_output=True, text=True, check=False, timeout=10,
    )


def test_manifest_detects_same_size_corruption_and_identity(synthetic_env):
    root, python = synthetic_env
    assert run_manifest("seal", root, python).returncode == 0
    assert run_manifest("verify", root, python).returncode == 0
    assert run_manifest("verify", root, python, "different-key").returncode != 0
    (root / "lib/package.py").write_text("answer = 43\n")
    assert run_manifest("verify", root, python).returncode != 0


def test_manifest_detects_added_and_missing_files(synthetic_env):
    root, python = synthetic_env
    assert run_manifest("seal", root, python).returncode == 0
    marker = json.loads((root / ".enc-ci-venv-manifest.json").read_text())
    assert marker["key"] == "exact-key"
    added = root / "lib/extra.py"
    added.touch()
    assert run_manifest("verify", root, python).returncode != 0
    added.unlink()
    (root / "lib/package.py").unlink()
    assert run_manifest("verify", root, python).returncode != 0


def test_manifest_rejects_external_symlink(synthetic_env, tmp_path):
    root, python = synthetic_env
    outside = tmp_path / "outside"
    outside.touch()
    (root / "lib/link").symlink_to(outside)
    with pytest.raises(ValueError, match="external symlink"):
        fingerprint(root, python, "key")


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bash"), reason="Linux CI shell")
@pytest.mark.parametrize("variant", ["warm", "invalid", "cold_pr", "cold_main", "incomplete"])
def test_ci_python_environment_cache_paths(tmp_path, variant):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    venv = tmp_path / "enc-ci-venv"
    (venv / "bin").mkdir(parents=True)
    results = tmp_path / "commands"
    fake = bin_dir / "python"
    fake.write_text(
        "#!" + sys.executable + "\n" + r'''
import os
from pathlib import Path
import sys
args = sys.argv[1:]
with open(os.environ["COMMAND_LOG"], "a") as out:
    out.write("|".join(args) + "\n")
if "verify" in args:
    sys.exit(1 if os.environ["VARIANT"] == "invalid" else 0)
if "--dry-run" in args:
    sys.exit(1 if os.environ["VARIANT"] == "incomplete" else 0)
'''
    )
    fake.chmod(0o755)
    (venv / "bin/python").symlink_to(fake)
    env = dict(
        os.environ,
        PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
        RUNNER_TEMP=str(tmp_path), CI_PY_VENV=str(venv), CI_PY_KEY="key",
        CI_PY_BASE_PYTHON=str(fake), VARIANT=variant, COMMAND_LOG=str(results),
        CI_PY_CACHE_HIT="true" if variant in ("warm", "invalid", "incomplete") else "false",
        CI_PY_CACHE_WRITE="true" if variant == "cold_main" else "false",
        GITHUB_PATH=str(tmp_path / "github-path"), GITHUB_ENV=str(tmp_path / "github-env"),
        GITHUB_OUTPUT=str(tmp_path / "github-output"),
    )
    res = subprocess.run(
        ["bash", "-c", "source scripts/ci_python_install.sh; ci_python_install"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False, timeout=10,
    )
    assert res.returncode == 0, res
    commands = results.read_text()
    if variant == "warm":
        assert "cache reused" in res.stdout
        assert "--dry-run|--no-index" in commands
        assert (tmp_path / "github-path").read_text() == str(venv / "bin") + "\n"
        assert not (tmp_path / "github-output").exists()
    elif variant == "cold_main":
        assert "-m|venv|--clear" in commands
        assert (tmp_path / "github-output").read_text() == "python_cache_ready=true\n"
        assert (tmp_path / "github-path").exists()
    else:
        assert "installing normally" in res.stdout
        assert commands.splitlines()[-1] == "-m|pip|--disable-pip-version-check|install|-r|requirements.txt|pytest|pytest-asyncio"
        assert not (tmp_path / "github-path").exists()


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("tar"), reason="Linux hosted runner tar")
def test_sealed_modes_survive_unprivileged_tar_restore(synthetic_env, tmp_path):
    root, python = synthetic_env
    modes = [0o664, 0o666, 0o775, 0o777]
    paths = []
    for index, mode in enumerate(modes):
        path = root / "lib" / f"fixture{index}.py"
        path.write_text(f"value={index}\n")
        path.chmod(mode)
        paths.append(path)
    marker = root / ".enc-ci-venv-manifest.json"
    archive = tmp_path / "cache.tar"

    def round_trip():
        subprocess.run(["tar", "--posix", "-cf", str(archive), "-C", str(tmp_path), root.name],
                       check=True, timeout=10)
        shutil.rmtree(root)
        subprocess.run(["tar", "--no-same-permissions", "-xf", str(archive), "-C", str(tmp_path)],
                       check=True, timeout=10, umask=0o022)

    # The old seal recorded writable group/other bits; the same archive
    # restore changed only those file modes and correctly failed verification.
    before = fingerprint(root, python, "exact-key")
    marker.write_text(json.dumps(before))
    round_trip()
    assert run_manifest("verify", root, python).returncode != 0
    assert [p.stat().st_mode & 0o777 for p in paths] == [m & ~0o022 for m in modes]

    for path, mode in zip(paths, modes, strict=True):
        path.chmod(mode)
    assert run_manifest("seal", root, python).returncode == 0
    round_trip()
    assert run_manifest("verify", root, python).returncode == 0
    assert [p.stat().st_mode & 0o777 for p in paths] == [m & ~0o022 for m in modes]
    after = fingerprint(root, python, "exact-key")
    for path in paths:
        label = path.relative_to(root).as_posix()
        assert before["files"][label][2] == after["files"][label][2]

    # Restore verification still rejects mode tampering and does not fix it.
    paths[0].chmod(0o664)
    assert run_manifest("verify", root, python).returncode != 0
    assert paths[0].stat().st_mode & 0o777 == 0o664
