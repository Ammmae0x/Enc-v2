"""Regression tests for forensic audit Phase 1 (F-01, F-02, F-09..F-12, F-23, F-26)."""

from __future__ import annotations

import asyncio
import base64
import io
import pickle
import threading
import types
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from bot.config import _bot
from bot.utils import (
    backup_utils,
    db_utils,
    history_utils,
    quarantine_utils,
    queue_intel,
    sqlite_state,
    time_utils,
    web_subs,
)
from bot.workers.auto import job_control, pipeline, schedule, transcode_retry
from bot.workers.uploaders import coordinator


class _LegacyStr(str):
    pass


async def test_f01_save2db2_shielded_mongo_prevents_stale_overwrite(monkeypatch):
    gate = threading.Event()
    entered = threading.Event()
    writes = []

    class FakeColl:
        def update_one(self, flt, upd, upsert=True):
            val = pickle.loads(upd["$set"]["history"])
            if val.get("v") == 1:
                entered.set()
                gate.wait(timeout=2.0)
            writes.append(val)

    monkeypatch.setattr(db_utils, "database", "mongodb://stub")
    monkeypatch.setattr(db_utils, "filterdb", FakeColl())
    db_utils._pending_write_data.clear()
    db_utils._db_written_seq.clear()

    t1 = asyncio.create_task(db_utils.save2db2({"v": 1}, "history"))
    await asyncio.to_thread(entered.wait, 2.0)
    t1.cancel()
    t2 = asyncio.create_task(db_utils.save2db2({"v": 2}, "history"))
    await asyncio.sleep(0.05)
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert await t2 is True
    assert writes == [{"v": 1}, {"v": 2}]


async def test_f01_history_rolls_back_on_false_or_error(monkeypatch):
    _bot.encode_history = {
        "total_jobs": 1,
        "total_input_bytes": 100,
        "total_output_bytes": 50,
        "total_elapsed_s": 1.0,
        "records": [{"name": "a.mkv", "input_bytes": 100, "output_bytes": 50, "timestamp": 1.0}],
    }

    async def ret_false(data, key, **_kw):
        return False

    monkeypatch.setattr(history_utils, "save2db2", ret_false)
    await history_utils.record_encode_history(name="b.mkv", input_bytes=200, output_bytes=100, elapsed_s=2.0)
    assert _bot.encode_history["total_jobs"] == 1
    assert len(_bot.encode_history["records"]) == 1

    await history_utils.clear_encode_history()
    assert _bot.encode_history["total_jobs"] == 1

    async def boom(data, key, **_kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(history_utils, "save2db2", boom)
    await history_utils.record_encode_history(name="c.mkv", input_bytes=200, output_bytes=100, elapsed_s=2.0)
    assert _bot.encode_history["total_jobs"] == 1


def test_f02_history_bson_budget_and_receipt_caption_cap(monkeypatch):
    # Caption truncated in receipt
    msg = types.SimpleNamespace(id=42, video=types.SimpleNamespace(file_id="fid"), has_protected_content=False)
    res = types.SimpleNamespace(success=True, part_count=1, message=msg)
    rec = coordinator.make_delivery_receipt("fp1", res, 1, saved_bytes=10, encode_sec=1.0, caption="X" * 1000)
    assert len(rec["caption"]) == 256

    # Trimmer bounds oversized history safely below 10 MiB
    seen = {
        f"AQAD{i:06d}": {
            "name": f"ep{i}.mkv",
            "ts": float(i),
            "size": 100,
            "variants": {
                f"fp{v}": {"recipe_fp": f"fp{v}", "caption": "A" * 900, "tg_file_id": f"F{i}_{v}_" + "z" * 60}
                for v in range(4)
            },
        }
        for i in range(5000)
    }
    records = [{"name": f"r{i}_" + "n" * 80, "input_bytes": 1000 + i, "output_bytes": 500, "timestamp": float(i)} for i in range(10000)]
    trimmed = db_utils._trim_history_for_mongo({"records": records, "seen_unique_ids": seen})
    assert len(db_utils._pickle_fields({"history": trimmed})["history"]) <= db_utils._MAX_MONGO_HISTORY_BYTES

    # ensure_history_dict trims records when MAX_HISTORY_RECORDS lowered
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 200)
    _bot.encode_history = {"records": [{"name": str(i)} for i in range(300)]}
    assert len(history_utils.ensure_history_dict()["records"]) == 200


