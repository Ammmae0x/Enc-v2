"""Use one authoritative media clock per FFmpeg progress report."""
import pytest

from bot.workers.encoders.encode_progress import FFmpegProgressParser, FFmpegProgressState, StderrProgressParser


@pytest.mark.parametrize("clock_field", [
    b"out_time_ms=10000000\n",
    b"out_time_us=N/A\nout_time_ms=10000000\n",
    b"out_time_us=N/A\nout_time_ms=N/A\nout_time=00:00:10.000000\n",
])
def test_new_report_legacy_clock_replaces_older_explicit_clock(clock_field):
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"total_size=1000\nout_time_us=5000000\nprogress=continue\n", state)
    assert state.get_processed_seconds() == 5
    parser.feed_chunk(b"total_size=2000\n" + clock_field + b"progress=continue\n", state)
    assert state.get_processed_seconds() == 10
    assert state.estimated_output_bytes(30) == 6000


def test_report_size_estimate_uses_same_clock_priority_as_visible_progress():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"total_size=1000\nout_time_us=5000000\nprogress=continue\n", state)
    # Wrappers may report both a precise current microsecond counter and an
    # inconsistent legacy or rounded timestamp. The displayed and projected
    # media time must choose the same representation within that report.
    parser.feed_chunk(
        b"total_size=2000\nout_time_us=10000000\nout_time_ms=8000000\n"
        b"out_time=00:00:07.500000\nprogress=continue\n", state,
    )
    assert state.get_processed_seconds() == 10
    assert state.estimated_output_bytes(30) == 6000


def test_clockless_report_retains_last_measurement_without_new_size_anchor():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"total_size=1000\nout_time_us=5000000\nprogress=continue\n", state)
    parser.feed_chunk(b"total_size=2000\nout_time_us=N/A\nout_time=N/A\nprogress=continue\n", state)
    assert state.get_processed_seconds() == 5
    assert state.estimated_output_bytes(30) is None
    parser.feed_chunk(b"total_size=3000\nout_time=00:00:15.000000\nprogress=continue\n", state)
    assert state.get_processed_seconds() == 15
    assert state.estimated_output_bytes(30) == 6000


def test_fragmented_report_keeps_current_explicit_clock():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"out_time_us=7000000\nprogress=continue\n", state)
    parser.feed_chunk(b"out_time_ms=800", state)
    parser.feed_chunk(b"0000\nout_time_us=9000000\n", state)
    parser.feed_chunk(b"out_time=00:00:08.000000\nprogress=end\n", state)
    assert state.get_processed_seconds() == 9
    assert state.progress == "end"


def test_dashboard_and_telegram_use_the_same_fresh_report(monkeypatch):
    from bot.web import api
    from bot.workers.encoders.encode import Encoder

    enc = Encoder(_id="-1001:42", duration=20.0)
    enc._input_bytes = 8 * 1024**2
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    monkeypatch.setattr(enc, "_get_active_elapsed_seconds", lambda: 2)
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"total_size=1048576\nout_time_us=5000000\nprogress=continue\n", enc._progress_state)
    parser.feed_chunk(b"total_size=2097152\nout_time_ms=10000000\nprogress=continue\n", enc._progress_state)
    snapshot = api.overview()["active_job"]
    assert snapshot["progress_pct"] == 50.0
    assert snapshot["est_output_mb"] == 4.0
    assert enc._compute_size_projection(50.0) == (2 * 1024**2, 4 * 1024**2, 50.0)
    assert "50.0%" in enc._format_progress_messages()[0]
    parser.feed_chunk(b"total_size=3145728\nout_time=N/A\nprogress=continue\n", enc._progress_state)
    snapshot = api.overview()["active_job"]
    assert snapshot["progress_pct"] == 50.0
    assert snapshot["est_output_mb"] is None
    assert enc._compute_size_projection(50.0) == (3 * 1024**2, None, None)


