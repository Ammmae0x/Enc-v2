import shutil
import subprocess

import pytest

from bot.utils import audio_utils


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("volumes", "expected_first_measured"),
    [((0.8, 0.22), 1), ((0.8, 0.0), 1), ((0.0, 0.22), 2)],
)
async def test_standalone_norm_measures_each_audio_track_with_ffmpeg(
    tmp_path, volumes, expected_first_measured
):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:d=4",
            "-f", "lavfi", "-i", "sine=440:duration=4",
            "-f", "lavfi", "-i", "sine=550:duration=4",
            "-filter_complex", f"[1:a]volume={volumes[0]}[one];[2:a]volume={volumes[1]}[two]",
            "-map", "0:v", "-map", "[one]", "-map", "[two]",
            "-c:v", "libx264", "-threads", "1", "-c:a", "pcm_s16le", str(source),
        ],
        check=True,
        timeout=30,
    )
    out, summary = await audio_utils.normalize_audio_remux(
        str(source), str(tmp_path / "norm"), audio_utils.NormOptions(target_i=-16.0),
        timeout=30,
    )
    assert summary["audio_track_count"] == 2
    assert summary["measured_track"] == expected_first_measured
    assert summary["normalized_track_count"] == sum(volume > 0 for volume in volumes)

    for idx, volume in enumerate(volumes):
        stats = await audio_utils.analyze_loudness(out, audio_stream=idx, timeout=15)
        if volume > 0:
            assert stats is not None
            assert stats["input_i"] == pytest.approx(-16.0, abs=1.0)
        else:
            assert stats is None
