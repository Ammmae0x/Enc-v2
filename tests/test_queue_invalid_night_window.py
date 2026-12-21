"""An invalid deployment night window must not stall queue scheduling."""

from types import SimpleNamespace

from bot.utils import queue_intel


def test_invalid_night_window_uses_normal_queue_order_and_explains_forecast():
    state = SimpleNamespace(
        queue_meta={1: {"size_bytes": 2 * 1024**3}, 2: {"size_bytes": 1024**2}},
        day_night_size_split=True,
        night_window="01:00–08:00",
    )
    jobs = [(1, ["Large video.mkv"]), (2, ["Small video.mkv"])]
    assert queue_intel.choose(jobs, state)[0] == 1
    plan = queue_intel.forecast([{"size_bytes": 1024**2, "media_seconds": 60}], [], state)
    assert "Night Window unavailable (invalid schedule)" in plan
