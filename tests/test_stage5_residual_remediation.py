"""Regression tests for Enc-v2 Final Residual Remediation (RES-01 through RES-11)."""

import asyncio
import os
import shlex
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot import dl_pause
from bot.config import _bot
from bot.utils import bot_utils, callback_protocol, msg_utils, screenshot_utils
from bot.workers.auto import transcode
from bot.workers.handlers import e_callbacks, manage, queue as queue_handler, rebut, stuff
from bot.workers.uploaders.gallery import upload_screenshot_gallery


@pytest.fixture(autouse=True)
def _clean_residual_test_state():
    orig_custom_rename = _bot.custom_rename
    _bot.paused.clear()
    bot_utils._PAUSE_LEASES.clear()
    _bot.temp_users.clear()
    yield
    _bot.custom_rename = orig_custom_rename
    _bot.paused.clear()
    bot_utils._PAUSE_LEASES.clear()
    _bot.temp_users.clear()


# ---------------------------------------------------------------------------
# STAGE A — RES-01: Safe Scoped Screenshot Directory Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_res01_owned_album_cleanup_preserves_siblings_and_parent(tmp_path):
    """Dedicated generated album folder is deleted on upload completion while siblings & sentinels survive."""
    sibling_dir = tmp_path / "other_downloads"
    sibling_dir.mkdir()
    sibling_file = sibling_dir / "episode_01.mkv"
    sibling_file.write_bytes(b"video_payload")

    sentinel = tmp_path / "parent_sentinel.txt"
    sentinel.write_text("do not delete", encoding="utf-8")

    album_dir = tmp_path / "ss_owned_album"
    fake_video = tmp_path / "sample.mkv"
    fake_video.write_bytes(b"dummy")

    async def fake_extract(vpath, ts, out_jpg):
        Image.new("RGB", (64, 64), (120, 140, 160)).save(out_jpg, "JPEG")
        return True

    with patch("bot.utils.screenshot_utils.get_video_metadata", AsyncMock(return_value=(20.0, 64, 64))), \
         patch("bot.utils.screenshot_utils._extract_frame", side_effect=fake_extract):
        items = await screenshot_utils.generate_screenshots(
            video_path=str(fake_video),
            title="Test",
            count=3,
            work_dir=str(album_dir),
        )

    assert len(items) == 3
    assert album_dir.exists()

    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", AsyncMock(return_value=[MagicMock()])):
        res = await upload_screenshot_gallery(
            chat_id=12345,
            screenshot_items=items,
            title="Test",
        )

    assert res is not None
    assert not album_dir.exists()
    assert sibling_dir.exists() and sibling_file.exists()
    assert sentinel.exists()
    assert tmp_path.exists()


@pytest.mark.asyncio
async def test_res01_flat_files_and_unowned_dirs_never_rmtree_parent(tmp_path):
    """Flat files and arbitrary unowned directories must never trigger shutil.rmtree on their parent."""
    sibling_dir = tmp_path / "unrelated_dir"
    sibling_dir.mkdir()
    keep_file = sibling_dir / "important.txt"
    keep_file.write_text("keep", encoding="utf-8")
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("alive", encoding="utf-8")

    flat1 = tmp_path / "flat_1.jpg"
    flat2 = tmp_path / "flat_2.jpg"
    flat1.write_bytes(b"img1")
    flat2.write_bytes(b"img2")

    # 1. upload_screenshot_gallery with flat files in tmp_path
    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", AsyncMock(return_value=[MagicMock()])):
        await upload_screenshot_gallery(
            chat_id=12345,
            screenshot_items=[(1.0, str(flat1)), (2.0, str(flat2))],
            title="Flat Test",
        )

    assert not flat1.exists() and not flat2.exists()
    assert tmp_path.exists()
    assert sentinel.exists()
    assert sibling_dir.exists() and keep_file.exists()

    # 2. Direct cleanup_screenshots with explicit unowned folder / protected dirs must refuse rmtree
    flat3 = sibling_dir / "flat_3.jpg"
    flat3.write_bytes(b"img3")
    screenshot_utils.cleanup_screenshots([(1.0, str(flat3))], folder=str(sibling_dir))
    screenshot_utils.cleanup_screenshots([], folder=tempfile.gettempdir())
    screenshot_utils.cleanup_screenshots([], folder=os.getcwd())

    assert not flat3.exists()
    assert sibling_dir.exists() and keep_file.exists()
    assert os.path.exists(tempfile.gettempdir())
    assert os.path.exists(os.getcwd())


