"""Bounded visual NSFW orchestration without any network or private images."""

import asyncio
import math
import os
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import content_classifier, intel_settings, nsfw_visual


@pytest.fixture
def video_profile():
    return {"duration": 120, "width": 1920, "height": 1080,
            "format": {"start_time": "0"},
            "video_streams": [{"duration": "60", "start_time": "10"}]}


def test_frame_plan_uses_real_video_interval(video_profile):
    samples, cap = nsfw_visual._plan(video_profile, "balanced")
    assert len(samples) == 8 and cap == 384
    assert 10 < samples[0] < samples[-1] < 70
    samples, cap = nsfw_visual._plan({**video_profile, "width": 3840, "height": 2160}, "thorough")
    assert len(samples) == 16 and cap == 768
    assert nsfw_visual._plan({**video_profile, "width": 7680, "height": 4320}, "balanced") == ([], 0)


@pytest.mark.parametrize("scores,expected", [
    ([0.89], 0.89), ([0.67, 0.1, 0.71], 0.71),
    ([0.79, 0.1], None), ([0.05, 0.1], None),
    ([math.nan, 0.99], None), ([True], None), ([1.1], None),
    ([], None),
])
def test_positive_score_is_not_a_false_safety_verdict(scores, expected):
    assert nsfw_visual._positive_score(scores) == expected


async def test_low_headroom_never_starts_worker(tmp_path, video_profile, monkeypatch):
    source = tmp_path / "media.mp4"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "read_container_memory", lambda: {"source": "cgroup_v2", "free_bytes": 500 * 1024**2})
    worker = AsyncMock()
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    assert await nsfw_visual.visual_score(source, video_profile, "balanced") is None
    worker.assert_not_awaited()


async def test_worker_failure_backoff_and_serial_guard(tmp_path, video_profile, monkeypatch):
    source = tmp_path / "media.mp4"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "read_container_memory", lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    worker = AsyncMock(side_effect=nsfw_visual.ModelUnavailable("synthetic"))
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    assert await nsfw_visual.visual_score(source, video_profile, "balanced") is None
    assert await nsfw_visual.visual_score(source, video_profile, "balanced") is None
    worker.assert_awaited_once()
    assert nsfw_visual._failed_until["balanced"] > nsfw_visual.time.monotonic() + 290
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    worker.reset_mock()
    async with nsfw_visual._SLOT:
        assert await nsfw_visual.visual_score(source, video_profile, "balanced") is None
    async with nsfw_visual._MEDIA_SLOT:
        assert await nsfw_visual.visual_score(source, video_profile, "balanced") is None
    worker.assert_not_awaited()


async def test_visual_model_can_identify_ordinary_filename_but_preserves_metadata(monkeypatch, video_profile):
    visual = AsyncMock(return_value=0.96)
    monkeypatch.setattr(nsfw_visual, "visual_score", visual)
    assert await content_classifier.detect("src", "anime", video_profile, visual=False, nsfw_mode="balanced") == ("nsfw", 0.96)
    assert await content_classifier.detect("src", "NSFW", video_profile, visual=False, nsfw_mode="balanced") == ("nsfw", 0.95)
    visual.assert_awaited_once()
    visual.return_value = None
    assert await content_classifier.detect("src", "anime", video_profile, visual=False, nsfw_mode="balanced") == ("anime", 0.95)
    assert await content_classifier.detect("src", "anime", video_profile, visual=False) == ("anime", 0.95)


async def test_cgroup_drop_kills_stalled_worker(tmp_path, monkeypatch):
    # A real local process running a synthetic script, not the model.
    worker = tmp_path / "worker.py"
    worker.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", worker)
    monkeypatch.setattr(nsfw_visual, "read_container_memory", lambda: {"source": "cgroup_v2", "free_bytes": 0})
    async with asyncio.timeout(2):
        with pytest.raises(nsfw_visual.WorkerMemoryPressure):
            await nsfw_visual._run_worker("unused", [0.5], 384)


def test_visual_mode_is_opt_in_and_validated():
    assert intel_settings.DEFAULTS["nsfw_visual_mode"] == "off"
    assert intel_settings.validate("nsfw_visual_mode", "thorough") == "thorough"
    assert "nsfw_visual_mode" in intel_settings.PROFILE_PRESERVED
    with pytest.raises(ValueError):
        intel_settings.validate("nsfw_visual_mode", "unlimited")


@pytest.mark.parametrize("mode, env_key", [
    ("balanced", "ENC_NSFW_MODEL_PATH"), ("thorough", "ENC_NSFW_THOROUGH_MODEL_PATH"),
])
async def test_real_visual_worker_on_safe_synthetic_clip(tmp_path, monkeypatch, mode, env_key):
    if not os.environ.get(env_key) or not shutil.which("ffmpeg"):
        pytest.skip("Pre-provisioned pinned local model and FFmpeg required")
    import subprocess

    source = tmp_path / "safe.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=128x128:d=1",
                    "-c:v", "libx264", "-threads", "1", str(source)], check=True, timeout=15)
    monkeypatch.setattr(nsfw_visual, "read_container_memory", lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    scores = await nsfw_visual._run_worker(source, [0.15, 0.5, 0.8], 384, mode)
    assert isinstance(scores, list) and len(scores) == 3
    assert all(0 <= score <= 1 for score in scores)
    assert nsfw_visual._positive_score(scores) is None

def test_railway_host_fallback_is_not_treated_as_container_headroom(monkeypatch):
    monkeypatch.setenv("RAILWAY_SERVICE_ID", "synthetic")
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "host", "free_bytes": 10 * 1024**3})
    assert not nsfw_visual._headroom(512)
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 600 * 1024**2})
    assert nsfw_visual._headroom(512)

