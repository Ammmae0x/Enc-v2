import asyncio
import gzip
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from PIL import Image

from bot.config import _bot, conf
from bot.utils import bot_utils, os_utils
from bot.utils import journal_utils as journal
from bot.utils.download_utils import download_atomic
from bot.utils.frame_selection import luminance, select_frame
from bot.workers.auto import maintenance
from bot.workers.handlers import queue, settings
from bot.workers.handlers.queue_backup import read_backup


async def test_maintenance_live(monkeypatch, tmp_path):
    scheduler = AsyncIOScheduler()
    for key in settings.intel_settings.MAINTENANCE:
        monkeypatch.setattr(
            _bot, key, settings.intel_settings.DEFAULTS[key], raising=False
        )
    try:
        maintenance.configure(scheduler)
        assert not scheduler.get_job("owner_backup")
        assert scheduler.get_job("orphan_cleanup")
        for k, v in (
            ("auto_backup_enabled", True),
            ("auto_backup_interval_hours", 6),
            ("orphan_cleanup_interval_hours", 0),
        ):
            settings.update_runtime_setting(k, v, persist=False)
        assert (
            scheduler.get_job("owner_backup").trigger.interval.total_seconds() == 21600
        )
        assert not scheduler.get_job("orphan_cleanup")
        settings.apply_profile("safe_default", tmp_path / "settings.json")
        assert _bot.auto_backup_enabled and not _bot.orphan_cleanup_interval_hours
        assert "auto_backup_enabled" in settings.intel_panel("maintenance")[0]
        with pytest.raises(ValueError):
            settings.update_runtime_setting(
                "auto_backup_interval_hours", 5, persist=False
            )
    finally:
        maintenance.stop()


async def test_owner_backup(monkeypatch):
    owner = int(str(conf.OWNER).split()[0])
    paths = []

    async def send(**kwargs):
        assert kwargs["chat_id"] == owner
        target = Path(kwargs["document"])
        paths.append(target)
        assert "UTC" in kwargs["caption"]
        backup = json.loads(read_backup(target, 25 * 1024**2))
        assert {
            "settings",
            "queue",
            "queue_meta",
            "failed_jobs",
            "batch_queue",
            "presets",
            "autorules",
        } <= backup.keys()
        assert maintenance._backup_lock.locked()

    client = SimpleNamespace(send_document=AsyncMock(side_effect=send))
    await queue.qexport_cmd(
        SimpleNamespace(sender_id=owner, chat_id=-111), "dm", client
    )
    assert len(paths) == 1 and not paths[0].exists()
    with pytest.raises(PermissionError):
        await maintenance.send_backup(-1, client)

    async def fail(**kwargs):
        paths.append(Path(kwargs["document"]))
        raise TimeoutError

    client.send_document.side_effect = fail
    with pytest.raises(TimeoutError):
        await maintenance.send_backup(owner, client)
    assert len(paths) == 2 and not paths[-1].exists()


def test_decompression_limit(tmp_path):
    path = tmp_path / "payload.json.gz"
    path.write_bytes(gzip.compress(b" " * 10000))
    with pytest.raises(ValueError):
        read_backup(path, 100)


