"""Optional telemetry cannot make a valid failed-job store unrecoverable."""
import json

import pytest

from bot.config import _bot
from bot.utils import backup_utils, download_errors, quarantine_utils
from bot.workers.auto import transcode
from bot.workers.auto import transcode_retry as tr

CAP = 86_400_000.0
HUGE = 10 ** 400


@pytest.mark.parametrize("value, expected", [
    (HUGE, CAP), (-HUGE, None), (0, 0.0), (234.56, 234.6),
    (10 ** 100, CAP), (float("inf"), None), (float("nan"), None),
    (True, None), ("120", None), (-1, None),
])
def test_duration_is_bounded_without_float_overflow(value, expected):
    assert download_errors.sanitize_elapsed_ms(value) == expected


def _row(number, timing):
    return {
        "queue_id": [-100, number], "queue_id_is_tuple": True,
        "name": "neutral.mp4", "reason": "Worker failed", "err_type": "DOWNLOAD",
        "timestamp": 1234567890.0,
        "job_entry": ["neutral.mp4", [1, None], ["v", "f", ["yt-dlp", "None"], None,
                      [True, "https://media.example/video"]]],
        "queue_meta": {"priority": 1},
        **timing,
    }


@pytest.mark.parametrize("timing, expected", [
    ({"elapsed_ms": HUGE}, {"elapsed_ms": CAP}),
    ({"stage_timings": {"download_ms": HUGE, "verify_ms": -HUGE, "resolve_ms": 17.4}},
     {"stage_timings": {"download_ms": CAP, "resolve_ms": 17.4}}),
])
def test_disk_restore_retains_all_recoverable_jobs(monkeypatch, tmp_path, timing, expected):
    path = tmp_path / "failed.json"
    path.write_text(json.dumps([_row(1, {}), _row(2, timing)]))
    monkeypatch.setattr(_bot, "failed_jobs", [])
    assert tr.load_failed_jobs_from_disk(str(path)) == 2
    assert [r["queue_id"] for r in _bot.failed_jobs] == [(-100, 1), (-100, 2)]
    row = _bot.failed_jobs[1]
    for key, value in expected.items():
        assert row[key] == value
    assert row["job_entry"][2][4][1] == "https://media.example/video"
    assert row["queue_meta"] == {"priority": 1}
    assert tr.persist_failed_jobs(path=str(path))
    assert len(json.loads(path.read_text())) == 2


@pytest.mark.parametrize("timing", [
    {"elapsed_ms": HUGE}, {"stage_timings": {"download_ms": HUGE}},
])
def test_backup_validation_keeps_all_failed_receipts(timing):
    ok, err, bundle = backup_utils.validate_backup_payload({
        "version": backup_utils.BACKUP_SCHEMA_VERSION,
        "failed_jobs": [_row(1, {}), _row(2, timing)],
    })
    assert ok, err
    assert len(bundle["failed_jobs"]) == 2


@pytest.mark.parametrize("timing", [
    {"elapsed_ms": HUGE}, {"stage_timings": {"download_ms": HUGE}},
])
def test_live_record_persists_and_keeps_previous_unrelated_receipt(monkeypatch, tmp_path, timing):
    prior = tr._deserialize_failed_job_record(_row(1, {}))
    path = tmp_path / "failed.json"
    monkeypatch.setattr(_bot, "failed_jobs", [prior])
    monkeypatch.setattr(_bot, "queue_meta", {(-100, 2): {"priority": 1}})
    monkeypatch.setattr(quarantine_utils, "record", lambda _item: False)
    monkeypatch.setattr(transcode, "FAILED_JOBS_FILE", str(path))
    monkeypatch.setattr(transcode, "schedule_mongo_mirror", lambda *_args: None)
    row = tr._record_failed_job(
        (-100, 2), "neutral.mp4", "Worker failed", err_type="DOWNLOAD",
        job_val=_row(2, {})["job_entry"], _callbacks=[], **timing,
    )
    assert row is _bot.failed_jobs[1]
    assert _bot.failed_jobs[0] == prior
    assert len(json.loads(path.read_text())) == 2
