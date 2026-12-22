"""Stage 1 tests: HD Video Covers (`video_cover`) & HD Photo Delivery (`hd_photo_mode`)."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot import pyro_errors
from bot.config import _bot
from bot.utils import intel_settings, os_utils, quality_utils, sheet_utils
from bot.workers.handlers import settings
from bot.workers.uploaders import gallery, upload


def _make_img(path, size, color=(60, 120, 180), fmt="PNG"):
    im = Image.new("RGB", size, color)
    try:
        im.save(path, fmt)
    finally:
        im.close()
    return str(path)


def test_hd_settings_defaults_validation_and_profile_preservation(tmp_path):
    assert intel_settings.DEFAULTS["hd_video_cover"] is True
    assert intel_settings.DEFAULTS["hd_photo_mode"] == "hd"
    assert intel_settings.ENUMS["hd_photo_mode"] == ("off", "hd", "document")
    assert settings.intel_group("hd_video_cover") == "video"
    assert settings.intel_group("hd_photo_mode") == "video"

    assert intel_settings.validate("hd_video_cover", "off") is False
    assert intel_settings.validate("hd_video_cover", "on") is True
    for mode in ("off", "hd", "document"):
        assert intel_settings.validate("hd_photo_mode", mode) == mode
    with pytest.raises(ValueError):
        intel_settings.validate("hd_photo_mode", "ultra")

    # Preserved across profile switches unless explicitly reset
    settings.update_runtime_setting("hd_video_cover", False, persist=False)
    settings.update_runtime_setting("hd_photo_mode", "document", persist=False)
    for prof in intel_settings.PROFILES:
        settings.apply_profile(prof, path=str(tmp_path / "settings.json"))
        assert _bot.hd_video_cover is False
        assert _bot.hd_photo_mode == "document"


async def test_prepare_hd_video_cover_custom_thumb_and_no_upscale(tmp_path):
    # Custom thumb >320px (e.g. 640x360) is reused WITHOUT upscaling
    small_hd = _make_img(tmp_path / "custom_640.png", (640, 360))
    out1 = str(tmp_path / "cover1.jpg")
    res1 = await os_utils.prepare_hd_video_cover(
        str(tmp_path / "missing.mkv"), thum=small_hd, output=out1
    )
    assert res1 == out1 and os.path.isfile(out1)
    with Image.open(out1) as im:
        assert im.size == (640, 360)

    # Custom 4K thumb (3840x2160) is capped to 2560px longest edge preserving 16:9 aspect
    big_4k = _make_img(tmp_path / "custom_4k.png", (3840, 2160))
    out2 = str(tmp_path / "cover2.jpg")
    res2 = await os_utils.prepare_hd_video_cover(
        str(tmp_path / "missing.mkv"), thum=big_4k, output=out2
    )
    assert res2 == out2 and os.path.isfile(out2)
    with Image.open(out2) as im:
        assert max(im.size) == 2560
        assert im.size == (2560, 1440)


async def test_prepare_hd_video_cover_ffmpeg_extraction_ignores_small_thumb(tmp_path, monkeypatch):
    tiny_thumb = _make_img(tmp_path / "tiny.jpg", (320, 180), fmt="JPEG")
    video = tmp_path / "clip.mkv"
    video.write_bytes(b"fake-video")
    out_cover = str(tmp_path / "cover_ff.jpg")
    seen_cmd = {}

    async def fake_enshell(cmd, **_kw):
        seen_cmd["argv"] = list(cmd)
        # Write raw extracted frame at output arg (second-to-last token before "-y")
        raw_dest = cmd[-2]
        _make_img(raw_dest, (1920, 1080), fmt="JPEG")
        return (MagicMock(returncode=0), "", "")

    monkeypatch.setattr(os_utils, "enshell", fake_enshell)
    res = await os_utils.prepare_hd_video_cover(
        str(video), thum=tiny_thumb, output=out_cover, duration=120, timestamp=42.5
    )
    assert res == out_cover and os.path.isfile(out_cover)
    assert "-ss" in seen_cmd["argv"]
    assert "42.5" in seen_cmd["argv"]
    vf = seen_cmd["argv"][seen_cmd["argv"].index("-vf") + 1]
    assert "2560" in vf and "setsar=1" in vf
    assert "0:V:0" in seen_cmd["argv"]
    with Image.open(out_cover) as im:
        assert im.size == (1920, 1080)
    # Raw temp frame must be cleaned up
    assert not [p for p in tmp_path.iterdir() if ".raw.jpg" in p.name]


def test_prepare_hd_photo_modes(tmp_path):
    src = _make_img(tmp_path / "shot.png", (3000, 1688), fmt="PNG")

    # hd mode: caps longest edge at 2560px as JPEG
    hd_out = os_utils.prepare_hd_photo(src, str(tmp_path / "hd.jpg"), mode="hd")
    assert hd_out and os.path.isfile(hd_out)
    with Image.open(hd_out) as im:
        assert im.format == "JPEG"
        assert max(im.size) == 2560

    # off mode: legacy 1280px cap
    off_out = os_utils.prepare_hd_photo(src, str(tmp_path / "off.jpg"), mode="off")
    assert off_out and os.path.isfile(off_out)
    with Image.open(off_out) as im:
        assert im.format == "JPEG"
        assert max(im.size) == 1280

    # document mode: lossless original passthrough (PNG preserved, dimensions untouched)
    doc_out = os_utils.prepare_hd_photo(src, str(tmp_path / "doc.png"), mode="document")
    assert doc_out and os.path.isfile(doc_out)
    with Image.open(doc_out) as im:
        assert im.format == "PNG"
        assert im.size == (3000, 1688)


async def test_uploader_passes_video_cover_and_falls_back_gracefully(tmp_path, monkeypatch):
    video = tmp_path / "movie.mp4"
    video.write_bytes(b"video-data")
    thumb_path = _make_img(tmp_path / "t320.jpg", (320, 180), fmt="JPEG")
    cover_created = {}

    async def fake_cover(filepath, thum=None, output="cover.jpg", duration=0, timestamp=None):
        _make_img(output, (1920, 1080), fmt="JPEG")
        cover_created["path"] = output
        return output

    send_video_mock = AsyncMock(return_value=MagicMock(id=99))
    monkeypatch.setattr(_bot, "hd_video_cover", True)
    monkeypatch.setattr(upload, "get_video_metadata", AsyncMock(return_value=(60, 1920, 1080)))
    monkeypatch.setattr(upload, "prepare_thumbnail", AsyncMock(return_value=thumb_path))
    monkeypatch.setattr(upload, "prepare_hd_video_cover", fake_cover)
    monkeypatch.setattr(upload.pyro, "send_video", send_video_mock)

    u = upload.Uploader(sender=123456)
    res = await u.upload_video(
        "cap", str(video), ["dir", "movie.mp4"], 123456, None, None, None
    )
    assert res is not None
    kw = send_video_mock.await_args.kwargs
    assert kw["thumb"] == thumb_path
    assert kw["video_cover"] == cover_created["path"]
    # Temp cover file must be removed in finally
    assert not os.path.exists(cover_created["path"])

    # Fallback when callable does not accept video_cover (strict signature)
    calls = []

    async def strict_send_video(chat_id, video, thumb=None, caption="", **kw):
        if "video_cover" in kw:
            raise TypeError("unexpected keyword argument 'video_cover'")
        calls.append(kw)
        return MagicMock(id=100)

    monkeypatch.setattr(upload.pyro, "send_video", strict_send_video)
    res2 = await u.upload_video(
        "cap", str(video), ["dir", "movie.mp4"], 123456, None, None, None
    )
    assert res2 is not None and len(calls) == 1

    # Fallback when Telegram rejects cover via BadRequest
    bad_calls = []

    async def rejecting_cover_send_video(**kw):
        bad_calls.append(dict(kw))
        if "video_cover" in kw:
            raise pyro_errors.BadRequest("VIDEO_COVER_INVALID")
        return MagicMock(id=101)

    monkeypatch.setattr(upload.pyro, "send_video", rejecting_cover_send_video)
    res3 = await u.upload_video(
        "cap", str(video), ["dir", "movie.mp4"], 123456, None, None, None
    )
    assert res3 is not None and len(bad_calls) == 2
    assert "video_cover" in bad_calls[0] and "video_cover" not in bad_calls[1]


async def test_uploader_never_passes_video_cover_to_send_document(tmp_path, monkeypatch):
    video = tmp_path / "doc.mkv"
    video.write_bytes(b"video-data")
    send_doc = AsyncMock(return_value=MagicMock(id=55))
    monkeypatch.setattr(_bot, "hd_video_cover", True)
    monkeypatch.setattr(upload.conf, "UAV", False)
    monkeypatch.setattr(upload, "prepare_thumbnail", AsyncMock(return_value=None))
    monkeypatch.setattr(upload.pyro, "send_document", send_doc)

    u = upload.Uploader(sender=123456)
    res = await u.start(123456, str(video), None, None, "cap", None)
    assert res is not None
    assert "video_cover" not in send_doc.await_args.kwargs


async def test_hd_photo_mode_document_delivery_gallery_sheet_and_diff(tmp_path, monkeypatch):
    p1 = _make_img(tmp_path / "s1.png", (1920, 1080), fmt="PNG")
    p2 = _make_img(tmp_path / "s2.png", (1920, 1080), fmt="PNG")
    monkeypatch.setattr(_bot, "hd_photo_mode", "document")

    # Gallery sends InputMediaDocument album in document mode
    send_mg = AsyncMock(return_value=[MagicMock(id=1), MagicMock(id=2)])
    with patch.object(gallery.pyro, "send_media_group", send_mg):
        res = await gallery.upload_screenshot_gallery(
            12345, [(1.0, p1), (2.0, p2)], title="Demo"
        )
    assert res is not None
    media_sent = send_mg.await_args.kwargs["media"]
    assert all(isinstance(m, gallery.InputMediaDocument) for m in media_sent)
    assert media_sent[0].caption and media_sent[1].caption is None

    # Contact sheet uses send_document in document mode
    sh = _make_img(tmp_path / "sheet.png", (1600, 900), fmt="PNG")
    send_doc = AsyncMock(return_value=MagicMock(id=10))
    send_photo = AsyncMock(return_value=MagicMock(id=11))
    monkeypatch.setattr(sheet_utils.pyro, "send_document", send_doc)
    monkeypatch.setattr(sheet_utils.pyro, "send_photo", send_photo)
    await sheet_utils.upload_contact_sheet(12345, sh, "<b>Sheet</b>", as_doc=False)
    assert send_doc.await_count == 1 and send_photo.await_count == 0

    # Visual diff send_strip uses send_document when as_document=True
    diff_img = _make_img(tmp_path / "diff.png", (960, 540), fmt="PNG")
    client = MagicMock()
    client.send_document = AsyncMock()
    client.send_photo = AsyncMock()
    await quality_utils.send_strip(
        client, 42, ["42"], None, diff_img, caption="diff", spoiler=True, as_document=True
    )
    assert client.send_document.await_count == 1
    assert client.send_photo.await_count == 0
    assert "has_spoiler" not in client.send_document.await_args.kwargs
