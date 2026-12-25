"""Private phase labels and sampled-memory reporting, no model downloads."""
from types import SimpleNamespace
from unittest.mock import patch
import sys

from scripts import transcribe_video as stt

MIB=1024**2


def test_private_phase_markers_are_fixed_and_fail_closed(tmp_path):
    assert stt.read_worker_phase(tmp_path) is None
    stt.local_worker_phase(tmp_path,'audio_preparation')
    assert stt.read_worker_phase(tmp_path)=='audio_preparation'
    stt.local_worker_phase(tmp_path,'model_load')
    assert stt.read_worker_phase(tmp_path)=='model_load'
    assert not list(tmp_path.glob('*.tmp'))
    (tmp_path/'worker-phase').write_text('invalid')
    assert stt.read_worker_phase(tmp_path) is None


def test_stage_memory_uses_stable_labels_and_never_fabricates_headroom():
    rows={}
    stt.record_phase_memory(rows,None,None,15*MIB,None)
    stt.record_phase_memory(rows,'audio_preparation','audio_preparation',40*MIB,620)
    stt.record_phase_memory(rows,'audio_preparation','audio_preparation',55*MIB,600)
    stt.record_phase_memory(rows,'audio_preparation','model_load',88*MIB,570)
    stt.record_phase_memory(rows,'model_load','model_load',120*MIB,None)
    stt.record_phase_memory(rows,'recognition','recognition',230*MIB,180)
    data=stt.phase_memory_report(rows)
    assert data['audio_preparation']=={'sampled_tree_peak_mib':55,'minimum_raw_headroom_mib':600,'samples':2}
    assert data['transition']['sampled_tree_peak_mib']==88
    assert data['model_load']['minimum_raw_headroom_mib'] is None
    assert data['recognition']['sampled_tree_peak_mib']==230
    assert data['startup_or_unknown']['sampled_tree_peak_mib']==15


def test_vosk_marks_model_load_after_staged_audio_and_before_recognition(tmp_path):
    model=tmp_path/'model'
    for name in stt.VOSK_MODEL_FILES:
        path=model/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'model')
    args=SimpleNamespace(model=str(model),profile='accurate',staged_pcm=True,
                         audio_track=0,audio_channel='mix',quiet_boost=False,staging_reserve_mib=256)
    events=[]
    def stage(_args,_source,_duration,_core,directory,stats=None):
        events.append('decode_complete');p=directory/'0.pcm';p.write_bytes(b'\x01\0');return [(p,2,False)]
    def load(_path):
        events.append('actual_model_load');return object()
    class R:
        def __init__(self,*_): events.append('actual_recognition')
        def SetWords(self,_):pass
        def AcceptWaveform(self,_):return False
        def FinalResult(self):return '{"result":[]}'
    fake=SimpleNamespace(Model=load,KaldiRecognizer=R,SetLogLevel=lambda _:None)
    with patch.dict(sys.modules,{'vosk':fake}),patch.object(stt,'stage_pcm_windows',side_effect=stage):
        assert list(stt.vosk_segments(args,'neutral.wav',1,output=tmp_path,phase_changed=events.append))==[]
    assert events==['decode_complete','model_load','actual_model_load','recognition','actual_recognition']
