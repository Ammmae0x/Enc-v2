"""Low-quality retry diagnostics must not change the retry policy."""
import logging
from unittest.mock import AsyncMock

import pytest

from bot.utils import quality_utils


@pytest.mark.parametrize(
    ("cmd", "settings", "prior", "reason"),
    [
        (["ffmpeg", "-crf", "26", "out.mkv"], {"auto_quality_retry": False}, {}, "disabled"),
        (["ffmpeg", "-crf", "26", "out.mkv"], {}, {"quality_retry_skipped": "private-skip-detail"}, "preflight"),
        ("ffmpeg -crf 26 out.mkv", {}, {}, "unsupported_command"),
        (["ffmpeg", "-crf", "26", "other.mkv"], {}, {}, "unsupported_command"),
        (["ffmpeg", "-pass", "2", "-crf", "26", "out.mkv"], {}, {}, "fixed_rate_control"),
        (["ffmpeg", "-b:v", "1M", "out.mkv"], {}, {}, "fixed_rate_control"),
        (["ffmpeg", "out.mkv"], {}, {}, "unsupported_rate_control"),
        (["ffmpeg", "-crf", "26", "-qp", "20", "out.mkv"], {}, {}, "unsupported_rate_control"),
        (["ffmpeg", "-crf", "26", "out.mkv"], {}, {"quality_attempts": 1}, "retry_budget_exhausted"),
        (["ffmpeg", "-crf", "18", "out.mkv"], {}, {}, "no_lower_crf"),
    ],
)
async def test_low_ssim_skip_explains_existing_policy(monkeypatch, caplog, cmd, settings, prior, reason):
    metrics = AsyncMock(return_value={"ssim": 0.9296, "psnr": 32})
    monkeypatch.setattr(quality_utils, "metrics", metrics)
    execute = AsyncMock()
    info = dict(prior)
    config = {"quality_ssim_threshold": 0.95, "auto_quality_retry": True, **settings}
    with caplog.at_level(logging.INFO, logger=quality_utils.LOG.name):
        await quality_utils.measure_and_retry("source.mkv", "out.mkv", 10, info, config, cmd, execute)
    assert info == {**prior, "ssim": 0.9296, "psnr": 32}
    assert metrics.await_count == 1
    execute.assert_not_awaited()
    assert f"[quality_retry] skipped | reason={reason}" in caplog.messages
    assert "private-skip-detail" not in caplog.text


async def test_quality_admission_decline_reports_reason_without_counting_retry(monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(quality_utils, "metrics", AsyncMock(return_value={"ssim": 0.9296, "psnr": 32}))
    execute = AsyncMock(return_value=False)
    out = str(tmp_path / "out.mkv")
    info = {}
    config = {"quality_ssim_threshold": 0.95, "auto_quality_retry": True}
    cmd = ["ffmpeg", "-crf", "26", out]
    with caplog.at_level(logging.INFO, logger=quality_utils.LOG.name):
        await quality_utils.measure_and_retry("source.mkv", out, 10, info, config, cmd, execute)
    execute.assert_awaited_once()
    assert info == {"ssim": 0.9296, "psnr": 32, "quality_retry_skipped": "admission"}
    assert "[quality_retry] skipped | reason=admission" in caplog.messages
    assert not list(tmp_path.iterdir())


async def test_good_ssim_has_no_retry_skip_log(monkeypatch, caplog):
    monkeypatch.setattr(quality_utils, "metrics", AsyncMock(return_value={"ssim": 0.97, "psnr": 35}))
    execute = AsyncMock()
    with caplog.at_level(logging.INFO, logger=quality_utils.LOG.name):
        await quality_utils.measure_and_retry(
            "source.mkv", "out.mkv", 10, {}, {"quality_ssim_threshold": 0.95, "auto_quality_retry": True},
            ["ffmpeg", "-crf", "26", "out.mkv"], execute,
        )
    execute.assert_not_awaited()
    assert not any("[quality_retry] skipped" in message for message in caplog.messages)
