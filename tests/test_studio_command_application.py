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


def test_known_mapping_reorders_track_metadata_and_excludes_unselected_bitmap():
    from bot.workers.auto.transcode_encode import _studio_selected_track_metadata

    profile = {
        "audio_streams": [
            {"index": 1, "channels": 2, "tags": {"language": "eng"}},
            {"index": 2, "channels": 6, "tags": {"language": "jpn"}},
        ],
        "subtitle_streams": [
            {"index": 3, "codec_name": "hdmv_pgs_subtitle"},
            {"index": 4, "codec_name": "subrip", "tags": {"language": "eng"}},
        ],
    }
    cmd = ["ffmpeg", "-i", "input.mkv", "-map", "0:v:0", "-map", "0:2",
           "-map", "0:a:0", "-map", "0:s?", "-map", "-0:3", "output.mp4", "-y"]
    audio, subs, preserve, warnings = _studio_selected_track_metadata(cmd, "output.mp4", profile)
    assert [a["index"] for a in audio] == [2, 1]
    assert [s["index"] for s in subs] == [4]
    assert preserve and not warnings
    plan = build_studio_plan(
        container="mp4", audio_streams=audio, subtitle_streams=subs,
        hygiene_tags=True, preserve_subtitles=preserve, available_filters=frozenset(),
    )
    assert plan.subtitle_args == ["-c:s", "mov_text"]
    assert plan.metadata_args[:4] == ["-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=eng"]


def test_unknown_or_automatic_multitrack_mapping_does_not_guess_labels():
    from bot.workers.auto.transcode_encode import _studio_selected_track_metadata
    profile = {
        "audio_streams": [{"index": 1}, {"index": 2}],
        "subtitle_streams": [{"index": 3}, {"index": 4}],
    }
    for argv in (
        ["ffmpeg", "-i", "input.mkv", "output.mkv", "-y"],
        ["ffmpeg", "-i", "input.mkv", "-map", "[external]", "output.mkv", "-y"],
    ):
        audio, subs, _, _ = _studio_selected_track_metadata(argv, "output.mkv", profile)
        assert audio is None and subs is None


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_real_selected_second_audio_keeps_correct_language_and_text_subtitle(tmp_path):
    from bot.workers.auto.transcode_encode import _studio_selected_track_metadata

    source, output = tmp_path / "input.mkv", tmp_path / "output.mp4"
    sub = tmp_path / "caption.srt"
    sub.write_text("1\n00:00:00,000 --> 00:00:00,900\nSynthetic test\n", encoding="utf-8")
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=96x64:rate=10",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-i", str(sub), "-t", "1",
        "-map", "0:v:0", "-map", "1:a:0", "-map", "1:a:0", "-map", "2:s:0",
        "-c:v", "mpeg4", "-c:a", "aac", "-c:s", "srt",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn",
        "-metadata:s:s:0", "language=eng", str(source), "-y",
    ], check=True, capture_output=True, timeout=15)
    streams = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)], text=True, timeout=10,
    ))["streams"]
    profile = {
        "audio_streams": [s for s in streams if s["codec_type"] == "audio"],
        "subtitle_streams": [s for s in streams if s["codec_type"] == "subtitle"],
    }
    original = ["ffmpeg", "-v", "error", "-i", str(source), "-map", "0:v:0",
                "-map", "0:2", "-map", "0:3", "-c:v", "mpeg4", "-c:a", "aac", str(output), "-y"]
    audio, subs, preserve, _ = _studio_selected_track_metadata(original, str(output), profile)
    plan = build_studio_plan(
        container="mp4", audio_streams=audio, subtitle_streams=subs,
        hygiene_tags=True, preserve_subtitles=preserve, available_filters=frozenset(),
    )
    cmd, _ = _apply_studio_plan_to_command(original, plan, str(output))
    subprocess.run(cmd, check=True, capture_output=True, timeout=20)
    final = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)], text=True, timeout=10,
    ))["streams"]
    assert [s["tags"]["language"] for s in final if s["codec_type"] == "audio"] == ["jpn"]
    assert [s["codec_name"] for s in final if s["codec_type"] == "subtitle"] == ["mov_text"]


def test_media_output_policy_includes_active_processing_not_reporting():
    from bot.utils.intel_settings import DEFAULTS, media_output_policy
    settings = dict(DEFAULTS)
    settings["wrapped_report_enabled"] = True
    assert media_output_policy(settings) == {}
    settings["studio_loudness_profile"] = "voice"
    first = media_output_policy(settings)
    assert first["studio_loudness_profile"] == "voice"
    settings["studio_loudness_profile"] = "cinema"
    assert media_output_policy(settings) != first
    settings["studio_loudness_profile"] = "passthrough"
    settings["adaptive_per_title_mode"] = "auto"
    assert media_output_policy(settings)["adaptive_per_title_mode"] == "auto"
    settings["adaptive_per_title_mode"] = "off"
    settings["workflow_engine_enabled"] = True
    assert media_output_policy(settings)["workflow_engine_enabled"] is True
