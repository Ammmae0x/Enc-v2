"""Telegram should say 100% only after a transfer actually reaches its total."""

import pytest

from bot.utils.ui_utils import render_transfer_card


@pytest.mark.parametrize(("pct", "visible"), [(99.96, "99.9%"), (100.0, "100.0%"), (101.0, "100.0%"), (None, "N/A")])
def test_telegram_transfer_percentage_does_not_round_to_finished_early(pct, visible):
    card = render_transfer_card(
        title="Downloading", pct=pct, current_str="50 MiB", total_str="50 MiB",
        speed_str="5 MiB", eta_base="0:01",
    )
    assert f" {visible}</code></pre>" in card
