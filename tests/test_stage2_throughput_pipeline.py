"""Stage 2 Unit Tests: CACHE_DL v2 (P2), Smart Remux v2 (P3), Unified MediaProfile (P4), Per-DC AIMD (P5), Pooled HTTP & AniList LRU (P6)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import ani_utils, http_pool, media_profile, os_utils, track_utils
from bot.utils import tg_gate as tg_gate_mod
from bot.workers.downloaders import dl_helpers
from bot.workers.encoders import encode as encode_mod
from bot.workers.uploaders import turbo

# ======================================================================
# P2: Disk-Budget-Aware Lookahead Prefetcher (CACHE_DL v2)
# ======================================================================


@pytest.mark.asyncio
async def test_p2_prefetch_manager_disk_budget_ready_staging_and_reorder_survival(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()

    pm = dl_helpers.PrefetchManager()
    gib = 1024 ** 3

    # Exact disk budget formula: usable = free - (DISK_MIN_FREE_GB + 2.0) * GiB - active_est_output_bytes
    with (
        patch.object(conf, "DISK_MIN_FREE_GB", 2.0),
        patch.object(dl_helpers.shutil, "disk_usage", return_value=SimpleNamespace(free=10 * gib, total=20 * gib, used=10 * gib)),
    ):
        # 10 GiB - (2 + 2) GiB - 1 GiB = 5 GiB
        assert pm.compute_usable_budget_bytes(active_est_output_bytes=1 * gib) == 5 * gib
        assert pm.has_disk_budget(4 * gib, active_est_output_bytes=1 * gib) is True
        assert pm.has_disk_budget(6 * gib, active_est_output_bytes=1 * gib) is False

    # Ready staging, eviction past CACHE_DL_MAX_ITEMS=2, survival on preserve_ready=True, and atomic claim_ready
    with patch.object(conf, "CACHE_DL_MAX_ITEMS", 2):
        for idx in (1, 2, 3):
            rp = pm.ready_path(f"downloads/ep{idx}.mkv", (1, idx))
            Path(rp).parent.mkdir(parents=True, exist_ok=True)
            payload = f"ep{idx}_payload".encode()
            Path(rp).write_bytes(payload)
            pm.register_ready((1, idx), rp, f"downloads/ep{idx}.mkv", len(payload))

        # Oldest (1, 1) evicted; (1, 2) and (1, 3) retained
        assert not pm.has_ready((1, 1))
        assert pm.has_ready((1, 2))
        assert pm.has_ready((1, 3))

        # Reordering preserves completed .ready files
        orig_pm = dl_helpers.prefetch_manager
        dl_helpers.prefetch_manager = pm
        try:
            dl_helpers.cancel_prefetch(target_qid=(1, 2), preserve_ready=True)
            assert pm.has_ready((1, 2))

            # Atomic claim_ready moves .ready -> target dl
            target_dl = str(tmp_path / "downloads" / "ep2.mkv")
            claimed = pm.claim_ready((1, 2), target_dl)
            assert claimed == target_dl
            assert Path(target_dl).read_bytes() == b"ep2_payload"
            assert not pm.has_ready((1, 2))
        finally:
            dl_helpers.prefetch_manager = orig_pm


@pytest.mark.asyncio
async def test_p2_cache_dl_skips_when_disk_budget_exhausted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    dl_helpers.cancel_prefetch(force=True)
    try:
        _bot.queue.clear()
        _bot.queue[(1, 1)] = ["active.mkv", (1, None), ("v1", None, ("tg", "None"), None, (False, None))]
        _bot.queue[(1, 2)] = ["next.mkv", (1, None), ("v1", None, ("tg", "None"), None, (False, None))]
        _bot.queue_meta[(1, 2)] = {"size_bytes": 2 * (1024 ** 3)}

        with (
            patch.object(dl_helpers.prefetch_manager, "has_disk_budget", return_value=False),
            patch.object(dl_helpers, "download2", AsyncMock()) as m_dl2,
        ):
            await dl_helpers.cache_dl(active_queue_id=(1, 1))
        m_dl2.assert_not_awaited()
    finally:
        dl_helpers.cancel_prefetch(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)


# ======================================================================
# P3: Smart Remux v2 (bitrate/height ceilings + no-op scale recognition)
# ======================================================================


def test_p3_smart_remux_v2_noop_scale_and_bitrate_height_guards():
    meta_1080_ok = {"vcodec": "hevc", "width": 1920, "height": 1080, "bitrate_bps": 1_800_000}
    meta_1080_hi = {"vcodec": "hevc", "width": 1920, "height": 1080, "bitrate_bps": 6_000_000}
    meta_720_ok = {"vcodec": "hevc", "width": 1280, "height": 720, "bitrate_bps": 1_200_000}
    meta_4k_ok = {"vcodec": "hevc", "width": 3840, "height": 2160, "bitrate_bps": 2_000_000}

    # 1. Exact no-op scale=-2:1080 on 1080p HEVC <= 2500kbps -> remuxes & strips -vf!
    cmd_scale1080 = ["ffmpeg", "-i", "in.mkv", "-vf", "scale=-2:1080", "-c:v", "libx265", "-crf", "26", "out.mkv"]
    rew, ok, note = encode_mod.maybe_prepare_smart_remux(cmd_scale1080, meta_1080_ok, max_kbps=2500, max_height=1080)
    assert ok is True
    assert "-c:v" in rew and rew[rew.index("-c:v") + 1] == "copy"
    assert "-vf" not in rew and "-crf" not in rew
    assert "copy" in note

    # 2. min() scale cap on 720p <= 1080p -> no-op remux!
    cmd_min = ["ffmpeg", "-i", "in.mkv", "-vf", "scale=-2:'min(1080,ih)'", "-c:v", "libx265", "out.mkv"]
    _, ok_min, _ = encode_mod.maybe_prepare_smart_remux(cmd_min, meta_720_ok, max_kbps=2500, max_height=1080)
    assert ok_min is True

    # 3. High bitrate (> SMART_REMUX_MAX_KBPS) -> must NOT remux (needs re-encode to compress!)
    _, ok_hi, _ = encode_mod.maybe_prepare_smart_remux(cmd_scale1080, meta_1080_hi, max_kbps=2500, max_height=1080)
    assert ok_hi is False

    # 4. 4K source (> SMART_REMUX_MAX_HEIGHT=1080) -> must NOT remux!
    cmd_plain = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mkv"]
    _, ok_4k, _ = encode_mod.maybe_prepare_smart_remux(cmd_plain, meta_4k_ok, max_kbps=2500, max_height=1080)
    assert ok_4k is False

    # 5. Downscale required (scale=-2:720 on 1080p) -> must NOT remux!
    cmd_down = ["ffmpeg", "-i", "in.mkv", "-vf", "scale=-2:720", "-c:v", "libx265", "out.mkv"]
    _, ok_down, _ = encode_mod.maybe_prepare_smart_remux(cmd_down, meta_1080_ok, max_kbps=2500, max_height=1080)
    assert ok_down is False

    # 6. Active visual transform (crop/drawtext/tonemap) -> must NOT remux!
    cmd_crop = ["ffmpeg", "-i", "in.mkv", "-vf", "crop=1920:800:0:140,scale=-2:1080", "-c:v", "libx265", "out.mkv"]
    _, ok_crop, _ = encode_mod.maybe_prepare_smart_remux(cmd_crop, meta_1080_ok, max_kbps=2500, max_height=1080)
    assert ok_crop is False


# ======================================================================
# P4: Unified Single-Probe MediaProfile
# ======================================================================


@pytest.mark.asyncio
async def test_p4_unified_single_probe_enrichment_and_cache_reuse(tmp_path):
    vid = tmp_path / "hdr_sample.mkv"
    vid.write_bytes(b"HEADER_BYTES" * 100)

    ffprobe_json = json.dumps({
        "format": {"duration": "125.4", "bit_rate": "3200000", "size": "50000000"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 3840,
                "height": 2160,
                "pix_fmt": "yuv420p10le",
                "bits_per_raw_sample": "10",
                "color_primaries": "bt2020",
                "color_space": "bt2020nc",
                "color_transfer": "smpte2084",
                "r_frame_rate": "24000/1001",
                "avg_frame_rate": "24000/1001",
                "disposition": {"default": 1},
            },
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "aac",
                "channels": 2,
                "bit_rate": "192000",
                "tags": {"language": "jpn", "title": "Japanese Stereo"},
                "disposition": {"default": 1},
            },
            {
                "index": 2,
                "codec_type": "audio",
                "codec_name": "ac3",
                "channels": 6,
                "bit_rate": "384000",
                "tags": {"language": "eng", "title": "Director Commentary"},
                "disposition": {"comment": 1},
            },
            {
                "index": 3,
                "codec_type": "subtitle",
                "codec_name": "ass",
                "tags": {"language": "eng", "title": "English Signs"},
                "disposition": {"default": 1},
            },
        ],
    })

    media_profile.clear_media_profile_cache()
    probe_calls = 0

    async def fake_enshell(cmd, **_kw):
        nonlocal probe_calls
        probe_calls += 1
        return (None, ffprobe_json, "")

    # Keep __module__ == "bot.utils.os_utils" so os_utils functions route through unified MediaProfile cache
    fake_enshell.__module__ = os_utils.__name__

    with patch.object(os_utils, "enshell", fake_enshell):
        prof = await media_profile.probe_media_profile(str(vid))
        dur_w_h = await os_utils.get_video_metadata(str(vid))
        s_dur = await os_utils.get_stream_duration(str(vid))
        a_lang, s_lang = await os_utils.get_stream_info(str(vid))
        streams = await track_utils.probe_streams(str(vid))

    # Exactly ONE ffprobe invocation served all 5 consumers!
    assert probe_calls == 1
    assert prof["color_primaries"] == "bt2020"
    assert prof["color_space"] == "bt2020nc"
    assert prof["color_transfer"] == "smpte2084"
    assert prof["bit_depth"] == 10
    assert prof["r_frame_rate"] == "24000/1001"
    assert abs(prof["fps"] - 23.976) < 0.01
    assert len(prof["audio_tracks"]) == 2
    assert prof["audio_tracks"][1]["disposition"]["comment"] is True
    assert dur_w_h == (125, 3840, 2160)
    assert s_dur == 125
    assert a_lang == "jpn|eng"
    assert s_lang == "eng"
    assert len(streams) == 4


# ======================================================================
# P5: Per-DC GetFile AIMD + RingThroughputTracker
# ======================================================================


@pytest.mark.asyncio
async def test_p5_per_dc_aimd_isolation_and_ring_throughput_tracker():
    gate = tg_gate_mod.TelegramMediaGate(
        download_concurrency=1,
        upload_concurrency=2,
        getfile_concurrency=2,
        getfile_min_interval=0.05,
        getfile_adaptive=True,
    )

    # DC 2 hits FloodWait -> backs off DC 2 ONLY; DC 4 stays at full concurrency & 0 cooldown!
    gate.record_getfile_floodwait(5.0, dc_id=2)
    per_dc = gate.get_per_dc_stats()
    assert per_dc[2]["effective_concurrency"] == 1
    assert per_dc[2]["cooldown_remaining"] > 4.0

    # DC 4 should execute immediately without sleeping DC 2's 5s cooldown!
    t0 = time.monotonic()
    async with gate.getfile_slot(dc_id=4):
        pass
    assert (time.monotonic() - t0) < 0.5
    per_dc2 = gate.get_per_dc_stats()
    assert per_dc2[4]["effective_concurrency"] == 2
    assert per_dc2[4]["cooldown_remaining"] == 0.0

    # RingThroughputTracker keeps bounded 10 entries & calculates rolling MB/s
    tracker = gate.throughput
    for i in range(15):
        tracker.record_download(f"ep{i}.mkv", 10 * 1024 * 1024, 2.0)  # 5.0 MB/s
    for i in range(12):
        tracker.record_upload(f"ep{i}.mkv", 20 * 1024 * 1024, 2.0)  # 10.0 MB/s

    snap = tracker.snapshot()
    assert snap["dl_samples"] == 10
    assert snap["ul_samples"] == 10
    assert snap["rolling_dl_mbps"] == 5.0
    assert snap["rolling_ul_mbps"] == 10.0


# ======================================================================
# P6: Pooled aiohttp Session + 6h AniList LRU Cache + 1 MiB Turbo Chunks
# ======================================================================


@pytest.mark.asyncio
async def test_p6_http_pool_singleton_anilist_lru_and_turbo_chunk_size():
    assert turbo._CHUNK_SIZE == 1024 * 1024

    s1 = await http_pool.get_http_session()
    s2 = await http_pool.get_http_session()
    assert s1 is s2
    assert not s1.closed
    await http_pool.close_http_session()
    assert s1.closed

    # AniList LRU cache hit & miss behavior
    ani_utils.clear_ani_cache()
    post_calls = 0

    class _FakeResp:
        status = 200

        async def json(self):
            return {"data": {"Media": {"id": 101, "title": {"romaji": "Sousou no Frieren"}}}}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _FakeSess:
        def post(self, *a, **kw):
            nonlocal post_calls
            post_calls += 1
            return _FakeResp()

    with patch.object(ani_utils, "get_http_session", AsyncMock(return_value=_FakeSess())):
        r1 = await ani_utils.get_ani_info(title="Frieren")
        r2 = await ani_utils.get_ani_info(title="Frieren")
        assert r1["id"] == 101 and r2["id"] == 101
        assert post_calls == 1
        stats = ani_utils.get_ani_cache_stats()
        assert stats["hits"] == 1 and stats["misses"] == 1 and stats["entries"] == 1
    ani_utils.clear_ani_cache()


# ======================================================================
# Hotfix Regressions: Multi-line FFmpeg `\\\n` + CACHE_DL v2 get_cached()
# ======================================================================


def test_multiline_ffmpeg_line_continuations_sanitize_progress_and_cgroup_tune():
    from bot.utils import preset_utils, track_utils
    from bot.workers.auto import transcode

    raw_multiline = (
        'ffmpeg -i "{}" \\\n'
        "-c:v libx265 -preset veryfast -crf 28 \\\n"
        "-x265-params pools=1 \\\n"
        "-threads 1 \\\n"
        '"{}"'
    )

    clean = encode_mod.sanitize_ffmpeg_template(raw_multiline)
    assert "\n" not in clean and "\r" not in clean
    assert clean == 'ffmpeg -i "{}" -c:v libx265 -preset veryfast -crf 28 -x265-params pools=1 -threads 1 "{}"'

    # Also handles fenced CRLF continuations and raw Telegram multi-line pastes without backslashes
    fenced_crlf = "```bash\r\nffmpeg -i \"{}\" \\\r\n  -c:v libx265 \\\r\n  -threads 1 \"{}\"\r\n```"
    assert encode_mod.sanitize_ffmpeg_template(fenced_crlf) == 'ffmpeg -i "{}" -c:v libx265 -threads 1 "{}"'

    raw_newlines = 'ffmpeg -i "{}"\n-c:v libx265\n-threads 1 "{}"'
    assert encode_mod.sanitize_ffmpeg_template(raw_newlines) == 'ffmpeg -i "{}" -c:v libx265 -threads 1 "{}"'

    # _build_ffmpeg_exec + prepare_ffmpeg_args -> zero \n tokens & progress_injected=True
    argv = transcode._build_ffmpeg_exec(raw_multiline, "downloads/in.mkv", "encode/out.mkv")
    assert isinstance(argv, list)
    assert all("\n" not in tok and "\r" not in tok for tok in argv)
    assert "-c:v" in argv and "-threads" in argv
    assert argv[argv.index("-threads") + 1] == "1"

    prog_argv = encode_mod.prepare_ffmpeg_args(argv)
    assert "-progress" in prog_argv and "pipe:1" in prog_argv and "-nostats" in prog_argv
    assert all("\n" not in tok and "\r" not in tok for tok in prog_argv)

    # prepare_ffmpeg_command on raw string also strips continuations & injects -progress
    prog_str = encode_mod.prepare_ffmpeg_command(raw_multiline)
    assert "\n" not in prog_str and "-progress pipe:1" in prog_str and "-nostats" in prog_str

    # apply_cgroup_tune respects explicit `-threads 1` on both raw string & list argv
    import shlex

    tuned_str, _note_str = encode_mod.apply_cgroup_tune(
        raw_multiline,
        src_height=1080,
        cgroup_mem_bytes=2 * 1024**3,
        cgroup_vcpus=4.0,
    )
    assert "\n" not in tuned_str
    tuned_tokens = shlex.split(tuned_str, posix=True)
    assert tuned_tokens.count("-threads") == 1
    assert tuned_tokens[tuned_tokens.index("-threads") + 1] == "1"
    assert "pools=1" in tuned_str

    tuned_argv, _note_argv = encode_mod.apply_cgroup_tune(
        argv,
        src_height=1080,
        cgroup_mem_bytes=2 * 1024**3,
        cgroup_vcpus=4.0,
    )
    assert tuned_argv.count("-threads") == 1
    assert tuned_argv[tuned_argv.index("-threads") + 1] == "1"

    # Defensive sanitization in preset_utils and track_utils
    assert "libx265" in preset_utils.summarize_preset_command(raw_multiline)
    assert "crf=28" in preset_utils.summarize_preset_command(raw_multiline)
    mapped = track_utils.apply_map_override(raw_multiline, ["-map", "0:v:0", "-map", "0:a:0"])
    assert "\n" not in mapped and "-c:v" in mapped


@pytest.mark.asyncio
async def test_get_cached_wired_to_prefetch_manager_ready_inflight_and_cancelled(tmp_path):
    from types import SimpleNamespace

    from bot.config import _bot
    from bot.utils import msg_utils

    pm = dl_helpers.prefetch_manager
    orig_ready = pm.ready.copy()
    orig_in_flight = pm.in_flight.copy()
    orig_stages = pm.stage_paths.copy()
    orig_cached = _bot.cached
    orig_cache_task = dl_helpers._cache_task
    orig_cache_dl = dl_helpers._cache_dl_path
    orig_cache_stage = dl_helpers._cache_stage_path
    orig_cache_qid = dl_helpers._cache_target_qid

    try:
        pm.ready.clear()
        pm.in_flight.clear()
        pm.stage_paths.clear()
        dl_helpers._cache_task = None
        dl_helpers._cache_dl_path = None
        dl_helpers._cache_stage_path = None
        dl_helpers._cache_target_qid = None
        _bot.cached = False

        sender = SimpleNamespace(first_name="Owner")
        logger_spy = AsyncMock()

        with patch.object(msg_utils, "edit_message", new_callable=AsyncMock), \
             patch.object(msg_utils, "logger", logger_spy):

            # Case 1: Already `.ready` in PrefetchManager -> promoted atomically to `dl`
            qid1 = (-1001, 501)
            dl1 = tmp_path / "downloads" / "ep01.mkv"
            ready1 = Path(pm.ready_path(str(dl1), qid1))
            ready1.parent.mkdir(parents=True, exist_ok=True)
            ready1.write_bytes(b"READY_VIDEO_BYTES")
            pm.register_ready(qid1, str(ready1), str(dl1), len(b"READY_VIDEO_BYTES"))

            ok1 = await msg_utils.get_cached(str(dl1), sender, 1, None, None, queue_id=qid1)
            assert ok1 is True
            assert dl1.is_file() and dl1.read_bytes() == b"READY_VIDEO_BYTES"
            assert not ready1.exists()
            assert logger_spy.await_count == 0

            # Case 1b: Already `.ready`, caller omits queue_id -> matched by dl_path & promoted
            qid1b = (-1001, 502)
            dl1b = tmp_path / "downloads" / "ep02.mkv"
            ready1b = Path(pm.ready_path(str(dl1b), qid1b))
            ready1b.write_bytes(b"READY_BY_DL_PATH")
            pm.register_ready(qid1b, str(ready1b), str(dl1b), len(b"READY_BY_DL_PATH"))

            ok1b = await msg_utils.get_cached(str(dl1b), sender, 1, None, None)
            assert ok1b is True
            assert dl1b.is_file() and dl1b.read_bytes() == b"READY_BY_DL_PATH"
            assert logger_spy.await_count == 0

            # Case 2: Active in-flight `.part` prefetch -> get_cached awaits completion, then promotes `.ready` -> `dl`
            qid2 = (-1001, 503)
            dl2 = tmp_path / "downloads" / "ep03.mkv"
            part2 = Path(pm.part_path(str(dl2), qid2, "abcdef12"))
            ready2 = Path(pm.ready_path(str(dl2), qid2))
            part2.parent.mkdir(parents=True, exist_ok=True)

            async def _fake_inflight():
                part2.with_name(part2.name + ".temp").write_bytes(b"CHUNKS_IN_PROGRESS")
                await asyncio.sleep(0.05)
                part2.with_name(part2.name + ".temp").unlink(missing_ok=True)
                ready2.write_bytes(b"COMPLETED_PREFETCH_PAYLOAD")
                pm.register_ready(qid2, str(ready2), str(dl2), len(b"COMPLETED_PREFETCH_PAYLOAD"))
                pm.in_flight.pop(qid2, None)
                pm.stage_paths.pop(qid2, None)
                return str(ready2)

            t2 = asyncio.create_task(_fake_inflight())
            pm.in_flight[qid2] = t2
            pm.stage_paths[qid2] = str(part2)

            ok2 = await asyncio.wait_for(
                msg_utils.get_cached(str(dl2), sender, 1, None, None, queue_id=qid2),
                timeout=3.0,
            )
            assert ok2 is True
            assert dl2.is_file() and dl2.read_bytes() == b"COMPLETED_PREFETCH_PAYLOAD"
            assert not ready2.exists()
            assert logger_spy.await_count == 0

            # Case 3a: Cancelled in-flight prefetch -> returns False cleanly, zero logger traceback
            qid3 = (-1001, 504)
            dl3 = tmp_path / "downloads" / "ep04.mkv"
            part3 = Path(pm.part_path(str(dl3), qid3, "deadbeef"))

            async def _fake_cancelled():
                await asyncio.sleep(5.0)

            t3 = asyncio.create_task(_fake_cancelled())
            pm.in_flight[qid3] = t3
            pm.stage_paths[qid3] = str(part3)

            async def _cancel_soon():
                await asyncio.sleep(0.03)
                t3.cancel()

            canceller = asyncio.create_task(_cancel_soon())
            ok3 = await asyncio.wait_for(
                msg_utils.get_cached(str(dl3), sender, 1, None, None, queue_id=qid3),
                timeout=3.0,
            )
            await canceller
            assert ok3 is False
            assert not dl3.exists()
            assert logger_spy.await_count == 0

            # Case 3b: Absent prefetch (never started / already evicted) -> returns False cleanly, zero traceback
            qid4 = (-1001, 505)
            dl4 = tmp_path / "downloads" / "ep05.mkv"
            ok4 = await msg_utils.get_cached(str(dl4), sender, 1, None, None, queue_id=qid4)
            assert ok4 is False
            assert logger_spy.await_count == 0
    finally:
        pm.ready.clear()
        pm.ready.update(orig_ready)
        pm.in_flight.clear()
        pm.in_flight.update(orig_in_flight)
        pm.stage_paths.clear()
        pm.stage_paths.update(orig_stages)
        _bot.cached = orig_cached
        dl_helpers._cache_task = orig_cache_task
        dl_helpers._cache_dl_path = orig_cache_dl
        dl_helpers._cache_stage_path = orig_cache_stage
        dl_helpers._cache_target_qid = orig_cache_qid
