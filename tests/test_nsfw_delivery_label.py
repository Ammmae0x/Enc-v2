"""Positive classifications mark outgoing captions without editing media bytes."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot
from bot.utils.sheet_utils import SheetOptions, format_sheet_caption
from bot.utils.ui_utils import nsfw_delivery_caption, utf16_len
from bot.workers.auto import transcode
from bot.workers.auto.transcode_delivery import _build_effective_job_caption
from bot.workers.uploaders import gallery


@pytest.mark.parametrize("category,flagged", [("nsfw", True), ("anime", False), (None, False)])
@pytest.mark.parametrize("template", ["", "<b>{title}</b>"])
@pytest.mark.asyncio
async def test_final_job_caption_adds_label_only_for_positive_category(
    tmp_path, monkeypatch, category, flagged, template,
):
    monkeypatch.setattr(_bot, "caption_template", template)
    monkeypatch.setattr(transcode, "custcap", AsyncMock(return_value="Video caption"))
    caption, _, _ = await _build_effective_job_caption(
        name="synthetic.mkv", fname="synthetic.mkv", out=str(tmp_path / "missing.mkv"),
        title="Synthetic", sn=None, epi=None, ani=False, v=None, f=None, n=None,
        param_file="ffmpeg.txt", parse_extra={}, src_meta={}, input_bytes=100,
        output_bytes=50, encode_seconds=2, preset_name="fast720",
        nani='ffmpeg -i "{}" -c:v libx264 "{}"', smart_remuxed=False,
        decisions={"category": category},
    )
    assert caption.startswith("🔞 NSFW\n") is flagged
    assert caption.count("🔞 NSFW") == int(flagged)


def test_nsfw_label_is_idempotent_and_preserves_html_caption_limit():
    caption = nsfw_delivery_caption("<b>" + "😀" * 1000 + "</b>", "nsfw", parse_mode="html")
    assert caption.startswith("🔞 NSFW\n<b>")
    assert caption.endswith("</b>")
    assert utf16_len(caption) <= 1024
    assert nsfw_delivery_caption(caption, "nsfw", parse_mode="html") == caption
    assert nsfw_delivery_caption("Label-free caption", "other") == "Label-free caption"
    assert nsfw_delivery_caption(None, None) is None


@pytest.mark.parametrize("category", ["nsfw", "other"])
@pytest.mark.asyncio
async def test_gallery_labels_only_first_caption_and_preserves_media(tmp_path, monkeypatch, category):
    files = [tmp_path / "first.jpg", tmp_path / "second.jpg"]
    for f in files:
        f.write_bytes(b"synthetic fixture")
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "off")
    monkeypatch.setattr(gallery, "prepare_hd_photo", lambda path, *_a, **_kw: path)
    send = AsyncMock(return_value=[MagicMock(), MagicMock()])
    with patch.object(gallery.pyro, "send_media_group", send):
        result = await gallery.upload_screenshot_gallery(
            chat_id=1, screenshot_items=[(0.0, str(files[0])), (1.0, str(files[1]))],
            title="Synthetic", content_category=category,
        )
    assert result
    album = send.call_args.kwargs["media"]
    assert album[0].caption.startswith("🔞 NSFW\n") is (category == "nsfw")
    assert album[1].caption is None


@pytest.mark.parametrize("category", ["nsfw", "other"])
def test_contact_sheet_caption_includes_label_without_losing_metadata(category):
    caption = format_sheet_caption(
        "A & B <video>" * 100, SheetOptions(rows=4, cols=4),
        {"width": 360, "height": 640, "duration": 60, "vcodec": "hevc", "size_bytes": 100},
        content_category=category,
    )
    assert caption.startswith("🔞 NSFW\n") is (category == "nsfw")
    assert "Contact Sheet" in caption and "360x640" in caption and "HEVC" in caption
    assert utf16_len(caption) <= 1024
