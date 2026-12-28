"""Local regression tests for ladder, media intake, disk and proxy guards."""

import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import conf
from bot.utils import compare_utils, http_pool
from bot.web import server
from bot.workers.auto import pipeline
from bot.workers.auto import transcode_ladder as ladder
from bot.workers.downloaders.download import Downloader
from bot.workers.handlers import media_tools, rebut
from tests.dashboard_client import dashboard_post


@pytest.mark.parametrize(
    "result",
    ["upload_failed", False, None, "unknown", 1, "shutdown", "cancelled", "upload_retryable", True, "ok"],
)
async def test_ladder_delivery_and_html(tmp_path, result):
    deliver = AsyncMock(return_value=result)
    checkpoint = Mock()
    out = str(tmp_path / "out.mkv")
    report = await ladder.run_ladder_job(
        dl_path="in.mkv",
        requested_rungs=[720, 480],
        completed_rungs=[720],
        src_height=720,
        base_cmd=["ffmpeg", "-i", "in.mkv", out],
        base_out=out,
        base_caption=None,
        encode_fn=AsyncMock(return_value="ok"),
        deliver_fn=deliver,
        caption_fn=AsyncMock(return_value=("<i>Episode</i>", "html")),
        checkpoint_fn=checkpoint,
    )
    assert deliver.await_args.args[1] == "<b>[480p]</b> <i>Episode</i>"
    if result is True or result == "ok":
        assert report["all_done"] and report["delivered_rungs"] == [480]
        checkpoint.assert_called_once_with([480, 720], 1, {})
        assert report["total_output_bytes"] is None
    else:
        assert report["status"] == "upload_failed" and report["failed_rung"] == 480
        assert not report["all_done"] and report["completed_rungs"] == [720]
        assert report["delivered_rungs"] == []
        assert report["delivery_status"] == result
        checkpoint.assert_not_called()


def test_ladder_labeled_overlay():
    graph = "[0:v][1:v]overlay=10:10[vout]"
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-filter_complex_threads",
        "1",
        "-f",
        "lavfi",
        "-i",
        "color=black:s=320x240",
        "-f",
        "lavfi",
        "-i",
        "color=white:s=32x32",
        "-filter_complex",
        graph,
        "-map",
        "[vout]",
        "-frames:v",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-",
    ]
    scaled = ladder.apply_ladder_height_to_cmd(cmd, 144)
    assert "[0:v][1:v]overlay=10:10,scale=-2:144[vout]" in scaled
    if shutil.which("ffmpeg"):
        data = subprocess.check_output(scaled, timeout=15)
        assert len(data) == 192 * 144 * 3 // 2
    cmd[cmd.index(graph)] = "[0:v]hflip[rot];[rot][1:v]overlay[out];[0:a]anull[a]"
    assert (
        "[0:v]hflip[rot];[rot][1:v]overlay,scale=-2:144[out];[0:a]anull[a]"
        in ladder.apply_ladder_height_to_cmd(cmd, 144)
    )


@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.parametrize("url", ["http://127.0.0.1/test", "https://unresolved.example/a"])
async def test_media_source_rejects_unsafe_urls(monkeypatch, tmp_path, reply, url):
    event = NS(
        sender_id=1, chat_id=1, id=1, is_reply=reply, get_reply_message=AsyncMock(return_value=NS(id=2))
    )
    target = NS(text=url)
    client = NS(get_messages=AsyncMock(return_value=target))
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(side_effect=OSError()))
    monkeypatch.setattr(media_tools, "edit_message", AsyncMock())
    monkeypatch.setattr(media_tools, "probe_media_details", AsyncMock())
    monkeypatch.setattr(media_tools, "downloader", Mock())
    res = await media_tools._acquire_media_source(
        event, [] if reply else [url], client, str(tmp_path), NS(id=3)
    )
    assert res == (None, None, None, target)
    assert "rejected" in media_tools.edit_message.await_args.args[1]
    media_tools.probe_media_details.assert_not_awaited()
    media_tools.downloader.assert_not_called()


@pytest.mark.parametrize("first", ["http://127.0.0.1/file", "42"])
async def test_compare_validates_both_url_paths(monkeypatch, first):
    event = NS(sender_id=123456789, chat_id=12, is_reply=False)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock())
    monkeypatch.setattr(media_tools, "logger", AsyncMock())
    monkeypatch.setattr(media_tools, "edit_message", AsyncMock())
    monkeypatch.setattr(
        media_tools, "_resolve_pyro_message", AsyncMock(return_value=NS(text="http://127.0.0.1/file"))
    )
    monkeypatch.setattr(compare_utils, "run_quality_comparison", AsyncMock())
    await media_tools.compare_cmd(event, f"{first} https://8.8.8.8/video", None)
    compare_utils.run_quality_comparison.assert_not_awaited()
    assert "loopback" in media_tools.edit_message.await_args.args[1]


