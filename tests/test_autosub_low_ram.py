"""Explicit Low RAM Auto-Sub uses only its own pinned model and tighter cap."""
from pathlib import Path

import pytest

from bot.utils import autosub_utils


def test_model_selection_never_changes_standard_or_falls_back(monkeypatch):
    monkeypatch.setenv('AUTOSUB_MODEL', '/base')
    monkeypatch.setenv('AUTOSUB_BACKEND', 'faster-whisper')
    monkeypatch.setenv('AUTOSUB_MEMORY_MIB', '512')
    monkeypatch.setenv('AUTOSUB_LOW_RAM_MODEL', '/tiny')
    standard = autosub_utils.resolve_stt_config()
    assert standard['model'] == '/base' and standard['memory_mib'] == 512
    low = autosub_utils.resolve_stt_config('low_ram')
    assert low['model'] == '/tiny' and low['memory_mib'] == 416
    assert low['backend'] == 'faster-whisper'
    monkeypatch.setenv('AUTOSUB_MEMORY_MIB', '320')
    assert autosub_utils.resolve_stt_config('low_ram')['memory_mib'] == 320
    monkeypatch.delenv('AUTOSUB_LOW_RAM_MODEL')
    assert autosub_utils.resolve_stt_config('low_ram')['model'] == ''


@pytest.mark.parametrize('meta,expected', [({}, 'standard'), (None, 'standard'), ({'auto_sub_profile':'low_ram'}, 'low_ram'), ({'auto_sub_profile': True}, 'standard')])
def test_profile_is_explicit(meta, expected):
    assert autosub_utils.resolve_auto_sub_profile(meta) == expected


def test_low_ram_image_pins_alternate_model_and_keeps_default():
    root = Path(__file__).resolve().parents[1]
    docker = (root / 'Dockerfile').read_text()
    assert 'AUTOSUB_MODEL=/opt/enc-stt/base.en' in docker
    assert 'AUTOSUB_LOW_RAM_MODEL=/opt/enc-stt/tiny.en' in docker
    assert '0d3d19a32d3338f10357c0889762bd8d64bbdeba' in docker
    assert '1a5afae06a4db91c975c9a9d78be5cc110ee4ea022ad57d55492e4550e936b2a  model.bin' in docker


@pytest.mark.parametrize('mode,expected', [('soft', True), ('off', False)])
async def test_worker_passes_explicit_profile_only_if_enabled(tmp_path, mode, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from bot.utils import adaptive_brain, job_timeline, preprocess_studio
    from bot.workers.auto.transcode_encode import _apply_media_os_encode_hooks

    source = tmp_path / 'neutral.mp4'
    dest = tmp_path / 'out.mkv'
    ctx = SimpleNamespace(decisions={}, policies={'studio_auto_sub_mode': 'off'}, smart_remuxed=False,
                          _src_meta={'audio_streams': [{}]}, _qmeta_job={'auto_sub_mode': mode, 'auto_sub_profile': 'low_ram'},
                          dl=str(source), out=str(dest))
    cmd = ['ffmpeg', '-i', str(source), '-c:v', 'libx265', str(dest)]
    runner = AsyncMock(return_value=(None, None))
    with patch.object(adaptive_brain, 'is_enabled', return_value=False), \
         patch.object(job_timeline, 'is_enabled', return_value=False), \
         patch.object(preprocess_studio, 'is_enabled', return_value=False), \
         patch.object(autosub_utils, 'generate_auto_sub_srt', runner):
        assert await _apply_media_os_encode_hooks(ctx, cmd, False, False) == cmd
    if expected:
        runner.assert_awaited_once_with(str(source), profile=ctx._src_meta, model_profile='low_ram')
    else:
        runner.assert_not_awaited()
