"""Regression tests for every P0 and P1 fix implemented in the Deep Performance & New-Features Audit."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf

# ---------------------------------------------------------------------------
# Track A — Performance & Resource Regression Tests (A-01 through A-08)
# ---------------------------------------------------------------------------


def test_a01_history_lookups_avoid_full_rebuild(monkeypatch):
    from bot.utils import history_utils

    orig_hist = _bot.encode_history
    try:
        _bot.encode_history = {
            "total_jobs": 10,
            "total_input_bytes": 1000,
            "total_output_bytes": 500,
            "total_elapsed_s": 100.0,
            "records": [],
            "speed_ewma": {"anime10:1080p": 0.5, "default:any": 0.8},
            "seen_unique_ids": {f"uid_{i}": {"name": f"ep{i}.mkv", "ts": 1000.0, "size": 10} for i in range(500)},
        }

        def _boom():
            raise AssertionError("ensure_history_dict() must not be called on valid dict read paths")

        monkeypatch.setattr(history_utils, "ensure_history_dict", _boom)

        hit = history_utils.lookup_seen_unique_id("uid_42")
        assert hit is not None and hit["name"] == "ep42.mkv"
        assert history_utils.lookup_seen_unique_id("missing_uid") is None

        rtf = history_utils.lookup_speed_ewma_rtf(preset="anime10", height=1080)
        assert rtf == pytest.approx(0.5)

        est_s, approx = history_utils.estimate_job_seconds(
            120.0, preset="anime10", height=1080, _precomputed=(0.9, 20.0, 100.0)
        )
        assert approx is False
        assert est_s == pytest.approx(80.0)
    finally:
        _bot.encode_history = orig_hist


@pytest.mark.asyncio
async def test_a02_thumbnail_scales_before_thumbnail30_and_reuses_duration(monkeypatch, tmp_path):
    from bot.utils import os_utils

    out_jpg = str(tmp_path / "thumb_out.jpg")
    captured_cmds: list[list[str]] = []

    async def _fake_enshell(cmd, *args, **kwargs):
        captured_cmds.append(list(cmd))
        Path(cmd[-2]).write_bytes(b"\xff\xd8\xff\xe0dummy")
        return "", ""

    async def _fail_probe(*args, **kwargs):
        raise AssertionError("get_video_metadata must be skipped when duration > 0 is passed")

    monkeypatch.setattr(os_utils, "enshell", _fake_enshell)
    monkeypatch.setattr(os_utils, "get_video_metadata", _fail_probe)
    monkeypatch.setattr(os_utils, "is_image_blank_or_black", lambda _p: False)

    res = await os_utils.prepare_thumbnail("sample.mkv", output=out_jpg, duration=600)
    assert res == out_jpg
    assert captured_cmds
    vf_idx = captured_cmds[0].index("-vf")
    vf_val = captured_cmds[0][vf_idx + 1]
    assert "scale=" in vf_val and "thumbnail=30" in vf_val
    assert vf_val.index("scale=") < vf_val.index("thumbnail=30")


@pytest.mark.asyncio
async def test_a02_thumbnail_timeout_does_not_hang(monkeypatch, tmp_path):
    from bot.utils import os_utils

    out_jpg = str(tmp_path / "thumb_to.jpg")

    async def _slow_enshell(*args, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr(os_utils, "enshell", _slow_enshell)
    res = await os_utils.get_video_thumbnail("sample.mkv", output=out_jpg, duration=120)
    assert res is None


def test_a03_contact_sheet_renders_rgb_with_local_pill_composite(tmp_path):
    from PIL import Image

    from bot.utils.sheet_utils import render_contact_sheet

    frames = []
    for idx in range(4):
        p = tmp_path / f"f_{idx}.jpg"
        with Image.new("RGB", (640, 360), (20 + idx * 40, 80, 140)) as im:
            im.save(p, "JPEG")
        frames.append((float(idx * 30 + 10), str(p)))

    out_jpg = str(tmp_path / "sheet.jpg")
    rendered = render_contact_sheet(
        frames,
        out_jpg,
        rows=2,
        cols=2,
        filename="Test Episode 01.mkv",
        duration=150.0,
        width=1920,
        height=1080,
        vcodec="hevc",
        acodec="opus",
        bitrate_bps=2_400_000,
        file_size=50_000_000,
        as_png=False,
    )
    assert rendered == out_jpg
    assert os.path.isfile(out_jpg)
    with Image.open(out_jpg) as result_im:
        assert result_im.mode == "RGB"
        assert result_im.width > 600 and result_im.height > 400


@pytest.mark.asyncio
async def test_a04_compare_extracts_only_endpoint_frames_and_clamps_html(monkeypatch, tmp_path):
    from bot.utils import compare_utils

    src_f = tmp_path / "src.mkv"
    enc_f = tmp_path / "enc.mkv"
    src_f.write_bytes(b"0" * 1024)
    enc_f.write_bytes(b"0" * 512)

    meta = {"duration": 300.0, "width": 1920, "height": 1080, "vcodec": "hevc", "size_bytes": 1024}
    monkeypatch.setattr(compare_utils, "probe_media_details", AsyncMock(return_value=meta))
    monkeypatch.setattr(compare_utils, "check_libvmaf_available", AsyncMock(return_value=False))

    async def _fake_exec(argv, **kwargs):
        return 0, "", "SSIM Y:0.9900 All:0.9912 (20.5)\nPSNR y:42.1 average:43.2"

    extract_calls: list[tuple[str, float, str]] = []

    async def _fake_extract(video_path, ts_sec, out_png, **kwargs):
        extract_calls.append((video_path, ts_sec, os.path.basename(out_png)))
        Path(out_png).write_bytes(b"\x89PNG\r\n\x1a\n")
        return True

    monkeypatch.setattr(compare_utils, "run_subprocess_exec", _fake_exec)
    monkeypatch.setattr(compare_utils, "_extract_single_frame_png", _fake_extract)
    monkeypatch.setattr(compare_utils, "render_compare_png", lambda *a, **kw: str(tmp_path / "out.png"))

    res = await compare_utils.run_quality_comparison(str(src_f), str(enc_f), str(tmp_path))
    assert len(res["metrics"]["clips"]) == 3
    # Only clips 1 & 3 (4 PNG extractions total) instead of 6!
    assert len(extract_calls) == 4
    basenames = {c[2] for c in extract_calls}
    assert "src_1.png" in basenames and "src_3.png" in basenames
    assert "src_2.png" not in basenames

    # Caption HTML clamping preserves balanced tags
    huge_res = dict(res)
    huge_res["src_name"] = "A" * 500
    huge_res["enc_name"] = "B" * 500
    cap = compare_utils.format_compare_caption_html(huge_res)
    assert cap.count("<code>") == cap.count("</code>")
    assert cap.count("<b>") == cap.count("</b>")


@pytest.mark.asyncio
async def test_a05_prefetch_cascades_up_to_cache_dl_max_items(monkeypatch, tmp_path):
    from bot.workers.downloaders import dl_helpers

    dl_helpers.prefetch_manager.ready.clear()
    dl_helpers.prefetch_manager.in_flight.clear()
    dl_helpers.prefetch_manager.stage_paths.clear()
    orig_cache_dl = getattr(conf, "CACHE_DL", False)
    orig_max_items = getattr(conf, "CACHE_DL_MAX_ITEMS", 2)
    orig_shut = getattr(_bot, "shutting_down", False)
    cascade_calls: list[tuple] = []

    async def _fake_download_media(message, file_name, progress=None, **kwargs):
        Path(file_name).parent.mkdir(parents=True, exist_ok=True)
        Path(file_name).write_bytes(b"video-data-1234")
        return file_name

    async def _fake_cache_dl(*args, **kwargs):
        cascade_calls.append((args, kwargs))

    try:
        conf.CACHE_DL = True
        conf.CACHE_DL_MAX_ITEMS = 2
        _bot.shutting_down = False
        monkeypatch.setattr(dl_helpers.pyro, "download_media", _fake_download_media)
        monkeypatch.setattr(dl_helpers, "cache_dl", _fake_cache_dl)

        dl_path = str(tmp_path / "ep1.mkv")
        task = await dl_helpers.download2(
            dl_path,
            "file_id_1",
            target_qid=(100, 2),
            stage_as_ready=True,
            cascade_active_qid=(100, 1),
            cascade_est_out=1234,
        )
        assert task is not None
        await task
        await asyncio.sleep(0.05)

        assert dl_helpers.prefetch_manager.has_ready((100, 2))
        assert len(cascade_calls) == 1
        assert cascade_calls[0][1]["active_queue_id"] == (100, 1)
    finally:
        dl_helpers.prefetch_manager.ready.clear()
        dl_helpers.prefetch_manager.in_flight.clear()
        dl_helpers.prefetch_manager.stage_paths.clear()
        conf.CACHE_DL = orig_cache_dl
        conf.CACHE_DL_MAX_ITEMS = orig_max_items
        _bot.shutting_down = orig_shut


def test_a06_getfile_aimd_recovers_to_zero_in_bounded_streaks():
    from bot.utils.tg_gate import TelegramMediaGate

    gate = TelegramMediaGate(
        getfile_concurrency=2,
        getfile_min_interval=0.0,
        getfile_adaptive=True,
        getfile_max_interval=1.5,
        getfile_recovery_streak=3,
    )
    gate._dynamic_interval = 0.12
    gate._get_dc_state(0)["dynamic_interval"] = 0.12

    for _ in range(8 * 3):
        gate.record_getfile_success()

    assert gate._dynamic_interval == 0.0

    # Non-zero base_interval (0.08) preserves exact 0.85x decay contract
    gate2 = TelegramMediaGate(
        getfile_concurrency=2,
        getfile_min_interval=0.08,
        getfile_adaptive=True,
        getfile_max_interval=1.5,
        getfile_recovery_streak=3,
    )
    gate2.record_getfile_floodwait(1.0)
    assert gate2._dynamic_interval == pytest.approx(0.28, abs=1e-4)
    for _ in range(3):
        gate2.record_getfile_success()
    assert gate2._dynamic_interval == pytest.approx(0.238, abs=1e-4)


@pytest.mark.asyncio
async def test_a07_async_rmtree_removes_tree(tmp_path):
    from bot.utils.os_utils import async_rmtree

    target = tmp_path / "nested" / "sub"
    target.mkdir(parents=True)
    (target / "a.bin").write_bytes(b"12345")

    await async_rmtree(str(tmp_path / "nested"))
    assert not (tmp_path / "nested").exists()


@pytest.mark.asyncio
async def test_a08_requeue_failed_jobs_bumps_queue_version(monkeypatch):
    from bot.workers.handlers import media_tools

    orig_queue = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_failed = list(getattr(_bot, "failed_jobs", []))
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.queue[(1, 1)] = ["active.mkv", (1, None), ("", "", ("", ""), None, (True, None))]
        _bot.failed_jobs = [
            {
                "queue_id": (1, 2),
                "name": "retry.mkv",
                "transient": True,
                "job_entry": ["retry.mkv", (1, None), ("", "", ("", ""), None, (True, None))],
                "queue_meta": {"priority": 1},
            }
        ]
        monkeypatch.setattr(media_tools, "save2db", AsyncMock())
        monkeypatch.setattr("bot.workers.auto.transcode.persist_failed_jobs", lambda: None)

        ver_before = int(getattr(_bot, "queue_version", 0))
        requeued, already, unretryable = await media_tools._requeue_failed_jobs()
        assert requeued == 1 and already == 0 and unretryable == 0
        assert int(getattr(_bot, "queue_version", 0)) > ver_before
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _bot.failed_jobs = orig_failed


# ---------------------------------------------------------------------------
# Track B — New Features Bug & Edge-Case Regression Tests (B-01 through B-15)
# ---------------------------------------------------------------------------


def test_b01_line_split_roundtrips_shlex_quoted_studio_flags():
    from bot.utils.msg_utils import get_args
    from bot.workers.handlers.queue import _extract_studio_job_flags

    raw = '-n "My Anime 01.mkv" -rm "[Sub] " -tf "Dual Audio" -pre anime10'
    remaining, norm_flag, hardsub_flag, err = _extract_studio_job_flags(raw)
    assert err is None and norm_flag is None and hardsub_flag is None

    flag = get_args("-n", "-rm", "-tf", "-pre", to_parse=remaining)
    assert flag.pre == "anime10"
    assert flag.n == "My Anime 01.mkv"
    assert flag.rm == "[Sub] "
    assert flag.tf == "Dual Audio"

    # Apostrophe round-trip
    raw_apos = '-n "Joe\'s Anime 02.mkv" -pre anime10'
    rem_apos, _, _, err_apos = _extract_studio_job_flags(raw_apos)
    assert err_apos is None
    flag_apos = get_args("-n", "-pre", to_parse=rem_apos)
    assert flag_apos.n == "Joe's Anime 02.mkv"


@pytest.mark.asyncio
async def test_b02_rss_handler_passes_use_default_args_and_rss_sub_accepts_s(monkeypatch):
    from bot.workers.handlers import manage

    calls = []

    async def _fake_event_handler(event, func, client, *args, **kwargs):
        calls.append((func, kwargs))

    monkeypatch.setattr(manage, "user_is_owner", lambda _uid: True)
    monkeypatch.setattr(manage, "event_handler", _fake_event_handler)

    ev = SimpleNamespace(sender_id=123, reply=AsyncMock())
    await manage.rss_handler(ev, "-s -c /l -t test https://example.com/feed.xml", None)
    assert len(calls) == 1
    assert calls[0][0] is manage.rss_sub
    assert calls[0][1].get("use_default_args") is True
    assert "-s" not in (calls[0][1].get("default_args") or "")

    # Even if `-s` is passed directly to `rss_sub`, `feed_link` must NOT absorb `-s`
    fetched_urls: list[str] = []

    async def _fake_get_html(url):
        fetched_urls.append(url)
        return "<rss><channel><title>T</title><item><title>Ep 1</title><link>https://example.com/1</link></item></channel></rss>"

    monkeypatch.setattr(manage, "get_html", _fake_get_html)
    monkeypatch.setattr(manage, "save2db2", AsyncMock())
    monkeypatch.setattr(manage, "avoid_flood", AsyncMock())
    orig_rss = dict(_bot.rss_dict)
    try:
        _bot.rss_dict.clear()
        await manage.rss_sub(ev, "-s -c /l -t feed_b02 https://example.com/feed.xml", None)
        assert fetched_urls == ["https://example.com/feed.xml"]
        assert "feed_b02" in _bot.rss_dict
    finally:
        _bot.rss_dict.clear()
        _bot.rss_dict.update(orig_rss)


@pytest.mark.asyncio
async def test_b03_enleech2_multi_link_select_and_batch_mode_no_leak(monkeypatch):
    from bot.workers.handlers import queue as qmod

    tor1 = SimpleNamespace(
        error=None,
        count=3,
        name="Season 1 Folder",
        file_list=["Season 1/Ep01.mkv", "Season 1/Ep02.mkv", "Season 1/Ep03.mkv"],
    )
    tor2 = SimpleNamespace(
        error=None,
        count=1,
        name="SingleEp.mkv",
        file_list=["SingleEp.mkv"],
    )
    tor_iter = iter([tor1, tor2])

    async def _fake_get_torrent(_uri):
        return next(tor_iter)

    ev1 = SimpleNamespace(id=501, text="https://example.com/batch.torrent", file=None, reply=AsyncMock())
    ev2 = SimpleNamespace(id=502, text="https://example.com/single.torrent", file=None, reply=AsyncMock())
    root_ev = SimpleNamespace(
        sender_id=99,
        chat_id=-1001,
        id=500,
        is_reply=True,
        reply_to=None,
        reply_to_msg_id=501,
        reply=AsyncMock(),
        get_reply_message=AsyncMock(return_value=ev1),
    )

    class _FakeClient:
        async def get_messages(self, chat_id, msg_id):
            return ev1 if msg_id == 501 else ev2

    orig_queue = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_sqs = _bot.sqs
    try:
        _bot.sqs = True
        _bot.queue.clear()
        _bot.queue_meta.clear()
        monkeypatch.setattr(qmod, "user_is_owner", lambda _u: True)
        monkeypatch.setattr(qmod, "user_is_allowed", lambda _u: True)
        monkeypatch.setattr(qmod, "get_torrent", _fake_get_torrent)
        monkeypatch.setattr(qmod, "batch_preview", AsyncMock(return_value=1))
        monkeypatch.setattr(qmod, "save2db", AsyncMock())
        monkeypatch.setattr(qmod, "acquire_pause_lease", lambda *a, **k: "tok")
        monkeypatch.setattr(qmod, "release_pause_lease", AsyncMock())
        monkeypatch.setattr(qmod.asyncio, "sleep", AsyncMock())

        await qmod.enleech2(root_ev, "-b -y -n CustomName.mkv 2", _FakeClient())

        assert (-1001, 501) in _bot.queue
        assert (-1001, 502) in _bot.queue
        # First entry is Batch with force_name cleared; second entry must NOT leak Batch mode or lose force_name!
        assert _bot.queue[(-1001, 501)][2][2] == ("qbit", "Batch.")
        assert _bot.queue[(-1001, 501)][2][3] is None
        assert _bot.queue[(-1001, 502)][2][2] == ("qbit", "None")
        assert _bot.queue[(-1001, 502)][2][3] == "CustomName.mkv"
    finally:
        _bot.sqs = orig_sqs
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)


@pytest.mark.asyncio
async def test_b04_turbo_cancel_returns_cancelled_result_not_cancelled_error(monkeypatch, tmp_path):
    from bot.workers.uploaders import turbo

    sample = tmp_path / "video.mkv"
    sample.write_bytes(b"x" * 4096)

    class _FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _FakeSession:
        def post(self, url, data=None, timeout=None):
            # Exhaust form field async generator to trigger _iter_file_chunks cancellation
            async def _drain():
                for field in data._fields:
                    val = field[2]
                    if hasattr(val, "__aiter__"):
                        async for _ in val:
                            pass
                return _FakeResp()

            class _CM:
                async def __aenter__(self):
                    return await _drain()

                async def __aexit__(self, *a):
                    return False

            return _CM()

    orig_key = conf.TURBO_API_KEY
    try:
        conf.TURBO_API_KEY = "test-key"
        monkeypatch.setattr(turbo, "get_turbo_upload_server", AsyncMock(return_value="https://upload.example/up"))
        monkeypatch.setattr(turbo, "get_http_session", AsyncMock(return_value=_FakeSession()))

        calls = 0

        def _cancel_on_stream():
            nonlocal calls
            calls += 1
            return calls >= 2

        res = await turbo.upload_to_turbo_direct(str(sample), cancel_check=_cancel_on_stream)
        assert res.success is False
        assert res.state == "CANCELLED"
        assert res.retryable is False
    finally:
        conf.TURBO_API_KEY = orig_key


@pytest.mark.asyncio
async def test_b05_compare_download_id_matches_cancel_callback(monkeypatch, tmp_path):
    from bot.workers.handlers import media_tools

    captured_ids: list[str] = []

    class _FakeDownloader:
        def __init__(self, sender, _id, uri=None, folder=None):
            captured_ids.append(_id)
            self.is_cancelled = False
            self.download_error = None
            self.path = str(tmp_path / "dl.mkv")

        async def start(self, *a, **kw):
            return True

    monkeypatch.setattr(media_tools, "downloader", _FakeDownloader)
    status_msg = SimpleNamespace(id=777)
    pyro_msg = SimpleNamespace(video=SimpleNamespace(file_name="clip.mkv"), document=None, caption=None)
    path, name, _ = await media_tools._download_compare_media(
        pyro_msg, 10, -10055, status_msg, str(tmp_path), "src"
    )
    assert path is not None and name == "clip.mkv"
    assert captured_ids == ["-10055:777"]


@pytest.mark.asyncio
async def test_b06_upload_original_caption_passes_actual_out_folder(monkeypatch):
    from bot.workers.auto import transcode

    orig_tmpl = getattr(_bot, "caption_template", "")
    captured_kwargs = {}

    async def _fake_custcap(*args, **kwargs):
        captured_kwargs.update(kwargs)
        return "caption-ok"

    try:
        _bot.caption_template = ""
        monkeypatch.setattr(transcode, "custcap", _fake_custcap)
        cap, pm, crc = await transcode._build_effective_job_caption(
            name="ep1.mkv",
            fname="ep1.mkv",
            out="downloads/ep1.mkv",
            title="Test",
            sn=1,
            epi=1,
            ani=False,
            v="",
            f="",
            n=None,
            param_file="ffmpeg.txt",
            parse_extra={},
            src_meta={},
            input_bytes=100,
            output_bytes=100,
            encode_seconds=1.0,
            preset_name=None,
            nani="ep1.mkv",
            smart_remuxed=False,
        )
        assert cap == "caption-ok"
        assert captured_kwargs.get("folder") == "downloads/"
    finally:
        _bot.caption_template = orig_tmpl


@pytest.mark.asyncio
async def test_b07_batch_preview_cleanup_select_all_isolation_and_status_guard(monkeypatch):
    from bot.utils import batch_utils, queue_utils

    # 1. Missing batch_db under reuse=True must still clear _bot.batch_ing in finally
    _bot.batch_ing.clear()
    ev = SimpleNamespace(sender_id=42, reply=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    tor = SimpleNamespace(file_list=["ep1.mkv"])
    res = await batch_utils.batch_preview(ev, tor, -100, 999, "", "", reuse=True, user=42, select_all=False)
    assert res is None
    assert 42 not in _bot.batch_ing

    # 2. select_all=True must not touch global preview_queue/preview_list
    batch_utils.get_preview().clear()
    batch_utils.get_preview(list=True).clear()
    batch_utils.get_preview()[0] = 1
    batch_utils.get_preview(list=True).append("active_preview.mkv")
    monkeypatch.setattr(batch_utils, "save2db", AsyncMock())
    monkeypatch.setattr(batch_utils.asyncio, "sleep", AsyncMock())
    orig_bq = dict(batch_utils.get_bqueue())
    try:
        res2 = await batch_utils.batch_preview(ev, tor, -100, 1000, "", "", reuse=False, user=42, select_all=True)
        assert res2 == 1
        assert batch_utils.get_preview() == {0: 1}
        assert batch_utils.get_preview(list=True) == ["active_preview.mkv"]
    finally:
        batch_utils.get_preview().clear()
        batch_utils.get_preview(list=True).clear()
        batch_utils.get_bqueue().clear()
        batch_utils.get_bqueue().update(orig_bq)

    # 3. turn_page ignores "status 🙆" without overwriting the batch preview card
    answered = []
    edited = []

    async def _fake_answer(_ev, txt, **kw):
        answered.append(txt)

    monkeypatch.setattr(queue_utils, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(queue_utils, "safe_callback_answer", _fake_answer)
    monkeypatch.setattr("bot.utils.msg_utils.edit_message", AsyncMock(side_effect=lambda *a, **k: edited.append(a)))

    cb_ev = SimpleNamespace(
        sender_id=42,
        chat_id=-100,
        id=1,
        data=b"status \xf0\x9f\x99\x86",
        pattern_match=None,
    )
    await queue_utils.turn_page(cb_ev)
    assert answered and not edited


@pytest.mark.asyncio
async def test_b08_validate_ffmpeg_template_rejects_single_placeholder_and_catches_timeout(monkeypatch):
    from bot.utils import preset_utils

    ok1, _, msg1 = await preset_utils.validate_ffmpeg_template('ffmpeg -i "{}" -c:v copy out.mkv')
    assert ok1 is False
    assert "two" in msg1.lower()

    async def _timeout_exec(argv, **kwargs):
        if "testsrc2=size=640x360:rate=24:duration=0.5" in argv:
            Path(argv[-1]).write_bytes(b"fake-mkv")
            return 0, "", ""
        raise TimeoutError()

    monkeypatch.setattr("bot.utils.sample_utils.run_subprocess_exec", _timeout_exec)
    ok2, _, msg2 = await preset_utils.validate_ffmpeg_template('ffmpeg -i "{}" -c:v libx265 "{}" -y', timeout_s=1.0)
    assert ok2 is False
    assert "timed out" in msg2.lower()


@pytest.mark.asyncio
async def test_b09_overlap_safe_first_pending_slot_and_qundo_preserves_new_jobs(monkeypatch):
    from bot.utils import queue_utils
    from bot.utils.bot_utils import encode_info as einfo
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.handlers import queue as qmod

    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_active = getattr(einfo, "queue_id", None)
    try:
        items = [
            ((1, 1), ["uploading.mkv", (1, None), ()]),
            ((1, 2), ["encoding.mkv", (1, None), ()]),
            ((1, 3), ["pending_a.mkv", (1, None), ()]),
            ((1, 4), ["pending_b.mkv", (1, None), ()]),
        ]
        einfo.queue_id = (1, 2)
        monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: frozenset({(1, 1)}))

        idx, key = queue_utils.get_first_pending_slot(items, include_slot_zero=True)
        assert idx == 2 and key == (1, 3)

        # /qundo must preserve brand-new pending jobs enqueued AFTER the snapshot
        from bot.utils.queue_query import save_queue_undo_snapshot

        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.queue[(1, 1)] = ["active.mkv", (1, None), ()]
        _bot.queue[(1, 2)] = ["old_pending.mkv", (1, None), ()]
        save_queue_undo_snapshot(_bot.queue, _bot.queue_meta, "test bulk", deleted_keys={(1, 2)})

        # Simulate bulk delete of (1, 2) followed by a brand-new enqueue (1, 99)
        _bot.queue.pop((1, 2), None)
        _bot.queue[(1, 99)] = ["brand_new.mkv", (1, None), ()]
        _bot.queue_meta[(1, 99)] = {"priority": 2}

        monkeypatch.setattr(qmod, "user_is_owner", lambda _u: True)
        monkeypatch.setattr(qmod, "user_is_allowed", lambda _u: True)
        monkeypatch.setattr(qmod, "save2db_queue_and_batches", AsyncMock())
        monkeypatch.setattr(qmod, "reply_message", AsyncMock())
        monkeypatch.setattr(qmod, "_get_in_flight_upload_qids", lambda: frozenset())
        monkeypatch.setattr("bot.workers.downloaders.dl_helpers.cancel_prefetch", lambda **kw: None)
        einfo.queue_id = (1, 1)

        ev = SimpleNamespace(sender_id=1, chat_id=1, id=10)
        await qmod.qundo_cmd(ev, "", None)

        assert (1, 2) in _bot.queue
        assert (1, 99) in _bot.queue
        assert _bot.queue_meta.get((1, 99), {}).get("priority") == 2
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        einfo.queue_id = orig_active
        _ = upload_pipeline


def test_b10_hardsub_and_watermark_preserve_audio_0_0_and_escape_drawtext(tmp_path, monkeypatch):
    from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd
    from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd

    # 1. Bitmap hardsub with audio at 0:0 and video at 0:1 must NOT clobber -map 0:0
    cmd = ["ffmpeg", "-i", "in.mkv", "-map", "0:0", "-map", "0:1", "-c:v", "libx265", "out.mkv"]
    updated, note = inject_hardsub_into_ffmpeg_cmd(
        cmd,
        bitmap_sub_rel_idx=0,
        video_stream_indices=[1],
        subtitle_stream_indices=[2],
    )
    assert note is not None
    maps = [updated[i + 1] for i in range(len(updated) - 1) if updated[i] == "-map"]
    assert "0:0" in maps
    assert "[vsub]" in maps
    assert "0:1" not in maps

    # 2. Image watermark with explicit -map 0:v:0 and -map 0:0 preserves -map 0:0 and uses [0:V:0]
    monkeypatch.chdir(tmp_path)
    logo = tmp_path / "fonts" / "logo.png"
    logo.parent.mkdir(exist_ok=True)
    logo.write_bytes(b"\x89PNG\r\n\x1a\n")
    wm_cmd = ["ffmpeg", "-i", "in.mkv", "-map", "0:v:0", "-map", "0:0", "-c:v", "libx265", "out.mkv"]
    wm_out, wm_note = apply_watermark_to_ffmpeg_cmd(
        wm_cmd, {"mode": "image", "image_path": str(logo), "position": "bottom-right", "opacity": 0.5}
    )
    assert wm_note is not None
    fc_idx = wm_out.index("-filter_complex")
    assert "[0:V:0]" in wm_out[fc_idx + 1]
    wm_maps = [wm_out[i + 1] for i in range(len(wm_out) - 1) if wm_out[i] == "-map"]
    assert "0:0" in wm_maps and "[vout]" in wm_maps

    # 3. Text drawtext escaping uses expansion=none and avoids breaking single-quoted text on apostrophe + %
    txt_cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mkv"]
    txt_out, txt_note = apply_watermark_to_ffmpeg_cmd(
        txt_cmd, {"mode": "text", "text": "100% It's [Live]: ok", "position": "top-left", "opacity": 0.5}
    )
    assert txt_note is not None
    vf_val = txt_out[txt_out.index("-vf") + 1]
    assert "expansion=none" in vf_val
    assert "'\\''" not in vf_val

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x90:d=0.1",
                "-vf",
                vf_val,
                "-frames:v",
                "1",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0
        assert "Stray %" not in proc.stderr


@pytest.mark.asyncio
async def test_b11_split_uses_0_V_and_sample_concat_escapes_single_quotes(monkeypatch, tmp_path):
    from bot.utils import sample_utils

    # 1. split_file_for_telegram_limit maps 0:V (not 0:v)
    big_file = tmp_path / "movie.mkv"
    big_file.write_bytes(b"0" * 4096)
    seen_argv: list[list[str]] = []

    async def _fake_split_exec(argv, **kwargs):
        seen_argv.append(list(argv))
        part1 = tmp_path / "parts" / "movie [Part 01].mkv"
        part2 = tmp_path / "parts" / "movie [Part 02].mkv"
        part1.parent.mkdir(parents=True, exist_ok=True)
        part1.write_bytes(b"a" * 512)
        part2.write_bytes(b"b" * 512)
        return 0, "", ""

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", _fake_split_exec)
    parts = await sample_utils.split_file_for_telegram_limit(
        str(big_file), str(tmp_path / "parts"), max_part_bytes=1024, duration=120.0
    )
    assert len(parts) == 2
    assert seen_argv
    assert "0:V" in seen_argv[0]
    assert "0:v" not in seen_argv[0]

    # 2. Fast /sample concat.txt escapes single quotes as '\''
    apos_dir = tmp_path / "Bob's Work"
    apos_dir.mkdir(parents=True)
    concat_written: list[str] = []

    async def _fake_sample_exec(argv, **kwargs):
        out_p = argv[-1]
        if "-f" in argv and "concat" in argv:
            list_p = argv[argv.index("-i") + 1]
            concat_written.append(Path(list_p).read_text(encoding="utf-8"))
        Path(out_p).write_bytes(b"clipdata")
        return 0, "", ""

    monkeypatch.setattr(
        sample_utils,
        "probe_media_details",
        AsyncMock(return_value={"duration": 200.0, "has_audio": False, "height": 1080}),
    )
    monkeypatch.setattr(sample_utils, "run_subprocess_exec", _fake_sample_exec)

    opts = sample_utils.SampleOptions(segments=2, clip_duration=5.0, fast=True)
    await sample_utils.generate_sample_montage(str(big_file), str(apos_dir), opts, output_name="ep.mkv")
    assert concat_written
    assert "Bob'\\''s Work" in concat_written[0]


@pytest.mark.asyncio
async def test_b12_track_policy_bcp47_mp4_sub_codec_and_off_override(monkeypatch):
    from bot.utils import track_utils
    from bot.workers.handlers import media_tools

    assert track_utils.normalize_lang_code("en-US") == "eng"
    assert track_utils.normalize_lang_code("pt-BR") == "por"
    assert track_utils.normalize_lang_code("zh-Hans") == "chi"

    profile = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080, "tags": {}},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "en-US"}},
            {"index": 2, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "en-US"}},
        ]
    }
    pol = track_utils.normalize_track_policy({"enabled": True, "audio_langs": ["eng"], "sub_langs": ["eng"]})

    # Explicit -c:s mov_text on MP4 keeps BCP-47 matched en-US text sub; -c:s copy drops ASS on MP4
    sel_mov, _ = track_utils.build_map_from_track_policy(
        profile, pol, out_ext=".mp4", cmd=["ffmpeg", "-i", "in.mkv", "-c:s", "mov_text", "out.mp4"]
    )
    assert "0:1" in sel_mov and "0:2" in sel_mov

    sel_copy, _ = track_utils.build_map_from_track_policy(
        profile, pol, out_ext=".mp4", cmd=["ffmpeg", "-i", "in.mkv", "-c:s", "copy", "out.mp4"]
    )
    assert "0:1" in sel_copy and "0:2" not in sel_copy

    # `/tracks rule off audio=jpn` keeps enabled=False
    saved = {}

    def _fake_update(k, v, persist=True):
        saved[k] = v
        return v

    monkeypatch.setattr(media_tools, "user_is_owner", lambda _u: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock())
    monkeypatch.setattr("bot.workers.handlers.settings.update_runtime_setting", _fake_update)

    ev = SimpleNamespace(sender_id=1)
    await media_tools._handle_tracks_rule_subcmd(ev, ["off", "audio=jpn"])
    assert saved["track_policy"]["enabled"] is False
    assert saved["track_policy"]["audio_langs"] == ["jpn"]


@pytest.mark.asyncio
async def test_b13_screenshots_allow_http_urls_and_reuse_duration(monkeypatch, tmp_path):
    from bot.utils import screenshot_utils

    async def _fail_probe(*a, **kw):
        raise AssertionError("get_video_metadata should be skipped when duration is provided")

    async def _fake_extract(video_path, ts, out_jpg):
        from PIL import Image
        Image.new("RGB", (32, 32), (100, 120, 140)).save(out_jpg, "JPEG")
        return True

    monkeypatch.setattr(screenshot_utils, "get_video_metadata", _fail_probe)
    monkeypatch.setattr(screenshot_utils, "_extract_frame", _fake_extract)

    frames = await screenshot_utils.generate_screenshots(
        "https://cdn.example.com/stream.mkv",
        count=2,
        work_dir=str(tmp_path),
        overlay_timestamps=False,
        duration=120.0,
    )
    assert len(frames) == 2


@pytest.mark.asyncio
async def test_b14_duplicate_token_preserves_flag_and_strips_countdown():
    from bot.workers.handlers import queue as qmod

    sentinel_flag = SimpleNamespace(pre="anime10", pri="high")
    tok = qmod._register_dup_force_token(-1001, 55, "5", 99, flag=sentinel_flag)
    entry = qmod._DUP_FORCE_TOKENS.pop(tok)
    assert entry["args"] is None
    assert entry["flag"] is sentinel_flag


@pytest.mark.asyncio
async def test_b15_rss_case_insensitive_null_url_allowlist_gallery_and_manage(monkeypatch, tmp_path):
    monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda url, **kw: url))
    from bot.workers.handlers import manage, media_tools, settings
    from bot.workers.uploaders import gallery

    # 1. max_output_ratio in ALLOWLISTED_SETTING_KEYS
    assert "max_output_ratio" in settings.ALLOWLISTED_SETTING_KEYS

    # 2. gallery attaches caption to first valid photo even when idx 0 is missing
    valid_img = tmp_path / "frame1.jpg"
    valid_img.write_bytes(b"\xff\xd8\xff\xe0valid")
    sent = AsyncMock(return_value=SimpleNamespace(id=2))
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(gallery.pyro, "send_photo", sent)
    await gallery.upload_screenshot_gallery(
        -1001,
        [(10.0, str(tmp_path / "missing.jpg")), (20.0, str(valid_img))],
        title="My Episode",
    )
    sent.assert_awaited_once()
    assert sent.await_args.kwargs["photo"] == str(valid_img)
    assert "My Episode" in sent.await_args.kwargs["caption"]

    # 3. manage.version2 accepts float versions ("2.5")
    monkeypatch.setattr(manage, "user_is_owner", lambda _u: True)
    monkeypatch.setattr(manage, "_persist_runtime_setting", lambda *a, **k: None)
    ev = SimpleNamespace(sender_id=1, reply=AsyncMock())
    v2_list = manage.get_var("version2")
    orig_v2 = list(v2_list)
    try:
        v2_list.clear()
        await manage.version2(ev, "2.5", None)
        assert v2_list == ["2.5"]
    finally:
        v2_list.clear()
        v2_list.extend(orig_v2)

    # 4. manage.auto_rename creates missing rename_file without FileNotFoundError
    fake_rf = str(tmp_path / "filters" / "Auto-rename.txt")
    monkeypatch.setattr(manage, "rename_file", fake_rf)
    monkeypatch.setattr(manage, "save2db2", AsyncMock())
    await manage.auto_rename(ev, "OldTitle|NewTitle", None)
    assert Path(fake_rf).read_text(encoding="utf-8").strip() == "OldTitle|NewTitle"

    # 5. _build_disk_view never renders empty <code></code> for 0-byte folders
    monkeypatch.setattr(
        media_tools,
        "get_disk_guard_status",
        lambda **kw: {
            "total_bytes": 1000,
            "used_bytes": 0,
            "free_bytes": 1000,
            "used_pct": 0.0,
            "free_gb": 1.0,
            "ok": True,
            "min_free_gb": 2.0,
        },
    )
    monkeypatch.setattr(media_tools, "_dir_size_bytes", lambda _p: 0)
    disk_html, _ = media_tools._build_disk_view()
    assert "<code></code>" not in disk_html

    # 6. RSS case-insensitive inf/exf and null-link skipping
    from bot.utils import rss_utils

    orig_rss = dict(_bot.rss_dict)
    orig_rss_chat = conf.RSS_CHAT
    sent_rss = []
    try:
        conf.RSS_CHAT = -1001
        _bot.rss_dict.clear()
        _bot.rss_dict["sub1"] = {
            "link": "https://example.com/rss",
            "last_feed": "https://example.com/old",
            "last_title": "Old",
            "paused": False,
            "inf": [["1080P"]],
            "exf": [["CAMRIP"]],
            "command": "/l",
            "chat": [None],
            "direct": False,
            "allow_rss_spam": True,
        }
        fake_feed = SimpleNamespace(
            entries=[
                {"title": "Anime 1080p NoLink", "link": None},
                {"title": "Anime 1080p CamRip", "link": "https://example.com/cam"},
                {"title": "Anime 1080p Good", "link": "https://example.com/good"},
                {"title": "Old", "link": "https://example.com/old"},
            ]
        )
        monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="<rss/>"))
        monkeypatch.setattr(rss_utils, "feedparse", lambda _h: fake_feed)
        monkeypatch.setattr(rss_utils, "send_rss", AsyncMock(side_effect=lambda msg, ch: sent_rss.append(msg)))
        monkeypatch.setattr(rss_utils, "save2db2", AsyncMock())
        await rss_utils.rss_monitor()
        assert sent_rss == ["/l https://example.com/good"]
    finally:
        conf.RSS_CHAT = orig_rss_chat
        _bot.rss_dict.clear()
        _bot.rss_dict.update(orig_rss)
