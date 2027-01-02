"""Offline regression tests for RAM reduction and memory forensics fixes."""

from __future__ import annotations

import gc
import gzip
import json
import os
import pickle
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from bot.utils import (
    ani_utils,
    autosub_utils,
    db_utils,
    log_utils,
    media_sampling,
    memory_forensics,
    nsfw_visual,
    quality_utils,
    queue_query,
    rss_utils,
    sample_utils,
    screenshot_utils,
    sheet_utils,
    storyboard,
    telemetry,
    ytdlp_utils,
)
from bot.web import api, media, ops, rbac, server
from bot.workers.downloaders import dl_helpers
from bot.workers.encoders import encode_cmd
from bot.workers.handlers import stuff
from tests.dashboard_client import dashboard_post

MIB = 1024 * 1024


# ---------------------------------------------------------------------------
# Fix 1 — Boot RSS, Lazy Imports, Dockerfile glibc, GC & reclaim_memory
# ---------------------------------------------------------------------------


def test_requirements_and_dockerfile_glibc_tuning():
    reqs = Path("requirements.txt").read_text(encoding="utf-8")
    assert "country_converter" not in reqs
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "MALLOC_ARENA_MAX=2" in dockerfile
    assert "MALLOC_TRIM_THRESHOLD_=131072" in dockerfile
    assert "MALLOC_MMAP_THRESHOLD_=131072" in dockerfile


def test_conconvert_uses_pycountry_and_aliases():
    assert ani_utils.conconvert("JP") == "Jpn"
    assert ani_utils.conconvert("us") == "Usa"
    assert ani_utils.conconvert("UK") == "Gbr"
    assert ani_utils.conconvert("EL") == "Grc"
    assert ani_utils.conconvert("XK") == "Xkx"
    assert ani_utils.conconvert("") == ""
    assert ani_utils.conconvert(None) == ""
    assert ani_utils.conconvert("unknown") == ""
    assert ani_utils.conconvert("ZZ") == ""


def test_bot_gc_threshold_and_lazy_tgp_client():
    import bot

    assert gc.get_threshold() == (700, 10, 5)
    assert callable(bot.get_tgp_client)
    assert not tracemalloc.is_tracing()


def test_reclaim_memory_safe_structure(monkeypatch):
    monkeypatch.setattr(telemetry, "_try_malloc_trim", lambda: True)
    res = telemetry.reclaim_memory("unit_test")
    assert res["reason"] == "unit_test"
    assert isinstance(res["collected"], int)
    assert res["malloc_trimmed"] is True
    assert res["rss_before_bytes"] >= 0
    assert res["rss_after_bytes"] >= 0
    assert res["freed_bytes"] >= 0


def test_rss_and_manage_lazy_feedparse_exposed():
    from bot.workers.handlers import manage

    assert callable(rss_utils.feedparse)
    assert callable(manage.feedparse)
    parsed = rss_utils.feedparse("<rss><channel><title>T</title></channel></rss>")
    assert parsed.feed.title == "T"


# ---------------------------------------------------------------------------
# Fix 2 — wzgram defaults, DB mirror single-serialize, Mongo pool, SQLite PRAGMAs
# ---------------------------------------------------------------------------


def test_wzgram_env_defaults_and_init_kwargs():
    init_src = Path("bot/__init__.py").read_text(encoding="utf-8")
    assert 'setdefault("WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT", "180")' in init_src
    assert 'setdefault("WZGRAM_PEER_CACHE", "512")' in init_src
    assert 'setdefault("WZGRAM_UPLOAD_POOL_BOT", "2")' in init_src
    for kw in (
        "max_message_cache_size",
        "max_topic_cache_size",
        "fetch_stories",
        "fetch_topics",
    ):
        assert kw in init_src


