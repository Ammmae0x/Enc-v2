"""Sprint 2 queue scheduling, cached delivery, and operator controls."""

import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import bot_id
from bot.config import _bot, conf
from bot.utils import autorule_utils as ar
from bot.utils import history_utils as hist
from bot.utils import queue_query
from bot.utils.bot_commands import COMMAND_SPECS
from bot.workers.auto import schedule, transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import automation, e_callbacks, queue, settings, stuff
from bot.workers.uploaders import coordinator

OWNER = int(conf.OWNER.split()[0])
JOB = ["example.mkv", (OWNER, None), ("v1", "norm", ("tg", "None"), None, (False, None))]


def test_retry_scope_and_stagger(monkeypatch):
    now = time.time()
    first, second, other = (1, 1), (1, 2), (2, 1)
    _bot.queue.update({first: JOB, second: JOB, other: JOB})
    assert transcode.defer_retry(first, "lookup timeout", scope="source_chat:1", now=now)
    assert transcode.get_next_processable_job(_bot.queue)[0] == other
    assert transcode.get_next_retry_wake_seconds(_bot.queue) > 0
    expiry = _bot.queue_meta[first]["retry"]["eligible_at"]
    monkeypatch.setattr(transcode.time, "time", lambda: expiry + 1)
    assert transcode.get_next_processable_job(_bot.queue)[0] == first
    transcode._stagger_retry_scope(first)
    assert transcode.get_next_processable_job(_bot.queue)[0] == other
    transcode.skip(first, force=True, touch_ejob=False)
    assert first not in _bot.queue_meta


@pytest.mark.asyncio
async def test_lookup_exhaustion_moves_job_to_failed(monkeypatch):
    key = (-1001, 9)
    _bot.queue[key] = JOB
    _bot.queue_meta[key] = {"retry": {"attempts": transcode.MAX_JOB_RETRIES - 1, "eligible_at": 0}}
    monkeypatch.setattr(transcode.tg_gate, "execute", AsyncMock(side_effect=ConnectionError))
    monkeypatch.setattr(transcode, "save2db", AsyncMock())
    monkeypatch.setattr(transcode.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(transcode, "get_var", lambda _: False)
    dead = []
    monkeypatch.setattr(transcode, "_record_failed_job", lambda *args, **kwargs: dead.append(args[0]))
    await transcode.thing()
    assert dead == [key]
    assert key not in _bot.queue_meta and key not in _bot.queue


@pytest.mark.asyncio
async def test_prefetch_ignores_deferred_candidate(monkeypatch):
    active, blocked, ready = (1, 1), (2, 1), (3, 1)
    _bot.queue.update({active: JOB, blocked: JOB, ready: JOB})
    transcode.defer_retry(blocked, "timeout")
    lookup = AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="file", file_size=100)))
    monkeypatch.setattr(dl_helpers.tg_gate, "execute", lookup)
    monkeypatch.setattr(dl_helpers.prefetch_manager, "has_disk_budget", lambda *a, **kw: True)
    download = AsyncMock()
    monkeypatch.setattr(dl_helpers, "download2", download)
    await dl_helpers.cache_dl(active_queue_id=active)
    assert download.await_args.kwargs["target_qid"] == ready
    assert lookup.await_args.args[1:3] == ready


def test_variant_settings_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setattr(_bot, "reuse_exact_variant", False, raising=False)
    assert settings.snapshot_runtime_settings()["reuse_exact_variant"] is False
    path = str(tmp_path / "settings.json")
    settings.update_runtime_setting("reuse_exact_variant", True, persist=True, settings_path=path)
    _bot.reuse_exact_variant = False
    settings.init_settings_on_startup(path)
    assert settings.snapshot_runtime_settings()["reuse_exact_variant"] is True


@pytest.mark.asyncio
async def test_variant_receipt_and_cached_send(monkeypatch):
    fp = hist.compute_recipe_fingerprint({"codec": "hevc", "audio": "opus"})
    assert fp == hist.compute_recipe_fingerprint({"audio": "opus", "codec": "hevc"})
    output = SimpleNamespace(id=3, video=SimpleNamespace(file_id="file"))
    result = coordinator.UploadResult("telegram", True, message=output)
    receipt = coordinator.make_delivery_receipt(fp, result, 4, saved_bytes=1024, encode_sec=10)
    await hist.record_encode_history(name="out", input_bytes=1024, output_bytes=512,
                                     elapsed_s=10, file_unique_id="uid", delivery_receipt=receipt)
    assert hist.lookup_exact_variant_receipt("uid", fp, bot_id=int(bot_id)) == receipt
    assert hist.lookup_exact_variant_receipt("uid", fp, bot_id=int(bot_id) + 1) is None
    assert hist.lookup_exact_variant_receipt("uid", "mismatch") is None
    result.part_count = 2
    assert coordinator.make_delivery_receipt(fp, result, 4, saved_bytes=1024, encode_sec=10) is None
    send = AsyncMock(return_value=output)
    monkeypatch.setattr(transcode.tg_gate, "execute", send)
    msg = SimpleNamespace(id=1, chat=SimpleNamespace(id=4))
    assert await coordinator.deliver_cached_variant(msg, 4, receipt, sender_id=OWNER, spoiler=True) == output
    assert send.await_args.kwargs["has_spoiler"] is True
    send.side_effect = ConnectionError
    assert await coordinator.deliver_cached_variant(msg, 4, receipt, sender_id=OWNER, spoiler=False) is None


