"""The caption should not lose chapters that were already probed successfully."""

from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import frame_selection, media_profile
from bot.workers.auto.transcode_delivery import _build_effective_job_caption


@pytest.mark.asyncio
@pytest.mark.parametrize("has_output_chapters", [True, False, None])
async def test_caption_uses_output_chapters_without_reprobing(monkeypatch, tmp_path, has_output_chapters):
    path = tmp_path / "scene.mkv"
    path.write_bytes(b"mocked media")
    recorded = [
        {"start": 15.0, "end": 30.0, "title": "Second"},
        {"start": 0.0, "end": 15.0, "title": "First"},
    ] if has_output_chapters else []
    profile = {"duration": 30.0, "streams": [{"codec_type": "video"}], "chapters": recorded}
    main_probe = AsyncMock(return_value=profile if has_output_chapters is not None else {"chapters": []})
    retry = AsyncMock(return_value=[
        {"start": 0.0, "end": 30.0, "title": "Recovered"},
    ] if has_output_chapters is None else [])
    monkeypatch.setattr(_bot, "caption_template", "{title}{?chapters}\n{chapters}{/chapters}")
    monkeypatch.setattr(media_profile, "probe_media_profile", main_probe)
    monkeypatch.setattr(frame_selection, "extract_video_chapters", retry)

    _, context, _ = await _build_effective_job_caption(
        name="scene.mkv", fname="scene.mkv", out=str(path), title="Scene",
        sn=None, epi=None, ani=False, v=None, f=None, n=None,
        param_file="ffmpeg.txt", parse_extra={},
        src_meta={"chapters": [{"start": 0, "end": 30, "title": "Removed chapter"}]},
        input_bytes=100, output_bytes=50, encode_seconds=2, preset_name="fast720",
        nani='ffmpeg -i "{}" -c:v libx264 "{}"', smart_remuxed=False,
    )

    main_probe.assert_awaited_once()
    if has_output_chapters is None:
        assert context["chapters"] == "00:00 Recovered"
        retry.assert_awaited_once_with(str(path))
    else:
        assert context["chapters"] == ("00:00 First\n00:15 Second" if recorded else "")
        retry.assert_not_awaited()