@pytest.mark.asyncio
async def test_res01_cleanup_edge_cases_missing_first_mixed_dirs_failure_and_cancel(tmp_path):
    """Verify safe cleanup when empty, first item missing, mixed dirs, error, or CancelledError."""
    # Empty list
    res_empty = await upload_screenshot_gallery(chat_id=12345, screenshot_items=[])
    assert res_empty is None

    # Create owned album dir + unrelated second dir
    owned_dir = tmp_path / "ss_case"
    other_dir = tmp_path / "other_case"
    other_dir.mkdir()
    other_keep = other_dir / "keep.mkv"
    other_keep.write_bytes(b"keep")
    other_shot = other_dir / "shot_x.jpg"
    other_shot.write_bytes(b"imgx")

    fake_video = tmp_path / "v.mkv"
    fake_video.write_bytes(b"v")

    async def fake_extract(vpath, ts, out_jpg):
        with open(out_jpg, "wb") as fp:
            fp.write(b"JPEG_BYTES")
        return True

    with patch("bot.utils.screenshot_utils.get_video_metadata", AsyncMock(return_value=(10.0, 64, 64))), \
         patch("bot.utils.screenshot_utils._extract_frame", side_effect=fake_extract):
        owned_items = await screenshot_utils.generate_screenshots(
            video_path=str(fake_video),
            count=2,
            work_dir=str(owned_dir),
        )

    # Delete first screenshot intentionally before upload
    os.remove(owned_items[0][1])
    mixed_items = [owned_items[0], owned_items[1], (9.0, str(other_shot))]

    # Cancel during upload -> must propagate CancelledError and clean safely without removing other_dir
    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", AsyncMock(side_effect=asyncio.CancelledError())):
        with pytest.raises(asyncio.CancelledError):
            await upload_screenshot_gallery(chat_id=12345, screenshot_items=mixed_items, title="Cancel")

    assert not os.path.exists(owned_items[1][1])
    assert not owned_dir.exists()
    assert not other_shot.exists()
    assert other_dir.exists() and other_keep.exists()

    # Exception inside upload -> returns None and cleans owned folder
    owned_dir2 = tmp_path / "ss_exc"
    with patch("bot.utils.screenshot_utils.get_video_metadata", AsyncMock(return_value=(10.0, 64, 64))), \
         patch("bot.utils.screenshot_utils._extract_frame", side_effect=fake_extract):
        owned_items2 = await screenshot_utils.generate_screenshots(
            video_path=str(fake_video),
            count=2,
            work_dir=str(owned_dir2),
        )
    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", AsyncMock(side_effect=RuntimeError("boom"))):
        out = await upload_screenshot_gallery(chat_id=12345, screenshot_items=owned_items2, title="Err")
    assert out is None
    assert not owned_dir2.exists()


def test_res01_symlink_album_never_rmtree_target(tmp_path):
    """Symlink directories must never be recursively deleted by cleanup_screenshots."""
    target_dir = tmp_path / "real_target"
    target_dir.mkdir()
    precious = target_dir / "precious.mkv"
    precious.write_bytes(b"do_not_wipe")
    shot_in_target = target_dir / "frame.jpg"
    shot_in_target.write_bytes(b"img")

    sym_dir = tmp_path / "sym_album"
    try:
        os.symlink(str(target_dir), str(sym_dir), target_is_directory=True)
    except OSError:
        pytest.skip("OS user lacks symlink creation privilege")

    sym_shot = sym_dir / "frame.jpg"
    screenshot_utils.cleanup_screenshots([(1.0, str(sym_shot))], folder=str(sym_dir))

    assert target_dir.exists()
    assert precious.exists()
    assert sym_dir.exists() or os.path.islink(sym_dir)