@pytest.mark.skipif(os.name != "posix", reason="Linux worker uses process groups")
async def test_cancelled_visual_worker_is_reaped(tmp_path, monkeypatch):
    worker = tmp_path / "worker.py"
    worker.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", worker)
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    original = asyncio.create_subprocess_exec
    started = asyncio.Event()
    processes = []
    async def tracked(*args, **kwargs):
        proc = await original(*args, **kwargs)
        processes.append(proc)
        started.set()
        return proc
    monkeypatch.setattr(nsfw_visual.asyncio, "create_subprocess_exec", tracked)
    task = asyncio.create_task(nsfw_visual._run_worker("unused", [0.5], 384))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode is not None


@pytest.mark.skipif(os.name != "posix", reason="Linux model cache uses file locks")
def test_model_download_integrity_and_cache_reuse(tmp_path, monkeypatch):
    import hashlib
    import io

    from bot.utils import nsfw_visual_worker as worker

    data = b"synthetic-model-bytes"
    spec = ("tiny.onnx", "https://example.invalid/fixture", len(data),
            hashlib.sha256(data).hexdigest(), "ENC_NSFW_MODEL_PATH")
    monkeypatch.setitem(worker.MODELS, "balanced", spec)
    monkeypatch.delenv("ENC_NSFW_MODEL_PATH", raising=False)
    monkeypatch.setattr(worker.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(worker, "urlopen", lambda *a, **k: io.BytesIO(b"corrupted"))
    with pytest.raises(ValueError, match="checksum"):
        worker._model_path("balanced")
    assert not list(tmp_path.glob("*/tiny.onnx"))
    assert not list(tmp_path.glob("*/tiny.part"))
    monkeypatch.setattr(worker, "urlopen", lambda *a, **k: io.BytesIO(data))
    path = worker._model_path("balanced")
    assert path.read_bytes() == data
    def forbidden(*args, **kwargs):
        raise AssertionError("verified local cache must prevent another download")
    monkeypatch.setattr(worker, "urlopen", forbidden)
    assert worker._model_path("balanced") == path


async def test_no_usable_frames_does_not_disable_next_video(tmp_path, video_profile, monkeypatch):
    source = tmp_path / "media.mp4"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    worker = AsyncMock(side_effect=[[], [0.96]])
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    assert await nsfw_visual.visual_score(source, video_profile, "balanced") is None
    assert await nsfw_visual.visual_score(source, video_profile, "balanced") == 0.96
    assert worker.await_count == 2

async def test_transient_worker_failure_uses_only_short_backoff(tmp_path, video_profile, monkeypatch):
    source = tmp_path / "media.mp4"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    worker = AsyncMock(return_value=None)
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    assert await nsfw_visual.visual_score(source, video_profile, "balanced") is None
    left = nsfw_visual._failed_until["balanced"] - nsfw_visual.time.monotonic()
    assert 10 < left <= 15


async def test_model_setup_exit_is_distinct_from_media_error(tmp_path, monkeypatch):
    worker = tmp_path / "worker.py"
    worker.write_text("raise SystemExit(2)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", worker)
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    with pytest.raises(nsfw_visual.ModelUnavailable):
        await nsfw_visual._run_worker("unused", [0.5], 384)


async def test_preflight_status_only_visible_while_visual_worker_runs(tmp_path, video_profile, monkeypatch):
    source = tmp_path / "media.mp4"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    started = asyncio.Event()
    finish = asyncio.Event()
    async def worker(*args):
        started.set()
        await finish.wait()
        return [0.1]
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    assert nsfw_visual.scan_status() is None
    task = asyncio.create_task(nsfw_visual.visual_score(source, video_profile, "thorough"))
    await asyncio.wait_for(started.wait(), 1)
    assert nsfw_visual.scan_status() == {"kind": "nsfw_visual", "mode": "thorough", "samples": 16}
    finish.set()
    assert await task is None
    assert nsfw_visual.scan_status() is None
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 0})
    assert await nsfw_visual.visual_score(source, video_profile, "thorough") is None
    assert nsfw_visual.scan_status() is None


async def test_cancelled_preflight_clears_dashboard_status(tmp_path, video_profile, monkeypatch):
    source = tmp_path / "media.mp4"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
    started = asyncio.Event()
    async def worker(*args):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    task = asyncio.create_task(nsfw_visual.visual_score(source, video_profile, "balanced"))
    await asyncio.wait_for(started.wait(), 1)
    assert nsfw_visual.scan_status() == {"kind": "nsfw_visual", "mode": "balanced", "samples": 8}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert nsfw_visual.scan_status() is None
