"""Regression tests covering critical fixes from the 5-stage forensic remediation."""

from __future__ import annotations

import asyncio
import logging
import os
import pickle
import shutil
import socket
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import _LoopBoundLock, batch_lock, rss_dict_lock
from bot.config import _bot, conf
from bot.utils import (
    audio_utils,
    backup_utils,
    db_utils,
    frame_selection,
    local_db_utils,
    log_utils,
    media_profile,
    preset_utils,
    quality_utils,
    telemetry,
    video_filters,
    video_intel,
)
from bot.utils.pyro_compat import PyroEventAdapter
from bot.utils.sqlite_state import State
from bot.web import intake, server
from bot.workers.auto import transcode_ladder, transcode_retry
from bot.workers.downloaders.download import Downloader
from bot.workers.encoders import encode_cmd
from bot.workers.handlers import queue as queue_handler
from bot.workers.uploaders import coordinator, upload
from tests.dashboard_client import dashboard_post

SECRET = "forensic-test-secret"
AUTH = {"Authorization": "Bearer " + SECRET}


# ----------------------------------------------------------------------
# Stage 1: Web security, SSRF, RCE, Bearer throttle, SSE & log scrubbing
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_cmd",
    [
        "nice -n 10 ffmpeg -i {} -c:v libx265 {} -y",
        "env -S ffmpeg -i {} -c:v libx265 {} -y",
        "ffmpeg -i {} -metadata title=$(id) {} -y",
        "ffmpeg -i {} -metadata title=`id` {} -y",
        "ffmpeg -i {} -filter_complex_script /etc/passwd {} -y",
        "ffmpeg -i {} -vstats_file /tmp/x {} -y",
        "ffmpeg -i {} -passlogfile /tmp/p {} -y",
        "ffmpeg -i {} -report {} -y",
        "ffmpeg -i {} -f tee {} -y",
        "ffmpeg -i {} -i /etc/passwd {} -y",
        "ffmpeg -i http://169.254.169.254/a {} -y",
        "ffmpeg -i {} -c:v copy {} out2.mkv -y",
    ],
)
@pytest.mark.asyncio
async def test_validate_ffmpeg_template_blocks_rce_and_wrappers(bad_cmd):
    ok, _elapsed, detail = await preset_utils.validate_ffmpeg_template(bad_cmd)
    assert ok is False and detail


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://user:pass@cdn.example.com/a.mkv",
        "https://cdn.example.com\\@127.0.0.1/a.mkv",
        "https://１２７。０。０。１/a.mkv",
        "http://[64:ff9b::7f00:1]/a.mkv",
        "http://[2002:7f00:0001::]/a.mkv",
    ],
)
def test_validate_public_http_url_hardened(bad_url):
    with pytest.raises(Exception):
        intake.validate_public_http_url(bad_url)


@pytest.mark.asyncio
async def test_resolve_ssrf_blocks_private_dns(monkeypatch):
    loop = asyncio.get_running_loop()

    async def _fake_gai(host, port, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or 80)))]

    monkeypatch.setattr(loop, "getaddrinfo", _fake_gai)
    with pytest.raises(Exception, match="private|loopback"):
        await intake.resolve_and_validate_public_http_url(
            "https://rebind.example.com/file.mkv", fail_closed_on_dns_error=True
        )


