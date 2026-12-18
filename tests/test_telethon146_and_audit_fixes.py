"""Regression tests for Telethon 1.46+ dual compatibility and Phase 2 audit fixes."""

from __future__ import annotations

import inspect
import os
import shlex
import shutil
import subprocess
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.config import _bot, conf
from bot.utils import (
    journal_utils,
    msg_utils,
    preset_utils,
    sheet_utils,
    ui_utils,
    video_filters,
)
from bot.utils.bot_utils import encode_info as einfo_mod
from bot.utils.pyro_compat import Button
from bot.utils.pyro_compat import types as tl_types
from bot.utils.tg_gate import TelegramGate
from bot.workers.auto import transcode as transcode_mod
from bot.workers.encoders.encode import _buttons_signature
from bot.workers.uploaders import coordinator as coord_mod

# ---------------------------------------------------------------------------
# Simulated Telethon 1.46.0 (Layer 227+) schema & dual compatibility
# ---------------------------------------------------------------------------


class _FakeInlineButtonTypeCallback:
    def __init__(self, data: bytes, requires_password=None):
        self.data = data
        self.requires_password = requires_password


class _FakeInlineButtonTypeCopy:
    def __init__(self, copy_text: str):
        self.copy_text = copy_text


class _FakeInlineButtonTypeUrl:
    def __init__(self, url: str):
        self.url = url


class _FakeInlineButtonTypeSwitchInline:
    def __init__(self, query: str, same_peer: bool = False):
        self.query = query
        self.same_peer = same_peer


class _FakeKeyboardInlineButton:
    def __init__(self, text: str, type=None, style=None):
        self.text = text
        self.type = type
        self.style = style


def _fake_style(bg_primary=False, bg_success=False, bg_danger=False, icon=None):
    return SimpleNamespace(
        bg_primary=bg_primary,
        bg_success=bg_success,
        bg_danger=bg_danger,
        icon=icon,
    )


