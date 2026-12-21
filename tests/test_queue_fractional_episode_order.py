import pytest

from bot.utils.queue_utils import natural_episode_sort_key
from bot.workers.handlers.queue_bulk import _natural_tokens


@pytest.mark.parametrize(
    "episodes",
    [("12", "12.02", "12.1", "12.25", "12.5", "13"), ("١٢", "١٢.٢٥", "١٢.٥", "١٣")],
)
def test_natural_queue_order_treats_fractional_episodes_as_numbers(episodes):
    files = [f"Show S01E{episode}.mkv" for episode in episodes]
    assert sorted(reversed(files), key=natural_episode_sort_key) == files


def test_telegram_series_sort_treats_superscripts_as_text():
    key = _natural_tokens("2²3.mkv")
    assert key[:3] == ((0, 2, ""), (1, 0, "²"), (0, 3, ""))