@pytest.mark.parametrize(
    "handler", [rebut.getminfo, rebut.en_mux, rebut.en_download, rebut.en_rename, rebut.en_upload]
)
async def test_media_commands_reject_private_link(monkeypatch, handler, tmp_path):
    monkeypatch.chdir(tmp_path)
    url = "http://127.0.0.1/file.mkv"
    event = NS(
        sender_id=123456789,
        chat_id=1,
        id=1,
        is_reply=True,
        reply_to=None,
        reply=AsyncMock(),
        get_reply_message=AsyncMock(return_value=NS(id=2)),
    )
    msg = NS(text=url, document=None, reply=AsyncMock(), empty=False)
    client = NS(get_messages=AsyncMock(return_value=msg))
    monkeypatch.setattr(rebut, "logger", AsyncMock())
    monkeypatch.setattr(rebut, "downloader", Mock())
    monkeypatch.setattr(rebut, "get_leech_name", AsyncMock())
    await handler(event, url if handler is rebut.en_upload else "", client)
    assert "rejected" in event.reply.await_args.args[0]
    rebut.downloader.assert_not_called()
    rebut.get_leech_name.assert_not_awaited()


@pytest.mark.parametrize("length", [100000000, None])
async def test_http_disk_guard(monkeypatch, tmp_path, length):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 1)
    import threading

    loop_thread = threading.get_ident()
    space = iter([(1 << 30) + (9 << 20), 1])

    def free_space(_folder):
        assert threading.get_ident() != loop_thread
        return NS(free=next(space))

    monkeypatch.setattr(shutil, "disk_usage", Mock(side_effect=free_space))

    async def chunks(size):
        for _ in range(33):
            yield b"x" * size

    resp = NS(
        status=200,
        content_length=length,
        raise_for_status=Mock(),
        content=NS(iter_chunked=Mock(side_effect=chunks)),
    )
    ctx = AsyncMock()
    ctx.__aenter__.return_value = resp
    monkeypatch.setattr(
        http_pool, "get_http_session", AsyncMock(return_value=NS(get=Mock(return_value=ctx)))
    )
    obj = NS(uri="https://8.8.8.8/movie", dl_folder="downloads/", is_cancelled=False)
    with pytest.raises(RuntimeError, match="disk space"):
        await Downloader._download_http_direct(obj, "a.mkv", None)
    assert not list(Path("downloads").iterdir())
    assert resp.content.iter_chunked.call_count == int(length is None)
    assert shutil.disk_usage.call_count == (2 if length is None else 1)


def test_proxy_rate_limit_key(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8")
    request = NS(remote="10.2.3.4", headers={"X-Forwarded-For": "bad, 2001:db8::01, 10.1.1.1"})
    assert server._client_rate_limit_key(request) == "2001:db8::/64"
    request.headers["X-Forwarded-For"] = "invalid"
    assert server._client_rate_limit_key(request) == "10.2.3.4"
    request.remote = "192.0.2.1"
    request.headers["X-Forwarded-For"] = "8.8.8.8"
    assert server._client_rate_limit_key(request) == "192.0.2.1"
    request.remote = None
    assert server._client_rate_limit_key(request) == "unknown"


async def test_cover_cleanup_confined_to_temp(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    Path("temp").mkdir()
    outside = Path("poster.jpg")
    outside.touch()
    link = Path("temp/external")
    link.symlink_to(outside.resolve())
    mgr = pipeline.UploadPipelineManager()
    for path in [outside, link, Path("temp/../poster.jpg")]:
        pipeline.cleanup_video_cover(str(path))
        assert path.exists()
    cover = Path("temp/cover.jpg")
    cover.touch()
    ctx = pipeline.UploadJobContext(
        None, 1, 1, 1, "x", "video", "v.mkv", "out", video_cover_override=str(cover)
    )
    mgr._custom_processor = AsyncMock(side_effect=RuntimeError("upload failed"))
    await mgr.enqueue(ctx)
    assert await mgr.wait_until_idle(timeout=2)
    assert not cover.exists()
    await mgr.shutdown()
    assert not cover.exists()
    cover.touch()
    with pytest.raises(pipeline.PipelineShuttingDownError):
        await mgr.enqueue(ctx)
    assert not cover.exists()


async def test_proxy_buckets_and_null_origin(monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1")
    async with TestClient(TestServer(server.create_app("secret"))) as client:
        first = {"X-Forwarded-For": "192.0.2.1"}
        second = {"X-Forwarded-For": "192.0.2.2"}
        for headers, status in [(first, 401)] * 5 + [(first, 429), (second, 401)]:
            login = await dashboard_post(client, "/login", json={"token": "wrong"}, headers=headers)
            assert login.status == status
            bearer = await client.get(
                "/api/overview", headers={**headers, "Authorization": "Bearer wrong"}
            )
            assert bearer.status == status
        headers = {**second, "Origin": "null", "Authorization": "Bearer secret"}
        assert (await dashboard_post(client, "/login", json={"token": "secret"}, headers=headers)).status == 403
        for path in ["/api/queue/pause", "/logout"]:
            assert (await dashboard_post(client, path, json={}, headers=headers)).status == 403
        assert (await client.get("/api/overview", headers=headers)).status == 403