def test_db_mirror_serializes_once_and_flushes_bytes(monkeypatch):
    seen_updates = []

    class FakeColl:
        def update_one(self, flt, doc, upsert=False):
            seen_updates.append((flt, doc, upsert))

    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "filterdb", FakeColl())
    monkeypatch.setattr(db_utils, "_mongo_store_seq", {})
    monkeypatch.setattr(db_utils, "_mongo_store_latest", {})
    monkeypatch.setattr(db_utils, "_mongo_store_written_seq", {})
    monkeypatch.setattr(db_utils, "_mongo_store_io_locks", {})

    payload = {"records": [{"id": "a", "name": "ep1"}]}
    seqs = db_utils.reserve_mongo_store_seq({"test_store": payload})
    assert seqs["test_store"] == 1
    stored_seq, stored_val = db_utils._mongo_store_latest["test_store"]
    assert stored_seq == 1
    assert isinstance(stored_val, bytes)
    # Mutating original dict after reservation cannot corrupt serialized snapshot.
    payload["records"].append({"id": "b"})
    assert db_utils._flush_single_mongo_store("test_store", 1, raise_on_error=True) is True
    assert "test_store" not in db_utils._mongo_store_latest
    sent = seen_updates[0][1]["$set"]["test_store"]
    assert isinstance(sent, bytes)
    assert pickle.loads(sent) == {"records": [{"id": "a", "name": "ep1"}]}


def test_mongo_client_pool_and_sqlite_pragmas(tmp_path):
    before_src = Path("bot/startup/before.py").read_text(encoding="utf-8")
    assert "maxPoolSize=5" in before_src
    assert "maxIdleTimeMS=60000" in before_src
    assert "serverSelectionTimeoutMS=10000" in before_src
    assert "connectTimeoutMS=10000" in before_src

    from bot.utils.sqlite_state import BUILTIN_STORES, State

    assert "memory_blackbox" in BUILTIN_STORES
    db_file = tmp_path / "state.sqlite3"
    state = State(db_file, {})
    try:
        assert state.db.execute("PRAGMA cache_size").fetchone()[0] == -1024
        assert state.db.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert state.db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 250
    finally:
        state.close()


def test_queue_query_caps_and_undo_pressure_eviction(monkeypatch):
    assert queue_query._COMPLETED_QID_CAP == 512
    assert queue_query._QFILTER_TOKEN_CAP == 32
    queue_query.save_queue_undo_snapshot({}, {}, "test", now=100.0)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {"pressure_pct": 85.0, "pct": 85.0})
    assert queue_query.peek_queue_undo_snapshot(max_age_s=600.0, now=110.0) is None
    assert queue_query._UNDO_SNAPSHOT is None


# ---------------------------------------------------------------------------
# Fix 3 — FFmpeg, ML & Cross-Stage Concurrency Caps
# ---------------------------------------------------------------------------


def test_apply_cgroup_tune_ultra_low_ram_caps():
    # SVT-AV1 lookahead=8 + filter_threads=1
    svt = ["ffmpeg", "-i", "in.mkv", "-filter_threads", "4", "-vf", "scale=1280:-2", "-c:v", "libsvtav1", "out.mkv"]
    tuned_svt, _ = encode_cmd.apply_cgroup_tune(svt, cgroup_mem_bytes=512 * MIB, cgroup_vcpus=2.0)
    assert tuned_svt[tuned_svt.index("-filter_threads") + 1] == "1"
    svt_p = tuned_svt[tuned_svt.index("-svtav1-params") + 1]
    assert "lp=1" in svt_p and "lookahead=8" in svt_p

    # x264 without -x264-params gets injected rc-lookahead & lookahead-threads
    x264 = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "out.mkv"]
    tuned_x264, _ = encode_cmd.apply_cgroup_tune(x264, cgroup_mem_bytes=512 * MIB, cgroup_vcpus=2.0)
    assert tuned_x264[tuned_x264.index("-rc-lookahead") + 1] == "12"
    x264_p = tuned_x264[tuned_x264.index("-x264-params") + 1]
    assert "lookahead-threads=1" in x264_p and "rc-lookahead=12" in x264_p

    # x264 with existing oversized params gets capped
    x264_big = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-x264-params", "rc-lookahead=40:lookahead-threads=4", "out.mkv"]
    tuned_x264_big, _ = encode_cmd.apply_cgroup_tune(x264_big, cgroup_mem_bytes=512 * MIB, cgroup_vcpus=2.0)
    x264_bp = tuned_x264_big[tuned_x264_big.index("-x264-params") + 1]
    assert "rc-lookahead=12" in x264_bp and "lookahead-threads=1" in x264_bp

    # libaom-av1 caps lag-in-frames=8 and row-mt=0
    aom = ["ffmpeg", "-i", "in.mkv", "-c:v", "libaom-av1", "-lag-in-frames", "25", "-row-mt", "1", "out.mkv"]
    tuned_aom, _ = encode_cmd.apply_cgroup_tune(aom, cgroup_mem_bytes=512 * MIB, cgroup_vcpus=2.0)
    assert tuned_aom[tuned_aom.index("-lag-in-frames") + 1] == "8"
    assert tuned_aom[tuned_aom.index("-row-mt") + 1] == "0"


