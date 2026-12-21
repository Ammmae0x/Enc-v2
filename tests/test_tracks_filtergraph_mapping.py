import json
import shlex
import shutil
import subprocess

import pytest

from bot.utils.track_utils import apply_map_override


@pytest.mark.parametrize(("audio_first", "as_string"), [(False, False), (True, True)])
def test_tracks_keeps_the_filtered_video_and_maps_selected_audio(tmp_path, audio_first, as_string):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mkv"
    maps = ["1:a", "0:v"] if audio_first else ["0:v", "1:a"]
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:d=1",
            "-f", "lavfi", "-i", "sine=440:duration=1", "-map", maps[0], "-map", maps[1],
            "-c:v", "libx264", "-threads", "1", str(source),
        ], check=True, timeout=20,
    )
    def probe(path):
        return json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
            text=True, timeout=20,
        ))["streams"]

    inputs = probe(source)
    video = next(stream["index"] for stream in inputs if stream["codec_type"] == "video")
    audio = next(stream["index"] for stream in inputs if stream["codec_type"] == "audio")
    target = tmp_path / "out.mkv"
    input_pad = f"0:{video}" if audio_first else "0:v"
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(source), "-filter_complex",
        f"[{input_pad}]crop=32:64[video_out]", "-map", "[video_out]", "-map", "0:a:0",
        "-c:v", "libx264", "-threads", "1", str(target),
    ]
    selected = ["-map", f"0:{video}", "-map", f"0:{audio}"]
    mapped = apply_map_override(shlex.join(cmd) if as_string else cmd, selected, source_streams=inputs)
    argv = shlex.split(mapped) if isinstance(mapped, str) else mapped
    subprocess.run(argv, check=True, timeout=20, capture_output=True)

    outputs = probe(target)
    assert [s["codec_type"] for s in outputs] == ["video", "audio"]
    assert outputs[0]["width"] == 32
    assert selected == ["-map", f"0:{video}", "-map", f"0:{audio}"]


def test_tracks_substitutes_only_the_graph_source_not_another_selected_video():
    streams = [
        {"index": 0, "codec_type": "audio"},
        {"index": 1, "codec_type": "video"},
        {"index": 2, "codec_type": "video"},
    ]
    cmd = [
        "ffmpeg", "-i", "in.mkv", "-filter_complex", "[0:v:1]hflip[video_out]",
        "-map", "[video_out]", "-map", "0:a:0", "out.mkv",
    ]
    selected = ["-map", "0:v:0", "-map", "0:2", "-map", "0:0"]
    mapped = apply_map_override(cmd, selected, source_streams=streams)
    assert mapped[-7:] == ["-map", "0:v:0", "-map", "[video_out]", "-map", "0:0", "out.mkv"]
