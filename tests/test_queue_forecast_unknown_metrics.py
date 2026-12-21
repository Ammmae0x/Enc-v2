import pytest

from bot.utils.queue_intel import forecast


@pytest.mark.parametrize(
    "records",
    [None, [{"input_bytes": None, "media_seconds": "N/A"}], [None, {"input_bytes": float("nan")}]],
)
def test_queue_forecast_can_fall_back_when_measurements_are_unknown(records):
    result = forecast(
        [
            {"name": "Unknown", "size_bytes": "N/A", "media_seconds": None},
            {"name": "Known", "size_bytes": 200_000_000, "media_seconds": 100},
        ],
        records, detail=True,
    )
    assert "Download 0.80 GB" in result
    assert "Incomplete metadata: 1 · fallback estimates" in result
    assert "Longest estimates" in result


def test_queue_forecast_uses_valid_numeric_history_and_queue_values():
    result = forecast(
        [
            {"name": "Duration only", "media_seconds": "100"},
            {"name": "Known", "size_bytes": "100000000", "media_seconds": 50},
        ],
        [
            {"input_bytes": None, "media_seconds": 100},
            {"input_bytes": "200000000", "media_seconds": "100", "output_bytes": "100000000"},
        ],
        detail=True,
    )
    assert "Download 0.30 GB · Output 0.15 GB" in result
    assert "Incomplete metadata: 1 · historical estimates" in result


def test_queue_plan_does_not_measure_encoding_from_stream_copies():
    rows = [{"name": "new-encode.mkv", "size_bytes": 1_000_000, "media_seconds": 120}]
    history = [{"media_seconds": 120, "encode_seconds": 240}]
    history += [{"media_seconds": 120, "encode_seconds": 1, "remuxed": True}] * 8
    result = forecast(rows, history, detail=True)
    assert "new-encode.mkv · 1 MB · 4.0 min" in result


def test_queue_forecast_accounts_for_a_closed_encoding_window(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from bot.utils import queue_intel

    cairo = timezone(timedelta(hours=2), "EET")
    now = datetime(2026, 12, 21, 12, 0, tzinfo=cairo)

    class FixedClock(datetime):
        @classmethod
        def now(cls, local_tz):
            return now.astimezone(local_tz)

    monkeypatch.setattr(queue_intel, "datetime", FixedClock)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: cairo)
    rows = [{"media_seconds": 60, "size_bytes": 1000}]
    state = SimpleNamespace(encode_window={"start": "19:00", "end": "21:00"})
    assert "ETA 2026-12-21 19:01 EET" in forecast(rows, [], state)
    rows[0]["media_seconds"] = 3 * 3600 + 60
    assert "ETA 2026-12-22 20:01 EET" in forecast(rows, [], state)
