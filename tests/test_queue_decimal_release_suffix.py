import pytest

from bot.utils.queue_utils import natural_episode_sort_key, parse_tagged_episode
from bot.workers.handlers.queue_bulk import _series_sort_key


@pytest.mark.parametrize("sort_key", [natural_episode_sort_key, _series_sort_key])
def test_queue_sort_keeps_bare_fractional_episode_before_episode_13(sort_key):
    files = [
        "Show - 12.mkv",
        "[Group] Show - 12.25 [1080p] (v2).mkv",
        "Show - 12.5.mkv",
        "Show - 13.mkv",
    ]
    assert sorted(reversed(files), key=sort_key) == files


def test_dashed_decimal_is_not_inferred_when_the_parser_did_not_find_an_episode():
    assert parse_tagged_episode("Show - 5.1 [DTS].mkv", parsed_episode=None) is None
    assert parse_tagged_episode("Show - 5.1 Surround.mkv", parsed_episode="5") is None
