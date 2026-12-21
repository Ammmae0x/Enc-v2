import pytest

from bot.utils.caption_template import build_caption_context, render_caption_template
from bot.utils.media_profile import parse_ffprobe_payload


@pytest.mark.parametrize(
    ("width", "height", "rotation", "expected"),
    [
        (720, 1280, 0, "720p"),
        (1080, 1920, 0, "1080p"),
        (1440, 2560, 0, "1440p"),
        (1920, 1080, 90, "1080p"),
        (1920, 800, 0, "1080p"),
        (3840, 2160, 0, "2160p"),
    ],
)
def test_caption_resolution_accounts_for_portrait_orientation(width, height, rotation, expected):
    profile = parse_ffprobe_payload(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": width,
                    "height": height,
                    "side_data_list": [{"rotation": rotation}],
                }
            ]
        },
        "Clip.mp4",
    )
    if rotation:
        assert (profile["width"], profile["height"]) == (height, width)
    ctx = build_caption_context(filename="Clip.mp4", out_profile=profile)
    assert render_caption_template("{res} · {vcodec}", ctx) == f"{expected} · H.264"
