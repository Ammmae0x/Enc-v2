"""Fast unit tests for Railway deployment hardening: Dockerfile, .dockerignore, railway.toml, run.sh, update.py, FFMPEG_NICE, INTER_JOB_COOLDOWN_SEC."""

from __future__ import annotations

import os
import tomllib
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import update as update_mod
from bot.config import Config, _bot, conf
from bot.utils import local_db_utils
from bot.workers.auto import transcode
from bot.workers.encoders import encode as encode_mod

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_ffmpeg_nice_windows_vs_posix_and_clamping(monkeypatch):
    """FFMPEG_NICE safely no-ops on Windows and cleanly prefixes `nice -n <val>` on POSIX."""
    base_argv = ["ffmpeg", "-i", "in.mkv", "out.mkv"]
    base_cmd = "ffmpeg -i in.mkv out.mkv"

    # 1. Windows must always be a no-op
    monkeypatch.setattr(encode_mod.os, "name", "nt")
    assert encode_mod.apply_ffmpeg_nice_args(base_argv, nice_level=10) == base_argv
    assert encode_mod.apply_ffmpeg_nice_command(base_cmd, nice_level=10) == base_cmd

    # 2. POSIX with `nice` available
    monkeypatch.setattr(encode_mod.os, "name", "posix")
    monkeypatch.setattr(encode_mod.shutil, "which", lambda exe: "/usr/bin/nice" if exe == "nice" else None)

    assert encode_mod.apply_ffmpeg_nice_args(base_argv, nice_level=10) == ["nice", "-n", "10", *base_argv]
    assert encode_mod.apply_ffmpeg_nice_command(base_cmd, nice_level=10) == f"nice -n 10 {base_cmd}"

    # 0 disables nice
    assert encode_mod.apply_ffmpeg_nice_args(base_argv, nice_level=0) == base_argv
    assert encode_mod.apply_ffmpeg_nice_command(base_cmd, nice_level=0) == base_cmd

    # Clamps >19 to 19 and <0 to 0
    assert encode_mod.apply_ffmpeg_nice_args(base_argv, nice_level=40)[:3] == ["nice", "-n", "19"]
    assert encode_mod.apply_ffmpeg_nice_args(base_argv, nice_level=-5) == base_argv

    # Never double-prefixes
    already = ["nice", "-n", "10", *base_argv]
    assert encode_mod.apply_ffmpeg_nice_args(already, nice_level=10) == already
    assert encode_mod.apply_ffmpeg_nice_command("nice -n 10 ffmpeg -i a b", nice_level=10) == "nice -n 10 ffmpeg -i a b"

    # Missing `nice` binary degrades cleanly to no-op
    monkeypatch.setattr(encode_mod.shutil, "which", lambda _exe: None)
    assert encode_mod.apply_ffmpeg_nice_args(base_argv, nice_level=10) == base_argv
    assert encode_mod.apply_ffmpeg_nice_command(base_cmd, nice_level=10) == base_cmd


def test_config_ffmpeg_nice_and_cooldown_defaults_and_clamping(monkeypatch):
    """Config parses and bounds FFMPEG_NICE (0..19, default 15) and INTER_JOB_COOLDOWN_SEC (0..300, Railway-aware)."""
    monkeypatch.delenv("FFMPEG_NICE", raising=False)
    monkeypatch.delenv("INTER_JOB_COOLDOWN_SEC", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)
    monkeypatch.delenv("RAILWAY_SERVICE_ID", raising=False)
    c_def = Config()
    assert c_def.IS_RAILWAY is False
    assert c_def.FFMPEG_NICE == 15
    assert c_def.INTER_JOB_COOLDOWN_SEC == 0.0

    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    c_rw = Config()
    assert c_rw.IS_RAILWAY is True
    assert c_rw.FFMPEG_NICE == 15
    assert c_rw.INTER_JOB_COOLDOWN_SEC == 15.0

    monkeypatch.setenv("FFMPEG_NICE", "99")
    monkeypatch.setenv("INTER_JOB_COOLDOWN_SEC", "25")
    c_hi = Config()
    assert c_hi.FFMPEG_NICE == 19
    assert c_hi.INTER_JOB_COOLDOWN_SEC == 25.0

    monkeypatch.setenv("FFMPEG_NICE", "-3")
    monkeypatch.setenv("INTER_JOB_COOLDOWN_SEC", "999")
    c_bounds = Config()
    assert c_bounds.FFMPEG_NICE == 0
    assert c_bounds.INTER_JOB_COOLDOWN_SEC == 300.0