# ---------------------------------------------------------------------------
# STAGE A — RES-02: /setrename (custom_rename) Authorization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_res02_custom_rename_enforces_owner_authorization():
    """Only configured owner can update _bot.custom_rename; outsiders & None sender rejected without persistence."""
    _bot.custom_rename = "ORIGINAL_{title}"
    save_mock = AsyncMock()

    with patch("bot.workers.handlers.manage.save2db2", save_mock), \
         patch("bot.workers.handlers.manage.try_delete", AsyncMock()):
        # 1. Unauthorized outsider rejected
        ev_outsider = MagicMock(sender_id=999888777, reply=AsyncMock(), delete=AsyncMock())
        await manage.custom_rename(ev_outsider, "HACKED_{title}", None)
        assert _bot.custom_rename == "ORIGINAL_{title}"
        assert save_mock.await_count == 0

        # 2. Missing / None / invalid sender_id rejected
        for bad_sender in (None, "", True, False):
            ev_bad = SimpleNamespace(sender_id=bad_sender, from_user=None, delete=AsyncMock(), reply=AsyncMock())
            await manage.custom_rename(ev_bad, "BAD_{title}", None)
            assert _bot.custom_rename == "ORIGINAL_{title}"
            assert save_mock.await_count == 0

        # Also validate helper defenses directly
        assert msg_utils.user_is_owner(None) is False
        assert msg_utils.user_is_owner(True) is False
        assert msg_utils.user_is_allowed(None) is False
        assert msg_utils.user_is_dev(None) is False

        # 3. Authorized owner succeeds and persists
        ev_owner = MagicMock(sender_id=123456789, reply=AsyncMock())
        await manage.custom_rename(ev_owner, "{title} [{episode}]", None)
        assert _bot.custom_rename == "{title} [{episode}]"
        assert save_mock.await_count == 1
        assert save_mock.await_args.args == ("{title} [{episode}]", "cus_rename")


# ---------------------------------------------------------------------------
# STAGE A — RES-03: release_pause_lease() Cancellation & Reference Counting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_res03_release_pause_lease_propagates_cancel_and_preserves_refcounts():
    """release_pause_lease must release cleanly on cancel, propagate CancelledError, and preserve overlapping leases."""
    # 1. Normal delayed release
    tok_delay = bot_utils.acquire_pause_lease(dl_pause)
    assert dl_pause in _bot.paused
    assert await bot_utils.release_pause_lease(tok_delay, delay=0.01) is True
    assert dl_pause not in _bot.paused

    # 2. Immediate release
    tok_imm = bot_utils.acquire_pause_lease(dl_pause)
    assert await bot_utils.release_pause_lease(tok_imm, delay=0) is True
    assert dl_pause not in _bot.paused

    # 3. Repeated release & invalid token
    assert await bot_utils.release_pause_lease(tok_imm, delay=0) is False
    assert bot_utils.release_pause_lease_now("nonexistent-token") is False
    assert await bot_utils.release_pause_lease(None, delay=0) is False

    # 4. Cancellation during delayed release propagates CancelledError & releases lease
    tok_cancel = bot_utils.acquire_pause_lease(dl_pause)
    task = asyncio.create_task(bot_utils.release_pause_lease(tok_cancel, delay=5.0))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert dl_pause not in _bot.paused
    assert tok_cancel not in bot_utils._PAUSE_LEASES

    # 5 & 6. Overlapping holders: cancelling one preserves active holder's lease; plus manual pause 0 independence
    bot_utils.pause(status=0)
    tok_a = bot_utils.acquire_pause_lease(dl_pause)
    tok_b = bot_utils.acquire_pause_lease(dl_pause)
    assert _bot.paused == [0, dl_pause]

    task_a = asyncio.create_task(bot_utils.release_pause_lease(tok_a, delay=5.0))
    await asyncio.sleep(0.02)
    task_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_a

    # tok_b keeps dl_pause alive
    assert dl_pause in _bot.paused
    assert 0 in _bot.paused

    # Releasing tok_b drops dl_pause ONLY, preserving manual user pause 0
    assert await bot_utils.release_pause_lease(tok_b, delay=0) is True
    assert dl_pause not in _bot.paused
    assert _bot.paused == [0]


