"""Separate staged-decode telemetry from committed recognition progress."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from scripts import transcribe_video as stt


def test_staging_progress_does_not_advance_recognition(tmp_path):
    stt.local_progress(tmp_path,24,phase='staging')
    assert stt.read_local_progress(tmp_path,60,0,phase='staging') == 24
    assert stt.read_local_progress(tmp_path,60,0) == 0
    stt.local_progress(tmp_path,60,phase='staging')
    assert stt.read_local_progress(tmp_path,60,24,phase='staging') == 60
    stt.local_progress(tmp_path,24)
    assert stt.read_local_progress(tmp_path,60,0) == 24
    assert stt.read_local_progress(tmp_path,60,24,phase='staging') == 60


def test_preparation_updates_after_all_windows_including_silence(tmp_path):
    args=SimpleNamespace(audio_track=0,audio_channel='mix',quiet_boost=False,staging_reserve_mib=256)
    prepared=[];durable=[]
    def fsync(_):durable.append(True)
    def progress(seconds):
        if seconds == 48:
            assert durable == [True]
            assert (tmp_path/'1.pcm').read_bytes() == b'\x01\0'
        prepared.append(seconds)
    with patch.object(stt,'staging_filesystem_type',return_value='ext2/ext3'), patch.object(stt,'staging_disk_free',return_value=1024**3), patch.object(stt,'decode_pcm_bytes',side_effect=[b'\0\0',b'\x01\0',b'']), patch.object(stt.os,'fsync',side_effect=fsync):
        result=stt.stage_pcm_windows(args,'neutral.wav',60,24,tmp_path,prepared=progress)
    assert prepared == [24,48,60]
    assert [x[2] for x in result] == [True,False,False]


def test_failed_durable_write_does_not_report_staged_window(tmp_path):
    args=SimpleNamespace(audio_track=0,audio_channel='mix',quiet_boost=False,staging_reserve_mib=256)
    progress=Mock()
    with patch.object(stt,'staging_filesystem_type',return_value='ext2/ext3'),patch.object(stt,'staging_disk_free',return_value=1024**3),patch.object(stt,'decode_pcm_bytes',return_value=b'\x01\0'),patch.object(stt.os,'fsync',side_effect=OSError('write failed')):
        with pytest.raises(stt.TranscriptionStageError,match='disk I/O failure'):
            stt.stage_pcm_windows(args,'neutral.wav',1,24,tmp_path,prepared=progress)
    progress.assert_not_called()


def test_staging_marker_rejects_nonfinite_and_decreasing_readings(tmp_path):
    for value in ('nan','inf','-5','1000','10'):
        (tmp_path/'staging-progress').write_text(value)
        assert stt.read_local_progress(tmp_path,60,24,phase='staging') == 24
