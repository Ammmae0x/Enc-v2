"""Known unrelated failures split streaks without weakening already active cooldowns."""
from bot.utils.host_circuit_breaker import FailureAnomalyBrake


def test_public_policy_outcome_breaks_consecutive_systemic_run_across_hosts():
    brake = FailureAnomalyBrake(clock=lambda: 100.0)
    for i in range(4):
        assert not brake.record_failure(f"host{i % 2}.example", "failed")["pause_global"]
    skipped = brake.record_failure("third.example", "forbidden")
    assert not skipped["pause_global"] and not skipped["host_deferred"]
    for i in range(4):
        action = brake.record_failure(f"host{i % 2}.example", "failed")
        assert not action["pause_global"]
    assert action["global_streak"] == 4


def test_distinct_outcome_breaks_host_streak_but_not_active_cooldown():
    brake = FailureAnomalyBrake(clock=lambda: 100.0)
    for _ in range(3):
        assert not brake.record_failure("bad.example", "failed")["host_deferred"]
    brake.record_failure("bad.example", "cookie_required")
    assert not brake.record_failure("bad.example", "failed")["host_deferred"]
    for i in range(3):
        action = brake.record_failure("bad.example", "failed")
        assert action["host_deferred"] is (i == 2)
    assert brake.cooldown("bad.example") == 120.0
    brake.record_failure("bad.example", "forbidden")
    assert brake.cooldown("bad.example") == 120.0
    assert brake.cooldown("healthy.example") == 0.0


def test_host_reset_breaks_global_run_but_does_not_unblock_unrelated_host():
    brake = FailureAnomalyBrake(clock=lambda: 100.0)
    for i in range(7):
        assert not brake.record_failure(f"host{i % 2}.example", "failed")["pause_global"]
    assert brake.cooldown("host0.example") == 120.0
    assert brake.reset("host1.example") is True
    action = brake.record_failure("host1.example", "failed")
    assert action["global_streak"] == 1 and not action["pause_global"]
    assert brake.cooldown("host0.example") == 120.0
