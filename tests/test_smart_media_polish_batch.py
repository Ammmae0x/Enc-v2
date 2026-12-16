"""Regression tests for Batch B: Smart Best-Frame Thumbnail (#1), Estimator (#4), and Clean Metadata / Track Badges (#12)."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot.config import _bot, conf
from bot.utils import caption_template as ct
from bot.utils import os_utils, sample_utils
from bot.utils.video_filters import apply_clean_metadata_flags
from bot.workers.handlers import e_callbacks, media_tools, settings
from bot.workers.uploaders.upload import _resolve_upload_thumb


def _extract_cb_data(btn) -> str:
    """Extract callback string across Telethon <1.46, Telethon 1.46+ KeyboardInlineButton, Pyrogram/wzgram, and dict mocks."""
    if isinstance(btn, dict):
        raw = btn.get("data") if btn.get("data") is not None else btn.get("callback_data")
    else:
        raw = getattr(btn, "callback_data", None)
        if raw is None:
            raw = getattr(btn, "data", None)
        if raw is None:
            raw = getattr(getattr(btn, "type", None), "data", None)
        if raw is None:
            raw = getattr(getattr(btn, "button", None), "data", None)
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8")
    return str(raw)


# ---------------------------------------------------------------------------
# Feature #1: Smart Best-Frame Auto-Thumbnail Picker
# ---------------------------------------------------------------------------


def test_score_thumbnail_frame_rejects_bad_frames_and_prefers_sharp(tmp_path):
    black_p = str(tmp_path / "black.jpg")
    white_p = str(tmp_path / "white.jpg")
    flat_p = str(tmp_path / "flat.jpg")
    soft_p = str(tmp_path / "soft.jpg")
    sharp_p = str(tmp_path / "sharp.jpg")

    with Image.new("RGB", (320, 180), (4, 4, 4)) as im:
        im.save(black_p, "JPEG")
    with Image.new("RGB", (320, 180), (250, 250, 250)) as im:
        im.save(white_p, "JPEG")
    with Image.new("RGB", (320, 180), (110, 110, 110)) as im:
        im.save(flat_p, "JPEG")

    # Soft low-contrast band
    with Image.new("RGB", (320, 180), (95, 110, 125)) as im:
        for y in range(60, 120):
            for x in range(80, 240):
                im.putpixel((x, y), (118, 128, 138))
        im.save(soft_p, "JPEG")

    # Sharp checkerboard detail
    with Image.new("RGB", (320, 180), (40, 40, 40)) as im:
        for y in range(20, 160):
            for x in range(20, 300):
                if ((x // 8) + (y // 8)) % 2 == 0:
                    im.putpixel((x, y), (225, 225, 225))
        im.save(sharp_p, "JPEG")

    assert os_utils._score_thumbnail_frame(black_p) is None
    assert os_utils._score_thumbnail_frame(white_p) is None
    assert os_utils._score_thumbnail_frame(flat_p) is None

    soft_score = os_utils._score_thumbnail_frame(soft_p)
    sharp_score = os_utils._score_thumbnail_frame(sharp_p)
    assert soft_score is not None and sharp_score is not None
    assert sharp_score > soft_score


@pytest.mark.asyncio
async def test_select_best_video_thumbnail_cleans_rejected_and_picks_sharpest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings.update_runtime_setting("smart_thumb", True, persist=False)

    out_path = str(tmp_path / "final_thumb.jpg")
    cmds: list[str] = []
    idx_counter = 0

    async def fake_enshell(cmd):
        nonlocal idx_counter
        idx_counter += 1
        cmds.append(" ".join(str(x) for x in cmd))
        cand_out = cmd[-2]
        if idx_counter == 1:
            # Dark frame -> rejected
            with Image.new("RGB", (320, 180), (2, 2, 2)) as im:
                im.save(cand_out, "JPEG")
        elif idx_counter == 2:
            # Soft frame -> lower score
            with Image.new("RGB", (320, 180), (95, 110, 125)) as im:
                for y in range(60, 120):
                    for x in range(80, 240):
                        im.putpixel((x, y), (125, 130, 140))
                im.save(cand_out, "JPEG")
        elif idx_counter == 3:
            # Sharp crisp checkerboard -> clear winner with recognizable marker pixel
            with Image.new("RGB", (320, 180), (35, 35, 35)) as im:
                for y in range(10, 170):
                    for x in range(10, 310):
                        if ((x // 6) + (y // 6)) % 2 == 0:
                            im.putpixel((x, y), (235, 235, 235))
                for my in range(24):
                    for mx in range(24):
                        im.putpixel((mx, my), (200, 10, 10))
                im.save(cand_out, "JPEG")
        else:
            # Flat/dark remaining candidates
            with Image.new("RGB", (320, 180), (5, 5, 5)) as im:
                im.save(cand_out, "JPEG")
        return (MagicMock(), "", "")

    with patch("bot.utils.os_utils.get_video_metadata", new_callable=AsyncMock) as mock_meta, patch(
        "bot.utils.os_utils.enshell", side_effect=fake_enshell
    ):
        mock_meta.return_value = (120, 1920, 1080)
        res = await os_utils.get_video_thumbnail("movie.mkv", output=out_path, with_dur=True)

    assert res == (out_path, 120)
    assert os.path.isfile(out_path)
    assert len(cmds) == 6  # 12%..82% candidates
    assert all("scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'" in c for c in cmds)
    assert all("-threads" in c for c in cmds)
    # Temp candidate dirs cleaned up
    assert [p for p in tmp_path.iterdir() if p.name.startswith("sthumb_")] == []
    with Image.open(out_path) as chosen_img:
        r, g, b = chosen_img.getpixel((12, 12))
        assert r > 150 and g < 60 and b < 60


@pytest.mark.asyncio
async def test_select_best_video_thumbnail_falls_back_to_legacy_on_error(tmp_path):
    settings.update_runtime_setting("smart_thumb", True, persist=False)
    out_path = str(tmp_path / "fallback_thumb.jpg")

    with patch("bot.utils.os_utils.get_video_metadata", new_callable=AsyncMock) as mock_meta, patch(
        "bot.utils.os_utils.tempfile.mkdtemp", side_effect=RuntimeError("mkdtemp boom")
    ), patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell, patch(
        "bot.utils.os_utils.is_image_blank_or_black", return_value=False
    ):
        mock_meta.return_value = (90, 1920, 1080)

        async def _write_legacy(cmd):
            with Image.new("RGB", (320, 180), (120, 120, 120)) as im:
                im.save(out_path, "JPEG")
            return (MagicMock(), "", "")

        mock_enshell.side_effect = _write_legacy
        res = await os_utils.get_video_thumbnail("movie.mkv", output=out_path, with_dur=False)

    assert res == out_path
    assert os.path.isfile(out_path)


@pytest.mark.asyncio
async def test_resolve_upload_thumb_respects_custom_thumb_jpg_when_smart_thumb_enabled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "thumb.jpg").write_bytes(b"custom-jpeg")
    settings.update_runtime_setting("smart_thumb", True, persist=False)

    with patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock) as mock_prep:
        mock_prep.return_value = "temp_gen.jpg"
        chosen = await _resolve_upload_thumb("video.mkv", None, "temp_gen.jpg", duration=100)
        assert chosen == "thumb.jpg"
        mock_prep.assert_not_awaited()

        (tmp_path / "thumb.jpg").unlink()
        chosen2 = await _resolve_upload_thumb("video.mkv", None, "temp_gen.jpg", duration=100)
        assert chosen2 == "temp_gen.jpg"
        mock_prep.assert_awaited_once()


# ---------------------------------------------------------------------------
# Feature #4: Interactive What-If Compression Estimator (/crftest est)
# ---------------------------------------------------------------------------


def test_parse_crftest_est_args():
    assert sample_utils.parse_crftest_est_args("est") == (True, [])
    assert sample_utils.parse_crftest_est_args("est https://cdn.example/video.mkv") == (
        True,
        ["https://cdn.example/video.mkv"],
    )
    assert sample_utils.parse_crftest_est_args("whatif clip.mp4") == (True, ["clip.mp4"])
    assert sample_utils.parse_crftest_est_args("24,27,30") == (False, [])
    assert sample_utils.parse_crftest_est_args("") == (False, [])


@pytest.mark.asyncio
async def test_run_compression_estimator_profiles_and_cleanup_on_error(tmp_path):
    work_dir = str(tmp_path / "est_work")
    probe_meta = {
        "duration": 600.0,
        "size_bytes": 400 * 1024 * 1024,
        "height": 1080,
        "width": 1920,
        "vcodec": "h264",
        "audio_streams": [{"index": 1, "codec": "aac", "channels": 2, "bit_rate": 128000}],
        "subtitle_streams": [],
    }
    captured_threads: list[list[str]] = []

    async def fake_run_slices(src_path, enc_args, rc_flag, slices, crf_val, pdir, tag, timeout_per_slice=25.0):
        captured_threads.append(list(enc_args))
        assert len(slices) == 3
        if tag == "fast":
            return 1_200_000
        if tag == "10bit":
            return 900_000
        return 1_500_000

    with patch("bot.utils.sample_utils.probe_media_details", new_callable=AsyncMock, return_value=probe_meta), patch(
        "bot.utils.target_size._run_probe_slices", side_effect=fake_run_slices
    ):
        report = await sample_utils.run_compression_estimator(
            "movie.mkv",
            work_dir,
            active_template='ffmpeg -i "{}" -c:v libx265 -crf 24 "{}" -y',
        )

    assert len(report["results"]) == 3
    keys = [r["key"] for r in report["results"]]
    assert keys == ["fast", "10bit", "active"]
    assert all("-threads" in args and "2" in args for args in captured_threads)
    html = sample_utils.format_estimator_report(report, "Movie [1080p].mkv")
    assert "What-If Compression Estimator" in html
    assert "Fast (720p 8-bit)" in html
    assert "10-bit (720p HEVC)" in html
    assert [p for p in os.listdir(work_dir) if p.startswith("est_")] == []

    # Verify strict temp cleanup on cancellation/exception
    async def fail_slices(*_a, **_kw):
        raise asyncio.CancelledError("aborted")

    with patch("bot.utils.sample_utils.probe_media_details", new_callable=AsyncMock, return_value=probe_meta), patch(
        "bot.utils.target_size._run_probe_slices", side_effect=fail_slices
    ):
        with pytest.raises(asyncio.CancelledError):
            await sample_utils.run_compression_estimator("movie.mkv", work_dir)
    assert [p for p in os.listdir(work_dir) if p.startswith("est_")] == []


@pytest.mark.asyncio
async def test_crftest_est_command_and_one_tap_queue_callback():
    media_tools._ESTIMATOR_SESSIONS.clear()
    fake_media = SimpleNamespace(id=777, file=object(), video=object(), document=None)
    fake_event = SimpleNamespace(sender_id=101, chat_id=101, id=778, is_reply=True)
    status_msg = SimpleNamespace(id=779, chat_id=101)
    edited_calls: list[dict] = []

    async def fake_edit(msg, text, **kwargs):
        edited_calls.append({"msg": msg, "text": text, "kwargs": kwargs})

    fake_report = {
        "source_duration": 300.0,
        "source_size": 200 * 1024 * 1024,
        "slices": [(60.0, 2.0), (150.0, 2.0), (240.0, 2.0)],
        "sample_duration": 6.0,
        "results": [
            {"key": "fast", "label": "Fast (720p 8-bit)", "preset_name": "hevc720_fast", "projected_bytes": 60_000_000, "saved_pct": 70.0, "eta_seconds": 120.0, "is_copy": False},
            {"key": "10bit", "label": "10-bit (720p HEVC)", "preset_name": "hevc720_10bit", "projected_bytes": 48_000_000, "saved_pct": 76.0, "eta_seconds": 150.0, "is_copy": False},
            {"key": "copy", "label": "Copy (Original)", "preset_name": None, "projected_bytes": 200 * 1024 * 1024, "saved_pct": 0.0, "eta_seconds": 0.0, "is_copy": True},
        ],
    }

    with patch("bot.workers.handlers.media_tools.user_is_allowed", return_value=True), patch(
        "bot.workers.handlers.media_tools.reply_message", new_callable=AsyncMock, return_value=status_msg
    ), patch(
        "bot.workers.handlers.media_tools._acquire_media_source",
        new_callable=AsyncMock,
        return_value=("video.mkv", "Episode 01.mkv", None, fake_media),
    ), patch(
        "bot.workers.handlers.media_tools.run_compression_estimator",
        new_callable=AsyncMock,
        return_value=fake_report,
    ), patch("bot.workers.handlers.media_tools.edit_message", side_effect=fake_edit):
        await media_tools.crftest_cmd(fake_event, "est", None)

    assert len(edited_calls) == 1
    buttons = edited_calls[0]["kwargs"]["buttons"]
    cb_strings = [_extract_cb_data(b) for row in buttons for b in row]
    assert all(len(s.encode("utf-8")) <= 64 for s in cb_strings)
    fast_cb = next(s for s in cb_strings if s.endswith("_fast"))
    assert e_callbacks._resolve_callback_handler(fast_cb) is not None

    # Click [Fast] one-tap enqueue button
    q_fast = SimpleNamespace(
        id=9001,
        from_user=SimpleNamespace(id=101),
        data=fast_cb.encode(),
        message=status_msg,
        answer=AsyncMock(),
    )
    fake_client = SimpleNamespace(get_messages=AsyncMock(return_value=fake_media))
    with patch("bot.workers.handlers.media_tools.user_is_allowed", return_value=True), patch(
        "bot.workers.handlers.media_tools.safe_callback_answer", new_callable=AsyncMock
    ), patch("bot.workers.handlers.queue.pencode", new_callable=AsyncMock, return_value=True) as mock_pencode, patch(
        "bot.workers.handlers.media_tools.edit_message", new_callable=AsyncMock
    ) as mock_edit:
        await media_tools.estimator_action_callback(fake_client, q_fast)

    mock_pencode.assert_awaited_once_with(fake_media, "-pre hevc720_fast", 101)
    assert mock_edit.await_args.kwargs["buttons"] == []

    # Click [Skip] on another session
    tok2 = media_tools._register_estimator_session(101, 777, 101, "Episode 02.mkv", "<b>Est</b>")
    q_skip = SimpleNamespace(
        id=9002,
        from_user=SimpleNamespace(id=101),
        data=f"crfe_{tok2}_skip".encode(),
        message=status_msg,
        answer=AsyncMock(),
    )
    with patch("bot.workers.handlers.media_tools.user_is_allowed", return_value=True), patch(
        "bot.workers.handlers.media_tools.safe_callback_answer", new_callable=AsyncMock
    ), patch("bot.workers.handlers.queue.pencode", new_callable=AsyncMock) as mock_pencode2, patch(
        "bot.workers.handlers.media_tools.edit_message", new_callable=AsyncMock
    ) as mock_edit2:
        await media_tools.estimator_action_callback(fake_client, q_skip)

    mock_pencode2.assert_not_awaited()
    assert tok2 not in media_tools._ESTIMATOR_SESSIONS
    assert "Skipped" in mock_edit2.await_args.args[1]


# ---------------------------------------------------------------------------
# Feature #12: Clean Metadata Scrubber & Auto Track Badges
# ---------------------------------------------------------------------------


def test_apply_clean_metadata_flags_preserves_chapters_and_stream_languages():
    src_meta = {
        "audio_streams": [
            {"index": 1, "codec": "opus", "language": "jpn"},
            {"index": 2, "codec": "aac", "language": "eng"},
        ],
        "subtitle_streams": [
            {"index": 3, "codec": "ass", "language": "ara"},
            {"index": 4, "codec": "ass", "language": "und"},
        ],
    }
    cmd = [
        "ffmpeg", "-i", "in.mkv",
        "-c:v", "libx265", "-crf", "26",
        "-map", "0:v:0", "-map", "0:a", "-map", "0:s?",
        "out.mkv", "-y",
    ]
    rewritten, note = apply_clean_metadata_flags(cmd, clean_title="Frieren S01E01", src_meta=src_meta)
    assert note is not None
    assert rewritten[-2:] == ["out.mkv", "-y"]
    joined = " ".join(rewritten)
    assert "-map_metadata -1" in joined
    assert "-map_chapters 0" in joined
    assert "title=Frieren S01E01" in joined
    assert "-metadata:s:a:0 language=jpn" in joined
    assert "-metadata:s:a:1 language=eng" in joined
    assert "-metadata:s:s:0 language=ara" in joined
    assert "-metadata:s:s:1" not in joined  # und omitted cleanly

    # Idempotent if already set
    rewritten2, note2 = apply_clean_metadata_flags(rewritten, clean_title="Other", src_meta=src_meta)
    assert rewritten2 == rewritten
    assert note2 is None


def test_format_track_badges_and_caption_template():
    prof = {
        "height": 1080,
        "width": 1920,
        "vcodec": "hevc",
        "audio_tracks": [
            {"language": "jpn"},
            {"language": "en"},
            {"language": "japanese"},  # deduplicated
        ],
        "subtitle_streams": [
            {"language": "ar"},
            {"language": "eng"},
            {"language": "und"},
        ],
    }
    badges = ct.format_track_badges(prof)
    assert badges == "🔊 JP, EN | 💬 AR, EN"
    assert ct.format_track_badges({}) == ""
    assert "track_badges" in ct.SUPPORTED_TOKENS

    ctx = ct.build_caption_context(
        filename="[Group] Anime S01E01 (1080p).mkv",
        out_profile=prof,
        input_bytes=500_000_000,
        output_bytes=150_000_000,
    )
    assert ctx["track_badges"] == "🔊 JP, EN | 💬 AR, EN"
    rendered = ct.render_caption_template("{title}{?track_badges} | {track_badges}{/track_badges}", ctx)
    assert rendered.endswith("| 🔊 JP, EN | 💬 AR, EN")


def test_batch_b_settings_persistence_roundtrip(tmp_path):
    settings_path = str(tmp_path / ".settings.json")
    assert {"smart_thumb", "clean_metadata"} <= settings.ALLOWLISTED_SETTING_KEYS
    assert settings.ALLOWLISTED_SETTING_KEYS == set(settings.snapshot_runtime_settings().keys())

    # Media tab displays both toggles and callbacks flip & persist
    html, buttons = settings.render_settings_panel("media")
    cb_list = [_extract_cb_data(b) for row in buttons for b in row]
    assert "cfg_tog_sthumb_media" in cb_list
    assert "cfg_tog_cleanmeta_media" in cb_list
    assert "Smart Best-Frame Thumb" in html
    assert "Clean Metadata Scrubber" in html

    alert1, _, _ = settings.handle_settings_callback_action("cfg_tog_sthumb_media", settings_path=settings_path)
    alert2, _, _ = settings.handle_settings_callback_action("cfg_tog_cleanmeta_media", settings_path=settings_path)
    assert "ON" in alert1 and "ON" in alert2
    assert _bot.smart_thumb is True and conf.SMART_THUMB is True
    assert _bot.clean_metadata is True and conf.CLEAN_METADATA is True

    # Simulate cold restart restore
    _bot.smart_thumb = False
    _bot.clean_metadata = False
    conf.SMART_THUMB = False
    conf.CLEAN_METADATA = False
    restored = settings.init_settings_on_startup(path=settings_path)
    assert restored.get("smart_thumb") is True
    assert restored.get("clean_metadata") is True
    assert _bot.smart_thumb is True and conf.SMART_THUMB is True
    assert _bot.clean_metadata is True and conf.CLEAN_METADATA is True
