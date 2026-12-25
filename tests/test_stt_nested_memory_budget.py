"""Synthetic cgroup trees; no model or production container required."""
from unittest.mock import patch

import pytest
from scripts import transcribe_video as stt

MIB = 1024**2


def write_v2(directory, limit, usage, stat=None):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'memory.max').write_text('max' if limit is None else str(limit*MIB))
    (directory / 'memory.current').write_text(str(usage*MIB))
    if stat is not None:
        (directory / 'memory.stat').write_text(stat)


def test_nested_finite_limit_below_unlimited_root(tmp_path):
    write_v2(tmp_path, None, 1200)
    write_v2(tmp_path / 'service', 1024, 911)
    assert stt.cgroup_available_mib(tmp_path, membership='0::/service') == 113


def test_ancestor_consumption_is_tightest_and_diagnostic_uses_its_stat(tmp_path):
    write_v2(tmp_path, 4096, 500)
    write_v2(tmp_path / 'service', 1024, 940,
             f'anon {300*MIB}\nfile {500*MIB}\ninactive_file {400*MIB}\n')
    write_v2(tmp_path / 'service' / 'worker', 512, 120,
             f'anon {111*MIB}\n')
    membership = '0::/service/worker'
    assert stt.cgroup_available_mib(tmp_path, membership=membership) == 84
    assert 'anon=300.0 MiB' in stt.memory_abort_detail(84, 120*MIB, tmp_path, membership=membership)
    assert 'inactive_file=400.0 MiB' in stt.memory_abort_detail(84, 120*MIB, tmp_path, membership=membership)
    assert 'anon=111.0 MiB' not in stt.memory_abort_detail(84, 120*MIB, tmp_path, membership=membership)


def test_v2_subtree_mount_and_cgroup_namespace_relative_path(tmp_path):
    write_v2(tmp_path, 1024, 300)
    write_v2(tmp_path/'child', 384, 270)
    mountinfo = f'10 2 0:23 /tenant/group {tmp_path} rw - cgroup2 cgroup rw\n'
    for membership in ('0::/tenant/group/child', '0::/child'):
        assert stt.cgroup_available_mib(tmp_path, membership=membership, mountinfo=mountinfo) == 114


def test_v1_ancestor_and_unlimited_sentinel(tmp_path):
    def write_v1(path, cap, usage):
        path.mkdir(parents=True, exist_ok=True)
        (path/'memory.limit_in_bytes').write_text(str(cap))
        (path/'memory.usage_in_bytes').write_text(str(usage*MIB))
    v1=tmp_path/'memory'
    write_v1(v1, 2**63-4096, 800)
    write_v1(v1/'group', 1024*MIB, 900)
    write_v1(v1/'group'/'leaf', 512*MIB, 100)
    assert stt.cgroup_available_mib(tmp_path, membership='5:cpu,memory:/group/leaf') == 124


def test_finite_limit_missing_usage_never_uses_larger_parent(tmp_path):
    write_v2(tmp_path, 4096, 100)
    leaf=tmp_path/'child';write_v2(leaf,1024,900)
    (leaf/'memory.current').unlink()
    assert stt.cgroup_available_mib(tmp_path, membership='0::/child') is None
    (leaf/'memory.current').write_text('not available')
    assert stt.cgroup_available_mib(tmp_path, membership='0::/child') is None


def test_membership_cannot_traverse_outside_controller(tmp_path):
    root=tmp_path/'root';outside=tmp_path/'unrelated'
    write_v2(root,1024,400)
    write_v2(outside,512,510)
    assert stt.cgroup_available_mib(root, membership='0::/../unrelated') == 624


def test_running_worker_fails_closed_after_telemetry_loss(monkeypatch):
    for key in ('RAILWAY_SERVICE_ID','RAILWAY_ENVIRONMENT','RAILWAY_ENVIRONMENT_ID'):
        monkeypatch.delenv(key,raising=False)
    stt._check_worker_memory(None,120*MIB,300,had_finite_budget=False)
    with pytest.raises(RuntimeError,match='unable to establish'):
        stt._check_worker_memory(None,120*MIB,300,had_finite_budget=True)
    monkeypatch.setenv('RAILWAY_SERVICE_ID','fixture')
    with pytest.raises(RuntimeError,match='unable to establish'):
        stt._check_worker_memory(None,120*MIB,300)
    with patch.object(stt,'memory_abort_detail',return_value='fixture'):
        with pytest.raises(RuntimeError,match='preserve container memory'):
            stt._check_worker_memory(127,120*MIB,300,had_finite_budget=True)
    stt._check_worker_memory(128,120*MIB,300,had_finite_budget=True)
    with pytest.raises(RuntimeError,match='configured memory threshold'):
        stt._check_worker_memory(500,301*MIB,300,had_finite_budget=True)


