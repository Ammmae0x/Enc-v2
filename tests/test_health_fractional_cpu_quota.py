"""CPU monitoring measures utilization against the actual container quota."""

from types import SimpleNamespace

from bot.utils import telemetry


def test_half_cpu_quota_reports_full_utilization(tmp_path, monkeypatch):
    limits = tmp_path / "cpu.max"
    stats = tmp_path / "cpu.stat"
    limits.write_text("50000 100000\n")
    stats.write_text("usage_usec 1000000\n")
    ticks = iter([10.0, 11.0])
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    settings = {"cgroup_v2_dir": str(tmp_path), "cgroup_v1_dir": str(tmp_path / "missing")}
    assert telemetry.read_container_vcpus(**settings) == 0.5
    assert telemetry.read_container_cpu_percent(**settings) == 0.0
    stats.write_text("usage_usec 1500000\n")
    assert telemetry.read_container_cpu_percent(**settings) == 100.0


def test_cgroup_v1_preserves_fractional_cpu_quota(tmp_path):
    (tmp_path / "cpu.cfs_quota_us").write_text("25000\n")
    (tmp_path / "cpu.cfs_period_us").write_text("100000\n")
    assert telemetry.read_container_vcpus(cgroup_v2_dir=str(tmp_path / "missing"), cgroup_v1_dir=str(tmp_path)) == 0.25


def test_container_cpu_budget_cannot_exceed_process_affinity(tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry.os, "cpu_count", lambda: 64)
    monkeypatch.setattr(telemetry.os, "sched_getaffinity", lambda _pid: {2, 3}, raising=False)
    settings = {"cgroup_v2_dir": str(tmp_path), "cgroup_v1_dir": str(tmp_path / "missing")}
    quota = tmp_path / "cpu.max"
    quota.write_text("800000 100000\n")
    assert telemetry.read_container_vcpus(**settings) == 2.0
    quota.write_text("50000 100000\n")
    assert telemetry.read_container_vcpus(**settings) == 0.5
    quota.write_text("max 100000\n")
    assert telemetry.read_container_vcpus(**settings) == 2.0


def test_v1_quota_respects_affinity_and_unavailable_affinity_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry.os, "cpu_count", lambda: 64)
    monkeypatch.setattr(telemetry.os, "sched_getaffinity", lambda _pid: {0}, raising=False)
    settings = {"cgroup_v2_dir": str(tmp_path / "missing"), "cgroup_v1_dir": str(tmp_path)}
    (tmp_path / "cpu.cfs_quota_us").write_text("400000\n")
    (tmp_path / "cpu.cfs_period_us").write_text("100000\n")
    assert telemetry.read_container_vcpus(**settings) == 1.0

    def unavailable(_pid):
        raise OSError("no affinity")
    monkeypatch.setattr(telemetry.os, "sched_getaffinity", unavailable, raising=False)
    monkeypatch.setattr(telemetry.os, "process_cpu_count", lambda: None, raising=False)
    assert telemetry.read_container_vcpus(**settings) == 4.0
