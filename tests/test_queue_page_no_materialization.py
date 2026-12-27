"""Read-only paging should not allocate a full queue item snapshot."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import msg_utils, queue_utils
from bot.utils.bot_utils import encode_info


class _StreamingItems:
    def __init__(self, items):
        self.items = items

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        raise AssertionError("Queue item view was materialized into a list")


class _Queue(dict):
    def items(self):
        return _StreamingItems(super().items())


@pytest.fixture
def paging(monkeypatch):
    jobs = _Queue({(1, i): [f"Neutral {i}.mkv"] for i in range(101)})
    active = (1, 3)
    uploads = {(1, 2), (1, 7)}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(encode_info, "queue_id", active)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: uploads)
    monkeypatch.setattr(_bot, "queue_manage_msgs", set())
    monkeypatch.setattr(_bot, "queue_manage_return_pages", {}, raising=False)
    monkeypatch.setattr(queue_utils, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(queue_utils, "extract_callback_identity", lambda q: (1, 1, 8, q.data))
    monkeypatch.setattr(queue_utils, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(msg_utils, "edit_message", AsyncMock())
    return [i for i in range(1, 101) if (1, i) != active and (1, i) not in uploads]


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [1, 3, 999])
async def test_manager_callback_only_retains_requested_window(monkeypatch, paging, page):
    pages = (len(paging) + queue_utils._QM_PAGE_SIZE - 1) // queue_utils._QM_PAGE_SIZE
    actual = min(pages, page)
    seen = []
    monkeypatch.setattr(queue_utils, "register_qm_key", lambda key: seen.append(key[1]) or str(key[1]))
    await queue_utils.handle_queue_manage_callback(None, SimpleNamespace(data=f"qm_p_{page}"))
    assert seen == paging[(actual - 1)*queue_utils._QM_PAGE_SIZE:actual*queue_utils._QM_PAGE_SIZE]
    html = msg_utils.edit_message.await_args.args[1]
    assert f"Page <code>{actual}/{pages}</code> · <code>{len(paging)}</code>" in html


@pytest.mark.asyncio
@pytest.mark.parametrize("action,initial,expected", [("next", 1, 2), ("prev", 1, 10), ("refresh", 4, 4)])
async def test_legacy_status_paging_counts_without_materializing(monkeypatch, paging, action, initial, expected):
    monkeypatch.setattr(queue_utils, "STATUS_LIMIT", 10)
    monkeypatch.setattr(queue_utils, "PAGE_NO", initial)
    monkeypatch.setattr(queue_utils, "PAGES", 1)
    monkeypatch.setattr(queue_utils, "STATUS_START", 1)
    get_page = AsyncMock(return_value=("Queue page", []))
    monkeypatch.setattr(queue_utils, "get_queue_msg", get_page)
    await queue_utils.turn_page(SimpleNamespace(data=f"status {action}"))
    get_page.assert_awaited_once_with(page=expected)
    assert queue_utils.PAGES == (len(paging) + 9) // 10


@pytest.mark.parametrize("keys", [[], [None], [(1, 0)], [None, (1, 0), (1, 1), (1, 2)]])
@pytest.mark.parametrize("active", [None, (1, 0), (1, 1), (1, 8)])
@pytest.mark.parametrize("uploads", [set(), {None, (1, 0), (1, 1), (1, 9)}])
def test_direct_count_matches_snapshot_for_overlapping_exclusions(monkeypatch, keys, active, uploads):
    monkeypatch.setattr(_bot, "queue", dict.fromkeys(keys, ["Neutral.mkv"]))
    monkeypatch.setattr(encode_info, "queue_id", active)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: frozenset(uploads))
    assert queue_utils._pending_queue_count() == len(queue_utils._pending_queue_snapshot())
