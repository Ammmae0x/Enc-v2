import json
import shutil
import subprocess

import pytest

from bot.utils.target_size import _estimate_audio_bytes


@pytest.mark.parametrize(("default", "expected_channels"), [("default", 1), ("0", 2)])
def test_target_size_audio_budget_matches_ffmpeg_automatic_stream_selection(
    tmp_path, default, expected_channels
):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mkv"
    output = tmp_path / "auto.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:d=1",
            "-f", "lavfi", "-i", "sine=440:d=1",
            "-f", "lavfi", "-i", "sine=550:d=1",
            "-filter_complex", "[2:a]pan=stereo|c0=c0|c1=c0[stereo]",
            "-map", "0:v", "-map", "1:a", "-map", "[stereo]",
            "-c:v", "libx264", "-threads", "1", "-c:a", "pcm_s16le",
            "-disposition:a:0", default, "-disposition:a:1", "0", str(source),
        ],
        check=True, timeout=30,
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(source), "-c", "copy", str(output)],
        check=True, timeout=30,
    )

    def audio_streams(path):
        return json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_streams", "-of", "json", str(path)],
            text=True, timeout=20,
        ))["streams"]

    inputs = audio_streams(source)
    outputs = audio_streams(output)
    assert [stream["channels"] for stream in outputs] == [expected_channels]
    # PCM source bitrates are not populated by all Matroska demuxer versions.
    for stream in inputs:
        stream["bit_rate"] = int(stream["sample_rate"]) * stream["channels"] * 16
    expected = int(outputs[0]["sample_rate"]) * expected_channels * 16 // 8
    meta = {"has_audio": True, "audio_streams": inputs}
    assert _estimate_audio_bytes('ffmpeg -i "{}" -c copy "{}"', 1.0, meta) == expected


def test_complex_or_discard_stream_selection_keeps_the_previous_conservative_budget():
    meta = {
        "has_audio": True,
        "audio_streams": [
            {"index": 1, "channels": 2, "bit_rate": 64_000},
            {"index": 2, "channels": 2, "bit_rate": 96_000},
        ],
    }
    assert _estimate_audio_bytes('ffmpeg -discard:a:0 all -i "{}" -c copy "{}"', 1.0, meta) == 20_000
    assert _estimate_audio_bytes('ffmpeg -i "{}" -lavfi anull -c copy "{}"', 1.0, meta) == 20_000
