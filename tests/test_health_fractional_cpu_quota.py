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


def test_nested_v2_uses_parent_quota_and_own_cpu_usage(monkeypatch):
    import builtins
    import io

    root = "/sys/fs/cgroup"
    leaf = root + "/tenant/worker"
    real_open = builtins.open
    real_isfile = telemetry.os.path.isfile
    usage = [123456]

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/self/cgroup":
            return io.StringIO("0::/tenant/worker\n")
        if str(path) == leaf + "/cpu.stat":
            return io.StringIO(f"usage_usec {usage[0]}\n")
        if str(path) == root + "/cpu.stat":
            return io.StringIO("usage_usec 999999\n")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(telemetry.os.path, "isfile", lambda p:
        True if str(p) in (leaf + "/cpu.stat", root + "/cpu.stat") else real_isfile(p))
    monkeypatch.setattr(telemetry.os, "cpu_count", lambda: 64)
    monkeypatch.setattr(telemetry.os, "sched_getaffinity", lambda _pid: set(range(64)), raising=False)
    quotas = {
        leaf + "/cpu.max": "max 100000",
        root + "/tenant/cpu.max": "200000 100000",
        root + "/cpu.max": "max 100000",
    }
    monkeypatch.setattr(telemetry, "_read_first_line", quotas.get)
    assert telemetry.read_container_vcpus() == 2.0
    assert telemetry._read_cgroup_cpu_usage_usec() == 123456
    monkeypatch.setattr(telemetry, "_prev_cpu_samples", {})
    clock = iter((10.0, 11.0))
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert telemetry.read_container_cpu_percent() >= 0.0
    usage[0] += 1000000
    assert telemetry.read_container_cpu_percent() == 50.0
    quotas[leaf + "/cpu.max"] = "50000 100000"
    assert telemetry.read_container_vcpus() == 0.5


def test_rapid_cgroup_reads_do_not_starve_cpu_sampling(tmp_path, monkeypatch):
    stats = tmp_path / "cpu.stat"
    monkeypatch.setattr(telemetry, "_prev_cpu_samples", {})
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(monotonic=lambda: clock.now))
    settings = {"cgroup_v2_dir": str(tmp_path), "cgroup_v1_dir": str(tmp_path / "missing")}

    # One busy core, divided by a two-vCPU quota. Every individual poll is
    # too close to its predecessor to be a reliable measurement.
    values = []
    for us in (0, 400, 800, 1200, 1600, 2000, 2400):
        clock.now = us / 1_000_000
        stats.write_text(f"usage_usec {us}\n")
        values.append(telemetry.read_container_cpu_percent(2.0, **settings))
    assert values == [0.0, 0.0, 0.0, 50.0, 50.0, 50.0, 50.0]


def test_rapid_read_after_valid_cpu_sample_keeps_last_measurement(tmp_path, monkeypatch):
    stats = tmp_path / "cpu.stat"
    monkeypatch.setattr(telemetry, "_prev_cpu_samples", {})
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(monotonic=lambda: clock.now))
    settings = {"cgroup_v2_dir": str(tmp_path), "cgroup_v1_dir": str(tmp_path / "missing")}

    def poll(at, usage):
        clock.now = at
        stats.write_text(f"usage_usec {usage}\n")
        return telemetry.read_container_cpu_percent(2.0, **settings)

    assert poll(0.0, 0) == 0.0
    assert poll(1.0, 1_000_000) == 50.0
    # An instantaneous burst isn't representative; use the last valid delta.
    assert poll(1.0004, 1_000_800) == 50.0
    # Full delta since the valid measurement includes the short poll's bytes.
    assert poll(1.0015, 1_001_500) == 50.0
    # A counter reset must invalidate the old result.
    assert poll(1.0016, 0) == 0.0
    assert poll(1.0019, 600) == 0.0
    assert poll(1.0036, 4000) == 100.0


def test_cgroup_cpu_only_uses_host_fallback_when_counter_missing(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(telemetry, "_prev_cpu_samples", {})
    clock = SimpleNamespace(now=0.0)
    usage = SimpleNamespace(value=0)
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(telemetry, "_read_cgroup_cpu_usage_usec", lambda **_: usage.value)
    host = Mock(return_value=7.0)
    monkeypatch.setattr(telemetry.psutil, "cpu_percent", host)

    assert telemetry.read_container_cpu_percent(2.0) == 0.0
    clock.now, usage.value = 1.0, 1_000_000
    assert telemetry.read_container_cpu_percent(2.0) == 50.0
    clock.now, usage.value = 1.0004, 1_000_400
    assert telemetry.read_container_cpu_percent(0.5) == 100.0
    host.assert_not_called()
    # A failed counter read still takes the existing fallback path.
    usage.value = None
    assert telemetry.read_container_cpu_percent(2.0) == 7.0
    host.assert_called_once_with(interval=None)
