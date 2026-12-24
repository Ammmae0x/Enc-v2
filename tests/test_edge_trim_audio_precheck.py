"""Avoid video decode only for windows without any silence events."""
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

from bot.utils import media_sampling as ms


@pytest.mark.parametrize("logs,expected,calls", [
    (["video:0KiB audio:100KiB subtitle:0KiB", "video:0KiB audio:100KiB subtitle:0KiB"], (0, 0), 2),
    (["silence_start: 0 silence_end: 3", "black_start:0 black_end:3 silence_start: 0 silence_end: 3", "video:0KiB audio:100KiB subtitle:0KiB"], (2.75, 0), 3),
    ([RuntimeError("short probe failed"), "black_start:0 black_end:3 silence_start: 0 silence_end: 3", "video:0KiB audio:100KiB subtitle:0KiB"], (2.75, 0), 3),
    (["unexpected empty diagnostic", "black_start:0 black_end:3 silence_start: 0 silence_end: 3", "video:0KiB audio:100KiB subtitle:0KiB"], (2.75, 0), 3),
    (["video:0KiB audio:100KiB subtitle:0KiB", "silence_start: 17 silence_end: 20", "black_start:17 black_end:20 silence_start: 17 silence_end: 20"], (0, 2.75), 3),
])
async def test_audio_precheck_rejects_only_no_silence(monkeypatch, tmp_path, logs, expected, calls):
    path = tmp_path / "source.mkv"
    path.touch()
    run = AsyncMock(side_effect=logs)
    monkeypatch.setattr(ms, "run", run)
    assert await ms.edges(str(path), 100) == expected
    assert run.await_count == calls
    assert "-vn" in run.await_args_list[0].args
    if calls == 2:
        assert all("-vf" not in call.args for call in run.await_args_list)
    else:
        assert sum("-vf" in call.args for call in run.await_args_list) == 1


@pytest.mark.parametrize("silence", [False, True])
async def test_edge_precheck_matches_real_combined_analysis(tmp_path, monkeypatch, silence):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg unavailable")
    path = tmp_path / "source.mkv"
    # Keep a simple nonmusical test signal, with optional black/silent ends.
    visual = "color=black:s=128x72:r=12:d=64" if silence else "testsrc2=s=128x72:r=12:d=64"
    signal = "aevalsrc=0:s=8000:d=64" if silence else "aevalsrc=0.1:s=8000:d=64"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", visual, "-f", "lavfi", "-i", signal,
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", "-c:a", "pcm_s16le", str(path)],
                   check=True, timeout=30)
    candidate = await ms.edges(str(path), 64, max_pct=100)
    # Force only the precheck's local-input condition false; the original
    # combined FFmpeg invocation is unchanged and still reads this fixture.
    original_file_io = ms.file_io
    async def without_precheck(fn, *args, **kwargs):
        if fn is ms.os.path.isfile:
            return False
        return await original_file_io(fn, *args, **kwargs)
    monkeypatch.setattr(ms, "file_io", without_precheck)
    baseline = await ms.edges(str(path), 64, max_pct=100)
    assert candidate == baseline
