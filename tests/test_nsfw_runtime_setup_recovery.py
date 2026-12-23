"""ONNX setup uses low-memory graph loading and only retries explicit allocation failures."""
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import nsfw_visual, nsfw_visual_worker as worker


def test_onnx_session_uses_low_memory_graph_loading(monkeypatch):
    opts = SimpleNamespace()
    graph = SimpleNamespace(ORT_DISABLE_ALL=object())
    session = Mock()
    fake = SimpleNamespace(
        SessionOptions=Mock(return_value=opts), GraphOptimizationLevel=graph,
        ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=object()),
        disable_telemetry_events=Mock(),
        InferenceSession=Mock(return_value=session),
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(worker, "_score_frames", Mock(return_value=([.96], 0)))
    assert worker._scores("local-model", [b"example"], time.monotonic()+2) == ([.96], 0)
    assert opts.graph_optimization_level is graph.ORT_DISABLE_ALL
    assert opts.intra_op_num_threads == opts.inter_op_num_threads == 1
    assert opts.enable_cpu_mem_arena is opts.enable_mem_pattern is False
    fake.InferenceSession.assert_called_once_with("local-model", sess_options=opts, providers=["CPUExecutionProvider"])


@pytest.mark.parametrize("cause,stage,allocation,fault", [
    (RuntimeError("Exception during initialization: std::bad_alloc private-path"), "runtime_session", True, "allocation"),
    (MemoryError("private-path"), "runtime_import", True, "allocation"),
    (OSError(12, "Cannot allocate memory private-path"), "runtime_session", True, "allocation"),
    (ImportError("libexample.so: cannot open shared object file: private-path"), "runtime_import", False, "native_dependency"),
    (ImportError("No module named private-path"), "runtime_import", False, "import"),
    (RuntimeError("Invalid graph at private-path"), "runtime_session", False, "other"),
])
def test_setup_diagnostics_are_bounded_and_classify_allocation(monkeypatch, cause, stage, allocation, fault):
    monkeypatch.setattr(worker, "_phase", stage)
    try:
        raise worker.ModelUnavailable("runtime_setup") from cause
    except worker.ModelUnavailable as exc:
        payload = worker._setup_failure_details(exc)
    assert payload["failure"] == "runtime_setup"
    assert payload["stage"] == stage
    assert payload["allocation_failure"] is allocation
    assert payload["runtime_fault"] == fault
    assert "private-path" not in json.dumps(payload)


async def test_parent_reads_controlled_setup_failure(tmp_path, monkeypatch, caplog):
    script = tmp_path / "worker.py"
    script.write_text("print('{\"failure\":\"runtime_setup\",\"stage\":\"runtime_session\","
                      "\"error_kind\":\"runtime\",\"runtime_fault\":\"allocation\","
                      "\"allocation_failure\":true,\"vm_mib\":380,\"peak_rss_mib\":80}')\nraise SystemExit(2)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    with pytest.raises(nsfw_visual.ModelUnavailable) as exc:
        await nsfw_visual._run_worker("private-video", [.5], 384)
    assert exc.value.reason == "runtime_setup"
    assert exc.value.stage == "runtime_session"
    assert exc.value.allocation_failure is True
    assert "fault=allocation allocation=True" in caplog.text
    assert "vm_mib=380 peak_rss_mib=80" in caplog.text
    assert "private-video" not in caplog.text


@pytest.fixture
def scan_setup(tmp_path, monkeypatch):
    source = tmp_path / "video.mkv"
    source.touch()
    profile = {"width": 1920, "height": 1080, "duration": 60, "video_streams": [{"duration": 60}]}
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.delenv("RAILWAY_SERVICE_ID", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    return source, profile


@pytest.mark.parametrize("mode", ["balanced", "thorough"])
@pytest.mark.parametrize("reason", ["runtime_setup", "inference"])
async def test_allocation_retries_same_model_in_single_bounded_step(scan_setup, monkeypatch, mode, reason):
    src, profile = scan_setup
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda **_: {"source": "cgroup_v2", "free_bytes": 700 * 1024**2})
    failure = nsfw_visual.ModelUnavailable(reason, allocation_failure=True, stage="runtime_session")
    calls = []
    async def run(source, stamps, cap, chosen):
        calls.append((chosen, len(stamps), cap))
        if cap == 512:
            return [.96]
        raise failure
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert await nsfw_visual.visual_score(src, profile, mode) == .96
    n = 16 if mode == "thorough" else 8
    assert calls == [(mode, n, 384), (mode, n, 512)]
    assert nsfw_visual._failed_until == {}
    assert nsfw_visual.scan_status() is None
    assert not nsfw_visual._SLOT.locked()


@pytest.mark.parametrize("source,free", [("cgroup_v2", 639), ("host", 8192)])
async def test_allocation_never_expands_without_verified_headroom(scan_setup, monkeypatch, source, free):
    src, profile = scan_setup
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda **_: {"source": source, "free_bytes": free * 1024**2})
    run = AsyncMock(side_effect=nsfw_visual.ModelUnavailable("runtime_setup", allocation_failure=True))
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert await nsfw_visual.visual_score(src, profile, "balanced") is None
    run.assert_awaited_once()
    assert run.await_args.args[2] == 384


