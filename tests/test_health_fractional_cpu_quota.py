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
