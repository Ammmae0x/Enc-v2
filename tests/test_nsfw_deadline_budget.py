"""Bound visual scan timing and distinguish decoded-but-unscored work."""
import json
from unittest.mock import AsyncMock

from bot.utils import nsfw_visual_worker as worker


def _simulated_scan(monkeypatch, seek_seconds, setup_seconds):
    clock = [0.0]
    timestamps = [0.5 + i for i in range(16)]
    calls = []
    frames = [bytes((40 + i,)) * worker.FRAME_BYTES for i in range(16)]

    def decode(source, stamp, deadline):
        calls.append(stamp)
        clock[0] += seek_seconds
        return frames[timestamps.index(stamp)]

    def scores(model, decoded, deadline):
        clock[0] += setup_seconds
        result = []
        for frame in decoded:
            if clock[0] >= deadline:
                break
            assert frame in frames
            result.append(0.1)  # neutral stand-in, not a model accuracy test
            clock[0] += .15
        return result, 0

    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker, "_decode_frame", decode)
    monkeypatch.setattr(worker, "_scores", scores)
    return clock, timestamps, calls


def test_thorough_slow_seeks_reserve_time_for_inference(monkeypatch):
    clock, timestamps, calls = _simulated_scan(monkeypatch, .85, 4.2)
    # Reproduce the former fixed 2s reservation: valid decoded samples,
    # but cold runtime construction consumes the rest of the deadline.
    before = worker._extract("synthetic", timestamps, 15 - 2)
    old_scores, errors = worker._scores("fake", before, 15)
    assert len(before) == 13 and old_scores == [] and errors == 0
    clock[0] = 0
    calls.clear()

    proof = worker._scan_frames("fake", "synthetic", timestamps, 15, "thorough")
    assert 0 < len(proof["scores"]) == proof["decoded"] < len(timestamps)
    assert proof["inference_errors"] == 0 and not proof["deadline_exhausted"]
    assert clock[0] <= 15
    # Keep broad early coverage rather than spending the budget on one region.
    assert min(calls) < 4 and max(calls) > 12 and any(7 <= t <= 9 for t in calls)
    from bot.utils.visual_scan_policy import verdict
    assert verdict(proof["scores"], len(timestamps)) == "unavailable"


def test_fast_thorough_plan_keeps_all_frames(monkeypatch):
    clock, timestamps, calls = _simulated_scan(monkeypatch, .05, 1)
    proof = worker._scan_frames("fake", "synthetic", timestamps, 15, "thorough")
    assert len(proof["scores"]) == proof["decoded"] == 16
    assert sorted(calls) == timestamps
    assert proof["extract_seconds"] == .8 and proof["runtime_inference_seconds"] == 3.4
    assert clock[0] < 15 and not proof["deadline_exhausted"]


def test_balanced_and_unavoidably_expired_runtime_are_explicit(monkeypatch):
    clock, timestamps, calls = _simulated_scan(monkeypatch, .85, 4.2)
    # Balanced keeps its existing 2s reserve. The test uses the same synthetic
    # stress workload to prove no changed extraction deadline.
    proof = worker._scan_frames("fake", "synthetic", timestamps, 15, "balanced")
    assert proof["decoded"] == 13 and proof["scores"] == []
    assert proof["deadline_exhausted"] and proof["inference_errors"] == 0
    assert clock[0] >= 15
    assert len(calls) == 13


async def test_decoded_without_scores_is_incomplete_and_does_not_cool_down(tmp_path, monkeypatch):
    from bot.utils import nsfw_visual

    source = tmp_path / "neutral.mkv"
    source.touch()
    helper = tmp_path / "worker.py"
    payload = {"scores": [], "decoded": 13, "inference_errors": 0,
               "extract_seconds": 8.5, "runtime_inference_seconds": 6.6,
               "deadline_exhausted": True}
    helper.write_text("print(" + repr(json.dumps(payload)) + ")")
    monkeypatch.setattr(nsfw_visual, "_WORKER", helper)
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    profile = {"width": 1920, "height": 1080, "duration": 60}
    proof = {}
    assert await nsfw_visual.visual_score(source, profile, "thorough", outcome=proof) is None
    assert proof == {"status": "unavailable", "mode": "thorough",
                     "reason": "incomplete", "samples": 0, "planned": 16}
    assert nsfw_visual._failed_until == {}
    # An independently valid next job is still eligible for classification.
    monkeypatch.setattr(nsfw_visual, "_run_worker", AsyncMock(return_value=[.96]))
    assert await nsfw_visual.visual_score(source, profile, "thorough") == .96


async def test_actual_zero_decodes_remains_no_frames(tmp_path, monkeypatch):
    from bot.utils import nsfw_visual

    source = tmp_path / "neutral.mkv"
    source.touch()
    helper = tmp_path / "worker.py"
    helper.write_text('print(\'{"scores": [], "decoded": 0, "inference_errors": 0}\')')
    monkeypatch.setattr(nsfw_visual, "_WORKER", helper)
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    proof = {}
    assert await nsfw_visual.visual_score(source, {"width": 1920, "height": 1080, "duration": 60},
                                         "thorough", outcome=proof) is None
    assert proof == {"status": "unavailable", "mode": "thorough", "reason": "no_frames"}
    assert nsfw_visual._failed_until == {}
