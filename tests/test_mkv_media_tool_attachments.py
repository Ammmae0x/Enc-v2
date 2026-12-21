"""Copying MKV media retains embedded fonts used by subtitle tracks."""

import shutil
import subprocess
from pathlib import Path

import pytest

from bot.utils import audio_utils, media_profile, sample_utils, track_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["normalize", "trim", "tracks", "tracks_without_subtitles"])
async def test_mkv_tool_keeps_embedded_subtitle_font(tmp_path, operation):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    font = Path(__file__).resolve().parents[1] / "fonts" / "Imprima_Love.ttf"
    assert font.is_file()
    caption = tmp_path / "caption.srt"
    caption.write_text("1\n00:00:00,100 --> 00:00:02,000\nKeep the font.\n", encoding="utf-8")
    original = tmp_path / "original.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:d=3",
            "-f", "lavfi", "-i", "sine=440:duration=3", "-i", str(caption),
            "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:s", "ass",
            "-threads", "1", "-c:v", "libx264", "-c:a", "aac",
            "-attach", str(font), "-metadata:s:t:0", "mimetype=application/x-truetype-font",
            str(original),
        ],
        check=True, timeout=25,
    )
    if operation == "normalize":
        out, _ = await audio_utils.normalize_audio_remux(
            str(original), str(tmp_path / "normalized"), timeout=30,
        )
    elif operation == "trim":
        out = await sample_utils.run_trim_clip(
            str(original), str(tmp_path / "trimmed"), 0, 2.5, out_filename="clip.mkv",
        )
    else:
        out = tmp_path / "tracks.mkv"
        streams = await track_utils.probe_streams(str(original))
        for stream in streams:
            if stream["type"] == "subtitle" and operation == "tracks_without_subtitles":
                stream["selected"] = False
        args = track_utils.build_map_args_from_selection(streams)
        command = track_utils.build_remux_selected_argv(
            str(original), str(out), args,
            keep_subtitle_attachments=any(
                stream["type"] == "subtitle" and stream["selected"] for stream in streams
            ),
        )
        subprocess.run(command, check=True, timeout=25)
    profile = await media_profile.probe_media_profile(out, raise_on_error=True)
    attachments = [s for s in profile["streams"] if s.get("codec_type") == "attachment"]
    if operation == "tracks_without_subtitles":
        assert not profile["subtitle_tracks"] and not attachments
        return
    assert profile["subtitle_tracks"][0]["codec_name"] == "ass"
    assert len(attachments) == 1
    assert attachments[0]["tags"]["filename"] == font.name
