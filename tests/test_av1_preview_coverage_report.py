"""Do not confuse an encoded sample with a fully quality-verified window."""
import pytest

from bot.utils.av1_adaptive_preview import format_av1_adaptive_preview


def _row(offset, status, *, original=True):
    row = {
        "offset": offset,
        "reference_bytes": 1000,
        "candidate_bytes": 900,
        "reference_encode_seconds": 10.0,
        "candidate_encode_seconds": 80.0,
    }
    if status is not None:
        fidelity = {"status": status, "weak_frames": 0}
        if original:
            fidelity["original_detail"] = {"status": status, "weak_frames": 0}
        row["full_quality"] = fidelity
    return row


@pytest.mark.parametrize(("rows", "status", "reason", "expected"), [
    ([_row(24, "full_sample_passed"), _row(7, "full_sample_passed"), _row(40, None)],
     "inconclusive", "preview_deadline", "2/3 passed; 0 rejected; 1 not completed."),
    ([_row(24, "full_sample_passed"), _row(7, "rejected")],
     "rejected", "local_original_detail", "1/3 passed; 1 rejected; 1 not completed."),
    ([_row(offset, "full_sample_passed") for offset in (7, 24, 40)],
     "quality_size_sample_evidence", "quality_size_sample_only", "3/3 passed; 0 rejected; 0 not completed."),
    ([_row(7, "full_sample_passed", original=False)],
     "inconclusive", "full_quality_unavailable", "0/3 passed; 0 rejected; 3 not completed."),
])
def test_quality_first_explicit_full_coverage(rows, status, reason, expected):
    report = {
        "status": status,
        "reason": reason,
        "quality_first": True,
        "full": True,
        "recipe": {"av1_crf": 32.5, "gop": 240, "quality_first_native720": True},
        "findings": rows,
    }
    rendered = format_av1_adaptive_preview(report)
    assert "Full quality coverage: " + expected in rendered
    assert "Measured sample totals" in rendered
    assert "active encoder and preset were not changed" in rendered


def test_non_quality_first_does_not_claim_explicit_quality_coverage():
    report = {"quality_first": False, "findings": [_row(7, None)]}
    assert "Full quality coverage:" not in format_av1_adaptive_preview(report)


@pytest.mark.parametrize("packet_pair,expected", [
    ((800, 700), "1/3 passed; 0 rejected; 2 not completed."),
    ((700, 800), "0/3 passed; 1 rejected; 2 not completed."),
    (None, "0/3 passed; 0 rejected; 3 not completed."),
])
def test_quality_first_packet_coverage_is_separate_from_fidelity(packet_pair, expected):
    row = _row(7, "full_sample_passed")
    if packet_pair:
        row["reference_packet_bytes"], row["candidate_packet_bytes"] = packet_pair
    rendered = format_av1_adaptive_preview({
        "status": "inconclusive", "reason": "sample_packet_unavailable",
        "quality_first": True, "packet_size_required": True, "full": True,
        "recipe": {"av1_crf": 32.5, "gop": 240, "quality_first_native720": True},
        "findings": [row],
    })
    assert "Full quality coverage: 1/3 passed; 0 rejected; 2 not completed." in rendered
    assert "Video packet coverage: " + expected in rendered
    if packet_pair:
        assert "video packet bytes:" in rendered


def test_packet_lines_fit_representative_existing_three_window_telegram_report():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "docs/research"
    trace = json.loads((root / "av1-native720-h264-60fps-high-texture-q40-5-refinement-actual-preview.json").read_text())
    report = next(event["result"] for event in reversed(trace) if event["kind"] == "run_result")
    report["packet_size_required"] = True
    # Simulated bounded size pairs exercise formatting only, not codec evidence.
    assert len(report["findings"]) == 3
    for row in report["findings"]:
        row["reference_packet_bytes"] = max(1, row["reference_bytes"] - 100)
        row["candidate_packet_bytes"] = max(1, row["candidate_bytes"] - 100)
    rendered = format_av1_adaptive_preview(report)
    assert len(rendered) < 4096
    assert "Video packet coverage:" in rendered
    assert rendered.count("video packet bytes:") == 3