def test_rule_impact_counts_unknown():
    new = ar.parse_autorule_spec("height>=1080 -> preset=hevc")
    rows = [{"filename": "first", "height": 1080}, {"filename": "unknown"}, {"filename": "sd", "height": 480}]
    impact = ar.preview_autorule_impact([new], [], rows)
    assert impact["field_counts"] == {"preset": 1}
    assert len(impact["changed_items"]) == impact["needs_probe_count"] == impact["unchanged_count"] == 1


def button_data(button):
    if isinstance(button, dict):
        return button.get("data") or button.get("callback_data")
    from bot.utils.ui_utils import get_button_data

    value = get_button_data(button)
    return value.decode() if isinstance(value, bytes) else value


def query(data, actor=OWNER):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=actor),
                           message=SimpleNamespace(id=1, chat=SimpleNamespace(id=1)))


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_preview_requires_owner_and_current_revision(monkeypatch, stale):
    from bot.utils import callback_protocol, msg_utils

    reply, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(automation, "reply_message", reply)
    monkeypatch.setattr(callback_protocol, "safe_callback_answer", answer)
    monkeypatch.setattr(msg_utils, "edit_message", AsyncMock())
    await automation.autorule_cmd(SimpleNamespace(sender_id=OWNER), "preview size>1G -> pri=high")
    assert ar.load_autorules() == []
    data = button_data(reply.await_args.kwargs["buttons"][0][0])
    await automation.autorule_preview_callback(None, query(data, OWNER + 1))
    assert ar.load_autorules() == []
    if stale:
        ar.add_autorule("size>2G -> pri=low")
    await automation.autorule_preview_callback(None, query(data))
    assert len(ar.load_autorules()) == 1
    assert ar.load_autorules()[0]["actions"]["pri"] == ("low" if stale else "high")


def test_runway_window_and_coverage():
    jobs = [{"size_bytes": 1024, "media_seconds": 3600, "preset": "test"}] * 50
    records = [{"media_seconds": 3600, "encode_seconds": 3600, "preset": "test"}]
    now = datetime(2026, 1, 1, tzinfo=UTC)
    common = {"throughput_stats": {}, "history_entries": records, "now": now}
    full = hist.compute_queue_runway(jobs, window_cfg=None, **common)
    limited = hist.compute_queue_runway(jobs, window_cfg={"start": "08:00", "end": "10:00"}, **common)
    assert full["typical_12h"] > full["pessimistic_12h"]
    assert full["typical_48h"] > limited["typical_48h"]
    assert limited["bottleneck_stage"] == "window"
    assert full["bottleneck_stage"] == "encode"
    assert full["sample_coverage"] == "low"


@pytest.mark.asyncio
async def test_health_runway_and_digest(monkeypatch):
    _bot.queue[(1, 1)] = JOB
    reply = AsyncMock()
    monkeypatch.setattr(stuff, "reply_message", reply)
    await stuff.health_cmd(SimpleNamespace(sender_id=OWNER), "runway", None)
    assert "48-hour queue runway" in reply.await_args.args[1]
    assert "Runway:" in schedule.build_daily_digest_html()


@pytest.mark.asyncio
async def test_saved_view_bulk_is_snapshot_bound(monkeypatch, tmp_path):
    monkeypatch.setattr(queue_query, "QUEUE_VIEWS_FILE", str(tmp_path / "views.json"))
    reply, edit, answer = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(queue, "reply_message", reply)
    monkeypatch.setattr(queue, "edit_message", edit)
    monkeypatch.setattr(queue, "safe_callback_answer", answer)
    monkeypatch.setattr(queue, "save2db", AsyncMock())
    event = SimpleNamespace(sender_id=OWNER)
    head, reviewed, newcomer = (1, 1), (1, 2), (1, 3)
    _bot.queue.update({head: JOB, reviewed: JOB})
    await queue.qfilter_cmd(event, "save large example")
    assert queue_query.list_queue_views() == {"large": "example"}
    await queue.qfilter_cmd(event, "views")
    assert button_data(reply.await_args.kwargs["buttons"][0][0]) == "qv_open_large"
    await queue.saved_queue_view_callback(None, query("qv_open_large"))
    removal = button_data(edit.await_args.kwargs["buttons"][0][1])
    _bot.queue[newcomer] = JOB
    await queue.saved_queue_view_callback(None, query(removal, OWNER + 1))
    assert reviewed in _bot.queue
    await queue.saved_queue_view_callback(None, query(removal))
    assert set(_bot.queue) == {head, newcomer}
    await queue.qfilter_cmd(event, "delview large")
    assert queue_query.list_queue_views() == {}