@pytest.mark.parametrize(
    "levels,chosen", [([12], 0), ([1, 44], 3), ([0, 6, 4], 3), ([0, 2, 4], 6)]
)
async def test_frame_selection(levels, chosen, tmp_path, monkeypatch):
    monkeypatch.setattr(_bot, "smart_frame_avoid_black", True, raising=False)
    output = tmp_path / "sample.png"

    async def extract(at, dest):
        with Image.new("L", (20, 20), levels[int(at / 3)]) as im:
            im.save(dest, format="PNG")
        return True

    assert await select_frame(extract, 0, 20, output) == (True, chosen)
    assert luminance(output) == max(levels)
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.integration
async def test_checkpoint_real_media(tmp_path, monkeypatch):
    from bot.utils.screenshot_utils import _extract_frame

    source = tmp_path / "source.mp4"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=black:s=160x120:r=10:d=2",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x120:r=10:d=5",
            "-filter_complex",
            "concat=n=2:v=1:a=0",
            "-c:v",
            "mpeg4",
            "-movflags",
            "+faststart",
            str(source),
        ],
        check=True,
    )

    async def extract(at, dest):
        return await _extract_frame(str(source), at, str(dest))

    assert await select_frame(extract, 0, 7, str(tmp_path / "out.jpg")) == (True, 3)
    out = tmp_path / "out.mp4"
    out.write_bytes(source.read_bytes()[: source.stat().st_size // 3])
    monkeypatch.setattr(journal, "JOURNAL_FILE", str(tmp_path / "journal"))
    q = (1, 2)
    entry = journal.record_checkpoint(
        q, "ENCODED", dl_path=str(source), out_path=str(out), completed_passes=[1]
    )
    fixed = await journal.verify_checkpoint_integrity(entry)
    assert fixed["stage"] == "DOWNLOADED" and fixed["completed_passes"] == [1]
    assert journal.load_valid_checkpoint(q) == fixed
    out.write_bytes(source.read_bytes())
    entry = journal.record_checkpoint(
        q, "ENCODED", dl_path=str(source), out_path=str(out), uploaded_target="telegram"
    )
    source.unlink()
    assert (await journal.verify_checkpoint_integrity(entry))["uploaded_targets"] == [
        "telegram"
    ]
    out.unlink()
    assert await journal.verify_checkpoint_integrity(entry) is None


async def test_checkpoint_race(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "JOURNAL_FILE", str(tmp_path / "journal"))
    src = tmp_path / "src"
    src.write_bytes(b"test")
    entry = journal.record_checkpoint((1, 2), "DOWNLOADED", dl_path=str(src))

    async def changed(*args, **kwargs):
        journal.record_checkpoint((1, 2), "ENCODED", out_path=str(src))
        return False, None

    with pytest.raises(journal.CheckpointDeferred):
        await journal.verify_checkpoint_integrity(entry, validator=changed)
    assert journal.load_valid_checkpoint((1, 2))["stage"] == "ENCODED"


async def test_network_timeout_and_shared_token(tmp_path, monkeypatch):
    from bot.utils import download_utils

    target = tmp_path / "dl"
    target.write_bytes(b"old")
    monkeypatch.setattr(
        download_utils, "get_http_session", AsyncMock(side_effect=TimeoutError)
    )
    assert not await download_atomic("https://example.org/thumb", target)
    assert target.read_bytes() == b"old"
    monkeypatch.setattr(bot_utils.tgp_client, "access_token", None)
    request = AsyncMock(return_value=True)
    monkeypatch.setattr(bot_utils, "_request_token", request)
    assert all(await asyncio.gather(*(bot_utils.ensure_token() for _ in range(5))))
    request.assert_awaited_once()


def test_cleanup_protects_parents(tmp_path, monkeypatch):
    from bot.workers.downloaders.dl_helpers import prefetch_manager

    monkeypatch.chdir(tmp_path)
    root = Path("downloads")
    child = root / ".prefetch" / "item"
    child.parent.mkdir(parents=True)
    child.write_bytes(b"active")
    monkeypatch.setattr(prefetch_manager, "ready", {1: {"ready_path": str(child)}})
    (root / "stale").write_bytes(b"orphan")
    (root / "link").symlink_to(child.absolute())
    assert os_utils.clean_inactive_workspace_dirs() == (1, 6)
    assert child.exists() and (root / "link").is_symlink()


async def test_streaming_atomic_replace_and_limits(tmp_path, aiohttp_server, monkeypatch):
    from aiohttp import web
    from bot.web import intake

    async def _allow_local(url, **_kw):
        return str(url)

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", _allow_local)

    async def response(request):
        return web.Response(body=b"new-data")

    app = web.Application()
    app.router.add_get("/file", response)
    server = await aiohttp_server(app)
    target = tmp_path / "target.jpg"
    target.write_bytes(b"old")
    assert not await download_atomic(server.make_url("/file"), target, limit=2)
    assert not await download_atomic(server.make_url("/missing"), target)
    assert target.read_bytes() == b"old"
    assert await download_atomic(server.make_url("/file"), target)
    assert target.read_bytes() == b"new-data"
    assert list(tmp_path.iterdir()) == [target]


async def test_cancel_private_backup(monkeypatch):
    started = asyncio.Event()
    docs = []

    async def block(**kwargs):
        docs.append(Path(kwargs["document"]))
        started.set()
        await asyncio.Event().wait()

    owner = str(conf.OWNER).split()[0]
    task = bot_utils.track_background_task(
        maintenance.send_backup(owner, SimpleNamespace(send_document=block)),
        name="test_backup",
    )
    await asyncio.wait_for(started.wait(), 5)
    assert task in bot_utils._BACKGROUND_TASKS
    with pytest.raises(RuntimeError, match="already running"):
        await maintenance.send_backup(owner)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not docs[0].exists()
    assert not maintenance._backup_lock.locked()


async def test_probe_timeout_retains_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "JOURNAL_FILE", str(tmp_path / "journal"))
    src = tmp_path / "input.mkv"
    src.write_bytes(b"x" * 2000)
    entry = journal.record_checkpoint((1, 2), "DOWNLOADED", dl_path=str(src))

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffprobe", 10)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(journal.CheckpointDeferred):
        await journal.verify_checkpoint_integrity(entry)
    assert journal.load_valid_checkpoint((1, 2)) == entry


def test_cleanup_fails_closed(tmp_path, monkeypatch):
    from bot.utils import queue_utils

    monkeypatch.chdir(tmp_path)
    target = Path("downloads/video")
    target.parent.mkdir()
    target.write_bytes(b"in use")

    def fail(**kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(queue_utils, "get_protected_runtime_paths", fail)
    assert os_utils.clean_inactive_workspace_dirs() == (0, 0)
    assert target.exists()
