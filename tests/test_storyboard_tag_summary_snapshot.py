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


def test_automatic_only_tags_do_not_compute_history_identity(monkeypatch):
    from bot.web import media

    monkeypatch.setattr(storyboard, "_ensure_loaded_locked", lambda: True)
    monkeypatch.setattr(storyboard, "_manual_tags", {})

    def unexpected(_record):
        raise AssertionError("automatic tags do not use history identity")

    monkeypatch.setattr(media, "history_id", unexpected)
    rows = [{"saved_pct": 60, "height": 2160},
            {"saved_pct": 60, "history_id": "already-known"}, None]
    assert storyboard.tag_summary(rows) == {"#huge-saving": 2, "#4k": 1}


def test_manual_tags_still_match_synthesized_ids_and_deduplicate(monkeypatch):
    from bot.web import media

    row = {"output_chat": 123, "output_msg": 7, "timestamp": 1700000000,
           "saved_pct": 60}
    key = media.history_id(row)
    monkeypatch.setattr(storyboard, "_ensure_loaded_locked", lambda: True)
    monkeypatch.setattr(storyboard, "_manual_tags", {key: ["#keep", "#huge-saving"]})
    assert storyboard.tag_summary([row, {"history_id": key, "saved_pct": 60}]) == {
        "#huge-saving": 2, "#keep": 2,
    }
