"""The built-in Cairo fallback must agree with tzdata at civil-time transitions."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bot.utils.time_utils import _EgyptRuleTZ, format_finish_clock


@pytest.mark.parametrize("fold", [0, 1])
@pytest.mark.parametrize("month,day,hour", [(4, 24, 0), (10, 29, 23)])
@pytest.mark.parametrize("minute", [0, 30, 59])
def test_cairo_fallback_matches_zoneinfo_for_transition_wall_times(fold, month, day, hour, minute):
    naive = datetime(2026, month, day, hour, minute)
    expected = naive.replace(tzinfo=ZoneInfo("Africa/Cairo"), fold=fold)
    actual = naive.replace(tzinfo=_EgyptRuleTZ(), fold=fold)
    assert actual.utcoffset() == expected.utcoffset()
    assert actual.dst() == expected.dst()
    assert actual.tzname() == expected.tzname()
    assert actual.astimezone(UTC) == expected.astimezone(UTC)


@pytest.mark.parametrize("fold", [0, 1])
def test_finish_clock_with_nonexistent_cairo_wall_time(fold):
    naive = datetime(2026, 4, 24, 0, 30)
    expected = naive.replace(tzinfo=ZoneInfo("Africa/Cairo"), fold=fold)
    actual = naive.replace(tzinfo=_EgyptRuleTZ(), fold=fold)
    assert format_finish_clock(900, now=actual, tz=actual.tzinfo) == format_finish_clock(
        900, now=expected, tz=expected.tzinfo
    )


@pytest.mark.parametrize("transition", [datetime(2026, 4, 23, 22, tzinfo=UTC),
                                       datetime(2026, 10, 29, 21, tzinfo=UTC)])
def test_cairo_fallback_matches_timezone_across_real_utc_instants(transition):
    fallback = _EgyptRuleTZ()
    cairo = ZoneInfo("Africa/Cairo")
    for minutes in range(-120, 121, 5):
        instant = transition + timedelta(minutes=minutes)
        actual = instant.astimezone(fallback)
        expected = instant.astimezone(cairo)
        assert actual.replace(tzinfo=None) == expected.replace(tzinfo=None)
        assert actual.fold == expected.fold
        assert actual.utcoffset() == expected.utcoffset()
        assert actual.astimezone(UTC) == instant


def test_annual_transition_cache_is_bounded_and_shared():
    from bot.utils.time_utils import _egypt_local_transitions

    _egypt_local_transitions.cache_clear()
    try:
        for year in range(2023, 2050):
            instant = datetime(year, 7, 1, 12)
            assert instant.replace(tzinfo=_EgyptRuleTZ()).utcoffset() == timedelta(hours=3)
        before = _egypt_local_transitions.cache_info()
        assert before.currsize == before.maxsize == 16
        assert datetime(2049, 7, 1, 12, tzinfo=_EgyptRuleTZ()).utcoffset() == timedelta(hours=3)
        assert _egypt_local_transitions.cache_info().hits == before.hits + 1
    finally:
        _egypt_local_transitions.cache_clear()