@pytest.mark.asyncio
async def test_web_bearer_rate_limit_405_allow_and_origin_null():
    async with TestClient(TestServer(server.create_app(SECRET))) as client:
        # 405 preserves Allow header and security headers
        r_405 = await client.get("/api/queue/pause", headers=AUTH)
        assert r_405.status == 405
        assert "Allow" in r_405.headers
        assert r_405.headers.get("X-Content-Type-Options") == "nosniff"

        # Valid login followed by null origins on /api/* and /logout
        r_login = await dashboard_post(client,
            "/login", data={"token": SECRET}, headers={}, allow_redirects=False
        )
        assert r_login.status == 303
        assert (
            await dashboard_post(client,
                "/api/queue/pause", json={}, headers={"Origin": "null", "X-Enc-Dashboard": "1"}
            )
        ).status == 403
        assert (
            await dashboard_post(client, "/logout", headers={"Origin": "null", "X-Enc-Dashboard": "1"})
        ).status == 403

        # Bearer failure rate limit: 5 failures -> 429 on 6th
        for _ in range(5):
            r = await client.get("/api/overview", headers={"Authorization": "Bearer wrong"})
            assert r.status == 401
        r_lim = await client.get("/api/overview", headers={"Authorization": "Bearer wrong"})
        assert r_lim.status == 429


def test_app_js_security_and_sse_backoff():
    from tests.dashboard_source import read_dashboard_js

    js = read_dashboard_js()
    ops_py = Path("bot/web/ops.py").read_text() + Path("bot/web/ops_history.py").read_text()
    assert "innerHTML" not in js and "outerHTML" not in js and "eval(" not in js
    assert "schedulePoll(true)" in js
    assert "/api/history/export" in js
    assert "_CSV_FORMULA_TRIGGERS" in ops_py and "def _csv_safe_cell" in ops_py


def test_root_log_scrub_filter_redacts_secrets():
    flt = log_utils._SecretScrubFilter()
    rec = logging.LogRecord(
        "test",
        logging.INFO,
        __file__,
        1,
        "token=%s",
        ("123456789:ABCDEFGHijklmnopQRSTuvwxyz123456",),
        None,
    )
    assert flt.filter(rec) is True
    assert "123456789:ABCDEFGH" not in rec.getMessage()


# ----------------------------------------------------------------------
# Stage 2: Locks, SQLite atomicity, rollbacks & persistence hygiene
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_bound_lock_no_child_task_inheritance():
    lock = _LoopBoundLock()
    async with lock:
        assert lock.owned_by_current_task() is True
        child_owned = await asyncio.create_task(asyncio.sleep(0, result=None))
        assert child_owned is None

        async def _probe():
            return lock.owned_by_current_task()

        assert await asyncio.create_task(_probe()) is False


@pytest.mark.asyncio
async def test_save2db_queue_and_batches_order_and_pending_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(db_utils, "save_queue_and_batches_lcl", lambda *a, **kw: True)
    async with batch_lock:
        with pytest.raises(RuntimeError, match="Lock order violation"):
            await db_utils.save2db_queue_and_batches()
    assert await db_utils.save2db_queue_and_batches() is True
    assert "save2db:queue" not in db_utils._pending_write_data
    assert "save2db:batches" not in db_utils._pending_write_data


@pytest.mark.asyncio
async def test_save2db2_rss_under_rss_dict_lock_no_deadlock(monkeypatch):
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(db_utils, "save2db_lcl2", lambda *a, **kw: True)
    _bot.rss_dict["Show"] = {"link": "https://feeds.example.com/rss"}
    async with rss_dict_lock:
        async with asyncio.timeout(2.0):
            assert await db_utils.save2db2(_bot.rss_dict, "rss") is True


@pytest.mark.asyncio
async def test_enqueue_cancelled_error_rolls_back_queue(monkeypatch):
    monkeypatch.setattr(
        intake,
        "resolve_and_validate_public_http_url",
        AsyncMock(return_value="https://cdn.example.com/ep1.mkv"),
    )

    async def _cancel_save():
        raise asyncio.CancelledError()

    _bot.queue.clear()
    _bot.queue_meta.clear()
    with pytest.raises(asyncio.CancelledError):
        await intake.enqueue_direct_url(
            {"url": "https://cdn.example.com/ep1.mkv"},
            identity_fn=lambda qid: f"{qid[0]}:{qid[1]}",
            save_fn=_cancel_save,
        )
    assert not _bot.queue
    assert not _bot.queue_meta