def test_build_oom_hevc_command_respects_1gib_limit():
    src_cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libsvtav1", "-preset", "6", "out.mkv"]
    low = encode_cmd.build_oom_hevc_command(src_cmd, memory_limit_bytes=1024 * MIB)
    assert low is not None
    assert low[low.index("-pix_fmt") + 1] == "yuv420p"
    assert "rc-lookahead=10" in low[low.index("-x265-params") + 1]
    assert low[low.index("-threads:v") + 1] == "2"
    assert low[low.index("-filter_threads") + 1] == "1"
    assert low[low.index("-filter_complex_threads") + 1] == "1"

    high = encode_cmd.build_oom_hevc_command(src_cmd, memory_limit_bytes=4 * 1024 * MIB)
    assert high is not None
    assert high[high.index("-pix_fmt") + 1] == "yuv420p10le"
    assert "rc-lookahead=12" in high[high.index("-x265-params") + 1]


def test_sample_and_media_sampling_lookahead_caps():
    argv = sample_utils.build_sample_segment_args(
        "src.mp4", 1.0, 2.0, "seg.mp4", sample_utils.SampleOptions(stamp=False), has_audio=False
    )
    in_idx = argv.index("-i")
    assert argv[:in_idx][argv[:in_idx].index("-threads") + 1] == "1"
    assert argv[:in_idx][argv[:in_idx].index("-filter_threads") + 1] == "1"
    assert argv[argv.index("-rc-lookahead") + 1] == "10"
    assert argv[argv.index("-x264-params") + 1] == "threads=1:lookahead-threads=1:rc-lookahead=10"


@pytest.mark.asyncio
async def test_media_sampling_caps_x265_svtav1_x264(monkeypatch, tmp_path):
    from bot.utils import av1_probe_admission

    async def accept_mock_sample(_dest, _runner, **_kwargs):
        pass

    monkeypatch.setattr(av1_probe_admission, "validate_av1_probe_output", accept_mock_sample)
    captured = []

    async def fake_run(*args, **_kw):
        captured.append(list(args))
        dest = tmp_path / "out.mkv"
        dest.write_bytes(b"0" * 100)

    monkeypatch.setattr(media_sampling, "run", fake_run)
    for codec in ("libx265", "libsvtav1", "libx264"):
        cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", codec, "out.mkv"]
        await media_sampling.sample(cmd, "out.mkv", tmp_path / "out.mkv", 0.0, 5.0)
    assert "rc-lookahead=10" in captured[0][captured[0].index("-x265-params") + 1]
    assert "lookahead=8" in captured[1][captured[1].index("-svtav1-params") + 1]
    assert captured[2][captured[2].index("-rc-lookahead") + 1] == "8"


def test_screenshot_and_sheet_concurrency_on_low_ram(monkeypatch):
    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        lambda **_: {"effective_limit_bytes": 512 * MIB, "limit_bytes": 512 * MIB},
    )
    assert screenshot_utils._helper_screenshot_threads_and_conc() == (1, 1)
    assert sheet_utils._sheet_frame_concurrency() == 1


