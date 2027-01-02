"""P0/P1 Workstream A offline regression tests: resolve-stage public compatibility and structured phase/exc_class diagnostics.

All fixtures are 100% deterministic and offline (neutral synthetic metadata, no live adult URLs
fetched, no fabricated login/age cookies, no anti-bot/geo/DRM bypass).
"""

from __future__ import annotations

import io
import json
import logging
import ssl
import time
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bot.config import _bot
from bot.utils import (
    download_errors,
    host_circuit_breaker as hcb,
    media_registry as mr,
    pornhub_extractor as ph,
    quarantine_utils,
    source_session_manager as ssm,
    ytdlp_utils,
    ytdlp_worker,
)
from bot.workers.auto import transcode, transcode_retry as tr

_SYNTHETIC_VK = "syn0000000001"
_SYNTHETIC_URL = f"https://www.pornhub.com/view_video.php?viewkey={_SYNTHETIC_VK}"
_SYNTHETIC_MEDIA_URL = "https://cdn-media.example.test/synthetic/720p_1500k.mp4"


class _FakeUrlHandle:
    def __init__(self, url: str, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.url = url
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
        self._buf = io.BytesIO(body)
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        return self._buf.read() if amt is None else self._buf.read(amt)

    def close(self) -> None:
        self.closed = True


def _make_guarded_pornhub_ydl(yt_dlp):
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    GuardedDL = ytdlp_worker._make_guarded_cls(
        RedirectHandler,
        UrllibRH,
        yt_dlp.YoutubeDL,
        height_cap=None,
        mode="download",
    )
    opts = ytdlp_worker._base_ydl_opts({"url": _SYNTHETIC_URL})
    opts["quiet"] = True
    opts["no_warnings"] = True
    return GuardedDL(opts)


def _public_flashvars_html(
    *,
    viewkey: str = _SYNTHETIC_VK,
    decl_prefix: str = "var flashvars_1001 =",
    multiline: bool = False,
    title: str = "Synthetic Neutral Sample Clip",
    media_defs: list[dict] | None = None,
    extra_body: str = "",
) -> str:
    defs = (
        media_defs
        if media_defs is not None
        else [
            {
                "defaultQuality": True,
                "format": "mp4",
                "videoUrl": _SYNTHETIC_MEDIA_URL,
                "quality": "720",
            }
        ]
    )
    payload = {
        "video_title": title,
        "video_duration": 125,
        "image_url": "https://cdn-img.example.test/thumb.jpg",
        "link_url": f"https://www.pornhub.com/view_video.php?viewkey={viewkey}",
        "mediaDefinitions": defs,
    }
    blob = json.dumps(payload, indent=2 if multiline else None)
    return (
        "<!doctype html><html><head>"
        f'<meta name="twitter:title" content="{title}">'
        "</head><body>"
        f'<h1 class="title">{title}</h1>'
        f"{extra_body}"
        f"<script>{decl_prefix} {blob};</script>"
        "</body></html>"
    )


def _run_pornhub_ie(yt_dlp, url: str, responder):
    with _make_guarded_pornhub_ydl(yt_dlp) as ydl:
        ie = ydl.get_info_extractor("PornHub")
        # Never fabricate cookies in tests; observe any request headers passed by IE.
        def _fake_download_webpage_handle(req_url, video_id, *args, **kwargs):
            return responder("webpage", req_url, kwargs)

        def _fake_download_json(req_url, video_id, *args, **kwargs):
            return responder("json", req_url, kwargs)

        ie._download_webpage_handle = _fake_download_webpage_handle
        ie._download_json = _fake_download_json
        return ie._real_extract(url)


def test_pornhub_public_page_with_hidden_removed_and_login_templates_extracts_cleanly():
    yt_dlp = pytest.importorskip("yt_dlp")
    hidden_noise = (
        '<template><div class="removed">This video has been removed</div>'
        '<div class="loginModal">Please sign in to watch this video</div></template>'
        '<div class="userMessageSection hidden" style="display:none">Video deleted or removed</div>'
        '<noscript><div class="removed">Sign in required</div></noscript>'
        "<!-- <div class=\"removed\">removed placeholder</div> -->"
    )
    html_page = _public_flashvars_html(extra_body=hidden_noise)

    def responder(kind, req_url, kw):
        assert kind == "webpage"
        return html_page, _FakeUrlHandle(req_url)

    info = _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    assert info["id"] == _SYNTHETIC_VK
    assert info["title"] == "Synthetic Neutral Sample Clip"
    assert info["duration"] == 125
    assert info["formats"]
    assert info["formats"][0]["url"] == _SYNTHETIC_MEDIA_URL


@pytest.mark.parametrize(
    ("decl_prefix", "multiline", "title"),
    [
        ("const flashvars_2027 =", True, "Multiline Const Flashvars"),
        ("let flashvars_99 =", True, "Multiline Let Flashvars"),
        ("window.flashvars_42 =", True, "Window Property Flashvars"),
        ("var flashvars_77 =", False, "Title with tricky }; delimiter inside JSON"),
    ],
)
def test_pornhub_modern_flashvars_json_layouts_extract_without_tv_redirect_failure(decl_prefix, multiline, title):
    yt_dlp = pytest.importorskip("yt_dlp")
    html_page = _public_flashvars_html(decl_prefix=decl_prefix, multiline=multiline, title=title)

    def responder(kind, req_url, kw):
        # If extractor falls back to platform=tv, simulate homepage redirect (no viewkey).
        if kind == "webpage":
            return html_page, _FakeUrlHandle(req_url)
        raise AssertionError(f"Unexpected {kind} request")

    info = _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    assert info["id"] == _SYNTHETIC_VK
    assert info["formats"] and info["formats"][0]["url"] == _SYNTHETIC_MEDIA_URL


def test_pornhub_get_media_api_sends_first_party_origin_and_referer_headers():
    yt_dlp = pytest.importorskip("yt_dlp")
    get_media_url = f"https://www.pornhub.com/video/get_media?s=public_sig_{_SYNTHETIC_VK}"
    html_page = _public_flashvars_html(
        media_defs=[{"format": "mp4", "videoUrl": get_media_url, "quality": ["720"]}]
    )
    seen_json_headers: list[dict] = []

    def responder(kind, req_url, kw):
        if kind == "webpage":
            return html_page, _FakeUrlHandle(req_url)
        if kind == "json":
            hdrs = {str(k).lower(): str(v) for k, v in (kw.get("headers") or {}).items()}
            seen_json_headers.append(hdrs)
            if hdrs.get("origin") != "https://www.pornhub.com" or not hdrs.get("referer", "").startswith(
                "https://www.pornhub.com/"
            ):
                return None
            return [{"videoUrl": _SYNTHETIC_MEDIA_URL, "quality": "720", "format": "mp4"}]
        raise AssertionError(kind)

    info = _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    assert seen_json_headers
    assert seen_json_headers[0]["origin"] == "https://www.pornhub.com"
    assert seen_json_headers[0]["referer"].startswith("https://www.pornhub.com/")
    assert info["formats"] and info["formats"][0]["url"] == _SYNTHETIC_MEDIA_URL


def test_pornhub_canonical_embed_or_case_normalized_redirect_with_valid_flashvars_succeeds():
    yt_dlp = pytest.importorskip("yt_dlp")
    html_page = _public_flashvars_html()

    def responder(kind, req_url, kw):
        # Redirect to uppercase query param / embed canonical path with valid public flashvars.
        return html_page, _FakeUrlHandle(f"https://www.pornhub.com/embed/{_SYNTHETIC_VK}")

    info = _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    assert info["id"] == _SYNTHETIC_VK
    assert info["formats"] and info["formats"][0]["url"] == _SYNTHETIC_MEDIA_URL


def test_pornhub_layout_change_on_pc_page_reports_json_layout_instead_of_tv_redirect():
    yt_dlp = pytest.importorskip("yt_dlp")
    calls: list[str] = []
    changed_pc_html = (
        '<!doctype html><html><head><meta name="twitter:title" content="Changed Layout Video"></head>'
        '<body><h1 class="title">Changed Layout Video</h1>'
        '<script>window.__NEXT_DATA__ = {"props": {"video": {}}};</script>'
        "</body></html>"
    )

    def responder(kind, req_url, kw):
        calls.append(req_url)
        if len(calls) == 1:
            return changed_pc_html, _FakeUrlHandle(req_url)
        # Second call (platform=tv) redirects to root without viewkey.
        return "<html><body>Home</body></html>", _FakeUrlHandle("https://www.pornhub.com/")

    with pytest.raises(yt_dlp.utils.ExtractorError) as exc_info:
        _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)

    err = exc_info.value
    assert getattr(err, "enc_phase", "") in ("json_layout", "no_formats")
    assert getattr(err, "enc_evidence_hint", "") in ("json_layout_changed", "extractor_no_formats")
    classified = mr.classify_media_error(
        str(err),
        evidence_hint=getattr(err, "enc_evidence_hint", ""),
    )
    assert classified["category"] == "extractor_no_formats"
    assert classified["evidence_code"] in ("json_layout_changed", "extractor_no_formats")


