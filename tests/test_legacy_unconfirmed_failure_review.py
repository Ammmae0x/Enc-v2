"""The historic synthesized 404/410 text is not confirmed HTTP evidence."""
import json
import re

from bot.utils import download_errors, quarantine_utils
from bot.workers.auto import transcode_retry as tr
from bot.workers.auto import transcode


def legacy_row():
    return {
        "queue_id": (-100, 12),
        "name": "example.mp4",
        "err_type": "DOWNLOAD",
        "reason": "Link expired, deleted, or not found (404/410).",
        "recovery_category": "permanent_source_gone",
        "error_category": "expired_or_404",
        "category": "DOWNLOAD_ERROR",
        "is_transient": False,
        "timestamp": 123.0,
        "job_entry": ["example.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None,
                      (True, "https://example.test/video?sig=PRIVATE_QUERY"))],
        "queue_meta": {"marker": "preserve"},
        "canonical_origin": "https://user:PRIVATE_PASSWORD@example.test/video?sig=PRIVATE_QUERY",
        "origin_id": "origin:PRIVATE_TOKEN",
    }


def test_exact_old_summary_is_review_not_confirmed_missing(monkeypatch):
    monkeypatch.setattr(transcode, "json", json, raising=False)
    row = legacy_row()
    original = json.loads(json.dumps(row))
    assert tr.recovery_category(row["reason"], "DOWNLOAD", error_category="expired_or_404") == "source_review"
    assert tr.failure_playbook(row)["recovery_category"] == "source_review"
    assert quarantine_utils.error_group(row) == "Source Review"
    assert tr.can_quick_codec_retry(row) is False
    assert tr.download_retry_scope(row["reason"], host="example.test", error_category="source_review",
                                   evidence_code="legacy_summary_unconfirmed") is None
    assert tr.is_login_eligible_for_auth_session(row) is False
    exported = tr._serialize_failed_job_record(row)
    restored = tr._deserialize_failed_job_record(exported)
    assert restored["queue_id"] == row["queue_id"]
    assert restored["queue_meta"] == row["queue_meta"]
    assert restored["job_entry"] == row["job_entry"]
    assert restored["reason"] == row["reason"]
    assert restored["recovery_category"] == restored["error_category"] == "source_review"
    assert restored["diagnostic_code"] == "UNCLASSIFIED"
    assert restored["evidence_code"] == "legacy_summary_unconfirmed"
    assert restored["is_transient"] is False and "http_status" not in restored
    assert quarantine_utils.error_group(restored) == "Source Review"
    assert download_errors.group_failure_diagnostics([restored])[0]["category"] == "source_review"
    assert json.loads(json.dumps(row)) == original  # export/view never mutates live row


def test_confirmed_or_restricted_rows_are_not_downgraded():
    row = legacy_row()
    for proof in ({"http_status": 404}, {"http_status": 410}, {"evidence_code": "http_404_text"},
                  {"http_status": 403, "evidence_code": "http_403_nosuchkey"}):
        item = row | proof
        assert not download_errors.legacy_unconfirmed_gone(item)
        assert tr.failure_playbook(item)["recovery_category"] == "permanent_source_gone"
    auth = row | {"queue_meta": {"source_auth_required": True}}
    assert not download_errors.legacy_unconfirmed_gone(auth)
    assert tr.failure_playbook(auth)["recovery_category"] == "auth_or_policy"
    unknown = row | {"reason": "Object intentionally removed by owner."}
    assert not download_errors.legacy_unconfirmed_gone(unknown)


def test_imported_origin_id_and_origin_are_sanitized(monkeypatch):
    monkeypatch.setattr(transcode, "json", json, raising=False)
    row = legacy_row()
    serialized = tr._serialize_failed_job_record(row)
    assert serialized["canonical_origin"] == "https://example.test"
    assert re.fullmatch(r"origin:[0-9a-f]{12}", serialized["origin_id"])
    groups = download_errors.group_failure_diagnostics([row])
    assert groups[0]["canonical_origin"] == "https://example.test"
    assert groups[0]["http_status_counts"] == {"none": 1}
    assert groups[0]["evidence_codes"] == {"legacy_summary_unconfirmed": 1}
    assert re.fullmatch(r"origin:[0-9a-f]{12}", groups[0]["origin_id"])
    assert "PRIVATE" not in json.dumps(groups) and "private_token" not in json.dumps(groups)
    # Malformed imported origin is not fatal; public job origin can still be recovered.
    malformed = row | {"canonical_origin": "https://[broken"}
    assert download_errors.group_failure_diagnostics([malformed])[0]["canonical_origin"] == "https://example.test"
    # The protected job's own source remains private in diagnostics.
    auth = row | {"queue_meta": {"source_auth_required": True}}
    group = download_errors.group_failure_diagnostics([auth])[0]
    assert group["canonical_origin"] == "authorized-source"
    assert "example.test" not in json.dumps(group)
    assert "PRIVATE" not in json.dumps(group)