def test_button_extractors_and_copy_builder_support_telethon_146_and_legacy(monkeypatch):
    # 1. Simulate Telethon 1.46.0+ schema where KeyboardButtonCopy does not exist
    monkeypatch.delattr(tl_types, "KeyboardButtonCopy", raising=False)
    monkeypatch.setattr(tl_types, "KeyboardInlineButton", _FakeKeyboardInlineButton, raising=False)
    monkeypatch.setattr(tl_types, "InlineButtonTypeCopy", _FakeInlineButtonTypeCopy, raising=False)
    monkeypatch.setattr(
        Button,
        "_get_style",
        staticmethod(
            lambda style=None, icon=None: _fake_style(
                bg_primary=(style == "primary"),
                bg_success=(style == "success"),
                bg_danger=(style == "danger"),
                icon=icon,
            )
            if (style or icon is not None)
            else None
        ),
        raising=False,
    )

    copy_btn_146 = ui_utils.ui_button("Copy Cmd", copy_text="ffmpeg -i {} {}", style="success", icon=555)
    assert isinstance(copy_btn_146, _FakeKeyboardInlineButton)
    assert isinstance(copy_btn_146.type, _FakeInlineButtonTypeCopy)
    assert ui_utils.get_button_text(copy_btn_146) == "Copy Cmd"
    assert ui_utils.get_button_copy_text(copy_btn_146) == "ffmpeg -i {} {}"
    assert ui_utils.get_button_data(copy_btn_146) is None
    assert copy_btn_146.style.bg_success is True
    assert copy_btn_146.style.icon == 555

    # Callback, URL, and SwitchInline 1.46+ shapes
    cb_146 = _FakeKeyboardInlineButton(
        "Pause",
        type=_FakeInlineButtonTypeCallback(b"epause_1"),
        style=_fake_style(bg_primary=True),
    )
    url_146 = _FakeKeyboardInlineButton("Docs", type=_FakeInlineButtonTypeUrl("https://example.com"))
    sw_146 = _FakeKeyboardInlineButton("Search", type=_FakeInlineButtonTypeSwitchInline("anime", same_peer=True))

    assert ui_utils.get_button_data(cb_146) == b"epause_1"
    assert ui_utils.get_button_data_str(cb_146) == "epause_1"
    assert ui_utils.get_button_url(url_146) == "https://example.com"

    # convert_buttons_to_pyrogram handles 1.46+ callback, url, switch_inline on all Pyrogram forks
    pyro_kb = msg_utils.convert_buttons_to_pyrogram([[cb_146, url_146], [sw_146]])
    assert isinstance(pyro_kb, InlineKeyboardMarkup)
    p_cb, p_url = pyro_kb.inline_keyboard[0]
    p_sw = pyro_kb.inline_keyboard[1][0]
    assert p_cb.callback_data == "epause_1"
    assert p_url.url == "https://example.com"
    assert p_sw.switch_inline_query_current_chat == "anime"

    # copy_text conversion & round-trip: real wzgram when installed, or simulated copy_text support on Pyrogram 2.0.106
    supports_copy = "copy_text" in inspect.signature(InlineKeyboardButton).parameters
    if supports_copy:
        pyro_copy_kb = msg_utils.convert_buttons_to_pyrogram([[cb_146, copy_btn_146]])
        assert isinstance(pyro_copy_kb, InlineKeyboardMarkup)
        p_copy = pyro_copy_kb.inline_keyboard[0][1]
        assert p_copy.copy_text.text == "ffmpeg -i {} {}"
        assert ui_utils.get_button_copy_text(p_copy) == "ffmpeg -i {} {}"
        tele_round = msg_utils.convert_buttons_to_telethon(pyro_copy_kb)
    else:
        class _FakeCopyText:
            def __init__(self, text: str):
                self.text = text

        class _FakePyroBtn:
            def __init__(self, text: str, **kw):
                self.text = text
                self.callback_data = kw.get("callback_data")
                self.url = kw.get("url")
                self.copy_text = kw.get("copy_text")
                self.switch_inline_query = kw.get("switch_inline_query")
                self.switch_inline_query_current_chat = kw.get("switch_inline_query_current_chat")
                self.style = kw.get("style")
                self.icon_custom_emoji_id = kw.get("icon_custom_emoji_id")

        class _FakePyroMarkup:
            def __init__(self, inline_keyboard):
                self.inline_keyboard = inline_keyboard

        import pyrogram.types as pyro_types

        with (
            patch.object(pyro_types, "InlineKeyboardButton", _FakePyroBtn),
            patch.object(pyro_types, "InlineKeyboardMarkup", _FakePyroMarkup),
            patch.object(pyro_types, "CopyTextButton", _FakeCopyText, create=True),
        ):
            pyro_copy_kb = msg_utils.convert_buttons_to_pyrogram([[cb_146, copy_btn_146]])
            assert pyro_copy_kb is not None
            p_copy = pyro_copy_kb.inline_keyboard[0][1]
            assert p_copy.copy_text.text == "ffmpeg -i {} {}"
            assert ui_utils.get_button_copy_text(p_copy) == "ffmpeg -i {} {}"
            tele_round = msg_utils.convert_buttons_to_telethon(pyro_copy_kb)

    assert tele_round is not None
    assert isinstance(tele_round[0][1], _FakeKeyboardInlineButton)
    assert isinstance(tele_round[0][1].type, _FakeInlineButtonTypeCopy)
    assert ui_utils.get_button_copy_text(tele_round[0][1]) == "ffmpeg -i {} {}"

    # _buttons_signature distinguishes copy buttons by copy_text payload
    copy_a = ui_utils.ui_button("Copy", copy_text="cmd_a")
    copy_b = ui_utils.ui_button("Copy", copy_text="cmd_b")
    assert _buttons_signature([[copy_a]]) != _buttons_signature([[copy_b]])

    # 2. Simulate legacy Telethon (<1.46) fallback when KeyboardInlineButton is absent
    class _LegacyCopy:
        def __init__(self, text, copy_text, style=None):
            self.text = text
            self.copy_text = copy_text
            self.style = style

    monkeypatch.delattr(tl_types, "KeyboardInlineButton", raising=False)
    monkeypatch.delattr(tl_types, "InlineButtonTypeCopy", raising=False)
    monkeypatch.setattr(tl_types, "KeyboardButtonCopy", _LegacyCopy, raising=False)
    copy_legacy = ui_utils.ui_button("Copy Legacy", copy_text="abc123")
    assert isinstance(copy_legacy, _LegacyCopy)
    assert ui_utils.get_button_copy_text(copy_legacy) == "abc123"


