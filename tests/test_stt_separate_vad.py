"""The opt-in VAD stage is bounded, isolated, and uses exact timestamp restoration."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from scripts import transcribe_video as stt


@pytest.mark.parametrize("rows", [
    None, {}, [[True, 2]], [[0, 0]], [[0, 3]], [[0, stt.VAD_MAX_PCM_BYTES + 2]],
    [[0, 2], [0, 2]], [[stt.VAD_MAX_WINDOWS, 2]], [[2, 2], [1, 2]],
])
def test_reject_malformed_vad_requests(rows):
    with pytest.raises(stt.TranscriptionStageError, match="invalid plan"):
        stt.validate_vad_requests(rows)


@pytest.mark.parametrize("chunks", [
    None, {}, [{"start": True, "end": 2}], [{"start": 0, "end": 2.5}],
    [{"start": -1, "end": 3}], [{"start": 0, "end": 11}],
    [{"start": 0, "end": 0}], [{"start": 1, "end": 5}, {"start": 4, "end": 7}],
    [{"start": 0, "end": 2, "extra": 1}],
])
def test_reject_malformed_vad_chunk_ranges(chunks):
    with pytest.raises(stt.TranscriptionStageError, match="invalid plan"):
        stt.validate_vad_chunks(chunks, 10)


def test_pad_adjacent_ranges_and_empty_result_are_valid():
    rows = [{"start": 0, "end": 4}, {"start": 4, "end": 10}]
    assert stt.validate_vad_chunks(rows, 10) == rows
    assert stt.validate_vad_chunks([], 10) == []


def test_runtime_version_pinned():
    with patch.object(stt.importlib.metadata, "version", return_value="1.2.2"):
        with pytest.raises(ValueError, match="requires faster-whisper 1.2.1"):
            stt.check_staged_vad_runtime()
    with patch.object(stt.importlib.metadata, "version", return_value="1.2.1"):
        stt.check_staged_vad_runtime()


def test_plan_waits_for_child_and_checks_exact_index_and_disk(tmp_path):
    pcm = tmp_path / "1.pcm"
    pcm.write_bytes(b"\x01\0" * 5)
    entries = [(None, 0, True), (pcm, 10, False)]
    def run(stage, cmd, **kwargs):
        assert stage == "VAD staging"
        assert "--_vad-stage-worker" in cmd
        assert "start_new_session" not in kwargs
        assert kwargs["check"] and kwargs["timeout"] > 0
        assert json.loads((tmp_path / "vad-request.json").read_text()) == [[1, 10]]
        (tmp_path / "vad-result.json").write_text('[[1,[{"start":1,"end":4}]]]')
    with patch.object(stt, "staging_disk_free", return_value=1024**3), patch.object(stt, "run_local_stage", side_effect=run):
        assert stt.stage_vad_plan(entries, tmp_path, 30) == {1: [{"start": 1, "end": 4}]}
    assert pcm.exists()  # recognizer still needs the original data
    assert not (tmp_path / "vad-request.json").exists()
    assert not (tmp_path / "vad-result.json").exists()
    with patch.object(stt, "staging_disk_free", return_value=256*1024**2), patch.object(stt, "run_local_stage") as child:
        with pytest.raises(stt.TranscriptionStageError, match="insufficient remaining disk headroom"):
            stt.stage_vad_plan(entries, tmp_path, 30)
    child.assert_not_called()


@pytest.mark.parametrize("returned", ["[[0,[]]]", "[[1,[{\"start\":0,\"end\":6}]]]", "[]", "{}"])
def test_child_result_cannot_change_window_identity_or_bounds(tmp_path, returned):
    pcm = tmp_path / "1.pcm"
    pcm.write_bytes(b"\x01\0" * 5)
    def fake(*args, **kwargs):
        (tmp_path / "vad-result.json").write_text(returned)
    with patch.object(stt, "staging_disk_free", return_value=1024**3), patch.object(stt, "run_local_stage", side_effect=fake):
        with pytest.raises(stt.TranscriptionStageError, match="invalid plan"):
            stt.stage_vad_plan([(None, 0, True), (pcm, 10, False)], tmp_path, 30)


def test_plan_read_rejects_size_limit(tmp_path):
    p = tmp_path / "oversized.json"
    p.write_bytes(b" " * (stt.VAD_PLAN_MAX_BYTES + 1))
    with pytest.raises(stt.TranscriptionStageError, match="invalid plan"):
        stt.read_vad_json(p)


def test_opt_in_requires_staged_ct():
    for flags in (["--staged-vad"], ["--staged-vad", "--staged-pcm", "--backend", "vosk"]):
        with pytest.raises(SystemExit) as exc:
            stt.main(["neutral.wav", "--model", "model", *flags])
        assert exc.value.code == 2


def test_vad_helper_exits_before_model_and_reuses_exact_ranges(tmp_path):
    np = pytest.importorskip("numpy")
    for name in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
        (tmp_path / name).write_bytes(b"model")
    args = SimpleNamespace(model=str(tmp_path), profile="accurate", audio_track=0,
                           audio_channel="mix", quiet_boost=False, staged_pcm=True, staged_vad=True)
    events = []
    chunks = [{"start": 1, "end": 3}]
    word = SimpleNamespace(start=.2, end=.4, word="hello")
    segment = SimpleNamespace(words=[word])
    def stage(args, source, duration, core, directory, **kwargs):
        events.append("decoded")
        path = directory / "0.pcm"
        path.write_bytes(b"\x01\0\x02\0\x03\0\x04\0")
        return [(path, 8, False)]
    def vad(entries, directory, duration, reserve):
        events.append("vad_child_exited")
        return {0: chunks}
    model = Mock(supported_languages=["en"], feature_extractor=SimpleNamespace(sampling_rate=16000))
    model.transcribe.return_value = ([segment], None)
    def load(*args, **kwargs):
        events.append("model_loaded")
        return model
    collect = Mock(side_effect=lambda samples, spans: ([samples[1:3]], []))
    restore = Mock(return_value=[segment])
    fake_runtime = SimpleNamespace(WhisperModel=load)
    fake_vad = SimpleNamespace(collect_chunks=collect)
    fake_transcribe = SimpleNamespace(restore_speech_timestamps=restore)
    stats = {}
    with patch.dict(sys.modules, {"faster_whisper": fake_runtime, "faster_whisper.vad": fake_vad,
                                  "faster_whisper.transcribe": fake_transcribe}), patch.object(
        stt, "check_staged_vad_runtime"
    ), patch.object(stt, "stage_pcm_windows", side_effect=stage), patch.object(stt, "stage_vad_plan", side_effect=vad), patch.object(
        stt, "reclaim_staged_vad_heap", return_value=True
    ) as reclaim:
        output = list(stt.faster_whisper_segments(args, tmp_path / "neutral.wav", 24, stats=stats, output=tmp_path, phase_changed=events.append))
    assert events == ["decoded", "vad_preparation", "vad_child_exited", "model_load", "model_loaded", "recognition"]
    assert output == [(0.2, 0.4, "hello")]
    np.testing.assert_array_equal(model.transcribe.call_args.args[0], np.array([2, 3], dtype=np.float32)/32768)
    assert model.transcribe.call_args.kwargs["vad_filter"] is False
    restore.assert_called_once_with([segment], chunks, 16000)
    reclaim.assert_called_once_with()
    assert stats == {"staged_vad_windows": 1, "staged_vad_chunks": 1,
                     "staged_vad_heap_reclaims": 1, "staged_vad_heap_trims": 1}
    assert not list(tmp_path.glob("staged-pcm-*"))


def test_vad_worker_accepts_integer_scalars_and_writes_valid_plan(tmp_path):
    np = pytest.importorskip("numpy")
    (tmp_path / "0.pcm").write_bytes(b"\x01\x00" * 4)
    (tmp_path / "vad-request.json").write_text("[[0,8]]")
    detect = Mock(return_value=[{"start": np.int64(1), "end": np.int64(4)}])
    fake = SimpleNamespace(VadOptions=Mock(), get_speech_timestamps=detect)
    with patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(), "faster_whisper.vad": fake}), patch.object(
        stt, "check_staged_vad_runtime"
    ), patch.object(stt, "staging_disk_free", return_value=1024**3):
        stt.vad_stage_worker(tmp_path, 256)
    assert json.loads((tmp_path / "vad-result.json").read_text()) == [[0, [{"start": 1, "end": 4}]]]
    np.testing.assert_array_equal(detect.call_args.args[0], np.array([1, 1, 1, 1], dtype=np.float32)/32768)


def test_failed_vad_child_does_not_load_model_or_keep_stage_files(tmp_path):
    for name in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
        (tmp_path / name).write_bytes(b"model")
    args = SimpleNamespace(model=str(tmp_path), profile="accurate", audio_track=0,
                           audio_channel="mix", quiet_boost=False, staged_pcm=True, staged_vad=True)
    failed = stt.TranscriptionStageError("VAD staging", "nonzero exit")
    runtime = SimpleNamespace(WhisperModel=Mock())
    with patch.dict(sys.modules, {"faster_whisper": runtime}), patch.object(
        stt, "check_staged_vad_runtime"
    ), patch.object(stt, "decode_pcm_bytes", return_value=b"\x01\x00"), patch.object(
        stt, "staging_filesystem_type", return_value="ext2/ext3"
    ), patch.object(stt, "stage_vad_plan", side_effect=failed):
        with pytest.raises(stt.TranscriptionStageError, match="VAD staging nonzero exit"):
            list(stt.faster_whisper_segments(args, tmp_path / "neutral.wav", 24, output=tmp_path))
    runtime.WhisperModel.assert_not_called()
    assert not list(tmp_path.glob("staged-pcm-*"))


def test_supervisor_counts_vad_child_rss_with_same_cap(tmp_path, monkeypatch):
    import psutil
    mib = 1024**2
    args = SimpleNamespace(source=str(tmp_path / "neutral.wav"), model=str(tmp_path / "model"),
                           audio_track=0, audio_channel="mix", max_duration=60,
                           profile="accurate", backend="faster-whisper", staged_pcm=True,
                           staged_vad=True, staging_reserve_mib=256, progress=False,
                           stage_memory=True, quiet_boost=False, memory_mib=128, timeout=5)
    process = SimpleNamespace(pid=123, poll=lambda: None)
    child = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=120*mib))
    root = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=12*mib),
                           children=lambda **kwargs: [child])
    launched = Mock(return_value=process)
    monkeypatch.setattr(stt, "check_headroom", lambda _: 600)
    monkeypatch.setattr(stt, "probe_audio", lambda *_: (30, 1))
    monkeypatch.setattr(stt.subprocess, "Popen", launched)
    monkeypatch.setattr(psutil, "Process", lambda _: root)
    monkeypatch.setattr(stt, "cgroup_available_mib", lambda: 400)
    monkeypatch.setattr(stt, "read_worker_phase", lambda _: "vad_preparation")
    stopped = []
    monkeypatch.setattr(stt, "terminate", stopped.append)
    with pytest.raises(RuntimeError, match=r"phase=vad_preparation; .*worker_tree=132.0 MiB; cap=128 MiB"):
        stt.supervise(args, tmp_path)
    assert "--staged-vad" in launched.call_args.args[0]
    assert stopped == [process]


def test_vad_child_advises_clean_private_pcm_after_read_without_changing_result(tmp_path):
    pytest.importorskip("numpy")
    if not hasattr(stt.os, "posix_fadvise") or not hasattr(stt.os, "POSIX_FADV_DONTNEED"):
        pytest.skip("POSIX cache advice unavailable")
    pcm = b"\x01\x00" * 4
    (tmp_path / "0.pcm").write_bytes(pcm)
    (tmp_path / "vad-request.json").write_text("[[0,8]]")
    fake = SimpleNamespace(VadOptions=Mock(), get_speech_timestamps=lambda *_: [{"start": 1, "end": 4}])
    for error in (None, OSError("advisory unavailable")):
        with patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(), "faster_whisper.vad": fake}), patch.object(
            stt, "check_staged_vad_runtime"
        ), patch.object(stt, "staging_disk_free", return_value=1024**3), patch.object(
            stt.os, "posix_fadvise", side_effect=error
        ) as advise:
            stt.vad_stage_worker(tmp_path, 256)
        assert advise.call_count == 1
        assert advise.call_args.args[1:] == (0, 0, stt.os.POSIX_FADV_DONTNEED)
        assert json.loads((tmp_path / "vad-result.json").read_text()) == [[0, [{"start": 1, "end": 4}]]]
        assert (tmp_path / "0.pcm").read_bytes() == pcm
        (tmp_path / "vad-result.json").unlink()


def test_heap_reclaim_is_best_effort_and_does_not_require_glibc():
    import gc
    import ctypes
    with patch.object(gc, "collect", side_effect=RuntimeError("collection unavailable")), patch.object(
        ctypes, "CDLL", side_effect=OSError("allocator unavailable")
    ):
        assert stt.reclaim_staged_vad_heap() is False
    with patch.object(gc, "collect"), patch.object(stt.sys, "platform", "darwin"), patch.object(ctypes, "CDLL") as load:
        assert stt.reclaim_staged_vad_heap() is False
    load.assert_not_called()


def test_heap_reclaim_calls_glibc_trim_with_zero():
    import gc
    import ctypes
    trim = Mock(return_value=1)
    with patch.object(gc, "collect"), patch.object(stt.sys, "platform", "linux"), patch.object(
        ctypes, "CDLL", return_value=SimpleNamespace(malloc_trim=trim)
    ):
        assert stt.reclaim_staged_vad_heap() is True
    trim.assert_called_once_with(0)
