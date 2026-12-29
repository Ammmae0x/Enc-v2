"""Dashboard counts should not materialize copies of the held quarantine ledger."""
import pytest

from bot.config import _bot
from bot.utils import quarantine_utils
from bot.web import api, ops


@pytest.mark.parametrize("size,divisor", [(0, 1), (1331, 2), (10000, 1), (10000, 10)])
def test_held_count_matches_existing_rows_without_materializing(monkeypatch, size, divisor):
    rows = {str(i): {"held": i % divisor == 0, "count": 3} for i in range(size)}
    monkeypatch.setattr(_bot, "quarantine", rows)
    expected = len(quarantine_utils.held_rows())

    def unexpected_projection():
        pytest.fail("count-only read must not build a separate dictionary")

    monkeypatch.setattr(quarantine_utils, "held_rows", unexpected_projection)
    assert quarantine_utils.held_count() == expected
    assert _bot.quarantine is rows
    assert len(rows) == size


def test_dashboard_counts_do_not_project_entire_quarantine(monkeypatch):
    rows = {"held": {"held": True, "count": 3}, "pending": {"held": False, "count": 1}}
    monkeypatch.setattr(_bot, "quarantine", rows)

    def unexpected_projection():
        pytest.fail("dashboard telemetry must not retain a full held-row projection")

    monkeypatch.setattr(quarantine_utils, "held_rows", unexpected_projection)
    assert api.overview()["quarantine_count"] == 1
    assert ops.ops_snapshot()["quarantine_count"] == 1
