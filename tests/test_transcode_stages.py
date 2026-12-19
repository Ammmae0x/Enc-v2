"""Verify the public facade and the shared job lifetime across stages."""

from unittest.mock import AsyncMock

import pytest

from bot.workers.auto import (
    transcode,
    transcode_download,
    transcode_encode,
    transcode_post,
)


@pytest.mark.parametrize(
    "acquired,encoded", [(False, False), (True, False), (True, True)]
)
async def test_stage_handoff(monkeypatch, acquired, encoded):
    assert all(hasattr(transcode, name) for name in transcode.__all__)
    for module in (transcode_download, transcode_encode, transcode_post):
        assert module.tc is transcode
    acquire, encode = AsyncMock(return_value=acquired), AsyncMock(return_value=encoded)
    deliver, cleanup = AsyncMock(), AsyncMock()
    monkeypatch.setattr(transcode_download, "acquire", acquire)
    monkeypatch.setattr(transcode_encode, "encode_media", encode)
    monkeypatch.setattr(transcode_post, "deliver", deliver)
    monkeypatch.setattr(transcode_post, "cleanup", cleanup)
    await transcode.thing()
    ctx = acquire.await_args.args[0]
    assert isinstance(ctx, transcode.TranscodeJob)
    assert encode.await_count == int(acquired)
    assert deliver.await_count == int(acquired and encoded)
    cleanup.assert_awaited_once_with(ctx)


async def test_encode_policy_hash_preserves_source_version(monkeypatch):
    from bot.utils import video_intel

    ctx = transcode.TranscodeJob(v="v2", name="Test.mkv", dl="downloads/Test.mkv")
    monkeypatch.setattr(video_intel, "enabled", lambda _: True)
    monkeypatch.setattr(
        transcode, "_resolve_encode_template", lambda *_: ("ffmpeg", None, None)
    )
    parse = AsyncMock(side_effect=RuntimeError("stop at parser"))
    monkeypatch.setattr(transcode, "parse", parse)
    with pytest.raises(RuntimeError, match="stop at parser"):
        await transcode_encode.encode_media(ctx)
    assert parse.await_args.kwargs["v"] == ctx.v == "v2"
