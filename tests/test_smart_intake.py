"""Sorting, yt-dlp validation and child process lifecycle. No network required."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot, conf
from bot.utils import ytdlp_utils as yt
from bot.utils.queue_utils import natural_episode_sort_key
from bot.web import api
from bot.web.ops import APIError
from bot.workers.handlers import queue, queue_bulk

URL = "https://93.184.216.34/episode"


@pytest.mark.parametrize(
    "prefix", ["Episode ", "Show S01E", "E", "Show Ep ", "Show - "]
)
def test_natural_episode_sort(prefix):
    names = [f"{prefix}{i}.mkv" for i in (1, 2, 10, 11, 100)]
    unordered = names[2:] + names[:2]
    assert sorted(unordered, key=natural_episode_sort_key) == names


@pytest.mark.parametrize("result", [True, False, OSError(), asyncio.CancelledError()])
async def test_sort_persistence(monkeypatch, result):
    _bot.queue.update({1: ["Active"], 2: ["Show S01E10"], 3: ["Show S01E02"]})
    _bot.batch_queue[2] = [SimpleNamespace(file_list=["Ep 10", "Ep 2"]), {0: 1, 1: 1}]

    async def persist():
        assert queue_lock.owned_by_current_task() and batch_lock.owned_by_current_task()
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(queue, "save2db_queue_and_batches", persist)
    if result is True:
        await api.change("/api/queue/sort", {"mode": "natural", "revision": _bot.queue_version})
        assert list(_bot.queue) == [1, 3, 2] and list(_bot.batch_queue[2][1]) == [1, 0]
    else:
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await queue_bulk.sort_pending("natural")
        assert list(_bot.queue) == [1, 2, 3] and list(_bot.batch_queue[2][1]) == [0, 1]


async def test_sort_priorities_and_sizes(monkeypatch):
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    _bot.queue.update({1: ["active"], 2: ["z"], 3: ["b"], 4: ["a"], 5: ["y"]})
    _bot.queue_meta.update(
        {2: {"priority": 2}, 3: {"size_bytes": 5}, 4: {"size_bytes": 20}}
    )
    await queue_bulk.sort_pending("size")
    assert list(_bot.queue) == [1, 2, 3, 4, 5]
    await queue_bulk.sort_pending("name")
    assert list(_bot.queue) == [1, 2, 4, 3, 5]


async def test_yt_validation(monkeypatch):
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: None)
    with pytest.raises(ValueError, match="not installed"):
        await yt.validate(URL)
    with pytest.raises(APIError):
        await yt.validate("http://10.0.0.1/video")
    with pytest.raises(ValueError, match="height"):
        await yt.validate(URL, 5000)
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: object())
    assert await yt.validate(URL, 2160) == (URL, 2160)
    assert await yt.validate(URL, "best") == (URL, "best")


async def test_dashboard_and_telegram_extractor(monkeypatch):
    monkeypatch.setattr(yt, "validate", AsyncMock(return_value=(URL, 720)))
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    await api.change("/api/queue/enqueue", {"url": URL, "yt": True, "quality": 720})
    key = next(iter(_bot.queue))
    assert (
        _bot.queue_meta[key]["yt_height"] == 720
        and _bot.queue[key][2][2][0] == "yt-dlp"
    )
    from bot.workers.auto.transcode import get_next_processable_job

    assert get_next_processable_job(_bot.queue)[0] == key
    _bot.queue.clear()
    ev = SimpleNamespace(
        chat_id=111,
        sender_id=123456789,
        id=123,
        reply_to=None,
        is_reply=False,
        reply=AsyncMock(),
        client=None,
    )
    monkeypatch.setattr(queue, "user_is_allowed", lambda *_: True)
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(
        queue, "get_leech_name", AsyncMock(side_effect=AssertionError())
    )
    await queue.enleech(ev, "-yt -q 720 " + URL, None)
    assert _bot.queue[(111, 123)][2][2][0] == "yt-dlp"
    assert _bot.queue_meta[(111, 123)]["yt_height"] == 720


async def test_private_stream_is_rejected():
    stream = asyncio.StreamReader()
    stream.feed_data(json.dumps("http://[::1]/m3u8").encode() + b"\n")
    with pytest.raises(APIError):
        await yt._authorize(SimpleNamespace(stdout=stream))


@pytest.mark.parametrize("cancel", [False, True])
async def test_kill_wait_and_cleanup(tmp_path, monkeypatch, cancel):
    target = tmp_path / "video.mp4"
    monkeypatch.setattr(yt, "validate", AsyncMock(return_value=(URL, 720)))
    proc = SimpleNamespace(
        returncode=None,
        stdin=Mock(drain=AsyncMock()),
        stdout=asyncio.StreamReader(),
        kill=Mock(),
        wait=AsyncMock(return_value=-9),
    )

    async def start(*args, cwd, **kwargs):
        from pathlib import Path

        (Path(cwd) / "media.part").write_bytes(b"partial")
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 1)
    monkeypatch.setattr(
        yt.shutil,
        "disk_usage",
        Mock(side_effect=[SimpleNamespace(free=5 << 30), SimpleNamespace(free=1)]),
    )
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await yt.download(URL, target, cancelled=lambda: cancel)
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()
    assert not list(tmp_path.iterdir())


async def test_no_spawn_when_low_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(yt, "validate", AsyncMock(return_value=(URL, 720)))
    monkeypatch.setattr(yt.shutil, "disk_usage", lambda *_: SimpleNamespace(free=1))
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(RuntimeError, match="disk"):
        await yt.download(URL, tmp_path / "video.mkv")
    spawn.assert_not_called()


@pytest.mark.parametrize("height", [0, 720, 1080])
async def test_verify_actual_height_before_publish(tmp_path, monkeypatch, height):
    from pathlib import Path

    target = tmp_path / "out.mkv"
    monkeypatch.setattr(yt, "validate", AsyncMock(return_value=(URL, 720)))
    monkeypatch.setattr(yt, "_guard", AsyncMock())
    monkeypatch.setattr(
        yt, "inspect_local_media", AsyncMock(return_value={"height": height})
    )

    async def spawn(*args, cwd, **kwargs):
        (Path(cwd) / "media").write_bytes(b"media")
        stream = asyncio.StreamReader()
        stream.feed_eof()
        return SimpleNamespace(
            returncode=0,
            stdin=Mock(drain=AsyncMock()),
            stdout=stream,
            wait=AsyncMock(return_value=0),
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    if height == 720:
        assert await yt.download(URL, target) == str(target)
        assert target.read_bytes() == b"media"
    else:
        with pytest.raises(RuntimeError, match="height"):
            await yt.download(URL, target)
        assert not list(tmp_path.iterdir())