@pytest.mark.asyncio
async def test_stage3_ram_gate_defers_when_tight(monkeypatch):
    from bot.workers.encoders import encode

    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [object()])
    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        lambda **_: {"pressure_pct": 85.0, "available_bytes": 128 * MIB},
    )
    assert await telemetry.wait_for_stage3_ram_gate("sample", max_wait_s=0.0) is False


@pytest.mark.asyncio
async def test_stage3_ram_gate_uses_fresh_headroom_even_without_encoder(monkeypatch):
    from bot.workers.encoders import encode

    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [])
    readings = []

    def memory(**kwargs):
        readings.append(kwargs)
        return {"pressure_pct": 96.0, "available_bytes": 40 * MIB}

    monkeypatch.setattr(telemetry, "read_container_memory", memory)
    assert await telemetry.wait_for_stage3_ram_gate("sample", max_wait_s=0.0) is False
    assert readings == [{"require_explicit_limit": True}]


@pytest.mark.asyncio
async def test_nsfw_warmup_skips_when_encoder_active(monkeypatch):
    monkeypatch.setattr(nsfw_visual, "_has_active_encoders", lambda: True)
    prep = AsyncMock(return_value=True)
    monkeypatch.setattr(nsfw_visual, "_prepare_model_cache", prep)
    await nsfw_visual.warm_visual_model("balanced")
    prep.assert_not_awaited()


def test_autosub_low_ram_profile():
    cfg = {"model": "m", "backend": "faster-whisper", "model_profile": "low_ram", "memory_mib": 384, "max_duration": 600}
    argv = autosub_utils._build_transcribe_argv("v.mp4", "/tmp", cfg)
    assert argv[argv.index("--profile") + 1] == "accurate"
    for model_profile in ("standard", "low_ram", "ultra_low_ram"):
        selected = {**cfg, "model_profile": model_profile}
        assert autosub_utils._select_stt_profile(selected) == "accurate"
        assert autosub_utils._select_stt_profile({**selected, "profile": "low_ram"}) == "low_ram"
        assert autosub_utils._select_stt_profile({**selected, "profile": "balanced"}) == "balanced"

    import importlib.util

    spec = importlib.util.spec_from_file_location("transcribe_video", Path("scripts/transcribe_video.py"))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    assert mod.PROFILES["low_ram"] == (24, 1)


@pytest.mark.asyncio
async def test_prefetch_quality_and_ytdlp_gates(monkeypatch):
    from bot.config import _bot
    from bot.workers.encoders import encode

    monkeypatch.setattr(_bot, "prefetch_max_ram_pct", None, raising=False)
    monkeypatch.setattr(telemetry, "is_low_ram_container", lambda: True)
    assert dl_helpers._effective_prefetch_max_ram_pct() == 70.0

    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        lambda **_: {"pressure_pct": 50.0, "pct": 50.0, "available_bytes": 100 * MIB, "limit_bytes": 512 * MIB},
    )
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [object()])
    assert ytdlp_utils.effective_concurrent_fragments() <= 2

    src = Path(__file__)
    res = await quality_utils.min_ssim_guard(
        str(src),
        str(src),
        60.0,
        {"ssim": 0.90},
        {"quality_guard_enabled": True, "min_ssim_threshold": 0.95},
        ["ffmpeg", "-i", str(src), str(src)],
        AsyncMock(),
    )
    assert res["reason"] == "high_ram"


# ---------------------------------------------------------------------------
# Fix 4 — Streaming Backup, Restore Chunking, Cache Caps & SSE Churn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backup_streaming_and_decode_rejects_nan(monkeypatch):
    fake_payload = {"schema": "enc_v2_backup", "version": 1, "queue": [], "export_warnings": []}
    monkeypatch.setattr(ops.db_utils, "export_portable_backup", AsyncMock(return_value=fake_payload))
    monkeypatch.setattr(telemetry, "reclaim_memory", lambda *_a: {"collected": 0})
    compressed, filename, warnings = await ops.build_gzip_backup_with_warnings()
    assert filename.endswith(".json.gz")
    assert warnings == []
    decoded = json.loads(gzip.decompress(compressed).decode("utf-8"))
    assert decoded["schema"] == "enc_v2_backup"

    with pytest.raises(ops.APIError):
        ops._decode_backup(b'{"x": NaN}', "bad.json")


