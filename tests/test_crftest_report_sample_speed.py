"""Expose measured encode-only sample speed without inventing an ETA."""
import pytest

from bot.utils.sample_utils import format_crftest_report


def report(*rows, duration=10.0):
    return {
        "vcodec": "libsvtav1", "preset": "9", "segments": [(0, duration)],
        "sample_duration": duration, "source_duration": 90.0, "source_size": 10000000,
        "results": [
            {"crf": 36 + 2 * i, "sample_bytes": 100000, "projected_bytes": 900000,
             "est_bitrate_kbps": 80.0, "pct_vs_source": -91.0, **row}
            for i, row in enumerate(rows)
        ],
    }


def test_report_shows_actual_sample_encode_time_and_realtime_speed():
    text = format_crftest_report(report({"elapsed_s": 5.0}, {"elapsed_s": 12.5}), "neutral.mkv")
    assert "Sample encode speed" in text
    assert "CRF 36: 5.0s · 2.00x" in text
    assert "CRF 38: 12.5s · 0.80x" in text
    assert "excludes sample preparation" in text
    assert "not a full-job ETA" in text


@pytest.mark.parametrize("bad", [None, 0, -1, float("nan"), float("inf"), True, "5"])
def test_invalid_or_missing_measurement_does_not_show_misleading_speed(bad):
    text = format_crftest_report(report({}, {"elapsed_s": bad}), "neutral.mkv")
    assert "Sample encode speed" not in text


def test_mixed_old_and_new_measurements_only_display_verified_rows():
    text = format_crftest_report(report({}, {"elapsed_s": 4.0}), "neutral.mkv")
    assert "CRF 36:" not in text
    assert "CRF 38: 4.0s · 2.50x" in text


def test_svt_speed_report_warns_about_tighter_sample_resources():
    result = report({'elapsed_s': 5.0})
    assert 'AV1 samples may use tighter resource limits' in format_crftest_report(result, 'neutral.mkv')
    result['vcodec'] = 'libx265'
    assert 'AV1 samples' not in format_crftest_report(result, 'neutral.mkv')
