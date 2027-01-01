"""Offline regression and stress tests for PornHub profile extraction and large-batch queue enqueuing."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.utils import pornhub_extractor as ph
from bot.utils import ytdlp_utils as yt
from bot.utils import ytdlp_worker as worker
from bot.web import intake
from bot.workers.handlers import queue as qfacade
from bot.workers.handlers import queue_enqueue as qe


def _dummy_ydl(params=None):
    return SimpleNamespace(
        params=params or {},
        cookiejar=None,
        Styles=SimpleNamespace(EMPHASIS=""),
        _format_err=lambda msg, *a, **kw: msg,
        report_warning=lambda *a, **kw: None,
        to_screen=lambda *a, **kw: None,
    )


def _render_ph_page(
    *,
    title: str,
    cards: list[tuple[str, str, str]],
    page_num: int,
    max_page: int,
    sidebar_vk: str = "side999999999",
    section_id: str = "mostRecentVideosSection",
    disable_next: bool = False,
    more_data_url: str = "",
) -> str:
    li_html = []
    for vk, name, dur in cards:
        # Deliberately alternate attribute ordering (title before href vs href before title)
        if int(vk[-1]) % 2 == 0:
            anchor = f'<a title="{name}" href="/view_video.php?viewkey={vk}">'
        else:
            anchor = f'<a href="http://de.pornhub.com/view_video.php?viewkey={vk}&utm_source=x" title="{name}">'
        li_html.append(
            f'<li class="pcVideoListItem videoblock" data-video-vkey="{vk}">'
            f'{anchor}<span class="title">{name}</span></a>'
            f'<var class="duration">{dur}</var></li>'
        )
    next_cls = "page_next disabled" if disable_next else "page_next"
    next_href = "" if disable_next else f"/model/test-creator/videos?page={page_num + 1}"
    page_links = " ".join(
        f'<li><a href="/model/test-creator/videos?page={p}">{p}</a></li>'
        for p in range(1, max_page + 1)
    )
    more_btn = (
        f'<button id="moreDataBtn" data-url="{more_data_url}">More</button>'
        if more_data_url
        else ""
    )
    return f"""
    <html>
      <head>
        <title>{title} Porn Videos | Pornhub.com</title>
        {"" if disable_next or page_num >= max_page else f'<link rel="next" href="/model/test-creator/videos?page={page_num + 1}">'}
      </head>
      <body>
        <div class="container">
          <h1>{title} <span>Verified Model</span></h1>
          <div class="recommendedVideos">
            <ul class="videos">
              <li class="videoblock" data-video-vkey="{sidebar_vk}">
                <a href="/view_video.php?viewkey={sidebar_vk}" title="Sidebar Promo"></a>
              </li>
            </ul>
          </div>
          <div id="profileVideos">
            <ul id="{section_id}" class="videos">
              {"".join(li_html)}
            </ul>
            {more_btn}
            <div class="pagination3">
              <ul>
                {page_links}
                <li class="{next_cls}"><a href="{next_href}">Next</a></li>
              </ul>
            </div>
          </div>
          <div class="sidebar">
            <a href="/view_video.php?viewkey=ads888888888" title="Ad Video"></a>
          </div>
          <script>
            var fake = '<a href="/view_video.php?viewkey=scr777777777" title="Script Trap"></a>';
          </script>
        </div>
      </body>
    </html>
    """


# ---------------------------------------------------------------------------
# 1. URL classification across all PornHub variants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.pornhub.com/model/lina-migurt", True),
        ("https://www.pornhub.com/model/lina-migurt/videos", True),
        ("https://www.pornhub.com/model/lina-migurt/videos/upload", True),
        ("Https://de.pornhub.com/pornstar/some-star", True),
        ("https://www.pornhub.com/pornstar/some-star/videos", True),
        ("https://www.pornhub.com/channels/some-channel", True),
        ("https://www.pornhub.com/users/some-user", True),
        ("https://www.pornhub.com/playlist/12345678", True),
        ("https://www.pornhub.com/view_video.php?viewkey=6b2bc67641649", False),
    ],
)
def test_looks_like_collection_url_pornhub_variants(url, expected):
    assert yt.looks_like_collection_url(url) is expected


# ---------------------------------------------------------------------------
# 2. Multi-page extraction, sidebar exclusion, tab merge, 403/429 handling
# ---------------------------------------------------------------------------


def test_pornhub_multipage_130_videos_dedup_and_disabled_next(monkeypatch):
    monkeypatch.setattr(ph.time, "sleep", lambda _s: None)
    all_cards = [(f"ph10000{i:04d}", f"Creator Clip {i}", f"10:{i % 60:02d}") for i in range(130)]
    pages = {
        1: all_cards[0:35],
        2: [all_cards[0], *all_cards[35:70]],  # pinned duplicate from page 1
        3: all_cards[70:105],
        4: all_cards[105:130],
    }
    requested = []
    cookies = []
    slept = []
    monkeypatch.setattr(ph.time, "sleep", slept.append)

    ie = ph.PornHubProfileIE()
    ie.set_downloader(_dummy_ydl({"playlistend": 500}))
    ie._set_cookie = lambda d, n, v, **kw: cookies.append((d, n, v))
    rate_limited_once = {"done": False}

    class _FakeHTTPError(Exception):
        def __init__(self, status, headers=None):
            super().__init__(f"HTTP {status}")
            self.status = status
            self.response = SimpleNamespace(headers=headers or {})

    def _fake_download(url, item_id, note="", **kw):
        requested.append(url)
        if "/videos/upload" in url:
            raise AssertionError(f"Explicit /videos must not request /videos/upload: {url}")
        pnum = int(url.split("page=")[-1])
        if pnum == 2 and not rate_limited_once["done"]:
            rate_limited_once["done"] = True
            raise ph.ExtractorError("HTTP 429", cause=_FakeHTTPError(429, {"Retry-After": "0"}))
        if pnum not in pages:
            raise AssertionError(f"Unexpected request past final page: {url}")
        return _render_ph_page(
            title="Test Creator",
            cards=pages[pnum],
            page_num=pnum,
            max_page=4,
            disable_next=(pnum == 4),
        )

    ie._download_webpage = _fake_download
    pl = ie._real_extract("https://www.pornhub.com/model/test-creator/videos")
    assert pl["title"] == "Test Creator"
    assert pl["uploader"] == "Test Creator"
    assert len(pl["entries"]) == 130
    ids = [e["id"] for e in pl["entries"]]
    assert len(set(ids)) == 130
    assert "side999999999" not in ids
    assert "ads888888888" not in ids
    assert "scr777777777" not in ids
    assert all(e["url"] == f"https://www.pornhub.com/view_video.php?viewkey={e['id']}" for e in pl["entries"])
    assert pl["entries"][0]["duration"] == 600.0
    assert cookies == [], "Extractor must not fabricate age-verification cookies"
    # Explicit /videos never queries or merges /videos/upload.
    assert [u for u in requested if "/videos/upload" in u] == []
    assert rate_limited_once["done"] is True


def test_pornhub_uploads_only_no_merge_and_graceful_403_and_ajax(monkeypatch):
    monkeypatch.setattr(ph.time, "sleep", lambda _s: None)

    upload_p1 = _render_ph_page(
        title="Creator Uploads",
        cards=[("up00001", "Upload 1", "01:00"), ("up00002", "Upload 2", "02:00")],
        page_num=1,
        max_page=1,
        section_id="moreData",
        disable_next=True,
        more_data_url="/pornstar/creator-a/videos/upload/more",
    )
    ajax_p2 = _render_ph_page(
        title="Creator Uploads",
        cards=[("up00003", "Upload AJAX", "03:00")],
        page_num=2,
        max_page=2,
        section_id="moreData",
        disable_next=True,
    )
    featured_p1 = _render_ph_page(
        title="Creator Featured",
        cards=[("ft00001", "Third Party Studio", "05:00")],
        page_num=1,
        max_page=1,
        disable_next=True,
    )

    class _Fake403(Exception):
        status = 403

    # 1. Bare /pornstar/<slug> fetches /videos/upload (+ AJAX) only, never /videos.
    requested: list[str] = []
    ie = ph.PornHubProfileIE()
    ie.set_downloader(_dummy_ydl({"playlistend": 500}))
    ie._set_cookie = lambda *a, **kw: None

    def _dl_bare(url, item_id, note="", **kw):
        requested.append(url)
        if "/videos/upload/more" in url:
            return ajax_p2
        if "/videos/upload" in url:
            return upload_p1
        raise AssertionError(f"Must not request featured /videos tab: {url}")

    ie._download_webpage = _dl_bare
    pl_bare = ie._real_extract("https://www.pornhub.com/pornstar/creator-a")
    assert [e["id"] for e in pl_bare["entries"]] == ["up00001", "up00002", "up00003"]
    assert all("/videos/upload" in u for u in requested)

    # 2. Explicit /pornstar/<slug>/videos/upload fetches /videos/upload only and stops cleanly on page-2 403.
    requested.clear()
    upload_2p = _render_ph_page(
        title="Creator Uploads",
        cards=[("up00001", "Upload 1", "01:00"), ("up00004", "Upload 4", "04:00")],
        page_num=1,
        max_page=2,
        section_id="moreData",
        disable_next=False,
    )

    def _dl_explicit(url, item_id, note="", **kw):
        requested.append(url)
        if "/videos/upload" not in url:
            return featured_p1
        if "page=2" in url:
            # Non-404 WAF 403 on page 2 must stop cleanly without losing prior items or touching /videos.
            raise ph.ExtractorError("HTTP 403", cause=_Fake403("Forbidden"))
        return upload_2p

    ie._download_webpage = _dl_explicit
    pl_explicit = ie._real_extract("https://www.pornhub.com/pornstar/creator-a/videos/upload")
    assert [e["id"] for e in pl_explicit["entries"]] == ["up00001", "up00004"]
    assert all("/videos/upload" in u for u in requested)


def test_pornhub_bare_profile_fallback_only_when_uploads_empty_or_404(monkeypatch):
    monkeypatch.setattr(ph.time, "sleep", lambda _s: None)

    empty_html = _render_ph_page(
        title="Legacy Star",
        cards=[],
        page_num=1,
        max_page=1,
        section_id="moreData",
        disable_next=True,
    )
    videos_html = _render_ph_page(
        title="Legacy Star",
        cards=[("ft00001", "Featured 1", "05:00"), ("ft00002", "Featured 2", "06:00")],
        page_num=1,
        max_page=1,
        disable_next=True,
    )
    uploads_html = _render_ph_page(
        title="Has Uploads",
        cards=[("up00001", "Own Upload", "04:00")],
        page_num=1,
        max_page=1,
        section_id="moreData",
        disable_next=True,
    )

    class _Fake404(Exception):
        status = 404

    ie = ph.PornHubProfileIE()
    ie.set_downloader(_dummy_ydl({"playlistend": 500}))
    ie._set_cookie = lambda *a, **kw: None

    # 1. Bare /pornstar/<slug> falls back to /videos when /videos/upload has 0 entries.
    hits: list[str] = []

    def _dl_empty_uploads(url, item_id, note="", **kw):
        hits.append(url)
        if "/videos/upload" in url:
            return empty_html
        return videos_html

    ie._download_webpage = _dl_empty_uploads
    pl_empty = ie._real_extract("https://www.pornhub.com/pornstar/legacy-star")
    assert [e["id"] for e in pl_empty["entries"]] == ["ft00001", "ft00002"]
    assert any("/videos/upload" in u for u in hits)
    assert any(u.split("?")[0].endswith("/videos") for u in hits)

    # 2. Bare /pornstar/<slug> falls back to /videos (and then base profile if /videos 404s) when /videos/upload 404s.
    hits.clear()

    def _dl_404_uploads(url, item_id, note="", **kw):
        hits.append(url)
        if "/videos/upload" in url or url.split("?")[0].endswith("/videos"):
            raise ph.ExtractorError("HTTP 404", cause=_Fake404("Not Found"))
        return videos_html

    ie._download_webpage = _dl_404_uploads
    pl_404 = ie._real_extract("https://www.pornhub.com/pornstar/legacy-star")
    assert [e["id"] for e in pl_404["entries"]] == ["ft00001", "ft00002"]
    assert len(hits) == 3

    # 3. Explicit /pornstar/<slug>/videos/upload must NOT fall back to /videos when empty.
    hits.clear()
    ie._download_webpage = _dl_empty_uploads
    with pytest.raises(ph.ExtractorError):
        ie._real_extract("https://www.pornhub.com/pornstar/legacy-star/videos/upload")
    assert all("/videos/upload" in u for u in hits)

    # 4. Bare /model/<slug> fetches /videos/upload first, never /videos when uploads exist.
    hits.clear()

    def _dl_model_has_uploads(url, item_id, note="", **kw):
        hits.append(url)
        if "/videos/upload" in url:
            return uploads_html
        raise AssertionError(f"Must not request /videos when uploads exist: {url}")

    ie._download_webpage = _dl_model_has_uploads
    pl_model = ie._real_extract("https://www.pornhub.com/model/has-uploads")
    assert [e["id"] for e in pl_model["entries"]] == ["up00001"]
    assert all("/videos/upload" in u for u in hits)

    # 5. Bare /model/<slug> falls back to /videos when /videos/upload is empty.
    hits.clear()
    ie._download_webpage = _dl_empty_uploads
    pl_model_empty = ie._real_extract("https://www.pornhub.com/model/empty-model")
    assert [e["id"] for e in pl_model_empty["entries"]] == ["ft00001", "ft00002"]
    assert any("/videos/upload" in u for u in hits)
    assert any(u.split("?")[0].endswith("/videos") for u in hits)

    # 6. channels and users keep defaulting to /videos unchanged.
    for kind in ("channels", "users"):
        hits.clear()

        def _dl_non_creator(url, item_id, note="", **kw):
            hits.append(url)
            if "/videos/upload" in url:
                raise AssertionError(f"{kind} must default to /videos: {url}")
            return videos_html

        ie._download_webpage = _dl_non_creator
        pl_nc = ie._real_extract(f"https://www.pornhub.com/{kind}/some-slug")
        assert [e["id"] for e in pl_nc["entries"]] == ["ft00001", "ft00002"]
        assert all(u.split("?")[0].endswith("/videos") for u in hits)


def test_worker_run_extract_canonicalizes_pornhub_dedups_and_slices(monkeypatch):
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)

    raw_list = [
        {"_type": "url", "url": "http://www.pornhub.com/view_video.php?viewkey=phAAA1111", "title": "First", "ie_key": "PornHub"},
        {"_type": "url", "url": "/view_video.php?viewkey=phAAA1111&t=5", "title": "Dup Relative", "ie_key": "PornHub"},
        {"_type": "url", "url": "https://de.pornhub.com/view_video.php?viewkey=phBBB2222", "title": "Second", "upload_date": "20261201"},
        {"_type": "url", "url": "https://www.pornhub.com/view_video.php?viewkey=phCCC3333", "title": "Third", "upload_date": "20261202"},
    ]

    class StubDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {
                "_type": "playlist",
                "extractor": "pornhub:profile",
                "title": "Lina Test",
                "uploader": "Lina Test",
                "entries": iter(raw_list),
            }

    worker._run_extract(
        StubDL,
        {"url": "https://www.pornhub.com/model/lina-test/videos", "max_items": "all", "order": "newest"},
    )
    assert len(events) == 1
    etype, res = events[0]
    assert etype == "result"
    assert res["kind"] == "profile"
    assert res["total_discovered"] == 3
    assert res["truncated"] is False
    assert [it["id"] for it in res["items"]] == ["phCCC3333", "phBBB2222", "phAAA1111"]
    assert all(it["url"].startswith("https://www.pornhub.com/view_video.php?viewkey=") for it in res["items"])
    assert all(it["extractor"] == "PornHub" for it in res["items"])

    # Verify slicing + truncation when limit=2.
    events.clear()
    worker._run_extract(
        StubDL,
        {"url": "https://www.pornhub.com/model/lina-test/videos", "max_items": 2, "start": 1, "order": "as-listed"},
    )
    _, res_trunc = events[0]
    assert res_trunc["truncated"] is True
    assert [it["id"] for it in res_trunc["items"]] == ["phAAA1111", "phBBB2222"]


# ---------------------------------------------------------------------------
# 3. Telegram flags + large-batch (250+) Telegram & Web enqueue stress tests
# ---------------------------------------------------------------------------


def test_telegram_yt_limit_all_and_ceiling():
    _, lim_all, *_rest, err_all = qe._extract_yt_collection_flags("--limit all https://www.pornhub.com/model/x/videos")
    assert err_all is None
    assert lim_all == yt.MAX_PLAYLIST_ITEMS_LIMIT == 50000

    _, lim_eq, *_rest, err_eq = qe._extract_yt_collection_flags("-limit=1500 https://www.pornhub.com/model/x/videos")
    assert err_eq is None
    assert lim_eq == 1500

    *_, err_hi = qe._extract_yt_collection_flags("--limit 50001 https://www.pornhub.com/model/x/videos")
    assert err_hi is not None and "50000" in err_hi


async def test_large_batch_250_telegram_enqueue_dedup_rollback_and_preview(monkeypatch):
    items = []
    for i in range(250):
        # Mix identical titles, long titles, and special chars to stress unique_queue_filename().
        if i < 20:
            title = "Same Title / With: Bad * Chars?"
        elif i < 30:
            title = "L" * 180 + f"_{i}"
        else:
            title = f"Video #{i} — Special [HD]"
        vk = f"phbatch{i:05d}"
        url = f"https://www.pornhub.com/view_video.php?viewkey={vk}"
        items.append(
            {
                "url": url,
                "canonical_url": url,
                "id": vk,
                "extractor": "PornHub",
                "title": title,
                "duration": 120.0 + i,
                "uploader": "Lina Migurt",
                "canonical_id": f"ytdlp:pornhub:{vk}",
            }
        )

    save_calls = []

    async def _fake_save():
        save_calls.append(len(qfacade._bot.queue))
        return True

    active_qid = (100, "active_0")
    low_qid = (100, "low_tail")
    fake_bot = SimpleNamespace(
        queue={
            active_qid: ["active.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, "active"))],
            low_qid: ["low.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, "low"))],
        },
        queue_meta={
            active_qid: {"priority": 1},
            low_qid: {"priority": 0},
        },
        encode_history={"seen_unique_ids": {}},
        ytdlp_default_quality="best",
        queue_version=1,
    )
    monkeypatch.setattr(qfacade, "_bot", fake_bot)
    monkeypatch.setattr("bot.utils.queue_utils._bot", fake_bot)
    monkeypatch.setattr(qfacade, "get_queue", lambda: fake_bot.queue)
    monkeypatch.setattr(qfacade, "einfo", SimpleNamespace(queue_id=active_qid))
    monkeypatch.setattr(qfacade, "_get_in_flight_upload_qids", lambda: frozenset())
    monkeypatch.setattr(qfacade, "get_v", lambda: "-c:v libx265")
    monkeypatch.setattr(qfacade, "get_f", lambda: "720")
    monkeypatch.setattr(qfacade, "save2db", _fake_save)
    monkeypatch.setattr(qfacade, "_apply_enqueue_autorules", lambda **kw: (kw.get("preset_name"), kw.get("target_size_bytes"), kw.get("target_size_label"), kw.get("spoiler_flag"), kw.get("priority_val", 1), kw.get("tonemap_flag"), kw.get("autocrop_flag"), []))
    monkeypatch.setattr("bot.utils.history_utils.history_records_for_dedup", lambda: ())

    # 1. Preview token callback_data and HTML message length stay within Telegram limits.
    tok = qe._register_yt_collection_token(
        chat_id=100,
        sender_id=42,
        base_msg_id=900,
        items=items,
        options={"yt_height": 720, "collection_title": "Lina Migurt", "priority_val": 2},
        title="Lina Migurt",
        kind="profile",
        total_discovered=250,
        skipped_dups=0,
    )
    assert len(f"ytc_all_{tok}".encode()) <= 64
    assert len(f"ytc_10_{tok}".encode()) <= 64
    assert len(f"ytc_no_{tok}".encode()) <= 64

    # 2. Enqueue 250 high-priority items behind active slot 0 and ahead of low_tail in ONE atomic save.
    added, skipped, saved = await qe._enqueue_yt_collection_items(
        items,
        chat_id=100,
        user_id=42,
        base_msg_id=900,
        options={"yt_height": 720, "collection_title": "Lina Migurt", "priority_val": 2},
    )
    assert (added, skipped, saved) == (250, 0, True)
    assert len(save_calls) == 1
    keys = list(fake_bot.queue.keys())
    assert keys[0] == active_qid
    assert keys[-1] == low_qid
    assert len(keys) == 252
    assert len(set(keys)) == 252
    names = [fake_bot.queue[k][0] for k in keys]
    assert len(set(names)) == 252
    assert all(n.endswith(".mkv") and "/" not in n and ":" not in n for n in names)
    for k in keys[1:-1]:
        m = fake_bot.queue_meta[k]
        assert m["yt_height"] == 720
        assert m["yt_collection"] == "Lina Migurt"
        assert m["file_unique_id"].startswith("ytdlp:pornhub:phbatch")
        assert m["yt_url"].startswith("https://www.pornhub.com/view_video.php?viewkey=")

    # 3. Immediate re-submission skips all 250 duplicates and only adds 1 new video.
    save_calls.clear()
    new_vid = {
        "url": "https://www.pornhub.com/view_video.php?viewkey=phnew99999",
        "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=phnew99999",
        "id": "phnew99999",
        "extractor": "PornHub",
        "title": "Brand New Upload",
        "duration": 99.0,
        "uploader": "Lina Migurt",
        "canonical_id": "ytdlp:pornhub:phnew99999",
    }
    added2, skipped2, saved2 = await qe._enqueue_yt_collection_items(
        [*items, new_vid],
        chat_id=100,
        user_id=42,
        base_msg_id=901,
        options={"yt_height": 720, "collection_title": "Lina Migurt", "priority_val": 1},
    )
    assert (added2, skipped2, saved2) == (1, 250, True)
    assert len(save_calls) == 1

    # 4. Rollback safety when save2db returns False leaves zero partial entries.
    monkeypatch.setattr(qfacade, "save2db", AsyncMock(return_value=False))
    q_len_before = len(fake_bot.queue)
    new_vid2 = {**new_vid, "id": "phfail0001", "canonical_id": "ytdlp:pornhub:phfail0001", "url": "https://www.pornhub.com/view_video.php?viewkey=phfail0001", "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=phfail0001"}
    added3, _skipped3, saved3 = await qe._enqueue_yt_collection_items(
        [new_vid2],
        chat_id=100,
        user_id=42,
        base_msg_id=902,
        options={"yt_height": 720, "collection_title": "Lina Migurt"},
    )
    assert (added3, saved3) == (0, False)
    assert len(fake_bot.queue) == q_len_before


async def test_large_batch_250_web_intake_single_save_and_dedup(monkeypatch):
    items = [
        {
            "url": f"https://www.pornhub.com/view_video.php?viewkey=phweb{i:05d}",
            "canonical_url": f"https://www.pornhub.com/view_video.php?viewkey=phweb{i:05d}",
            "id": f"phweb{i:05d}",
            "extractor": "PornHub",
            "title": "Duplicate Title" if i < 15 else f"Web Clip {i}",
            "duration": 60.0,
            "uploader": "Lina Migurt",
            "canonical_id": f"ytdlp:pornhub:phweb{i:05d}",
        }
        for i in range(250)
    ]
    extracted_payload = {
        "kind": "profile",
        "title": "Lina Migurt",
        "uploader": "Lina Migurt",
        "extractor": "pornhub:profile",
        "url": "https://www.pornhub.com/model/lina-migurt/videos",
        "total_discovered": 250,
        "truncated": False,
        "items": items,
    }
    fake_bot = SimpleNamespace(queue={}, queue_meta={}, encode_history={"seen_unique_ids": {}}, queue_version=10)
    saves = []

    async def _fake_save():
        saves.append(len(fake_bot.queue))
        return True

    monkeypatch.setattr(intake, "_bot", fake_bot)
    monkeypatch.setattr(qfacade, "_bot", fake_bot)
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(return_value="https://www.pornhub.com/model/lina-migurt/videos"))
    monkeypatch.setattr(intake.bot_utils, "get_v", lambda: "-c:v libx265")
    monkeypatch.setattr(intake.bot_utils, "get_f", lambda: "720")
    monkeypatch.setattr(intake, "_history_dedup_inputs", lambda: ({}, ()))
    monkeypatch.setattr(intake, "bump_queue_version", lambda: setattr(fake_bot, "queue_version", fake_bot.queue_version + 1))
    monkeypatch.setattr("bot.utils.ytdlp_utils.validate", AsyncMock(return_value=("https://www.pornhub.com/model/lina-migurt/videos", "best")))
    monkeypatch.setattr("bot.utils.ytdlp_utils.extract_collection", AsyncMock(return_value=extracted_payload))

    with patch("bot.utils.queue_utils.QueueSnapshot") as snap_cls:
        snap_cls.return_value.persist = AsyncMock(side_effect=lambda fn: fn())
        res = await intake.enqueue_direct_url(
            {"url": "https://www.pornhub.com/model/lina-migurt/videos", "yt": True, "quality": "best", "limit": "all"},
            identity_fn=lambda qid: json.dumps(list(qid)),
            save_fn=_fake_save,
        )
        assert res["ok"] is True
        assert res["enqueued"] == 250
        assert res["duplicates_skipped"] == 0
        assert len(set(res["ids"])) == 250
        assert len(saves) == 1
        assert fake_bot.queue_version == 11  # single bump for entire 250-item batch
        names = [v[0] for v in fake_bot.queue.values()]
        assert len(set(names)) == 250

        # Immediate re-submission skips all 250 duplicates.
        res2 = await intake.enqueue_direct_url(
            {"url": "https://www.pornhub.com/model/lina-migurt/videos", "yt": True, "quality": "best", "limit": "all"},
            identity_fn=lambda qid: json.dumps(list(qid)),
            save_fn=_fake_save,
        )
        assert res2["enqueued"] == 0
        assert res2["duplicates_skipped"] == 250
        assert res2["truncated"] is False