def test_backup_finite_float_validation_before_schema(monkeypatch):
    seen = []
    def validate(payload):
        seen.append(payload)
        return True, "", payload

    monkeypatch.setattr(ops.backup_utils, "validate_backup_payload", validate)
    assert ops._decode_backup(b'{"numeric": 1.25}', "valid.json") == {"numeric": 1.25}
    with pytest.raises(ops.APIError):
        ops._decode_backup(b'{"numeric": 1e999}', "invalid.json")
    assert seen == [{"numeric": 1.25}]


def test_media_and_storyboard_low_ram_caps_and_pruning(monkeypatch):
    monkeypatch.setattr(telemetry, "is_low_ram_container", lambda: True)
    assert media._thumb_cache_limits() == (2 * MIB, 32)
    assert storyboard._cache_limits() == (1 * MIB, 16)

    media.preview_cache = (("k", 1, 2.0, "fp"), 9999.0, 0.0, b"img")
    media.live_comparison = (("k",), {"before": "data:image/jpeg;base64,AA=="})
    media._live_comparison_at = 0.0
    res = media.prune_transient_caches(active_streams_count=0)
    assert res == {"preview_cleared": True, "live_comparison_cleared": True}
    assert media.preview_cache is None
    assert media.live_comparison is None


def test_live_logs_short_circuit_and_queue_preencoded():
    seq = log_utils.get_live_log_seq()
    assert log_utils.get_recent_live_logs(since_seq=max(1, seq)) == []

    encoded = api._queue_conditional_payload({"revision": 1, "items": []}, None)
    assert hasattr(encoded, "serialized_bytes")
    assert json.loads(encoded.serialized_bytes)["snapshot_token"] == encoded["snapshot_token"]
    unchanged = api._queue_conditional_payload({"revision": 1, "items": []}, encoded["snapshot_token"])
    assert unchanged["unchanged"] is True


# ---------------------------------------------------------------------------
# Fix 5 — cgroup v2 Telemetry, On-Demand Diagnostics, Tracemalloc, Blackbox & /health -mem
# ---------------------------------------------------------------------------


def test_cgroup_v2_extended_telemetry_and_strict_pct(monkeypatch, tmp_path):
    v2 = tmp_path / "cgroup"
    v2.mkdir()
    (v2 / "memory.current").write_text(str(600 * MIB), encoding="utf-8")
    (v2 / "memory.max").write_text(str(1000 * MIB), encoding="utf-8")
    (v2 / "memory.peak").write_text(str(800 * MIB), encoding="utf-8")
    (v2 / "memory.swap.current").write_text(str(16 * MIB), encoding="utf-8")
    (v2 / "memory.stat").write_text(
        f"anon {300 * MIB}\nfile {200 * MIB}\ninactive_file {100 * MIB}\n"
        f"active_file {100 * MIB}\nkernel_stack {8 * MIB}\n"
        f"slab_reclaimable {12 * MIB}\nslab_unreclaimable {4 * MIB}\nshmem {2 * MIB}\n",
        encoding="utf-8",
    )
    (v2 / "memory.events").write_text("high 3\nmax 1\noom 2\noom_kill 1\n", encoding="utf-8")
    (v2 / "memory.pressure").write_text(
        "some avg10=1.25 avg60=0.50 avg300=0.10 total=100\n"
        "full avg10=0.75 avg60=0.20 avg300=0.05 total=50\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        telemetry.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=4096 * MIB, used=1000 * MIB, available=3096 * MIB, percent=25.0),
    )

    strict = telemetry.read_container_memory(
        cgroup_v2_dir=str(v2), cgroup_v1_dir=str(tmp_path / "none"), require_explicit_limit=True
    )
    assert strict["used_bytes"] == 600 * MIB
    assert strict["available_bytes"] == 400 * MIB
    assert strict["pct"] == 60.0
    assert strict["peak_bytes"] == 800 * MIB
    assert strict["swap_bytes"] == 16 * MIB
    assert strict["stat"]["anon"] == 300 * MIB
    assert strict["events"]["oom_kill"] == 1
    assert strict["psi"]["full"]["avg10"] == 0.75

    tree = telemetry.read_process_tree_memory(os.getpid())
    assert tree["main"]["pid"] == os.getpid()
    assert tree["main"]["Rss"] > 0