def test_zero_limit_is_exhausted_and_not_unlimited(tmp_path):
    write_v2(tmp_path,0,0)
    assert stt.cgroup_available_mib(tmp_path) == 0


def test_supervisor_releases_worker_on_lost_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import psutil

    args=SimpleNamespace(source=str(tmp_path/'neutral.wav'),model=str(tmp_path/'model'),
                         audio_track=0,audio_channel='mix',max_duration=60,
                         profile='accurate',backend='vosk',staged_pcm=False,
                         progress=False,quiet_boost=False,memory_mib=300,timeout=5)
    class Process:
        pid=123
        def poll(self): return None
    child=Process()
    fake_psutil=SimpleNamespace(memory_info=lambda:SimpleNamespace(rss=90*MIB),children=lambda **_:[])
    monkeypatch.setattr(stt,'check_headroom',lambda _:600)
    monkeypatch.setattr(stt,'probe_audio',lambda *_:(30,1))
    monkeypatch.setattr(stt.subprocess,'Popen',lambda *_,**__:child)
    monkeypatch.setattr(psutil,'Process',lambda _:fake_psutil)
    monkeypatch.setattr(stt,'cgroup_available_mib',lambda:None)
    stopped=[]
    monkeypatch.setattr(stt,'terminate',stopped.append)
    monkeypatch.delenv('RAILWAY_SERVICE_ID',raising=False)
    monkeypatch.delenv('RAILWAY_ENVIRONMENT',raising=False)
    monkeypatch.delenv('RAILWAY_ENVIRONMENT_ID',raising=False)
    with pytest.raises(RuntimeError,match='unable to establish'):
        stt.supervise(args,tmp_path)
    assert stopped == [child]
    assert not list(tmp_path.glob('*.srt'))


@pytest.mark.parametrize("enabled,before,after,expected", [
    (True, "recognition", "recognition", "phase=recognition; "),
    (True, "model_load", "recognition", "phase=transition; "),
    (True, None, None, "phase=startup_or_unknown; "),
    (True, "unexpected", "unexpected", "phase=startup_or_unknown; "),
    (False, "recognition", "recognition", ""),
])
def test_guard_abort_reports_only_observed_phase_and_preserves_reserve(tmp_path, monkeypatch, enabled, before, after, expected):
    from types import SimpleNamespace
    import psutil

    args = SimpleNamespace(source=str(tmp_path / "neutral.wav"), model=str(tmp_path / "model"),
                           audio_track=0, audio_channel="mix", max_duration=60,
                           profile="accurate", backend="vosk", staged_pcm=False,
                           progress=False, stage_memory=enabled, quiet_boost=False,
                           memory_mib=300, timeout=5)
    process = SimpleNamespace(pid=123, poll=lambda: None)
    fake_psutil = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=90*MIB),
                                  children=lambda **_: [])
    monkeypatch.setattr(stt, "check_headroom", lambda _: 600)
    monkeypatch.setattr(stt, "probe_audio", lambda *_: (30, 1))
    monkeypatch.setattr(stt.subprocess, "Popen", lambda *_, **__: process)
    monkeypatch.setattr(psutil, "Process", lambda _: fake_psutil)
    monkeypatch.setattr(stt, "cgroup_available_mib", lambda: 127.9)
    monkeypatch.setattr(stt, "memory_abort_detail", lambda available, rss: f"available={available} rss={rss}")
    markers = iter([before, after])
    monkeypatch.setattr(stt, "read_worker_phase", lambda _: next(markers))
    stopped = []
    monkeypatch.setattr(stt, "terminate", stopped.append)
    with pytest.raises(RuntimeError) as exc:
        stt.supervise(args, tmp_path)
    assert str(exc.value) == expected + f"Transcription stopped to preserve container memory headroom (available=127.9 rss={90*MIB})"
    assert stopped == [process]
    assert not list(tmp_path.glob("*.srt"))
