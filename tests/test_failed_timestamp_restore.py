"""Malformed failure timestamps must never erase recoverable job receipts."""
import json

import pytest

from bot.config import _bot
from bot.utils import backup_utils
from bot.workers.auto import transcode_retry as tr


def _row(number, timestamp):
    return {
        "queue_id": [-100, number], "queue_id_is_tuple": True,
        "name": "neutral.mp4", "reason": "Worker failed", "err_type": "DOWNLOAD",
        "timestamp": timestamp,
        "job_entry": ["neutral.mp4", [1, None], ["v", "f", ["yt-dlp", "None"], None,
                      [True, "https://media.example/video"]]],
        "queue_meta": {"priority": 1},
    }


@pytest.mark.parametrize("timestamp", [
    "not-a-date", 10 ** 400, float("nan"), float("inf"), -1, True, [], None,
])
def test_invalid_timestamp_is_unknown_without_losing_receipts(monkeypatch, tmp_path, timestamp):
    path = tmp_path / "failed.json"
    path.write_text(json.dumps([_row(1, 1234567890.25), _row(2, timestamp)]))
    monkeypatch.setattr(_bot, "failed_jobs", [])
    assert tr.load_failed_jobs_from_disk(str(path)) == 2
    assert [r["queue_id"] for r in _bot.failed_jobs] == [(-100, 1), (-100, 2)]
    assert _bot.failed_jobs[0]["timestamp"] == 1234567890.25
    assert _bot.failed_jobs[1]["timestamp"] is None
    assert _bot.failed_jobs[1]["queue_meta"] == {"priority": 1}
    assert _bot.failed_jobs[1]["job_entry"][2][4][1] == "https://media.example/video"
    assert tr.persist_failed_jobs(path=str(path))
    assert json.loads(path.read_text())[1]["timestamp"] is None
    assert tr.load_failed_jobs_from_disk(str(path)) == 2
    assert tr._recent_failure_metrics(_bot.failed_jobs, now=1234567890.5)["recent_failures"] == 1


@pytest.mark.parametrize("timestamp", ["bad", 10 ** 400, float("nan"), None])
def test_backup_and_direct_serialization_keep_receipts(timestamp):
    row = _row(2, timestamp)
    ok, err, bundle = backup_utils.validate_backup_payload({
        "version": backup_utils.BACKUP_SCHEMA_VERSION,
        "failed_jobs": [_row(1, 1234567890.25), row],
    })
    assert ok, err
    assert len(bundle["failed_jobs"]) == 2
    assert tr._serialize_failed_job_record(row)["timestamp"] is None
    assert tr._deserialize_failed_job_record(row)["timestamp"] is None


@pytest.mark.parametrize("timestamp, expected", [(0, 0.0), (1234567890.25, 1234567890.25),
                                                  ("1234567890.25", 1234567890.25)])
def test_valid_timestamps_roundtrip(timestamp, expected):
    row = tr._deserialize_failed_job_record(_row(1, timestamp))
    assert row["timestamp"] == expected
    assert tr._serialize_failed_job_record(row)["timestamp"] == expected


def test_missing_timestamp_does_not_fabricate_recent_failure():
    row = _row(1, None)
    del row["timestamp"]
    row = tr._deserialize_failed_job_record(row)
    assert row["timestamp"] is None
    assert tr._recent_failure_metrics([row], now=1234567890)["recent_failures"] == 0
