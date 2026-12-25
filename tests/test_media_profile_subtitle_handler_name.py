"""MOV/MP4 subtitle labels should survive normalized track metadata."""

from bot.utils.media_profile import parse_ffprobe_payload


def test_named_subtitle_handler_fills_only_missing_subtitle_titles():
    payload = {
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 320, "height": 180},
            {"codec_type": "audio", "codec_name": "aac", "tags": {"handler_name": "SoundHandler"}},
            {"codec_type": "subtitle", "codec_name": "mov_text",
             "tags": {"language": "eng", "handler_name": "Auto-Sub (EN)"}},
            {"codec_type": "subtitle", "codec_name": "mov_text",
             "tags": {"language": "fra", "HANDLER_NAME": "French captions"}},
            {"codec_type": "subtitle", "codec_name": "mov_text",
             "tags": {"title": "Explicit title", "handler_name": "Other"}},
            {"codec_type": "subtitle", "codec_name": "mov_text",
             "tags": {"handler_name": "SubtitleHandler"}},
        ],
        "format": {"duration": "5"},
    }
    profile = parse_ffprobe_payload(payload, "neutral.mp4")
    assert [track["title"] for track in profile["subtitle_tracks"]] == [
        "Auto-Sub (EN)", "French captions", "Explicit title", "",
    ]
    assert profile["audio_tracks"][0]["title"] == ""
    assert profile["subtitle_streams"][0]["tags"]["handler_name"] == "Auto-Sub (EN)"


async def test_actual_mp4_inspection_retains_subtitle_label(tmp_path):
    import shutil
    import subprocess

    import pytest

    from bot.utils import media_profile

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    srt = tmp_path / "neutral.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:00,800\nNeutral cue.\n", encoding="utf-8")
    output = tmp_path / "neutral.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=160x96:r=10:d=1",
        "-i", str(srt), "-map", "0:v", "-map", "1:0", "-c:v", "libx264",
        "-threads", "1", "-c:s", "mov_text", "-metadata:s:s:0", "language=eng",
        "-metadata:s:s:0", "handler_name=Auto-Sub (EN)", str(output),
    ], check=True, timeout=20)
    profile = await media_profile.probe_media_profile(str(output), raise_on_error=True)
    assert profile["subtitle_tracks"][0]["title"] == "Auto-Sub (EN)"
    assert profile["subtitle_tracks"][0]["language"] == "eng"
