"""Exercise Studio options on ordinary isolated FFmpeg argv and synthetic media."""
import json
import shutil
import subprocess

import pytest

from bot.utils.media_studio_pipeline import build_studio_plan
from bot.workers.auto.transcode_encode import _apply_studio_plan_to_command


def _audio_plan():
    return build_studio_plan(
        loudness_profile="voice", channels=2, available_filters=frozenset(),
    )


def test_filter_codec_and_metadata_before_output_with_trailing_global_flag():
    plan = _audio_plan()
    source = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-c:a", "copy", "out.mkv", "-y"]
    cmd, warnings = _apply_studio_plan_to_command(source, plan, "out.mkv")
    assert not warnings
    assert cmd[-2:] == ["out.mkv", "-y"]
    assert cmd[cmd.index("-af") + 1].startswith("loudnorm=")
    assert cmd[-6:-2] == ["-c:a", "aac", "-b:a", "192k"]
    assert source[-4:] == ["-c:a", "copy", "out.mkv", "-y"]


def test_keep_complex_graph_without_conflicting_simple_filters():
    plan = _audio_plan()
    source = ["ffmpeg", "-i", "in.mkv", "-filter_complex", "[0:a]anull[a]", "-map", "[a]", "out.mkv", "-y"]
    cmd, warnings = _apply_studio_plan_to_command(source, plan, "out.mkv")
    assert cmd == source
    assert any("complex filter graph" in warning for warning in warnings)


def test_unknown_output_target_is_left_unchanged():
    source = ["ffmpeg", "-i", "in.mkv", "unrelated.mkv", "-y"]
    cmd, warnings = _apply_studio_plan_to_command(source, _audio_plan(), "out.mkv")
    assert cmd == source
    assert warnings


def test_mixed_explicit_subtitle_map_does_not_invent_bitmap_mov_text():
    plan = build_studio_plan(
        container="mp4", hygiene_tags=True, preserve_subtitles=True,
        subtitle_streams=[{"codec_name": "subrip"}, {"codec_name": "hdmv_pgs_subtitle"}],
        available_filters=frozenset(),
    )
    assert "mov_text" not in plan.subtitle_args
    assert "-sn" not in plan.subtitle_args
    assert any("MKV" in warning for warning in plan.warnings)


def test_subtitle_flags_are_applied_before_output_and_disabled_tracks_untouched():
    plan = build_studio_plan(
        container="mp4", hygiene_tags=True, subtitle_streams=[{"codec_name": "subrip", "tags": {"language": "eng"}}],
        available_filters=frozenset(),
    )
    source = ["ffmpeg", "-i", "in.mkv", "-c:s", "copy", "out.mp4", "-y"]
    cmd, _ = _apply_studio_plan_to_command(source, plan, "out.mp4")
    assert cmd.index("mov_text") < cmd.index("out.mp4")
    disabled, _ = _apply_studio_plan_to_command(
        ["ffmpeg", "-i", "in.mkv", "-sn", "out.mp4", "-y"], plan, "out.mp4",
    )
    assert "mov_text" not in disabled
    assert not any(flag.startswith(("-metadata:s:s:", "-disposition:s:")) for flag in disabled)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_real_ffmpeg_studio_audio_filter_on_copy_preset(tmp_path):
    source = tmp_path / "input.mkv"
    output = tmp_path / "output.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=96x64:rate=10",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1",
        "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(source), "-y",
    ], check=True, capture_output=True, timeout=15)
    original = ["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:v:0",
                "-map", "0:a:0", "-c:v", "mpeg4", "-c:a", "copy", str(output), "-y"]
    cmd, warnings = _apply_studio_plan_to_command(original, _audio_plan(), str(output))
    assert not warnings
    subprocess.run(cmd, check=True, capture_output=True, timeout=20)
    streams = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)],
        text=True, timeout=10,
    ))["streams"]
    assert [s["codec_name"] for s in streams if s["codec_type"] == "audio"] == ["aac"]
    assert any(s["codec_type"] == "video" for s in streams)
    decoded = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(output), "-map", "0:a:0", "-f", "s16le", "-",
    ], timeout=10)
    assert decoded and not any(decoded), "short silent inputs must remain silent"
