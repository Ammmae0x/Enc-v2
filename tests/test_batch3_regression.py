"""Regression tests for Batch 3 reliability fixes (P1-01..P1-11, P2-02, P2-04)."""

import asyncio
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram import errors as pyro_errors

from bot.utils import ani_utils, os_utils
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.downloaders.download import Downloader
from bot.workers.encoders.encode import Encoder, _classify_stderr
from bot.workers.uploaders import dump as dump_mod
from bot.workers.uploaders.upload import Uploader


# ---------------------------------------------------------------------------
# P1-01 & P1-02: Download cleanup on error & Aria2 silent progress object
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_01_download_start_cleans_partial_files_on_bad_request(tmp_path):
    dl = Downloader(sender=123, _id="-1001:5", folder=str(tmp_path) + "/")
    dl.path = str(tmp_path / "video.mkv")
    partial_temp = tmp_path / "video.mkv.temp"
    partial_temp.write_bytes(b"partial")

    fake_msg = MagicMock()
    fake_msg.media = "video"

    with (
        patch.object(dl, "log_download", AsyncMock()),
        patch.object(dl, "get_dl_info", AsyncMock()),
        patch.object(dl, "un_register"),
        patch("bot.workers.downloaders.download.validate_pyrogram_media", return_value=(True, "video", "")),
        patch("bot.workers.downloaders.download.pyro.download_media", AsyncMock(side_effect=pyro_errors.BadRequest("FILE_REFERENCE_EXPIRED"))),
        patch("bot.workers.downloaders.download.logger", AsyncMock()),
    ):
        res = await dl.start("video.mkv", None, message=fake_msg, e=None)

    assert res is None
    assert "BadRequest" in dl.download_error
    assert not partial_temp.exists()


@pytest.mark.asyncio
async def test_p1_02_aria2_silent_mode_passes_download_object():
    dl = Downloader(sender=123, _id="-1001:6", uri="https://example.com/file.mkv")
    dl.aria2 = MagicMock()
    fake_dl_obj = MagicMock()
    fake_dl_obj.gid = "gid123"
    fake_dl_obj.is_complete = True
    dl.aria2.add = MagicMock(return_value=[fake_dl_obj])
    dl.aria2.get_download = MagicMock(return_value=fake_dl_obj)

    seen_args = []

    async def fake_prog(arg_dl, ttt, e, silent=False):
        seen_args.append((arg_dl, silent))
        return arg_dl

    with (
        patch.object(dl, "log_download", AsyncMock()),
        patch.object(dl, "wait", AsyncMock()),
        patch.object(dl, "un_register"),
        patch.object(dl, "progress_for_aria2", side_effect=fake_prog),
        patch("bot.workers.downloaders.download.asyncio.sleep", AsyncMock()),
    ):
        res = await dl.start2("file.mkv", None, message=None, e=None)

    assert res is fake_dl_obj
    assert seen_args == [(fake_dl_obj, True)]


# ---------------------------------------------------------------------------
# P1-04: rm_leech_file continue & get_files_from_torrent torrent_hashes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_04_rm_leech_file_skips_none_and_qbit_info_params():
    dl_obj = MagicMock()
    dl_obj.followed_by_ids = []
    aria = MagicMock()
    aria.get_download = MagicMock(return_value=dl_obj)

    with patch.object(dl_helpers, "get_aria2", return_value=aria):
        dl_helpers.rm_leech_file(None, "gid_second")

    aria.get_download.assert_called_once_with("gid_second")
    dl_obj.remove.assert_called_once_with(force=True, files=True)

    qb = MagicMock()
    qb.torrents_info = MagicMock(return_value=[])
    files = await dl_helpers.get_files_from_torrent("hash999", tag="t1", qb=qb)
    assert files == []
    qb.torrents_info.assert_called_once_with(torrent_hashes="hash999", tag="t1")