@pytest.mark.asyncio
async def test_clearqueue_rolls_back_when_persist_fails(monkeypatch):
    qid = (123456789, 10)
    _bot.paused.append("manual")
    _bot.queue[qid] = ["ep.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]
    monkeypatch.setattr(queue_handler, "user_is_owner", lambda _u: True)
    monkeypatch.setattr(queue_handler, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(queue_handler, "save2db_queue_and_batches", AsyncMock(return_value=False))
    ev = SimpleNamespace(sender_id=123456789, reply=AsyncMock())
    await queue_handler.clearqueue(ev, "0", None)
    assert qid in _bot.queue
    assert "removed from queue" not in ev.reply.await_args.args[0].lower()


def test_sqlite_nan_sanitize_migration_retire_and_closed_guard(tmp_path):
    db = tmp_path / "bot_state.sqlite3"
    q_pkl = tmp_path / "queue.pkl"
    q_pkl.write_bytes(pickle.dumps({(1, 1): ["a.mkv", (1, None)]}))
    with closing(State(db, {"queue": q_pkl})) as st:
        st.write(queue={(1, 1): ["a.mkv", (1, None), {"bad": float("nan")}]})
        assert st.read("queue")[(1, 1)][2]["bad"] is None
    assert not q_pkl.exists()
    assert (tmp_path / "queue.pkl.migrated").is_file()

    # Backup always includes quarantine key
    payload = backup_utils.build_backup_payload(queue={}, queue_meta={}, batch_queue={})
    assert "quarantine" in payload

    # After close_local_db(), legacy fallback is refused
    local_db_utils.init_local_db(tmp_path / "guard.sqlite3")
    local_db_utils.close_local_db()
    assert local_db_utils.save2db_lcl("queue", {}) is False


# ----------------------------------------------------------------------
# Stage 3: Queue unstarving & real FFmpeg integration checks
# ----------------------------------------------------------------------


def test_get_next_processable_job_allows_http_uri_without_aria2(monkeypatch):
    monkeypatch.setattr(_bot, "sas", False)
    monkeypatch.setattr(_bot, "sqs", False)
    q = {
        (1, 1): ["web.mkv", (1, None), (None, None, ("aria2", "None"), None, (True, "https://cdn.example.com/a.mkv"))],
        (1, 2): ["tor.mkv", (1, None), (None, None, ("qbit", "None"), None, (True, "magnet:?xt=urn:btih:abc"))],
    }
    qid, _val = transcode_retry.get_next_processable_job(q)
    assert qid == (1, 1)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
@pytest.mark.asyncio
async def test_real_ffmpeg_51_side_opus_sar_crop_ssim_and_ladder(tmp_path):
    src51 = str(tmp_path / "src51.mkv")
    out51 = str(tmp_path / "out51.mkv")
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-af", "pan=5.1(side)|FL=c0|FR=c0|FC=c0|LFE=c0|SL=c0|SR=c0",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", src51,
        ],
        check=True,
    )
    cmd51, _note = audio_utils.optimize_audio_args(
        ["ffmpeg", "-y", "-i", src51, "-c:v", "copy", "-c:a", "aac", out51],
        [{"codec_name": "flac", "channels": 6, "bit_rate": 1500000}],
        mode="opus",
    )
    subprocess.run(cmd51, check=True)
    assert os.path.getsize(out51) > 0

    src_crop = str(tmp_path / "lb.mkv")
    out_crop = str(tmp_path / "cr.mkv")
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2",
            "-vf", "pad=640:480:0:60:black,setsar=4/3",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", src_crop,
        ],
        check=True,
    )
    from bot.utils import intel_settings

    s = dict(intel_settings.DEFAULTS, auto_rotation_fix=True, smart_fps_cap=False, preserve_color_tags=False, content_classifier_mode="off")
    t_cmd = video_intel.transform(
        ["ffmpeg", "-y", "-i", src_crop, "-c:v", "libx264", "-vf", "crop=640:360:0:60,scale=640:360", out_crop],
        out_crop,
        {"video_streams": [{"sample_aspect_ratio": "4:3"}], "audio_streams": [], "subtitle_streams": [], "fps": 24, "rotation": 0, "width": 640, "height": 480},
        s,
        {},
    )
    assert t_cmd[t_cmd.index("-vf") + 1].startswith("crop=640:360:0:60,scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1,")
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src_crop, "-vf", "crop=640:360:0:60", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14", out_crop],
        check=True,
    )
    m = await quality_utils.metrics(src_crop, out_crop, 2.0, src_crop="crop=640:360:0:60")
    assert m["ssim"] > 0.96

    lad_cmd = transcode_ladder.apply_ladder_height_to_cmd(
        ["ffmpeg", "-i", "in.mkv", "-filter_complex", "[0:v]scale=trunc(iw*sar/2)*2:ih,scale=1920:1080,scale_cuda=1280:720[v]", "-map", "[v]", "out.mkv"],
        720,
        old_out="out.mkv",
        new_out="out_720.mkv",
    )
    fc = lad_cmd[lad_cmd.index("-filter_complex") + 1]
    assert "scale=trunc(iw*sar/2)*2:ih" in fc and "scale=-2:720" in fc and "scale_cuda=1280:720" in fc