# ---------------------------------------------------------------------------
# Phase 2 P0: tg_gate.execute & execute_media_group chat_id forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tg_gate_execute_and_media_group_chat_id_forwarding():
    gate = TelegramGate(max_concurrent=4, min_interval=0.0, jitter=0.0)
    seen: list[tuple] = []

    async def copy_pos_or_kw(chat_id, caption=None):
        seen.append(("pos_or_kw", chat_id, caption))
        return "copied"

    async def copy_kw_only(*, chat_id):
        seen.append(("kw_only", chat_id))
        return "copied_kw"

    async def zero_arg():
        seen.append(("zero",))
        return "ok0"

    async def telethon_style(entity, message):
        seen.append(("tele", entity, message))
        return "ok_tele"

    async def send_album(chat_id, media):
        seen.append(("album", chat_id, len(media)))
        return ["m1", "m2"]

    assert await gate.execute(copy_pos_or_kw, chat_id=-1001, caption="hi") == "copied"
    assert await gate.execute(copy_pos_or_kw, -1001, "pos", chat_id=-1001) == "copied"
    assert await gate.execute(copy_kw_only, chat_id=-1002) == "copied_kw"
    assert await gate.execute(zero_arg, chat_id=-1003) == "ok0"
    assert await gate.execute(telethon_style, -1004, "txt", chat_id=-1004) == "ok_tele"
    assert await gate.execute_media_group(send_album, chat_id=-1005, media=["a", "b"]) == ["m1", "m2"]

    assert seen == [
        ("pos_or_kw", -1001, "hi"),
        ("pos_or_kw", -1001, "pos"),
        ("kw_only", -1002),
        ("zero",),
        ("tele", -1004, "txt"),
        ("album", -1005, 2),
    ]


# ---------------------------------------------------------------------------
# Phase 2 P1/P2: VFR guard + hevc720_fast filtergraph, G2 checkpoint, G3 rpartition, sheet_utils
# ---------------------------------------------------------------------------


