"""Regression tests for P0/P1 resource governor & subprocess safety fixes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import memory_forensics, os_utils, storyboard
from bot.web import media as web_media
from bot.workers.auto import transcode as tc_mod
from bot.workers.auto import transcode_encode_policy
from bot.workers.downloaders import dl_cache, dl_prefetch


def test_prefetch_discard_force_clears_progress_by_qid():
    """discard(force=True) must clear progress_by_qid to avoid unbounded dict growth."""
    mgr = dl_prefetch.PrefetchManager()
    mgr.progress_by_qid[(1, 1)] = {"current": 100, "total": 200}
    mgr.progress_by_qid[(1, 2)] = {"current": 50, "total": 100}
    mgr.discard(force=True)
    assert mgr.progress_by_qid == {}


@pytest.mark.asyncio
async def test_hold_background_prefetch_waits_for_in_flight_manager_task(monkeypatch):
    """hold_background_prefetch must wait for prefetch_manager.in_flight even if _cache_task is None."""
    from bot.workers.downloaders import dl_helpers as dl_facade

    done_flag = asyncio.Event()
    cancelled = []

    async def in_flight_coro():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            await asyncio.sleep(0.01)
            done_flag.set()
            raise

    task = asyncio.create_task(in_flight_coro())
    await asyncio.sleep(0)
    monkeypatch.setattr(dl_facade, "_cache_task", None)
    monkeypatch.setattr(dl_facade, "_cache_target_qid", None)
    monkeypatch.setitem(dl_facade.prefetch_manager.in_flight, (2, 2), task)
    try:
        async with dl_cache.hold_background_prefetch((1, 1)):
            assert task.done()
            assert done_flag.is_set()
            assert cancelled == [True]
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        dl_facade.prefetch_manager.in_flight.pop((2, 2), None)


@pytest.mark.asyncio
async def test_autosub_direct_path_holds_prefetch_and_drains_stage3(monkeypatch, tmp_path):
    """Non-early Auto-Sub modes (e.g. standard/hard) must hold background prefetch and drain Stage 3."""
    from bot.utils import autosub_utils
    from bot.workers.auto.pipeline import upload_pipeline

    events = []

    class FakeHold:
        def __init__(self, qid):
            self.qid = qid

        async def __aenter__(self):
            events.append(("hold_enter", self.qid))
            return self

        async def __aexit__(self, *_a):
            events.append(("hold_exit", self.qid))

    async def fake_wait_idle():
        events.append(("stage3_drain",))

    async def fake_gen(*_a, **_kw):
        events.append(("generate_srt",))
        return None, None

    dl = tmp_path / "src.mkv"
    dl.write_bytes(b"v" * 64)
    ctx = tc_mod.TranscodeJob()
    ctx.queue_id = (9, 9)
    ctx.dl = str(dl)
    ctx.out = str(tmp_path / "out.mkv")
    ctx.decisions = {}
    ctx.policies = {"auto_sub_mode": "soft", "auto_sub_profile": "standard"}
    ctx._qmeta_job = {}
    ctx._src_meta = {"audio_streams": [{"index": 1}]}
    ctx._autosub_early_attempted = False

    monkeypatch.setattr(autosub_utils, "generate_auto_sub_srt", fake_gen)
    monkeypatch.setattr(
        autosub_utils,
        "describe_auto_sub_effective",
        lambda *_a: {"mode": "soft", "profile": "standard", "origin": "global"},
    )
    monkeypatch.setattr(autosub_utils, "has_audio_stream", lambda _p: True)
    monkeypatch.setattr("bot.workers.downloaders.dl_helpers.hold_background_prefetch", FakeHold)
    monkeypatch.setattr(upload_pipeline, "wait_until_idle", fake_wait_idle)
    monkeypatch.setattr(type(upload_pipeline), "is_active", property(lambda _s: True))

    await transcode_encode_policy._apply_media_os_encode_hooks(
        ctx, ["ffmpeg", "-i", str(dl), ctx.out], uploaded=False, _is_ladder_job=False
    )
    assert events == [("hold_enter", (9, 9)), ("stage3_drain",), ("generate_srt",), ("hold_exit", (9, 9))]


def test_cleanup_does_not_sweep_unleased_long_running_scratch(monkeypatch, tmp_path):
    """These scratch owners do not all hold leases yet; age alone is unsafe for long jobs."""
    monkeypatch.chdir(tmp_path)
    tdir = tmp_path / "temp"
    tdir.mkdir()
    created = []
    for prefix in ("compare_", "hardsub_", "chapters_", "tsize_", "acrf_"):
        d = tdir / f"{prefix}abc"
        d.mkdir()
        (d / "artifact.tmp").write_bytes(b"x" * 10)
        created.append(d)
    os_utils.cleanup_safe_temp_files(max_age_s=0)
    for d in created:
        assert d.exists(), f"Potentially active scratch directory removed: {d.name}"


def test_memory_forensics_runtime_counts_handles_concurrent_dict_mutation(monkeypatch):
    """collect_python_container_counts must snapshot dicts without raising RuntimeError on concurrent churn."""
    class MutatingDict(dict):
        def values(self):
            class _Iter:
                def __iter__(_self):
                    yield ("k", b"1234")
                    raise RuntimeError("dictionary changed size during iteration")
            return _Iter()

    monkeypatch.setattr(web_media, "thumbs", MutatingDict())
    monkeypatch.setattr(storyboard, "_strips", MutatingDict())
    counts = memory_forensics.collect_python_container_counts()
    assert isinstance(counts, dict)


@pytest.mark.asyncio
async def test_mux_cancellation_calls_abort_unawaited():
    """Verify transcode_encode_exec wraps mux start/callback/await_completion with abort_unawaited."""
    from pathlib import Path

    src = Path("bot/workers/auto/transcode_encode_exec.py").read_text(encoding="utf-8")
    mux_idx = src.index('operation="Muxing"')
    segment = src[mux_idx:mux_idx + 900]
    assert "abort_unawaited" in segment, "Mux stage does not call abort_unawaited() on BaseException/CancelledError"
    assert "_bind_runtime_hooks(ctx, source_path=ctx.o_out, out_path=ctx._out)" in src[mux_idx - 500:mux_idx + 900]
    assert "with _bind_runtime_hooks(ctx, out_path=candidate):" in src
