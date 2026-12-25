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
                           _autosub_early_attempted=False, _autosub_srt_path=None, _autosub_tmp_dir=None,
                           _src_meta={'audio_streams':[{}]}, decisions={}, policies={}, smart_remuxed=False,
                           _qmeta_job={'auto_sub_mode':mode, 'auto_sub_profile':profile})


@pytest.mark.parametrize('stage,mode,profile,expected', [(None,'soft','low_ram',True),('ENCODED','soft','low_ram',False),(None,'hard','low_ram',False),(None,'off','low_ram',False),(None,'soft','standard',False)])
async def test_early_scope(tmp_path, stage, mode, profile, expected):
    ctx = context(tmp_path, stage, mode, profile)
    worker = AsyncMock(return_value=('/tmp/neutral.srt','/tmp/sidecars'))
    with patch.object(autosub_utils,'generate_auto_sub_srt',worker), patch.object(enc.tc._bot,'queue_meta',{ctx.queue_id:ctx._qmeta_job}):
        await enc._prepare_low_ram_autosub(ctx)
    assert ctx._autosub_early_attempted is expected
    assert worker.await_count == int(expected)
    if expected:
        assert ctx._autosub_srt_path == '/tmp/neutral.srt'
        assert ctx._autosub_tmp_dir == '/tmp/sidecars'


@pytest.mark.parametrize('srt',[None,'/tmp/neutral.srt'])
async def test_early_result_never_runs_model_twice(tmp_path,srt):
    ctx=context(tmp_path)
    ctx._autosub_early_attempted=True
    ctx._autosub_srt_path=srt
    cmd=['ffmpeg','-i',ctx.dl,'-c:v','libx265',ctx.out]
    worker=AsyncMock()
    with patch.object(adaptive_brain,'is_enabled',return_value=False), patch.object(job_timeline,'is_enabled',return_value=False), patch.object(preprocess_studio,'is_enabled',return_value=False), patch.object(autosub_utils,'generate_auto_sub_srt',worker):
        result=await enc._apply_media_os_encode_hooks(ctx,cmd,False,False)
    worker.assert_not_awaited()
    assert (srt in result) if srt else (result == cmd)
