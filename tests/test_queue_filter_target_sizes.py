"""Target-size filters match size values, not display-label substrings."""

from bot.utils.queue_query import match_queue_items
from bot.utils.target_size import parse_target_size_spec


def test_target_filter_matches_exact_bytes_and_legacy_labels():
    items = [(idx, [f"clip-{idx}.mkv"]) for idx in range(6)]
    small, small_label = parse_target_size_spec("50M")
    big, big_label = parse_target_size_spec("150M")
    _, telegram_label = parse_target_size_spec("tg2g")
    meta = {
        1: {"target_size_bytes": small, "target_size_label": small_label},
        2: {"target_size_bytes": big, "target_size_label": big_label},
        3: {"target_size_label": small_label},
        4: {"target_size_label": telegram_label},
        5: {"target_size_bytes": str(small)},
    }

    def match(expr):
        return [key for _, key, _ in match_queue_items(items, meta, expr, include_active=True)]

    assert match("target:50M") == [1, 3, 5]
    assert match('target:"50 MiB"') == [1, 3, 5]
    assert match("target:150MB") == [2]
    assert match("target:telegram") == [4]
    assert match("target:any") == [1, 2, 3, 4, 5]
    assert match("target:none") == [0]
