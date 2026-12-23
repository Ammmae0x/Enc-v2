"""Pre-encode history matching should tolerate partial/legacy metadata."""
import pytest

from bot.workers.encoders.encode_fallback import detect_already_encoded_duplicate


@pytest.mark.parametrize("bad", ["unknown", "nan", float("inf"), [], {}, None])
def test_malformed_recent_history_does_not_hide_older_match(bad):
    history = {"records": [
        {"name": "Episode.mkv", "input_bytes": "1000", "output_bytes": "400", "saved_pct": "60"},
        {"name": "Broken.mkv", "input_bytes": bad, "output_bytes": bad},
    ]}
    assert detect_already_encoded_duplicate("Episode.mkv", 1000, history)["match_kind"] == "identical_source"
    assert detect_already_encoded_duplicate("Reupload.mkv", 400, history)["match_kind"] == "already_encoded_output"
    assert detect_already_encoded_duplicate("New.mkv", 900, history) is None


@pytest.mark.parametrize("saved", ["unknown", "nan", float("inf"), [], None, True])
def test_matching_output_does_not_require_valid_source_or_savings(saved):
    history = {"records": [
        {"name": "Episode.mkv", "input_bytes": "unknown", "output_bytes": "400",
         "saved_pct": saved}
    ]}
    match = detect_already_encoded_duplicate("Reupload.mkv", 400, history)
    assert match["match_kind"] == "already_encoded_output"
    assert match["prev_output_bytes"] == 400
    assert match["prev_saved_pct"] == 0.0


def test_boolean_sizes_do_not_create_a_match():
    history = {"records": [{"name": "Episode.mkv", "input_bytes": True,
                            "output_bytes": True, "saved_pct": 0}]}
    assert detect_already_encoded_duplicate("Episode.mkv", 1, history) is None
    assert detect_already_encoded_duplicate("Episode.mkv", True, history) is None


def test_fractional_size_is_unknown_and_real_negative_saving_is_retained():
    history = {"records": [
        {"name": "Episode.mkv", "input_bytes": 1000.5, "output_bytes": "1200", "saved_pct": "-20"}
    ]}
    assert detect_already_encoded_duplicate("Episode.mkv", 1000, history) is None
    match = detect_already_encoded_duplicate("Reupload.mkv", 1200, history)
    assert match["prev_saved_pct"] == -20.0
