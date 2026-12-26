"""Regression and security tests for Stage 3: REM-07 (parsing/robustness) and REM-08 (CWE-78/22/862)."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot
from bot.utils import ani_utils, bot_utils, os_utils
from bot.utils.bot_utils import code, decode
from bot.utils.os_utils import safe_join_under, safe_resolve_under, sanitize_filename
from bot.workers.auto import transcode
from bot.workers.downloaders.download import Downloader
from bot.workers.encoders.encode import (
    Encoder,
    _find_ffmpeg_token_index,
    prepare_ffmpeg_args,
    unregister_encoder,
)
from bot.workers.handlers import e_callbacks, rebut

# ---------------------------------------------------------------------------
# REM-07: Parsing, caption, duration & auto_rename fixes (P1-A4/A5/A6, P2-A3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rem07_get_file_tag_empty_audio_no_unbound_local():
    with patch("bot.utils.ani_utils.get_stream_info", AsyncMock(return_value=("", "eng"))):
        tag = await ani_utils.get_file_tag("dummy.mkv", caption=False)
    assert tag is None


def test_rem07_custom_rename_single_token_and_safe_format(monkeypatch):
    monkeypatch.setattr(_bot, "custom_rename", "{title} [{quality}] {unknown_field}")
    r1, r2 = ani_utils.custom_rename("Show Title", None, "01", "Dual", "HEVC")
    assert r1 == r2
    assert r1.endswith(".mkv")
    assert ".." not in r1


@pytest.mark.asyncio
async def test_rem07_simplecap_and_custcap_no_nameerror_or_format_crash():
    with patch("bot.utils.ani_utils.get_codec", AsyncMock(return_value="HEVC")), \
         patch("bot.utils.ani_utils.get_cus_tag", AsyncMock(return_value=None)), \
         patch("bot.utils.ani_utils.get_file_tag", AsyncMock(return_value="{Sub}")), \
         patch("bot.utils.ani_utils.file_exists", return_value=False):
        scap = await ani_utils.simplecap(
            "[Sub] Test Show - 01 [1080p].mkv",
            "out.mkv",
            anilist=False,
            encoder="@tester",
        )
        ccap = await ani_utils.custcap(
            "[Sub] Test Show - 01 [1080p].mkv",
            "out.mkv",
            anilist=False,
            cust_type="{Unclosed",
            encoder="@tester",
        )
    assert "tester" in scap
    assert "Test Show" in ccap


@pytest.mark.asyncio
async def test_rem07_anilist_nullable_fields_handled_safely():
    minimal_media = {
        "data": {
            "Media": {
                "id": 42,
                "idMal": None,
                "title": {"romaji": "Minimal Show", "english": None, "native": None},
                "format": "TV",
                "status": "FINISHED",
                "description": None,
                "season": None,
                "episodes": 12,
                "duration": 24,
                "countryOfOrigin": None,
                "source": None,
                "coverImage": None,
                "bannerImage": None,
                "genres": None,
                "averageScore": None,
                "nextAiringEpisode": None,
                "startDate": None,
                "isAdult": False,
                "trailer": None,
                "characters": None,
                "studios": None,
                "siteUrl": "https://anilist.co/anime/42",
            }
        }
    }
    with patch("bot.utils.ani_utils.get_ani_info", AsyncMock(return_value=minimal_media)), \
         patch("bot.utils.ani_utils.post_to_tgph", AsyncMock(return_value={"url": "https://telegra.ph/test"})):
        img, body = await ani_utils.anime_arch("42", SimpleNamespace(m=False))
        c_img, airing_body = await ani_utils.airing_anim("42")
    assert img is None
    assert "Minimal Show" in body
    assert c_img is None
    assert "Minimal Show" in airing_body


@pytest.mark.asyncio
async def test_rem07_na_duration_strings_fall_back_safely(tmp_path):
    media_file = tmp_path / "sample.mkv"
    media_file.write_bytes(b"\x00" * 2048)

    probe_payload = (
        '{"format": {"duration": "N/A"}, '
        '"streams": [{"codec_type": "video", "duration": "123.4"}]}'
    )
    with patch("bot.utils.os_utils.enshell", AsyncMock(return_value=(None, probe_payload, ""))):
        sdur = await os_utils.get_stream_duration(str(media_file))
        fdur = await os_utils.get_file_duration(str(media_file))
        valid_in, err_in = await os_utils.validate_input_file(str(media_file))
        valid_out, err_out = await os_utils.validate_output_file(str(media_file), input_duration=123.4)

    assert sdur == 123
    assert fdur == pytest.approx(123.4)
    assert valid_in is True and err_in is None
    assert valid_out is True and err_out is None

    # This is a distinct FFprobe result, not a changed duration for an unchanged
    # local file. Give it its own file identity so the shared profile cache
    # cannot return the first fixture when Python reuses a mock object's id.
    na_file = tmp_path / "unknown-duration.mkv"
    na_file.write_bytes(b"\x00" * 2048)
    na_only = '{"format": {"duration": "N/A"}, "streams": [{"codec_type": "video", "duration": "N/A"}]}'
    with patch("bot.utils.os_utils.enshell", AsyncMock(return_value=(None, na_only, ""))):
        assert await os_utils.get_stream_duration(str(na_file)) == 0
        assert await os_utils.get_file_duration(str(na_file)) == 0


@pytest.mark.asyncio
async def test_rem07_auto_rename_handles_empty_malformed_none_and_len3():
    rules = "\n   \nmalformed_no_pipe\nMy Little Puppy|MLP|0\nShow B|SB|1\nShow C|SC|00\nShow D|SD|Custom\n"
    assert await bot_utils.auto_rename("Parsed", None, rules) == "Parsed"
    assert await bot_utils.auto_rename("Parsed", "My Little Puppy", rules) == "MLP"
    assert await bot_utils.auto_rename("Parsed", "My Little Puppy", rules, general=True) == (False, "Parsed")
    assert await bot_utils.auto_rename("Parsed", "Show B", rules, general=True) == (True, "SB")
    assert await bot_utils.auto_rename("Parsed", "Show C", rules, general=True) == (False, "Show C")
    assert await bot_utils.auto_rename("Parsed", "Show D", rules, general=True) == (True, "Custom")


# ---------------------------------------------------------------------------
# REM-08: CWE-78 Command Injection Hardening
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rem08_transcode_builds_exec_argv_blocking_shell_injection():
    template = 'ffmpeg -i """{}""" -c:v libx265 -metadata title="This Episode" -metadata artist="Fileinfo" """{}""" -y'
    evil_src = 'downloads/$(touch pwned); id `.mkv'
    evil_dst = 'encode/`whoami`; echo pwned.mkv'
    evil_meta = 'Title "with quotes" $(curl evil) && rm -rf /'

    argv = transcode._build_ffmpeg_exec(
        template, evil_src, evil_dst, ep_info="Episode 1 of $(id)", metadata=evil_meta
    )
    assert isinstance(argv, list)
    assert argv[0] == "ffmpeg"
    assert evil_src in argv
    assert evil_dst in argv
    assert "title=Episode 1 of $(id)" in argv
    assert f"artist={evil_meta}" in argv

    mock_proc = MagicMock()
    mock_proc.pid = 4321
    mock_proc.stdout = AsyncMock()
    mock_proc.stdout.read.return_value = b""
    mock_proc.stderr = AsyncMock()
    mock_proc.stderr.read.return_value = b""

    enc = Encoder("cwe78_test")
    try:
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)) as mock_exec, \
             patch("asyncio.create_subprocess_shell", AsyncMock()) as mock_shell:
            await enc.start(argv)
    finally:
        unregister_encoder("cwe78_test")

    mock_shell.assert_not_called()
    mock_exec.assert_called_once()
    called_args = list(mock_exec.call_args[0])
    ff_idx = _find_ffmpeg_token_index(called_args)
    assert ff_idx >= 0
    assert called_args[ff_idx : ff_idx + 5] == ["ffmpeg", "-progress", "pipe:1", "-nostats", "-i"]
    assert evil_src in called_args
    assert evil_dst in called_args

    # Custom shell pipe falls back safely while neutralizing untrusted metadata metachars
    pipe_tmpl = 'ffmpeg -i {} -metadata title="Fileinfo" -f yuv4mpegpipe - | x265 -o {} -'
    pipe_cmd = transcode._build_ffmpeg_exec(pipe_tmpl, evil_src, evil_dst, metadata='$(id)`pwn`')
    assert isinstance(pipe_cmd, str)
    assert r"\$(id)" in pipe_cmd


@pytest.mark.asyncio
async def test_rem08_prepare_ffmpeg_args_idempotent_and_thumbnail_uses_exec(tmp_path):
    base = ["ffmpeg", "-i", "in$(id).mkv", "out.mkv", "-y"]
    once = prepare_ffmpeg_args(base)
    twice = prepare_ffmpeg_args(once)
    assert once == ["ffmpeg", "-progress", "pipe:1", "-nostats", "-i", "in$(id).mkv", "out.mkv", "-y"]
    assert twice == once

    async def fake_enshell(cmd):
        from pathlib import Path
        Path(cmd[-2]).write_bytes(b"fixture jpeg")
        return (None, "", "")

    output = str(tmp_path / "thumb.jpg")
    with patch("bot.utils.os_utils.get_video_metadata", AsyncMock(return_value=(10, 1280, 720))), \
         patch("bot.utils.os_utils.enshell", AsyncMock(side_effect=fake_enshell)) as mock_enshell, \
         patch("bot.utils.os_utils.file_exists", return_value=True), \
         patch("bot.utils.os_utils.is_image_blank_or_black", return_value=False):
        res = await os_utils.get_video_thumbnail("downloads/$(touch pwned).mkv", output=output)
    assert res == output
    mock_enshell.assert_called_once()
    assert isinstance(mock_enshell.call_args[0][0], list)


@pytest.mark.asyncio
async def test_rem08_en_mux_executes_ffmpeg_via_argv_list(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mux").mkdir()
    dl_file = tmp_path / "mux" / "show - Ep $(id).mkv"
    dl_file.write_bytes(b"\x00" * 100)

    ev = MagicMock()
    ev.chat_id = -1001
    ev.id = 20
    ev.sender_id = 123456789
    ev.is_reply = True
    rep_msg = MagicMock()
    rep_msg.id = 19
    rep_msg.video = True
    rep_msg.document = None
    rep_msg.text = None
    dl_status_msg = MagicMock(chat=MagicMock(id=-1001), chat_id=-1001, id=22, delete=AsyncMock())
    rep_msg.reply = AsyncMock(return_value=dl_status_msg)
    ev.get_reply_message = AsyncMock(return_value=rep_msg)
    ev.reply = AsyncMock(return_value=MagicMock(chat=MagicMock(id=-1001), chat_id=-1001, id=21, delete=AsyncMock()))

    client = MagicMock()
    client.get_messages = AsyncMock(return_value=rep_msg)

    started_cmds = []

    class _FakeEncoder:
        def __init__(self, *a, **kw):
            self.process = SimpleNamespace(returncode=0)

        async def start(self, cmd):
            started_cmds.append(cmd)
            return self.process

        async def callback(self, *a, **kw):
            return None

        async def await_completion(self):
            return b"", b""

    dl_inst = MagicMock()
    dl_inst.is_cancelled = False
    dl_inst.download_error = None
    dl_inst.path = "mux/show - Ep $(id).mkv"
    dl_inst.start = AsyncMock(return_value=dl_inst.path)
    dl_inst.clean_download = AsyncMock()

    up_inst = MagicMock()
    up_inst.is_cancelled = False
    up_inst.upload_error = None
    up_inst.start = AsyncMock(return_value=MagicMock(copy=AsyncMock()))

    with patch("bot.workers.handlers.rebut.get_filename", return_value="show - Ep $(id).mkv"), \
         patch("bot.workers.handlers.rebut.downloader", return_value=dl_inst), \
         patch("bot.workers.handlers.rebut.encoder", side_effect=lambda *a, **kw: _FakeEncoder()), \
         patch("bot.workers.handlers.rebut.uploader", return_value=up_inst), \
         patch("bot.workers.handlers.rebut.parse", AsyncMock(return_value=("out $(id).mkv", "Meta $(id) Title"))), \
         patch("bot.workers.handlers.rebut.dynamicthumb", AsyncMock(return_value=("Show", "01", "2", "GRP"))), \
         patch("bot.workers.handlers.rebut.custcap", AsyncMock(return_value="cap")), \
         patch("bot.workers.handlers.rebut.report_encode_status", AsyncMock()), \
         patch("bot.workers.handlers.rebut.edit_message", AsyncMock()), \
         patch("bot.workers.handlers.rebut.try_delete", AsyncMock()), \
         patch("bot.workers.handlers.rebut.asyncio.sleep", AsyncMock()):
        await rebut.en_mux(ev, '-map 0 -metadata title="Fileinfo" -metadata comment="This Episode"', client)

    assert len(started_cmds) == 2
    assert isinstance(started_cmds[0], list)
    assert started_cmds[0][:3] == ["ffmpeg", "-i", "mux/show - Ep $(id).mkv"]
    assert isinstance(started_cmds[1], list)
    assert "title=Meta $(id) Title" in started_cmds[1]
    assert "comment=Episode 01 of Show Season 2" in started_cmds[1]


# ---------------------------------------------------------------------------
# REM-08: CWE-22 Path Traversal Hardening
# ---------------------------------------------------------------------------


def test_rem08_path_containment_blocks_traversal_and_symlinks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")

    assert safe_join_under("downloads", "ep 01.mkv") == "downloads/ep 01.mkv"
    assert safe_join_under("downloads/", "downloads/sub/ep 02.mkv") == "downloads/sub/ep 02.mkv"
    assert sanitize_filename("../../etc/passwd") == "passwd"

    for bad in (
        "../../etc/passwd",
        "..\\..\\Windows\\win.ini",
        "downloads/../../secret.txt",
        "/etc/passwd",
        "C:\\Windows\\System32\\cmd.exe",
        "bad\x00name.mkv",
        "",
    ):
        with pytest.raises(ValueError):
            safe_resolve_under("downloads", bad)
        with pytest.raises(ValueError):
            safe_join_under("downloads", bad)

    # Symlink escape check (skip if OS lacks symlink privilege)
    link_path = dl_dir / "escape_dir"
    try:
        os.symlink(str(tmp_path), str(link_path), target_is_directory=True)
    except OSError:
        pytest.skip("OS user lacks symlink creation privilege")
    with pytest.raises(ValueError):
        safe_join_under("downloads", "escape_dir/secret.txt")


@pytest.mark.asyncio
async def test_rem08_parse_and_downloader_reject_path_traversal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()

    out_a, out_b = await ani_utils.parse("../../etc/passwd", anilist=False, direct="../../etc/passwd")
    assert "/" not in out_a and "\\" not in out_a and ".." not in out_a
    assert out_a == out_b

    out_w, _ = await ani_utils.parse("..\\..\\evil.mkv", anilist=False, direct="C:\\temp\\..\\..\\evil.mkv")
    assert "\\" not in out_w and ".." not in out_w and ":" not in out_w

    d = Downloader(sender=123456789, _id="chat:1", folder="downloads/")
    with patch("bot.workers.downloaders.download.pyro.download_media", AsyncMock()) as mock_dl_media, \
         patch.object(d, "log_download", AsyncMock()):
        res_posix = await d.start("../../etc/passwd", None, message=MagicMock())
        res_win = await d.start("..\\..\\evil.mkv", None, message=MagicMock())
    assert res_posix is None
    assert res_win is None
    assert "Unsafe download path" in (d.download_error or "")
    mock_dl_media.assert_not_called()

    # rebut.en_upload & rebut.en_download reject traversal
    ev_up = MagicMock(sender_id=123456789, chat_id=-1001, id=31, reply_to=None)
    ev_up.reply = AsyncMock()
    up_client = MagicMock(get_messages=AsyncMock(return_value=MagicMock()))
    await rebut.en_upload(ev_up, '../../secret.txt', up_client)
    ev_up.reply.assert_awaited()
    assert "invalid path rejected" in ev_up.reply.call_args[0][0].lower()

    ev_dl = MagicMock(sender_id=123456789, chat_id=-1001, id=32, is_reply=True)
    rep_dl = MagicMock(id=30, text=None, caption=None)
    rep_dl.file = SimpleNamespace(name="../../etc/passwd")
    rep_dl.reply = AsyncMock(return_value=MagicMock(chat_id=-1001, id=33))
    ev_dl.get_reply_message = AsyncMock(return_value=rep_dl)
    dl_client = MagicMock(get_messages=AsyncMock(return_value=rep_dl))
    with patch("bot.workers.handlers.rebut.edit_message", AsyncMock()) as mock_edit_dl, \
         patch("bot.workers.handlers.rebut.downloader") as mock_dl_cls:
        await rebut.en_download(ev_dl, None, dl_client)
    mock_dl_cls.assert_not_called()
    assert "invalid path rejected" in mock_edit_dl.call_args[0][1].lower()


# ---------------------------------------------------------------------------
# REM-08: CWE-862 Callback Authorization Matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rem08_callback_authorization_matrix():
    _bot.temp_users.clear()
    _id = "-1001:42"
    job_submitter = 555666777
    outsider = 999888777
    owner = 123456789

    code(MagicMock(), "downloads/a.mkv", "encode/a.mkv", job_submitter, 100.0, index=_id)
    dl_obj = SimpleNamespace(sender=job_submitter, path="downloads/a.mkv", file_name="a.mkv", time=100.0, uri=None)
    code(dl_obj, index="-1001:43")

    try:
        # 1. Outsider and anonymous None user are denied everywhere
        for uid in (outsider, None):
            q_s0 = MagicMock(sender_id=uid, chat_id=-1001, message_id=42, data=b"stats0")
            q_s0.pattern_match.group.return_value = b"0"
            q_s0.answer = AsyncMock()
            await e_callbacks.stats(None, q_s0)
            assert "not allowed" in q_s0.answer.call_args[0][0].lower()

            q_pres = MagicMock(sender_id=uid, chat_id=-1001, message_id=42, data=b"pres")
            q_pres.answer = AsyncMock()
            await e_callbacks.pres(None, q_pres)
            assert "not allowed" in q_pres.answer.call_args[0][0].lower()

            q_dl = MagicMock(sender_id=uid, chat_id=-1001, message_id=43, data=b"more 0")
            q_dl.answer = AsyncMock()
            await e_callbacks.dl_stat(None, q_dl)
            assert "not allowed" in q_dl.answer.call_args[0][0].lower()

        # 2. Job submitter (not in OWNER) can inspect own progress (stats0 / pres)
        #    but is DENIED server telemetry (stats1 / stats2)
        q_sub_s0 = MagicMock(sender_id=job_submitter, chat_id=-1001, message_id=42, data=b"stats0")
        q_sub_s0.pattern_match.group.return_value = b"0"
        q_sub_s0.answer = AsyncMock()
        await e_callbacks.stats(None, q_sub_s0)
        assert "not allowed" not in q_sub_s0.answer.call_args[0][0].lower()

        for tag in (b"1", b"2"):
            q_sub_srv = MagicMock(sender_id=job_submitter, chat_id=-1001, message_id=42, data=b"stats" + tag)
            q_sub_srv.pattern_match.group.return_value = tag
            q_sub_srv.answer = AsyncMock()
            await e_callbacks.stats(None, q_sub_srv)
            assert "not allowed" in q_sub_srv.answer.call_args[0][0].lower()

        # 3. Configured owner is allowed on stats2 server telemetry
        q_own_s2 = MagicMock(sender_id=owner, chat_id=-1001, message_id=42, data=b"stats2")
        q_own_s2.pattern_match.group.return_value = b"2"
        q_own_s2.answer = AsyncMock()
        await e_callbacks.stats(None, q_own_s2)
        assert "CPU:" in q_own_s2.answer.call_args[0][0]
    finally:
        decode(_id, pop=True)
        decode("-1001:43", pop=True)
