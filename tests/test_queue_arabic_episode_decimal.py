"""Arabic releases can use the Arabic decimal separator in episode numbers."""

from bot.utils.queue_utils import natural_episode_sort_key
from bot.workers.handlers.queue_bulk import _series_sort_key


def test_queue_order_recognizes_arabic_decimal_separator():
    releases = [f"Show S01E{ep}.mkv" for ep in ("١٢", "١٢٫٠٢", "١٢٫١", "١٢٫٢٥", "١٢٫٥", "١٣")]
    assert sorted(reversed(releases), key=natural_episode_sort_key) == releases
    assert sorted(reversed(releases), key=_series_sort_key) == releases