def test_g1_vfr_guard_with_hevc720_presets_and_live_ffmpeg():
    for preset_name in ("hevc720_fast", "hevc720_10bit"):
        base_cmd = preset_utils.BUILTIN_PRESETS[preset_name]["command"].format("in.mkv", "out.mkv")
        guarded, note = video_filters.apply_vfr_oom_guard(
            base_cmd,
            {"r_frame_rate": "12857.142", "avg_frame_rate": "0/0"},
        )
        assert note is not None and "vfr" in note.lower()
        assert "-fps_mode vfr" in guarded
        tokens = shlex.split(guarded)
        vf_val = tokens[tokens.index("-vf") + 1]
        assert vf_val.startswith("fps=fps=60,scale='if(gte(iw,ih)")

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        for res in ("1280x720", "1279x719"):
            vf = "fps=fps=60,scale='if(gte(iw,ih),-2,min(720,trunc(iw/2)*2))':'if(gte(iw,ih),min(720,trunc(ih/2)*2),-2)':flags=lanczos"
            proc = subprocess.run(
                [ffmpeg_bin, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={res}:d=0.2", "-vf", vf, "-frames:v", "4", "-f", "null", "-"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert proc.returncode == 0, proc.stderr


def test_g3_container_guard_replaces_only_trailing_output_and_preserves_spaces():
    shell_cmd = (
        'ffmpeg -i "src (1).mov" -metadata title="Clip (1).mov" '
        '-c:v libx265 -c:a libopus "Clip (1).mov" && echo done'
    )
    safe_shell, new_out, note = video_filters.ensure_compatible_output_container(shell_cmd, "Clip (1).mov")
    assert note == ".mov→.mkv"
    assert new_out == "Clip (1).mkv"
    assert '-metadata title="Clip (1).mov"' in safe_shell
    assert safe_shell.endswith('"Clip (1).mkv" && echo done')

    argv = ["ffmpeg", "-i", "in (1).mov", "-c:a", "libopus", "out (1).mov", "-y"]
    safe_argv, new_out_argv, note_argv = video_filters.ensure_compatible_output_container(argv, "out (1).mov")
    assert note_argv == ".mov→.mkv"
    assert new_out_argv == "out (1).mkv"
    assert safe_argv[-2] == "out (1).mkv"


@pytest.mark.asyncio
async def test_g2_upload_original_updates_journal_checkpoint(tmp_path, monkeypatch):
    jpath = str(tmp_path / ".job_journal.json")
    monkeypatch.setattr(journal_utils, "JOURNAL_FILE", jpath)
    monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)

    dl_dir = tmp_path / "downloads"
    enc_dir = tmp_path / "encode"
    dl_dir.mkdir()
    enc_dir.mkdir()
    src_file = dl_dir / "source.mp4"
    src_file.write_bytes(b"S" * 1000)
    out_file = enc_dir / "bloated.mkv"

    orig_policy = _bot.larger_output_policy
    orig_queue = dict(_bot.queue)
    try:
        _bot.bloat_guard = False
        _bot.larger_output_policy = "upload_original"
        _bot.paused.clear()
        _bot.queue.clear()
        _bot.queue[(9, 99)] = [
            "source.mp4",
            (123456789, MagicMock(id=99, media=True, empty=False)),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]

        dl_obj = MagicMock(
            path=str(src_file),
            is_cancelled=False,
            download_error=None,
            dl_info=False,
            start=AsyncMock(return_value=str(src_file)),
            un_register=MagicMock(),
            clean_download=AsyncMock(),
        )

        class _BigEnc:
            def __init__(self, *_a, **_kw):
                self.process = SimpleNamespace(returncode=0)
                self.is_cancelled = False
                self._killed_by_watchdog = False
                self._stall_action = None
                self._progress_state = None
                self._oom_fallback_used = False

            async def start(self, *_a, **_kw):
                out_file.write_bytes(b"E" * 1600)

            async def await_completion(self):
                return b"", b""

        seen_ckpt_during_upload: list[dict] = []

        async def _fake_upload(**_kw):
            data = journal_utils._read_journal(jpath)
            seen_ckpt_during_upload.append(data.get("9:99") or {})
            return coord_mod.UploadStageResult(
                telegram=coord_mod.UploadResult(
                    destination="telegram",
                    success=True,
                    state="DONE",
                    message=SimpleNamespace(id=990, reply=AsyncMock()),
                )
            )

        ff_tmpl = tmp_path / "ff.txt"
        ff_tmpl.write_text('ffmpeg -i "{}" -c:v libx265 "{}" -y\n', encoding="utf-8")

        with ExitStack() as stack:
            for p in (
                patch("bot.utils.bot_utils.ffmpeg_file", str(ff_tmpl)),
                patch.object(transcode_mod, "ffmpeg_file", str(ff_tmpl)),
                patch.object(transcode_mod, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode_mod.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode_mod.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode_mod.tg_gate, "safe_edit_message", AsyncMock()),
                patch.object(transcode_mod.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode_mod, "edit_message", AsyncMock()),
                patch.object(transcode_mod, "reply_message", AsyncMock()),
                patch.object(transcode_mod, "downloader", return_value=dl_obj),
                patch.object(transcode_mod, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode_mod, "parse", AsyncMock(return_value=("bloated.mkv", "source"))),
                patch.object(transcode_mod, "safe_join_under", side_effect=lambda base, _fn: str(src_file) if base == "downloads" else str(out_file)),
                patch.object(transcode_mod, "dynamicthumb", AsyncMock(return_value=("source", None, None, None))),
                patch.object(transcode_mod, "another", AsyncMock(return_value=('ffmpeg -i "{}" -c:v libx265 "{}" -y', None, None))),
                patch.object(transcode_mod, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode_mod, "get_file_duration", AsyncMock(return_value=60.0)),
                patch.object(transcode_mod, "validate_output_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode_mod, "probe_media_details", AsyncMock(return_value={"width": 1280, "height": 720, "duration": 60.0})),
                patch.object(transcode_mod, "encoder", _BigEnc),
                patch.object(transcode_mod, "file_exists", side_effect=lambda p: bool(p) and p != transcode_mod.mux_file and os.path.exists(p)),
                patch.object(transcode_mod, "custcap", AsyncMock(return_value="Base Caption")),
                patch.object(transcode_mod, "upload_to_all", _fake_upload),
                patch.object(transcode_mod, "forward_", AsyncMock()),
                patch.object(transcode_mod, "info", AsyncMock(return_value=None)),
                patch.object(transcode_mod, "save2db", AsyncMock()),
                patch.object(transcode_mod.asyncio, "sleep", AsyncMock()),
            ):
                stack.enter_context(p)
            transcode_mod.ejob.reset(force=True)
            await transcode_mod.thing()

        assert seen_ckpt_during_upload
        assert seen_ckpt_during_upload[0].get("out_path") == str(src_file)
        assert not out_file.exists()
    finally:
        transcode_mod.ejob.reset(force=True)
        einfo_mod.reset()
        _bot.larger_output_policy = orig_policy
        _bot.queue.clear()
        _bot.queue.update(orig_queue)


@pytest.mark.asyncio
async def test_sheet_utils_pyrogram_fallback_without_reply_parameters(tmp_path):
    img = tmp_path / "sheet.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)

    pyro_client = SimpleNamespace(
        send_photo=AsyncMock(return_value=SimpleNamespace(id=101)),
        send_document=AsyncMock(return_value=SimpleNamespace(id=102)),
    )
    reply_msg = SimpleNamespace(id=55, message_thread_id=None)

    with patch.object(sheet_utils, "pyro", pyro_client):
        res = await sheet_utils.upload_contact_sheet(
            -100123,
            str(img),
            "<b>Sheet</b>",
            reply_to_msg=reply_msg,
            as_doc=False,
        )

    assert res.id == 101
    call_kw = pyro_client.send_photo.await_args.kwargs
    assert call_kw.get("reply_to_message_id") == 55 or "reply_parameters" in call_kw