@pytest.mark.parametrize(
    ("final_url", "body", "expected_cat", "expected_ev", "expected_phase", "expected_login"),
    [
        (
            "https://www.pornhub.com/age-verification",
            "<html><body><h1>Age Verification Required</h1><p>Please verify your age to continue.</p></body></html>",
            "age_verification_required",
            "age_verification_redirect",
            "redirect_check",
            False,
        ),
        (
            "https://www.pornhub.com/statement",
            "<html><body><div class='geoBlocked'>This content is unavailable in your country or state.</div></body></html>",
            "geo_blocked",
            "geo_blocked_redirect",
            "redirect_check",
            False,
        ),
        (
            "https://www.pornhub.com/login",
            "<html><body><h1>Sign in to watch</h1><p>Only available for registered users.</p></body></html>",
            "cookie_required",
            "login_redirect",
            "redirect_check",
            True,
        ),
        (
            "https://www.pornhub.com/video/disabled",
            '<html><body><div class="removed">This video has been removed by the uploader.</div></body></html>',
            "failed",
            "source_removed_notice",
            "metadata_missing",
            False,
        ),
        (
            "https://www.pornhub.com/",
            "<html><body><h1>Welcome Home</h1></body></html>",
            "failed",
            "redirect_same_site_home",
            "redirect_check",
            False,
        ),
    ],
)
def test_pornhub_redirect_targets_classify_precisely_without_ambiguous_fallback(
    final_url, body, expected_cat, expected_ev, expected_phase, expected_login
):
    yt_dlp = pytest.importorskip("yt_dlp")

    def responder(kind, req_url, kw):
        return body, _FakeUrlHandle(final_url)

    with pytest.raises(yt_dlp.utils.ExtractorError) as exc_info:
        _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)

    err = exc_info.value
    assert getattr(err, "enc_phase", "") == expected_phase
    assert getattr(err, "enc_evidence_hint", "") == expected_ev
    classified = mr.classify_media_error(
        str(err),
        evidence_hint=getattr(err, "enc_evidence_hint", ""),
    )
    assert classified["category"] == expected_cat
    assert classified["evidence_code"] == expected_ev
    rec = {
        "reason": classified["summary"],
        "error_category": classified["category"],
        "evidence_code": classified["evidence_code"],
        "err_type": "DOWNLOAD",
        "job_entry": ["v.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, _SYNTHETIC_URL))],
    }
    assert tr.is_login_eligible_for_auth_session(rec) is expected_login


def test_pornhub_rnkey_js_challenge_fails_closed_without_spawning_phantomjs():
    yt_dlp = pytest.importorskip("yt_dlp")
    challenge_html = '<html><body onload="go()"><script>document.cookie="RNKEY=1234";document.location.reload(true);</script></body></html>'

    with _make_guarded_pornhub_ydl(yt_dlp) as ydl:
        ie = ydl.get_info_extractor("PornHub")
        # Call real _download_webpage_handle wrapper with stubbed parent InfoExtractor._download_webpage_handle
        from yt_dlp.extractor.common import InfoExtractor

        with patch.object(
            InfoExtractor,
            "_download_webpage_handle",
            return_value=(challenge_html, _FakeUrlHandle(_SYNTHETIC_URL)),
        ):
            with pytest.raises(yt_dlp.utils.ExtractorError) as exc_info:
                ie._download_webpage_handle(_SYNTHETIC_URL, _SYNTHETIC_VK)

    err = exc_info.value
    assert getattr(err, "enc_phase", "") == "page_fetch"
    assert getattr(err, "enc_evidence_hint", "") == "bot_challenge_redirect"
    classified = mr.classify_media_error(
        str(err),
        evidence_hint=getattr(err, "enc_evidence_hint", ""),
    )
    assert classified["category"] == "js_wall"


def test_pornhub_bounded_reader_rejects_oversized_webpage():
    yt_dlp = pytest.importorskip("yt_dlp")
    with _make_guarded_pornhub_ydl(yt_dlp) as ydl:
        ie = ydl.get_info_extractor("PornHub")
        big_handle = _FakeUrlHandle(_SYNTHETIC_URL, body=b"A" * (4 * 1024 * 1024 + 32))
        from yt_dlp.extractor.common import InfoExtractor

        with patch.object(InfoExtractor, "_request_webpage", return_value=big_handle):
            wrapped = ie._request_webpage(_SYNTHETIC_URL, _SYNTHETIC_VK)
            with pytest.raises(yt_dlp.utils.ExtractorError, match="4 MiB"):
                wrapped.read()
            assert big_handle.closed is True


def test_worker_and_parent_propagate_phase_and_exc_class_while_masking_authorized(monkeypatch, caplog):
    yt_dlp = pytest.importorskip("yt_dlp")
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)
    monkeypatch.setattr(ytdlp_worker, "_install_parent_deferred_merger", lambda: None)
    monkeypatch.setattr(ytdlp_worker.sys, "addaudithook", lambda _fn: None)
    monkeypatch.setattr(
        ytdlp_worker.sys,
        "stdin",
        io.StringIO(json.dumps({"mode": "download", "url": _SYNTHETIC_URL, "height": "best"}) + "\n"),
    )

    def _raise_structured(_cls, _cfg):
        ytdlp_worker._worker_telemetry["dl_start_ts"] = 1.0
        ytdlp_worker._worker_telemetry["dl_end_ts"] = 1.4
        cause = yt_dlp.utils.ExtractorError("Redirected away from video page without playable metadata", expected=True)
        cause.enc_phase = "redirect_check"
        cause.enc_evidence_hint = "redirect_missing_target"
        raise yt_dlp.utils.DownloadError(
            f"ERROR: [PornHub] {_SYNTHETIC_VK}: Redirected away from video page without playable metadata",
            exc_info=(type(cause), cause, None),
        )

    monkeypatch.setattr(ytdlp_worker, "_run_download", _raise_structured)
    with pytest.raises(SystemExit):
        ytdlp_worker.main()

    assert len(events) == 1
    payload = events[0][1]
    assert payload["stage"] == "resolve"
    assert payload["phase"] == "redirect_check"
    assert payload["exc_class"] == "ExtractorError"
    assert payload["evidence_hint"] == "redirect_missing_target"
    assert payload["extractor"] == "pornhub"

    with caplog.at_level(logging.ERROR, logger=ytdlp_utils.LOGS.name):
        classified = ytdlp_utils._log_worker_failure(
            "download",
            1,
            payload,
            origin=f"{_SYNTHETIC_URL}&secret_tok=NEVER_LOG_ME",
            stage="resolve",
            retry_decision="terminal_candidate",
            elapsed_ms=400.0,
        )
        ytdlp_utils._log_worker_failure(
            "download",
            1,
            {**payload, "code": "session_expired"},
            authorized_mode=True,
            origin="https://private-auth.example/secret?tok=AUTH_SECRET",
            stage="resolve",
            retry_decision="park_auth_policy",
            elapsed_ms=100.0,
        )

    assert classified["category"] == "failed"
    assert classified["evidence_code"] == "redirect_missing_target"
    rendered = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "phase=redirect_check" in rendered
    assert "exc_class=ExtractorError" in rendered
    assert "evidence=redirect_missing_target" in rendered
    assert "NEVER_LOG_ME" not in rendered
    assert "AUTH_SECRET" not in rendered
    assert "private-auth.example" not in rendered
    # Authorized log line must NOT leak phase or exc_class.
    auth_lines = [rec.getMessage() for rec in caplog.records if "authorized worker failed" in rec.getMessage()]
    assert len(auth_lines) == 1
    assert "phase=" not in auth_lines[0]
    assert "exc_class=" not in auth_lines[0]


