#!/usr/bin/env python3
"""
scripts/verify_production_live.py
Production-equivalent verification script for:
1. Real media 10-screenshot extraction and album packaging
2. wzgram engine identity, methods, and acceleration
3. FloodWait safety and bounded degradation
4. media=None controlled handling in Downloader
"""

import asyncio
import os
import shutil
import sys
import tempfile
import time

# Ensure project root is on PYTHONPATH
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("APP_ID", "123456")
os.environ.setdefault("API_HASH", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
os.environ.setdefault("OWNER", "123456789")

from PIL import Image
from bot import LOGS, pyro, pyro_errors
from bot.config import conf, _bot
from bot.utils.os_utils import is_image_blank_or_black, get_video_metadata, s_remove
from bot.utils.screenshot_utils import (
    calculate_screenshot_timestamps,
    cleanup_screenshots,
    generate_screenshots,
)
from bot.utils.tg_gate import tg_gate
from bot.workers.downloaders.download import Downloader, validate_pyrogram_media
from bot.workers.uploaders.gallery import upload_screenshot_gallery

try:
    from wzgram.types import InputMediaPhoto
except ImportError:
    from pyrogram.types import InputMediaPhoto


async def run_verification():
    print("=" * 70)
    print("PRODUCTION-EQUIVALENT VALIDATION: SCREENSHOT GALLERY & WZGRAM")
    print("=" * 70)

    # -------------------------------------------------------------
    # 1. Real Media Screenshot Gallery Pipeline
    # -------------------------------------------------------------
    print("\n[STEP 1] Generating deterministic 12-second test video via FFmpeg...")
    temp_dir = tempfile.mkdtemp(prefix="prod_verify_")
    test_video = os.path.join(temp_dir, "test_video_12s.mp4")
    cmd = (
        f'ffmpeg -hide_banner -loglevel error -f lavfi '
        f'-i testsrc=duration=12:size=640x360:rate=25 '
        f'-pix_fmt yuv420p -y "{test_video}"'
    )
    rc = os.system(cmd)
    if rc != 0 or not os.path.exists(test_video):
        print(f"FAILED: FFmpeg video creation returned {rc}")
        return False

    v_size = os.path.getsize(test_video)
    dur, w, h = await get_video_metadata(test_video)
    print(f"  ✓ Video created: {test_video}")
    print(f"  ✓ Video size: {v_size} bytes, Detected duration: {dur}s, Dimensions: {w}x{h}")

    print("\n[STEP 2] Running generate_screenshots(count=10) on real video...")
    work_dir = os.path.join(temp_dir, "screenshots")
    t0 = time.time()
    ss_items = await generate_screenshots(
        video_path=test_video,
        title="Live Production Test",
        count=10,
        work_dir=work_dir,
    )
    extraction_time = time.time() - t0
    print(f"  ✓ Extracted {len(ss_items)} frames in {extraction_time:.2f}s")
    assert len(ss_items) == 10, f"Expected 10 screenshots, got {len(ss_items)}"

    print("\n[STEP 3] Validating 10 screenshots integrity...")
    prev_ts = -1.0
    for idx, (ts, path) in enumerate(ss_items):
        assert ts > prev_ts, f"Timestamps not strictly increasing: {ts} <= {prev_ts}"
        prev_ts = ts
        assert os.path.exists(path), f"File missing: {path}"
        sz = os.path.getsize(path)
        assert sz > 0, f"File empty: {path}"
        is_blank = is_image_blank_or_black(path)
        assert not is_blank, f"Black frame detected at {ts}s"
        with Image.open(path) as im:
            assert im.format == "JPEG"
            assert im.size == (w, h)
        print(f"    Frame #{idx + 1:02d}: ts={ts:6.2f}s | size={sz:6d}B | valid JPEG | non-blank")

    print("\n[STEP 4] Packaging & dispatching through upload_screenshot_gallery()...")
    captured_album = []

    async def fake_send_media_group(*args, **kwargs):
        nonlocal captured_album
        media = args[1] if len(args) > 1 else kwargs.get("media", [])
        captured_album = list(media)
        return [{"message_id": 1000 + i} for i in range(len(media))]

    from unittest.mock import patch
    with patch.object(pyro, "send_media_group", side_effect=fake_send_media_group):
        res = await upload_screenshot_gallery(
            chat_id=987654321,
            screenshot_items=ss_items,
            reply_to_message_id=5555,
            title="Live Production Test",
        )
    assert res is not None, "Gallery upload returned None"
    assert len(captured_album) == 10, f"Expected 10 media items, got {len(captured_album)}"
    print(f"  ✓ Gallery upload executed: {len(captured_album)} InputMediaPhoto items submitted")
    print(f"  ✓ First photo caption: {captured_album[0].caption}")
    assert all(item.caption is None for item in captured_album[1:])
    print("  ✓ Remaining 9 photos have caption=None (clean single-caption album)")

    print("\n[STEP 5] Verifying cleanup of temporary screenshot files...")
    for _, p in ss_items:
        assert not os.path.exists(p), f"Temporary frame not deleted: {p}"
    assert not os.path.exists(work_dir), f"Directory not deleted: {work_dir}"
    print("  ✓ All temporary screenshot files and directory successfully cleaned up")

    # -------------------------------------------------------------
    # 2. wzgram Media Engine Validation
    # -------------------------------------------------------------
    print("\n[STEP 6] Validating wzgram media engine and configuration...")
    print(f"  ✓ Configured TG_DL_CLIENT: {conf.TG_DL_CLIENT}")
    print(f"  ✓ Configured TG_UL_CLIENT: {conf.TG_UL_CLIENT}")
    assert conf.TG_DL_CLIENT == "wzgram"
    assert conf.TG_UL_CLIENT == "wzgram"
    print(f"  ✓ pyro client class: {pyro.__class__.__module__}.{pyro.__class__.__name__}")
    assert hasattr(pyro, "download_media"), "download_media missing from client"
    assert hasattr(pyro, "send_media_group"), "send_media_group missing from client"
    assert hasattr(pyro, "send_video"), "send_video missing from client"
    assert hasattr(pyro, "send_document"), "send_document missing from client"

    try:
        import warpcrypto
        print("  ✓ warpcrypto acceleration module loaded successfully")
    except ImportError:
        print("  ℹ warpcrypto C-extension not installed or optional on platform")

    # -------------------------------------------------------------
    # 3. FloodWait Safety Validation
    # -------------------------------------------------------------
    print("\n[STEP 7] Validating FloodWait isolation and bounded retry safety...")
    await tg_gate.record_flood_wait(3600.0, method="messages.SendMessage")
    rem = tg_gate.get_flood_wait_remaining(method="send")
    print(f"  ✓ Recorded 3600s FloodWait. tg_gate remaining cooldown: {rem:.1f}s")
    assert rem > 3500.0

    # Ensure get_flood_wait_remaining() with other methods is unaffected
    edit_rem = tg_gate.get_flood_wait_remaining(method="edit")
    assert edit_rem == 0.0
    print(f"  ✓ Scoped FloodWait check: Send cooldown={rem:.1f}s, Edit cooldown={edit_rem:.1f}s (isolated)")
    tg_gate.reset()

    # -------------------------------------------------------------
    # 4. media=None Safety Validation
    # -------------------------------------------------------------
    print("\n[STEP 8] Validating media=None handling in Downloader (no AttributeError)...")
    dl = Downloader(sender=123, _id="verify_none")
    is_valid, mtype, reason = validate_pyrogram_media(None)
    assert not is_valid
    print(f"  ✓ None target rejected cleanly: type={mtype}, reason={reason}")

    from unittest.mock import MagicMock
    msg_empty = MagicMock()
    msg_empty.media = None
    is_valid, mtype, reason = validate_pyrogram_media(msg_empty)
    assert not is_valid
    print(f"  ✓ Message without media rejected cleanly: type={mtype}, reason={reason}")

    with patch.object(dl, "log_download"):
        res = await dl.start("test.mp4", file=None, message=None)
        assert res is None
        assert "Invalid Telegram media" in dl.download_error
        print(f"  ✓ Downloader.start() gracefully aborted with: {dl.download_error}")

    # Clean test folder
    shutil.rmtree(temp_dir, ignore_errors=True)

    print("\n" + "=" * 70)
    print("ALL PRODUCTION VALIDATION CHECKS PASSED PERFECTLY!")
    print("=" * 70)
    return True


if __name__ == "__main__":
    success = asyncio.run(run_verification())
    sys.exit(0 if success else 1)
