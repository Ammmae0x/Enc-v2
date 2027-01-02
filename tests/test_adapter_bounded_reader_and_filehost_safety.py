"""Regression tests for engine_adapters._BoundedResponseReader and filehost metadata guards."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from bot.utils import engine_adapters as ea
from bot.utils import filehost_extractors as fe


def test_engine_adapters_bounded_reader_preserves_every_byte_on_incremental_reads():
    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 10
    reader = ea._BoundedResponseReader(io.BytesIO(payload), limit=1024)
    out = bytearray()
    assert reader.read(0) == b""
    while True:
        chunk = reader.read(7)
        if not chunk:
            break
        out.extend(chunk)
    assert bytes(out) == payload


def test_engine_adapters_bounded_reader_enforces_cumulative_limit_and_closes():
    from yt_dlp.utils import ExtractorError

    closed = False

    class _Stream:
        headers = {}

        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def read(self, amt: int | None = None) -> bytes:
            return self._buf.read() if amt is None else self._buf.read(amt)

        def close(self) -> None:
            nonlocal closed
            closed = True

    reader = ea._BoundedResponseReader(_Stream(b"A" * 200), limit=100)
    assert len(reader.read(60)) == 60
    assert closed is False
    with pytest.raises(ExtractorError, match="limit"):
        reader.read(60)
    assert closed is True


def test_engine_adapters_bounded_reader_allows_exact_limit():
    payload = b"B" * 100
    reader = ea._BoundedResponseReader(io.BytesIO(payload), limit=100)
    assert reader.read(50) + reader.read(50) + reader.read(50) == payload


@pytest.mark.parametrize("resp", ["oops", [], {"data": None}, {"data": ["x"]}, {"data": {}}])
def test_gofile_guest_token_rejects_malformed_json_shapes(resp):
    from yt_dlp.utils import ExtractorError

    ie = fe.GofileIE()
    ie._download_json = lambda *a, **kw: resp
    with pytest.raises(ExtractorError, match="account token"):
        ie._get_guest_token("Mozilla/5.0", force_refresh=True)


@pytest.mark.parametrize("signed", [None, "bad", [], {"token": "only"}])
def test_bunkr_signed_cdn_rejects_malformed_json_shapes(signed):
    from yt_dlp.utils import ExtractorError

    ie = fe.BunkrIE()
    ie._download_json = lambda *a, **kw: signed
    with pytest.raises(ExtractorError, match="incomplete token"):
        ie._resolve_signed_cdn(
            "https://cdn.example.test/file.mp4",
            "https://bunkr.example.test/sign",
            "bunkr.example.test",
            "slug",
            "ua",
        )


def test_filester_accepts_uppercase_https_server_scheme():
    yt_dlp = pytest.importorskip("yt_dlp")
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        ie = fe.FilesterIE(ydl)
        ie._download_webpage = lambda *a, **kw: (
            '<meta property="og:title" content="clip.mp4">'
            '<script>const file = "f1";</script>'
        )
        ie._download_json = lambda *a, **kw: {
            "name": "clip.mp4",
            "server": "HTTPS://cdn-upper.example.test/",
            "file": "f1",
            "token": "tok1",
        }
        info = ie._real_extract("https://filester.me/d/abc123")
    assert info["url"].lower().startswith("https://cdn-upper.example.test/v2/f1?")


def test_pixeldrain_list_reports_429_rate_limit():
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    from yt_dlp.utils import ExtractorError

    ie = fe.PixeldrainListIE() if hasattr(fe, "PixeldrainListIE") else ea.PixeldrainListIE()
    ie._match_valid_url = lambda _u: SimpleNamespace(group=lambda k: {"host": "pixeldrain.com", "id": "list1"}[k])

    def _boom(*a, **kw):
        err = YdlHTTPError(SimpleNamespace(status=429, reason="Too Many Requests", url="https://pixeldrain.com/api/list/list1", headers={}, close=lambda: None))
        raise ExtractorError("HTTP Error 429", cause=err, expected=True)

    ie._download_json = _boom
    with pytest.raises(ExtractorError, match="429"):
        ie._real_extract("https://pixeldrain.com/l/list1")


def test_pmvhaven_handles_http_410_gone():
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    from yt_dlp.utils import ExtractorError

    vid = "a" * 24
    ie = ea.PmvHavenIE()
    ie._match_id = lambda _u: vid

    def _boom(*a, **kw):
        err = YdlHTTPError(SimpleNamespace(status=410, reason="Gone", url=f"https://pmvhaven.com/api/videos/{vid}", headers={}, close=lambda: None))
        raise ExtractorError("HTTP Error 410", cause=err, expected=True)

    ie._download_json = _boom
    with pytest.raises(ExtractorError, match="410"):
        ie._real_extract(f"https://pmvhaven.com/videos/{vid}")


def test_kvs_html5_adapter_omits_referer_when_redirect_lands_on_no_referer_domain(monkeypatch):
    if not ea._NO_REFERER_DOMAINS:
        pytest.skip("No _NO_REFERER_DOMAINS configured")
    no_ref_host = sorted(ea._NO_REFERER_DOMAINS)[0]
    ie = ea.KvsHtml5AdapterIE()
    monkeypatch.setattr(ea, "_match_kvs_fallback_host", lambda _u: "regular.example.test")
    page = '<video><source src="https://cdn.example.test/video.mp4" type="video/mp4"></video>'
    ie._download_webpage_handle = lambda *a, **kw: (
        page,
        SimpleNamespace(url=f"https://{no_ref_host}/videos/1", headers={"Content-Type": "text/html"}),
    )
    info = ie._real_extract("https://regular.example.test/videos/1")
    assert "Referer" not in info["http_headers"]
