"""Optional local Vosk backend tests, using fake recognition only."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import sys

import pytest
from scripts import transcribe_video as stt


def test_vosk_words_validate_and_deduplicate_overlap():
    words = [dict(start=23, end=24, word='first'), dict(start=24, end=25, word='next'),
             dict(start=26, end=25, word='bad'), dict(start=float('nan'), end=2, word='bad')]
    first = list(stt.vosk_owned_cues(words, 0, 27, 0, 24))
    second = list(stt.vosk_owned_cues([dict(start=2, end=3, word='first'),
                                      dict(start=3, end=4, word='next')], 21, 30, 24, 30))
    assert first + second == [(23, 24, 'first'), (24, 25, 'next')]
    assert stt.vosk_result_words('{"text":""}') == []
    with pytest.raises(stt.TranscriptionStageError):
        stt.vosk_result_words('{"result":{}}')
    with pytest.raises(stt.TranscriptionStageError):
        stt.vosk_result_words('{"text":"missing word times"}')


def test_vosk_cues_split_on_timing_and_length():
    words = [dict(start=i*.5, end=i*.5+.4, word='one') for i in range(14)]
    cues = list(stt.vosk_owned_cues(words, 0, 10, 0, 10))
    assert len(cues) == 2
    assert all(b-a <= 5 and a < b for a,b,_ in cues)
    assert sum(len(text.split()) for _,_,text in cues) == 14


def _model(tmp_path):
    model = tmp_path / 'vosk-model-small-en-us-0.15'
    for name in stt.VOSK_MODEL_FILES:
        p = model / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'model')
    return model


def test_vosk_preflight_is_read_only(tmp_path):
    source = tmp_path/'neutral.wav'; source.touch()
    model = _model(tmp_path)
    args = SimpleNamespace(backend='vosk', model=str(model), audio_track=0, audio_channel='mix',
                           quiet_boost=False, max_duration=180, memory_mib=300, profile='accurate',
                           timeout=None, staged_pcm=False)
    with patch.object(stt.shutil,'which',return_value='/bin/true'), patch.object(stt.importlib.util,'find_spec',return_value=object()), patch.object(stt,'probe_audio',return_value=(30,1)), patch.object(stt,'check_headroom',return_value=600):
        result = stt.preflight(args, source, tmp_path)
    assert result['backend']=='vosk' and result['beam_size'] is None
    assert result['model_loaded'] is False and result['planned_windows']==2
    assert not list(tmp_path.glob('*.srt'))


def test_staged_vosk_decodes_before_loading_and_skips_silence(tmp_path):
    model = _model(tmp_path); source = tmp_path/'neutral.wav'; source.touch()
    args = SimpleNamespace(model=str(model), profile='accurate', staged_pcm=True,
                           audio_track=0, audio_channel='mix', quiet_boost=False, staging_reserve_mib=256)
    calls=[]; finished=[]
    def stage(_args, _source, _duration, _core, directory, stats=None):
        calls.append('stage'); path=directory/'0.pcm';path.write_bytes(b'\x01\0'*100)
        return [(path, 200, False), (None,0,True)]
    def load(path):
        assert Path(path)==model; calls.append('model'); return object()
    class Recognizer:
        def __init__(self, _model, rate):
            assert rate==16000; calls.append('recognizer')
        def SetWords(self, enabled): assert enabled
        def AcceptWaveform(self, payload): assert len(payload)==200; return False
        def FinalResult(self): return json.dumps({'result':[{'start':0.1,'end':0.4,'word':'hello'}]})
    fake = SimpleNamespace(Model=load,KaldiRecognizer=Recognizer,SetLogLevel=lambda _:None)
    with patch.dict(sys.modules, {'vosk':fake}), patch.object(stt,'stage_pcm_windows',side_effect=stage), patch.object(stt,'decode_pcm_bytes',side_effect=AssertionError('unexpected live decode')):
        results=list(stt.vosk_segments(args,source,30,lambda n, **kw: finished.append((n,kw)),output=tmp_path))
    assert calls==['stage','model','recognizer']
    assert results==[(.1,.4,'hello')]
    assert finished==[(24,{}),(30,{'silent':True})]
    assert not list(tmp_path.glob('staged-pcm-*'))


def test_all_silent_staging_never_imports_vosk(tmp_path):
    model = _model(tmp_path); source=tmp_path/'neutral.wav';source.touch()
    args=SimpleNamespace(model=str(model), profile='accurate', staged_pcm=True,
                         audio_track=0,audio_channel='mix',quiet_boost=False,staging_reserve_mib=256)
    confirmed=[]
    with patch.dict(sys.modules, {'vosk':None}), patch.object(stt,'stage_pcm_windows',return_value=[(None,0,True),(None,0,True)]):
        assert list(stt.vosk_segments(args,source,30,lambda n, **kw: confirmed.append((n,kw)),output=tmp_path))==[]
    assert confirmed==[(24,{'silent':True}),(30,{'silent':True})]
