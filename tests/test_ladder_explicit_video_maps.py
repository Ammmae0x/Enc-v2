"""Test ladder presets with explicit input and output stream ordinals."""

import pytest

from bot.workers.auto.transcode_ladder import apply_ladder_height_to_cmd


@pytest.mark.parametrize("selector", ["v:1", "V:1"])
def test_ladder_scales_mapped_second_video_selector(selector):
    command = [
        "ffmpeg", "-i", "source.mkv", "-filter_complex",
        f"[0:{selector}]crop=200:160[vout]", "-map", "[vout]", "output.mkv",
    ]
    adjusted = apply_ladder_height_to_cmd(command, 144, video_stream_indices=[0, 2])
    assert adjusted[adjusted.index("-filter_complex") + 1] == f"[0:{selector}]crop=200:160,scale=-2:144[vout]"


@pytest.mark.parametrize("flag", ["-filter:v:0", "-vf:0"])
def test_ladder_preserves_crop_in_indexed_simple_video_filter(flag):
    command = ["ffmpeg", "-i", "source.mkv", flag, "crop=100:200", "output.mkv"]
    adjusted = apply_ladder_height_to_cmd(command, 144)
    assert adjusted[adjusted.index(flag) + 1] == "crop=100:200,scale=-2:144"
    assert "-vf" not in adjusted


def test_ladder_updates_separate_output_filters_without_touching_audio():
    command = [
        "ffmpeg", "-i", "source.mkv",
        "-filter:v:0", "crop=100:200",
        "-filter:v:1", "scale=-2:720",
        "-filter:a:0", "volume=0.5",
        "output.mkv",
    ]
    adjusted = apply_ladder_height_to_cmd(command, 144)
    assert adjusted == [
        "ffmpeg", "-i", "source.mkv",
        "-filter:v:0", "crop=100:200,scale=-2:144",
        "-filter:v:1", "scale=-2:144",
        "-filter:a:0", "volume=0.5",
        "output.mkv",
    ]
