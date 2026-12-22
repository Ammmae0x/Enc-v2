"""An isolated child can import installed dependencies without restoring arbitrary paths."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bot.utils import nsfw_visual, nsfw_visual_worker as worker


def test_parent_passes_only_installed_package_directories(tmp_path, monkeypatch):
    site = tmp_path / "site-packages"
    dist = tmp_path / "dist-packages"
    plain = tmp_path / "project"
    for path in (site, dist, plain):
        path.mkdir()
    monkeypatch.setattr(sys, "path", ["", str(plain), str(site), str(site), str(dist), "relative/site-packages"])
    monkeypatch.setenv("ENC_NSFW_WORKER_SITE_ROOTS", '["/untrusted"]')
    roots = nsfw_visual._worker_site_roots()
    assert roots == [str(site), str(dist)]
    assert json.loads(nsfw_visual._worker_environment()["ENC_NSFW_WORKER_SITE_ROOTS"]) == roots


def test_worker_keeps_standard_library_precedence_and_parent_package_order(tmp_path, monkeypatch):
    user = tmp_path / "user" / "site-packages"
    system = tmp_path / "system" / "dist-packages"
    other = tmp_path / "other" / "site-packages"
    arbitrary = tmp_path / "project"
    std = tmp_path / "stdlib"
    for path in (user, system, other, arbitrary, std):
        path.mkdir(parents=True)
    monkeypatch.setattr(sys, "path", [str(std), str(system), str(other)])
    monkeypatch.setattr(worker, "_restored_sites", 0)
    monkeypatch.setenv("ENC_NSFW_WORKER_SITE_ROOTS", json.dumps(
        [str(user), str(arbitrary), str(system), str(user), "relative/site-packages"]
    ))
    worker._restore_worker_site_roots()
    assert sys.path == [str(std), str(user), str(system), str(other)]
    assert worker._restored_sites == 2


def test_real_isolated_interpreter_recovers_package_only_from_preserved_site_root(tmp_path):
    site = tmp_path / "site-packages"
    site.mkdir()
    (site / "synthetic_onnx_dependency.py").write_text("VALUE = 42\n")
    unsafe = tmp_path / "project"
    unsafe.mkdir()
    (unsafe / "private_untrusted_module.py").write_text("VALUE = 99\n")
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join([str(unsafe), str(site)]),
                       ENC_NSFW_WORKER_SITE_ROOTS=json.dumps([str(unsafe), str(site)]))
    script = """
import importlib.util, runpy, sys
assert importlib.util.find_spec("synthetic_onnx_dependency") is None
assert importlib.util.find_spec("private_untrusted_module") is None
worker = runpy.run_path(sys.argv[1])
worker["_restore_worker_site_roots"]()
import synthetic_onnx_dependency
assert synthetic_onnx_dependency.VALUE == 42
assert importlib.util.find_spec("private_untrusted_module") is None
"""
    subprocess.run([sys.executable, "-I", "-c", script, str(Path(worker.__file__).resolve())],
                   cwd=unsafe, env=environment, timeout=10, check=True)


def test_import_diagnostic_recognizes_nested_missing_dependency_without_raw_text(monkeypatch):
    monkeypatch.setattr(worker, "_phase", "runtime_import")
    monkeypatch.setattr(worker, "_restored_sites", 2)
    try:
        try:
            raise ModuleNotFoundError("private dependency path", name="numpy._core._multiarray_umath")
        except ModuleNotFoundError as nested:
            raise ImportError("native wrapper private-path") from nested
    except ImportError as cause:
        try:
            raise worker.ModelUnavailable("runtime_setup") from cause
        except worker.ModelUnavailable as exc:
            result = worker._setup_failure_details(exc)
    assert result["import_module"] == "numpy"
    assert result["import_kind"] == "module_missing"
    assert result["restored_sites"] == 2
    assert "private-path" not in json.dumps(result)


@pytest.mark.parametrize("raw", ["not-json", '{}', '["relative/site-packages"]'])
def test_malformed_package_root_payload_does_not_change_sys_path(monkeypatch, raw):
    path = list(sys.path)
    monkeypatch.setattr(sys, "path", path[:])
    monkeypatch.setattr(worker, "_restored_sites", 42)
    monkeypatch.setenv("ENC_NSFW_WORKER_SITE_ROOTS", raw)
    worker._restore_worker_site_roots()
    assert sys.path == path
    assert worker._restored_sites == 0



def test_real_pinned_runtime_imports_from_parent_installed_site_in_empty_venv(tmp_path):
    import venv
    if not os.environ.get("ENC_NSFW_THOROUGH_MODEL_PATH"):
        pytest.skip("pinned model required")
    if sys.platform != "linux":
        pytest.skip("isolated worker requires Linux")
    roots = nsfw_visual._worker_site_roots()
    assert roots
    target = tmp_path / "empty-venv"
    venv.EnvBuilder(with_pip=False).create(str(target))
    python = target / "bin" / "python"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(roots))
    env.pop("ENC_NSFW_WORKER_SITE_ROOTS", None)
    command = [str(python), "-I", str(Path(worker.__file__).resolve()),
               "--probe-runtime", "384", "thorough"]
    failed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
    assert failed.returncode == 2
    diagnostic = json.loads(failed.stdout)
    assert diagnostic["stage"] == "runtime_import"
    assert diagnostic["import_module"] == "onnxruntime"
    assert diagnostic["import_kind"] == "module_missing"
    env["ENC_NSFW_WORKER_SITE_ROOTS"] = json.dumps(roots)
    success = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
    assert success.returncode == 0
    result = json.loads(success.stdout)
    assert len(result["scores"]) == 1 and result["inference_errors"] == 0
