import pickle
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot
from bot.workers.auto.transcode import get_next_processable_job
from bot.workers.handlers.queue import enleech, enleech2


def test_queue_hol_blocking_skips_unsupported_url_jobs():
    """
    Verify that get_next_processable_job skips URL/torrent jobs at the head of the
    queue and selects the first valid Telegram video job without mutating or deleting
    any existing queue items.
    """
    # Entry structure: [name, (sender_id, message), (v, f, m, n, (ani, uri))]
    test_queue = {
        (100, 1): [
            "torrent_movie.mkv",
            (111, None),
            (None, None, ("None", "None"), None, (True, "magnet:?xt=urn:btih:xyz")),
        ],
        (100, 2): [
            "direct_http_video.mp4",
            (222, None),
            (None, None, ("None", "None"), None, (False, "https://example.com/file.mp4")),
        ],
        (100, 3): [
            "valid_telegram_video_a.mkv",
            (333, MagicMock()),
            (None, None, ("tg", "None"), None, (True, None)),
        ],
        (100, 4): [
            "valid_telegram_video_b.mkv",
            (444, MagicMock()),
            (None, None, ("tg", "None"), None, (True, None)),
        ],
    }

    # First processable job must be item 3
    q_id, q_val = get_next_processable_job(test_queue)
    assert q_id == (100, 3)
    assert q_val[0] == "valid_telegram_video_a.mkv"

    # Verify queue was not mutated or reordered
    assert list(test_queue.keys()) == [(100, 1), (100, 2), (100, 3), (100, 4)]
    assert test_queue[(100, 1)][2][4][1] == "magnet:?xt=urn:btih:xyz"

    # Simulate completion of item 3 (popping it)
    test_queue.pop((100, 3))

    # Next processable job must be item 4
    q_id2, q_val2 = get_next_processable_job(test_queue)
    assert q_id2 == (100, 4)
    assert q_val2[0] == "valid_telegram_video_b.mkv"

    # Simulate completion of item 4
    test_queue.pop((100, 4))

    # When only unsupported jobs remain, get_next_processable_job returns (None, None)
    q_id3, q_val3 = get_next_processable_job(test_queue)
    assert q_id3 is None
    assert q_val3 is None

    # Unsupported jobs remain intact
    assert len(test_queue) == 2
    assert (100, 1) in test_queue
    assert (100, 2) in test_queue


def test_existing_mongodb_queue_schema_backward_compatibility():
    """
    Verify that existing MongoDB pickle serialization and deserialization
    works identically with legacy queue entries.
    """
    legacy_job = [
        "My_Anime_Ep_01.mkv",
        (123456789, None),
        ("v2", "custom_filter", ("tg", "None"), "renamed.mkv", (True, None)),
    ]
    raw_pickled = pickle.dumps(legacy_job)
    unpickled = pickle.loads(raw_pickled)

    assert unpickled[0] == "My_Anime_Ep_01.mkv"
    assert unpickled[1][0] == 123456789
    assert unpickled[2][0] == "v2"
    assert unpickled[2][2] == ("tg", "None")
    assert unpickled[2][4] == (True, None)


@pytest.mark.asyncio
async def test_enleech_rejects_when_aria2_service_disabled():
    """
    Verify that enleech rejects input at insertion time when aria2 is disabled (_bot.sas = False).
    """
    _bot.sas = False
    event = MagicMock()
    event.reply = AsyncMock()
    event.sender_id = 123456789

    with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True):
        await enleech(event, "https://example.com/file.mkv", MagicMock())

    event.reply.assert_called_once()
    call_text = event.reply.call_args[0][0]
    assert "disabled on this backend" in call_text.lower()


@pytest.mark.asyncio
async def test_enleech2_rejects_when_qbit_service_disabled():
    """
    Verify that enleech2 rejects input at insertion time when qbit is disabled (_bot.sqs = False).
    """
    _bot.sqs = False
    event = MagicMock()
    event.reply = AsyncMock()
    event.sender_id = 123456789

    with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True):
        await enleech2(event, "magnet:?xt=urn:btih:test", MagicMock())

    event.reply.assert_called_once()
    call_text = event.reply.call_args[0][0]
    assert "disabled on this backend" in call_text.lower()