async def test_shared_runtime_import_failure_never_retries_smaller_model(scan_setup, monkeypatch):
    src, profile = scan_setup
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda **_: {"source": "cgroup_v2", "free_bytes": 800 * 1024**2})
    run = AsyncMock(side_effect=nsfw_visual.ModelUnavailable("runtime_setup", stage="runtime_import", error_kind="import"))
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert await nsfw_visual.visual_score(src, profile, "thorough") is None
    run.assert_awaited_once()


async def test_failed_expanded_worker_never_launches_third_attempt(scan_setup, monkeypatch):
    src, profile = scan_setup
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda **_: {"source": "cgroup_v2", "free_bytes": 800 * 1024**2})
    failure = nsfw_visual.ModelUnavailable("runtime_setup", allocation_failure=True)
    run = AsyncMock(side_effect=[failure, failure])
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert await nsfw_visual.visual_score(src, profile, "thorough") is None
    assert [call.args[2] for call in run.await_args_list] == [384, 512]
    assert nsfw_visual._failed_until["thorough"] > time.monotonic() + 290


async def test_late_failure_has_no_time_for_cap_retry(scan_setup, monkeypatch):
    src, profile = scan_setup
    monkeypatch.setattr(nsfw_visual, "read_container_memory",
                        lambda **_: {"source": "cgroup_v2", "free_bytes": 800 * 1024**2})
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(nsfw_visual, "time", SimpleNamespace(monotonic=clock))
    async def fail(*args):
        clock.return_value = 110.0
        raise nsfw_visual.ModelUnavailable("runtime_setup", allocation_failure=True)
    run = AsyncMock(side_effect=fail)
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert await nsfw_visual.visual_score(src, profile, "balanced") is None
    run.assert_awaited_once()


@pytest.mark.parametrize("mode,env", [("balanced", "ENC_NSFW_MODEL_PATH"), ("thorough", "ENC_NSFW_THOROUGH_MODEL_PATH")])
async def test_real_pinned_model_with_bounded_retry_cap(tmp_path, monkeypatch, mode, env):
    import shutil
    import subprocess
    if not os.environ.get(env) or not shutil.which("ffmpeg"):
        pytest.skip("pre-provisioned pinned model and FFmpeg required")
    src = tmp_path / "synthetic.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=128x128:d=1",
                    "-c:v", "libx264", "-threads", "1", str(src)], check=True, timeout=15)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    monkeypatch.setattr(nsfw_visual, "_retry_headroom", lambda _: True)
    scores = await nsfw_visual._run_worker(src, [.15, .5, .8], 512, mode)
    assert nsfw_visual._valid_scores(scores)
    assert len(scores) == 3



def test_inference_allocation_error_stops_immediately_and_preserves_prior_scores():
    np = pytest.importorskip("numpy")
    frame = bytes((127, 127, 127)) * (worker.FRAME_SIDE ** 2)
    session = Mock()
    session.run.side_effect = RuntimeError("std::bad_alloc private-path")
    with pytest.raises(worker.InferenceFailed) as caught:
        worker._score_frames(session, [frame] * 4, time.monotonic() + 2)
    assert worker._allocation_failure(caught.value.__cause__)
    session.run.assert_called_once()
    session.reset_mock(side_effect=True)
    session.run.side_effect = [[np.array([[.01, .98, .01]], dtype=np.float32)], MemoryError()]
    distinct = bytes((126, 127, 127)) * (worker.FRAME_SIDE ** 2)
    scores, errors = worker._score_frames(session, [frame, distinct, frame, distinct], time.monotonic() + 2)
    assert scores == pytest.approx([.98])
    assert errors == 1 and session.run.call_count == 2


