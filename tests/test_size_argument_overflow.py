"""User-entered size bounds must reject overflow through normal validation."""
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils.queue_query import parse_size_bytes
from bot.utils.target_size import parse_target_size_spec
from bot.web import ops


@pytest.mark.parametrize("raw,unit", [("9" * 300, "T"), ("9" * 400, "M"), ("nan", "M"), ("inf", "G")])
def test_queue_filter_rejects_nonfinite_scaled_size(raw, unit):
    with pytest.raises(ValueError, match="finite|too large"):
        parse_size_bytes(raw, unit)


@pytest.mark.parametrize("spec", ["9" * 300 + "G", "9" * 400 + "M"])
def test_target_parser_rejects_nonfinite_scaled_size(spec):
    with pytest.raises(ValueError, match="finite|too large"):
        parse_target_size_spec(spec)


@pytest.mark.parametrize("key", ["min_size_mb", "max_size_mb"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("raw", [1e308, "1e308"])
async def test_bulk_size_overflow_rejected_before_queue_mutation(monkeypatch, key, dry_run, raw):
    qid = (1, 1)
    queue = {qid: ["synthetic.mkv", (1, None), []]}
    meta = {qid: {"size_bytes": 100 * 1048576}}
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    revision = _bot.queue_version
    save = AsyncMock(return_value=True)
    with pytest.raises(ops.APIError, match="finite|too large") as raised:
        await ops.bulk_remove_queue({"dry_run": dry_run, key: raw}, save_fn=save)
    assert raised.value.status == 400
    assert list(queue) == [qid]
    assert meta == {qid: {"size_bytes": 100 * 1048576}}
    assert _bot.queue_version == revision
    save.assert_not_awaited()


def test_valid_sizes_preserve_rounding_and_units():
    assert parse_size_bytes("1.5", "M") == 1572864
    assert parse_size_bytes("2.5", "B") == 2
    assert parse_target_size_spec("1.4G")[0] == round(1.4 * 1024**3)
    assert parse_target_size_spec("500M")[0] == 500 * 1048576
    assert ops._parse_optional_mb_bound({"min": "1.5"}, "min") == 1572864
    assert ops._parse_optional_mb_bound({"min": 0.000002}, "min") == 2
    assert ops._parse_optional_mb_bound({"min": ""}, "min") is None
