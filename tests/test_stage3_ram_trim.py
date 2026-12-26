"""Try allocator trimming only before a positive wait, without changing admission."""
from unittest.mock import Mock
import pytest
from bot.utils import telemetry

MIB = 1024 ** 2


@pytest.fixture
def stage3(monkeypatch):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)

    def configure(*readings, trim_result=True):
        memory = Mock(side_effect=[{"pressure_pct": pct, "available_bytes": avail * MIB}
                                   for pct, avail in readings])
        trim = Mock(return_value=trim_result)
        monkeypatch.setattr(telemetry, "read_container_memory", memory)
        monkeypatch.setattr(telemetry, "_try_malloc_trim", trim)
        return memory, trim

    return configure


async def test_stage3_trim_can_recover_without_sleep(stage3):
    memory, trim = stage3((73.7, 250), (64.0, 340), trim_result=False)
    assert await telemetry.wait_for_stage3_ram_gate("test", max_wait_s=1)
    trim.assert_called_once_with()
    assert memory.call_count == 2
    assert all(call.kwargs == {"require_explicit_limit": True} for call in memory.call_args_list)


@pytest.mark.parametrize("pct,avail", [(70.0, 400), (65.0, 255), (96.0, 40)])
async def test_trim_success_does_not_grant_unmeasured_headroom(stage3, monkeypatch, pct, avail):
    memory, trim = stage3((pct, avail), (pct, avail), (pct, avail))
    # Advance only the gate's clock, without real sleeping or stage work.
    clock = iter([0.0, 0.0, 0.0, 1.0])

    class Clock:
        monotonic = staticmethod(lambda: next(clock))

    monkeypatch.setattr(telemetry, "time", Clock)
    assert not await telemetry.wait_for_stage3_ram_gate("test", max_wait_s=1, poll_s=0)
    trim.assert_called_once_with()
    assert memory.call_count == 3


@pytest.mark.parametrize("pct,avail,wait,expected", [(64, 350, 20, True), (85, 120, 0, False)])
async def test_no_trim_on_healthy_or_zero_wait_gate(stage3, pct, avail, wait, expected):
    memory, trim = stage3((pct, avail))
    assert await telemetry.wait_for_stage3_ram_gate("test", max_wait_s=wait) is expected
    trim.assert_not_called()
    assert memory.call_count == 1


async def test_stage3_deferral_logs_aggregate_memory_breakdown(monkeypatch, caplog):
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {
        "pressure_pct": 73.7, "available_bytes": 250 * MIB,
        "stat": {"anon": 420 * MIB, "file": 290 * MIB,
                 "inactive_file": 200 * MIB, "shmem": 4 * MIB},
    })
    assert not await telemetry.wait_for_stage3_ram_gate("test", max_wait_s=0)
    assert "anon=420.0MiB file=290.0MiB inactive_file=200.0MiB shmem=4.0MiB" in caplog.text
