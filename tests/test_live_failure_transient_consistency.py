"""Live failures and durable rows must agree before retry notices are emitted."""
import pytest

from bot.config import _bot
from bot.utils import quarantine_utils
from bot.workers.auto import transcode
from bot.workers.auto import transcode_retry as tr

ENTRY = [
    "fixture.mp4",
    (1, None),
    ("v", "f", ("yt-dlp", "None"), None, (True, "https://media.example/video")),
]


@pytest.mark.parametrize(
    ("reason", "category", "status", "evidence", "recovery", "transient"),
    [
        ("Connection reset", "failed", None, "redirect_wrong_video_identity", "source_review", False),
        ("Timeout", "extractor_no_formats", None, "extractor_no_formats", "source_review", False),
        ("Network error", "signed_url_expired", 403, "http_403_signed_url_expired", "source_review", False),
        ("Worker failed", "rate_limited", 429, "http_429", "cdn_rate_limit", True),
        ("Worker failed", "upstream_5xx", 502, "http_502", "transient_network", True),
        ("Worker failed", "disk_space", None, None, "disk_pressure", True),
        ("Connection reset", "timeout", None, None, "transient_network", True),
        ("Source removed", "expired_or_404", 404, "http_404", "permanent_source_gone", False),
    ],
)
def test_live_record_matches_persisted_retry_flag(
    monkeypatch, reason, category, status, evidence, recovery, transient
):
    qid = (-100, 1)
    monkeypatch.setattr(_bot, "failed_jobs", [])
    monkeypatch.setattr(_bot, "queue_meta", {qid: {}})
    observed = []
    monkeypatch.setattr(quarantine_utils, "record", lambda item: observed.append(item["is_transient"]) or False)
    monkeypatch.setattr(transcode, "persist_failed_jobs", lambda: True)
    row = tr._record_failed_job(
        qid, "fixture.mp4", reason, job_val=ENTRY, err_type="DOWNLOAD",
        error_category=category, http_status=status, evidence_code=evidence,
        _callbacks=[],
    )
    assert row["recovery_category"] == recovery
    durable = tr._serialize_failed_job_record(row)
    restored = tr._deserialize_failed_job_record(durable)
    assert row["is_transient"] == durable["is_transient"] == restored["is_transient"] == transient
    assert observed == [transient]
