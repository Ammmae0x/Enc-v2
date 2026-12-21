"""Legacy pass values must not stall resume or pretend an encode pass finished."""

import json

from bot.utils import journal_utils as journal


def test_unknown_saved_pass_reuses_only_the_download_and_accepts_a_new_checkpoint(tmp_path):
    store = str(tmp_path / "journal.json")
    source, output = tmp_path / "src.mkv", tmp_path / "previous.mkv"
    source.write_bytes(b"source fixture")
    output.write_bytes(b"encoded fixture")
    original = journal.record_checkpoint(
        "demo", "ENCODED", dl_path=str(source), out_path=str(output), path=store,
    )
    original["pass_index"] = "unknown"
    with open(store, "w", encoding="utf-8") as file:
        json.dump({"demo": original}, file)

    restored = journal.load_valid_checkpoint("demo", path=store)
    assert restored["stage"] == "DOWNLOADED"
    assert restored["dl_path"] == str(source)
    assert "out_path" not in restored
    fresh = journal.record_checkpoint("demo", "DOWNLOADED", dl_path=str(source), path=store)
    assert fresh["pass_index"] == 0
    assert "out_path" not in fresh


def test_completed_passes_require_actual_nonnegative_integers(tmp_path):
    store = str(tmp_path / "journal.json")
    with open(store, "w", encoding="utf-8") as file:
        json.dump({"demo": {"completed_passes": [False, 1.8, "2", 3.0, -1]}}, file)

    assert journal.get_completed_passes("demo", path=store) == [2, 3]
    current = journal.record_checkpoint("demo", "PASS_DONE", completed_passes=[4], path=store)
    assert current["completed_passes"] == [2, 3, 4]
