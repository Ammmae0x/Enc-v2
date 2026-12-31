import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from bot.config import _bot
from bot.utils import backup_utils, db_utils, local_db_utils, web_subs
from bot.web import api, intake
from bot.workers.auto import job_control, transcode, transcode_ladder

SUB = "temp/web_subs/" + "a" * 32 + ".srt"
DATA = b"1\n00:00:00,000 --> 00:00:00,800\nUploaded\n"
META = {"web_subtitle": SUB, "subtitle_mode": "softsub"}
JOB = (123456789, 1)
ENTRY = ["show.mkv", (JOB[0], None), ("", "", ("tg", "None"), None, (True, None))]


@pytest.fixture
def portable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    web_subs.store(SUB, DATA)
    raw = backup_utils.build_backup_payload(queue={JOB: ENTRY}, queue_meta={JOB: META})
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    monkeypatch.chdir(fresh)
    return json.loads(
        json.dumps(
            {
                k: raw[k]
                for k in ("schema", "version", "queue", "queue_meta", "web_subtitles")
                if k in raw
            }
        )
    )


@pytest.mark.asyncio
async def test_portable_subtitle_restart(portable, monkeypatch):
    monkeypatch.setattr(local_db_utils, "_state", None)
    monkeypatch.setattr(db_utils, "database", None)
    init = local_db_utils.init_local_db
    close = local_db_utils.close_local_db
    try:
        init("bot_state.sqlite3")
        await backup_utils.preview_portable_backup(portable)
        assert not Path(SUB).exists() and not _bot.queue
        await backup_utils.restore_portable_backup(portable)
        close()
        meta = init("bot_state.sqlite3").read("queue_meta")[JOB]
        assert meta["subtitle_mode"] == "softsub"
        assert Path(meta["web_subtitle"]).read_bytes() == DATA
    finally:
        close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, RuntimeError(), asyncio.CancelledError()])
async def test_subtitle_rollback(portable, monkeypatch, failure):
    async def fail():
        assert Path(SUB).read_bytes() == DATA
        if failure is False:
            return False
        raise failure

    monkeypatch.setattr(db_utils, "save2db", fail)
    with pytest.raises(
        asyncio.CancelledError
        if isinstance(failure, asyncio.CancelledError)
        else RuntimeError
    ):
        await backup_utils.restore_portable_backup(portable)
    assert not Path(SUB).exists() and not _bot.queue and not _bot.queue_meta


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", [True, False])
async def test_missing_subtitle_warning(portable, monkeypatch, unsafe):
    if unsafe:
        Path("temp").symlink_to(Path.cwd().parent / "temp")
    else:
        portable.pop("web_subtitles", None)
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    result = await backup_utils.restore_portable_backup(portable)
    assert not META.keys() & _bot.queue_meta[JOB].keys()
    assert "subtitle" in str(result["warnings"]).lower()


