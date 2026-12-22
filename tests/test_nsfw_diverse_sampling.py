"""Sparse sampling preserves temporal coverage before spending bounded extra seeks."""
import shutil
import subprocess
import time

from PIL import Image
import pytest

from bot.utils import nsfw_visual_worker as worker


def rgb_frame(color):
    return Image.new("RGB", (worker.FRAME_SIDE, worker.FRAME_SIDE), color).tobytes()


def test_diversity_replaces_black_or_duplicate_but_never_distinct_sample(monkeypatch):
    times = [0.5 + i for i in range(8)]
    black, red, green, blue = (rgb_frame(c) for c in ("black", "red", "green", "blue"))
    initial = [black, red, red, green, black, blue, blue, black]
    calls = []

    def decode(source, stamp, deadline):
        calls.append(stamp)
        if stamp in times:
            return initial[times.index(stamp)]
        return rgb_frame((100, 50, round(stamp * 20)))

    monkeypatch.setattr(worker, "_decode_frame", decode)
    results = worker._extract("fake", times, time.monotonic() + 10)
    assert sorted(calls[:8]) == times
    assert len(calls) == 12
    assert all(times[0] <= stamp <= times[-1] for stamp in calls)
    assert len(set(calls)) == len(calls)
    assert len(results) == 8
    assert results[1] == red and results[3] == green and results[5] == blue
    assert len({worker._frame_signature(frame) for frame in results}) > 3


def test_no_usable_alternative_keeps_original_and_supplement_is_bounded(monkeypatch):
    times = [0.25 + i for i in range(16)]
    static = rgb_frame("blue")
    calls = []
    monkeypatch.setattr(worker, "_decode_frame", lambda s,t,d: calls.append(t) or static)
    results = worker._extract("fake", times, time.monotonic() + 10)
    assert results == [static] * 16
    assert sorted(calls[:16]) == times and len(calls) == 24


def test_unique_frames_use_no_extra_decodes(monkeypatch):
    times = [0.5 + i for i in range(8)]
    calls = []
    def decode(source, stamp, deadline):
        calls.append(stamp)
        return rgb_frame((100, 70, times.index(stamp)))
    monkeypatch.setattr(worker, "_decode_frame", decode)
    assert len(worker._extract("fake", times, time.monotonic() + 10)) == 8
    assert sorted(calls) == times


def test_deadline_never_consumes_remaining_budget(monkeypatch):
    times = [0.5 + i for i in range(8)]
    clock = [0.0]
    black = rgb_frame("black")
    calls = []
    def decode(source, stamp, deadline):
        calls.append(stamp)
        clock[0] += 1
        return black
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker, "_decode_frame", decode)
    assert len(worker._extract("fake", times, 10.0)) == 8
    assert sorted(calls) == times


def test_real_sparse_decode_finds_scene_between_original_black_frames(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "synthetic.mkv"
    # At 1.5s the original uniform sample is black, at 1.25s it is bright cyan.
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "color=black:s=128x128:r=20:d=4",
        "-vf", "drawbox=x=0:y=0:w=iw:h=ih:color=cyan:t=fill:enable='between(t,1.15,1.35)'",
        "-threads", "1", "-c:v", "libx264", str(source),
    ], check=True, timeout=10)
    timestamps = [0.5, 1.5, 2.5, 3.5]
    d = time.monotonic() + 10
    originals = [worker._decode_frame(str(source), stamp, d) for stamp in timestamps]
    assert all(worker._frame_signature(f) is None for f in originals)
    frames = worker._extract(str(source), timestamps, time.monotonic() + 10)
    assert len(frames) == 4
    assert any(worker._frame_signature(f) is not None for f in frames)



@pytest.mark.parametrize("count", range(1, 17))
def test_coverage_order_visits_every_sample_exactly_once(count):
    order = worker._coverage_order(count)
    assert sorted(order) == list(range(count))


def test_partial_slow_decode_covers_both_halves_and_middle(monkeypatch):
    times = [0.5 + i for i in range(16)]
    clock = [0.0]
    calls = []

    def decode(source, stamp, deadline):
        calls.append(stamp)
        clock[0] += 2
        return rgb_frame((100, 70, times.index(stamp)))

    monkeypatch.setattr(worker, "_decode_frame", decode)
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    frames = worker._extract("fake", times, 8)
    assert len(frames) == len(calls) == 4
    assert min(calls) < 4 and max(calls) > 12
    assert any(7 <= t <= 9 for t in calls)


async def test_visual_summary_logs_aggregate_confidence_only(tmp_path, monkeypatch, caplog):
    import logging
    from unittest.mock import AsyncMock
    from bot.utils import nsfw_visual

    source = tmp_path / "private-name.mkv"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    run = AsyncMock(return_value=[.64, .67, .71])
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    caplog.set_level(logging.INFO, logger=nsfw_visual.__name__)
    result = await nsfw_visual.visual_score(source, {"width": 1920, "height": 1080, "duration": 60}, "balanced")
    assert result == .71
    assert "max=0.710, >=0.65=2, flagged" in caplog.text
    assert "private-name" not in caplog.text