@pytest.mark.parametrize("incomplete", [
    b"total_size=2500\nout_time=N/A\nprogress=continue\n",
    b"out_time_us=15000000\nprogress=continue\n",
    b"total_size=N/A\nout_time_us=15000000\nprogress=continue\n",
    b"progress=end\n",
])
def test_incomplete_report_invalidates_existing_size_projection(incomplete):
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"total_size=1000\nout_time_us=5000000\nprogress=continue\n", state)
    parser.feed_chunk(b"total_size=2000\nout_time_us=10000000\nprogress=continue\n", state)
    assert state.estimated_output_bytes(30) == 6000
    parser.feed_chunk(incomplete, state)
    assert state.estimated_output_bytes(30) is None
    assert state.get_processed_seconds() >= 10
    # The next measured growth pair restores projection; a valid unchanged
    # mux-buffer report does not resurrect the invalidated old estimate.
    parser.feed_chunk(b"total_size=2000\nout_time_us=18000000\nprogress=continue\n", state)
    assert state.estimated_output_bytes(30) is None
    parser.feed_chunk(b"total_size=4000\nout_time_us=20000000\nprogress=continue\n", state)
    assert state.estimated_output_bytes(30) == 6000


@pytest.mark.parametrize("clock,expected_seconds,expected_bytes", [
    (b"-00:00:00.500000", 0, None),
    (b"00:00:05.00junk", 2, None),
    (b"00:00:" + b"9" * 309, 2, None),
    (b"00:00:" + b"9" * 100, 2, None),
    (b"N/A", 2, None),
    (b"00:00:04.00", 4, 153600),
])
def test_stderr_clock_is_validated_before_publishing(clock, expected_seconds, expected_bytes):
    state = FFmpegProgressState()
    parser = StderrProgressParser()
    parser.feed_chunk(b"frame=10 fps=10 size=10kB time=00:00:02.00 speed=2x\r", state)
    parser.feed_chunk(b"frame=11 fps=10 size=20kB time=" + clock + b" speed=1x\r", state)
    assert state.get_processed_seconds() == expected_seconds
    assert state.estimated_output_bytes(30) == expected_bytes
    assert state.source == "stderr"


@pytest.mark.parametrize("field,expected_seconds,expected_bytes,expected_frame", [
    (b"out_time_us=9223372036854775808\n", 2, None, 10),
    (b"out_time_ms=9223372036854775808\n", 2, None, 10),
    (b"out_time_us=-9223372036854775809\n", 2, None, 10),
    (b"out_time=00:00:" + b"9" * 100 + b"\n", 2, None, 10),
    ("frame=\u00b2\n".encode(), 2, None, 10),
    (b"frame=9223372036854775808\n", 2, None, 10),
    (b"frame=20\nout_time_us=4000000\n", 4, 15000, 20),
    (b"out_time_us=-500000\n", 0, None, 10),
])
def test_stdout_rejects_unrepresentable_clocks_and_frame_counters(
    field, expected_seconds, expected_bytes, expected_frame
):
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"frame=10\ntotal_size=1000\nout_time_us=2000000\nprogress=continue\n", state)
    parser.feed_chunk(b"total_size=2000\n" + field + b"progress=continue\n", state)
    assert state.get_processed_seconds() == expected_seconds
    assert state.estimated_output_bytes(30) == expected_bytes
    assert state.frame == expected_frame


def test_invalid_stdout_clock_cannot_block_fresh_stderr(monkeypatch):
    from types import SimpleNamespace
    from bot.workers.encoders import encode_progress

    clock = [100.0]
    monkeypatch.setattr(encode_progress, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0]
    ))
    state = FFmpegProgressState()
    stdout = FFmpegProgressParser()
    stdout.feed_chunk(b"out_time_us=1000000\nprogress=continue\n", state)
    clock[0] += 4
    stdout.feed_chunk(b"out_time_us=9223372036854775808\nprogress=continue\n", state)
    StderrProgressParser().feed_chunk(
        b"frame=20 fps=10 size=20kB time=00:00:04.00 speed=1x\r", state
    )
    assert state.get_processed_seconds() == 4
    assert state.source == "stderr"
