"""Deterministic TDD regression tests for Stage 3 screenshot gallery reliability.

Covers all 5 production root causes:
1. Multi-path clean page-cache eviction (ctx.out + ctx.dl + prefetch completions).
2. Resettable/extensible cache advice across shared_frame_pool -> gallery -> gallery_retry.
3. Low-RAM sequential degraded gallery mode vs critical OOM hard-block.
4. Frame extraction adaptive timeout, bounded fallback seek, and structured diagnostics.
5. Resilient album BadRequest partial-recovery fallback + guaranteed cleanup + zero silent skips
   and 100% parity between transcode_post.py and pipeline.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image
from pyrogram.errors import BadRequest

from bot.config import _bot, conf
from bot.utils import file_io as file_io_mod
from bot.utils import job_timeline, screenshot_utils, telemetry
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import transcode_download, transcode_post
from bot.workers.auto.pipeline import UploadJobContext, UploadPipelineManager
from bot.workers.downloaders import dl_helpers
from bot.workers.uploaders import gallery
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

MIB = 1024**2


@pytest.fixture(autouse=True)
def _reset_timeline_state():
    job_timeline.reset_memory()
    yield
    job_timeline.reset_memory()


def _cgroup_mem(
    *,
    pct: float,
    avail_mib: int,
    anon_mib: int | None = None,
    file_mib: int | None = None,
    inactive_file_mib: int = 0,
    shmem_mib: int = 0,
    limit_mib: int = 1024,
    source: str = "cgroup_v2",
) -> dict:
    row: dict = {
        "source": source,
        "pressure_pct": pct,
        "pct": pct,
        "available_bytes": avail_mib * MIB,
        "free_bytes": avail_mib * MIB,
        "limit_bytes": limit_mib * MIB,
        "effective_limit_bytes": limit_mib * MIB,
    }
    if anon_mib is not None or file_mib is not None:
        row["stat"] = {
            "anon": (anon_mib or 0) * MIB,
            "file": (file_mib or 0) * MIB,
            "inactive_file": inactive_file_mib * MIB,
            "shmem": shmem_mib * MIB,
        }
    return row


def _make_jpeg(
    path: Path,
    color: tuple[int, int, int] = (120, 140, 160),
    size: tuple[int, int] = (64, 64),
) -> str:
    Image.new("RGB", size, color).save(path, "JPEG")
    return str(path)


# ---------------------------------------------------------------------------
# 1. Multi-path Stage3CacheAdvice & prefetch/download clean cache eviction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stage3_cache_advice_backward_compat_single_path(monkeypatch):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    readings = MagicMock(
        side_effect=[
            _cgroup_mem(pct=75.0, avail_mib=240, anon_mib=120, file_mib=620),
            _cgroup_mem(pct=75.0, avail_mib=240, anon_mib=120, file_mib=620),
            _cgroup_mem(pct=62.0, avail_mib=380, anon_mib=120, file_mib=200),
        ]
    )
    advice_mock = MagicMock(return_value=True)
    monkeypatch.setattr(telemetry, "read_container_memory", readings)
    monkeypatch.setattr(telemetry, "_try_malloc_trim", MagicMock(return_value=False))
    monkeypatch.setattr(file_io_mod, "advise_clean_file_cache", advice_mock)

    cache = telemetry.Stage3CacheAdvice("encode/single.mp4")
    assert cache.output_path == "encode/single.mp4"
    assert cache.paths == ("encode/single.mp4",)
    assert (
        await telemetry.wait_for_stage3_ram_gate(
            "gallery", max_wait_s=1.0, cache_advice=cache
        )
        is True
    )
    advice_mock.assert_called_once_with("encode/single.mp4")
    assert cache.attempted is True


@pytest.mark.asyncio
async def test_stage3_cache_advice_evicts_out_and_dl_and_supports_new_paths_and_reset(
    monkeypatch, tmp_path
):
    out_file = tmp_path / "encode_out.mkv"
    dl_file = tmp_path / "source_dl.mkv"
    prefetch_file = tmp_path / "prefetched.ready"
    out_file.write_bytes(b"out-data")
    dl_file.write_bytes(b"dl-data")
    prefetch_file.write_bytes(b"prefetch-data")

    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(telemetry, "_try_malloc_trim", MagicMock(return_value=False))
    advised: list[str] = []

    def fake_advise(p: str) -> bool:
        advised.append(p)
        return True

    monkeypatch.setattr(file_io_mod, "advise_clean_file_cache", fake_advise)

    tight = _cgroup_mem(pct=78.0, avail_mib=220, anon_mib=140, file_mib=640)
    ok = _cgroup_mem(pct=60.0, avail_mib=400, anon_mib=140, file_mib=180)
    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        MagicMock(side_effect=[tight, tight, ok, tight, tight, ok, tight, tight, ok]),
    )

    # First pass: advises BOTH out_file and dl_file (deduplicating duplicate out_file).
    cache = telemetry.Stage3CacheAdvice(
        str(out_file), paths=(str(out_file), str(dl_file), "", str(dl_file))
    )
    assert cache.output_path == str(out_file)
    assert cache.paths == (str(out_file), str(dl_file))
    assert (
        await telemetry.wait_for_stage3_ram_gate(
            "gallery", max_wait_s=1.0, cache_advice=cache
        )
        is True
    )
    assert advised == [str(out_file), str(dl_file)]

    # Adding a new path advises ONLY the newly added path.
    advised.clear()
    assert cache.add_paths(str(prefetch_file)) is True
    assert (
        await telemetry.wait_for_stage3_ram_gate(
            "auto_sample", max_wait_s=1.0, cache_advice=cache
        )
        is True
    )
    assert advised == [str(prefetch_file)]

    # Reset allows re-evicting all tracked paths cleanly (e.g., after shared_frame_pool fails).
    advised.clear()
    cache.reset()
    assert cache.attempted is False
    assert (
        await telemetry.wait_for_stage3_ram_gate(
            "gallery", max_wait_s=1.0, cache_advice=cache
        )
        is True
    )
    assert advised == [str(out_file), str(dl_file), str(prefetch_file)]
    # Clean eviction must never alter file contents.
    assert out_file.read_bytes() == b"out-data"
    assert dl_file.read_bytes() == b"dl-data"


@pytest.mark.asyncio
async def test_background_prefetch_completion_advises_clean_file_cache(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    active, target = (1, 1), (1, 2)

    def entry(name: str):
        return [name, (1, None), ("v1", None, ("tg", "None"), None, (False, None))]

    monkeypatch.setattr(
        _bot, "queue", {active: entry("active.mkv"), target: entry("target.mkv")}
    )
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(conf, "CACHE_DL", False)
    monkeypatch.setattr(dl_helpers.einfo, "queue_id", active)
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(manager, "has_disk_budget", lambda *a, **kw: True)
    for attr in (
        "_cache_task",
        "_cache_dl_path",
        "_cache_stage_path",
        "_cache_target_qid",
        "_cache_run_token",
        "_cache_progress_slot",
        "_self_cached_qid",
    ):
        monkeypatch.setattr(dl_helpers, attr, None)
    monkeypatch.setattr(dl_helpers, "_cache_spawning", False)
    monkeypatch.setattr(dl_helpers, "_prefetch_heartbeats", {})

    payload = b"0123456789" * 16
    media = SimpleNamespace(file_id="pref-id", file_size=len(payload))
    monkeypatch.setattr(
        dl_helpers.tg_gate,
        "execute",
        AsyncMock(
            return_value=SimpleNamespace(
                empty=False, text=None, video=media, document=None
            )
        ),
    )
    monkeypatch.setattr(
        dl_helpers, "_wait_prefetch_memory", AsyncMock(return_value=True)
    )

    @asynccontextmanager
    async def slot(**kwargs):
        yield

    async def fake_download(*, file_name, **kwargs):
        Path(file_name).write_bytes(payload)
        return file_name

    advised: list[str] = []
    monkeypatch.setattr(
        file_io_mod, "advise_clean_file_cache", lambda p: advised.append(p) or True
    )
    monkeypatch.setattr(dl_helpers.tg_gate, "media_download_slot", slot)
    monkeypatch.setattr(dl_helpers.pyro, "download_media", fake_download)

    await dl_helpers.cache_dl(active_queue_id=active)
    task = dl_helpers._cache_task
    assert task is not None
    await asyncio.wait_for(task, timeout=3)

    assert manager.has_ready(target)
    ready_path = manager.ready[target]["ready_path"]
    assert ready_path in advised
    assert Path(ready_path).read_bytes() == payload


@pytest.mark.asyncio
async def test_transcode_download_large_file_advises_clean_file_cache(
    tmp_path, monkeypatch
):
    dl_file = tmp_path / "big_input.mkv"
    dl_file.write_bytes(b"big-video-content")
    advised: list[str] = []
    monkeypatch.setattr(
        file_io_mod, "advise_clean_file_cache", lambda p: advised.append(p) or True
    )

    await transcode_download._advise_downloaded_file_cache(
        str(dl_file), file_size=256 * MIB
    )
    assert advised == [str(dl_file)]

    # Tiny downloads below threshold should not incur unnecessary advice.
    advised.clear()
    await transcode_download._advise_downloaded_file_cache(
        str(dl_file), file_size=1 * MIB
    )
    assert advised == []


# ---------------------------------------------------------------------------
# 2 & 3. Low-RAM degraded sequential mode vs critical OOM hard-block
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stage3_ram_gate_degraded_mode_on_moderate_cache_pressure(monkeypatch):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(telemetry, "_try_malloc_trim", MagicMock(return_value=False))
    monkeypatch.setattr(
        file_io_mod, "advise_clean_file_cache", MagicMock(return_value=True)
    )

    moderate = _cgroup_mem(
        pct=80.0, avail_mib=204, anon_mib=220, file_mib=560, inactive_file_mib=420
    )
    monkeypatch.setattr(
        telemetry, "read_container_memory", MagicMock(return_value=moderate)
    )

    # Strict default (allow_degraded=False) still defers.
    assert (
        await telemetry.wait_for_stage3_ram_gate("auto_sample", max_wait_s=0.0) is False
    )

    # Priority gallery with allow_degraded=True enters low-RAM degraded mode.
    res = await telemetry.wait_for_stage3_ram_gate(
        "gallery", max_wait_s=0.0, allow_degraded=True
    )
    assert res == "degraded"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reading",
    [
        # Critical total RAM percentage (>= 88%)
        _cgroup_mem(pct=89.0, avail_mib=140, anon_mib=220, file_mib=650),
        _cgroup_mem(pct=88.0, avail_mib=150, anon_mib=200, file_mib=650),
        # Available memory below 128 MiB hard floor
        _cgroup_mem(pct=76.0, avail_mib=120, anon_mib=150, file_mib=230, limit_mib=512),
        # High anonymous RAM (>= 72% of container limit) — must NOT be treated as reclaimable cache
        _cgroup_mem(pct=83.0, avail_mib=174, anon_mib=760, file_mib=80, limit_mib=1024),
        # High anon + shmem combined
        _cgroup_mem(
            pct=81.0,
            avail_mib=194,
            anon_mib=600,
            shmem_mib=180,
            file_mib=40,
            limit_mib=1024,
        ),
        # Unverified (no cgroup v2 stat) above 85%
        _cgroup_mem(
            pct=86.0, avail_mib=143, anon_mib=None, file_mib=None, source="cgroup_v1"
        ),
    ],
)
async def test_stage3_ram_gate_hard_blocks_critical_oom_even_when_degraded_allowed(
    monkeypatch, reading
):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(
        telemetry, "read_container_memory", MagicMock(return_value=reading)
    )
    res = await telemetry.wait_for_stage3_ram_gate(
        "gallery", max_wait_s=0.0, allow_degraded=True
    )
    assert res is False


@pytest.mark.asyncio
async def test_generate_screenshots_low_memory_forces_sequential_and_single_thread(
    tmp_path, monkeypatch
):
    video = tmp_path / "video.mkv"
    video.write_bytes(b"video")
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    # Even if container normally allows 2 threads & 4 concurrent frames, low_memory=True must force (1, 1).
    monkeypatch.setattr(
        screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (2, 4)
    )
    monkeypatch.setattr(
        screenshot_utils, "_wrap_screenshot_ffmpeg_priority", lambda argv: argv
    )

    in_flight = 0
    max_in_flight = 0
    observed_argvs: list[list[str]] = []

    class FakeProc:
        returncode = 0

        def __init__(self):
            self.stdout = AsyncMock()
            self.stdout.read.return_value = b""
            self.stderr = AsyncMock()
            self.stderr.read.return_value = b""

        async def wait(self):
            return 0

    async def fake_subproc(*args, **kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            observed_argvs.append([str(a) for a in args])
            await asyncio.sleep(0.01)
            _make_jpeg(Path(args[-2]))
            return FakeProc()
        finally:
            in_flight -= 1

    monkeypatch.setattr(
        screenshot_utils.asyncio, "create_subprocess_exec", fake_subproc
    )
    frames = await screenshot_utils.generate_screenshots(
        str(video),
        title="LowMem",
        count=6,
        work_dir=str(tmp_path / "out"),
        overlay_timestamps=False,
        duration=60.0,
        low_memory=True,
    )
    assert len(frames) == 6
    assert max_in_flight == 1
    assert observed_argvs
    for argv in observed_argvs:
        i = argv.index("-i")
        before, after = argv[:i], argv[i + 2 :]
        assert before[before.index("-threads") + 1] == "1"
        assert before[before.index("-filter_threads") + 1] == "1"
        assert after[after.index("-threads") + 1] == "1"


# ---------------------------------------------------------------------------
# 4. Frame extraction adaptive timeout, bounded fallback seek & structured logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_frame_adaptive_timeout_and_single_fallback_seek(
    tmp_path, monkeypatch
):
    out_jpg = tmp_path / "frame.jpg"
    monkeypatch.setattr(
        screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 1)
    )
    monkeypatch.setattr(
        screenshot_utils, "_wrap_screenshot_ffmpeg_priority", lambda argv: argv
    )

    # Simulate an active encoder contending for CPU -> adaptive timeout > 15s (e.g. 30s).
    from bot.workers.encoders import encode as encode_mod

    monkeypatch.setattr(encode_mod, "_ACTIVE_ENCODERS", {"job1": object()})

    calls: list[tuple[list[str], float]] = []

    async def fake_run(argv, *, timeout=300.0, **kwargs):
        calls.append((list(argv), float(timeout)))
        if len(calls) == 1:
            raise TimeoutError("slow HEVC 10-bit accurate seek")
        # Second (fallback) attempt writes the JPEG cleanly.
        _make_jpeg(Path(argv[-2]))
        return 0, "", ""

    monkeypatch.setattr("bot.utils.sample_utils.run_subprocess_exec", fake_run)

    ok = await screenshot_utils._extract_frame("hevc10.mkv", 42.5, str(out_jpg))
    assert ok is True
    assert out_jpg.exists() and out_jpg.stat().st_size > 0
    assert len(calls) == 2
    assert calls[0][1] >= 25.0
    # Fallback attempt uses fast keyframe seek (-noaccurate_seek) and bounded timeout.
    assert "-noaccurate_seek" in calls[1][0]
    assert 0 < calls[1][1] <= calls[0][1]
    # No leftover temp candidate files.
    assert list(tmp_path.iterdir()) == [out_jpg]


@pytest.mark.asyncio
async def test_generate_screenshots_structured_warning_on_failure_paths(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(
        screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 1)
    )

    # (a) Missing video file
    with caplog.at_level(logging.WARNING):
        caplog.clear()
        res = await screenshot_utils.generate_screenshots(
            str(tmp_path / "missing.mkv"), count=4
        )
    assert res == []
    assert "[screenshot_utils]" in caplog.text
    assert "0/4" in caplog.text

    # (b) Duration probe failure
    video = tmp_path / "nodur.mkv"
    video.write_bytes(b"data")
    monkeypatch.setattr(
        screenshot_utils, "get_video_metadata", AsyncMock(return_value=(0.0, 0, 0))
    )
    monkeypatch.setattr(
        screenshot_utils, "get_stream_duration", AsyncMock(return_value=0.0)
    )
    with caplog.at_level(logging.WARNING):
        caplog.clear()
        res = await screenshot_utils.generate_screenshots(str(video), count=5)
    assert res == []
    assert "[screenshot_utils]" in caplog.text
    assert "0/5" in caplog.text

    # (c) All frames time out -> structured warning with exact extracted/requested + timeouts count
    monkeypatch.setattr(
        "bot.utils.sample_utils.run_subprocess_exec",
        AsyncMock(side_effect=TimeoutError("timed out")),
    )
    with caplog.at_level(logging.WARNING):
        caplog.clear()
        res = await screenshot_utils.generate_screenshots(
            str(video),
            count=2,
            duration=20.0,
            work_dir=str(tmp_path / "t_out"),
            overlay_timestamps=False,
        )
    assert res == []
    assert "[screenshot_utils]" in caplog.text
    assert "extracted=0/2" in caplog.text
    assert "timeouts=" in caplog.text and "timeouts=0" not in caplog.text
    assert "blank_rejects=" in caplog.text


# ---------------------------------------------------------------------------
# 5. Resilient album BadRequest recovery in gallery.py + cleanup ownership
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gallery_bad_request_revalidates_drops_corrupted_photo_and_cleans_up(
    tmp_path, monkeypatch
):
    album_dir = tmp_path / "ss_corrupt_case"
    album_dir.mkdir()
    screenshot_utils._register_owned_album(str(album_dir))
    items: list[tuple[float, str]] = []
    for i in range(10):
        p = album_dir / f"shot_{i:02d}.jpg"
        if i == 3:
            p.write_bytes(b"CORRUPTED_NOT_A_JPEG")
        else:
            _make_jpeg(p)
        screenshot_utils._register_owned_file(
            screenshot_utils._canon_path(str(album_dir)), str(p)
        )
        items.append((float(i + 1) * 10.0, str(p)))

    sent_batches: list[list] = []

    async def fake_send_media_group(chat_id, *, media, **kwargs):
        paths = [m.media for m in media]
        sent_batches.append(media)
        if any("shot_03.jpg" in p for p in paths):
            raise BadRequest("PHOTO_INVALID_DIMENSIONS")
        return [MagicMock(id=100 + idx) for idx in range(len(media))]

    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(
        gallery.pyro, "send_media_group", AsyncMock(side_effect=fake_send_media_group)
    )

    res = await gallery.upload_screenshot_gallery(
        chat_id=-1001,
        screenshot_items=items,
        title="Corrupt Recovery",
        screenshot_dir=str(album_dir),
        has_spoiler=True,
        content_category="nsfw",
    )

    assert res is not None and len(res) == 9
    # Second attempt had only the 9 valid re-normalized photos, caption on first, spoiler + NSFW preserved.
    delivered_media = sent_batches[-1]
    assert len(delivered_media) == 9
    assert (
        delivered_media[0].caption and "Corrupt Recovery" in delivered_media[0].caption
    )
    assert all(m.caption is None for m in delivered_media[1:])
    assert all(getattr(m, "has_spoiler", False) for m in delivered_media)
    # Guaranteed cleanup of ALL 10 temp files and owned directory.
    assert not album_dir.exists()


@pytest.mark.asyncio
async def test_gallery_bad_request_splits_and_isolates_offending_photo(
    tmp_path, monkeypatch
):
    album_dir = tmp_path / "ss_split_case"
    album_dir.mkdir()
    screenshot_utils._register_owned_album(str(album_dir))
    items: list[tuple[float, str]] = []
    for i in range(10):
        p = album_dir / f"frame_{i:02d}.jpg"
        _make_jpeg(p)
        screenshot_utils._register_owned_file(
            screenshot_utils._canon_path(str(album_dir)), str(p)
        )
        items.append((float(i + 1) * 5.0, str(p)))

    delivered_paths: list[str] = []
    captions_seen: list[str] = []

    async def fake_send_media_group(chat_id, *, media, **kwargs):
        paths = [m.media for m in media]
        if any("frame_04.jpg" in p for p in paths):
            raise BadRequest("PHOTO_SAVE_FILE_INVALID")
        for m in media:
            delivered_paths.append(os.path.basename(m.media))
            if m.caption:
                captions_seen.append(m.caption)
        return [MagicMock(id=200 + idx) for idx in range(len(media))]

    async def fake_send_photo(chat_id, *, photo, caption=None, **kwargs):
        if "frame_04.jpg" in photo:
            raise BadRequest("PHOTO_SAVE_FILE_INVALID")
        delivered_paths.append(os.path.basename(photo))
        if caption:
            captions_seen.append(caption)
        return MagicMock(id=300)

    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "off")
    monkeypatch.setattr(
        gallery.pyro, "send_media_group", AsyncMock(side_effect=fake_send_media_group)
    )
    monkeypatch.setattr(
        gallery.pyro, "send_photo", AsyncMock(side_effect=fake_send_photo)
    )

    res = await gallery.upload_screenshot_gallery(
        chat_id=-1001,
        screenshot_items=items,
        title="Split Recovery",
        screenshot_dir=str(album_dir),
        has_spoiler=True,
    )

    assert res is not None and len(res) == 9
    assert sorted(delivered_paths) == [
        f"frame_{i:02d}.jpg" for i in range(10) if i != 4
    ]
    # Unified caption sent exactly once across all chunks.
    assert len(captions_seen) == 1
    assert "Split Recovery" in captions_seen[0]
    assert not album_dir.exists()


@pytest.mark.asyncio
async def test_gallery_bad_request_all_bad_is_bounded_and_cleans_up(
    tmp_path, monkeypatch
):
    items = []
    for i in range(10):
        p = tmp_path / f"bad_{i}.jpg"
        p.write_bytes(b"FAKE_JPEG")
        items.append((float(i + 1), str(p)))

    send_group = AsyncMock(side_effect=BadRequest("MEDIA_INVALID"))
    send_photo = AsyncMock(side_effect=BadRequest("MEDIA_INVALID"))
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "off")
    monkeypatch.setattr(gallery.pyro, "send_media_group", send_group)
    monkeypatch.setattr(gallery.pyro, "send_photo", send_photo)

    res = await gallery.upload_screenshot_gallery(
        chat_id=-1001, screenshot_items=items, title="All Bad"
    )
    assert res is None
    assert (send_group.await_count + send_photo.await_count) <= 8
    for _, p in items:
        assert not os.path.exists(p)


@pytest.mark.asyncio
async def test_gallery_non_recoverable_chat_bad_request_does_not_split(
    tmp_path, monkeypatch
):
    items = [
        (1.0, _make_jpeg(tmp_path / "a.jpg")),
        (2.0, _make_jpeg(tmp_path / "b.jpg")),
    ]
    send_group = AsyncMock(side_effect=BadRequest("CHAT_WRITE_FORBIDDEN"))
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "off")
    monkeypatch.setattr(gallery.pyro, "send_media_group", send_group)

    res = await gallery.upload_screenshot_gallery(
        chat_id=-1001, screenshot_items=items, title="Forbidden"
    )
    assert res is None
    send_group.assert_awaited_once()
    for _, p in items:
        assert not os.path.exists(p)


# ---------------------------------------------------------------------------
# 6. End-to-end Stage 3 parity between transcode_post.py and pipeline.py
#    + shared_frame_pool reset + degraded recovery + zero silent skips + timeline
# ---------------------------------------------------------------------------


def _make_inline_ctx(
    tmp_path: Path, *, quiet_mode: bool = False, missing_out: bool = False
):
    dl = tmp_path / "downloads" / "ep01.mkv"
    out = tmp_path / "encode" / "ep01_out.mkv"
    dl.parent.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    dl.write_bytes(b"source-bytes")
    if not missing_out:
        out.write_bytes(b"output-bytes")

    up_msg = MagicMock(id=5555)
    up_msg.reply = AsyncMock(return_value=MagicMock(copy=AsyncMock()))
    up_msg.copy = AsyncMock()
    upload_stage = UploadStageResult(
        telegram=UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=up_msg,
            messages=[up_msg],
        ),
        turbo=None,
    )
    msg_p = MagicMock(chat=SimpleNamespace(id=-1001), id=101)
    msg_p.delete = AsyncMock()

    ctx = SimpleNamespace(
        queue_id=(-1001, 77),
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        _id="-1001:101",
        name="ep01.mkv",
        dl=str(dl),
        out=str(out),
        title="Show",
        sn="1",
        epi="1",
        ani=False,
        v=None,
        f=None,
        n=None,
        m=("tg", "None"),
        rlsgrp=None,
        param_file="ffmpeg.txt",
        _parse_extra=None,
        _src_meta={"duration": 120.0, "height": 1080},
        _ckpt=None,
        _qmeta_job={},
        _job_preset_name="anime",
        _job_spoiler=False,
        _job_fchannel=0,
        _variant_fp=None,
        _pipe_anilist_cover=None,
        _tpl_hash="",
        _pass_idx=0,
        _set=0.0,
        eet=10.0,
        sdt=0.0,
        edt=2.0,
        sut=10.0,
        etime="10s",
        dtime="2s",
        mtime="0s",
        mux_args=None,
        nani="ffmpeg -i {} -c:v libx265 {}",
        smart_remuxed=False,
        smart_remux_note="",
        hw_fallback_used=False,
        decisions={"category": "general"},
        policies={},
        size_guard_note=None,
        target_size_note=None,
        watermark_note=None,
        hdr_note=None,
        visual_restore_note=None,
        vfr_guard_note=None,
        container_guard_note=None,
        autocrop_note=None,
        hardsub_note=None,
        loudnorm_note=None,
        smart_audio_note=None,
        acrf_note=None,
        track_policy_note=None,
        autorule_note=None,
        _dup_info=None,
        input_duration=120.0,
        is_batch=False,
        quiet_mode=quiet_mode,
        dump_task=None,
        download=None,
        download_ready=True,
        download_unregistered=False,
        self_cached=False,
        using_cached_self=False,
        used_prefetch=False,
        kept_original_path=False,
        isolated_thumb=None,
        handed_off_to_pipeline=False,
        keep_cached_download=False,
        keep_journal_ckpt=False,
        keep_job_map=False,
        keep_ejob_state=False,
        resume=SimpleNamespace(stage=None, delivered=set()),
        job_val=[
            "ep01.mkv",
            (123, None),
            (None, None, ("tg", "None"), None, (False, None)),
        ],
        message=None,
        msg_p=None if quiet_mode else msg_p,
        msg_t=None if quiet_mode else msg_p,
        op=None,
        sender_id=123,
        sender_id_num=123,
        log_channel=0,
        source_msg_id=77,
        encode=SimpleNamespace(_oom_fallback_used=False, _progress_state=None),
        forward_task=None,
    )
    return ctx, upload_stage, dl, out


def _make_pipeline_ctx(
    tmp_path: Path, *, quiet_mode: bool = False, missing_out: bool = False
):
    dl = tmp_path / "downloads" / "ep01.mkv"
    out = tmp_path / "encode" / "ep01_out.mkv"
    dl.parent.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    dl.write_bytes(b"source-bytes")
    if not missing_out:
        out.write_bytes(b"output-bytes")

    up_msg = MagicMock(id=5555)
    up_msg.reply = AsyncMock(return_value=MagicMock(copy=AsyncMock()))
    up_msg.copy = AsyncMock()
    upload_stage = UploadStageResult(
        telegram=UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=up_msg,
            messages=[up_msg],
        ),
        turbo=None,
    )
    ctx = UploadJobContext(
        queue_id=(-1001, 77),
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:101",
        name="ep01.mkv",
        fname="ep01_out.mkv",
        out=str(out),
        dl_to_clean=str(dl),
        input_duration=120.0,
        quiet_mode=quiet_mode,
        out_profile={"duration": 120.0},
    )
    return ctx, upload_stage, dl, out


async def _run_stage3_entrypoint(
    entrypoint: str,
    tmp_path: Path,
    monkeypatch,
    *,
    quiet_mode: bool = False,
    missing_out: bool = False,
    want_sheet: bool = False,
    want_sample: bool = False,
    gen_mock: AsyncMock | None = None,
    upload_gal_mock: AsyncMock | None = None,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "temp").mkdir(exist_ok=True)
    monkeypatch.setattr(pipeline_mod, "is_pipeline_overlap_enabled", lambda: False)
    monkeypatch.setattr(_bot, "auto_sheet", want_sheet, raising=False)
    monkeypatch.setattr(_bot, "auto_sample", want_sample, raising=False)
    monkeypatch.setattr(_bot, "screenshot_source", "encoded", raising=False)
    monkeypatch.setattr(_bot, "contact_sheet_source", "encoded", raising=False)
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    monkeypatch.setattr("bot.utils.local_db_utils._commit", lambda **kw: True)
    job_timeline.reset_memory()
    monkeypatch.setattr(job_timeline, "_loaded", True)

    if gen_mock is None:
        gen_mock = AsyncMock(
            return_value=[
                (10.0, str(tmp_path / "f1.jpg")),
                (20.0, str(tmp_path / "f2.jpg")),
            ]
        )
    if upload_gal_mock is None:
        upload_gal_mock = AsyncMock(return_value=[MagicMock(id=1), MagicMock(id=2)])

    if entrypoint == "transcode_post":
        ctx, upload_stage, dl, out = _make_inline_ctx(
            tmp_path, quiet_mode=quiet_mode, missing_out=missing_out
        )
    else:
        ctx, upload_stage, dl, out = _make_pipeline_ctx(
            tmp_path, quiet_mode=quiet_mode, missing_out=missing_out
        )

    # Pre-seed timeline as delivered (as record_encode_history does in production).
    job_timeline.record_event(
        "-1001:101", "delivered", meta={"history_id": "hist-1"}, persist=False
    )

    patches = [
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(conf, "FCHANNEL", 0),
        patch(
            "bot.workers.auto.transcode.upload_to_all",
            AsyncMock(return_value=upload_stage),
        ),
        patch(
            "bot.workers.auto.transcode._build_effective_job_caption",
            AsyncMock(return_value=("cap", {}, "", {"duration": 120.0})),
        ),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
        patch("bot.workers.auto.transcode.record_encode_history", AsyncMock()),
        patch("bot.workers.auto.transcode.retire_job", AsyncMock()),
        patch(
            "bot.workers.auto.transcode.save2db_queue_and_batches",
            AsyncMock(return_value=True),
        ),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
        patch("bot.workers.auto.transcode.s_remove"),
        patch("bot.workers.auto.transcode.ejob.pending", return_value=None),
        patch("bot.utils.screenshot_utils.generate_screenshots", gen_mock),
        patch(
            "bot.workers.uploaders.gallery.upload_screenshot_gallery", upload_gal_mock
        ),
        patch(
            "bot.utils.sheet_utils.generate_contact_sheet",
            AsyncMock(return_value=(str(tmp_path / "sheet.jpg"), {})),
        ),
        patch("bot.utils.sheet_utils.upload_contact_sheet", AsyncMock()),
        patch(
            "bot.utils.media_profile.probe_media_profile",
            AsyncMock(return_value={"duration": 120.0}),
        ),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        if entrypoint == "transcode_post":
            await transcode_post.deliver(ctx)
            if ctx.forward_task:
                await ctx.forward_task
        else:
            mgr = UploadPipelineManager(maxsize=1)
            await mgr._process_job(ctx)

    tl = job_timeline.get_timeline("-1001:101")
    return dl, out, gen_mock, upload_gal_mock, tl


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["transcode_post", "pipeline"])
async def test_shared_frame_pool_failure_does_not_block_gallery_cache_advice_parity(
    tmp_path, monkeypatch, entrypoint
):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(telemetry, "_try_malloc_trim", MagicMock(return_value=False))

    advised: list[str] = []
    round_advised: set[str] = set()
    cache_hot = [True]

    tight = _cgroup_mem(pct=78.0, avail_mib=210, anon_mib=150, file_mib=620)
    ok = _cgroup_mem(pct=60.0, avail_mib=400, anon_mib=150, file_mib=180)

    def fake_advise(p: str) -> bool:
        advised.append(p)
        round_advised.add(os.path.basename(p))
        if {"ep01_out.mkv", "ep01.mkv"}.issubset(round_advised):
            cache_hot[0] = False
        return True

    monkeypatch.setattr(file_io_mod, "advise_clean_file_cache", fake_advise)
    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        lambda **kw: tight if cache_hot[0] else ok,
    )

    gen_calls = []

    async def fake_gen(**kwargs):
        gen_calls.append(kwargs)
        if kwargs.get("count") == 16:
            # Failed shared pool read pages back into cache before crashing.
            round_advised.clear()
            cache_hot[0] = True
            raise RuntimeError("shared_frame_pool ffmpeg timeout")
        return [(10.0, str(tmp_path / "f1.jpg")), (20.0, str(tmp_path / "f2.jpg"))]

    dl, out, _gen, upload_gal, tl = await _run_stage3_entrypoint(
        entrypoint,
        tmp_path,
        monkeypatch,
        want_sheet=True,
        gen_mock=AsyncMock(side_effect=fake_gen),
    )

    # Gallery recovered after shared_frame_pool failure and re-evicted BOTH out and dl!
    upload_gal.assert_awaited_once()
    assert advised.count(str(out)) >= 2
    assert advised.count(str(dl)) >= 2
    assert tl is not None
    assert tl["status"] == "delivered"
    assert tl["meta"]["gallery_outcome"] == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["transcode_post", "pipeline"])
async def test_gallery_deferred_recovers_via_low_ram_degraded_mode_parity(
    tmp_path, monkeypatch, entrypoint
):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(telemetry, "_try_malloc_trim", MagicMock(return_value=False))
    monkeypatch.setattr(
        file_io_mod, "advise_clean_file_cache", MagicMock(return_value=True)
    )

    critical = _cgroup_mem(pct=91.0, avail_mib=90, anon_mib=780, file_mib=120)
    moderate = _cgroup_mem(pct=79.0, avail_mib=210, anon_mib=220, file_mib=560)

    # Track calls to real wait_for_stage3_ram_gate with zero sleep clock
    orig_gate = telemetry.wait_for_stage3_ram_gate
    gate_calls: list[tuple[str, dict]] = []

    async def spy_gate(label, **kwargs):
        gate_calls.append((label, dict(kwargs)))
        # Keep test deterministic & instant: override wait to 0 while recording requested max_wait_s.
        kw = dict(kwargs)
        kw["max_wait_s"] = 0.0
        return await orig_gate(label, **kw)

    monkeypatch.setattr(telemetry, "wait_for_stage3_ram_gate", spy_gate)
    # Initial gallery sees critical OOM -> deferred; gallery_retry sees moderate -> degraded!
    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        MagicMock(side_effect=[critical, moderate, moderate]),
    )

    dl, out, gen_mock, upload_gal, tl = await _run_stage3_entrypoint(
        entrypoint,
        tmp_path,
        monkeypatch,
    )

    # gallery_retry must receive a positive bounded max_wait_s + cache_advice + allow_degraded=True
    retry_calls = [(lbl, kw) for lbl, kw in gate_calls if lbl == "gallery_retry"]
    assert len(retry_calls) == 1
    retry_kw = retry_calls[0][1]
    assert retry_kw.get("max_wait_s", 0.0) > 0.0
    assert retry_kw.get("cache_advice") is not None
    assert str(out) in retry_kw["cache_advice"].paths
    assert str(dl) in retry_kw["cache_advice"].paths
    assert retry_kw.get("allow_degraded") is True

    # Degraded gallery ran with low_memory=True and reduced frame count (6)
    gen_mock.assert_awaited_once()
    assert gen_mock.await_args.kwargs.get("low_memory") is True
    assert gen_mock.await_args.kwargs.get("count") == 6
    upload_gal.assert_awaited_once()
    assert tl is not None
    assert tl["status"] == "delivered"
    assert tl["meta"]["gallery_outcome"] == "degraded"


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["transcode_post", "pipeline"])
@pytest.mark.parametrize(
    "scenario,expected_outcome,expected_log_token",
    [
        ("quiet_mode", "skipped:quiet_mode", "quiet_mode"),
        ("missing_output", "skipped:missing_output", "missing_output"),
        ("ram_gate_deferred", "skipped:ram_gate_deferred", "ram_gate_deferred"),
        ("empty_extraction", "failed:empty_extraction", "empty_extraction"),
        ("upload_failed", "failed:upload_failed", "upload_failed"),
    ],
)
async def test_stage3_zero_silent_skips_logged_and_recorded_in_timeline_parity(
    tmp_path,
    monkeypatch,
    caplog,
    entrypoint,
    scenario,
    expected_outcome,
    expected_log_token,
):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    critical = _cgroup_mem(pct=92.0, avail_mib=80, anon_mib=800, file_mib=100)
    if scenario == "ram_gate_deferred":
        monkeypatch.setattr(
            telemetry, "wait_for_stage3_ram_gate", AsyncMock(return_value=False)
        )
        monkeypatch.setattr(
            telemetry, "read_container_memory", MagicMock(return_value=critical)
        )
    else:
        monkeypatch.setattr(
            telemetry, "wait_for_stage3_ram_gate", AsyncMock(return_value=True)
        )

    gen_mock = AsyncMock(
        return_value=[]
        if scenario == "empty_extraction"
        else [(10.0, str(tmp_path / "f1.jpg"))]
    )
    up_gal_mock = AsyncMock(
        return_value=None if scenario == "upload_failed" else [MagicMock(id=1)]
    )

    with caplog.at_level(logging.INFO):
        caplog.clear()
        dl, out, _g, _u, tl = await _run_stage3_entrypoint(
            entrypoint,
            tmp_path,
            monkeypatch,
            quiet_mode=(scenario == "quiet_mode"),
            missing_out=(scenario == "missing_output"),
            gen_mock=gen_mock,
            upload_gal_mock=up_gal_mock,
        )

    assert expected_log_token in caplog.text
    # Never log full absolute media paths in skip/failure observability lines.
    skip_lines = [
        r.getMessage() for r in caplog.records if expected_log_token in r.getMessage()
    ]
    assert skip_lines
    assert all(str(out) not in line and str(dl) not in line for line in skip_lines)
    assert tl is not None
    assert tl["status"] == "delivered"
    assert tl["meta"]["gallery_outcome"] == expected_outcome
    assert any(
        ev.get("stage") == "gallery" and ev.get("detail") == expected_outcome
        for ev in tl["events"]
    )


@pytest.mark.asyncio
async def test_extract_frame_double_timeout_is_bounded_and_leaves_no_temp_files(
    tmp_path, monkeypatch
):
    out_jpg = tmp_path / "never_written.jpg"
    monkeypatch.setattr(
        screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 1)
    )
    monkeypatch.setattr(
        screenshot_utils, "_wrap_screenshot_ffmpeg_priority", lambda argv: argv
    )
    run_mock = AsyncMock(side_effect=TimeoutError("still too slow"))
    monkeypatch.setattr("bot.utils.sample_utils.run_subprocess_exec", run_mock)

    stats: dict[str, int] = {"timeouts": 0, "errors": 0, "blank_rejects": 0}
    ok = await screenshot_utils._extract_frame(
        "slow.mkv", 10.0, str(out_jpg), stats=stats
    )
    assert ok is False
    # Strictly bounded: 1 primary + 1 keyframe fallback seek only.
    assert run_mock.await_count == 2
    assert stats["timeouts"] == 1
    assert not out_jpg.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_generate_screenshots_tracks_blank_rejects_in_structured_warning(
    tmp_path, monkeypatch, caplog
):
    video = tmp_path / "dark.mkv"
    video.write_bytes(b"video")
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(_bot, "smart_frame_avoid_black", True)
    monkeypatch.setattr(
        screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 1)
    )

    async def fake_extract(video_path, ts, out_jpg):
        # Always write an unreadable/corrupt file so select_frame rejects it as blank/unreadable.
        Path(out_jpg).write_bytes(b"not-a-jpeg")
        return True

    monkeypatch.setattr(screenshot_utils, "_extract_frame", fake_extract)
    with caplog.at_level(logging.WARNING):
        caplog.clear()
        res = await screenshot_utils.generate_screenshots(
            str(video),
            count=2,
            duration=20.0,
            work_dir=str(tmp_path / "blank_out"),
            overlay_timestamps=False,
        )
    assert res == []
    assert "extracted=0/2" in caplog.text
    assert "blank_rejects=" in caplog.text and "blank_rejects=0" not in caplog.text


@pytest.mark.asyncio
async def test_gallery_cancellation_during_bad_request_recovery_cleans_owned_files(
    tmp_path, monkeypatch
):
    album_dir = tmp_path / "ss_cancel_rec"
    album_dir.mkdir()
    screenshot_utils._register_owned_album(str(album_dir))
    items = []
    for i in range(4):
        p = album_dir / f"f_{i}.jpg"
        _make_jpeg(p)
        screenshot_utils._register_owned_file(
            screenshot_utils._canon_path(str(album_dir)), str(p)
        )
        items.append((float(i + 1), str(p)))

    calls = 0

    async def fake_send_group(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BadRequest("PHOTO_SAVE_FILE_INVALID")
        raise asyncio.CancelledError

    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "off")
    monkeypatch.setattr(
        gallery.pyro, "send_media_group", AsyncMock(side_effect=fake_send_group)
    )

    with pytest.raises(asyncio.CancelledError):
        await gallery.upload_screenshot_gallery(
            chat_id=-1001,
            screenshot_items=items,
            title="Cancel Mid Recovery",
            screenshot_dir=str(album_dir),
        )
    assert not album_dir.exists()


@pytest.mark.asyncio
async def test_copy_gallery_to_log_copies_all_split_recovered_media_groups(monkeypatch):
    g1_m1 = SimpleNamespace(
        id=101, chat=SimpleNamespace(id=-1001), media_group_id="grp-a", copy=AsyncMock()
    )
    g1_m2 = SimpleNamespace(
        id=102, chat=SimpleNamespace(id=-1001), media_group_id="grp-a", copy=AsyncMock()
    )
    g2_m1 = SimpleNamespace(
        id=103, chat=SimpleNamespace(id=-1001), media_group_id="grp-b", copy=AsyncMock()
    )
    g2_m2 = SimpleNamespace(
        id=104, chat=SimpleNamespace(id=-1001), media_group_id="grp-b", copy=AsyncMock()
    )
    single_m = SimpleNamespace(
        id=105, chat=SimpleNamespace(id=-1001), media_group_id=None, copy=AsyncMock()
    )

    copy_group_mock = AsyncMock()
    monkeypatch.setattr(
        gallery.pyro, "copy_media_group", copy_group_mock, raising=False
    )

    ok = await gallery.copy_gallery_to_log(
        [g1_m1, g1_m2, g2_m1, g2_m2, single_m], -100999, source_chat_id=-1001
    )
    assert ok is True
    assert copy_group_mock.await_count == 2
    sent_mids = [call.kwargs["message_id"] for call in copy_group_mock.await_args_list]
    assert sent_mids == [101, 103]
    single_m.copy.assert_awaited_once_with(-100999)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["transcode_post", "pipeline"])
async def test_shared_frame_pool_ram_deferral_allows_gallery_degraded_fallback_parity(
    tmp_path, monkeypatch, entrypoint
):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(telemetry, "_try_malloc_trim", MagicMock(return_value=False))
    monkeypatch.setattr(
        file_io_mod, "advise_clean_file_cache", MagicMock(return_value=True)
    )

    moderate = _cgroup_mem(pct=78.0, avail_mib=215, anon_mib=210, file_mib=570)
    monkeypatch.setattr(
        telemetry, "read_container_memory", MagicMock(return_value=moderate)
    )

    orig_gate = telemetry.wait_for_stage3_ram_gate

    async def instant_gate(label, **kwargs):
        kw = dict(kwargs)
        kw["max_wait_s"] = 0.0
        return await orig_gate(label, **kw)

    monkeypatch.setattr(telemetry, "wait_for_stage3_ram_gate", instant_gate)

    _dl, _out, gen_mock, upload_gal, tl = await _run_stage3_entrypoint(
        entrypoint,
        tmp_path,
        monkeypatch,
        want_sheet=True,
    )

    # shared_frame_pool deferred (allow_degraded=False), but priority gallery succeeded in low-RAM mode!
    gen_mock.assert_awaited_once()
    assert gen_mock.await_args.kwargs.get("low_memory") is True
    assert gen_mock.await_args.kwargs.get("count") == 6
    upload_gal.assert_awaited_once()
    assert tl is not None
    assert tl["status"] == "delivered"
    assert tl["meta"]["gallery_outcome"] == "degraded"
