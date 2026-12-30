"""Regression: active queue UID index is a cache, not the source of truth."""
from bot.workers.handlers.queue_enqueue_admission import lookup_active_queue_uid


def test_removed_representative_preserves_forced_sibling():
    # An owner forced a duplicate, then the first indexed row completed.
    first, sibling, other = (1, 10), (1, 11), (1, 12)
    queue = {sibling: ["video.mkv"], other: ["other.mkv"]}
    meta = {sibling: {"file_unique_id": "same", "force_dup": True},
            other: {"file_unique_id": "other"}}
    active = {"same": first, "other": other}
    assert lookup_active_queue_uid("same", queue, meta, active) == sibling
    assert active == {"same": sibling, "other": other}
    assert list(queue) == [sibling, other]


def test_partial_index_miss_after_removal_or_restore():
    first, other = (1, 10), (1, 11)
    queue = {first: [], other: []}
    meta = {first: {"file_unique_id": "same"}, other: {"file_unique_id": "other"}}
    active = {"other": other}
    assert lookup_active_queue_uid("same", queue, meta, active) == first
    assert active["same"] == first


def test_stale_ownership_and_orphan_metadata_are_not_duplicates():
    first, other, orphan = (1, 10), (1, 11), (1, 12)
    queue = {first: [], other: []}
    meta = {first: {"file_unique_id": "different"}, other: {},
            orphan: {"file_unique_id": "same"}}
    active = {"same": first}
    assert lookup_active_queue_uid("same", queue, meta, active) is None
    assert "same" not in active
    assert list(queue) == [first, other]


def test_malformed_cached_qid_recovers_without_failure():
    live = (1, 10)
    queue = {live: []}
    meta = {live: {"file_unique_id": "same"}}
    active = {"same": ["invalid", "legacy"]}
    assert lookup_active_queue_uid("same", queue, meta, active) == live
    assert active["same"] == live


def test_verified_hit_does_not_iterate_entire_queue():
    class NoScan(dict):
        def __iter__(self):
            raise AssertionError("valid cache hit must remain O(1)")

    live = (1, 10)
    queue = NoScan({live: []})
    meta = {live: {"file_unique_id": "same"}}
    active = {"same": live}
    assert lookup_active_queue_uid("same", queue, meta, active) == live