# ---------------------------------------------------------------------------
# STAGE B — RES-04 & RES-07: Security Closure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_res04_expired_callbacks_require_auth_before_clean_old_message():
    """Expired/missing callback lookups must check authorization before calling clean_old_message."""
    def make_query(data, uid=999777666, chat_id=-100999, msg_id=88):
        q = MagicMock()
        q.from_user = SimpleNamespace(id=uid)
        q.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=msg_id)
        q.data = data
        q.id = f"cb_{uid}_{msg_id}"
        q.answer = AsyncMock()
        return q

    with patch("bot.workers.handlers.e_callbacks.decode", return_value=None), \
         patch("bot.workers.handlers.e_callbacks.turn", return_value=[]), \
         patch("bot.workers.handlers.e_callbacks.clean_old_message", AsyncMock()) as mock_clean:
        for handler, data in [
            (e_callbacks.skip, "skip"),
            (e_callbacks.download_button_callback, "cancel_download"),
            (e_callbacks.v_info, "dl_info"),
            (e_callbacks.back, "back"),
            (e_callbacks.upload_button_callback, "cancel_upload"),
            (e_callbacks.cancel_turn_callback, "cancel_turn 100:5"),
        ]:
            q = make_query(data, uid=999777666)
            await handler(None, q)
            assert q.answer.await_count == 1
            ans_text = q.answer.await_args.kwargs.get("text", q.answer.await_args.args[0]).lower()
            assert "not allowed" in ans_text
            assert mock_clean.await_count == 0

        # Non-owner None submitter must never match user_id=None
        q_none = make_query("skip", uid=None)
        with patch("bot.workers.handlers.e_callbacks.decode", return_value=(None, "dl", "out", None, 1.0)):
            await e_callbacks.skip(None, q_none)
            assert "not allowed" in q_none.answer.await_args.args[0].lower()

        # Temporary allowed user may clean expired encode/download/upload messages,
        # but NOT expired turn messages (owner-only)
        _bot.temp_users.append("777666555")
        q_temp = make_query("skip", uid=777666555)
        await e_callbacks.skip(None, q_temp)
        assert mock_clean.await_count == 1

        q_turn_temp = make_query("cancel_turn 100:5", uid=777666555)
        await e_callbacks.cancel_turn_callback(None, q_turn_temp)
        assert "not allowed" in q_turn_temp.answer.await_args.args[0].lower()
        assert mock_clean.await_count == 1


@pytest.mark.asyncio
async def test_res04_navigation_callbacks_en_list_and_listqueue_auth():
    """icommands hides admin surface from strangers; group panels respect owner; en_list & listqueue enforce auth first."""
    callback_protocol._nav_panel_owners.clear()
    owner_user = 424242
    stranger_user = 999111222

    # 1. Tracked /start panel in a group owned by owner_user
    callback_protocol.register_nav_panel_owner(-100555, 10, owner_user)

    def nav_query(data, uid, chat_id=-100555, msg_id=10):
        q = MagicMock()
        q.from_user = SimpleNamespace(id=uid)
        q.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=msg_id)
        q.data = data
        q.id = f"nav_{data}_{uid}"
        q.answer = AsyncMock()
        return q

    with patch("bot.workers.handlers.stuff.edit_message", AsyncMock()) as mock_edit:
        # Stranger cannot hijack owner_user's group panel via ihelp or beck
        for cb_fn, data in [(e_callbacks.ihelp_callback, "ihelp"), (e_callbacks.beck_callback, "beck")]:
            q_stranger = nav_query(data, stranger_user)
            await cb_fn(None, q_stranger)
            assert "not allowed" in q_stranger.answer.await_args.args[0].lower()
            assert mock_edit.await_count == 0

            # Even on untracked group panel (chat_id < 0), unauthorized user is blocked
            q_untracked = nav_query(data, stranger_user, chat_id=-100555, msg_id=999)
            await cb_fn(None, q_untracked)
            assert "not allowed" in q_untracked.answer.await_args.args[0].lower()
            assert mock_edit.await_count == 0

        # Panel initiator CAN use ihelp on their own tracked group panel, without Commands button
        q_self = nav_query("ihelp", owner_user)
        await e_callbacks.ihelp_callback(None, q_self)
        assert mock_edit.await_count == 1
        sent_btns = mock_edit.await_args.kwargs.get("buttons", [])
        assert all("icommands" not in str(b) for row in sent_btns for b in row)

        # Unauthorized user blocked from icommands_callback AND direct stuff.icommands
        q_icmd = nav_query("icommands", stranger_user)
        await e_callbacks.icommands_callback(None, q_icmd)
        assert "not allowed" in q_icmd.answer.await_args.args[0].lower()
        assert mock_edit.await_count == 1
        await stuff.icommands(q_icmd)
        assert mock_edit.await_count == 1

    # 2. en_list rejects unauthorized users before torrent inspection
    ev_list = MagicMock(sender_id=stranger_user, reply=AsyncMock(), delete=AsyncMock())
    with patch("bot.workers.handlers.rebut.get_torrent", AsyncMock()) as mock_tor, \
         patch("bot.workers.handlers.rebut.try_delete", AsyncMock()) as mock_del:
        await rebut.en_list(ev_list, "magnet:?xt=urn:btih:1234", None)
        assert mock_tor.await_count == 0
        assert ev_list.reply.await_count == 0
        assert mock_del.await_count == 1

    # 3. listqueue enforces auth BEFORE checking args ("Unknown args" or -e/-p docstrings)
    for bad_args in ["bogus_flag", "-e", "-p"]:
        ev_q = MagicMock(sender_id=stranger_user, is_channel=False, is_group=False, reply=AsyncMock())
        with patch("bot.workers.handlers.queue.try_delete", AsyncMock()) as mock_qdel:
            await queue_handler.listqueue(ev_q, bad_args, None, deletable=True)
            assert ev_q.reply.await_count == 0
            assert mock_qdel.await_count == 1