async def test_f09_record_failure_flushes_mongo_mirrors(tmp_path, monkeypatch):
    monkeypatch.setattr(db_utils, "database", "mongodb://stub")
    monkeypatch.setattr(quarantine_utils, "STORE", tmp_path / ".quarantine.json")
    from bot.utils import local_db_utils
    from bot.workers.auto import transcode as tc

    monkeypatch.setattr(local_db_utils, "_unhydrated_mongo_keys", set())
    monkeypatch.setattr(local_db_utils, "_unhydrated_mongo_stores", set())
    monkeypatch.setattr(tc, "FAILED_JOBS_FILE", str(tmp_path / ".failed_jobs.json"))
    monkeypatch.setattr(_bot, "failed_jobs", [])
    monkeypatch.setattr(_bot, "quarantine", {})

    mirrored = []

    async def fake_save2db2(data, key):
        mirrored.append(key)
        return True

    monkeypatch.setattr(db_utils, "save2db2", fake_save2db2)
    await transcode_retry.record_failure(("1", 1), "bad.mkv", "moov atom not found", err_type="INPUT_INVALID")
    assert "quarantine" in mirrored
    assert "failed_jobs" in mirrored


def test_f09_thumb_and_window_mirrors_skip_on_local_failure(tmp_path, monkeypatch):
    mirrored = []
    monkeypatch.setattr(db_utils, "database", "mongodb://stub")
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda data, key: mirrored.append(key))
    monkeypatch.setattr(db_utils, "save2db_lcl2", lambda *a, **kw: False)
    assert db_utils.delete_thumb_store() is False
    assert mirrored == []

    win_file = tmp_path / ".window.txt"
    win_file.write_text("01:00-08:00\n", encoding="utf-8")
    monkeypatch.setattr(schedule, "WINDOW_FILE", str(win_file))
    with patch("os.remove", side_effect=OSError("ro fs")), pytest.raises(OSError):
        schedule.disable_encode_window(path=str(win_file))
    assert mirrored == []


def test_f10_egypt_rule_tz_spring_forward_midnight():
    fb = time_utils._EgyptRuleTZ()
    j1 = {"timestamp": datetime(2026, 4, 23, 21, 30, tzinfo=UTC).timestamp(), "input_bytes": 1000, "output_bytes": 500}
    j2 = {"timestamp": datetime(2026, 4, 23, 22, 30, tzinfo=UTC).timestamp(), "input_bytes": 200, "output_bytes": 100}
    with patch.object(queue_intel, "get_display_tz", return_value=fb):
        dt = queue_intel.daily_totals([j1, j2], None, j2["timestamp"])
    assert datetime.fromtimestamp(dt["midnight"], tz=fb).date().isoformat() == "2026-04-24"
    assert dt["input_bytes"] == 200
    assert dt["output_bytes"] == 100


def test_f11_snapshot_reader_legacy_str():
    mod = types.ModuleType("pyrogram.types.messages_and_media.message")
    _LegacyStr.__name__ = "Str"
    _LegacyStr.__qualname__ = "Str"
    _LegacyStr.__module__ = "pyrogram.types.messages_and_media.message"
    mod.Str = _LegacyStr
    with patch.dict("sys.modules", {"pyrogram": types.ModuleType("pyrogram"), "pyrogram.types.messages_and_media.message": mod}):
        s = _LegacyStr("hello")
        s.entities = ["bold"]
        buf = pickle.dumps({"1:1": (s, (1, 1))})
        loaded = sqlite_state.SnapshotReader(io.BytesIO(buf)).load()
    assert loaded["1:1"][0] == "hello"


