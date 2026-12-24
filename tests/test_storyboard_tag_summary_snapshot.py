"""Keep history tag summaries coherent and bounded in backend work."""
from bot.utils import storyboard


def test_tag_summary_hydrates_once_per_snapshot(monkeypatch):
    calls = []

    def hydrate():
        calls.append(1)
        return True

    monkeypatch.setattr(storyboard, "_ensure_loaded_locked", hydrate)
    monkeypatch.setattr(storyboard, "_manual_tags", {"one": ["#keep", "#huge-saving"]})
    records = [{"history_id": "one", "saved_pct": 60}] * 1000
    assert storyboard.tag_summary(records) == {"#huge-saving": 1000, "#keep": 1000}
    assert len(calls) == 1


def test_tag_summary_uses_one_manual_snapshot(monkeypatch):
    monkeypatch.setattr(storyboard, "_ensure_loaded_locked", lambda: True)
    monkeypatch.setattr(storyboard, "_manual_tags", {"one": ["#old"]})
    original = storyboard.compute_auto_tags

    def compute(record):
        storyboard._manual_tags["one"] = ["#new"]
        return original(record)

    monkeypatch.setattr(storyboard, "compute_auto_tags", compute)
    assert storyboard.tag_summary([{"history_id": "one"}] * 2) == {"#old": 2}
    assert storyboard.tags_for_record("one", {}) == ["#new"]
