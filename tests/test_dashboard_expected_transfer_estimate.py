"""Expected Telegram sizes make progress informative, never claim false completion."""

from bot.web import api, progress


def test_owned_estimates_of_progress_and_eta(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    slot = progress.TransferSlot()
    slot.expected_bytes = 800
    progress.transfer("prefetch", "synthetic.part", 128, 0, speed=20, slot=slot)
    row = progress.latest("prefetch", slot=slot)
    assert row["progress"] == 16.0 and row["eta"] == 33
    assert row["progress_estimated"] is True
    assert row["total_bytes"] == 800
    progress.transfer("prefetch", "synthetic.part", 800, 0, speed=20, slot=slot)
    row = progress.latest("prefetch", slot=slot)
    assert row["progress"] == 99.9 and row["eta"] is None
    assert row["progress_estimated"] is True
    progress.transfer("prefetch", "synthetic.part", 810, 0, speed=20, slot=slot)
    row = progress.latest("prefetch", slot=slot)
    assert row["progress"] is None and row["total_bytes"] is None
    assert not row.get("progress_estimated")
    assert not api._compatible_expected_bytes(row, 800)
    progress.transfer("prefetch", "synthetic.part", 810, 820, speed=20, slot=slot)
    row = progress.latest("prefetch", slot=slot)
    assert row["total_bytes"] == 820 and row["progress"] == 98.8
    assert "progress_estimated" not in row
    progress.transfer("prefetch", "synthetic.part", 820, 820, speed=20, slot=slot)
    assert progress.latest("prefetch", slot=slot)["progress"] == 100


def test_waiting_fallback_and_mismatched_sample():
    assert api._compatible_expected_bytes({}, 800)
    assert api._compatible_expected_bytes({"current_bytes": 100}, 800)
    assert not api._compatible_expected_bytes({"current_bytes": 810}, 800)
    assert not api._compatible_expected_bytes({"current_bytes": "4"}, 800)
    assert not api._compatible_expected_bytes({}, True)
