"""Explicit Low RAM Soft transcription is staged before expensive media analysis."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.utils import adaptive_brain, autosub_utils, job_timeline, preprocess_studio
from bot.workers.auto import transcode_encode as enc


def context(tmp_path, stage=None, mode='soft', profile='low_ram'):
    src = tmp_path / 'neutral.mp4'
    src.touch()
    return SimpleNamespace(dl=str(src), out=str(tmp_path / 'out.mkv'), queue_id=(1, 1),
                           resume=SimpleNamespace(stage=stage), post_encode_stages=('ENCODED', 'MUXED'),
                           _autosub_early_attempted=False, _autosub_early_profile=None, _autosub_srt_path=None, _autosub_tmp_dir=None,
                           _src_meta={'audio_streams':[{}]}, decisions={}, policies={}, smart_remuxed=False,
                           _qmeta_job={'auto_sub_mode':mode, 'auto_sub_profile':profile})


@pytest.mark.parametrize('stage,mode,profile,expected', [(None,'soft','low_ram',True),(None,'soft','ultra_low_ram',True),('ENCODED','soft','low_ram',False),('ENCODED','soft','ultra_low_ram',False),(None,'hard','low_ram',False),(None,'off','low_ram',False),(None,'soft','standard',False)])
async def test_early_scope(tmp_path, stage, mode, profile, expected):
    ctx = context(tmp_path, stage, mode, profile)
    worker = AsyncMock(return_value=('/tmp/neutral.srt','/tmp/sidecars'))
    with patch.object(autosub_utils,'generate_auto_sub_srt',worker), patch.object(enc.tc._bot,'queue_meta',{ctx.queue_id:ctx._qmeta_job}):
        await enc._prepare_low_ram_autosub(ctx)
    assert ctx._autosub_early_attempted is expected
    assert worker.await_count == int(expected)
    if expected:
        assert ctx._autosub_early_profile == profile
        worker.assert_awaited_once_with(ctx.dl, model_profile=profile)
        assert ctx._autosub_srt_path == '/tmp/neutral.srt'
        assert ctx._autosub_tmp_dir == '/tmp/sidecars'


@pytest.mark.parametrize('srt',[None,'/tmp/neutral.srt'])
@pytest.mark.parametrize('profile',['low_ram','ultra_low_ram'])
async def test_early_result_never_runs_model_twice(tmp_path,srt,profile):
    ctx=context(tmp_path, profile=profile)
    ctx._autosub_early_attempted=True
    ctx._autosub_early_profile=profile
    ctx._autosub_srt_path=srt
    cmd=['ffmpeg','-i',ctx.dl,'-c:v','libx265',ctx.out]
    worker=AsyncMock()
    with patch.object(adaptive_brain,'is_enabled',return_value=False), patch.object(job_timeline,'is_enabled',return_value=False), patch.object(preprocess_studio,'is_enabled',return_value=False), patch.object(autosub_utils,'generate_auto_sub_srt',worker):
        result=await enc._apply_media_os_encode_hooks(ctx,cmd,False,False)
    worker.assert_not_awaited()
    assert (srt in result) if srt else (result == cmd)

async def test_changed_profile_does_not_reuse_other_model(tmp_path):
    ctx = context(tmp_path, profile='ultra_low_ram')
    ctx._autosub_early_attempted = True
    ctx._autosub_early_profile = 'low_ram'
    old_dir = tmp_path / 'old'
    old_dir.mkdir()
    ctx._autosub_tmp_dir = str(old_dir)
    ctx._autosub_srt_path = '/tmp/old.srt'
    cmd = ['ffmpeg', '-i', ctx.dl, '-c:v', 'libx265', ctx.out]
    worker = AsyncMock(return_value=('/tmp/native.srt', None))
    with patch.object(adaptive_brain, 'is_enabled', return_value=False), patch.object(
        job_timeline, 'is_enabled', return_value=False
    ), patch.object(preprocess_studio, 'is_enabled', return_value=False), patch.object(
        autosub_utils, 'generate_auto_sub_srt', worker
    ):
        result = await enc._apply_media_os_encode_hooks(ctx, cmd, False, False)
    worker.assert_awaited_once_with(ctx.dl, profile=ctx._src_meta, model_profile='ultra_low_ram')
    assert not old_dir.exists()
    assert '/tmp/native.srt' in result and '/tmp/old.srt' not in result


async def test_low_ram_stage_drains_only_background_prefetch(tmp_path, monkeypatch):
    import asyncio
    from bot.workers.downloaders import dl_helpers

    ctx = context(tmp_path, profile='ultra_low_ram')
    ready_qid = (1, 3)
    background_qid = (1, 2)
    real_ready = dl_helpers.prefetch_manager.ready
    monkeypatch.setattr(dl_helpers.prefetch_manager, 'ready', {ready_qid: {'ready_path': str(tmp_path / 'ready.mkv')}})
    began, stopped = asyncio.Event(), asyncio.Event()

    async def disposable():
        began.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(disposable())
    await began.wait()
    monkeypatch.setattr(dl_helpers, '_cache_task', task)
    monkeypatch.setattr(dl_helpers, '_cache_target_qid', background_qid)
    monkeypatch.setattr(dl_helpers, '_cache_stage_path', None)
    monkeypatch.setattr(dl_helpers, '_cache_dl_path', None)
    monkeypatch.setattr(dl_helpers, '_cache_run_token', None)
    monkeypatch.setattr(dl_helpers, '_cache_progress_slot', None)
    monkeypatch.setattr(dl_helpers, '_cache_dashboard_binding', None)
    monkeypatch.setattr(enc.tc._bot, 'queue_meta', {ctx.queue_id: ctx._qmeta_job})

    async def worker(*_args, **_kwargs):
        assert stopped.is_set() and task.done()
        assert dl_helpers.prefetch_manager._suppress_prefetch_reason() == 'foreground_memory_reservation'
        # Ready cache is not evicted. The foreground is not cancelled.
        assert ready_qid in dl_helpers.prefetch_manager.ready
        assert await dl_helpers.download2('neutral.mkv', 'fixture', target_qid=(1, 4)) is None
        return '/tmp/neutral.srt', None

    monkeypatch.setattr(autosub_utils, 'generate_auto_sub_srt', worker)
    await enc._prepare_low_ram_autosub(ctx)
    assert ctx._autosub_srt_path == '/tmp/neutral.srt'
    assert dl_helpers._prefetch_memory_holds == 0
    assert ready_qid in dl_helpers.prefetch_manager.ready
    assert real_ready is not dl_helpers.prefetch_manager.ready


async def test_low_ram_hold_never_cancels_foreground_ownership(tmp_path, monkeypatch):
    import asyncio
    from bot.workers.downloaders import dl_helpers

    ctx = context(tmp_path, profile='ultra_low_ram')
    task = asyncio.create_task(asyncio.Event().wait())
    monkeypatch.setattr(dl_helpers, '_cache_task', task)
    monkeypatch.setattr(dl_helpers, '_cache_target_qid', ctx.queue_id)
    monkeypatch.setattr(enc.tc._bot, 'queue_meta', {ctx.queue_id: ctx._qmeta_job})
    runner = AsyncMock()
    monkeypatch.setattr(autosub_utils, 'generate_auto_sub_srt', runner)
    try:
        await enc._prepare_low_ram_autosub(ctx)
        runner.assert_not_awaited()
        assert not task.cancelling()
        assert dl_helpers._prefetch_memory_holds == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_low_ram_stage_waits_for_previous_delivery_without_cancelling(tmp_path, monkeypatch):
    import asyncio
    from bot.workers.auto import pipeline
    from bot.workers.downloaders import dl_helpers

    ctx = context(tmp_path)
    monkeypatch.setattr(enc.tc._bot, 'queue_meta', {ctx.queue_id: ctx._qmeta_job})
    waiting, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def wait_idle():
        calls.append('wait')
        assert dl_helpers._prefetch_memory_holds == 1
        waiting.set()
        await finish.wait()
        calls.append('delivery-finished')
        return True

    async def worker(*args, **kwargs):
        assert calls == ['wait', 'delivery-finished']
        calls.append('stt')
        return '/tmp/neutral.srt', None

    fake_pipeline = SimpleNamespace(is_active=True, wait_until_idle=wait_idle)
    monkeypatch.setattr(autosub_utils, 'generate_auto_sub_srt', worker)
    with patch.object(pipeline, 'upload_pipeline', fake_pipeline):
        task = asyncio.create_task(enc._prepare_low_ram_autosub(ctx))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            assert calls == ['wait'] and not task.done()
            finish.set()
            await asyncio.wait_for(task, timeout=1)
            assert calls == ['wait', 'delivery-finished', 'stt']
            assert ctx._autosub_srt_path == '/tmp/neutral.srt'
            assert dl_helpers._prefetch_memory_holds == 0
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_low_ram_wait_cancellation_releases_prefetch_hold(tmp_path, monkeypatch):
    import asyncio
    from bot.workers.auto import pipeline
    from bot.workers.downloaders import dl_helpers

    ctx = context(tmp_path)
    monkeypatch.setattr(enc.tc._bot, 'queue_meta', {ctx.queue_id: ctx._qmeta_job})
    waiting = asyncio.Event()

    async def wait_idle():
        waiting.set()
        await asyncio.Event().wait()

    worker = AsyncMock()
    monkeypatch.setattr(autosub_utils, 'generate_auto_sub_srt', worker)
    with patch.object(pipeline, 'upload_pipeline', SimpleNamespace(is_active=True, wait_until_idle=wait_idle)):
        task = asyncio.create_task(enc._prepare_low_ram_autosub(ctx))
        await asyncio.wait_for(waiting.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        worker.assert_not_awaited()
        assert dl_helpers._prefetch_memory_holds == 0


@pytest.mark.parametrize(
    "mode,source_profile,cmd_opts,worker_out,expected,worker_calls",
    [
        ("off", {"audio_streams": [{}]}, [], (None, None), None, 0),
        ("soft", {"audio_streams": []}, [], (None, None), "no_audio", 0),
        ("soft", {}, [], (None, None), "audio_unverified", 0),
        ("soft", {"audio_streams": [{}]}, [], (None, None), "not_generated", 1),
        ("soft", {"audio_streams": [{}]}, ["-sn"], ("/tmp/neutral.srt", None), "command_unchanged", 1),
        ("soft", {"audio_streams": [{}]}, [], ("/tmp/neutral.srt", None), "planned", 1),
        ("hard", {"audio_streams": [{}]}, ["-c:v", "copy"], (None, None), "skipped_stream_copy", 0),
    ],
)
async def test_autosub_plan_status_does_not_claim_success_for_unchanged_command(
    tmp_path, mode, source_profile, cmd_opts, worker_out, expected, worker_calls,
):
    ctx = context(tmp_path, mode=mode)
    ctx._src_meta = source_profile
    cmd = ["ffmpeg", "-i", ctx.dl, "-c:v", "libx265", *cmd_opts, ctx.out]
    worker = AsyncMock(return_value=worker_out)
    with patch.object(adaptive_brain, "is_enabled", return_value=False), patch.object(
        job_timeline, "is_enabled", return_value=False
    ), patch.object(preprocess_studio, "is_enabled", return_value=False), patch.object(
        autosub_utils, "generate_auto_sub_srt", worker
    ), patch.object(enc.tc, "_stream_copy", return_value="-c:v" in cmd_opts):
        result = await enc._apply_media_os_encode_hooks(ctx, cmd, False, False)
    assert worker.await_count == worker_calls
    effective = {"mode": mode, "origin": "job"}
    if mode != "off":
        effective["profile"] = "low_ram"
    assert ctx.decisions["auto_sub_effective"] == effective
    if expected is None:
        assert "auto_sub_attempt" not in ctx.decisions
    else:
        assert ctx.decisions["auto_sub_attempt"] == {
            "mode": mode, "profile": "low_ram", "status": expected,
        }
    if expected == "planned":
        assert result != cmd
        assert "/tmp/neutral.srt" in result
        assert ctx.decisions["auto_sub_mode"] == "soft"
    else:
        assert result == cmd
        assert "auto_sub_mode" not in ctx.decisions
        assert not getattr(ctx, "autosub_note", None)


async def test_autosub_plan_status_records_worker_exception_without_changing_encode(tmp_path):
    ctx = context(tmp_path)
    cmd = ["ffmpeg", "-i", ctx.dl, "-c:v", "libx265", ctx.out]
    worker = AsyncMock(side_effect=RuntimeError("neutral test failure"))
    with patch.object(adaptive_brain, "is_enabled", return_value=False), patch.object(
        job_timeline, "is_enabled", return_value=False
    ), patch.object(preprocess_studio, "is_enabled", return_value=False), patch.object(
        autosub_utils, "generate_auto_sub_srt", worker
    ):
        result = await enc._apply_media_os_encode_hooks(ctx, cmd, False, False)
    assert result == cmd
    assert ctx.decisions["auto_sub_attempt"]["status"] == "error"
    assert "auto_sub_mode" not in ctx.decisions

@pytest.mark.parametrize("policies,meta,expected", [
    ({"studio_auto_sub_mode": "off"}, {}, {"mode": "off", "origin": "global"}),
    ({}, None, {"mode": "off", "origin": "default"}),
    ({"studio_auto_sub_mode": "soft"}, {}, {"mode": "soft", "origin": "global", "profile": "standard"}),
    ({"studio_auto_sub_mode": "soft"}, {"auto_sub_mode": "off"}, {"mode": "off", "origin": "job"}),
    ({"studio_auto_sub_mode": "off"}, {"auto_sub_mode": "soft", "auto_sub_profile": "ultra_low_ram"},
     {"mode": "soft", "origin": "job", "profile": "ultra_low_ram"}),
    ({"studio_auto_sub_mode": "/private/error"}, {}, {"mode": "off", "origin": "global"}),
])
def test_effective_auto_sub_policy_has_normalized_origin_and_never_leaks_values(policies, meta, expected):
    assert autosub_utils.describe_auto_sub_effective(policies, meta) == expected


async def test_global_disabled_mode_records_evidence_without_loading_model(tmp_path):
    ctx = context(tmp_path)
    ctx.policies = {"studio_auto_sub_mode": "off"}
    ctx._qmeta_job = {}
    cmd = ["ffmpeg", "-i", ctx.dl, "-c:v", "libx265", ctx.out]
    worker = AsyncMock()
    with patch.object(adaptive_brain, "is_enabled", return_value=False), patch.object(
        job_timeline, "is_enabled", return_value=False
    ), patch.object(preprocess_studio, "is_enabled", return_value=False), patch.object(
        autosub_utils, "generate_auto_sub_srt", worker
    ):
        result = await enc._apply_media_os_encode_hooks(ctx, cmd, False, False)
    assert result == cmd
    worker.assert_not_awaited()
    assert ctx.decisions["auto_sub_effective"] == {"mode": "off", "origin": "global"}
    assert "auto_sub_attempt" not in ctx.decisions
