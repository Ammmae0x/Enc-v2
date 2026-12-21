"""A short clip can exceed its upload size limit despite having several keyframes."""

import shutil
import subprocess
from pathlib import Path

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
async def test_size_split_can_cut_a_short_clip_at_available_keyframes(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "short.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=12:d=6",
            "-c:v", "libx264", "-g", "6", "-sc_threshold", "0", "-crf", "14",
            "-threads", "1", str(source),
        ],
        check=True, timeout=25,
    )
    limit = source.stat().st_size * 2 // 3
    monkeypatch.setattr(sample_utils, "TG_BOT_HARD_PART_LIMIT_BYTES", limit)
    parts = await sample_utils.split_file_for_telegram_limit(
        str(source), str(tmp_path / "split"), max_part_bytes=limit,
    )
    assert len(parts) >= 2
    assert all(0 < Path(part).stat().st_size <= limit for part in parts)