def test_tracemalloc_on_demand_lifecycle():
    assert not tracemalloc.is_tracing()
    started = memory_forensics.start_tracemalloc(nframe=5, ttl_s=60.0)
    assert started["ok"] is True and started["tracing"] is True
    try:
        snap = memory_forensics.snapshot_tracemalloc(top=5)
        assert snap["ok"] is True and isinstance(snap["diffs"], list)
    finally:
        stopped = memory_forensics.stop_tracemalloc()
    assert stopped["ok"] is True and stopped["tracing"] is False
    assert not tracemalloc.is_tracing()


def test_blackbox_persistence_on_danger_and_cooldown(monkeypatch, tmp_path):
    from bot.utils import local_db_utils
    from bot.utils.sqlite_state import State

    state = State(tmp_path / "bb.sqlite3", {})
    monkeypatch.setattr(local_db_utils, "_state", state)
    monkeypatch.setattr(local_db_utils, "_sqlite_closed", False)
    monkeypatch.setattr(memory_forensics, "_last_sample_mono", 0.0)
    monkeypatch.setattr(memory_forensics, "_last_persist_mono", 0.0)
    monkeypatch.setattr(memory_forensics, "_last_oom_kill", 0)
    monkeypatch.setattr(memory_forensics, "_persisted_snapshot", None)
    memory_forensics._blackbox.clear()
    try:
        hot_mem = {
            "used_bytes": 900 * MIB,
            "available_bytes": 100 * MIB,
            "pressure_pct": 90.0,
            "stat": {"anon": 500 * MIB},
            "events": {"oom_kill": 1},
            "psi": {"full": {"avg10": 6.0}},
        }
        r1 = memory_forensics.record_blackbox_sample(hot_mem, now_mono=100.0)
        assert r1["persisted"] is True
        persisted = state.read(memory_forensics.STORE_KEY)
        assert persisted and len(persisted["samples"]) == 1
        # Cooldown suppresses second write within 60s
        r2 = memory_forensics.record_blackbox_sample(hot_mem, now_mono=110.0)
        assert r2["persisted"] is False
    finally:
        state.close()


def test_rbac_marks_memory_routes_admin_only():
    for method, path in (
        ("GET", "/api/ops/memory"),
        ("POST", "/api/ops/memory/reclaim"),
        ("POST", "/api/ops/tracemalloc"),
    ):
        perm = rbac.required_permission(method, path)
        assert perm == "admin"
        assert rbac.role_allows("admin", perm) is True
        assert rbac.role_allows("owner", perm) is True
        assert rbac.role_allows("operator", perm) is False
        assert rbac.role_allows("viewer", perm) is False


