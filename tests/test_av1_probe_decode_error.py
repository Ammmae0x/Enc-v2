"""An AV1 decoder error may coexist with successful ffprobe metadata."""
import json
from unittest.mock import AsyncMock

import pytest

from bot.utils import media_profile, os_utils, quality_utils


_BAD = (
    "[libdav1d @ 0x1234] zero_bit out of range: 1, but must be in [0,0].\n"
    "[libdav1d @ 0x1234] Failed to parse temporal unit.\n"
    "private-input-marker"
)


def _payload(codec):
    return {
        "format": {"format_name": "mov,mp4", "duration": "2.0"},
        "streams": [{
            "index": 0, "codec_type": "video", "codec_name": codec,
            "width": 320, "height": 240, "duration": "2.0",
            "nb_frames": "60", "r_frame_rate": "30/1", "avg_frame_rate": "30/1",
            "disposition": {"attached_pic": 0},
        }],
    }


@pytest.mark.parametrize(("codec", "stderr", "bad"), [
    ("av1", _BAD, True),
    ("av1", "[libaom-av1 @ 0x4567] Invalid repeated frame header OBU.", True),
    ("av1", "[av1 @ 0x1234] Failed to parse temporal unit.", True),
    ("av1", "", False),
    ("av1", "Unrelated metadata diagnostic", False),
    ("av1", "tag: Failed to parse temporal unit", False),
    ("h264", _BAD, False),
])
@pytest.mark.asyncio
async def test_output_probe_retains_only_fixed_av1_error(codec, stderr, bad):
    # Return code zero and seemingly valid metadata are not proof of
    # decodable AV1. Keep source metadata available to other callers.
    shell = AsyncMock(return_value=(None, json.dumps(_payload(codec)), stderr))
    p = await media_profile._probe_media_uncached("neutral.mp4", shell, 5, True)
    assert p["vcodec"] == codec
    assert p["has_video"] and p["duration"] == 2.0
    assert (p.get("av1_decode_error") is True) == bad
    assert "private-input-marker" not in json.dumps(p)
    shell.assert_awaited_once()


@pytest.mark.parametrize("bad", [True, False])
@pytest.mark.asyncio
async def test_output_validation_rejects_corrupt_av1_even_with_frame_metadata(
    tmp_path, monkeypatch, bad
):
    output = tmp_path / "neutral.mp4"
    output.write_bytes(b"x" * 4096)
    p = media_profile.parse_ffprobe_payload(_payload("av1"), str(output))
    if bad:
        p["av1_decode_error"] = True
    fake_probe = AsyncMock(return_value=p)
    monkeypatch.setattr(media_profile, "probe_media_profile", fake_probe)
    monkeypatch.setattr(quality_utils, "probe_media_profile", fake_probe)
    plain = await os_utils.validate_output_file(output, input_duration=2)
    contract = await os_utils.validate_output_file(
        output, input_duration=2, contract={"need_audio": False}
    )
    assert plain[0] is (not bad)
    assert contract[0] is (not bad)
    if bad:
        assert plain[1] == contract[1] == "Invalid AV1 bitstream reported by output probe"
    else:
        assert plain[1] is None and contract[1] is None
