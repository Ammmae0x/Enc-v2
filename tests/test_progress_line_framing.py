"""Only complete, genuine FFmpeg records may contribute progress evidence."""
import pytest

from bot.workers.encoders.encode_progress import (
    FFmpegProgressParser,
    FFmpegProgressState,
    StderrProgressParser,
)

# Captured from FFmpeg 7.1.6 stderr using a local generated color video
# with a progress-shaped title. The text is metadata, not encoder progress.
_METADATA = b"    title           : frame=999 fps=999 size=99999kB time=00:01:39.00 speed=99x"
_STDERR_REPORT = b"frame=20 fps=10 size=20kB time=00:00:02.00 speed=1x"
_STDOUT_REPORT = b"out_time_us=2000000\nspeed=1x\nprogress=continue"


@pytest.mark.parametrize("line", [_METADATA, b"[warning] " + _METADATA, b"[info] " + _METADATA])
def test_metadata_does_not_advance_stderr_progress(line):
    state = FFmpegProgressState()
    parser = StderrProgressParser()
    assert parser.feed_chunk(line + b"\n", state) is False
    assert state.get_processed_seconds() == 0
    assert state.speed_factor is None
    assert parser.feed_chunk(_STDERR_REPORT + b"\r", state)
    assert state.get_processed_seconds() == 2


@pytest.mark.parametrize("read_size", [4096, 8192, 65536])
@pytest.mark.parametrize("end", [b"\n", b""])
def test_oversized_stdout_line_never_reinterprets_truncated_suffix(read_size, end):
    # The retained 16KiB suffix used to begin with whitespace + speed=.
    raw = b"metadata:" + b" " * 33000 + b"out_time_us=99000000" + end
    parser, state = FFmpegProgressParser(), FFmpegProgressState()
    for pos in range(0, len(raw), read_size):
        parser.feed_chunk(raw[pos:pos + read_size], state)
        assert len(parser._buffer) <= 16384
    parser.flush(state)
    assert state.get_processed_seconds() == 0
    parser.feed_chunk(_STDOUT_REPORT + b"\n", state)
    assert state.get_processed_seconds() == 2


@pytest.mark.parametrize("read_size", [4096, 8192, 65536])
def test_oversized_stderr_line_dropped_until_record_boundary(read_size):
    raw = b"metadata:" + b" " * 33000 + b"frame=999 time=00:01:39.00 speed=99x\r"
    parser, state = StderrProgressParser(), FFmpegProgressState()
    for pos in range(0, len(raw), read_size):
        assert parser.feed_chunk(raw[pos:pos + read_size], state) is False
        assert len(parser._buffer) <= 16384
    assert state.get_processed_seconds() == 0
    assert parser.feed_chunk(_STDERR_REPORT + b"\r", state)
    assert state.get_processed_seconds() == 2


def test_recovery_inside_same_chunk_and_optional_info_prefix():
    state = FFmpegProgressState()
    parser = StderrProgressParser()
    assert parser.feed_chunk(b"metadata:" + b" " * 33000, state) is False
    assert parser.feed_chunk(b"frame=999 time=00:01:39.00\r\n[info] " + _STDERR_REPORT + b"\r", state)
    assert state.get_processed_seconds() == 2
    assert state.speed_factor == 1
