"""Unknown numeric measurements must not enter the exception conversion path."""
import math

import pytest

from bot.utils import analytics_utils, history_utils


@pytest.mark.parametrize("module, parse, expected", [
    (history_utils, history_utils._parse_finite_float, None),
    (analytics_utils, analytics_utils.number, 0.0),
])
def test_missing_measurements_bypass_numeric_conversion(monkeypatch, module, parse, expected):
    conversions = []
    original = float

    def counted(value):
        conversions.append(value)
        return original(value)

    monkeypatch.setattr(module, "float", counted, raising=False)
    assert parse(None) == expected
    assert not conversions
    assert parse("2.5") == 2.5
    assert conversions == ["2.5"]


@pytest.mark.parametrize("value, expected", [
    (None, None), ("", None), ("NaN", None), (math.inf, None),
    ("2.5", 2.5), (-3, -3.0), (0, 0.0),
])
def test_numeric_measurements_keep_existing_validity(value, expected):
    assert history_utils._parse_finite_float(value) == expected
    assert analytics_utils.number(value, None) == expected
    assert analytics_utils.number(value, -123) == (-123 if expected is None else expected)


def test_legacy_boolean_semantics_unchanged():
    assert history_utils._parse_finite_float(True) == 1.0
    assert history_utils._reported_float(True) is None
    assert analytics_utils.number(True, None) is None