# ----------------------------------------------------------------------
# Stage 4: cgroup page cache, low-RAM caps, cancellation & split keys
# ----------------------------------------------------------------------


def test_cgroup_memory_subtracts_reclaimable_cache(tmp_path):
    v2 = tmp_path / "v2"
    v2.mkdir()
    (v2 / "memory.current").write_text(str(600 * 1024 * 1024))
    (v2 / "memory.max").write_text(str(1024 * 1024 * 1024))
    (v2 / "memory.stat").write_text(f"inactive_file {200 * 1024 * 1024}\n")
    res = telemetry.read_container_memory(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(tmp_path / "none"))
    assert res["used_bytes"] == 400 * 1024 * 1024


def test_apply_cgroup_tune_1gib_cap_and_stream_index():
    cmd, _note = encode_cmd.apply_cgroup_tune(
        ["ffmpeg", "-i", "in.mkv", "-c:v:0", "libx265", "out.mkv"],
        cgroup_mem_bytes=512 * 1024 * 1024,
        cgroup_vcpus=8.0,
    )
    assert cmd[cmd.index("-threads") + 1] == "2"
    params = cmd[cmd.index("-x265-params") + 1]
    assert "pools=1" in params and "frame-threads=1" in params and "rc-lookahead=12" in params


@pytest.mark.asyncio
async def test_uploader_hd_cover_init_and_flooded_cancel(monkeypatch, tmp_path):
    # hd_cover must not raise UnboundLocalError when get_video_metadata fails immediately
    up = upload.Uploader(123456789, _id="u1")
    f = tmp_path / "v.mkv"
    f.write_bytes(b"video")
    monkeypatch.setattr(upload, "get_video_metadata", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await up.upload_video("cap", str(f), None, 123456789, None, None, None)

    # progress_for_pyrogram must stop transmission when cancelled even if tg_gate is flooded
    up.is_cancelled = True
    dl = Downloader(123456789, _id="d1")
    dl.is_cancelled = True
    app_u = MagicMock()
    app_d = MagicMock()
    monkeypatch.setattr(upload.tg_gate, "is_flooded", lambda **_kw: True)
    await up.progress_for_pyrogram(10, 100, app_u, "up", None, 0.0, ("", "v.mkv"))
    await dl.progress_for_pyrogram(10, 100, app_d, "dl", None, 0.0)
    app_u.stop_transmission.assert_called_once()
    app_d.stop_transmission.assert_called_once()


def test_split_state_key_independent_of_ephemeral_id(tmp_path):
    f = tmp_path / "big.mkv"
    f.write_bytes(b"12345")
    k1 = coordinator._split_state_key("s3:abc:111111", str(f), -1001)
    k2 = coordinator._split_state_key("s3:abc:999999", str(f), -1001)
    assert k1 == k2


@pytest.mark.asyncio
async def test_downloader_cancelled_during_retry_sleep_unregisters(monkeypatch, tmp_path):
    dl = Downloader(123456789, _id="dl_cancel_sleep")
    unreg = MagicMock()
    monkeypatch.setattr(dl, "un_register", unreg)
    monkeypatch.setattr(dl, "clean_download", AsyncMock())
    monkeypatch.setattr(dl, "log_download", AsyncMock())
    monkeypatch.setattr(
        "bot.workers.downloaders.download.pyro.download_media",
        AsyncMock(side_effect=OSError("transient")),
    )
    monkeypatch.setattr(
        "bot.workers.downloaders.download.asyncio.sleep",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    fake_msg = SimpleNamespace(id=1, media=SimpleNamespace(name="DOCUMENT", value="doc"), document=SimpleNamespace(file_id="abcdef"))
    with pytest.raises(asyncio.CancelledError):
        await dl.start("ep.mkv", None, fake_msg, None)
    unreg.assert_called_with(force=True)


# ----------------------------------------------------------------------
# Stage 5: Quality, filters, container guard, metadata & compat
# ----------------------------------------------------------------------


def test_stage5_visual_restore_container_guard_profile_chapters_and_pin():
    # 10-bit skips gradfun
    cmd10 = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "out.mkv"]
    out10, note10 = video_filters.apply_visual_restore_to_cmd(cmd10, mode="anime_deband")
    assert note10 is None and out10 == cmd10

    # mp4 + lossless flac copy switches to mkv
    _c, new_out, c_note = video_filters.ensure_compatible_output_container(
        ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-c:a", "copy", "out.mp4"],
        "out.mp4",
        src_meta={"audio_streams": [{"codec_name": "flac"}]},
    )
    assert new_out == "out.mkv" and c_note is not None

    # media_profile bit depth regex (nv12 -> 8-bit, yuv410p -> 8-bit) and attached_pic skipped
    prof = media_profile.parse_ffprobe_payload(
        {
            "streams": [
                {"codec_type": "video", "codec_name": "mjpeg", "pix_fmt": "yuvj420p", "disposition": {"attached_pic": 1}},
            ]
        },
        "audio.mkv",
    )
    assert prof["video_streams"] == []
    prof2 = media_profile.parse_ffprobe_payload(
        {"streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "nv12"}]},
        "nv12.mkv",
    )
    assert prof2["bit_depth"] == 8
    prof3 = media_profile.parse_ffprobe_payload(
        {"streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv410p"}]},
        "410.mkv",
    )
    assert prof3["bit_depth"] == 8

    # Chapter regex matches OP1, ED2, NCOP, NCED
    for tok in ("OP1", "ED2", "NCOP", "NCED"):
        assert frame_selection._EXCLUDED_CHAPTER_RE.search(tok)

    # conf defaults wired into _bot
    for attr in ("smart_thumb", "clean_metadata", "smart_audio_policy", "adaptive_crf_mode", "night_preset_name", "night_window"):
        assert hasattr(_bot, attr)
    assert hasattr(conf, "NIGHT_WINDOW")


@pytest.mark.asyncio
async def test_pyro_event_adapter_pin_and_unpin():
    client = SimpleNamespace(
        pin_chat_message=AsyncMock(return_value=True),
        unpin_chat_message=AsyncMock(return_value=True),
    )
    native = SimpleNamespace(id=55, chat=SimpleNamespace(id=-1001, type="supergroup"), text="hi")
    ev = PyroEventAdapter(native, client)
    assert await ev.pin() is True
    assert await ev.unpin() is True
    client.pin_chat_message.assert_awaited_once_with(-1001, 55)
    client.unpin_chat_message.assert_awaited_once_with(-1001, 55)
