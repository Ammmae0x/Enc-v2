"""Fast unit tests for Stage 3 interactive UX: E-14 /settings, E-13 /queue manager, E-16 /spoiler & /wm."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot import pyro
from bot.config import _bot, conf
from bot.utils import queue_utils, sheet_utils, watermark_utils
from bot.utils.bot_utils import encode_info as einfo
from bot.workers.handlers import e_callbacks
from bot.workers.handlers import settings as settings_mod
from bot.workers.uploaders import gallery


def test_e14_settings_panel_tabs_toggles_steppers_and_persistence(tmp_path, monkeypatch):
    """E-14: /settings switches tabs, flips toggles, cycles steppers, and persists to .settings.json."""
    sfile = str(tmp_path / ".settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", sfile)
    orig = settings_mod.snapshot_runtime_settings()
    try:
        _bot.quiet_mode = False
        _bot.auto_split_2gb = True
        _bot.stall_timeout_sec = 300
        _bot.disk_min_free_gb = 2.0
        conf.UPLOAD_TARGETS = ["telegram"]

        # Toggle quiet mode on Pipeline tab
        toast, html, btns = settings_mod.handle_settings_callback_action("cfg_tog_quiet_pipeline", settings_path=sfile)
        assert "ON" in toast and _bot.quiet_mode is True
        assert "Pipeline" in html and btns

        # Switch to Guards tab & step stall timeout (300 -> 600) and disk (2.0 -> 5.0)
        _, html_g, _ = settings_mod.handle_settings_callback_action("cfg_tab_guards", settings_path=sfile)
        assert "Safety Guards" in html_g

        settings_mod.handle_settings_callback_action("cfg_stp_stall_guards", settings_path=sfile)
        assert _bot.stall_timeout_sec == 600

        settings_mod.handle_settings_callback_action("cfg_stp_disk_guards", settings_path=sfile)
        assert _bot.disk_min_free_gb == 5.0

        # Step upload targets (telegram -> turbo -> telegram,turbo)
        settings_mod.handle_settings_callback_action("cfg_stp_targets_uploads", settings_path=sfile)
        assert conf.UPLOAD_TARGETS == ["turbo"]

        # Reload on simulated boot restores exact persisted settings
        _bot.quiet_mode = False
        _bot.stall_timeout_sec = 0
        settings_mod.init_settings_on_startup(path=sfile)
        assert _bot.quiet_mode is True
        assert _bot.stall_timeout_sec == 600
        assert _bot.disk_min_free_gb == 5.0
        assert conf.UPLOAD_TARGETS == ["turbo"]
    finally:
        settings_mod.apply_settings_dict(orig)


@pytest.mark.asyncio
async def test_e13_queue_inline_manager_move_preset_and_remove():
    """E-13: Interactive qm_* callbacks support open, select, set preset, move top, and remove safely."""
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_qid = einfo.queue_id
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.queue[(1, 0)] = ["Active_Ep00.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue[(1, 1)] = ["Ep01.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue[(1, 2)] = ["Ep02.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue[(1, 3)] = ["Ep03.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        einfo.queue_id = (1, 0)

        def _mk_q(cb_data: str):
            return SimpleNamespace(
                from_user=SimpleNamespace(id=owner_id),
                message=MagicMock(chat=SimpleNamespace(id=-1001), id=55),
                data=cb_data,
                answer=AsyncMock(),
            )

        with (
            patch("bot.utils.msg_utils.edit_message", AsyncMock()) as m_edit,
            patch("bot.utils.db_utils.save2db", AsyncMock()),
            patch("bot.workers.downloaders.dl_helpers.cancel_prefetch") as m_cp,
        ):
            # 1. Open manager
            await queue_utils.handle_queue_manage_callback(pyro, _mk_q("qm_open_1"))
            assert "Queue Manager" in m_edit.await_args.args[1]
            assert (-1001, 55) in _bot.queue_manage_msgs

            # 2. Assign preset svtav1 to #2
            await queue_utils.handle_queue_manage_callback(pyro, _mk_q("qm_setp_2_1_svtav1"))
            assert _bot.queue_meta[(1, 2)]["preset"] == "svtav1"

            # 3. Move #3 to top (#1)
            await queue_utils.handle_queue_manage_callback(pyro, _mk_q("qm_top_3_1"))
            assert list(_bot.queue.keys()) == [(1, 0), (1, 3), (1, 1), (1, 2)]
            assert m_cp.call_count == 1

            # 4. Remove #2 (Ep01)
            await queue_utils.handle_queue_manage_callback(pyro, _mk_q("qm_del_2_1"))
            assert (1, 1) not in _bot.queue
            assert list(_bot.queue.keys()) == [(1, 0), (1, 3), (1, 2)]

            # 5. Close removes message from manage set
            await queue_utils.handle_queue_manage_callback(pyro, _mk_q("qm_close"))
            assert (-1001, 55) not in _bot.queue_manage_msgs
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        einfo.queue_id = orig_qid
        _bot.queue_manage_msgs.clear()


@pytest.mark.asyncio
async def test_e16_spoiler_applies_to_photo_and_gallery_but_never_send_document(tmp_path):
    """E-16: Spoiler passes has_spoiler=True to send_photo & InputMediaPhoto, NEVER to send_document."""
    img = tmp_path / "sheet.jpg"
    Image.new("RGB", (640, 360), (50, 50, 50)).save(img)

    # 1. Contact sheet as photo -> has_spoiler=True passed
    with (
        patch.object(sheet_utils.pyro, "send_photo", AsyncMock(return_value=MagicMock())) as m_photo,
        patch.object(sheet_utils.pyro, "send_document", AsyncMock(return_value=MagicMock())) as m_doc,
    ):
        await sheet_utils.upload_contact_sheet(123, str(img), "cap", as_doc=False, has_spoiler=True)
        assert m_photo.await_args.kwargs.get("has_spoiler") is True

        # Contact sheet as document -> has_spoiler MUST NOT be passed!
        await sheet_utils.upload_contact_sheet(123, str(img), "cap", as_doc=True, has_spoiler=True)
        assert "has_spoiler" not in m_doc.await_args.kwargs

    # 2. Gallery album -> InputMediaPhoto receives has_spoiler=True
    second_img = tmp_path / "second.jpg"
    Image.new("RGB", (640, 360), (90, 90, 90)).save(second_img)
    captured_media = []
    async def _fake_mg(_fn, _cid, media=None, **_kw):
        captured_media.extend(media or [])
        return [MagicMock()]

    with (
        patch.object(gallery.tg_gate, "execute_media_group", AsyncMock(side_effect=_fake_mg)),
        patch.object(gallery, "cleanup_screenshots"),
    ):
        await gallery.upload_screenshot_gallery(
            123, [(10.0, str(img)), (20.0, str(second_img))], title="Ep01", has_spoiler=True
        )
    assert len(captured_media) == 2
    assert all(getattr(item, "has_spoiler", False) is True for item in captured_media)


def test_e16_watermark_text_and_image_filter_injection(tmp_path, monkeypatch):
    """E-16: Watermark injects drawtext (text mode) and scale2ref+overlay (image mode) cleanly."""
    base_cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-map", "0:v", "-map", "0:a?", "out.mkv", "-y"]

    # Text watermark
    txt_cfg = {"enabled": True, "mode": "text", "text": "@MyEnc", "position": "top-right", "opacity": 0.5}
    cmd_t, note_t = watermark_utils.apply_watermark_to_ffmpeg_cmd(base_cmd, txt_cfg)
    assert note_t and "@MyEnc" in note_t
    assert "-vf" in cmd_t
    vf_val = cmd_t[cmd_t.index("-vf") + 1]
    assert "drawtext=" in vf_val and "@MyEnc" in vf_val

    # Image watermark
    monkeypatch.chdir(tmp_path)
    logo = tmp_path / "fonts" / "logo.png"
    logo.parent.mkdir(exist_ok=True)
    Image.new("RGBA", (128, 64), (255, 255, 255, 200)).save(logo)
    img_cfg = {"enabled": True, "mode": "image", "image_path": str(logo), "position": "bottom-left", "opacity": 0.4, "scale_pct": 15}
    cmd_i, note_i = watermark_utils.apply_watermark_to_ffmpeg_cmd(base_cmd, img_cfg)
    assert note_i and "bottom-left" in note_i
    assert "-filter_complex" in cmd_i and str(logo) in cmd_i
    assert "[vout]" in cmd_i


def test_stage3_callbacks_registered_in_both_clients():
    """Both cfg_* and qm_* are wired in _resolve_callback_handler (Telethon) and callback registry."""
    assert e_callbacks._resolve_callback_handler("cfg_tab_media") is e_callbacks.settings_panel_callback
    assert e_callbacks._resolve_callback_handler("qm_open_1") is e_callbacks.queue_manage_callback
    reg = e_callbacks.get_callback_registry()
    assert "cfg_" in reg["power_handlers"]
    assert "qm_" in reg["queue_handlers"]