@pytest.mark.asyncio
async def test_memory_endpoints_and_health_mem_flag(monkeypatch):
    app = server.create_app("secret-token")
    headers = {"Authorization": "Bearer secret-token", "X-Enc-Dashboard": "1"}
    async with TestClient(TestServer(app)) as client:
        r_mem = await client.get("/api/ops/memory", headers=headers)
        assert r_mem.status == 200
        body = await r_mem.json()
        assert "cgroup" in body and "processes" in body and "containers" in body

        r_rec = await dashboard_post(client, "/api/ops/memory/reclaim", json={}, headers=headers)
        assert r_rec.status == 200
        assert (await r_rec.json())["ok"] is True

        r_start = await dashboard_post(client, "/api/ops/tracemalloc", json={"action": "start"}, headers=headers)
        assert r_start.status == 200
        r_snap = await dashboard_post(client, "/api/ops/tracemalloc", json={"action": "snapshot"}, headers=headers)
        assert r_snap.status == 200
        r_stop = await dashboard_post(client, "/api/ops/tracemalloc", json={"action": "stop"}, headers=headers)
        assert r_stop.status == 200
        assert not tracemalloc.is_tracing()

    sent = []

    async def fake_reply(ev, text, **_kw):
        sent.append(text)

    monkeypatch.setattr(stuff, "user_is_allowed", lambda _uid: True)
    monkeypatch.setattr(stuff, "reply_message", fake_reply)
    await stuff.health_cmd(SimpleNamespace(sender_id=1), "-mem", None)
    assert sent and "Memory Forensics" in sent[0]


@pytest.mark.asyncio
async def test_restore_upload_chunked_and_overview_sampler_bundle(monkeypatch):
    import asyncio

    app = server.create_app("secret-token")
    headers = {"Authorization": "Bearer secret-token", "X-Enc-Dashboard": "1"}
    raw_backup = json.dumps({"schema": "enc_v2_backup", "version": 1, "queue": []}).encode("utf-8")
    monkeypatch.setattr(ops.backup_utils, "validate_backup_payload", lambda _raw: (True, "", {"queue": [], "quarantine": {}, "failed_jobs": []}))
    monkeypatch.setattr(ops.backup_utils, "preview_portable_backup", AsyncMock(return_value={"would_add": 0}))
    monkeypatch.setattr(telemetry, "reclaim_memory", lambda *_a: {"collected": 0})
    form = FormData()
    form.add_field("file", raw_backup, filename="backup.json", content_type="application/json")
    form.add_field("dry_run", "true")
    async with TestClient(TestServer(app)) as client:
        resp = await dashboard_post(client, "/api/backup/restore", data=form, headers=headers)
        assert resp.status == 200
        assert (await resp.json())["ok"] is True

    calls = 0

    def slow_overview():
        nonlocal calls
        calls += 1
        return {"uptime_seconds": 12.3, "paused": False}

    monkeypatch.setattr(api, "overview", slow_overview)
    sampler = server._OverviewSampler()
    b1, b2 = await asyncio.gather(sampler.read_bundle(), sampler.read_bundle())
    assert calls == 1
    assert b1[1] == b2[1]
    assert b1[2] == b2[2]
    assert b1[2].startswith(b"event: overview\ndata: ")



def test_blackbox_records_bounded_operational_fields(monkeypatch, tmp_path):
    from collections import deque

    from bot.utils import telemetry

    task = tmp_path / "task" / "42"
    task.mkdir(parents=True)
    (task / "children").write_text("1 2")
    (tmp_path / "fd").mkdir()
    (tmp_path / "fd" / "5").touch()
    monkeypatch.setattr(memory_forensics, "_blackbox", deque(maxlen=60))
    monkeypatch.setattr(memory_forensics, "_last_sample_mono", 0.0)
    monkeypatch.setattr(memory_forensics, "_last_oom_kill", None)
    original = telemetry.read_process_counts
    monkeypatch.setattr(telemetry, "read_process_counts", lambda: original(tmp_path))
    mem = {"source": "cgroup_v2", "explicit_limit": True, "available_bytes": 124 * MIB}
    for sample in range(65):
        memory_forensics.record_blackbox_sample(mem, force=True, active_stages=("encode", "upload"), loop_lag_ms=12.123)
    assert len(memory_forensics._blackbox) == 60
    row = memory_forensics._blackbox[-1]
    assert row["active_stages"] == ["encode", "upload"]
    assert row["event_loop_lag_ms"] == 12.1 and row["cgroup_headroom_mb"] == 124
    assert row["child_process_count"] == 2 and row["open_fd_count"] == 1
    assert original(tmp_path / "missing") == (None, None)