def test_res07_quote_state_parser_and_shell_fallback_escaping():
    """Quote-state parser detects mixed double/single quote attacks and shell fallback escapes single quotes & nested paths."""
    # Apostrophe inside double quotes must NOT open single-quote suppression
    assert transcode._has_unquoted_shell_syntax('ffmpeg -i {} -metadata title="It\'s ok" `id` {}') is True
    assert transcode._has_unquoted_shell_syntax('ffmpeg -i {} -metadata title="It\'s $(id)" {}') is True
    assert transcode._has_unquoted_shell_syntax('ffmpeg -i {} -metadata title="$(id)" {}') is True
    assert transcode._has_unquoted_shell_syntax('ffmpeg -i {} -metadata title=\'safe $(literal) `ok`\' {}') is False
    assert transcode._has_unquoted_shell_syntax('ffmpeg -vf "scale=\'min(1280,iw):-2\'" -i {} {}') is False

    # Pipeline fallback with single-quoted path prefix & metadata plus collision bait
    pipe_tmpl = (
        "ffmpeg -i 'downloads/{}' -metadata title='This Episode' "
        "-metadata artist='Fileinfo' -f yuv4mpegpipe - | x265 -o {} -"
    )
    evil_src = "in'; touch pwned; echo 'x.mkv"
    evil_dst = "encode/out$(id).mkv"
    evil_ep = "Ep 1'; touch pwn2; echo 'Fileinfo"
    evil_meta = "Meta'; rm -rf /; echo '$(id)"

    built = transcode._build_ffmpeg_exec(
        pipe_tmpl, evil_src, evil_dst, ep_info=evil_ep, metadata=evil_meta
    )
    assert isinstance(built, str)
    # Single-quote breakout prevented and parsed tokens preserve exact untrusted values
    tokens = shlex.split(built, posix=True)
    assert "downloads/" + evil_src in tokens
    assert ("title=" + evil_ep) in tokens
    assert ("artist=" + evil_meta) in tokens
    # No second-pass Fileinfo substitution occurred inside ep_info!
    assert evil_meta not in evil_ep
    # -y injected in ffmpeg segment, NOT appended after x265 -o out -
    assert tokens[-2:] != ["-", "-y"]
    assert "-y" in tokens[:tokens.index("|")]

    # Double-quoted pipeline keeps \$ backslash escaping for CWE-78 neutralization
    dq_pipe = 'ffmpeg -i {} -metadata title="Fileinfo" -f yuv4mpegpipe - | x265 -o {} -'
    dq_cmd = transcode._build_ffmpeg_exec(dq_pipe, "in.mkv", "out.mkv", metadata='$(id)`pwn`')
    assert isinstance(dq_cmd, str)
    assert r"\$(id)" in dq_cmd


