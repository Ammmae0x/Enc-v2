"""Overview reports encode progress and size estimates without premature completion."""

from types import SimpleNamespace

import pytest

from bot.web import api
from bot.workers.encoders.encode_progress import FFmpegProgressState


@pytest.mark.parametrize(("seconds", "percent", "size_mb"), [
    (1.0, 1.0, None),
    (2.34, 2.3, 170.94),
    (99.96, 99.9, 4.0),
    (100.0, 100.0, 4.0),
])
def test_live_encode_progress_uses_unrounded_fraction(monkeypatch, seconds, percent, size_mb):
    state = FFmpegProgressState()
    state.update("out_time_us", str(round(seconds * 1_000_000)))
    state.update("total_size", str(4 * 1024**2))
    encoder = SimpleNamespace(
        _progress_state=state, _total_duration=100,
        _get_active_elapsed_seconds=lambda: 10, _compute_eta_seconds=lambda *_: 5,
    )
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [encoder])

    overview = api.overview()
    assert overview["active_job"]["progress_pct"] == percent
    assert overview["active_job"]["est_output_mb"] == size_mb
    assert overview["stages"]["encode"]["progress"] == percent
