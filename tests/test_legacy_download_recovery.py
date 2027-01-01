"""Saved recovery label/flag must be reconciled conservatively on replay."""
import pytest

from bot.utils.media_registry import classify_media_error
from bot.workers.auto import transcode_retry as tr


@pytest.mark.parametrize(("raw", "stored", "expected"), [
    ("Sign in to view this video", "transient_network", "auth_or_policy"),
    ("JavaScript challenge, verify you are human", "ffmpeg_stream_compat", "auth_or_policy"),
    ("This video is unavailable in your region", "transient_network", "auth_or_policy"),
    ("Too many requests", "disk_pressure", "cdn_rate_limit"),
    ("Download timed out", "ffmpeg_stream_compat", "transient_network"),
])
def test_stale_download_playbook_reconciles_canonical_summary(raw, stored, expected):
    rec = {"reason": classify_media_error(raw)["summary"], "err_type": "DOWNLOAD",
           "recovery_category": stored, "is_transient": True}
    assert tr.failure_playbook(rec)["recovery_category"] == expected


@pytest.mark.parametrize(("reason", "stored", "flag", "expected"), [
    ("Media host cooling down", "ffmpeg_stream_compat", False, True),
    ("Rate-limited or quota exceeded by host — retry shortly.", "disk_pressure", False, True),
    ("Cookie, login, or password required — only public non-paywalled videos are supported.",
     "transient_network", True, False),
    ("HTTP 404 Gone", None, True, False),
    ("Media host cooling down", "auth_or_policy", False, False),
    ("Unknown error", "permanent_source_gone", True, False),
    ("Unknown error", "transient_network", True, True),
    ("Unknown error", "ffmpeg_stream_compat", False, False),
])
def test_saved_download_retry_flag_respects_known_recovery_and_old_blocks(reason, stored, flag, expected):
    rec = {"reason": reason, "err_type": "DOWNLOAD", "recovery_category": stored,
           "is_transient": flag}
    assert tr._failed_record_is_transient(rec, flag) is expected


def test_non_download_recovery_does_not_reinterpret_saved_classification():
    rec = {"reason": "Rate-limited or quota exceeded by host — retry shortly.",
           "err_type": "ENCODE", "recovery_category": "ffmpeg_stream_compat",
           "is_transient": False}
    assert tr.failure_playbook(rec)["recovery_category"] == "ffmpeg_stream_compat"
    assert tr._failed_record_is_transient(rec, False) is False


@pytest.mark.parametrize(("reason", "stored", "flag", "expected_category", "expected_flag"), [
    ("Cookie, login, or password required — only public non-paywalled videos are supported.",
     "transient_network", True, "auth_or_policy", False),
    ("Media host cooling down", "ffmpeg_stream_compat", False, "cdn_rate_limit", True),
])
def test_deserialize_and_reserialize_reconcile_legacy_download(monkeypatch, reason, stored, flag,
                                                             expected_category, expected_flag):
    import json
    import time
    from types import SimpleNamespace

    from bot.workers import auto

    facade = SimpleNamespace(json=json, time=time, classify_failure_category=tr.classify_failure_category)
    monkeypatch.setattr(auto, "transcode", facade, raising=False)
    raw = {"queue_id": [1, 2], "queue_id_is_tuple": True, "name": "neutral",
           "reason": reason, "err_type": "DOWNLOAD", "category": "TRANSIENT_NET",
           "is_transient": flag, "recovery_category": stored, "timestamp": 123}
    restored = tr._deserialize_failed_job_record(raw)
    assert restored["queue_id"] == (1, 2)
    assert restored["recovery_category"] == expected_category
    assert restored["is_transient"] is expected_flag
    archived = tr._serialize_failed_job_record(restored)
    assert archived["recovery_category"] == expected_category
    assert archived["is_transient"] is expected_flag
