"""Overview reports encode progress and size estimates without premature completion."""

from types import SimpleNamespace

import pytest

from bot.web import api
from bot.workers.encoders.encode_progress import FFmpegProgressState


@pytest.mark.parametrize(("seconds", "percent", "size_mb"), [
    (1.0, 1.0, None),
    (2.34, 2.3, 170.94),
    (99.96, 99.9, 4.0),
    (100.0, 100.0, 4.0),
])
def test_live_encode_progress_uses_unrounded_fraction(monkeypatch, seconds, percent, size_mb):
    state = FFmpegProgressState()
    state.update("out_time_us", "0")
    state.update("total_size", str(1024**2))
    state.update("progress", "continue")
    state.update("out_time_us", str(round(seconds * 1_000_000)))
    state.update("total_size", str(4 * 1024**2))
    state.update("progress", "continue")
    encoder = SimpleNamespace(
        _progress_state=state, _total_duration=100,
        _get_active_elapsed_seconds=lambda: 10, _compute_eta_seconds=lambda *_: 5,
    )
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [encoder])

    overview = api.overview()
    assert overview["active_job"]["progress_pct"] == percent
    assert overview["active_job"]["est_output_mb"] == size_mb
    assert overview["stages"]["encode"]["progress"] == percent


@pytest.mark.parametrize(("stage", "job_id", "logical_name", "input_file", "expected"), [
    ("encode", "job-a", "Series episode.mkv", "/tmp/staging/actual.part", "Series episode.mkv"),
    ("encode", "different", "Stale job.mkv", r"C:\private\Current.mkv", "Current.mkv"),
    ("download", "job-a", "Next download.mkv", "/tmp/current.mp4", "current.mp4"),
    ("encode", "job-a", "https://example.invalid/file?token=private", "/tmp/safe.mp4", "safe.mp4"),
    ("encode", "job-a", " ", "/tmp/clip.mp4", "clip.mp4"),
    ("encode", "different", "Stale job.mkv", None, None),
])
def test_encode_overview_reports_only_current_source_name(
    monkeypatch, stage, job_id, logical_name, input_file, expected,
):
    encoder = SimpleNamespace(
        enc_id="job-a", _input_file=input_file,
        _progress_state=FFmpegProgressState(), _total_duration=100,
        _get_active_elapsed_seconds=lambda: 10, _compute_eta_seconds=lambda *_: 5,
    )
    job = SimpleNamespace(_id=job_id, name=logical_name, download=None, decisions={}, _job_preset_name="captured-fast")
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(stage=stage, job=job))
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(api.ops, "active_preset_info", lambda: {"name": "fast", "summary": "libx265"})
    ov = api.overview()
    assert ov["active_job"].get("name") == expected
    assert ov["stages"]["encode"].get("name") == expected
    assert ov["active_job"]["preset"] == ("captured-fast" if stage == "encode" and job_id == "job-a" else None)
    assert ov["active_preset"]["name"] == "fast"
    assert "token=private" not in str(ov)


def test_dashboard_and_telegram_hold_same_estimate_on_mux_plateau(monkeypatch):
    from bot.workers.encoders.encode import Encoder

    enc = Encoder(_id="-1001:42", duration=30.0)
    enc._input_bytes = 2 * 1024**2
    state = enc._progress_state
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    monkeypatch.setattr(enc, "_get_active_elapsed_seconds", lambda: 2)

    def packet(seconds, size):
        state.update("total_size", str(size))
        state.update("out_time_us", str(int(seconds * 1_000_000)))
        state.update("progress", "continue")
        return api.overview()["active_job"]["est_output_mb"]

    assert packet(1.0, 3184) is None
    assert packet(4.83, 3184) is None
    estimate = packet(5.5, 210572)
    assert estimate == round(enc._compute_size_projection(5.5 / 30 * 100)[1] / 1048576, 2)
    assert packet(9.71, 210572) == estimate
    assert enc._compute_size_projection(9.71 / 30 * 100)[1] == round(210572 / (5.5 / 30))