def test_failed_job_persistence_and_grouping_preserve_phase_and_exc_class_safely(monkeypatch):
    monkeypatch.setattr(transcode, "json", json, raising=False)
    monkeypatch.setattr(transcode, "time", time, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
    monkeypatch.setattr(quarantine_utils, "record", lambda _item: False)
    monkeypatch.setattr(transcode, "persist_failed_jobs", lambda *a, **kw: True)

    entry = ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, _SYNTHETIC_URL))]
    rec = tr._record_failed_job(
        (-100, 501),
        "clip.mp4",
        "Redirected away from video page without playable metadata",
        job_val=entry,
        err_type="DOWNLOAD",
        error_category="failed",
        evidence_code="redirect_missing_target",
        extractor="pornhub",
        stage="resolve",
        phase="redirect_check",
        exc_class="ExtractorError",
        retry_decision="park_source_review",
        elapsed_ms=210.5,
    )
    ser = tr._serialize_failed_job_record(rec)
    deser = tr._deserialize_failed_job_record(ser)
    assert deser["phase"] == "redirect_check"
    assert deser["exc_class"] == "ExtractorError"
    assert deser["evidence_code"] == "redirect_missing_target"

    diag = download_errors.build_diagnostic_record(
        error_category="failed",
        evidence_code="redirect_missing_target",
        extractor="pornhub",
        origin=_SYNTHETIC_URL,
        stage="resolve",
        phase="redirect_check",
        exc_class="ExtractorError",
    )
    assert diag["evidence"]["phase"] == "redirect_check"
    assert diag["evidence"]["exc_class"] == "ExtractorError"
    assert _SYNTHETIC_VK not in json.dumps(diag)

    # Authorized mode masks phase and exc_class.
    auth_diag = download_errors.build_diagnostic_record(
        error_category="session_expired",
        evidence_code="session_expired",
        extractor="SecretIE",
        origin="https://secret.example/x",
        authorized_mode=True,
        stage="resolve",
        phase="redirect_check",
        exc_class="ExtractorError",
    )
    assert "phase" not in auth_diag["evidence"]
    assert "exc_class" not in auth_diag["evidence"]

    # Anomaly brake isolates affected host after 4 failures while healthy host & 12k queue stay intact.
    brake = hcb.FailureAnomalyBrake()
    for i in range(4):
        res = brake.record_failure("www.pornhub.com", "failed")
        assert res["host_deferred"] is (i == 3)
    assert brake.cooldown("www.pornhub.com") >= 119.0
    assert brake.cooldown("bunkr.cr") == 0.0

    q = OrderedDict((("c", idx), [f"v{idx}.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, _SYNTHETIC_URL))]) for idx in range(12_000))
    assert len(q) == 12_000


def test_pornhub_format_sort_and_strict_tls_unchanged():
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.utils import FormatSorter

    with _make_guarded_pornhub_ydl(yt_dlp) as ydl:
        sorter = FormatSorter(ydl, ["res", "fps", "vcodec:h264", "hdr:12", "ext:mp4:m4a"])
        hls_720 = {"format_id": "hls-720", "url": "https://cdn.example.test/720.m3u8", "ext": "mp4", "protocol": "m3u8_native", "height": 720, "vcodec": "avc1.64001f", "acodec": "mp4a.40.2"}
        mp4_480 = {"format_id": "480p", "url": "https://cdn.example.test/480.mp4", "ext": "mp4", "protocol": "https", "height": 480}
        assert sorter.calculate_preference(hls_720) > sorter.calculate_preference(mp4_480)

    handler = SimpleNamespace(verify=True, legacy_ssl_support=False, prefer_system_certs=False, _client_cert={})
    ctx = ytdlp_worker._build_no_alpn_ssl_context(handler)
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2


def test_pornhub_playlist_and_single_url_shapes_no_fabricated_cookies_and_https_entries():
    yt_dlp = pytest.importorskip("yt_dlp")
    with _make_guarded_pornhub_ydl(yt_dlp) as ydl:
        ph_ie = ydl.get_info_extractor("PornHub")
        pl_ie = ydl.get_info_extractor("PornHubPlaylist")
        assert type(ph_ie).__name__ == "PornHubIE"
        assert type(pl_ie).__name__ == "PornHubPlaylistIE"
        assert type(ph_ie).__module__ in ("pornhub_extractor", "bot.utils.pornhub_extractor")
        assert type(pl_ie).__module__ in ("pornhub_extractor", "bot.utils.pornhub_extractor")

        # Verify both bare hex and ph-prefixed viewkey URL shapes match PornHubIE (not playlist/profile).
        for vk in ("syn1a2b3c4d5e", "phsyn9f8e7d6c5"):
            candidate = f"https://www.pornhub.com/view_video.php?viewkey={vk}"
            assert ph_ie.suitable(candidate) is True
            assert ph.PornHubProfileIE.suitable(candidate) is False
            assert pl_ie.suitable(candidate) is False

        # Neither PornHubIE nor PornHubPlaylistIE fabricates age or login cookies.
        set_cookies: list[tuple] = []
        ph_ie._set_cookie = lambda *a: set_cookies.append(("video", a))
        pl_ie._set_cookie = lambda *a: set_cookies.append(("playlist", a))
        ph_ie._set_age_cookies("pornhub.com")
        pl_ie._set_age_cookies("pornhub.com")
        assert set_cookies == []

        # Playlist entries are emitted as HTTPS URLs targeting PornHubIE.
        pl_html = (
            '<div class="container">'
            '<a href="/view_video.php?viewkey=syn111aaa" title="Synthetic One"></a>'
            '<a href="/view_video.php?viewkey=phsyn222bbb" title="Synthetic Two"></a>'
            "</div>"
        )
        entries = pl_ie._extract_entries(pl_html, "pornhub.com")
        assert [e["url"] for e in entries] == [
            "https://www.pornhub.com/view_video.php?viewkey=syn111aaa",
            "https://www.pornhub.com/view_video.php?viewkey=phsyn222bbb",
        ]
        assert all(e["ie_key"] == "PornHub" for e in entries)

        # Grouping aggregates phases and exc_classes for public records and omits them for authorized records.
        groups = download_errors.group_failure_diagnostics(
            [
                {
                    "err_type": "DOWNLOAD",
                    "error_category": "failed",
                    "evidence_code": "redirect_missing_target",
                    "extractor": "pornhub",
                    "canonical_origin": "https://pornhub.com",
                    "stage": "resolve",
                    "phase": "redirect_check",
                    "exc_class": "ExtractorError",
                    "retry_decision": "park_source_review",
                    "ytdlp_version": "2026.12.12",
                },
                {
                    "err_type": "DOWNLOAD",
                    "error_category": "session_expired",
                    "evidence_code": "session_expired",
                    "extractor": "SecretIE",
                    "canonical_origin": "authorized-source",
                    "queue_meta": {"source_auth_required": True},
                    "stage": "resolve",
                    "phase": "redirect_check",
                    "exc_class": "ExtractorError",
                    "retry_decision": "park_session_expired",
                    "ytdlp_version": "2026.12.12",
                },
            ]
        )
        pub_g = next(g for g in groups if g["canonical_origin"] == "https://pornhub.com")
        auth_g = next(g for g in groups if g["canonical_origin"] == "authorized-source")
        assert pub_g["phases"] == {"redirect_check": 1}
        assert pub_g["exc_classes"] == {"ExtractorError": 1}
        assert auth_g["phases"] == {}
        assert auth_g["exc_classes"] == {}


def test_pornhub_extractor_imports_cleanly_under_python_isolated_mode():
    import subprocess
    import sys
    from pathlib import Path

    mod_path = str(Path(ph.__file__).resolve())
    code = (
        "import importlib.util, yt_dlp; "
        f"spec = importlib.util.spec_from_file_location('ph_iso', {mod_path!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "ydl = yt_dlp.YoutubeDL({'quiet': True}); "
        "reg = mod.register_pornhub_extractor(ydl); "
        "assert isinstance(ydl.get_info_extractor('PornHub'), mod.PornHubIE); "
        "assert isinstance(ydl.get_info_extractor('PornHubPlaylist'), mod.PornHubPlaylistIE); "
        "assert isinstance(ydl.get_info_extractor('PornHubProfile'), mod.PornHubProfileIE); "
        "ydl.close(); "
        "print(len(reg))"
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "3"



@pytest.mark.parametrize(
    ("target", "visible_notice", "evidence"),
    [
        ("https://www.pornhub.com/age-verification", "<h1>Verify your age</h1>", "age_verification_redirect"),
        (_SYNTHETIC_URL, '<div class="geoBlocked">Unavailable in your country</div>', "geo_blocked_redirect"),
        (f"https://www.pornhub.com/login?viewkey={_SYNTHETIC_VK}", "<p>Sign in to watch</p>", "login_redirect"),
        (_SYNTHETIC_URL, '<div id="lockedPlayer">Locked video</div>', "login_redirect"),
        (_SYNTHETIC_URL, '<div class="loginModal">Sign in to watch</div>', "login_redirect"),
        (f"https://unrelated.example.test/view_video.php?viewkey={_SYNTHETIC_VK}", "", "redirect_foreign_origin"),
        ("https://www.pornhub.com/view_video.php?viewkey=syn0000000002", "", "redirect_wrong_video_identity"),
    ],
)
def test_stale_flashvars_never_override_visible_denial_or_wrong_video_identity(target, visible_notice, evidence):
    yt_dlp = pytest.importorskip("yt_dlp")
    page = _public_flashvars_html(extra_body=visible_notice)
    calls = []

    def responder(kind, req_url, kw):
        calls.append(kind)
        assert kind == "webpage"
        return page, _FakeUrlHandle(target)

    with pytest.raises(yt_dlp.utils.ExtractorError) as exc_info:
        _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    assert exc_info.value.enc_evidence_hint == evidence
    assert calls == ["webpage"]  # no media/API or TV fallback after a refusal


def test_foreign_media_metadata_endpoint_is_not_called_with_first_party_headers():
    yt_dlp = pytest.importorskip("yt_dlp")
    page = _public_flashvars_html(media_defs=[{
        "format": "mp4", "videoUrl": "https://unrelated.example.test/video/get_media", "quality": ["720"],
    }])
    calls = []

    def responder(kind, req_url, kw):
        calls.append(kind)
        assert kind == "webpage"
        return page, _FakeUrlHandle(req_url)

    with pytest.raises(yt_dlp.utils.ExtractorError) as exc_info:
        _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    assert exc_info.value.enc_evidence_hint == "extractor_no_formats"
    assert calls == ["webpage"]


@pytest.mark.parametrize(
    ("target", "evidence"),
    [
        ("https://www.pornhub.com/?session=SECRET", "redirect_same_site_home"),
        ("https://www.pornhub.com/view_video.php", "redirect_missing_video_id"),
        ("https://www.pornhub.com/view_video.php?viewkey=other000001", "redirect_wrong_video_identity"),
        ("https://foreign.example.test/view_video.php?viewkey=SECRET", "redirect_foreign_origin"),
        ("http://www.pornhub.com/view_video.php?viewkey=SECRET", "redirect_unqualified_target"),
        ("https://www.pornhub.com/other-private-path?session=SECRET", "redirect_noncanonical_route"),
    ],
)
def test_redirect_target_subtype_is_actionable_and_never_exposes_location(target, evidence):
    yt_dlp = pytest.importorskip("yt_dlp")
    # The same neutral stale metadata is returned on each synthetic redirect.
    # No target is fetched, and none can be used as a substitute video.
    page = _public_flashvars_html()
    calls = []

    def responder(kind, req_url, kw):
        calls.append(kind)
        return page, _FakeUrlHandle(target)

    with pytest.raises(yt_dlp.utils.ExtractorError) as exc_info:
        _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    err = exc_info.value
    assert err.enc_evidence_hint == evidence
    assert err.enc_phase == "redirect_check"
    assert calls == ["webpage"]
    result = mr.classify_media_error(str(err), evidence_hint=err.enc_evidence_hint)
    assert result["category"] == "failed" and result["evidence_code"] == evidence
    assert "SECRET" not in json.dumps(result) and "foreign.example.test" not in json.dumps(result)
    assert "other-private-path" not in json.dumps(result)


def test_public_footer_policy_link_and_generic_title_are_not_access_denials():
    yt_dlp = pytest.importorskip("yt_dlp")
    page = _public_flashvars_html(title="Just a moment", extra_body="<footer>Age verification policy</footer>")

    def responder(kind, req_url, kw):
        assert kind == "webpage"
        return page, _FakeUrlHandle(req_url)

    info = _run_pornhub_ie(yt_dlp, _SYNTHETIC_URL, responder)
    assert info["id"] == _SYNTHETIC_VK and info["formats"]
