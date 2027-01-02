"""ETA must use fresh speed evidence rather than a previous progress report."""
from types import SimpleNamespace

import pytest

from bot.web import api
from bot.workers.encoders import encode_progress
from bot.workers.encoders.encode import Encoder
from bot.workers.encoders.encode_progress import (
    FFmpegProgressParser,
    FFmpegProgressState,
    StderrProgressParser,
)


@pytest.mark.parametrize("next_report", [
    b"out_time_us=30000000\nprogress=continue\n",
    b"out_time_ms=30000000\nprogress=continue\n",
    b"out_time=00:00:30.00\nprogress=continue\n",
])
def test_missing_speed_uses_measured_elapsed_rate(monkeypatch, next_report):
    enc = Encoder("neutral-progress", duration=100)
    monkeypatch.setattr(enc, "_get_active_elapsed_seconds", lambda: 90)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"out_time_us=20000000\nspeed=2x\nprogress=continue\n", enc._progress_state)
    assert enc._compute_eta_seconds(20.0, 90.0) == 40
    parser.feed_chunk(next_report, enc._progress_state)
    assert enc._progress_state.speed_factor is None
    assert enc._compute_eta_seconds(30.0, 90.0) == 210
    snapshot = api.overview()["active_job"]
    assert snapshot["eta_seconds"] == 210
    assert snapshot["speed"] in (None, "N/A")
    assert "00:03:30" in enc._format_progress_messages()[0]


def test_stderr_fallback_does_not_inherit_stdout_speed(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(encode_progress, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0],
    ))
    state = FFmpegProgressState()
    stdout = FFmpegProgressParser()
    stderr = StderrProgressParser()
    stdout.feed_chunk(b"out_time_us=20000000\nspeed=2x\nprogress=continue\n", state)
    stderr.feed_chunk(b"frame=250 fps=23 time=00:00:21.0\r", state)
    assert state.speed_factor == 2  # Preferred recent stdout is still authoritative.
    clock[0] += 4
    stderr.feed_chunk(b"frame=300 fps=23 time=00:00:30.0\r", state)
    assert state.get_processed_seconds() == 30
    assert state.speed_factor is None
    assert state.source == "stderr"
    stderr.feed_chunk(b"frame=350 fps=23 time=00:00:35.0 speed=0.5x\r", state)
    assert state.speed_factor == 0.5
    stdout.feed_chunk(b"out_time_us=40000000\nprogress=continue\n", state)
    assert state.speed_factor is None


def test_fragmented_report_retains_new_speed_and_clears_only_on_completed_missing_report():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"out_time_us=1000000\nspeed=2x\nprogress=continue\n", state)
    parser.feed_chunk(b"out_time_us=2000000\n", state)
    assert state.speed_factor == 2
    parser.feed_chunk(b"speed=0.", state)
    parser.feed_chunk(b"5x\nprogress=continue\n", state)
    assert state.speed_factor == 0.5
    parser.feed_chunk(b"out_time_us=3000000\nprogress=continue\n", state)
    assert state.speed_factor is None
    parser.feed_chunk(b"out_time_us=4000000\nspeed=1.25x\nprogress=end\n", state)
    assert state.speed_factor == 1.25