@pytest.mark.asyncio
async def test_inter_job_cooldown_sleeps_only_when_more_jobs_remain(tmp_path, monkeypatch):
    """INTER_JOB_COOLDOWN_SEC applies between consecutive queue jobs, not after the final job."""
    monkeypatch.setattr(local_db_utils, "local_hdb", str(tmp_path / ".encode_history.pkl"))
    orig_q = dict(_bot.queue)
    orig_qm = _bot.quiet_mode
    orig_cd = getattr(_bot, "inter_job_cooldown_sec", 0.0)
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.quiet_mode = True
        _bot.inter_job_cooldown_sec = 20.0
        in_file = tmp_path / "ep01.mkv"
        out_file = tmp_path / "ep01_out.mkv"
        in_file.write_bytes(b"A" * 2048)
        out_file.write_bytes(b"B" * 1024)

        _bot.queue.clear()
        _bot.queue[(-1001, 10)] = [
            "ep01.mkv",
            (owner_id, MagicMock(id=10, media=True, empty=False)),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]
        # Second pending job waiting -> cooldown MUST fire!
        _bot.queue[(-1001, 11)] = [
            "ep02.mkv",
            (owner_id, MagicMock(id=11, media=True, empty=False)),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]
        dl_obj = MagicMock(
            path=str(in_file),
            is_cancelled=False,
            download_error=None,
            dl_info=False,
            start=AsyncMock(return_value=str(in_file)),
            un_register=MagicMock(),
            clean_download=AsyncMock(),
        )
        sleep_calls: list[float] = []

        async def _rec_sleep(sec):
            sleep_calls.append(float(sec))

        with ExitStack() as stack:
            for p in (
                patch.object(transcode.asyncio, "sleep", AsyncMock(side_effect=_rec_sleep)),
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "edit_message", AsyncMock()),
                patch.object(transcode, "downloader", return_value=dl_obj),
                patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode, "parse", AsyncMock(return_value=("ep01_out.mkv", "Ep01"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(in_file), str(out_file)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Ep01", "01", "1", None))),
                patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=60.0)),
                patch.object(
                    transcode,
                    "execute_encode_with_fallback",
                    AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False)),
                ),
                patch.object(transcode, "report_encode_status", AsyncMock()),
                patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file and os.path.exists(p)),
                patch.object(transcode, "custcap", AsyncMock(return_value="cap")),
                patch.object(transcode, "upload_to_all", AsyncMock(return_value=MagicMock(telegram=None, turbo=None))),
                patch.object(transcode, "forward_", AsyncMock()),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert sleep_calls and sleep_calls[-1] == 20.0
    finally:
        transcode.einfo.reset()
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.quiet_mode = orig_qm
        _bot.inter_job_cooldown_sec = orig_cd


def test_update_py_is_fast_noop_on_railway_and_when_disabled(monkeypatch):
    """update.py never invokes git on Railway (even if ALWAYS_DEPLOY_LATEST=True) or when disabled."""
    run_spy = MagicMock()
    monkeypatch.setattr(update_mod, "bashrun", run_spy)

    # 1. Railway env forces fast no-op even when ALWAYS_DEPLOY_LATEST=True
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    monkeypatch.setenv("ALWAYS_DEPLOY_LATEST", "True")
    assert update_mod.is_railway_environment() is True
    assert update_mod.update() is False
    assert run_spy.call_count == 0

    # 2. Non-Railway with ALWAYS_DEPLOY_LATEST=False is also fast no-op
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)
    monkeypatch.delenv("RAILWAY_SERVICE_ID", raising=False)
    monkeypatch.setenv("ALWAYS_DEPLOY_LATEST", "False")
    assert update_mod.is_railway_environment() is False
    assert update_mod.update() is False
    assert run_spy.call_count == 0


def test_deploy_artifacts_hygiene_and_railway_toml_schema():
    """Verify Dockerfile, run.sh, .dockerignore, and railway.toml follow clean PaaS practices."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "777" not in dockerfile
    assert 'a"ria"2p' not in dockerfile
    assert 'qbittor"rent"' not in dockerfile
    assert "TERM=xterm" not in dockerfile
    rollback = (REPO_ROOT / "Dockerfile.v2").read_text(encoding="utf-8")
    assert rollback.index("COPY requirements.txt") < rollback.index("COPY . .")
    assert dockerfile == (REPO_ROOT / "Dockerfile.v3").read_text(encoding="utf-8")
    assert dockerfile.index("USER appuser") < dockerfile.index('ENTRYPOINT ["/usr/local/bin/daemon"]')
    for asset in ("media_registry.py", "media_naming.py", "worker.py", "shadow.py", "bot/web/", "fonts/", "filters/", "version.txt"):
        assert asset in dockerfile

    run_sh = (REPO_ROOT / "run.sh").read_text(encoding="utf-8")
    assert "[ -t 1 ]" in run_sh
    assert "RAILWAY_ENVIRONMENT" in run_sh
    assert "exec python3 -m bot" in run_sh

    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    for entry in (".git", "tests/", "downloads/", "encode/", ".env", "*.pkl"):
        assert entry in dockerignore

    railway_cfg = tomllib.loads((REPO_ROOT / "railway.toml").read_text(encoding="utf-8"))
    assert railway_cfg["build"]["builder"] == "DOCKERFILE"
    assert railway_cfg["build"]["dockerfilePath"] == "Dockerfile.v3"
    assert {"v3/**", "bot/**", "Dockerfile.v3", "railway.toml"} <= set(railway_cfg["build"]["watchPatterns"])
    assert railway_cfg["deploy"]["restartPolicyType"] == "ON_FAILURE"
    assert railway_cfg["deploy"]["restartPolicyMaxRetries"] == 5

    bot_init = (REPO_ROOT / "bot" / "__init__.py").read_text(encoding="utf-8")
    assert '"aria" + "2p"' not in bot_init
    assert '"qbittor" + "rentapi"' not in bot_init
