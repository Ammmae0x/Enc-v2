"""CRF estimates need byte counts, not retained probe clips."""

import shutil
from pathlib import Path

import pytest

from bot.utils import target_size


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
async def test_crf_probe_only_keeps_the_current_sample(tmp_path, monkeypatch):
    source = tmp_path / "input.mkv"
    work_dir = tmp_path / "probe-work"
    work_dir.mkdir()
    run = target_size.run_subprocess_exec
    code, _, stderr = await run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=5",
        "-c:v", "libx264", "-threads", "1", str(source),
    ])
    assert code == 0, stderr
    sizes = []
    peak_sizes = []

    async def measure(argv, **kwargs):
        out = Path(argv[-1])
        assert out.is_relative_to(work_dir)
        result = await run(argv, **kwargs)
        assert result[0] == 0, result[2]
        sizes.append(out.stat().st_size)
        peak_sizes.append(sum(path.stat().st_size for path in work_dir.rglob("*.mkv")))
        return result

    monkeypatch.setattr(target_size, "run_subprocess_exec", measure)
    totals = []
    for crf in (20, 30):
        totals.append(await target_size._run_probe_slices(
            str(source), ["-c:v", "libx264", "-threads", "1"], "-crf",
            [(0.0, 1.0), (1.5, 1.0), (3.0, 1.0)], crf, str(work_dir), f"c{crf}",
        ))
    assert totals == [sum(sizes[:3]), sum(sizes[3:])]
    assert all(size > 0 for size in sizes)
    assert peak_sizes == sizes
    assert not list(work_dir.iterdir())
