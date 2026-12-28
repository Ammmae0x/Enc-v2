"""The 48-hour forecast should not price every job in a very large backlog."""

from bot.config import _bot
from bot.utils import history_utils


def test_only_jobs_reached_by_horizon_are_priced(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {})
    calls = []

    def cost(seconds, size, codec, height, *, preset=None):
        calls.append(preset)
        return 1440

    monkeypatch.setattr(history_utils, "bucket_seconds", cost)
    now = 1_800_000_000.0
    rows = [
        {"eligible_at": now + (i % 10) * 100, "media_seconds": 1800,
         "size_bytes": 512 << 20, "preset": "fast", "codec": "hevc", "height": 720}
        for i in range(10_000)
    ]
    result = history_utils.compute_queue_runway(
        rows, history_entries=[], throughput_stats={}, window_cfg=None, now=now,
        overlap=True,
    )
    assert result == {
        "sample_coverage": "low",
        "typical_12h": 29, "typical_24h": 59, "typical_48h": 119,
        "pessimistic_12h": 21, "pessimistic_24h": 42, "pessimistic_48h": 85,
        "bottleneck_stage": "encode", "bottleneck_share_pct": 81,
    }
    # Include the first job past the horizon for the unchanged bottleneck metric.
    assert len(calls) == 120


def test_iterable_may_reuse_metadata_mapping(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {})
    now = 1_800_000_000.0
    inputs = [
        {"media_seconds": duration, "size_bytes": duration * 1000,
         "eligible_at": now + (i % 3) * 20, "preset": str(i % 2)}
        for i, duration in enumerate((10, 500, 80, 1400, 20, 300))
    ]

    def reused():
        row = {}
        for source in inputs:
            row.clear()
            row.update(source)
            yield row
        row.clear()

    kwargs = dict(history_entries=[], throughput_stats={}, window_cfg=None,
                  now=now, overlap=False)
    expected = history_utils.compute_queue_runway(inputs, **kwargs)
    assert history_utils.compute_queue_runway(reused(), **kwargs) == expected
