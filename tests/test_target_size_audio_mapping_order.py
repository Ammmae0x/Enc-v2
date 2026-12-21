"""The target size budget follows the audio tracks actually ordered by FFmpeg."""

import pytest

from bot.utils.target_size import _estimate_audio_bytes


@pytest.mark.parametrize(
    ("mapping", "expected_bytes"),
    [
        ("-map 0:a -map -0:a:0 -map 0:1", 320_000),
        ("-map 0:a:0 -map 0:a:0", 240_000),
        ("-map 0:a -map -0:a -map 0:a:1", 200_000),
        ("-map 0:a:1 -map 0:a", 520_000),
        ("-map 0:a -map -0:1", 200_000),
        ("-map 0:a:1 -map -0:a:1", 0),
    ],
)
def test_target_size_accounts_for_audio_maps_in_order(mapping, expected_bytes):
    meta = {
        "has_audio": True,
        "audio_streams": [
            {"index": 1, "bit_rate": "96000", "channels": 2},
            {"index": 2, "bit_rate": "160000", "channels": 2},
        ],
    }
    template = f'ffmpeg -i "{{}}" -map 0:v {mapping} -c:v libx264 -c:a copy "{{}}"'
    assert _estimate_audio_bytes(template, 10.0, meta) == expected_bytes


def test_target_size_applies_output_bitrate_override_to_first_mapped_audio():
    meta = {
        "has_audio": True,
        "audio_streams": [{"index": 1, "channels": 2}, {"index": 2, "channels": 6}],
    }
    template = 'ffmpeg -i "{}" -map 0:v -map 0:a -map -0:a:0 -map 0:a:0 -b:a:0 64k "{}"'
    # First output is the multichannel track (64 kb/s); second is stereo (128 kb/s).
    assert _estimate_audio_bytes(template, 10.0, meta) == 240_000