def test_f12_backup_subtitles_traversal_and_expansion_quota(monkeypatch):
    with pytest.raises(ValueError):
        backup_utils._decode_subtitles({"../../etc/passwd": base64.b64encode(b"abc").decode()})

    too_many = {f"temp/web_subs/{i:032x}.srt": base64.b64encode(b"a").decode() for i in range(201)}
    with pytest.raises(ValueError, match="Too many"):
        backup_utils._decode_subtitles(too_many)

    sub_path = f"temp/web_subs/{'a' * 32}.srt"
    data = b"x" * (5 * 1024 * 1024)
    jobs = {(1, i): {"web_subtitle": sub_path, "subtitle_mode": "softsub"} for i in range(6)}
    stored = []
    monkeypatch.setattr(web_subs, "checked", lambda p: p)
    monkeypatch.setattr(web_subs, "store", lambda p, d: (stored.append(len(d)), p)[1])
    warnings: list[str] = []
    backup_utils._restore_subtitles(jobs, {sub_path: data}, [], warnings, set())
    assert sum(stored) == backup_utils._SUB_EXPANDED_LIMIT
    assert len(stored) == 5
    assert len(warnings) == 1


async def test_f23_pending_write_cleared_on_commit_and_job_control_order(tmp_path, monkeypatch):
    monkeypatch.setattr(db_utils, "database", None)
    db_utils._pending_write_data.clear()
    db_utils._db_written_seq.clear()
    _bot.queue = {"bad": ("x.mkv", (1, 1))}
    _bot.queue_meta = {}

    async def fail_local(*_a, **_kw):
        return False

    monkeypatch.setattr(db_utils, "_save_local", fail_local)
    assert await db_utils.save2db("queue") is False
    # Retry contract keeps pending write until committed; subsequent success clears it.
    assert "save2db:queue" in db_utils._pending_write_data

    async def ok_local(*_a, **_kw):
        return True

    monkeypatch.setattr(db_utils, "_save_local", ok_local)
    assert await db_utils.save2db("queue") is True
    assert "save2db:queue" not in db_utils._pending_write_data

    # job_control.run keeps job.out when _finish_cancel fails to commit
    out_file = tmp_path / "out.mkv"
    out_file.write_bytes(b"encoded")
    job = types.SimpleNamespace(queue_id="1:1", out=str(out_file), o_out=None, _out=None, dl=str(tmp_path / "in.mkv"), dump_task=None)

    async def wait_forever(_j):
        await asyncio.sleep(10)

    monkeypatch.setattr(job_control, "_finish_cancel", MagicMock(return_value=asyncio.sleep(0, result=False)))
    runner = asyncio.create_task(job_control.run(job, "encode", wait_forever))
    await asyncio.sleep(0.02)
    res = await job_control.cancel(job_control.active, False)
    await runner
    assert res is False
    assert out_file.exists()


async def test_f23_pipeline_enqueue_shutdown_preserves_other_item():
    mgr = pipeline.UploadPipelineManager(maxsize=2)
    mgr._ensure_loop()
    mgr._queue = asyncio.Queue(maxsize=2)
    mgr._idle_event = asyncio.Event()
    mgr._shutting_down = False
    other = MagicMock(queue_id="other", video_cover_override=None, thumb_path=None)
    new_ctx = MagicMock(queue_id="new", video_cover_override=None, thumb_path=None)
    mgr._queue.put_nowait(other)

    orig_put = mgr._queue.put

    async def flip_shutdown_on_put(item):
        await orig_put(item)
        mgr._shutting_down = True

    mgr._queue.put = flip_shutdown_on_put
    mgr._ensure_worker_started = lambda: None
    with pytest.raises(pipeline.PipelineShuttingDownError):
        await mgr.enqueue(new_ctx)
    assert mgr._queue.get_nowait() is other
    assert mgr._queue.empty()


def test_f26_backup_validates_presets_and_warns_on_malformed():
    ok, err, _ = backup_utils.validate_backup_payload(
        {"version": 1, "presets": {"presets": {"p1": {"command": "ffmpeg -i {} {}", "updated_at": "bad"}}}}
    )
    assert ok is False
    assert "updated_at" in err

    payload = backup_utils.build_backup_payload(
        queue={"bad": "not-a-tuple"},
        queue_meta={},
        batch_queue={},
        failed_jobs=[],
        settings_dict={},
    )
    assert payload.get("export_warnings")
