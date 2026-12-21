"""Lossless upload splitting retries short parts when they have usable keyframes."""

import shutil
import subprocess
from pathlib import Path

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
async def test_auto_split_retries_short_oversize_part(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "burst.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=160x96:r=12:d=1.5",
            "-f", "lavfi", "-i", "color=black:s=160x96:r=12:d=1.5",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
            "-c:v", "libx264", "-g", "3", "-sc_threshold", "0", "-crf", "12",
            "-threads", "1", str(source),
        ],
        check=True, timeout=25,
    )
    # The initial equal-time split puts almost all bytes in the first 1.5s.
    limit = source.stat().st_size * 3 // 4
    monkeypatch.setattr(sample_utils, "TG_BOT_HARD_PART_LIMIT_BYTES", limit)
    parts = await sample_utils.split_file_for_telegram_limit(
        str(source), str(tmp_path / "split"), max_part_bytes=limit,
    )
    assert len(parts) > 2
    assert all(0 < Path(part).stat().st_size <= limit for part in parts)
