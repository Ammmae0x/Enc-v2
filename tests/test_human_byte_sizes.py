"""Telegram byte labels should use one B and advance at unit boundaries."""

import pytest

from bot.utils.bot_utils import hbs


@pytest.mark.parametrize(("size", "expected"), [
    (0, ""), (1, "1 B"), (1023, "1023 B"),
    (1024, "1.0 KB"), (1024 ** 2, "1.0 MB"),
    (-1024, "-1.0 KB"), (float("inf"), ""), (float("nan"), ""),
])
def test_human_readable_byte_units(size, expected):
    assert hbs(size) == expected