# ---------------------------------------------------------------------------
# P1-06: Uploader unique temp thumbnail & fast-abort on >60s FloodWait
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_06_uploader_unique_thumb_and_large_floodwait_abort():
    up = Uploader(sender=123, _id="-1001:8")
    msg = MagicMock()
    msg.reply_video = AsyncMock(side_effect=pyro_errors.FloodWait(value=120))
    reply = MagicMock()

    prep_outputs = []

    async def fake_prep(filepath, duration=0, output="thumb2.jpg", **kwargs):
        prep_outputs.append(output)
        return output

    with (
        patch("bot.workers.uploaders.upload.get_video_metadata", AsyncMock(return_value=(10, 1280, 720))),
        patch("bot.workers.uploaders.upload.prepare_thumbnail", side_effect=fake_prep),
        patch("bot.workers.uploaders.upload.edit_message", AsyncMock()),
        patch("bot.workers.uploaders.upload.decode"),
        patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", AsyncMock()),
        patch("bot.workers.uploaders.upload.asyncio.sleep", AsyncMock()) as m_sleep,
        patch("bot.workers.uploaders.upload.s_remove") as m_sremove,
    ):
        res = await up.upload_video("cap", "vid.mkv", "fm", 123, msg, reply, None)

    assert res is None
    assert "exceeded threshold" in (up.upload_error or "")
    m_sleep.assert_not_awaited()
    assert len(prep_outputs) == 1
    assert prep_outputs[0] != "thumb2.jpg"
    assert prep_outputs[0].startswith("thumb_")
    m_sremove.assert_called_with(prep_outputs[0])


# ---------------------------------------------------------------------------
# P1-07 & P1-08: dumpdl null-safe cleanup, forward_, qparse_t
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_07_p1_08_dumpdl_forward_and_qparse_t(tmp_path):
    src = tmp_path / "ep.mkv"
    src.write_bytes(b"data")
    (tmp_path / "dump").mkdir()

    orig_cwd = os_utils.os.getcwd()
    try:
        os_utils.os.chdir(tmp_path)
        with (
            patch.object(dump_mod.conf, "DUMP_CHANNEL", -100777),
            patch.object(dump_mod, "parse_dl", AsyncMock(return_value="info")),
            patch.object(dump_mod.tg_gate, "execute", AsyncMock(return_value=None)),
            patch.object(dump_mod.asyncio, "sleep", AsyncMock()),
        ):
            # Must not raise AttributeError on None.reply_sticker in finally
            await dump_mod.dumpdl(str(src), "ep.mkv", None, 123, MagicMock())
    finally:
        os_utils.os.chdir(orig_cwd)

    # forward_ handles ds=None and empty queue safely
    with (
        patch.object(transcode.conf, "FCHANNEL", -100888),
        patch.object(transcode.conf, "FBANNER", False),
        patch.object(transcode.conf, "FSTICKER", "stk"),
        patch.object(transcode, "f_post", AsyncMock(return_value=(None, None))),
        patch.object(transcode, "get_queue", return_value={}),
        patch.object(transcode.ejob, "jobs", return_value=1),
    ):
        await transcode.forward_("ep.mkv", "out.mkv", None, None, None, None, None, None)

    # qparse_t handles anitopy result without anime_title
    with (
        patch.object(ani_utils, "qparse", AsyncMock(return_value="1234.mkv")),
        patch.object(ani_utils.anitopy, "parse", return_value={"file_name": "1234"}),
    ):
        title = await ani_utils.qparse_t("1234.mkv")
    assert title == "1234.mkv"


