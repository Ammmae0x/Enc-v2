"""Regression tests for Enc-v2 Final Residual Remediation (RES-01 through RES-11)."""

import asyncio
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot import dl_pause
from bot.config import _bot
from bot.utils import bot_utils, msg_utils, screenshot_utils
from bot.workers.handlers import manage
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
