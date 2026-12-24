"""Skip expensive probes only when 3-point consensus is already impossible."""
import random
from unittest.mock import AsyncMock

import pytest

from bot.utils import video_filters as vf


@pytest.mark.parametrize("samples,width,height,expected_calls", [
    ([(3840, 2160, 0, 0)] * 3, 3840, 2160, 1),
    ([(1920, 1072, 0, 4)] * 3, 1920, 1080, 1),
    ([(1920, 800, 0, 140), (1920, 1000, 0, 40), (1920, 800, 0, 140)], 1920, 1080, 2),
    ([(1920, 800, 0, 140), (1920, 802, 0, 139), (1920, 800, 0, 140)], 1920, 1080, 3),
    ([(160, 160, 0, 0), (156, 156, 2, 2), (156, 156, 2, 2)], 160, 160, 3),
])
async def test_autocrop_preserves_result_with_minimal_required_probes(monkeypatch, tmp_path, samples, width, height, expected_calls):
    source = tmp_path / "source.mkv"
    source.touch()
    probe = AsyncMock(side_effect=samples)
    monkeypatch.setattr(vf, "_probe_crop_at_timestamp", probe)
    result = await vf.detect_consensus_crop(str(source), 100, width=width, height=height)
    assert result == vf.compute_consensus_crop(samples, src_width=width, src_height=height)
    assert probe.await_count == expected_calls


def test_no_crop_early_rejection_is_conservative_across_sizes_and_jitter():
    rng = random.Random(245)
    for width, height in [(128, 128), (160, 160), (641, 365), (1920, 1080), (2160, 3840)]:
        for _ in range(500):
            first = (rng.randrange(width - min(width - 1, 40), width + 5),
                     rng.randrange(height - min(height - 1, 40), height + 5), rng.randrange(0, 10), rng.randrange(0, 10))
            if not vf._crop_cannot_reach_minimum(first, width, height):
                continue
            samples = [first] + [tuple(max(0, value + rng.randrange(-4, 5)) for value in first) for _ in range(2)]
            assert vf.compute_consensus_crop(samples, src_width=width, src_height=height) is None
