"""A long custom caption must not hide its split upload's part number."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import sample_utils
from bot.utils.ui_utils import utf16_len
from bot.workers.uploaders import coordinator


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["Episode A & B", "Episode A & B with extra detail " * 50])
@pytest.mark.parametrize("category", [None, "nsfw"])
async def test_split_upload_keeps_one_label_per_caption(tmp_path, monkeypatch, title, category):
    original = tmp_path / "episode.mkv"
    original.write_bytes(b"fixture" * 100)
    parts = [tmp_path / f"part{i}.mkv" for i in (1, 2)]
    for part in parts:
        part.write_bytes(b"part")
    monkeypatch.setattr(_bot, "auto_split_2gb", True)
    monkeypatch.setattr(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 100)
    monkeypatch.setattr(sample_utils, "split_file_for_telegram_limit", AsyncMock(return_value=[str(p) for p in parts]))
    captions = []

    class Uploader:
        is_cancelled = False

        def __init__(self, *_):
            pass

        async def start(self, chat_id, path, reply_msg, thumb, caption, message, **kwargs):
            captions.append(caption)
            return SimpleNamespace(id=len(captions))

    monkeypatch.setattr(coordinator, "TelegramUploader", Uploader)
    result = await coordinator._upload_telegram(
        str(original), 1, None, "", "Fallback", None, 1, "",
        caption_template="<b>{title}</b>\n{part_tag}", caption_context={"title": title},
        caption_parse_mode="html", split_state={}, content_category=category,
    )
    assert result.success
    assert len(captions) == 2
    for idx, caption in enumerate(captions, 1):
        mark = f"[Part {idx}/2]"
        assert caption.count(mark) == 1
        assert utf16_len(caption) <= 1024
        prefix = "🔞 NSFW\n" if category == "nsfw" else ""
        assert caption.startswith(prefix + "<b>Episode A &amp; B")
        assert caption.count("🔞 NSFW") == int(category == "nsfw")
        assert "</b>" in caption
