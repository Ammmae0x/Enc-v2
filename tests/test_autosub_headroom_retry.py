"""Transient memory pressure can retry preflight without weakening the guard."""
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from bot.utils import autosub_utils
from scripts.transcribe_video import check_headroom

LOW = (1, '', 'Transcription failed: Insufficient container memory headroom (available 500.0 MiB; required 640.0 MiB)')
PASS = (0, json.dumps({'status': 'preflight_passed', 'wall_timeout_seconds': 90}), '')


@pytest.mark.parametrize('results,expected_calls,expect_srt', [
    ([LOW, PASS, (0, '', '')], 3, True),
    ([LOW, LOW], 2, False),
    ([(1, '', 'Required local model files are missing')], 1, False),
])
async def test_preflight_retry_only_for_known_low_memory(tmp_path, monkeypatch, results, expected_calls, expect_srt):
    source = tmp_path / 'fixture.mp4'
    source.touch()
    dest = tmp_path / 'sidecars'
    dest.mkdir()
    monkeypatch.setenv('AUTOSUB_MODEL', str(tmp_path / 'model'))
    monkeypatch.setenv('AUTOSUB_MEMORY_MIB', '512')
    async def run(argv, **kwargs):
        if '--preflight' not in argv:
            (dest / 'fixture.srt').write_text('1\n00:00:00,000 --> 00:00:01,000\nHello\n')
        return results.pop(0)
    runner = AsyncMock(side_effect=run)
    with patch.object(autosub_utils, 'run_subprocess_exec', runner):
        srt, cleanup = await autosub_utils.generate_auto_sub_srt(str(source), out_dir=str(dest), profile={'audio_streams':[{}]})
    assert runner.await_count == expected_calls
    assert bool(srt) is expect_srt
    assert cleanup is None
    assert all(call.args[0][call.args[0].index('--memory-mib') + 1] == '512' for call in runner.await_args_list)
    if expect_srt:
        assert Path(srt).is_file()
    else:
        assert all('--preflight' in call.args[0] for call in runner.await_args_list)


def test_headroom_error_reports_same_required_reserve():
    with patch('scripts.transcribe_video.cgroup_available_mib', return_value=500.0), pytest.raises(RuntimeError, match=r'available 500\.0 MiB; required 640\.0 MiB'):
        check_headroom(512)
    with patch('scripts.transcribe_video.cgroup_available_mib', return_value=640.0):
        assert check_headroom(512) == 640.0


@pytest.mark.parametrize('model_profile,cap,results,expected_caps,expect_srt', [
    ('low_ram', '416', [LOW, LOW, PASS, (0, '', '')], ['416', '416', '384', '384'], True),
    ('low_ram', '416', [LOW, LOW, LOW], ['416', '416', '384'], False),
    ('low_ram', '352', [LOW, LOW], ['352', '352'], False),
    ('low_ram', '416', [LOW, (1, '', 'model missing')], ['416', '416'], False),
])
async def test_tighter_low_ram_admission_preserves_reserve_and_exact_cap(tmp_path, monkeypatch, model_profile, cap, results, expected_caps, expect_srt):
    source = tmp_path / 'fixture.mp4'
    source.touch()
    dest = tmp_path / 'sidecars'
    dest.mkdir()
    monkeypatch.setenv('AUTOSUB_LOW_RAM_MODEL', str(tmp_path / 'tiny'))
    monkeypatch.setenv('AUTOSUB_MEMORY_MIB', cap)

    async def run(argv, **kwargs):
        if '--preflight' not in argv:
            (dest / 'fixture.srt').write_text('1\n00:00:00,000 --> 00:00:01,000\nHello\n')
        return results.pop(0)

    runner = AsyncMock(side_effect=run)
    with patch.object(autosub_utils, 'run_subprocess_exec', runner):
        srt, _ = await autosub_utils.generate_auto_sub_srt(str(source), model_profile=model_profile, out_dir=str(dest))
    assert bool(srt) == expect_srt
    assert [call.args[0][call.args[0].index('--memory-mib') + 1] for call in runner.await_args_list] == expected_caps
    assert all('--preflight' in call.args[0] for call in runner.await_args_list[:-1])
    if not expect_srt:
        assert all('--preflight' in call.args[0] for call in runner.await_args_list)


def test_tighter_worker_cap_still_requires_full_reserve():
    with patch('scripts.transcribe_video.cgroup_available_mib', return_value=511.9), pytest.raises(RuntimeError, match=r'required 512.0 MiB'):
        check_headroom(384)
    with patch('scripts.transcribe_video.cgroup_available_mib', return_value=512.0):
        assert check_headroom(384) == 512.0