@pytest.mark.parametrize("ext", ["mkv", "mp4"])
@pytest.mark.parametrize("maps", [[], ["-map", "0:v"], ["-map", "0"]])
def test_softsub_sn_ladder(tmp_path, monkeypatch, ext, maps):
    monkeypatch.chdir(tmp_path)
    web_subs.store(SUB, DATA)
    Path("old.srt").write_bytes(DATA.replace(b"Uploaded", b"Original"))
    run = subprocess.check_output
    run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=320x240:d=1",
            "-i",
            "old.srt",
            "-c:v",
            "libx264",
            "src.mkv",
        ]
    )
    out = "out." + ext
    cmd, _ = web_subs.inject(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            "src.mkv",
            *maps,
            "-sn",
            "-vf",
            "crop=300:200",
            out,
        ],
        META,
    )
    for h in (144, 180):
        rung = f"{h}.{ext}"
        run(
            transcode_ladder.apply_ladder_height_to_cmd(
                cmd, h, old_out=out, new_out=rung
            )
        )
        streams = json.loads(
            run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", rung])
        )["streams"]
        assert [s["codec_type"] for s in streams] == ["video", "subtitle"]
        assert streams[0]["height"] == h
        assert b"Uploaded" in run(
            ["ffmpeg", "-v", "error", "-i", rung, "-f", "srt", "-"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["url", "torrent", "restore", "requeue"])
@pytest.mark.parametrize(
    "failure", [None, False, RuntimeError(), asyncio.CancelledError()]
)
async def test_priority_lanes(monkeypatch, route, failure):
    for i, priority in enumerate((0, 2, 0)):
        _bot.queue[i] = ENTRY
        _bot.queue_meta[i] = {"priority": priority}
    if route == "requeue":
        _bot.queue[JOB] = ENTRY
        _bot.queue_meta[JOB] = {"priority": 1}
    before = list(_bot.queue)
    observed = []

    async def save():
        observed.extend(_bot.queue)
        if isinstance(failure, BaseException):
            raise failure
        return failure is None

    monkeypatch.setattr(
        intake,
        "resolve_and_validate_public_http_url",
        AsyncMock(return_value="https://example.org/a.mkv"),
    )
    monkeypatch.setattr(intake, "torrent_backend", lambda: "qbit")
    monkeypatch.setattr(api, "save2db", save)
    monkeypatch.setattr(db_utils, "save2db", save)
    monkeypatch.setattr(transcode, "save2db_queue_and_batches", save)
    try:
        if route == "torrent":
            await intake.enqueue_torrent("clip.torrent", b"d4:infod4:name4:clipee")
        elif route == "url":
            await intake.enqueue_direct_url({}, identity_fn=api.identity, save_fn=save)
        elif route == "requeue":
            await job_control._finish_cancel(SimpleNamespace(queue_id=JOB), True)
        else:
            await backup_utils.restore_portable_backup(
                {"version": 1, "queue": [{"queue_id": 4, "entry": ENTRY}]}
            )
    except (web.HTTPServiceUnavailable, RuntimeError, asyncio.CancelledError):
        assert failure is not None
    assert observed[:2] == [0, 1] and observed[-1] == 2 and len(observed) == 4
    assert list(_bot.queue) == (before if failure is not None else observed)


async def test_paused_ffmpeg_cancel():
    import time

    from bot.workers.encoders.encode import Encoder

    encoder = Encoder("pause-test")
    encoder.process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-v",
        "error",
        "-re",
        "-f",
        "lavfi",
        "-i",
        "color=s=64x64:d=30",
        "-f",
        "null",
        "-",
        start_new_session=True,
    )
    encoder._monotonic_start = time.monotonic()
    try:
        await asyncio.sleep(0.2)
        assert encoder.pause()
        elapsed = encoder._get_active_elapsed_seconds()
        await asyncio.sleep(0.15)
        assert abs(encoder._get_active_elapsed_seconds() - elapsed) < 0.02
        await asyncio.wait_for(encoder._force_kill(grace_timeout=3), 2)
        assert not encoder._is_paused and encoder.process.returncode not in (None, -9)
        assert encoder._get_paused_seconds() >= 0.14
    finally:
        if encoder.process.returncode is None:
            encoder.process.kill()
        await encoder.process.wait()


async def test_pooled_public_resolver(monkeypatch):
    import aiohttp

    from bot.utils import http_pool

    session = await http_pool.get_http_session()
    resolver = session.connector._resolver
    monkeypatch.setattr(
        aiohttp.ThreadedResolver,
        "resolve",
        AsyncMock(return_value=[{"host": "127.0.0.1"}]),
    )
    with pytest.raises(OSError):
        await resolver.resolve("media.example")


def test_login_post_header():
    source = Path("bot/web/login.js").read_text()
    assert '"X-Enc-Dashboard":"1"' in source


async def test_raw_backup_cannot_skip_validation(portable):
    portable["_validated"] = True
    portable["web_subtitles"][SUB] = "invalid!"
    with pytest.raises(ValueError, match="subtitle"):
        await backup_utils.restore_portable_backup(portable, mode="replace")


async def test_subtitle_collision_and_late_failure(portable, monkeypatch):
    from bot.workers.handlers import settings

    web_subs.store(SUB, b"Existing")
    portable["settings"] = {"quiet_mode": not _bot.quiet_mode}
    monkeypatch.setattr(settings, "save_settings_store", lambda **kwargs: False)
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    with pytest.raises(RuntimeError):
        await backup_utils.restore_portable_backup(portable)
    assert not _bot.queue
    assert list(Path(web_subs.ROOT).iterdir()) == [Path(SUB)]
    assert Path(SUB).read_bytes() == b"Existing"


