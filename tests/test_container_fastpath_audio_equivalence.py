"""Packet-preserving container fast-path audio selection and channel policy."""

import json
import shutil
import subprocess

import pytest

from bot.utils.container_fastpath import prepare_container_fastpath


def _ffmpeg(*args):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", *args],
        check=True, capture_output=True, timeout=30,
    )


def _probe(path):
    return json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        timeout=15,
    ))


def _audio_packets(path, stream):
    return json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", f"a:{stream}", "-show_packets",
         "-show_data_hash", "sha256", "-show_entries", "packet=data_hash",
         "-of", "json", str(path)], timeout=15,
    ))["packets"]


@pytest.fixture(scope="module")
def source_profile(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools required")
    source = str(tmp_path_factory.mktemp("fastpath-audio") / "source.mp4")
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=2",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=5.1:duration=2",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:duration=2",
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", source,
    )
    probed = _probe(source)
    video = [s for s in probed["streams"] if s["codec_type"] == "video"]
    audio = [s for s in probed["streams"] if s["codec_type"] == "audio"]
    profile = {
        "video_streams": video, "audio_streams": audio, "streams": probed["streams"],
        "vcodec": "h264", "pix_fmt": "yuv420p", "width": 320, "height": 180, "fps": 24,
        "duration": float(probed["format"]["duration"]),
        "size_bytes": int(probed["format"]["size"]),
        "vbitrate_bps": int(video[0]["bit_rate"]),
    }
    return source, profile


@pytest.mark.parametrize("map_audio", ["0:a:1", "0:2"])
def test_selected_mono_copy_preserves_packets(source_profile, tmp_path, map_audio):
    source, profile = source_profile
    output = str(tmp_path / "out.mp4")
    cmd = ["ffmpeg", "-i", source, "-map", "0:v:0", "-map", map_audio,
           "-c:v", "libx264", "-c:a", "copy", output]
    planned, enabled, _ = prepare_container_fastpath(cmd, profile, source=source, output=output, max_ratio=12)
    assert enabled
    assert planned[planned.index("-c:a") + 1] == "copy"
    assert "-ac" not in planned
    _ffmpeg(*planned[1:])
    assert [s["channels"] for s in _probe(output)["streams"] if s["codec_type"] == "audio"] == [1]
    assert _audio_packets(output, 0) == _audio_packets(source, 1)


@pytest.mark.parametrize("maps", [
    ["-map", "0:v:0", "-map", "0:a:0"],
    [],
    ["-map", "0:v:0", "-map", "0:a:3"],
    ["-map", "0:v:0", "-map", "0:a:1", "-map", "0:2"],
])
def test_ambiguous_or_incompatible_copy_is_not_rewritten(source_profile, tmp_path, maps):
    source, profile = source_profile
    output = str(tmp_path / "out.mp4")
    cmd = ["ffmpeg", "-i", source, *maps, "-c:v", "libx264", "-c:a", "copy", output]
    assert prepare_container_fastpath(cmd, profile, source=source, output=output, max_ratio=12) == (cmd, False, "")


@pytest.mark.parametrize("ordinal,flags,channels", [(1, [], 1), (0, ["-ac", "2"], 2)])
def test_aac_preserves_requested_channels(source_profile, tmp_path, ordinal, flags, channels):
    source, profile = source_profile
    output = str(tmp_path / "out.mp4")
    cmd = ["ffmpeg", "-i", source, "-map", "0:v:0", "-map", f"0:a:{ordinal}",
           "-c:v", "libx264", "-c:a", "aac", *flags, output]
    planned, enabled, _ = prepare_container_fastpath(cmd, profile, source=source, output=output, max_ratio=12)
    assert enabled
    _ffmpeg(*planned[1:])
    assert [s["channels"] for s in _probe(output)["streams"] if s["codec_type"] == "audio"] == [channels]
