"""A caption preview survives missing or invalid measurements after restart."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.config import _bot
from bot.workers.handlers import automation


async def test_capfmt_preview_uses_title_and_valid_metrics_from_legacy_history(monkeypatch):
    monkeypatch.setattr(_bot, "last_caption_context", None)
    monkeypatch.setattr(_bot, "encode_history", {"records": [{
        "name": "Archive.mkv", "height": "N/A", "media_seconds": "inf",
        "input_bytes": "unknown", "output_bytes": "1048576", "encode_seconds": "18",
    }]})
    monkeypatch.setattr(automation, "user_is_allowed", lambda _: True)
    reply = AsyncMock()
    monkeypatch.setattr(automation, "reply_message", reply)
    await automation.capfmt_cmd(
        SimpleNamespace(sender_id=1), "test {title} {duration} {out_size}"
    )
    html = reply.await_args.args[1]
    assert "latest history record" in html
    assert "Archive" in html and "1024.0 KB" in html
    assert "unknown" not in html
