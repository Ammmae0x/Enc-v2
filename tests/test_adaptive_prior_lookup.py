"""Single-bucket adaptive decisions must retain the full-history result."""
from pathlib import Path

from bot.utils import adaptive_brain as brain


def _row(**overrides):
    return {
        "name": "clip.MKV", "codec": "libx265", "preset": "fast",
        "category": "movie", "height": 1080, "input_bytes": 1000,
        "output_bytes": 300, "crf": 24, **overrides,
    }


def test_selected_history_prior_matches_every_full_bucket():
    rows = [
        _row(), _row(codec=" LIBX265 ", preset="FAST", category="live_action", crf="26"),
        _row(codec="", preset="", category="other", name="clip"),
        _row(codec="V|Codec", preset="X" * 30, category="screen", name="clip.MP4", height="720"),
        _row(codec="v_codec", preset="x" * 24, category="tutorial", name="clip.mp4", height=720, crf=True),
        _row(status="failed"), _row(status="CANCELLED"), _row(remuxed=True),
        _row(output_bytes=0), _row(input_bytes=float("inf")), _row(input_bytes=True),
        _row(crf="NaN", output_bytes=1800), _row(output_bytes=1), None,
    ]
    full = brain.load_historical_priors(rows)
    assert len(full) == 3
    for key, expected in full.items():
        assert brain.load_historical_priors(rows, only_key=key) == {key: expected}
    assert brain.load_historical_priors(rows, only_key="none|mkv|720p|anime|fast") == {}


def test_decide_does_not_parse_unrelated_history_filenames(monkeypatch):
    rows = [_row(name=f"unrelated-{i}.mkv", codec="libx264") for i in range(500)]
    rows += [_row(name="match-a.MKV"), _row(name="match-b.mkv", output_bytes=500)]
    visited = []

    def track_path(name):
        visited.append(str(name))
        return Path(name)

    monkeypatch.setattr(brain, "Path", track_path)
    monkeypatch.setattr(brain, "_get_calibration_entry", lambda _: None)
    decision = brain.decide(name="new.mkv", input_bytes=400_000_000, duration_seconds=1200,
                            height=1080, codec="libx265", preset="fast", content_class="movie",
                            records=rows, mode="recommend")
    assert "prior_n=2" in decision.reason_summary
    assert visited == ["new.mkv", "match-a.MKV", "match-b.mkv"]


def test_adaptive_priors_require_completed_successful_history():
    completed = [_row(), _row(status="success", output_bytes=500, crf=28)]
    incomplete = [
        _row(status=status, output_bytes=900, crf=40)
        for status in ("pending", "held", "skipped", "quarantined", "encoding", None)
    ] + [_row(success=False, output_bytes=900), _row(quarantined=True, output_bytes=900)]
    # Use the canonical content class from the real completed fixture.
    expected = brain.load_historical_priors(completed)
    assert len(expected) == 1
    key = next(iter(expected))
    assert expected[key] == {"count": 2, "avg_ratio": 0.4, "avg_crf": 26.0}
    rows = completed + incomplete
    assert brain.load_historical_priors(rows) == expected
    assert brain.load_historical_priors(rows, only_key=key) == expected


def test_incomplete_outcomes_do_not_raise_adaptive_prediction_confidence(monkeypatch):
    monkeypatch.setattr(brain, "_get_calibration_entry", lambda _: None)
    completed = [_row(), _row(status="completed")]
    invalid = [
        _row(status="pending", output_bytes=1600),
        _row(status="held", output_bytes=1600),
        _row(status="completed", success=False, output_bytes=1600),
        _row(status="completed", quarantined=True, output_bytes=1600),
    ]
    kwargs = dict(name="neutral.mkv", input_bytes=400_000_000, duration_seconds=1200,
                  height=1080, codec="libx265", preset="fast", content_class="movie", mode="recommend")
    before = brain.decide(**kwargs, records=completed)
    after = brain.decide(**kwargs, records=completed + invalid)
    assert "prior_n=2" in before.reason_summary
    assert after == before
