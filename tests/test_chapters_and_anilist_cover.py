"""Stage 2 tests: Chapter-aware frame selection, {chapters} caption token, and anime-only AniList HD video cover."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from PIL import Image

from bot.config import _bot
from bot.utils import (
    ani_utils,
    caption_template,
    frame_selection,
    os_utils,
    screenshot_utils,
)
from bot.workers.auto import transcode_delivery
from bot.workers.uploaders import upload as upload_mod


def _make_jpeg_bytes(width: int = 800, height: int = 1120) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), (30, 120, 190))
    try:
        img.save(buf, "JPEG", quality=90)
    finally:
        img.close()
    return buf.getvalue()


def test_excluded_chapter_ranges_filtering_and_85pct_fallback():
    duration = 1440.0  # 24m anime episode
    chapters = [
        {"start": 0.0, "end": 90.0, "title": "Prologue / Opening"},
        {"start": 90.0, "end": 720.0, "title": "Part A"},
        {"start": 720.0, "end": 1320.0, "title": "Part B"},
        {"start": 1320.0, "end": 1410.0, "title": "ED Credits"},
        {"start": 1410.0, "end": 1440.0, "title": "Next Episode Preview"},
    ]
    excluded = frame_selection.get_excluded_chapter_ranges(chapters, duration)
    assert excluded == [(0.0, 90.0), (1320.0, 1440.0)]

    # Candidate timestamps hitting OP and ED must be redistributed strictly into main content [90, 1320]
    raw_ts = [30.0, 60.0, 400.0, 900.0, 1350.0, 1425.0]
    filtered = frame_selection.filter_timestamps_by_chapters(
        raw_ts, duration, excluded, count=len(raw_ts)
    )
    assert len(filtered) == len(raw_ts)
    assert all(90.0 <= t <= 1320.0 for t in filtered)
    assert filtered == sorted(filtered)

    # Safety fallback when excluded chapters cover >= 85% of duration
    mostly_excluded = [
        {"start": 0.0, "end": 900.0, "title": "Recap & Sponsor"},
        {"start": 900.0, "end": 1000.0, "title": "Outro"},
    ]
    assert frame_selection.get_excluded_chapter_ranges(mostly_excluded, 1000.0) == []
    assert frame_selection.get_excluded_chapter_ranges([], 1000.0) == []


async def test_extract_video_chapters_and_screenshot_filtering(monkeypatch, tmp_path):
    vid = tmp_path / "ep01.mkv"
    vid.write_bytes(b"fake-video")

    probe_json = json.dumps(
        {
            "chapters": [
                {"start_time": "0.000", "end_time": "120.000", "tags": {"title": "OP"}},
                {"start_time": "120.000", "end_time": "900.000", "tags": {"title": "Main Story"}},
                {"start_time": "900.000", "end_time": "1000.000", "tags": {"title": "Ending"}},
            ]
        }
    ).encode("utf-8")

    stdout = asyncio.StreamReader()
    stdout.feed_data(probe_json)
    stdout.feed_eof()
    fake_proc = SimpleNamespace(
        returncode=0,
        stdout=stdout,
        communicate=AsyncMock(return_value=(b"", b"")),
        kill=MagicMock(),
        wait=AsyncMock(),
    )
    monkeypatch.setattr(
        frame_selection.asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=fake_proc),
    )

    chapters = await frame_selection.extract_video_chapters(str(vid))
    assert len(chapters) == 3
    assert chapters[0]["title"] == "OP"
    assert chapters[1]["start"] == 120.0

    # Verify generate_screenshots filters out OP [0, 120] and Ending [900, 1000] when chapter_skip_frames=True
    captured_ts: list[float] = []

    async def fake_select(extract_fn, ts_val, dur, out_jpg):
        captured_ts.append(ts_val)
        Path(out_jpg).write_bytes(_make_jpeg_bytes(320, 180))
        return True, ts_val

    monkeypatch.setattr(_bot, "chapter_skip_frames", True)
    monkeypatch.setattr(screenshot_utils, "extract_video_chapters", AsyncMock(return_value=chapters))
    monkeypatch.setattr(screenshot_utils, "select_frame", fake_select)

    res = await screenshot_utils.generate_screenshots(
        str(vid), count=6, work_dir=str(tmp_path / "ss"), overlay_timestamps=False, duration=1000.0
    )
    assert len(res) == 6
    assert all(120.0 <= ts <= 900.0 for ts in captured_ts)


def test_chapters_caption_token_formatting_and_empty_omission():
    chapters = [
        {"start": i * 180, "end": (i + 1) * 180, "title": f"Act {i + 1}"}
        for i in range(12)
    ]
    ctx = caption_template.build_caption_context(
        filename="Show.S01E01.mkv",
        chapters=chapters,
    )
    lines = ctx["chapters"].splitlines()
    assert len(lines) == 8  # capped at 8 items
    assert lines[0] == "00:00 Act 1"
    assert lines[1] == "03:00 Act 2"

    rendered = caption_template.render_caption_template(
        "Title: {title}{?chapters}\nChapters:\n{chapters}{/chapters}", ctx
    )
    assert "00:00 Act 1" in rendered

    empty_ctx = caption_template.build_caption_context(filename="NoCh.mkv", chapters=[])
    assert empty_ctx["chapters"] == ""
    rendered_empty = caption_template.render_caption_template(
        "Title: {title}{?chapters}\nChapters:\n{chapters}{/chapters}", empty_ctx
    )
    assert "Chapters:" not in rendered_empty


async def test_anilist_hd_poster_strict_anime_guard_and_fallback(monkeypatch, tmp_path):
    ani_lookup = AsyncMock(
        return_value={"coverImage": {"extraLarge": "https://s4.anilist.co/poster.jpg"}}
    )
    monkeypatch.setattr(ani_utils, "get_ani_info", ani_lookup)
    monkeypatch.setattr(_bot, "anilist_video_cover", True)

    # Strictly skipped for non-anime or missing category (zero AniList calls!)
    for bad_cat in ("live_action", "movie", "general", "screencast", "", None):
        out = await ani_utils.fetch_anilist_hd_poster(
            "Inception.2010.1080p.mkv", category=bad_cat, output_dir=str(tmp_path)
        )
        assert out is None
        out2 = await transcode_delivery.resolve_anilist_video_cover_for_job(
            "Inception.2010.1080p.mkv", category=bad_cat
        )
        assert out2 is None
    ani_lookup.assert_not_awaited()

    # Strictly skipped when setting disabled even for anime
    monkeypatch.setattr(_bot, "anilist_video_cover", False)
    assert (
        await transcode_delivery.resolve_anilist_video_cover_for_job(
            "[Sub] Frieren - 01.mkv", category="anime"
        )
        is None
    )
    ani_lookup.assert_not_awaited()

    # Enabled + category="anime" -> fetches, normalizes via prepare_hd_video_cover, cleans raw file
    monkeypatch.setattr(_bot, "anilist_video_cover", True)
    poster_bytes = _make_jpeg_bytes(900, 1280)

    class _FakeResp:
        status = 200

        def __init__(self, data: bytes):
            self._data = data
            self.headers = {"Content-Length": str(len(data))}

        @property
        def content(self):
            data = self._data

            class _Reader:
                async def iter_chunked(self, _n):
                    yield data

            return _Reader()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    import asyncio
    import socket

    async def poster_dns(host, port, **kwargs):
        assert host == "s4.anilist.co"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", poster_dns)
    fake_session = SimpleNamespace(get=lambda url, **kw: _FakeResp(poster_bytes))
    monkeypatch.setattr(ani_utils, "get_http_session", AsyncMock(return_value=fake_session))

    cover_path = await ani_utils.fetch_anilist_hd_poster(
        "[SubsPlease] Frieren - 01 (1080p).mkv",
        category="anime",
        output_dir=str(tmp_path),
    )
    assert cover_path is not None and os_utils.file_exists(cover_path)
    assert not any(p.name.startswith("anilist_raw_") for p in tmp_path.iterdir())
    with Image.open(cover_path) as im:
        assert im.format == "JPEG"
        assert im.size == (900, 1280)

    # Passes video_cover_override cleanly into Uploader.upload_video -> reply_video(..., video_cover=...)
    seen_kwargs: dict = {}

    async def fake_reply_video(**kwargs):
        seen_kwargs.update(kwargs)
        return SimpleNamespace(id=77)

    msg = SimpleNamespace(reply_video=fake_reply_video)
    up = upload_mod.Uploader(sender=123, _id="ani_cover:1")
    monkeypatch.setattr(upload_mod, "get_video_metadata", AsyncMock(return_value=(120, 1920, 1080)))
    monkeypatch.setattr(upload_mod, "prepare_thumbnail", AsyncMock(return_value=None))
    monkeypatch.setattr(upload_mod, "decode", lambda *a, **kw: None)

    sent = await up.upload_video(
        "cap",
        str(tmp_path / "ep01.mkv"),
        ["f", "ep01.mkv"],
        123,
        msg,
        None,
        None,
        video_cover_override=cover_path,
    )
    assert sent is not None
    assert seen_kwargs["video_cover"] == cover_path

    # Network failure falls back silently to None (caller falls back to normal video-frame HD cover)
    class _ErrSession:
        def get(self, url, **kw):
            raise TimeoutError("AniList CDN timed out")

    monkeypatch.setattr(ani_utils, "get_http_session", AsyncMock(return_value=_ErrSession()))
    fallback_res = await ani_utils.fetch_anilist_hd_poster(
        "Frieren - 02.mkv", category="anime", output_dir=str(tmp_path)
    )
    assert fallback_res is None