# ---------------------------------------------------------------------------
# STAGE C — RES-05 & RES-06: FFmpeg Wrapper Detection & Multi-Pass Lifecycle
# ---------------------------------------------------------------------------


def test_res05_wrapper_ffmpeg_detection_and_overwrite_flag():
    """Wrapped FFmpeg commands (>3 prefix tokens and wrapper -n flags) receive -y properly; non-ffmpeg untouched."""
    cases_expect_y = [
        "env FOO=1 BAR=2 BAZ=3 /usr/bin/ffmpeg -i {} {}",
        "nice -n 10 ionice -c 2 -n 7 ffmpeg -i {} {}",
        "chrt -b 0 taskset -c 0-3 nice -n 10 ffmpeg -i {} {}",
        "nohup env -i -u LD_PRELOAD VAR=x ffmpeg -i {} {}",
    ]
    for tmpl in cases_expect_y:
        argv = transcode._build_ffmpeg_exec(tmpl, "in.mkv", "out.mkv")
        assert isinstance(argv, list), f"Expected list argv for {tmpl}"
        assert argv[-1] == "-y", f"Expected trailing -y for wrapped command: {argv}"

    # Existing -n AFTER ffmpeg must suppress -y; existing -y must not duplicate
    argv_keep_n = transcode._build_ffmpeg_exec(
        "nice -n 10 env FOO=1 /usr/local/bin/ffmpeg -i {} {} -n", "in.mkv", "out.mkv"
    )
    assert argv_keep_n.count("-y") == 0
    assert argv_keep_n[-1] == "-n"

    argv_dedup_y = transcode._build_ffmpeg_exec(
        "ionice -c 2 -n 7 ffmpeg -i {} {} -y", "in.mkv", "out.mkv"
    )
    assert argv_dedup_y.count("-y") == 1

    # Wrapped pipeline command injects -y inside ffmpeg segment despite wrapper -n flags
    wrapped_pipe = "nice -n 10 ionice -c 2 -n 7 ffmpeg -i {} -f yuv4mpegpipe - | x265 -o {} -"
    cmd_pipe = transcode._build_ffmpeg_exec(wrapped_pipe, "in.mkv", "out.mkv")
    assert isinstance(cmd_pipe, str)
    toks = shlex.split(cmd_pipe, posix=True)
    pipe_pos = toks.index("|")
    assert "-y" in toks[toks.index("ffmpeg") + 1 : pipe_pos]

    # Non-ffmpeg commands must NOT get spurious -y
    assert transcode._find_ffmpeg_binary_index(["echo", "-n", "ffmpeg", "-i", "in.mkv"]) is None
    assert transcode._ensure_nonblocking_ffmpeg_args(["echo", "ffmpeg", "-i", "in.mkv"]) == [
        "echo",
        "ffmpeg",
        "-i",
        "in.mkv",
    ]


