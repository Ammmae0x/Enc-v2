"""Report launch limits without raising the actual encoder resource caps."""
import pytest

from bot.utils import encode_ram_governor as ram, encode_ram_state
from bot.workers.encoders.encode_cmd import apply_cgroup_tune


@pytest.fixture(autouse=True)
def no_cooldown(monkeypatch):
    monkeypatch.setattr(encode_ram_state, "_cooldown_until", 0)


def _memory(used=30):
    limit = 1024 ** 3
    return {
        "source": "cgroup_v2", "explicit_limit": True,
        "effective_limit_bytes": limit, "available_bytes": limit * (100 - used) // 100,
        "pct": used, "stat": {"anon": limit // 4, "file": limit // 10},
        "psi": {"some": {"avg10": 0.1}, "full": {"avg10": 0}},
    }


@pytest.mark.parametrize("cpus,used,explicit,planned,effective", [
    (4.75, 30, 2, 4, 2),
    (2.0, 30, 4, 2, 2),
    (4.75, 80, 4, 2, 2),
    (0.5, 30, 4, 1, 1),
])
def test_launch_diagnostics_distinguish_cpu_budget_plan_and_actual(
    cpus, used, explicit, planned, effective,
):
    cmd = ["ffmpeg", "-i", "neutral.mkv", "-c:v", "libx265", "-crf", "26",
           "-pix_fmt", "yuv420p10le", "-threads", str(explicit), "out.mkv"]
    memory = _memory(used)
    decisions = {}
    result, note = apply_cgroup_tune(
        cmd, src_width=1280, src_height=720, pix_fmt="yuv420p10le",
        cgroup_vcpus=cpus, memory=memory, decisions=decisions,
    )
    assert f"cpu_budget={cpus:.2f}" in note
    assert f"planned_threads={planned}" in note
    assert f"threads={effective}" in note
    assert f"available_mib={memory['available_bytes'] // ram.MIB}" in note
    assert decisions["ram_effective_threads"] == effective
    assert result[result.index("-threads") + 1] == str(effective)
    assert result[result.index("-crf") + 1] == "26"


def test_unknown_sample_during_cooldown_does_not_report_false_headroom(monkeypatch):
    monkeypatch.setattr(ram, "cooldown", lambda: 120)
    memory = _memory()
    memory["psi"] = None
    _, note = apply_cgroup_tune(
        ["ffmpeg", "-i", "neutral.mkv", "-c:v", "libx265", "out.mkv"],
        cgroup_vcpus=4, memory=memory,
    )
    assert "reason=oom_cooldown" in note
    assert "available_mib=unknown" in note


@pytest.mark.parametrize("explicit,expected", [([], 2), (["-threads:v", "1"], 1), (["-threads:v", "4"], 4)])
def test_low_memory_wpp_preserves_encoder_workers_and_bounds_automatic_decoder(explicit, expected):
    cmd = ["ffmpeg", *explicit, "-i", "neutral.mkv", "-vf", "scale=-2:720",
           "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-crf", "26", "out.mkv"]
    result, note = apply_cgroup_tune(
        cmd, cgroup_vcpus=4, memory=_memory(), src_width=1920, src_height=1080,
        pix_fmt="yuv420p",
    )
    before = result[:result.index("-i")]
    assert before[before.index("-threads:v") + 1] == str(expected)
    assert result[result.index("-threads") + 1] == "4"
    assert "pools=4:frame-threads=1:rc-lookahead=14" in result
    assert result[result.index("-crf") + 1] == "26"
    assert result[result.index("-vf") + 1] == "scale=-2:720"
    if not explicit:
        assert "decoder_threads=2" in note
