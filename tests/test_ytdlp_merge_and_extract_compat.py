"""Regression tests for yt-dlp worker merge codec preservation, sort ordering, and multi-site ID dedup."""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import ytdlp_utils


def _load_worker_module(name: str = "ytdlp_worker_compat_test"):
    worker_path = Path(ytdlp_utils.__file__).with_name("ytdlp_worker.py")
    spec = importlib.util.spec_from_file_location(name, str(worker_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_worker_isolated_import_under_python_I():
    worker_path = Path(ytdlp_utils.__file__).with_name("ytdlp_worker.py")
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import importlib.util, pathlib, sys; "
                f"p = pathlib.Path({str(worker_path)!r}); "
                "s = importlib.util.spec_from_file_location('ytdlp_worker_iso', str(p)); "
                "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                "assert hasattr(m, '_entry_sort_key') and hasattr(m, '_normalize_entry')"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr


def test_process_info_preserves_unknown_codecs_without_none_coercion(monkeypatch):
    from yt_dlp import YoutubeDL
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    yw = _load_worker_module("ytdlp_worker_procinfo_test")
    monkeypatch.setattr(yw, "authorize", lambda _url: None)
    monkeypatch.setattr(YoutubeDL, "process_info", lambda _self, info: info)
    GuardedDL = yw._make_guarded_cls(
        RedirectHandler, UrllibRH, YoutubeDL, height_cap=None, mode="download"
    )

    dl = GuardedDL({"quiet": True, "cachedir": False})
    dl.process_info(
        {
            "id": "v1",
            "extractor": "test",
            "title": "missing video codec",
            "requested_formats": [
                {
                    "format_id": "v",
                    "ext": "mp4",
                    "vcodec": None,
                    "acodec": "none",
                    "url": "https://cdn.example.test/v.mp4",
                    "height": 720,
                },
                {
                    "format_id": "a",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "url": "https://cdn.example.test/a.m4a",
                },
            ],
        }
    )
    assert dl.recorded_formats[0]["vcodec"] == ""
    assert dl.recorded_formats[0]["acodec"] == "none"
    assert dl.recorded_formats[1]["acodec"] == "mp4a.40.2"

    dl2 = GuardedDL({"quiet": True, "cachedir": False})
    dl2.process_info(
        {
            "id": "v2",
            "extractor": "test",
            "title": "missing audio codec",
            "requested_formats": [
                {
                    "format_id": "v",
                    "ext": "mp4",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "url": "https://cdn.example.test/v.mp4",
                    "height": 720,
                },
                {
                    "format_id": "a",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": None,
                    "url": "https://cdn.example.test/a.m4a",
                },
            ],
        }
    )
    assert dl2.recorded_formats[0]["vcodec"] == "avc1.640028"
    assert dl2.recorded_formats[1]["vcodec"] == "none"
    assert dl2.recorded_formats[1]["acodec"] == ""

    # End-to-end with _build_merge_argv: neither stream is dropped.
    argv_v = ytdlp_utils._build_merge_argv(
        [(Path("/tmp/v.mp4"), dl.recorded_formats[0]), (Path("/tmp/a.m4a"), dl.recorded_formats[1])],
        Path("/tmp/out1.mkv"),
    )
    assert "0:v:0" in argv_v and "1:a:0" in argv_v

    argv_a = ytdlp_utils._build_merge_argv(
        [(Path("/tmp/v.mp4"), dl2.recorded_formats[0]), (Path("/tmp/a.m4a"), dl2.recorded_formats[1])],
        Path("/tmp/out2.mkv"),
    )
    assert "0:v:0" in argv_a and "1:a:0" in argv_a


def test_build_merge_argv_preserves_blank_audio_and_negative_control_none():
    # Audio stream with both codec fields omitted must still be mapped.
    argv_blank_a = ytdlp_utils._build_merge_argv(
        [
            (Path("/tmp/v.mp4"), {"vcodec": "avc1.640028", "acodec": "none"}),
            (Path("/tmp/a.m4a"), {"vcodec": "", "acodec": ""}),
        ],
        Path("/tmp/out.mkv"),
    )
    assert "0:v:0" in argv_blank_a
    assert "1:a:0" in argv_blank_a
    # Do not attach aac_adtstoasc blindly when acodec is unknown.
    assert "-bsf:a:0" not in argv_blank_a

    # Negative control: explicit none/none sidecar is not force-mapped.
    argv_sidecar = ytdlp_utils._build_merge_argv(
        [
            (Path("/tmp/v.mp4"), {"vcodec": "avc1.640028", "acodec": "none"}),
            (Path("/tmp/meta.txt"), {"vcodec": "none", "acodec": "none"}),
        ],
        Path("/tmp/out.mkv"),
    )
    assert "0:v:0" in argv_sidecar
    assert "1:a:0" not in argv_sidecar


def test_entry_sort_key_normalizes_upload_date_and_timestamp():
    yw = _load_worker_module("ytdlp_worker_sort_test")
    older_ts = {"id": "old_2023", "timestamp": 1700000000.0, "upload_date": "20231114"}
    newer_ud = {"id": "new_2026", "upload_date": "20261201"}
    invalid_ts = {"id": "nan_ts", "timestamp": float("nan"), "upload_date": "20250115"}
    no_date = {"id": "missing"}
    bad_ud = {"id": "bad_ud", "upload_date": "20261399"}
    non_ascii_ud = {"id": "unicode_ud", "upload_date": "٢٠٢٦١٢٠١"}

    newest = [e["id"] for e in sorted([older_ts, newer_ud, invalid_ts, no_date, bad_ud, non_ascii_ud], key=yw._entry_sort_key, reverse=True)]
    assert newest[:3] == ["new_2026", "nan_ts", "old_2023"]
    assert set(newest[3:]) == {"missing", "bad_ud", "unicode_ud"}
    assert yw._entry_sort_key(no_date) == (0, 0.0)
    assert yw._entry_sort_key(bad_ud) == (0, 0.0)
    assert yw._entry_sort_key(non_ascii_ud) == (0, 0.0)


def test_normalize_entry_rejects_nonfinite_blank_title_and_nonscalar_id():
    yw = _load_worker_module("ytdlp_worker_norm_test")
    norm = yw._normalize_entry(
        {
            "url": "https://cdn.example.test/clip.mp4",
            "id": {"bad": 1},
            "title": "   \t\n  ",
            "duration": float("nan"),
            "timestamp": float("inf"),
            "upload_date": "٢٠٢٦١٢٠١",
        }
    )
    assert norm is not None
    assert norm["id"] == ""
    assert norm["title"] == "Untitled"
    assert norm["duration"] is None
    assert "timestamp" not in norm
    assert "upload_date" not in norm
    # Must serialize as strict RFC 8259 JSON without NaN/Infinity tokens.
    encoded = json.dumps(norm, allow_nan=False)
    assert encoded

    valid = yw._normalize_entry(
        {
            "url": "https://cdn.example.test/clip2.mp4",
            "id": 42,
            "title": "  ",
            "duration": 12.5,
            "timestamp": 1700000000.0,
            "upload_date": "20231114",
        }
    )
    assert valid is not None
    assert valid["id"] == "42"
    assert valid["title"] == "42"
    assert math.isfinite(valid["duration"]) and valid["duration"] == 12.5
    assert valid["timestamp"] == 1700000000.0
    assert valid["upload_date"] == "20231114"


def test_multi_site_extractors_do_not_collide_on_generic_ids():
    a = {"extractor": "generic", "id": "video", "url": "https://host-a.example/video.mp4"}
    b = {"extractor": "generic", "id": "video", "url": "https://host-b.example/video.mp4"}
    a_dup = {"extractor": "generic", "id": "video", "url": "http://host-a.example/video.mp4"}
    assert ytdlp_utils.canonical_item_id(a) != ytdlp_utils.canonical_item_id(b)
    assert ytdlp_utils.canonical_item_id(a) == ytdlp_utils.canonical_item_id(a_dup)

    fresh, skipped = ytdlp_utils.partition_duplicates([a, b, a_dup], {}, {}, {}, ())
    assert [x["url"] for x in fresh] == [a["url"], b["url"]]
    assert len(skipped) == 1

    # KVS/Chibisafe multi-site extractors also must not collide across distinct hosts.
    k1 = {"extractor": "kvs:html5", "id": "videos_123", "url": "https://site-a.example/videos/123"}
    k2 = {"extractor": "kvs:html5", "id": "videos_123", "url": "https://site-b.example/videos/123"}
    assert ytdlp_utils.canonical_item_id(k1) != ytdlp_utils.canonical_item_id(k2)

    # Queue meta without URL must not inject host-less generic IDs into dedup sets.
    q_keys = ytdlp_utils._queue_entry_dedup_keys([], {"yt_extractor": "generic", "yt_id": "video"})
    assert q_keys == set()
    # Site-specific extractors keep their canonical extractor:id key.
    yt_keys = ytdlp_utils._queue_entry_dedup_keys([], {"yt_extractor": "youtube", "yt_id": "dQw4w9WgXcQ"})
    assert "ytdlp:youtube:dQw4w9WgXcQ" in yt_keys


def test_run_extract_preserves_distinct_generic_urls_sharing_id(monkeypatch):
    yw = _load_worker_module("ytdlp_worker_extract_collision_test")
    emitted = []
    monkeypatch.setattr(yw, "emit_event", lambda etype, payload, **_kw: emitted.append((etype, payload)))

    class _FakeYDL:
        def __init__(self, _opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            return {
                "_type": "playlist",
                "title": "Mixed",
                "extractor": "generic",
                "entries": [
                    {"_type": "url", "extractor": "generic", "id": "video", "url": "https://host-a.example/video.mp4", "title": "A"},
                    {"_type": "url", "extractor": "generic", "id": "video", "url": "https://host-b.example/video.mp4", "title": "B"},
                    {"_type": "url", "extractor": "generic", "id": "video", "url": "https://host-a.example/video.mp4", "title": "A dup"},
                ],
            }

    yw._run_extract(_FakeYDL, {"url": "https://index.example/list", "max_items": 10})
    assert len(emitted) == 1
    assert emitted[0][0] == "result"
    items = emitted[0][1]["items"]
    assert [i["url"] for i in items] == [
        "https://host-a.example/video.mp4",
        "https://host-b.example/video.mp4",
    ]


@pytest.mark.asyncio
async def test_extract_collection_rejects_malformed_result_items(monkeypatch):
    monkeypatch.setattr(ytdlp_utils, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **_: u))
    monkeypatch.setattr(ytdlp_utils, "_collect_worker_site_paths", lambda _f: [])

    class _FakeProc:
        returncode = 0
        stdin = SimpleNamespace(write=lambda _b: None, drain=AsyncMock(), close=lambda: None)
        stdout = SimpleNamespace()
        stderr = None

        async def wait(self):
            return 0

        def kill(self):
            return None

    async def _fake_exec(*_a, **_kw):
        return _FakeProc()

    async def _fake_auth(_proc, *, on_result=None, **_kw):
        on_result({"kind": "playlist", "items": "not-a-list"})
        return 0

    monkeypatch.setattr(ytdlp_utils.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(ytdlp_utils, "_authorize", _fake_auth)

    with pytest.raises(ValueError, match="Invalid collection batch"):
        await ytdlp_utils.extract_collection("https://cdn.example.test/playlist", max_items=5)
