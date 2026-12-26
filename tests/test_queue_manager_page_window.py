"""Paginated manager needs only a bounded window of pending queue entries."""
import pytest

from bot.config import _bot
from bot.utils import queue_utils
from bot.utils.bot_utils import encode_info


@pytest.mark.parametrize("page", [0, 1, 21, 2000])
def test_manager_page_keeps_indices_and_buttons_without_full_pending_snapshot(monkeypatch, page):
    jobs = {(1, i): [f"Neutral {i}.mkv"] for i in range(1001)}
    items = list(jobs.items())
    active = (1, 16)
    inflight = {(1, 3), (1, 19), (1, 99)}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(encode_info, "queue_id", active)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: inflight)
    expected = queue_utils._pending_queue_snapshot(items)
    pages = max(1, (len(expected) + queue_utils._QM_PAGE_SIZE - 1) // queue_utils._QM_PAGE_SIZE)
    actual_page = max(1, min(pages, page))
    start = (actual_page - 1) * queue_utils._QM_PAGE_SIZE
    window = expected[start:start + queue_utils._QM_PAGE_SIZE]

    def no_snapshot(*args, **kwargs):
        pytest.fail("Manager render materialized the full pending snapshot")

    monkeypatch.setattr(queue_utils, "_pending_queue_snapshot", no_snapshot)
    keys = []
    def register(key):
        keys.append(key)
        return f"fixture{key[1]}"

    monkeypatch.setattr(queue_utils, "register_qm_key", register)
    html, buttons = queue_utils.render_queue_manager_page(page, items=items)
    assert f"Page <code>{actual_page}/{pages}</code> · <code>{len(expected)}</code>" in html
    assert keys == [key for _, key, _ in window]
    assert len(buttons[0]) == len(window)
    for index, key, _ in window:
        assert f"<b>#{index}.</b>" in html
        assert f"Neutral {key[1]}.mkv" in html


def test_manager_empty_pending_keeps_empty_page_message(monkeypatch):
    monkeypatch.setattr(_bot, "queue", {(1, 1): ["Active.mkv"]})
    monkeypatch.setattr(encode_info, "queue_id", (1, 1))
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", set)
    text, buttons = queue_utils.render_queue_manager_page(500)
    assert "No pending jobs available" in text
    assert len(buttons) == 1


@pytest.mark.parametrize("pending_count", [0, 1, 4, 5, 6, 10, 11])
@pytest.mark.parametrize("page", [1, 2, 99])
def test_bounded_window_matches_existing_snapshot_for_page_boundaries(monkeypatch, pending_count, page):
    items = [((1, i), [f"Neutral {i}.mkv"]) for i in range(pending_count + 1)]
    monkeypatch.setattr(encode_info, "queue_id", (1, 0))
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", set)
    expected = queue_utils._pending_queue_snapshot(items)
    pages = max(1, (len(expected) + queue_utils._QM_PAGE_SIZE - 1) // queue_utils._QM_PAGE_SIZE)
    actual_page = min(page, pages)
    start = (actual_page - 1) * queue_utils._QM_PAGE_SIZE
    assert queue_utils._pending_queue_page(page, items) == (
        len(expected), actual_page, pages, expected[start:start + queue_utils._QM_PAGE_SIZE],
    )