def test_subtitle_export_caps(portable, monkeypatch):
    monkeypatch.setattr(backup_utils, "_SUB_TOTAL_LIMIT", len(DATA))
    other = SUB.replace("a" * 32, "b" * 32)
    for path in (SUB, other):
        web_subs.store(path, DATA)
    meta = {JOB: META, 2: dict(META, web_subtitle=other)}
    assert list(
        backup_utils.build_backup_payload(queue_meta=meta)["web_subtitles"]
    ) == [SUB]
    monkeypatch.setattr(backup_utils, "_SUB_FILE_LIMIT", len(DATA) - 1)
    assert not backup_utils.build_backup_payload(queue_meta=meta)["web_subtitles"]
    assert not backup_utils.validate_backup_payload(portable)[0]


async def test_ladder_priority_and_dns(monkeypatch):
    from bot.workers.handlers import queue

    monkeypatch.setattr(queue, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    event = SimpleNamespace(sender_id=JOB[0], chat_id=JOB[0], id=1, is_reply=False)
    _bot.queue.update({0: ENTRY, 1: ENTRY})
    _bot.queue_meta[1] = {"priority": 0}
    monkeypatch.setattr(
        asyncio.get_running_loop(), "getaddrinfo", AsyncMock(side_effect=OSError())
    )
    await queue.ladder_cmd(event, "720,480 https://media.example/test.mkv", None)
    assert list(_bot.queue) == [0, 1]
    await queue.ladder_cmd(event, "720,480 https://8.8.8.8/test.mkv", None)
    assert list(_bot.queue) == [0, JOB, 1]


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize(
    "failure", [None, False, RuntimeError(), asyncio.CancelledError()]
)
async def test_failed_retry_secondary_store(monkeypatch, single, failure):
    from unittest.mock import Mock

    from bot.workers.handlers import e_callbacks, media_tools

    item = {"queue_id": JOB, "job_entry": ENTRY, "queue_meta": {"priority": 0}}
    _bot.failed_jobs[:] = [item]
    _bot.queue.update({0: ENTRY, 1: ENTRY})
    _bot.queue_meta[1] = {"priority": 0}
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(media_tools, "save2db", save)
    monkeypatch.setattr(db_utils, "save2db", save)
    monkeypatch.setattr(
        transcode,
        "persist_failed_jobs",
        Mock(return_value=failure, side_effect=failure or None),
    )
    try:
        if single:
            monkeypatch.setattr(e_callbacks, "_retry_tokens", {})
            e_callbacks.retry_buttons(item, SimpleNamespace(chat_id=123, id=4))
            token = next(iter(e_callbacks._retry_tokens))
            await e_callbacks.retry_job(JOB[0], 123, 4, f"rjob_m_{token}")
        else:
            await media_tools._requeue_failed_jobs()
    except (media_tools.QueueRetryError, asyncio.CancelledError):
        assert failure is not None
    if failure is None:
        assert list(_bot.queue) == [0, 1, JOB] and not _bot.failed_jobs
    else:
        assert list(_bot.queue) == [0, 1] and JOB not in _bot.queue_meta
        assert _bot.failed_jobs == [item] and save.await_count == 2


@pytest.mark.parametrize("via_api", [False, True])
async def test_episode_sort_undo(monkeypatch, via_api):
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.handlers import queue

    _bot.queue.update({1: ["active"], 2: ["Ep10"], 3: ["upload"], 4: ["Ep02"]})
    info = SimpleNamespace(file_list=["Ep10", "Ep02"])
    _bot.batch_queue[2] = [info, {0: 1, 1: 1}]
    monkeypatch.setattr(queue.einfo, "queue_id", 1)
    monkeypatch.setattr(upload_pipeline, "_in_flight_qids", {3})
    monkeypatch.setattr(
        queue, "save2db_queue_and_batches", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    event = SimpleNamespace(sender_id=JOB[0], reply=AsyncMock())
    if via_api:
        await api.change("/api/queue/sort", {"mode": "natural", "revision": _bot.queue_version})
    else:
        await queue.qbulk_cmd(event, "sort episode")
    assert list(_bot.queue) == [1, 4, 3, 2]
    assert list(_bot.batch_queue[2][1]) == [1, 0]
    _bot.batch_queue[2][1][1] = 0
    _bot.queue_meta[2] = META.copy()
    await queue.qundo_cmd(event, "")
    assert list(_bot.queue) == [1, 2, 3, 4]
    assert list(_bot.batch_queue[2][1].items()) == [(0, 1), (1, 0)]
    assert _bot.queue_meta[2] == META


LOUDNORM_STATS = {
    "input_i": -24,
    "input_tp": -2,
    "input_lra": 7,
    "input_thresh": -34,
    "target_offset": 0.5,
    "target_i": -16,
    "target_tp": -1.5,
    "target_lra": 11,
}


@pytest.mark.parametrize("layout,channels", [("stereo", 2), ("3.0", 3), ("5.1", 6), ("7.1", 8)])
def test_real_loudnorm_preserves_channels(tmp_path, layout, channels):
    from bot.utils.audio_utils import build_loudnorm_filter

    out = tmp_path / "audio.m4a"
    subprocess.check_call(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=duration=1,aformat=channel_layouts={layout}",
            "-af",
            build_loudnorm_filter(LOUDNORM_STATS),
            "-c:a",
            "aac",
            out,
        ]
    )
    audio = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-of",
                "json",
                out,
            ]
        )
    )["streams"][0]
    assert (audio["channels"], audio["sample_rate"]) == (channels, "48000")


