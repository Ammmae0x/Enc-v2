"""Fail closed for diagnostics on partially restored authorized-source markers."""
import json

import pytest

from bot.config import _bot
from bot.utils import download_errors, quarantine_utils
from bot.utils import source_session_manager as ssm
from bot.workers.auto import transcode
from bot.workers.auto import transcode_retry as tr

ENTRY = ["fixture.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None,
         (True, "https://protected.example/fixture?sig=PRIVATE_TOKEN"))]
DIAGNOSTICS = {
    "extractor": "ProtectedExampleIE", "phase": "redirect_check", "exc_class": "PrivateError",
    "canonical_origin": "https://protected.example", "error_category": "expired_or_404",
    "evidence_code": "legacy_summary_unconfirmed",
}


@pytest.mark.parametrize("marker", ssm.AUTH_META_KEYS)
@pytest.mark.parametrize("value", [False, None, "", 0])
def test_partial_marker_is_private_in_group_and_persistence(marker, value):
    row = {
        "queue_id": (-100, 1), "job_entry": ENTRY, "queue_meta": {marker: value},
        "reason": "Link expired, deleted, or not found (404/410).", "err_type": "DOWNLOAD",
        **DIAGNOSTICS,
    }
    assert ssm.is_queue_meta_auth_required(row["queue_meta"])
    assert not download_errors.legacy_unconfirmed_gone(row)
    group = download_errors.group_failure_diagnostics([row])[0]
    assert group["canonical_origin"] == "authorized-source"
    assert group["extractor"] == "authorized"
    assert not group["phases"] and not group["exc_classes"]
    assert "protected.example" not in json.dumps(group)
    serialized = tr._serialize_failed_job_record(row)
    restored = tr._deserialize_failed_job_record(serialized)
    for rec in (serialized, restored):
        assert rec["canonical_origin"] == "authorized-source"
        assert not {"extractor", "phase", "exc_class"} & rec.keys()
        assert rec["queue_meta"] == {marker: value}


@pytest.mark.parametrize("marker", ssm.AUTH_META_KEYS)
def test_live_failure_masks_partial_marker(monkeypatch, marker):
    qid = (-100, 1)
    monkeypatch.setattr(_bot, "failed_jobs", [])
    monkeypatch.setattr(_bot, "queue_meta", {qid: {marker: None}})
    monkeypatch.setattr(quarantine_utils, "record", lambda _item: False)
    monkeypatch.setattr(transcode, "persist_failed_jobs", lambda *a, **kw: True)
    result = tr._record_failed_job(
        qid, "fixture.mp4", "session_expired", job_val=ENTRY, err_type="DOWNLOAD",
        error_category="session_expired", extractor="ProtectedExampleIE", phase="redirect_check",
        exc_class="PrivateError",
    )
    assert result["canonical_origin"] == "authorized-source"
    assert not {"extractor", "phase", "exc_class"} & result.keys()
    assert result["queue_meta"] == {marker: None}


def test_existing_masked_origin_cannot_reexpose_removed_marker():
    row = {"job_entry": ENTRY, "queue_meta": {}, **DIAGNOSTICS, "canonical_origin": "authorized-source"}
    saved = tr._serialize_failed_job_record(row)
    assert saved["canonical_origin"] == "authorized-source"
    assert not {"extractor", "phase", "exc_class"} & saved.keys()


def test_public_control_still_keeps_diagnostics():
    row = {"job_entry": ENTRY, "queue_meta": {"priority": 1}, **DIAGNOSTICS}
    saved = tr._serialize_failed_job_record(row)
    assert saved["canonical_origin"] == "https://protected.example"
    assert saved["extractor"] == "protectedexampleie"
    assert saved["phase"] == "redirect_check"
    assert saved["exc_class"] == "PrivateError"