@pytest.mark.parametrize("data", ["ar_apply_deadbeef", "ar_cancel_deadbeef", "qv_open_saved", "qv_top_deadbeef", "qv_del_deadbeef"])
def test_callback_routing_and_size(data):
    assert 91 <= len(COMMAND_SPECS) <= 100
    assert len(data.encode()) <= 64
    assert e_callbacks._resolve_callback_handler(data) is not None


@pytest.mark.asyncio
async def test_queue_cached_delivery_retires_without_downloading(monkeypatch):
    from unittest.mock import Mock

    key = (4, 1)
    _bot.queue[key] = JOB
    _bot.queue_meta[key] = {"file_unique_id": "source"}
    msg = SimpleNamespace(id=1, chat=SimpleNamespace(id=4), media=True,
                          video=SimpleNamespace(file_unique_id="source"), empty=False)
    monkeypatch.setattr(_bot, "reuse_exact_variant", True)
    monkeypatch.setattr(transcode, "exact_variant_recipe", lambda *args: "recipe")
    monkeypatch.setattr(transcode.tg_gate, "execute", AsyncMock(return_value=msg))
    monkeypatch.setattr(transcode.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(transcode, "get_var", lambda _: False)
    monkeypatch.setattr(transcode, "_maybe_send_run_recap", AsyncMock())
    monkeypatch.setattr(transcode, "save2db", AsyncMock(return_value=True))
    download = Mock()
    monkeypatch.setattr(transcode, "downloader", download)
    receipt = {"recipe_fp": "recipe", "is_split": False, "bot_id": bot_id}
    await hist.record_encode_history(name="out", input_bytes=2048, output_bytes=1024, elapsed_s=15,
                                     file_unique_id="source", delivery_receipt=receipt)
    send = AsyncMock(return_value=msg)
    monkeypatch.setattr(coordinator, "deliver_cached_variant", send)

    await transcode.thing()

    send.assert_awaited_once()
    download.assert_not_called()
    assert key not in _bot.queue
    assert _bot.reused_variants == 1


@pytest.mark.asyncio
async def test_send_only_cooldown_does_not_pause_queue_worker(monkeypatch):
    from bot.startup import after

    _bot.queue[(1, 1)] = JOB
    gate = transcode.tg_gate
    await gate.record_flood_wait(600, method="messages.SendMessage")
    assert gate.get_flood_wait_remaining(method="send") > 0

    async def process():
        _bot.shutting_down = True

    worker = AsyncMock(side_effect=process)
    monkeypatch.setattr(after, "thing", worker)
    await after.something()
    worker.assert_awaited_once()


def test_static_recipe_is_stable_and_rejects_post_probe_uncertainty(monkeypatch):
    from bot.utils import watermark_utils

    key = (4, 1)
    monkeypatch.setattr(_bot, "reuse_exact_variant", True)
    monkeypatch.setattr(conf, "UPLOAD_TARGETS", ["telegram"])
    monkeypatch.setattr(conf, "FCHANNEL", None)
    monkeypatch.setattr(transcode.ejob, "jobs", lambda: 1)
    monkeypatch.setattr(watermark_utils, "load_watermark_config", lambda: {"enabled": False})
    _bot.queue_meta[key] = {"file_unique_id": "source"}
    message = SimpleNamespace(video=SimpleNamespace(file_unique_id="source"))
    command = 'ffmpeg -i "{}" -c:v libx265 "{}"'
    fingerprint = transcode.exact_variant_recipe(key, JOB, command, None, message)
    assert fingerprint and len(fingerprint) == 16
    assert fingerprint != transcode.exact_variant_recipe(key, JOB, command.replace("libx265", "libx264"), None, message)
    monkeypatch.setattr(_bot, "studio_loudness_profile", "voice", raising=False)
    assert transcode.exact_variant_recipe(key, JOB, command, None, message) is None
    monkeypatch.setattr(_bot, "studio_loudness_profile", "passthrough", raising=False)
    assert transcode.exact_variant_recipe(key, JOB, command, None, message) == fingerprint
    ar.add_autorule("height>=1080 -> preset=hevc")
    assert transcode.exact_variant_recipe(key, JOB, command, None, message) is None