async def test_parent_recognizes_explicit_inference_allocation_only(tmp_path, monkeypatch, caplog):
    script = tmp_path / "worker.py"
    script.write_text("print('{\"failure\":\"inference\",\"stage\":\"inference\","
                      "\"error_kind\":\"memory\",\"allocation_failure\":true}')\nraise SystemExit(1)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    with pytest.raises(nsfw_visual.ModelUnavailable) as caught:
        await nsfw_visual._run_worker("private-video", [.5], 384)
    assert caught.value.reason == "inference"
    assert caught.value.allocation_failure
    assert "private-video" not in caplog.text



def test_expanded_worker_requires_strict_memory_read(monkeypatch):
    def memory(**kwargs):
        assert kwargs == {"require_explicit_limit": True}
        return {"source": "cgroup_v2", "free_bytes": 640 * 1024**2}
    monkeypatch.setattr(nsfw_visual, "read_container_memory", memory)
    assert nsfw_visual._retry_headroom(640)


def test_strict_cgroup_headroom_excludes_reclaimable_cache_and_unlimited(tmp_path, monkeypatch):
    from bot.utils import telemetry
    mib = 1024 ** 2
    v2 = tmp_path / "v2"
    v1 = tmp_path / "v1"
    v2.mkdir()
    v1.mkdir()
    monkeypatch.setattr(telemetry.psutil, "virtual_memory",
                        lambda: SimpleNamespace(total=2048*mib, used=1000*mib, available=1000*mib, percent=50))
    (v2 / "memory.current").write_text(str(500*mib))
    (v2 / "memory.stat").write_text(f"inactive_file {300*mib}\n")
    (v2 / "memory.max").write_text(str(1024*mib))
    ordinary = telemetry.read_container_memory(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(v1))
    strict = telemetry.read_container_memory(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(v1), require_explicit_limit=True)
    assert ordinary["free_bytes"] == 824*mib
    assert strict["source"] == "cgroup_v2" and strict["free_bytes"] == 524*mib
    (v2 / "memory.max").write_text("max")
    assert telemetry.read_container_memory(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(v1),
                                           require_explicit_limit=True)["source"] == "host"
    (v1 / "memory.usage_in_bytes").write_text(str(400*mib))
    (v1 / "memory.stat").write_text(f"total_inactive_file {200*mib}\n")
    (v1 / "memory.limit_in_bytes").write_text(str(1024*mib))
    strict = telemetry.read_container_memory(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(v1), require_explicit_limit=True)
    assert strict["source"] == "cgroup_v1" and strict["free_bytes"] == 624*mib



def test_known_native_library_report_excludes_private_path(monkeypatch):
    monkeypatch.setattr(worker, "_phase", "runtime_import")
    try:
        raise worker.ModelUnavailable("runtime_setup") from ImportError(
            "/some/private-path/libstdc++.so.6: cannot open shared object file")
    except worker.ModelUnavailable as exc:
        payload = worker._setup_failure_details(exc)
    assert payload["native_library"] == "libstdc++.so.6"
    assert payload["runtime_fault"] == "native_dependency"
    assert not payload["allocation_failure"]
    assert "private-path" not in json.dumps(payload)


def test_strict_cgroup_headroom_honors_host_available(tmp_path, monkeypatch):
    from bot.utils import telemetry
    mib = 1024 ** 2
    v2 = tmp_path / "v2"
    v1 = tmp_path / "v1"
    v2.mkdir()
    v1.mkdir()
    monkeypatch.setattr(telemetry.psutil, "virtual_memory",
                        lambda: SimpleNamespace(total=2048*mib, used=1500*mib, available=300*mib, percent=80))
    (v2 / "memory.current").write_text(str(200*mib))
    (v2 / "memory.max").write_text(str(1024*mib))
    strict = telemetry.read_container_memory(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(v1), require_explicit_limit=True)
    assert strict["source"] == "cgroup_v2" and strict["free_bytes"] == 300*mib



async def test_expanded_worker_rechecks_strict_headroom_and_reaps(tmp_path, monkeypatch):
    import asyncio
    source = tmp_path / "worker.py"
    source.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", source)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    strict = Mock(return_value=False)
    monkeypatch.setattr(nsfw_visual, "_retry_headroom", strict)
    original = asyncio.create_subprocess_exec
    processes = []
    async def tracked(*args, **kwargs):
        proc = await original(*args, **kwargs)
        processes.append(proc)
        return proc
    monkeypatch.setattr(nsfw_visual.asyncio, "create_subprocess_exec", tracked)
    with pytest.raises(nsfw_visual.WorkerMemoryPressure):
        await asyncio.wait_for(nsfw_visual._run_worker("unused", [.5], 512), 2)
    strict.assert_called_once_with(128)
    assert processes[0].returncode is not None


@pytest.mark.parametrize("mode", ["balanced", "thorough"])
async def test_shared_runtime_import_failure_cools_both_modes_until_retry(scan_setup, monkeypatch, mode):
    src, profile = scan_setup
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(nsfw_visual, "time", SimpleNamespace(monotonic=clock))
    run = AsyncMock(side_effect=nsfw_visual.ModelUnavailable(
        "runtime_setup", stage="runtime_import", error_kind="import"
    ))
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    first = {}
    assert await nsfw_visual.visual_score(src, profile, mode, outcome=first) is None
    assert first["reason"] == "runtime"
    for next_mode in ("thorough", "balanced"):
        outcome = {}
        assert await nsfw_visual.visual_score(src, profile, next_mode, outcome=outcome) is None
        assert outcome == {"status": "skipped", "mode": next_mode, "reason": "cooldown"}
    run.assert_awaited_once()
    assert nsfw_visual._failed_until == {"balanced": 400.0, "thorough": 400.0}
    clock.return_value = 401.0
    run.side_effect = None
    run.return_value = [.96]
    assert await nsfw_visual.visual_score(src, profile, mode) == .96
    assert run.await_count == 2


async def test_model_specific_setup_failure_still_uses_balanced_fallback(scan_setup, monkeypatch):
    src, profile = scan_setup
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    run = AsyncMock(side_effect=[
        nsfw_visual.ModelUnavailable("model_prepare", stage="model_prepare"), [.96]
    ])
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert await nsfw_visual.visual_score(src, profile, "thorough") == .96
    assert [call.args[3] for call in run.await_args_list] == ["thorough", "balanced"]
    assert "balanced" not in nsfw_visual._failed_until