@pytest.mark.asyncio
async def test_res06_multipass_retry_cancel_exhaust_and_isolation(tmp_path, monkeypatch):
    """Multi-pass Pass-1 transient retry, early cancel, retry exhaustion, and 1-pass prefetch isolation."""
    import contextlib
    from bot import ffmpeg_file, ffmpeg_file2
    from bot.workers.downloaders import dl_helpers
    from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()

    def _write_passes(p1_codec="libx265", p2_codec="libsvtav1"):
        (tmp_path / ffmpeg_file).write_text(f"ffmpeg -i {{}} -c:v {p1_codec} {{}} -y\n", encoding="utf-8")
        (tmp_path / ffmpeg_file2).write_text(f"ffmpeg -i {{}} -c:v {p2_codec} {{}} -y\n", encoding="utf-8")

    def _run_patches(dl_factory, enc_factory, upload_side_effect, q_key):
        src_msg = MagicMock(empty=False, media="video")
        return [
            patch("bot.workers.auto.transcode.get_next_processable_job", side_effect=lambda q: (q_key, q[q_key]) if q_key in q else (None, None)),
            patch("bot.workers.auto.transcode.get_var", return_value=False),
            patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
            patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=55))),
            patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
            patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
            patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
            patch("bot.workers.auto.transcode.downloader", side_effect=dl_factory),
            patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("ep_out.mkv", "ep_meta"))),
            patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
            patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
            patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
            patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
            patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
            patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap")),
            patch("bot.workers.auto.transcode.encoder", side_effect=enc_factory),
            patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(side_effect=upload_side_effect)),
            patch("bot.workers.auto.transcode.get_cached", AsyncMock(return_value=True)),
            patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
            patch("bot.workers.auto.transcode.save2db", AsyncMock()),
            patch("bot.workers.auto.transcode.s_remove"),
            patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
            patch("bot.workers.auto.transcode.forward_", AsyncMock()),
            patch("bot.workers.auto.transcode.size_of", return_value=1000),
            patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[])),
            patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", AsyncMock(return_value=[])),
        ]

    try:
        # 1. Pass-1 transient retry preserves download + snapshots -> Pass-1 succeeds -> Pass-2 reuses cached dl
        _write_passes("libx265", "libsvtav1")
        transcode.ejob.reset(force=True)
        transcode._job_attempts.clear()
        _bot.queue.clear()
        dl_helpers.cancel_prefetch(force=True)

        q1 = (-1001, 201)
        _bot.queue[q1] = ["ep1.mkv", (123456789, MagicMock(empty=False, media="video")), (None, None, ("tg", "None"), None, (False, None))]
        dl_file = tmp_path / "downloads" / "ep1.mkv"
        clean_calls = []
        dl_starts = []
        encoded_cmds = []

        def _make_dl(*a, **kw):
            obj = MagicMock(is_cancelled=False, download_error=None, path=str(dl_file))
            async def _start(*sa, **skw):
                dl_starts.append(1)
                dl_file.write_bytes(b"video-data")
                return str(dl_file)
            async def _clean():
                clean_calls.append(1)
            obj.start = _start
            obj.clean_download = _clean
            return obj

        def _make_enc(*a, **kw):
            enc = MagicMock(process=SimpleNamespace(returncode=0))
            async def _start(c):
                encoded_cmds.append(c)
            enc.start = _start
            enc.callback = AsyncMock()
            enc.await_completion = AsyncMock(return_value=(b"", b""))
            return enc

        fail_retryable = UploadStageResult(
            telegram=UploadResult(destination="telegram", success=False, error="Transient", retryable=True),
            turbo=None,
        )
        ok_upload = UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, message=None),
            turbo=None,
        )

        # Attempt 1 on Pass 1: transient upload failure -> retries without cleaning cached dl
        with contextlib.ExitStack() as stack:
            for p in _run_patches(_make_dl, _make_enc, [fail_retryable], q1):
                stack.enter_context(p)
            await transcode.thing()

        assert len(dl_starts) == 1
        assert clean_calls == []
        assert dl_file.exists()
        assert transcode.ejob.busy is True
        assert transcode.ejob.pending() == ffmpeg_file
        assert _bot.cached is True

        # Mutate disk ffmpeg2.txt mid-job; retry & Pass 2 must keep original snapshot
        (tmp_path / ffmpeg_file2).write_text("ffmpeg -i {} -c:v libx264 {} -y\n", encoding="utf-8")

        # Attempt 2 on Pass 1 -> succeeds & advances to Pass 2 WITHOUT re-downloading
        with contextlib.ExitStack() as stack:
            for p in _run_patches(_make_dl, _make_enc, [ok_upload], q1):
                stack.enter_context(p)
            await transcode.thing()

        assert len(dl_starts) == 1
        assert clean_calls == []
        assert transcode.ejob.pending() == ffmpeg_file2
        assert _bot.cached is True

        # Pass 2 Attempt 1 hits transient upload failure -> preserves download & re-arms cache -> Attempt 2 completes cleanly
        with contextlib.ExitStack() as stack:
            for p in _run_patches(_make_dl, _make_enc, [fail_retryable], q1):
                stack.enter_context(p)
            await transcode.thing()

        assert len(dl_starts) == 1
        assert clean_calls == []
        assert transcode.ejob.pending() == ffmpeg_file2
        assert _bot.cached is True
        assert transcode._job_attempts.get(q1) == 1

        # Pass 2 Attempt 2 completes -> cleans download & resets ejob
        with contextlib.ExitStack() as stack:
            for p in _run_patches(_make_dl, _make_enc, [ok_upload], q1):
                stack.enter_context(p)
            await transcode.thing()

        assert len(clean_calls) == 1
        assert transcode.ejob.busy is False
        assert q1 not in _bot.queue
        assert any("libsvtav1" in " ".join(c) for c in encoded_cmds)

        # 2. Pass-1 transient failure BEFORE cache_dl(cached=True) cleans partial download, and exhaustion resets ejob
        _write_passes("libx265", "libaom")
        transcode.ejob.reset(force=True)
        transcode._job_attempts.clear()
        dl_helpers.cancel_prefetch(force=True)
        q2 = (-1001, 202)
        _bot.queue[q2] = ["ep2.mkv", (123456789, MagicMock(empty=False, media="video")), (None, None, ("tg", "None"), None, (False, None))]
        clean_calls2 = []

        def _dl2(*a, **kw):
            obj = MagicMock(is_cancelled=False, download_error=None, path=str(tmp_path / "downloads" / "ep2.mkv"))
            obj.start = AsyncMock(return_value=str(tmp_path / "downloads" / "ep2.mkv"))
            async def _clean():
                clean_calls2.append(1)
            obj.clean_download = _clean
            return obj

        patches2 = _run_patches(_dl2, _make_enc, [ok_upload], q2)
        patches2.append(patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(side_effect=RuntimeError("anilist blip"))))
        with contextlib.ExitStack() as stack:
            for p in patches2:
                stack.enter_context(p)
            await transcode.thing()
        assert len(clean_calls2) == 1  # Attempt 1 download cleaned immediately!
        assert transcode._job_attempts.get(q2) == 1
        assert transcode.ejob.prev_dl_client is None

        patches2_ex = _run_patches(_dl2, _make_enc, [ok_upload], q2)
        patches2_ex.append(patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(side_effect=RuntimeError("anilist blip"))))
        with contextlib.ExitStack() as stack:
            for p in patches2_ex:
                stack.enter_context(p)
            await transcode.thing()
        assert len(clean_calls2) == 2
        assert transcode.ejob.busy is False  # Exhausted retries MUST release ejob!
        assert q2 not in _bot.queue

        # 3. CancelledError during Pass 1 of multi-pass resets ejob + cleans download + clears cache
        _write_passes("libx265", "libvpx")
        transcode.ejob.reset(force=True)
        transcode._job_attempts.clear()
        dl_helpers.cancel_prefetch(force=True)
        q3 = (-1001, 203)
        _bot.queue[q3] = ["ep3.mkv", (123456789, MagicMock(empty=False, media="video")), (None, None, ("tg", "None"), None, (False, None))]
        clean_calls3 = []

        def _make_dl3(*a, **kw):
            obj = MagicMock(is_cancelled=False, download_error=None, path=str(dl_file))
            obj.start = AsyncMock(return_value=str(dl_file))
            async def _clean():
                clean_calls3.append(1)
            obj.clean_download = _clean
            return obj

        def _cancel_enc(*a, **kw):
            enc = MagicMock(process=SimpleNamespace(returncode=0))
            enc.start = AsyncMock(side_effect=asyncio.CancelledError())
            return enc

        with contextlib.ExitStack() as stack:
            for p in _run_patches(_make_dl3, _cancel_enc, [ok_upload], q3):
                stack.enter_context(p)
            with pytest.raises(asyncio.CancelledError):
                await transcode.thing()

        assert len(clean_calls3) == 1
        assert transcode.ejob.busy is False
        assert transcode.ejob.prev_dl_client is None
        assert _bot.cached is False

        # 4. Prefetch for next queue item q_next must not be treated as cache hit for retrying current job q_curr
        dl_helpers.cancel_prefetch(force=True)
        dl_helpers._cache_target_qid = (-1001, 999)
        _bot.cached = True
        assert await dl_helpers.cache_dl(check=True, active_queue_id=(-1001, 111)) is False
        assert await dl_helpers.cache_dl(check=True, active_queue_id=(-1001, 999)) is True
    finally:
        transcode.ejob.reset(force=True)
        transcode._job_attempts.clear()
        _bot.queue.clear()
        dl_helpers.cancel_prefetch(force=True)
