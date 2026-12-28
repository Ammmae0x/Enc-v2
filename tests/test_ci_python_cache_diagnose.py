"""Rejected cache diagnostics must not weaken validation or reveal paths."""
import json
from pathlib import Path
import sys

from scripts.ci_python_cache_diagnose import inspect_cache
from scripts.ci_python_env import fingerprint


def _env(tmp_path):
    root = tmp_path / "env"
    (root / "bin").mkdir(parents=True)
    (root / "lib").mkdir()
    python = Path(sys.executable).resolve()
    (root / "bin/python").symlink_to(python)
    (root / "lib/pkg.py").write_text("x=1\n")
    (root / "lib/other.py").write_text("x=2\n")
    marker = root / ".enc-ci-venv-manifest.json"
    marker.write_text(json.dumps(fingerprint(root, python, "key")))
    return root, python, marker


def test_matches_and_missing_manifest(tmp_path):
    root, python, marker = _env(tmp_path)
    assert inspect_cache(root, python, "key") == "manifest_matches"
    marker.unlink()
    assert inspect_cache(root, python, "key") == "manifest_missing"


def test_fixed_counters_not_paths(tmp_path):
    root, python, _ = _env(tmp_path)
    target = root / "lib/pkg.py"
    target.write_text("x=3\n")
    target.chmod(target.stat().st_mode ^ 0o100)
    (root / "lib/other.py").unlink()
    (root / "lib/new.py").touch()
    assert inspect_cache(root, python, "key") == "file_digest=1 file_mode=1 missing=1 unexpected=1"
    assert "key_mismatch=1" in inspect_cache(root, python, "other")


def test_external_symlink_and_bad_manifest(tmp_path):
    root, python, marker = _env(tmp_path)
    outside = tmp_path / "outside"
    outside.touch()
    link = root / "lib/link"
    link.symlink_to(outside)
    assert inspect_cache(root, python, "key") == "external_symlink"
    link.unlink()
    marker.write_text("[]")
    assert inspect_cache(root, python, "key") == "manifest_shape_invalid"
    marker.unlink()
    marker.symlink_to(outside)
    assert inspect_cache(root, python, "key") == "manifest_symlink"


def test_root_symlink_rejected(tmp_path):
    root, python, _ = _env(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    assert inspect_cache(alias, python, "key") == "invalid_root"
