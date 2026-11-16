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
