"""Regression tests for confirmed Phase 1B audit fixes (A1-A8)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot.utils import (
    audio_utils,
    compare_utils,
    sheet_utils,
    sub_utils,
    watermark_utils,
)
from bot.utils.ui_utils import utf16_len
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import transcode as transcode_mod
from bot.workers.handlers import manage as manage_mod
from bot.workers.handlers import media_tools
from bot.workers.uploaders import coordinator as coord_mod


@pytest.mark.asyncio
async def test_a1_norm_and_hardsub_pass_html_parse_mode(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    fake_src = tmp_path / "My__Show__[1080p].mkv"
    fake_out = tmp_path / "My__Show__[norm].mkv"
    fake_src.write_bytes(b"src")
    fake_out.write_bytes(b"out")

    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _uid: True)
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _uid: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=SimpleNamespace(id=50, chat_id=-600)))
    monkeypatch.setattr(media_tools, "edit_message", AsyncMock())
    monkeypatch.setattr(media_tools, "try_delete", AsyncMock())

    # 1. /norm
    norm_up = MagicMock(is_cancelled=False, upload_error=None, start=AsyncMock(return_value=SimpleNamespace(id=51)))
    monkeypatch.setattr(media_tools, "uploader", lambda *a, **kw: norm_up)
    monkeypatch.setattr(
        media_tools,
        "_acquire_media_source",
        AsyncMock(return_value=(str(fake_src), fake_src.name, None, None)),
    )
    monkeypatch.setattr(
        audio_utils,
        "normalize_audio_remux",
        AsyncMock(return_value=(str(fake_out), {"input_i": -24.0, "input_tp": -2.0, "input_lra": 7.0, "target_i": -16.0})),
    )
    ev_norm = SimpleNamespace(sender_id=101, chat_id=-600, id=1, is_reply=True)
    await media_tools.norm_cmd(ev_norm, "", None)
    assert norm_up.start.await_args.kwargs.get("parse_mode") == "html"

    # 2. /hardsub video branch with parse_mode="html"
    hs_up1 = MagicMock(is_cancelled=False, upload_error=None, start=AsyncMock(return_value=SimpleNamespace(id=52)))
    monkeypatch.setattr(media_tools, "uploader", lambda *a, **kw: hs_up1)
    monkeypatch.setattr(
        sub_utils,
        "run_standalone_hardsub",
        AsyncMock(return_value=(str(fake_out), {"language": "eng", "codec_name": "ass", "is_bitmap": False})),
    )
    ev_hs1 = SimpleNamespace(sender_id=101, chat_id=-600, id=2, is_reply=False)
    await media_tools.hardsub_cmd(ev_hs1, "", None)
    assert hs_up1.start.await_args.kwargs.get("parse_mode") == "html"

    # 3. /hardsub reply-to-subtitle branch with pending video also uses parse_mode="html"
    sub_file = tmp_path / "staged.srt"
    sub_file.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
    stage_msg = SimpleNamespace(id=10, document=SimpleNamespace(file_name="staged.srt"))
    hs_up2 = MagicMock(is_cancelled=False, upload_error=None, start=AsyncMock(return_value=SimpleNamespace(id=53)))
    monkeypatch.setattr(media_tools, "uploader", lambda *a, **kw: hs_up2)
    monkeypatch.setattr(media_tools, "_resolve_pyro_message", AsyncMock(return_value=stage_msg))

    async def _fake_dl_doc(_cli, _msg, dst):
        with open(dst, "w", encoding="utf-8") as fh:
            fh.write("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
        return dst

    monkeypatch.setattr(media_tools, "_download_pyro_doc_to_path", AsyncMock(side_effect=_fake_dl_doc))
    monkeypatch.setattr(
        media_tools,
        "_acquire_media_source",
        AsyncMock(return_value=(str(fake_src), fake_src.name, None, None)),
    )
    ev_hs2 = SimpleNamespace(
        sender_id=101,
        chat_id=-600,
        id=3,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=SimpleNamespace(id=10)),
    )
    await media_tools.hardsub_cmd(ev_hs2, fake_src.name, None)
    assert hs_up2.start.await_args.kwargs.get("parse_mode") == "html"


@pytest.mark.asyncio
async def test_a2_pipeline_records_src_uri_and_compare_validates_msgs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    compare_utils.reset_compare_state()
    try:
        # Part 1: UploadPipelineManager passes ctx.src_uri to record_compare_pair via _tc.upload_to_all
        out_file = tmp_path / "encoded.mkv"
        out_file.write_bytes(b"encoded-bytes")

        async def _fake_upload_to_all(**_kw):
            return coord_mod.UploadStageResult(
                telegram=coord_mod.UploadResult(
                    destination="telegram",
                    success=True,
                    state="DONE",
                    message=SimpleNamespace(id=900),
                )
            )

        ctx = pipeline_mod.UploadJobContext(
            queue_id=(12345, 700),
            chat_id=12345,
            target_chat_id=12345,
            target_c_id=None,
            enc_id="enc_a2",
            name="ep01.mkv",
            fname="ep01_enc.mkv",
            out=str(out_file),
            src_uri="https://cdn.example.com/ep01.mkv?sig=1",
            message=SimpleNamespace(id=700),
            sender_id=12345,
            sender_id_num=12345,
            caption="done",
        )
        mgr = pipeline_mod.UploadPipelineManager()
        with (
            patch.object(transcode_mod, "upload_to_all", _fake_upload_to_all),
            patch.object(transcode_mod, "forward_", new=AsyncMock()),
            patch.object(transcode_mod, "info", new=AsyncMock(return_value=None)),
            patch.object(transcode_mod, "save2db", new=AsyncMock()),
            patch.object(transcode_mod, "skip", MagicMock()),
            patch.object(transcode_mod, "mark_file_as_done", MagicMock()),
            patch.object(transcode_mod, "s_remove", MagicMock()),
            patch("bot.utils.journal_utils.record_checkpoint", MagicMock()),
            patch("bot.utils.journal_utils.clear_checkpoint", MagicMock()),
        ):
            await mgr._process_job(ctx)

        rec = compare_utils.lookup_compare_source(12345, 900)
        assert rec is not None
        assert rec["src_uri"] == "https://cdn.example.com/ep01.mkv?sig=1"

        # Part 2: compare_cmd resolves URL from /l text src_msg and rejects plain non-media msgid
        monkeypatch.setattr(media_tools, "user_is_allowed", lambda _uid: True)
        monkeypatch.setattr(media_tools, "user_is_owner", lambda _uid: True)
        status_mock = MagicMock(id=801, chat_id=12345)
        edit_mock = AsyncMock()
        monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=status_mock))
        monkeypatch.setattr(media_tools, "edit_message", edit_mock)

        compare_utils.record_compare_pair(
            12345,
            901,
            src_chat_id=12345,
            src_msg_id=501,
            src_name="ep02.mkv",
            enc_name="ep02_enc.mkv",
        )
        enc_msg = SimpleNamespace(id=901, video=SimpleNamespace(file_name="ep02_enc.mkv"), document=None)
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]))
        src_link_msg = SimpleNamespace(id=501, video=None, document=None, text="/l https://example.com/ep02.mkv")

        async def _resolve_map(_cli, _cid, mid):
            if int(mid) == 901:
                return enc_msg
            if int(mid) == 501:
                return src_link_msg
            if int(mid) == 601:
                return SimpleNamespace(id=601, video=None, document=None, text="just some chat text")
            return None

        dl_mock = AsyncMock(return_value=(str(out_file), "ep02_enc.mkv", None))
        cmp_mock = AsyncMock(side_effect=RuntimeError("stop-here"))
        monkeypatch.setattr(media_tools, "_resolve_pyro_message", _resolve_map)
        monkeypatch.setattr(media_tools, "_download_compare_media", dl_mock)
        monkeypatch.setattr(compare_utils, "run_quality_comparison", cmp_mock)

        ev = SimpleNamespace(
            sender_id=12345,
            chat_id=12345,
            id=902,
            is_reply=True,
            get_reply_message=AsyncMock(return_value=SimpleNamespace(id=901)),
        )
        await media_tools.compare_cmd(ev, "", None)
        assert cmp_mock.await_count == 1
        assert cmp_mock.await_args.args[0] == "https://example.com/ep02.mkv"
        assert dl_mock.await_count == 1  # only encoded telegram video downloaded

        # Now try `/compare 601 901` where 601 is plain chat text -> rejects before downloading
        dl_mock.reset_mock()
        ev_plain = SimpleNamespace(sender_id=12345, chat_id=12345, id=903, is_reply=False)
        await media_tools.compare_cmd(ev_plain, "601 901", None)
        assert dl_mock.await_count == 0
        assert any("has no downloadable video/document" in str(c.args[1]) for c in edit_mock.await_args_list)
    finally:
        compare_utils.reset_compare_state()


@pytest.mark.asyncio
async def test_a3_hardsub_preserves_staged_external_sub_when_source_fails(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    sub_utils._PENDING_EXTERNAL_SUBS.clear()
    try:
        stage_dir = tmp_path / "staged_sub_dir"
        stage_dir.mkdir()
        sub_path = stage_dir / "arabic.srt"
        sub_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")

        sub_utils.set_pending_hardsub_file(101, -600, str(sub_path), owned_dir=str(stage_dir), display_name="arabic.srt")

        monkeypatch.setattr(media_tools, "user_is_allowed", lambda _uid: True)
        monkeypatch.setattr(media_tools, "user_is_owner", lambda _uid: True)
        monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=SimpleNamespace(id=70, chat_id=-600)))
        monkeypatch.setattr(media_tools, "edit_message", AsyncMock())
        monkeypatch.setattr(media_tools, "try_delete", AsyncMock())
        monkeypatch.setattr(media_tools, "_acquire_media_source", AsyncMock(return_value=(None, None, None, None)))

        ev_fail = SimpleNamespace(sender_id=101, chat_id=-600, id=71, is_reply=False)
        await media_tools.hardsub_cmd(ev_fail, "", None)

        # Staged subtitle file & pending entry must still exist!
        assert sub_path.is_file()
        assert (101, -600) in sub_utils._PENDING_EXTERNAL_SUBS

        # Subsequent valid /hardsub consumes it cleanly
        fake_vid = tmp_path / "video.mkv"
        fake_out = tmp_path / "out.mkv"
        fake_vid.write_bytes(b"v")
        fake_out.write_bytes(b"o")
        seen: list[str] = []

        async def _fake_hs(_src, _wd, _opts, *, external_sub_path=None, **_kw):
            seen.append(str(external_sub_path))
            return str(fake_out), {"language": "ext", "codec_name": "srt", "is_bitmap": False}

        up_inst = MagicMock(is_cancelled=False, upload_error=None, start=AsyncMock(return_value=SimpleNamespace(id=72)))
        monkeypatch.setattr(media_tools, "_acquire_media_source", AsyncMock(return_value=(str(fake_vid), "video.mkv", None, None)))
        monkeypatch.setattr(sub_utils, "run_standalone_hardsub", _fake_hs)
        monkeypatch.setattr(media_tools, "uploader", lambda *a, **kw: up_inst)

        await media_tools.hardsub_cmd(ev_fail, "", None)
        assert seen == [str(sub_path)]
        assert not sub_path.exists()
    finally:
        sub_utils._PENDING_EXTERNAL_SUBS.clear()


@pytest.mark.asyncio
async def test_a4_pipeline_worker_teardown_guards_missing_event_loop(monkeypatch):
    mgr = pipeline_mod.UploadPipelineManager()
    mgr._ensure_loop()

    worker = asyncio.create_task(mgr._upload_worker())
    await asyncio.sleep(0)

    # Simulate interpreter/loop teardown where asyncio.current_task() raises RuntimeError in finally:
    monkeypatch.setattr(
        pipeline_mod.asyncio,
        "current_task",
        lambda: (_ for _ in ()).throw(RuntimeError("no running loop")),
    )
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker


def test_a5_render_contact_sheet_closes_canvas_and_overlay_on_error(monkeypatch, tmp_path):
    frame = tmp_path / "f1.jpg"
    Image.new("RGB", (64, 36), (50, 80, 120)).save(frame)
    closed_imgs: list[object] = []

    orig_new = sheet_utils.Image.new

    def _spy_new(*args, **kwargs):
        img = orig_new(*args, **kwargs)
        orig_close = img.close

        def _tracked_close():
            closed_imgs.append(img)
            return orig_close()

        img.close = _tracked_close
        return img

    monkeypatch.setattr(sheet_utils.Image, "new", _spy_new)
    monkeypatch.setattr(sheet_utils.ImageDraw, "Draw", lambda *_a, **_kw: SimpleNamespace(
        rectangle=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("draw failure")),
        line=lambda *_a, **_kw: None,
        text=lambda *_a, **_kw: None,
        textbbox=lambda *_a, **_kw: (0, 0, 10, 10),
        rounded_rectangle=lambda *_a, **_kw: None,
    ))

    with pytest.raises(RuntimeError, match="draw failure"):
        sheet_utils.render_contact_sheet([(1.0, str(frame))], str(tmp_path / "sheet.jpg"), rows=1, cols=1, duration=10.0)

    # Initial canvas was closed in finally despite the mid-render exception
    assert len(closed_imgs) >= 1


def test_a6_format_compare_caption_html_clamps_by_utf16_units():
    emoji_name = "🎬" * 350 + "__ep01__.mkv"
    res = {
        "metrics": {
            "ssim": 0.9912,
            "psnr": 42.5,
            "vmaf": 96.4,
            "verdict": "Transparent 🔥🚀✨",
            "clips": [
                {"pct": 20, "ssim": 0.99, "psnr": 42.0, "vmaf": 96.0},
                {"pct": 50, "ssim": 0.99, "psnr": 42.0, "vmaf": 96.0},
                {"pct": 80, "ssim": 0.99, "psnr": 42.0, "vmaf": 96.0},
            ],
        },
        "src_meta": {"size_bytes": 1024 * 1024 * 500},
        "enc_meta": {"size_bytes": 1024 * 1024 * 200},
        "src_name": emoji_name,
        "enc_name": emoji_name,
    }
    cap = compare_utils.format_compare_caption_html(res)
    assert utf16_len(cap) <= 1020


@pytest.mark.asyncio
async def test_a7_watermark_clear_resets_image_path_and_deletes_old_fonts_image(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()
    default_img = fonts_dir / "watermark.png"
    custom_img = fonts_dir / "custom_logo.png"
    default_img.write_bytes(b"\x89PNG\r\n\x1a\n1")
    custom_img.write_bytes(b"\x89PNG\r\n\x1a\n2")

    monkeypatch.setattr(watermark_utils, "WATERMARK_IMG_PATH", str(default_img))
    watermark_utils.save_watermark_config(
        {
            "enabled": True,
            "mode": "image",
            "text": "Tag",
            "image_path": str(custom_img),
            "position": "top-right",
            "opacity": 0.6,
            "scale_pct": 18,
        }
    )

    monkeypatch.setattr(manage_mod, "user_is_owner", lambda _uid: True)
    monkeypatch.setattr(manage_mod, "reply_message", AsyncMock())
    ev = SimpleNamespace(sender_id=101, chat_id=101, id=1)

    await manage_mod.watermark_cmd(ev, "clear", None)

    cfg = watermark_utils.load_watermark_config()
    assert cfg["enabled"] is False
    assert cfg["text"] == ""
    assert cfg["mode"] == "text"
    assert cfg["image_path"] == str(default_img)
    assert not default_img.exists()
    assert not custom_img.exists()


@pytest.mark.asyncio
async def test_a8_tracks_callback_avoids_sync_rmtree_in_pop_track_session(monkeypatch):
    pop_calls: list[bool] = []
    async_clean_calls: list[bool] = []

    def _fake_pop(token, cleanup_dir=True):
        pop_calls.append(cleanup_dir)
        return {"token": token, "temp_dir": "/tmp/fake"}

    async def _fake_async_clean(_sess, cleanup_dir=True):
        async_clean_calls.append(cleanup_dir)

    monkeypatch.setattr(media_tools, "extract_callback_identity", lambda _q: (101, -600, 200, "trk_s_tok1"))
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _uid: True)
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _uid: True)
    monkeypatch.setattr(
        media_tools,
        "get_track_session",
        lambda _tok: {"owner_id": 101, "streams": [{"index": 0, "codec_type": "video", "selected": True}]},
    )
    monkeypatch.setattr(media_tools, "build_map_args_from_selection", lambda _s: ["-map", "0:0"])
    monkeypatch.setattr(media_tools, "set_pending_next_map", lambda _m: None)
    monkeypatch.setattr(media_tools, "pop_track_session", _fake_pop)
    monkeypatch.setattr(media_tools, "cleanup_track_session_async", _fake_async_clean)
    monkeypatch.setattr(media_tools, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(media_tools, "edit_message", AsyncMock())

    q = MagicMock(message=MagicMock())
    await media_tools.tracks_callback(None, q)
    assert pop_calls == [False]
    assert async_clean_calls == [True]

    # Also test close ("x") action
    pop_calls.clear()
    async_clean_calls.clear()
    monkeypatch.setattr(media_tools, "extract_callback_identity", lambda _q: (101, -600, 200, "trk_x_tok1"))
    monkeypatch.setattr(media_tools.tg_gate, "execute", AsyncMock())
    await media_tools.tracks_callback(None, q)
    assert pop_calls == [False]
    assert async_clean_calls == [True]
