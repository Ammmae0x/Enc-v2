import pytest

from bot.workers.handlers.queue_bulk import _series_sort_key


@pytest.mark.parametrize("digits", [("12", "12.25", "12.5", "13"), ("١٢", "١٢.٢٥", "١٢.٥", "١٣")])
def test_telegram_series_sort_uses_complete_explicit_episode_tags(digits):
    files = [
        f"Show S01E{digits[0]}.mkv",
        f"[Group] Show S01E{digits[1]} [1080p].mkv",
        f"Show S01E{digits[2]}.mkv",
        f"Show S01E{digits[3]}.mkv",
        "Show S02E01.mkv",
    ]
    assert sorted(reversed(files), key=_series_sort_key) == files
    assert {_series_sort_key(name)[0] for name in files} == {"show"}


def test_fractional_episode_tags_do_not_absorb_numbers_in_the_series_title():
    assert _series_sort_key("Show 2 S01E12.5.mkv")[0] == "show 2"
