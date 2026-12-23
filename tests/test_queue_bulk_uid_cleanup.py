"""Bulk removals should scan the active UID index once, not once per job."""
from unittest.mock import Mock, call

from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import queue


class CountingIndex(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scans = 0

    def items(self):
        self.scans += 1
        return super().items()


def test_bulk_removal_scans_once_and_preserves_unrelated_uids(monkeypatch):
    keys = [(1, i) for i in range(925)]
    protected, removed = keys[0], keys[1:]
    index = CountingIndex({str(key): key for key in keys})
    index["another-alias"] = removed[-1]
    index["legacy-unhashable"] = ["unknown"]
    monkeypatch.setattr(queue, "_active_queue_uids", index)
    cancel = Mock()
    monkeypatch.setattr(dl_helpers, "cancel_prefetch", cancel)
    queue._finish_removals(removed)
    assert index == {str(protected): protected, "legacy-unhashable": ["unknown"]}
    assert index.scans == 1
    assert cancel.call_args_list == [call(target_qid=key) for key in removed]


def test_empty_and_single_removal_keep_existing_behaviour(monkeypatch):
    index = CountingIndex({"x": (1, 1), "alias": (1, 1), "other": (1, 2)})
    monkeypatch.setattr(queue, "_active_queue_uids", index)
    cancel = Mock()
    monkeypatch.setattr(dl_helpers, "cancel_prefetch", cancel)
    queue._finish_removals([])
    assert index.scans == 0
    cancel.assert_not_called()
    queue._finish_removals([(1, 1)])
    assert index == {"other": (1, 2)}
    assert index.scans == 1
    cancel.assert_called_once_with(target_qid=(1, 1))
