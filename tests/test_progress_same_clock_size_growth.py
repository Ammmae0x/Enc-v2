"""A mux flush at the old clock must not look like growth on a later plateau."""
import pytest

from bot.workers.encoders.encode_progress import (
    FFmpegProgressParser,
    FFmpegProgressState,
    StderrProgressParser,
)


@pytest.mark.parametrize("source", ["stdout", "stderr"])
@pytest.mark.parametrize("anchored", [False, True])
def test_same_clock_flush_does_not_manufacture_later_growth(source, anchored):
    state = FFmpegProgressState()
    parser = FFmpegProgressParser() if source == "stdout" else StderrProgressParser()

    def packet(seconds, kib):
        if source == "stdout":
            chunk = f"total_size={kib*1024}\nout_time_us={seconds*1000000}\nprogress=continue\n"
        else:
            chunk = f"frame=24 fps=24 size={kib}KiB time=00:00:{seconds:02d}.00 speed=1x\r"
        parser.feed_chunk(chunk.encode(), state)
        return state.estimated_output_bytes(30)

    assert packet(5, 1000) is None
    if anchored:
        estimate = packet(10, 2000)
        assert estimate == 6000 * 1024
    else:
        estimate = packet(10, 1000)
        assert estimate is None

    # The muxer publishes additional bytes at exactly the same media time.
    assert packet(10, 3000) == estimate
    # Clock advances, but the byte counter remains unchanged.
    assert packet(20, 3000) == estimate
    # A genuinely advancing clock with additional bytes restores projection.
    assert packet(24, 4000) == 5000 * 1024


def test_same_clock_flush_preserves_web_and_telegram_projection(monkeypatch):
    from bot.web import api
    from bot.workers.encoders.encode import Encoder

    enc = Encoder(_id="-1001:42", duration=30.0)
    enc._input_bytes = 10 * 1024**2
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    monkeypatch.setattr(enc, "_get_active_elapsed_seconds", lambda: 2)
    parser = FFmpegProgressParser()

    def packet(seconds, mib):
        parser.feed_chunk(
            f"total_size={mib*1024**2}\nout_time_us={seconds*1000000}\nprogress=continue\n".encode(),
            enc._progress_state,
        )

    packet(5, 1)
    packet(10, 2)
    assert api.overview()["active_job"]["est_output_mb"] == 6.0
    packet(10, 3)
    packet(20, 3)
    assert api.overview()["active_job"]["est_output_mb"] == 6.0
    assert enc._compute_size_projection(20 / 30 * 100) == (3 * 1024**2, 6 * 1024**2, 40.0)
    packet(24, 4)
    assert api.overview()["active_job"]["est_output_mb"] == 5.0
    assert enc._compute_size_projection(80) == (4 * 1024**2, 5 * 1024**2, 50.0)
