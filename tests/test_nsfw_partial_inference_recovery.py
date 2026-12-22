"""Keep valid partial inference and bounded fallback when the stronger scan fails."""
import io
import time
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import nsfw_visual, nsfw_visual_worker as worker


@pytest.mark.parametrize("outputs", [
    [([.01, .98, .01],), RuntimeError("bad frame"), RuntimeError("bad frame")],
    [([.01, .98, .01],), ([float("nan"), .98, .02],), RuntimeError("bad frame")],
])
def test_failure_after_positive_preserves_result(outputs):
    np = pytest.importorskip("numpy")
    from PIL import Image
    image = io.BytesIO()
    Image.new("RGB", (32, 32), "blue").save(image, "PNG")
    session = Mock()
    session.run.side_effect = [np.array(x, dtype=np.float32)[None, ...] if not isinstance(x, Exception) else x
                               for x in outputs]
    scores, errors = worker._score_frames(session, [image.getvalue()] * 3, time.monotonic() + 2)
    assert nsfw_visual._positive_score(scores) == pytest.approx(.98)
    assert errors == 2


async def test_thorough_failure_falls_back_without_concurrency(tmp_path, monkeypatch):
    source = tmp_path / "video.mkv"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    calls = []

    async def model(src, stamps, cap, mode):
        calls.append((mode, len(stamps), cap))
        assert nsfw_visual.scan_status()["mode"] == mode
        return None if mode == "thorough" else [.96]
    monkeypatch.setattr(nsfw_visual, "_run_worker", model)
    profile = {"width": 1920, "height": 1080, "duration": 60,
               "video_streams": [{"duration": 60}]}
    assert await nsfw_visual.visual_score(source, profile, "thorough") == .96
    assert calls == [("thorough", 16, 384), ("balanced", 8, 384)]
    assert nsfw_visual.scan_status() is None
    assert await nsfw_visual.visual_score(source, profile, "thorough") == .96
    assert calls[-1] == ("balanced", 8, 384)


async def test_valid_thorough_result_never_retries(tmp_path, monkeypatch):
    source = tmp_path / "video.mkv"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    run = AsyncMock(return_value=[.01, .1])
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert await nsfw_visual.visual_score(source, {"width": 1920, "height": 1080, "duration": 60}, "thorough") is None
    run.assert_awaited_once()


@pytest.mark.parametrize("late,low_memory", [(True, False), (False, True)])
async def test_fallback_never_extends_deadline_or_headroom(tmp_path, monkeypatch, late, low_memory):
    source = tmp_path / "video.mkv"
    source.touch()
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    # The first two checks permit the original scan; the third is for fallback.
    headroom = Mock(side_effect=[True, True, not low_memory])
    monkeypatch.setattr(nsfw_visual, "_headroom", headroom)
    clock = Mock(return_value=100.0)
    # Replace the module's time reference, not asyncio's monotonic clock.
    monkeypatch.setattr(nsfw_visual, "time", type("Clock", (), {"monotonic": clock}))
    async def model(*args):
        if late:
            clock.return_value = 110.0
        return None
    run = AsyncMock(side_effect=model)
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    result = await nsfw_visual.visual_score(source, {"width": 1920, "height": 1080, "duration": 60}, "thorough")
    assert result is None
    run.assert_awaited_once()


async def test_worker_reports_controlled_failure_reason(tmp_path, monkeypatch, caplog):
    script = tmp_path / "worker.py"
    script.write_text('print(\'{"failure":"inference"}\')\nraise SystemExit(1)\n')
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    assert await nsfw_visual._run_worker("private-movie", [0.5], 384) is None
    assert "exit=1 reason=inference" in caplog.text
    assert "private-movie" not in caplog.text
