"""Text watermarks should follow probed stream indices in a filter graph."""

from bot.utils import watermark_utils


def test_text_watermark_finds_audio_first_numeric_video_pad(monkeypatch):
    monkeypatch.setattr(watermark_utils, "_find_font_file", lambda _text: None)
    cmd = ["ffmpeg", "-i", "audio-first.mkv", "-filter_complex", "[0:1]null[clip]",
           "-map", "[clip]", "-c:v", "libx264", "output.mkv"]
    result, note = watermark_utils.apply_watermark_to_ffmpeg_cmd(
        cmd, {"mode": "text", "text": "Dot"},
        profile={"video_streams": [{"index": 1}]},
    )
    assert note
    graph = result[result.index("-filter_complex") + 1]
    assert graph.startswith("[0:1]drawtext=")
    assert "null[clip]" in graph
    assert result[result.index("-map") + 1] == "[clip]"


def test_unsupported_graph_does_not_claim_that_a_watermark_was_applied(monkeypatch):
    monkeypatch.setattr(watermark_utils, "_find_font_file", lambda _text: None)
    cmd = ["ffmpeg", "-i", "one.mkv", "-i", "two.mkv", "-filter_complex", "[1:v:0]null[clip]",
           "-map", "[clip]", "-c:v", "libx264", "output.mkv"]
    result, note = watermark_utils.apply_watermark_to_ffmpeg_cmd(
        cmd, {"mode": "text", "text": "Dot"},
        profile={"video_streams": [{"index": 0}]},
    )
    assert result == cmd
    assert note is None
