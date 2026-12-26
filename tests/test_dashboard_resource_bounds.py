"""Queue projection and regenerable memory must stay independent of active jobs."""
from collections import OrderedDict
from types import SimpleNamespace

from bot.config import _bot
from bot.utils import telemetry
from bot.web import api, media


async def test_queue_optional_fields_survive_conditional_poll(monkeypatch):
    meta = dict(target_size=42, spoiler=False, audio_map=[0, 2], sub_map=[1],
                subtitle_mode="soft", auto_sub_mode="en", auto_sub_profile="small")
    monkeypatch.setattr(_bot, "queue", {1: ["test.mkv"]})
    monkeypatch.setattr(_bot, "queue_meta", {1: meta})
    first = await api.snapshot("/api/queue", {})
    row = first["items"][0]
    assert {key: row[key] for key in meta} == meta
    assert row["size_bytes"] is None
    meta["audio_map"] = [1]
    second = await api.snapshot("/api/queue", {"since": first["snapshot_token"]})
    assert second["items"][0]["audio_map"] == [1]
    assert row["audio_map"] == [0, 2]


def test_thumbnail_count_bytes_recency_expiry_and_active_preview(monkeypatch):
    clock = [0]
    monkeypatch.setattr(media, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(media, "thumbs", OrderedDict())
    monkeypatch.setattr(media, "_thumb_cache_limits", lambda: (6, 2))
    for i in range(3):
        media._cache_thumbnail(i, b"x", "image/jpeg")
    assert list(media.thumbs) == [1, 2]
    assert media._cached_thumbnail(1) is not None
    media._cache_thumbnail(3, b"abcde", "image/jpeg")
    assert list(media.thumbs) == [1, 3]
    media._cache_thumbnail(3, b"abcdef", "image/jpeg")
    assert list(media.thumbs) == [3]
    clock[0] = 121
    assert media._cached_thumbnail(3) is None
    media._cache_thumbnail(4, b"x", "image/jpeg")
    assert list(media.thumbs) == [4]
    active = ("frame", b"x", 120)
    monkeypatch.setattr(media, "preview_cache", active)
    monkeypatch.setattr(media, "live_comparison", None)
    media.prune_transient_caches(active_streams_count=1)
    assert media.preview_cache is active
    media.prune_transient_caches(active_streams_count=0)
    assert media.preview_cache is None


async def test_stage3_nonblocking_retry_with_fresh_or_missing_telemetry(monkeypatch):
    readings = iter([{"available_bytes": 1}, {"pressure_pct": 50, "available_bytes": 400 << 20}, {}])
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **kw: next(readings))
    assert not await telemetry.wait_for_stage3_ram_gate("gallery", max_wait_s=0)
    assert await telemetry.wait_for_stage3_ram_gate("gallery_retry", max_wait_s=0)
    assert await telemetry.wait_for_stage3_ram_gate("gallery", max_wait_s=0)
