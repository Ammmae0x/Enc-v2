"""Live preview must belong to the telemetry's actual encode attempt."""
import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from bot.web import api, media
from bot.workers.encoders.encode import Encoder


def encoder(token, path):
    return SimpleNamespace(
        dashboard_preview_id=token, _input_file=path,
        _progress_state=SimpleNamespace(get_processed_seconds=lambda: 1),
    )


async def test_stale_telemetry_cannot_request_successor_preview(monkeypatch):
    active = [encoder("next-attempt", "next.mkv")]
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: active)
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    frame = AsyncMock(return_value=b"next-picture")
    monkeypatch.setattr(media, "frame", frame)
    with pytest.raises(web.HTTPConflict):
        await media.preview(SimpleNamespace(query={"preview_id": "old-attempt"}))
    frame.assert_not_awaited()
    response = await media.preview(SimpleNamespace(query={"preview_id": "next-attempt"}))
    assert response.body == b"next-picture"


@pytest.mark.parametrize("reuse_encoder", [False, True])
async def test_attempt_change_during_extraction_discards_old_frame(monkeypatch, reuse_encoder):
    active = [encoder("old-attempt", "old.mkv")]
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: active)
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    async def frame(path, seconds):
        if path == "old.mkv":
            if reuse_encoder:
                active[0].dashboard_preview_id = "next-attempt"
                active[0]._input_file = "next.mkv"
            else:
                active[0] = encoder("next-attempt", "next.mkv")
        return path.encode()

    monkeypatch.setattr(media, "frame", frame)
    with pytest.raises(web.HTTPConflict):
        await media.preview(SimpleNamespace(query={"preview_id": "old-attempt"}))
    assert media.preview_cache is None
    response = await media.preview(SimpleNamespace(query={"preview_id": "next-attempt"}))
    assert response.body == b"next.mkv"



async def test_overview_publishes_distinct_attempt_ids_for_same_job(monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg tools not installed")
    tokens = []
    for _ in range(2):
        enc = Encoder("same-job-preview-fixture", duration=0.5)
        monkeypatch.setattr(enc, "_send_final_progress", AsyncMock())
        monkeypatch.setattr(api, "get_all_active_encoders", lambda enc=enc: [enc])
        await enc.start([
            "ffmpeg", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=0.5",
            "-c:v", "libx264", "-threads", "1", "-f", "null", "-",
        ])
        try:
            token = api.overview()["active_job"]["preview_id"]
            assert token == enc.dashboard_preview_id
            tokens.append(token)
        finally:
            await enc.await_completion()
        assert enc.process.returncode == 0
    assert all(len(token) == 32 for token in tokens)
    assert tokens[0] != tokens[1]


def test_live_preview_binds_request_and_resets_on_new_attempt():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/live_preview_generation_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )


def test_live_preview_source_conflict_clears_obsolete_image():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/live_preview_source_conflict_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )


def test_live_preview_preserves_complete_portrait_frame():
    root = Path(__file__).resolve().parents[1]
    css = (root / "bot/web/app.css").read_text()
    # Intrinsic grid track sizing must not grow the image beyond the clipped
    # viewport. Absolute containment makes the displayed box definite.
    image_rule = css.split(".live-frame-xl{", 1)[1].split("}", 1)[0]
    assert "position:absolute" in image_rule
    assert "inset:0" in image_rule
    assert "object-fit:contain" in image_rule
    stage_rule = css.split(".live-stage{", 1)[1].split("}", 1)[0]
    assert "max-height:" in stage_rule
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer tests")
    subprocess.run(
        [node, str(root / "tests/live_preview_orientation_regression.cjs"),
         str(root / "bot/web/app.js")], check=True, timeout=15,
    )


@pytest.mark.parametrize("replace_same_path", [False, True])
async def test_source_change_during_extraction_discards_frame(monkeypatch, tmp_path, replace_same_path):
    source = tmp_path / "original.mkv"
    next_source = tmp_path / "replacement.mkv"
    source.write_bytes(b"source")
    next_source.write_bytes(b"replacement")
    active = [encoder("same-attempt", str(source))]
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: active)
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    calls = []

    async def frame(path, seconds):
        calls.append(path)
        if len(calls) == 1:
            if replace_same_path:
                next_source.replace(source)
            else:
                active[0]._input_file = str(next_source)
            return b"old-picture"
        return b"new-picture"

    monkeypatch.setattr(media, "frame", frame)
    request = SimpleNamespace(query={"preview_id": "same-attempt"})
    with pytest.raises(web.HTTPConflict):
        await media.preview(request)
    assert media.preview_cache is None
    assert (await media.preview(request)).body == b"new-picture"
    assert calls[-1] == str(source if replace_same_path else next_source)


async def test_source_change_during_seek_skips_stale_extraction(monkeypatch, tmp_path):
    source = tmp_path / "original.mkv"
    replacement = tmp_path / "replacement.mkv"
    source.write_bytes(b"source")
    replacement.write_bytes(b"replacement")
    active = [encoder("same-attempt", str(source))]
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: active)
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    async def seek(path, seconds):
        assert path == str(source)
        active[0]._input_file = str(replacement)
        return seconds

    monkeypatch.setattr(media, "_preview_seek_seconds", seek)
    frame = AsyncMock()
    monkeypatch.setattr(media, "frame", frame)
    with pytest.raises(web.HTTPConflict):
        await media.preview(SimpleNamespace(query={"preview_id": "same-attempt"}))
    frame.assert_not_awaited()