# ---------------------------------------------------------------------------
# P1-09 & P1-10: enshell rolling buffer / cancellation, Encoder cancel, qclean
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_09_enshell_rolling_buffer_and_cancellation():
    mock_proc = MagicMock()
    mock_proc.returncode = None
    mock_proc.kill = MagicMock()
    mock_proc.wait = AsyncMock(return_value=0)
    mock_proc.stdout = MagicMock()
    mock_proc.stdout.read = AsyncMock(return_value=b"")

    chunks = [b"A" * 100, b"B" * 100, b"C" * 50, b""]
    mock_proc.stderr = MagicMock()
    mock_proc.stderr.read = AsyncMock(side_effect=chunks)

    with patch("bot.utils.os_utils.asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)):
        proc, out, err = await os_utils.enshell(["echo", "hi"], max_stderr=120)

    # Rolling tail retains full max_stderr bytes ending with C*50 (not discarding Bs entirely down to Cs)
    assert len(err) == 120
    assert err.endswith("C" * 50)
    assert "B" * 70 in err

    # Cancellation kills child process and re-raises CancelledError
    mock_proc2 = MagicMock()
    mock_proc2.returncode = None
    mock_proc2.kill = MagicMock()
    block_ev = asyncio.Event()

    async def slow_read(_):
        await block_ev.wait()
        return b""

    mock_proc2.wait = AsyncMock(return_value=-9)
    mock_proc2.stdout = MagicMock()
    mock_proc2.stdout.read = slow_read
    mock_proc2.stderr = MagicMock()
    mock_proc2.stderr.read = slow_read

    with patch("bot.utils.os_utils.asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc2)):
        task = asyncio.create_task(os_utils.enshell(["sleep", "10"]))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    mock_proc2.kill.assert_called_once()


@pytest.mark.asyncio
async def test_p1_09_p1_10_encoder_cancel_and_qclean_kills_before_rmtree():
    enc = Encoder("c:1", MagicMock(), MagicMock(), MagicMock())
    enc.process = MagicMock()
    enc.process.returncode = None

    async def slow_wait():
        await asyncio.sleep(10)
        return 0

    enc.process.wait = slow_wait
    enc._stderr_task = asyncio.create_task(asyncio.sleep(0))
    enc._stdout_task = asyncio.create_task(asyncio.sleep(0))
    await asyncio.sleep(0)

    with patch.object(enc, "_force_kill", AsyncMock()) as m_kill:
        task = asyncio.create_task(enc.await_completion())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        m_kill.assert_awaited()

    call_order = []
    with (
        patch.object(os_utils, "file_exists", return_value=True),
        patch("builtins.open", MagicMock(return_value=MagicMock(__enter__=lambda s: MagicMock(read=lambda: "ffmpeg -i"), __exit__=lambda *a: False))),
        patch.object(os_utils, "kill_process", side_effect=lambda b: call_order.append(("kill", b))),
        patch.object(os_utils.shutil, "rmtree", side_effect=lambda d, **k: call_order.append(("rmtree", d))),
        patch.object(os_utils.os, "makedirs"),
    ):
        await os_utils.qclean()

    assert call_order[0][0] == "kill"
    assert any(op == "rmtree" for op, _ in call_order[1:])


# ---------------------------------------------------------------------------
# P1-11: get_stream_info & pos_in_stm error/null safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_11_get_stream_info_and_pos_in_stm_safety():
    with (
        patch.object(os_utils.Path, "is_file", side_effect=[True, False]),
        patch.object(os_utils, "enshell", AsyncMock(return_value=(MagicMock(), json.dumps({"format": {}}), ""))),
        patch.object(os_utils, "log") as m_log,
    ):
        res = await os_utils.get_stream_info("broken.mkv")
    assert res == (None, None)
    m_log.assert_called()

    with (
        patch.object(os_utils.Path, "is_file", return_value=True),
        patch.object(os_utils, "get_stream_info", AsyncMock(return_value=(None, None))),
    ):
        pos = await os_utils.pos_in_stm("broken.mkv")
        pos_a = await os_utils.pos_in_stm("broken.mkv", get="audio")
    assert pos == (None, None)
    assert pos_a is None


# ---------------------------------------------------------------------------
# P2-02 & P2-04: stderr classification case/banner & quoting safety
# ---------------------------------------------------------------------------


def test_p2_02_p2_04_stderr_classification_and_safe_cmd_substitution():
    # Banner mentioning libx265 with unrelated failure must not misclassify as ENCODER_ERROR
    err_type, _ = _classify_stderr("Stream #0:0 -> #0:0 (hevc -> libx265)\nConversion failed!")
    assert err_type == "FFMPEG_ERROR"

    assert _classify_stderr("Error: Invalid filtergraph or Invalid filter chain")[0] == "FILTER_ERROR"
    assert _classify_stderr("Encoder not found: xyz")[0] == "ENCODER_ERROR"
    assert _classify_stderr("Could not find tag for codec")[0] == "MUX_ERROR"

    # _build_ffmpeg_cmd handles {braces} and spaces safely without ValueError/KeyError
    tmpl = 'ffmpeg -vf "drawtext=text=\'{info}\'" -i {} {}'
    built = transcode._build_ffmpeg_cmd(tmpl, 'downloads/My [Test] {Ep 01} "HD".mkv', "encode/out {1}.mkv")
    assert "{info}" in built
    assert "My [Test] {Ep 01}" in built

    # Verify os_utils.get_stream_info & resize_thumbnail_file call enshell with list argv
    src_gs = inspect.getsource(os_utils.get_stream_info)
    src_rt = inspect.getsource(os_utils.resize_thumbnail_file)
    assert "enshell([" in src_gs
    assert "enshell([" in src_rt
