import shutil
import subprocess

import pytest

from bot.utils import audio_utils


@pytest.mark.parametrize(
    ("maps", "indices", "expected"),
    [
        (["-map", "0:v", "-map", "0:a:1?"], None, "0:a:1"),
        (["-map", "0:0", "-map", "0:2"], [1, 2], "0:2"),
        (["-map=0:1", "-map=0:0?"], [0, 2], "0:0"),
        (["-map", "0:0", "-map", "0:2"], None, None),
        (["-map", "0:v", "-map", "0:a"], [1, 2], None),
        (["-map", "0:a:0", "-map", "0:a:1"], [1, 2], None),
        (["-map", "[filtered]", "-map", "0:a:1"], [1, 2], None),
        (["-map", "0:a:1", "-map", "-0:a:1"], [1, 2], None),
    ],
)
def test_pipeline_loudnorm_resolves_only_a_single_direct_audio_map(maps, indices, expected):
    assert audio_utils.single_direct_audio_map(maps, indices) == expected


@pytest.mark.asyncio
async def test_pipeline_loudnorm_measures_the_selected_nondefault_audio_track(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mkv"
    target = tmp_path / "out.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:d=4",
            "-f", "lavfi", "-i", "sine=440:duration=4",
            "-f", "lavfi", "-i", "sine=550:duration=4",
            "-filter_complex", "[1:a]volume=0.8[one];[2:a]volume=0.22[two]",
            "-map", "0:v", "-map", "[one]", "-map", "[two]",
            "-c:v", "libx264", "-threads", "1", "-c:a", "pcm_s16le", str(source),
        ],
        check=True, timeout=30,
    )
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(source), "-map", "0:0", "-map", "0:2",
        "-c:v", "copy", "-c:a", "aac", str(target),
    ]
    spec = audio_utils.single_direct_audio_map(cmd, [1, 2])
    measured = await audio_utils.analyze_loudness(str(source), stream_spec=spec, timeout=15)
    assert measured is not None
    normalized, _ = audio_utils.apply_loudnorm_to_ffmpeg_cmd(
        cmd, measured, audio_stream_indices=[1, 2]
    )
    subprocess.run(normalized, check=True, capture_output=True, timeout=30)
    stats = await audio_utils.analyze_loudness(str(target), audio_stream=0, timeout=15)
    assert stats is not None
    assert stats["input_i"] == pytest.approx(-16.0, abs=1.0)
