"""Audio sizing honors per-output codec and bitrate overrides."""

import pytest

from bot.utils.target_size import _estimate_audio_bytes


@pytest.mark.parametrize(
    ("options", "expected_bytes"),
    [
        ("-c:a copy -c:a:1 aac -b:a:1 64k", 200_000),
        ("-c:a:0 copy -c:a aac -b:a 64k", 160_000),
        ("-c:a aac -codec:a:1 copy -b:a 64k", 280_000),
        ("-c:a aac -b:a:1 64k -b:a 80k", 200_000),
        ("-c:a aac -b:a 80k -b:a:1 64k", 180_000),
    ],
)
def test_audio_budget_uses_last_matching_option_per_output_track(options, expected_bytes):
    meta = {
        "has_audio": True,
        "audio_streams": [
            {"index": 1, "bit_rate": "96000", "channels": 2},
            {"index": 2, "bit_rate": "160000", "channels": 2},
        ],
    }
    template = f'ffmpeg -i "{{}}" -map 0:v -map 0:a -c:v libx264 {options} "{{}}"'
    assert _estimate_audio_bytes(template, 10.0, meta) == expected_bytes
