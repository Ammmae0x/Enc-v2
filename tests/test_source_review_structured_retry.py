"""Definitive resolve evidence parks jobs; unknown transport failures retain bounded retry."""
from copy import deepcopy

import pytest

from bot.workers.auto import transcode_retry as tr


@pytest.mark.parametrize("evidence", [
    "redirect_missing_target", "redirect_same_site_home", "redirect_missing_video_id",
    "redirect_wrong_video_identity", "redirect_foreign_origin", "redirect_unqualified_target",
    "redirect_noncanonical_route", "metadata_identity_mismatch", "source_removed_notice",
    "metadata_missing", "json_layout_changed", "extractor_no_formats",
])
def test_known_source_review_not_retried_or_mislabelled_transient(evidence):
    row = {"err_type": "DOWNLOAD", "reason": "Source needs review", "recovery_category": "transient_network",
           "error_category": "failed", "evidence_code": evidence, "http_status": None, "job_entry": [1, 2, []]}
    before = deepcopy(row)
    k = {"error_category": row["error_category"], "evidence_code": evidence, "http_status": None}
    assert tr.download_retry_scope(row["reason"], host="example.test", **k) is None
    assert tr.failure_playbook(row)["recovery_category"] == "source_review"
    assert tr._failed_record_is_transient(row, True) is False
    assert tr.can_quick_codec_retry(row) is False
    assert row == before  # preserve original durable snapshot and diagnostic evidence


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("stale_category", ["failed", "source_review", "timeout", "upstream_5xx", "rate_limited"])
def test_actual_http_denial_overrides_stale_retry_category(status, stale_category):
    assert tr.download_retry_scope("Unknown failure", host="example.test", error_category=stale_category,
                                   http_status=status) is None
    assert tr.recovery_category("Unknown failure", "DOWNLOAD", error_category=stale_category,
                                http_status=status) == "auth_or_policy"
    row = {"err_type": "DOWNLOAD", "reason": "Unknown failure", "recovery_category": "transient_network",
           "error_category": stale_category, "http_status": status}
    assert tr.failure_playbook(row)["recovery_category"] == "auth_or_policy"
    assert tr._failed_record_is_transient(row, True) is False


def test_ambiguous_network_and_specific_verified_status_paths_preserved():
    assert tr.download_retry_scope("Unclassified download failure", host="example.test", error_category="failed",
                                   evidence_code="ambiguous_missing_or_expired_text") == "job"
    assert tr.download_retry_scope("timeout", host="example.test", error_category="timeout") == "host:example.test"
    assert tr.download_retry_scope("rate-limited", host="example.test", error_category="rate_limited",
                                   http_status=429) == "host:example.test"
    assert tr.recovery_category("Signed expiry", "DOWNLOAD", error_category="signed_url_expired", http_status=403,
                                evidence_code="http_403_signed_url_expired") == "source_review"
    assert tr.recovery_category("Object missing", "DOWNLOAD", error_category="expired_or_404", http_status=403,
                                evidence_code="http_403_nosuchkey") == "permanent_source_gone"
    assert tr.recovery_category("session expired", "DOWNLOAD", error_category="session_expired",
                                http_status=403) == "session_expired"
