"""Source result links are tied to the immutable queue job and never expose access data."""
from types import MappingProxyType

import pytest

from bot.utils.result_source_link import result_source_url, safe_public_result_url
from bot.utils.source_session_manager import AUTH_META_KEYS, is_queue_meta_auth_required
from bot.workers.auto.pipeline_context import UploadJobContext, _utf16_len, build_encode_stats_html


def _entry(url, mode="yt-dlp"):
    return ["neutral.mkv", (123, None), ("", "", (mode, "None"), None, (True, url))]


def test_source_for_selected_collection_item_is_canonical_page():
    row = _entry("https://cdn.example.com/media.mp4?X-Amz-Signature=private")
    assert result_source_url(row, {"yt_url": "https://example.com/watch?v=abc&list=xyz"}) == (
        "https://example.com/watch?v=abc&list=xyz"
    )
    assert result_source_url(row, {"yt_url": "https://example.com/watch?token=private"}) is None


def test_url_job_uses_its_intake_url_and_telegram_never_inherits_metadata():
    url = "https://example.com/media/file.mp4"
    assert result_source_url(_entry(url, "aria2"), {"yt_url": "https://example.com/stale"}) == url
    assert result_source_url(_entry(None), {"yt_url": url}) is None
    assert result_source_url(_entry("magnet:?xt=urn:btih:test"), {"yt_url": url}) is None
    assert result_source_url(None, {"yt_url": url}) is None


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "file:///etc/passwd", "https://user:password@example.com/a",
    "https://example.com/a?access_token=private", "https://example.com/a?X-Amz-Signature=private",
    "https://example.com/a?signature=private", "https://example.com/a?unrecognized=opaque",
    "https://example.com/token/private", "https://example.com/token=private", "https://example.com/%74oken/private",
    "https://example.com/a#access_token=secret", "https://localhost/a", "http://127.0.0.1/a",
    "http://0x7f000001/a", "http://224.0.0.1/a", "https://localhost.localdomain/a", "http://[::1]/a", "http://10.1.2.3/a", "http://100.64.0.1/a",
    "https://service.railway.internal/a", "https://example.com\\@host.com/a",
    "https://example.com/a%0a", "https://example.com/a?v=%0A", "https://example.com:bad/a",
    "https://example.com/a?v=https%3A%2F%2Fother.example.com", "https://example.com/" + "x" * 2048,
])
def test_unsafe_or_capability_urls_never_render(url):
    assert safe_public_result_url(url) is None
    result = build_encode_stats_html("neutral.mkv", 100, 50, "50%", ["• Uploaded"], source_url=url)
    assert "Source Link" not in result and "href=" not in result


@pytest.mark.parametrize("url", [
    "https://example.com/watch?v=abc&list=xyz",
    "https://example.com/videos/abc",
    "http://example.com/clip.mp4",
    "https://8.8.8.8/media/abc",
    "https://example.com/watch?viewkey=public-123",
])
def test_public_source_urls_are_preserved_exactly(url):
    assert safe_public_result_url(url) == url


def test_clickable_html_link_is_preserved_when_details_are_trimmed():
    url = "https://example.com/watch?v=abc&list=xyz"
    stats = build_encode_stats_html("neutral.mkv", 100, 50, "50%", ["long 😃" * 900] * 3,
                                  source_url=url)
    assert '<a href="https://example.com/watch?v=abc&amp;list=xyz">Source Link</a>' in stats
    assert _utf16_len(stats) <= 4096 and "Encode Complete" in stats
    assert "Source Link" not in build_encode_stats_html("neutral", 1, 1, "0%", [])


def test_overlap_snapshot_uses_its_own_intake_even_after_original_queue_changes():
    row = _entry("https://example.com/one")
    metadata = {"yt_url": "https://example.com/watch?v=one"}
    ctx = UploadJobContext(queue_id=(123, 456), chat_id=123, target_chat_id=123,
                           target_c_id=123, enc_id="x", name="neutral.mkv",
                           fname="neutral.mkv", out="output.mkv", job_val=row, meta=metadata)
    row[2] = ("", "", ("yt-dlp", "None"), None, (True, "https://example.com/two"))
    metadata["yt_url"] = "https://example.com/watch?v=two"
    assert result_source_url(ctx.job_val, ctx.meta) == "https://example.com/watch?v=one"


@pytest.mark.parametrize("marker", AUTH_META_KEYS)
@pytest.mark.parametrize("value", [True, False, None, ""])
@pytest.mark.parametrize("readonly", [False, True])
def test_authorized_source_page_never_appears_in_delivery_result(marker, value, readonly):
    row = _entry("https://example.com/media/private-page")
    metadata = {marker: value, "yt_url": "https://example.com/watch?v=private-fixture"}
    meta = MappingProxyType(metadata) if readonly else metadata
    assert is_queue_meta_auth_required(meta)
    assert result_source_url(row, meta) is None
    result = build_encode_stats_html("neutral.mkv", 100, 50, "50%", ["Uploaded"],
                                    source_url=result_source_url(row, meta))
    assert "Source Link" not in result and "private-fixture" not in result


def test_authorized_overlap_snapshot_never_falls_back_to_public_link():
    row = _entry("https://example.com/media/private-page")
    metadata = {"source_auth_origin": None, "yt_url": "https://example.com/watch?v=private-fixture"}
    ctx = UploadJobContext(queue_id=(123, 456), chat_id=123, target_chat_id=123,
                           target_c_id=123, enc_id="x", name="neutral.mkv",
                           fname="neutral.mkv", out="output.mkv", job_val=row, meta=metadata)
    metadata.clear()
    assert is_queue_meta_auth_required(ctx.meta)
    assert result_source_url(ctx.job_val, ctx.meta) is None


@pytest.mark.parametrize("url,public", [
    ("https://example.com/watch;jsessionid=fixture", False),
    ("https://example.com/%2574oken/fixture", False),
    ("https://example.com/access_token/fixture", False),
    ("https://example.com/item;auth=fixture", False),
    ("https://example.com/a?id=public%26token%3Dfixture", False),
    ("https://example.com/a?v=%2574oken%253Dfixture", False),
    ("https://example.com/token%3Afixture", False),
    ("https://example.com/path%ZZ", False),
    ("https://example.com/watch?v=abc&list=xyz", True),
    ("https://example.com/public%20video.mp4", True),
    ("https://example.com/watch?id=abc;size=large", True),
    ("https://example.com/watch;size=large?v=abc", True),
    ("https://example.com/a?utm_source=summer%20campaign", True),
    ("https://example.com/%D8%A7%D8%AE%D8%AA%D8%A8%D8%A7%D8%B1", True),
])
def test_public_source_links_reject_nested_or_embedded_credential_patterns(url, public):
    result = safe_public_result_url(url)
    assert result == (url if public else None)
