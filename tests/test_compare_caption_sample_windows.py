import pytest

from bot.utils.compare_utils import (
    compute_compare_timestamps,
    format_compare_caption_html,
)


@pytest.mark.parametrize(
    ("duration", "clip_seconds", "label"),
    [(2, 4, "1×2s"), (10, 4, "3×2.857s"), (25, 4, "3×4s"), (25, 2.5, "3×2.5s")],
)
def test_compare_caption_reports_actual_sample_windows(duration, clip_seconds, label):
    windows = compute_compare_timestamps(duration, clip_seconds=clip_seconds)
    clips = [
        {"pct": pct, "duration_s": length, "ssim": 1.0, "psnr": 40.0}
        for _, length, pct in windows
    ]
    caption = format_compare_caption_html({"metrics": {"clips": clips}})
    assert f"Samples ({label}):" in caption


def test_compare_caption_does_not_guess_missing_sample_durations():
    caption = format_compare_caption_html({"metrics": {"clips": [{"pct": 50}]}})
    assert "Samples:" in caption
    assert "3×4s" not in caption
