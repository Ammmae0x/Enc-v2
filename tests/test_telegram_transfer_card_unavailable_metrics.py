"""A newly started transfer should not render blank values or a lone speed unit."""

import pytest

from bot.utils.bot_utils import hbs
from bot.utils.ui_utils import render_transfer_card


@pytest.mark.parametrize("speed", [hbs(0), "-", "N/A"])
def test_transfer_card_shows_zero_transferred_and_distinguishes_unknown_metrics(speed):
    card = render_transfer_card(
        title="Downloading", pct=None,
        current_str=hbs(0), total_str=hbs(0), speed_str=speed, eta_base="N/A",
    )
    assert "<code>0 B / Unknown</code>" in card
    assert "<b>⚡ Speed:</b> <code>N/A</code>" in card


def test_transfer_card_keeps_measured_speed_and_zero_remaining():
    card = render_transfer_card(
        title="Uploading", pct=100.0, current_str="5 MB", total_str="5 MB",
        speed_str="2 MB", eta_base="00:00:00", remaining_str=hbs(0),
    )
    assert "<code>2 MB/s</code>" in card
    assert "<b>🗂 Remains:</b> <code>0 B</code>" in card
