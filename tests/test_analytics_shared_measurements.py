"""The dashboard's three ranking axes and daily trends share equal measurements."""
from bot.utils import analytics_utils as analytics


def test_analytics_measures_each_completed_row_once(monkeypatch):
    now = 1_800_000_000
    base = dict(timestamp=now - 10, preset="fast", codec="hevc", category="anime",
                input_bytes=1000, output_bytes=300, media_seconds=20,
                encode_seconds=10, ssim=.95)
    records = [base, {**base, "preset": "slow", "output_bytes": 1200},
               {**base, "input_bytes": None, "saved_pct": 30, "remuxed": True},
               {**base, "status": "failed"}, {**base, "status": "quarantined", "quarantined": True},
               {**base, "success": False}]
    calls = []
    old = analytics._measured_sizes

    def observed(row):
        calls.append(row)
        return old(row)

    monkeypatch.setattr(analytics, "_measured_sizes", observed)
    result = analytics.analytics(records, now=now)
    assert calls == records[:3], "ranking and daily trends must not reparse measurements"
    assert result["presets"] == analytics.rank_presets(records)
    group = result["codecs"][0]
    assert group["completed"] == 3 and group["jobs"] == 6
    assert group["measured_size_jobs"] == 2 and group["savings_samples"] == 3
    assert group["avg_saved_pct"] == 26.67 and group["speed_samples"] == 2
    assert result["trends"]["7d"]["saved_bytes"] == 500
    assert result["trends"]["7d"]["measured_size_jobs"] == 2
    assert result["categories"]["anime"]["presets"] == result["presets"]
