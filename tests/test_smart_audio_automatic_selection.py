"""Smart audio decisions should describe FFmpeg's actual implicit audio track."""
import json
import shutil
import subprocess

import pytest

from bot.utils.audio_utils import _resolve_mapped_audio_streams, apply_smart_audio_policy


def _profile(first_codec="aac", second_codec="pcm_s16le", default=None):
    return {"audio_streams": [
        {"index": 1, "codec_name": first_codec, "channels": 1, "bit_rate": 96_000,
         "disposition": {"default": int(default == 0)}},
        {"index": 2, "codec_name": second_codec, "channels": 2, "bit_rate": 96_000,
         "disposition": {"default": int(default == 1)}},
    ]}


@pytest.mark.parametrize("default,selected", [(None, 2), (0, 1), (1, 2)])
def test_policy_uses_implicit_track_default_then_channels(default, selected):
    profile = _profile(default=default)
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "out.mkv"]
    assert [s["index"] for s in _resolve_mapped_audio_streams(cmd, profile)] == [selected]
    revised, note = apply_smart_audio_policy(cmd, profile, policy="copy_compact")
    assert revised[revised.index("-c:a") + 1] == ("copy" if selected == 1 else "aac")
    assert bool(note) == (selected == 1)


def test_implicit_compact_secondary_track_avoids_reencode():
    profile = _profile("pcm_s16le", "aac")
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "out.mkv"]
    revised, note = apply_smart_audio_policy(cmd, profile, policy="copy_compact")
    assert note and revised[revised.index("-c:a") + 1] == "copy"
    # Explicit audio mapping still wins over default/channel heuristics.
    explicit = cmd[:3] + ["-map", "0:v", "-map", "0:a:0"] + cmd[3:]
    assert apply_smart_audio_policy(explicit, profile, policy="copy_compact") == (explicit, None)


@pytest.mark.parametrize("first_codec,second_codec,default,selected,copy_audio", [
    ("aac", "pcm_s16le", None, 2, False),
    ("aac", "pcm_s16le", 0, 1, True),
    ("pcm_s16le", "aac", 1, 2, True),
])
def test_actual_local_ffmpeg_selected_track_and_policy(tmp_path, first_codec, second_codec, default, selected, copy_audio):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")
    src = tmp_path / "source.mkv"
    dst = tmp_path / "out.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1",
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx264", "-threads", "1",
        "-c:a:0", first_codec, "-c:a:1", second_codec,
        "-metadata:s:a:0", "title=Track one", "-metadata:s:a:1", "title=Track two",
        "-disposition:a:0", "default" if default == 0 else "0",
        "-disposition:a:1", "default" if default == 1 else "0", str(src),
    ], check=True, timeout=30)

    def audio_streams(path):
        return json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "a", "-show_streams",
            "-of", "json", str(path),
        ], text=True, timeout=20))["streams"]

    streams = audio_streams(src)
    # Matroska can omit stream bitrate; this silent fixture's compact AAC
    # track is represented with an explicit nominal policy measurement.
    for stream in streams:
        if stream["codec_name"] == "aac":
            stream["bit_rate"] = 96_000
    cmd = ["ffmpeg", "-v", "error", "-i", str(src), "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", str(dst)]
    profile = {"audio_streams": streams}
    revised, note = apply_smart_audio_policy(cmd, profile, policy="copy_compact")
    assert bool(note) is copy_audio
    assert revised[revised.index("-c:a") + 1] == ("copy" if copy_audio else "aac")
    subprocess.run(revised, check=True, timeout=30)
    outputs = audio_streams(dst)
    assert len(outputs) == 1 and outputs[0]["channels"] == selected
    assert outputs[0]["tags"]["title"] == ("Track one" if selected == 1 else "Track two")
    assert outputs[0]["codec_name"] == "aac"


def test_legacy_mode_uses_same_implicit_selection():
    from bot.utils.audio_utils import optimize_audio_args

    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "out.mkv"]
    streams = _profile("pcm_s16le", "aac")["audio_streams"]
    revised, note = optimize_audio_args(cmd, streams, mode="auto")
    assert note and revised[revised.index("-c:a") + 1] == "copy"
    streams = _profile(default=0)["audio_streams"]
    revised, note = optimize_audio_args(cmd, streams, mode="auto")
    assert note and revised[revised.index("-c:a") + 1] == "copy"


@pytest.mark.parametrize("extra", [
    ["-discard:a:0", "all"], ["-filter_complex", "[0:v]null"], ["-i", "other.mkv"],
])
def test_ambiguous_implicit_commands_keep_existing_resolution(extra):
    cmd = ["ffmpeg", "-i", "in.mkv", *extra, "-c:v", "copy", "-c:a", "aac", "out.mkv"]
    assert [s["index"] for s in _resolve_mapped_audio_streams(cmd, _profile())] == [1]
