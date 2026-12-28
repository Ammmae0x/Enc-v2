"""Codec aliases retain canonical and restored legacy ETA lookups."""

import pytest

from bot.config import _bot
from bot.utils import history_utils, queue_scheduler


@pytest.mark.parametrize("codec,family", [
    (" LIBX265 ", "hevc"),
    ("h265", "hevc"),
    (" HEVC ", "hevc"),
    ("libx264", "h264"),
    ("AVC", "h264"),
    ("libsvtav1", "av1"),
    ("Libaom-AV1", "av1"),
    ("vp9", "vp9"),
    (123, "123"),
])
def test_speed_alias_preserves_canonical_and_legacy_bucket_precedence(monkeypatch, codec, family):
    raw = str(codec).lower().strip()
    assert history_utils._speed_codec(codec) == family
    rates = {f"{family}:720p": .5, f"mbs/{family}:720p": 5}
    if raw != family:
        rates[f"{raw}:720p"] = 2
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": rates})
    assert history_utils.bucket_seconds(100, 100 << 20, codec, 720) == 50
    assert queue_scheduler.cost({"media_seconds": 100, "size_bytes": 100 << 20,
                                 "codec": codec, "height": 720}) == 50
    assert history_utils.bucket_seconds(None, 100 << 20, codec, 720) == 20
    if raw != family:
        rates.pop(f"{family}:720p")
        assert history_utils.bucket_seconds(100, 100 << 20, codec, 720) == 200


def test_missing_codec_does_not_use_blank_family_bucket(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        ":720p": 90, "mbs/:720p": 1, "balanced:720p": .75,
    }})
    assert history_utils._speed_codec(None) == ""
    assert history_utils.bucket_seconds(100, 100 << 20, None, 720) is None
    assert history_utils.bucket_seconds(100, 100 << 20, None, 720, preset="balanced") == 75
