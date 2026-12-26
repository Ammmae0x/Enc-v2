"""Queue provenance exposes only inert source labels, never whole URLs."""
import json

import pytest

from bot.config import _bot
from bot.web import api


def _entry(backend, uri=None):
    return ["neutral.mkv", (1, None), ("", "", (backend, "None"), None, (True, uri))]


@pytest.mark.parametrize(("entry", "meta", "kind", "host"), [
    (_entry("tg"), {}, "telegram", None),
    (_entry("aria2", "https://www.Example.COM:443/clip.mp4?token=secret#private"), {}, "website", "example.com"),
    (_entry("yt-dlp", "https://cdn.example.net/clip.mp4?token=secret"),
     {"yt_url": "https://www.example.org/watch?v=private"}, "website", "example.org"),
    (_entry("aria2", "https://alice:secret@media.example.com/download"), {}, "website", "media.example.com"),
    (_entry("aria2", "https://127.0.0.1/private"), {}, "website", None),
    (_entry("aria2", "https://[::1]/private"), {}, "website", None),
    (_entry("aria2", "https://bad%20host.example/path"), {}, "website", None),
    (_entry("aria2", "https://[malformed"), {}, "website", None),
    (_entry("aria2", "magnet:?xt=urn:btih:private"), {}, "torrent", None),
    (_entry("other", None), {}, "unknown", None),
    (["neutral.mkv", (1, None), []], {"source": "web"}, "unknown", None),
    (["neutral.mkv", (1, None), ("", "", [], None, None)], {}, "unknown", None),
])
def test_queue_source_snapshot_never_exposes_raw_link(monkeypatch, entry, meta, kind, host):
    qid = (1, 1)
    monkeypatch.setattr(_bot, "queue_meta", {qid: meta})
    item = api._queue_item_view(1, qid, entry, set(), {})
    assert item["source_kind"] == kind
    assert item["source_host"] == host
    serialized = json.dumps(item)
    assert "secret" not in serialized and "private" not in serialized
    assert "magnet:" not in serialized and "https://" not in serialized


async def test_source_host_changes_are_visible_to_conditional_queue_poll(monkeypatch):
    qid = (1, 77)
    _bot.queue[qid] = _entry("aria2", "https://example.com/a.mp4")
    monkeypatch.setattr(api, "list_preset_names", lambda: [])
    monkeypatch.setattr(api, "dashboard_ready_sizes", lambda: {})
    before = await api.snapshot("/api/queue", {})
    assert before["items"][0]["source_host"] == "example.com"
    _bot.queue[qid] = _entry("aria2", "https://example.org/a.mp4")
    updated = await api.snapshot("/api/queue", {"since": before["snapshot_token"]})
    assert updated["snapshot_token"] != before["snapshot_token"]
    assert updated["items"][0]["source_host"] == "example.org"
