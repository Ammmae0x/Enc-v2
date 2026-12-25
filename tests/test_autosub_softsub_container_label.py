"""Real neutral mux checks for container-specific generated-subtitle metadata."""
import json
import shutil
import subprocess

import pytest

from bot.utils.autosub_utils import build_softsub_mux_args, softsub_output_tag_status


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, timeout=20).stdout


@pytest.mark.parametrize("extension,codec,tag", [
    ("mkv", "subrip", "title"),
    ("mp4", "mov_text", "handler_name"),
])
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_soft_subtitle_label_survives_actual_container_mux(tmp_path, extension, codec, tag):
    original = tmp_path / "original.srt"
    original.write_text("1\n00:00:00,100 --> 00:00:01,000\nOriginal neutral cue.\n", encoding="utf-8")
    generated = tmp_path / "generated.srt"
    generated.write_text("1\n00:00:00,200 --> 00:00:01,500\nGenerated neutral cue.\n", encoding="utf-8")
    src = str(tmp_path / "source.mp4")
    dst = str(tmp_path / f"result.{extension}")
    run(
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=blue:size=160x96:rate=10",
        "-i", str(original),
        "-t", "2", "-map", "0:v:0", "-map", "1:0",
        "-c:v", "libx264", "-threads", "1", "-c:s", "mov_text",
        "-metadata:s:s:0", "language=fra", "-metadata:s:s:0", "handler_name=Original",
        "-y", src,
    )
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", src,
        "-map", "0:v:0", "-map", "0:s:0",
        "-c:v", "copy", "-c:a", "copy", "-y", dst,
    ]
    mux = build_softsub_mux_args(cmd, str(generated), dst, src_profile={"subtitle_streams": [{}]})
    run(*mux)
    probe = json.loads(run(
        "ffprobe", "-v", "error", "-select_streams", "s",
        "-show_entries", "stream=codec_name:stream_tags=language,title,handler_name",
        "-of", "json", dst,
    ))
    assert len(probe["streams"]) == 2
    first, last = probe["streams"]
    assert first["tags"]["language"] == "fra"
    if extension == "mp4":
        assert first["tags"]["handler_name"] == "Original"
    assert last["codec_name"] == codec
    assert last["tags"]["language"] == "eng"
    assert last["tags"][tag] == "Auto-Sub (EN)"
    for idx, expected in enumerate((original, generated)):
        srt = run("ffmpeg", "-hide_banner", "-loglevel", "error", "-i", dst,
                  "-map", f"0:s:{idx}", "-f", "srt", "-").decode().strip()
        assert srt == expected.read_text(encoding="utf-8").strip()

    def video_hash(path):
        return run("ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path,
                   "-map", "0:v:0", "-c", "copy", "-f", "hash", "-hash", "sha256", "-")

    assert video_hash(src) == video_hash(dst)

    full_profile = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json", dst))
    assert softsub_output_tag_status(full_profile) == "matching_track_present"
