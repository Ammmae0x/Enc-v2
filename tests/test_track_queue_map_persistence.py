"""Track selections belong to the queue transaction for that specific job."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.utils.track_utils import peek_effective_job_map
from bot.workers.handlers import media_streams, media_tools, queue


@pytest.mark.asyncio
@pytest.mark.parametrize(("existing", "save_ok"), [(False, True), (True, True), (False, False)])
async def test_tracks_queue_saves_map_or_keeps_an_existing_job_unchanged(monkeypatch, existing, save_ok):
    owner = int(conf.OWNER.split()[0])
    qid = (owner, 701)
    media = NS(
        id=qid[1], chat=NS(id=owner), from_user=NS(id=owner), document=None,
        video=NS(file_name="scene.mkv", file_unique_id="test-tracks-queue",
                 duration=10, file_size=1000, height=720),
        reply=AsyncMock(),
    )
    previous_map = ["-map", "0:3"]
    if existing:
        _bot.queue[qid] = ["scene.mkv", (owner, None), (None, None, ("tg", "None"), None, (True, None))]
        _bot.queue_meta[qid] = {"map_args": list(previous_map)}
        _bot.job_map_overrides[qid] = previous_map

    session = {
        "owner_id": owner, "has_telegram_media": True, "reply_msg_info": qid,
        "streams": [{"index": 0, "type": "video", "selected": True}],
    }
    written = []

    async def save():
        written.append({key: dict(meta) for key, meta in _bot.queue_meta.items()})
        return save_ok

    monkeypatch.setattr(queue, "save2db", save)
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    monkeypatch.setattr(queue, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(queue, "edit_message", AsyncMock())
    monkeypatch.setattr(queue.tg_gate, "send_status_message", AsyncMock(return_value=None))
    monkeypatch.setattr(media_tools, "get_track_session", lambda *_: session)
    monkeypatch.setattr(media_tools, "pop_track_session", lambda *_a, **_kw: session)
    monkeypatch.setattr(media_tools, "cleanup_track_session_async", AsyncMock())
    monkeypatch.setattr(media_tools, "_resolve_pyro_message", AsyncMock(return_value=media))
    monkeypatch.setattr(media_tools, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(media_tools, "edit_message", AsyncMock())
    query = NS(from_user=NS(id=owner), message=NS(chat=NS(id=owner), id=5), data="trk_q_demo")

    await media_streams.tracks_callback(None, query)

    if existing:
        assert written == []
        assert _bot.job_map_overrides[qid] is previous_map
        assert peek_effective_job_map(qid) == previous_map

        # A deliberate Force Enqueue should carry the new selection to the new
        # job, not overwrite the selection of the existing queued instance.
        token = next(reversed(queue._DUP_FORCE_TOKENS))
        query.data = f"dupf_{token}"
        await queue.dup_force_callback(NS(get_messages=AsyncMock(return_value=media)), query)
        duplicate_id, = set(_bot.queue) - {qid}
        assert written[0][duplicate_id]["map_args"] == ["-map", "0:0"]
        assert peek_effective_job_map(qid) == previous_map
    else:
        assert written[0][qid]["map_args"] == ["-map", "0:0"]
        if not save_ok:
            assert qid not in _bot.queue and qid not in _bot.queue_meta
            assert peek_effective_job_map(qid) is None
        else:
            _bot.job_map_overrides.clear()  # simulate the transient map being lost on restart
            assert peek_effective_job_map(qid) == ["-map", "0:0"]
