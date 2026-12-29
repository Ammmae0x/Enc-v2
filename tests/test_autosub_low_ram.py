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


def test_ultra_low_ram_selects_only_local_native_model(monkeypatch):
    monkeypatch.setenv('AUTOSUB_MODEL', '/base')
    monkeypatch.setenv('AUTOSUB_LOW_RAM_MODEL', '/tiny')
    monkeypatch.setenv('AUTOSUB_ULTRA_MODEL', '/native-tiny')
    monkeypatch.setenv('AUTOSUB_ULTRA_WHISPER_CLI', '/native-cli')
    monkeypatch.setenv('AUTOSUB_ULTRA_VAD_MODEL', '/native-vad')
    monkeypatch.setenv('AUTOSUB_MEMORY_MIB', '512')
    cfg = autosub_utils.resolve_stt_config('ultra_low_ram')
    assert cfg['backend'] == 'whispercpp'
    assert cfg['model'] == '/native-tiny'
    assert cfg['memory_mib'] == 256
    assert cfg['whisper_cli'] == '/native-cli' and cfg['vad_model'] == '/native-vad'
    assert cfg['native_threads'] == 2
    for preflight in (True, False):
        argv = autosub_utils._build_transcribe_argv('neutral.wav', '/out', cfg, preflight=preflight)
        assert argv[argv.index('--native-threads') + 1] == '2'
        assert argv[argv.index('--memory-mib') + 1] == '256'
    assert autosub_utils.resolve_stt_config('low_ram')['model'] == '/tiny'
    assert autosub_utils.resolve_stt_config()['model'] == '/base'
    monkeypatch.setenv('AUTOSUB_MEMORY_MIB', '224')
    assert autosub_utils.resolve_stt_config('ultra_low_ram')['memory_mib'] == 224
    monkeypatch.delenv('AUTOSUB_ULTRA_MODEL')
    assert autosub_utils.resolve_stt_config('ultra_low_ram')['model'] == ''


@pytest.mark.parametrize('meta,expected', [({}, 'standard'), (None, 'standard'), ({'auto_sub_profile':'low_ram'}, 'low_ram'), ({'auto_sub_profile':'ultra_low_ram'}, 'ultra_low_ram'), ({'auto_sub_profile': True}, 'standard')])
def test_profile_is_explicit(meta, expected):
    assert autosub_utils.resolve_auto_sub_profile(meta) == expected


def test_low_ram_image_pins_alternate_model_and_keeps_default():
    root = Path(__file__).resolve().parents[1]
    docker = (root / 'Dockerfile.v2').read_text()
    assert 'AUTOSUB_MODEL=/opt/enc-stt/base.en' in docker
    assert 'AUTOSUB_LOW_RAM_MODEL=/opt/enc-stt/tiny.en' in docker
    assert '0d3d19a32d3338f10357c0889762bd8d64bbdeba' in docker
    assert '1a5afae06a4db91c975c9a9d78be5cc110ee4ea022ad57d55492e4550e936b2a  model.bin' in docker


def test_native_image_pins_only_runtime_artifacts_and_keeps_existing_models():
    docker = (Path(__file__).resolve().parents[1] / 'Dockerfile.v2').read_text()
    assert 'FROM fedora:42 AS stt-native-build' in docker
    assert 'COPY --from=stt-native-build /opt/enc-stt-native/ /opt/enc-stt-native/' in docker
    assert '96ec4d9823e9d0211944172da35f9f29134af990' in docker
    assert 'c77c5766f1cef09b6b7d47f21b546cbddd4157886b3b5d6d4f709e91e66c7c2b' in docker
    assert '2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987' in docker
    assert 'AUTOSUB_ULTRA_WHISPER_CLI=/opt/enc-stt-native/whisper-cli' in docker
    assert 'AUTOSUB_MODEL=/opt/enc-stt/base.en' in docker
    assert 'AUTOSUB_LOW_RAM_MODEL=/opt/enc-stt/tiny.en' in docker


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