@pytest.mark.parametrize("mode", ["softsub", "hardsub"])
def test_real_ladder_image_overlay(tmp_path, monkeypatch, mode):
    from PIL import Image

    from bot.utils.audio_utils import apply_loudnorm_to_ffmpeg_cmd
    from bot.utils.video_filters import (
        apply_visual_restore_to_cmd,
        ensure_compatible_output_container,
        maybe_apply_hdr_tonemap,
    )
    from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd

    monkeypatch.chdir(tmp_path)
    web_subs.store(SUB, DATA)
    os.makedirs("fonts", exist_ok=True)
    Image.new("RGB", (64, 48), "red").save("fonts/logo.png")
    run = subprocess.check_output
    run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=320x240:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-c:v",
            "libx264",
            "in.mkv",
        ]
    )
    meta = dict(META, subtitle_mode=mode)
    cmd = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-i",
        "in.mkv",
        "-map",
        "0:v",
        "-map",
        "0:a",
        "-vf",
        "crop=300:200",
        "-sn",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "out.mp4",
    ]
    cmd, tone = maybe_apply_hdr_tonemap(
        cmd,
        {
            "color_transfer": "smpte2084",
            "color_primaries": "bt2020",
            "color_space": "bt2020nc",
        },
        hdr_mode="hable",
    )
    cmd, restore = apply_visual_restore_to_cmd(cmd, "denoise")
    if mode == "hardsub":
        cmd, _ = web_subs.inject(cmd, meta)
    cmd, watermark = apply_watermark_to_ffmpeg_cmd(
        cmd, {"mode": "image", "image_path": "fonts/logo.png"}
    )
    cmd, norm = apply_loudnorm_to_ffmpeg_cmd(
        cmd,
        LOUDNORM_STATS,
        audio_stream_indices=[1],
    )
    assert tone and restore and watermark and norm
    cmd, out, _ = ensure_compatible_output_container(cmd, "out.mp4")
    if mode == "softsub":
        cmd, _ = web_subs.inject(cmd, meta)
    run(transcode_ladder.apply_ladder_height_to_cmd(cmd, 144))
    streams = json.loads(
        run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", out])
    )["streams"]
    audio = next(st for st in streams if st["codec_type"] == "audio")
    assert (audio["codec_name"], audio["channels"], audio["sample_rate"]) == ("aac", 1, "48000")
    assert next(st["height"] for st in streams if st["codec_type"] == "video") == 144
    assert sorted(st["codec_type"] for st in streams) == (
        ["audio", "subtitle", "video"] if mode == "softsub" else ["audio", "video"]
    )


def test_image_only_ladder(tmp_path, monkeypatch):
    from PIL import Image

    from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd

    monkeypatch.chdir(tmp_path)
    os.makedirs("fonts", exist_ok=True)
    Image.new("RGB", (64, 48), "red").save("fonts/logo.png")
    cmd, _ = apply_watermark_to_ffmpeg_cmd(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=320x240:d=0.2",
            "out.mkv",
        ],
        {"mode": "image", "image_path": "fonts/logo.png"},
    )
    subprocess.check_call(transcode_ladder.apply_ladder_height_to_cmd(cmd, 144))
    assert (
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=height",
                "-of",
                "csv=p=0",
                "out.mkv",
            ]
        ).strip()
        == b"144"
    )


async def test_cancel_while_writing_subtitle(portable, monkeypatch):
    import threading

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    original = web_subs.store

    def blocked(path, data):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        original(path, data)

    monkeypatch.setattr(web_subs, "store", blocked)
    task = asyncio.create_task(backup_utils.restore_portable_backup(portable))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _bot.queue and not _bot.queue_meta and not Path(SUB).exists()
