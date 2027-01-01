"""Stage 3 test suite: Large-Queue Power Tools (P13-P17) & Railway Observability (P21, P22, P24)."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils.ui_utils import get_button_data_str


def _make_queue_entry(name: str, user_id: int = 12345):
    return [name, (user_id, None), ("", "", ("tg", "None"), None, (True, None))]


def _make_owner_event(sender_id: int | None = None, chat_id: int = 12345, msg_id: int = 1):
    owner = sender_id if sender_id is not None else int(str(conf.OWNER).split()[0])
    ev = MagicMock()
    ev.sender_id = owner
    ev.chat_id = chat_id
    ev.id = msg_id
    ev.is_reply = False
    ev.reply = AsyncMock(return_value=MagicMock(id=msg_id + 100, chat_id=chat_id))
    ev.delete = AsyncMock()
    return ev


def _make_query(data: str, user_id: int | None = None, chat_id: int = 12345, msg_id: int = 99):
    owner = user_id if user_id is not None else int(str(conf.OWNER).split()[0])
    q = MagicMock()
    q.data = data.encode("utf-8")
    q.from_user = SimpleNamespace(id=owner, first_name="Owner")
    q.sender_id = owner
    q.chat_id = chat_id
    q.message_id = msg_id
    q.message = MagicMock()
    q.message.chat = SimpleNamespace(id=chat_id)
    q.message.id = msg_id
    q.message.edit = AsyncMock()
    q.message.edit_text = AsyncMock()
    q.message.delete = AsyncMock()
    q.answer = AsyncMock()
    q.edit = AsyncMock()
    return q


def _btn_data(btn) -> str:
    return get_button_data_str(btn)


def _make_media_msg(
    name: str,
    *,
    msg_id: int = 10,
    chat_id: int | None = None,
    sender_id: int | None = None,
    file_unique_id: str | None = None,
    file_size: int = 100_000_000,
    duration: int = 1200,
    height: int = 1080,
):
    owner = sender_id if sender_id is not None else int(str(conf.OWNER).split()[0])
    cid = owner if chat_id is None else chat_id
    msg = MagicMock()
    msg.id = msg_id
    msg.chat = SimpleNamespace(id=cid)
    msg.chat_id = cid
    msg.from_user = SimpleNamespace(id=owner, first_name="Owner")
    msg.caption = None
    msg.empty = False
    msg.document = None
    vid = SimpleNamespace(
        file_name=name,
        file_unique_id=file_unique_id,
        file_size=file_size,
        duration=duration,
        height=height,
        mime_type="video/mp4",
    )
    msg.video = vid
    msg.reply = AsyncMock(return_value=MagicMock(id=msg_id + 500, chat=SimpleNamespace(id=cid)))
    msg.delete = AsyncMock()
    return msg


# ======================================================================
# P21: Cgroup v1/v2 Detection & Proactive OOM Guard
# ======================================================================


def test_cgroup_v2_and_v1_memory_and_vcpu_parsing(tmp_path, monkeypatch):
    from bot.utils import telemetry
    from bot.utils.telemetry import read_container_memory, read_container_vcpus

    monkeypatch.setattr(telemetry.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(telemetry.os, "sched_getaffinity", lambda _pid: set(range(16)), raising=False)

    v2 = tmp_path / "cg2"
    v2.mkdir()
    (v2 / "memory.current").write_text("1073741824\n", encoding="utf-8")  # 1 GiB
    (v2 / "memory.max").write_text("4294967296\n", encoding="utf-8")      # 4 GiB
    (v2 / "cpu.max").write_text("200000 100000\n", encoding="utf-8")      # 2.0 vCPU

    mem2 = read_container_memory(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(tmp_path / "none"))
    assert mem2["source"] == "cgroup_v2"
    assert mem2["used_bytes"] == 1073741824
    assert mem2["limit_bytes"] == 4294967296
    assert mem2["pct"] == 25.0
    assert read_container_vcpus(cgroup_v2_dir=str(v2), cgroup_v1_dir=str(tmp_path / "none")) == 2.0

    # cgroup v1 fallback
    v1_mem = tmp_path / "cg1_mem"
    v1_cpu = tmp_path / "cg1_cpu"
    v1_mem.mkdir()
    v1_cpu.mkdir()
    (v1_mem / "memory.usage_in_bytes").write_text("536870912\n", encoding="utf-8")   # 512 MiB
    (v1_mem / "memory.limit_in_bytes").write_text("2147483648\n", encoding="utf-8")  # 2 GiB
    (v1_cpu / "cpu.cfs_quota_us").write_text("150000\n", encoding="utf-8")
    (v1_cpu / "cpu.cfs_period_us").write_text("100000\n", encoding="utf-8")

    mem1 = read_container_memory(cgroup_v2_dir=str(tmp_path / "no_v2"), cgroup_v1_dir=str(v1_mem))
    assert mem1["source"] == "cgroup_v1"
    assert mem1["limit_bytes"] == 2147483648
    assert mem1["pct"] == 25.0
    assert read_container_vcpus(cgroup_v2_dir=str(tmp_path / "no_v2"), cgroup_v1_dir=str(v1_cpu)) == 1.5


def test_apply_cgroup_tune_x265_svtav1_and_preserves_user_flags():
    from bot.workers.encoders.encode import apply_cgroup_tune

    # 1. libx265 on <= 4 GiB container injects -threads + -x265-params pools & frame-threads
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-crf", "26", "out.mkv"]
    tuned, note = apply_cgroup_tune(cmd, src_height=1080, cgroup_mem_bytes=2 * 1024**3, cgroup_vcpus=2.0)
    assert note is not None
    assert "-threads" in tuned and tuned[tuned.index("-threads") + 1] == "2"
    assert "-x265-params" in tuned
    x265_val = tuned[tuned.index("-x265-params") + 1]
    assert "pools=2" in x265_val and "frame-threads=2" in x265_val
    assert tuned[-1] == "out.mkv"

    # 2. libx265 on 16 GiB RAM but 4K input also bounds x265 pools/frame-threads, without overwriting user keys
    cmd_4k = [
        "ffmpeg", "-i", "4k.mkv", "-threads", "4", "-c:v", "libx265",
        "-x265-params", "pools=3:aq-mode=3", "out.mkv",
    ]
    tuned_4k, note_4k = apply_cgroup_tune(cmd_4k, src_height=2160, cgroup_mem_bytes=16 * 1024**3, cgroup_vcpus=4.0)
    assert tuned_4k[tuned_4k.index("-threads") + 1] == "4"
    x265_4k = tuned_4k[tuned_4k.index("-x265-params") + 1]
    assert "pools=3" in x265_4k  # preserved user pools!
    assert "frame-threads=2" in x265_4k
    assert "aq-mode=3" in x265_4k

    # 3. libsvtav1 injects lp=<vcpus>
    cmd_av1 = ["ffmpeg", "-i", "in.mkv", "-c:v", "libsvtav1", "-crf", "32", "out.mkv"]
    tuned_av1, _ = apply_cgroup_tune(cmd_av1, src_height=1080, cgroup_mem_bytes=8 * 1024**3, cgroup_vcpus=3.0)
    assert "-svtav1-params" in tuned_av1
    assert "lp=3" in tuned_av1[tuned_av1.index("-svtav1-params") + 1]

    # 4. Stream copy (-c:v copy) is left completely untouched
    cmd_copy = ["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "out.mkv"]
    tuned_copy, note_copy = apply_cgroup_tune(cmd_copy, cgroup_mem_bytes=2 * 1024**3, cgroup_vcpus=2.0)
    assert tuned_copy == cmd_copy and note_copy is None


# ======================================================================
# P22 + P24: /health Dashboard & /logs -err 100-Entry Ring Buffer
# ======================================================================


@pytest.mark.asyncio
async def test_health_card_and_callback():
    from bot.utils.telemetry import render_health_card
    from bot.workers.handlers.stuff import health_callback

    html, buttons = render_health_card()
    assert "Live Bot Health" in html
    assert "GetFile AIMD" in html
    assert "Throughput (10-job avg)" in html
    assert buttons and _btn_data(buttons[0][0]) == "hlth_ref"

    q = _make_query("hlth_ref")
    with patch("bot.workers.handlers.stuff.edit_message", new=AsyncMock()) as edit_mock:
        await health_callback(MagicMock(), q)
        edit_mock.assert_awaited_once()
        assert "Live Bot Health" in edit_mock.await_args.args[1]


@pytest.mark.asyncio
async def test_error_ring_buffer_and_logs_err_command():
    from bot.utils.log_utils import (
        clear_error_ring,
        format_error_ring_html,
        get_recent_error_logs,
    )
    from bot.workers.handlers.rebut import _parse_logs_command, getlogs

    assert _parse_logs_command("-err") == ("err_ring", 20, "")
    assert _parse_logs_command("-err 15") == ("err_ring", 15, "")
    assert _parse_logs_command("-e 15") == ("errors", 15, "")

    clear_error_ring()
    test_logger = logging.getLogger("tests.stage3.ring")
    test_logger.info("info message ignored")
    test_logger.warning("warn_marker_stage3")
    test_logger.error("error_marker_stage3")

    entries = get_recent_error_logs(limit=10)
    msgs = [e["message"] for e in entries]
    assert not any("info message ignored" in m for m in msgs)
    assert any("warn_marker_stage3" in m for m in msgs)
    assert any("error_marker_stage3" in m for m in msgs)

    card = format_error_ring_html(limit=5)
    assert "Recent Warnings &amp; Errors" in card
    assert "error_marker_stage3" in card

    ev = _make_owner_event()
    with patch("bot.workers.handlers.rebut.reply_message", new=AsyncMock()) as rep_mock:
        await getlogs(ev, "-err 5", MagicMock())
        rep_mock.assert_awaited_once()
        assert "error_marker_stage3" in rep_mock.await_args.args[1]


# ======================================================================
# P16: Per-Codec EWMA Speed & /window-Aware Cairo Finish Clock
# ======================================================================


@pytest.mark.asyncio
async def test_ewma_per_codec_res_eta_and_window_clock():
    from bot.utils.history_utils import (
        estimate_job_seconds,
        lookup_speed_ewma_rtf,
        record_encode_history,
    )
    from bot.utils.time_utils import get_display_tz, project_finish_clock_with_window

    orig_hist = _bot.encode_history
    try:
        _bot.encode_history = {
            "total_jobs": 0,
            "total_input_bytes": 0,
            "total_output_bytes": 0,
            "total_elapsed_s": 0.0,
            "records": [],
            "speed_ewma": {},
            "seen_unique_ids": {},
        }
        with patch("bot.utils.history_utils.save2db2", new=AsyncMock()):
            # Fast x265 1080p: 100s media encoded in 50s -> rtf = 0.50
            await record_encode_history(
                name="ep1.mkv", input_bytes=1000, output_bytes=500, elapsed_s=50.0,
                codec="libx265", preset="fast265", media_seconds=100.0, height=1080,
                dl_seconds=10.0, up_seconds=10.0,
            )
            # Slow av1 720p: 100s media encoded in 200s -> rtf = 2.00
            await record_encode_history(
                name="ep2.mkv", input_bytes=1000, output_bytes=400, elapsed_s=200.0,
                codec="libsvtav1", preset="av1_720", media_seconds=100.0, height=720,
                dl_seconds=10.0, up_seconds=10.0,
            )

        assert lookup_speed_ewma_rtf(preset="fast265", height=1080) == pytest.approx(0.5, abs=1e-3)
        assert lookup_speed_ewma_rtf(preset="av1_720", height=720) == pytest.approx(2.0, abs=1e-3)

        est_fast, approx_f = estimate_job_seconds(200.0, preset="fast265", height=1080)
        est_slow, approx_s = estimate_job_seconds(200.0, preset="av1_720", height=720)
        assert approx_f is False and approx_s is False
        assert est_fast == pytest.approx(120.0, abs=2.0)  # 200 * 0.5 + 20 overhead
        assert est_slow == pytest.approx(420.0, abs=2.0)  # 200 * 2.0 + 20 overhead

        # /window-aware finish clock: window 01:00-09:00, now=08:00, eta=3 hours (10800s)
        # Consumes 1h (08:00-09:00), pauses until tomorrow 01:00, consumes 2h -> Tomorrow 3:00 AM!
        tz = get_display_tz()
        now_dt = datetime(2026, 6, 15, 8, 0, 0, tzinfo=tz)
        clk = project_finish_clock_with_window(
            10800,
            now=now_dt,
            window_cfg={"start": "01:00", "end": "09:00"},
            tz=tz,
        )
        assert clk == "Tomorrow 3:00 AM"

        # Overnight window 22:00-06:00, now=20:00 (closed), eta=2 hours -> jumps to 22:00, ends Tomorrow 12:00 AM
        now_eve = datetime(2026, 6, 15, 20, 0, 0, tzinfo=tz)
        clk_overnight = project_finish_clock_with_window(
            7200,
            now=now_eve,
            window_cfg={"start": "22:00", "end": "06:00"},
            tz=tz,
        )
        assert clk_overnight == "Tomorrow 12:00 AM"
    finally:
        _bot.encode_history = orig_hist


# ======================================================================
# P13 + A22: O(1) file_unique_id Dedup, Force Enqueue & Name Disambiguation
# ======================================================================


@pytest.mark.asyncio
async def test_file_unique_id_dedup_disambiguation_and_force_enqueue():
    from bot.workers.handlers.queue import (
        _active_queue_uids,
        dup_force_callback,
        pencode,
    )

    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_hist = _bot.encode_history
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _active_queue_uids.clear()
        _bot.encode_history = {
            "total_jobs": 1,
            "total_input_bytes": 1000,
            "total_output_bytes": 500,
            "total_elapsed_s": 50.0,
            "records": [],
            "speed_ewma": {},
            "seen_unique_ids": {
                "UID_HIST_1": {"name": "Encoded_Old.mkv", "ts": time.time() - 7200, "size": 500_000}
            },
        }

        with patch("bot.workers.handlers.queue.save2db", new=AsyncMock()), \
             patch("bot.workers.handlers.queue.reply_message", new=AsyncMock()) as rep_mock, \
             patch("bot.workers.handlers.queue.edit_message", new=AsyncMock()) as edit_mock, \
             patch("bot.workers.handlers.queue.tg_gate.send_status_message", new=AsyncMock(return_value=None)):

            owner = int(str(conf.OWNER).split()[0])
            # 1. Enqueue first video.mp4 with UID_A
            m1 = _make_media_msg("video.mp4", msg_id=101, file_unique_id="UID_A")
            assert await pencode(m1) is True
            assert len(_bot.queue) == 1
            assert _active_queue_uids.get("UID_A") == (owner, 101)

            # 2. Re-sending exact same UID_A is rejected with HTML duplicate card + Force Enqueue button
            m1_dup = _make_media_msg("video_renamed.mp4", msg_id=102, file_unique_id="UID_A")
            assert await pencode(m1_dup) is False
            assert len(_bot.queue) == 1
            assert rep_mock.await_count == 1
            card_html = rep_mock.await_args.args[1]
            card_btns = rep_mock.await_args.kwargs.get("buttons")
            assert "Already Queued" in card_html
            assert card_btns and _btn_data(card_btns[0][0]).startswith("dupf_")

            # 3. Distinct UID_B with colliding generic name `video.mp4` is ACCEPTED & disambiguated!
            m2 = _make_media_msg("video.mp4", msg_id=103, file_unique_id="UID_B")
            assert await pencode(m2) is True
            assert len(_bot.queue) == 2
            disambig_name = _bot.queue[(owner, 103)][0]
            assert disambig_name != "video.mp4"
            assert disambig_name.startswith("video_") and disambig_name.endswith(".mp4")

            # 4. File matching history seen_unique_ids triggers Already Encoded card + Force Enqueue works!
            m3 = _make_media_msg("old_ep.mkv", msg_id=104, file_unique_id="UID_HIST_1")
            assert await pencode(m3) is False
            assert len(_bot.queue) == 2
            hist_card_html = rep_mock.await_args.args[1]
            hist_cb = _btn_data(rep_mock.await_args.kwargs["buttons"][0][0])
            assert "Already Encoded" in hist_card_html

            # Click Force Enqueue button
            fake_cli = MagicMock()
            fake_cli.get_messages = AsyncMock(return_value=m3)
            q = _make_query(hist_cb)
            await dup_force_callback(fake_cli, q)
            assert len(_bot.queue) == 3
            assert (owner, 104) in _bot.queue
            edit_mock.assert_awaited()
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _bot.encode_history = orig_hist
        _active_queue_uids.clear()


@pytest.mark.asyncio
async def test_heuristic_enqueue_checks_history_without_normalizing_ledger(monkeypatch):
    from bot.utils import history_utils
    from bot.workers.handlers.queue import pencode

    history = {
        "records": [None, {"name": "Fixture episode.mkv", "input_bytes": 1000, "media_seconds": 90}],
        "seen_unique_ids": {},
    }
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(_bot, "queue_dedup_enabled", True)
    monkeypatch.setattr(_bot, "queue_dedup_scope", "history_only")
    def no_normalization(*args, **kwargs):
        raise AssertionError("read-only dedup must not rewrite history")
    monkeypatch.setattr(history_utils, "ensure_history_dict", no_normalization)
    with patch("bot.workers.handlers.queue.reply_message", new=AsyncMock()) as reply, \
         patch("bot.workers.handlers.queue.tg_gate.send_status_message", new=AsyncMock(return_value=None)):
        msg = _make_media_msg("Fixture episode.mp4", msg_id=125, file_unique_id="fresh-uid",
                              file_size=1000, duration=90)
        assert await pencode(msg) is False
        assert "Possible duplicate by title" in reply.await_args.args[1]
    assert _bot.encode_history is history and len(history["records"]) == 2
    assert not _bot.queue


@pytest.mark.asyncio
async def test_queue_only_heuristic_enqueue_never_reads_history(monkeypatch):
    from bot.utils import history_utils
    from bot.workers.handlers.queue import pencode

    owner = int(str(conf.OWNER).split()[0])
    qid = (owner, 126)
    _bot.queue[qid] = ["Fixture episode.mkv", (owner, None),
                       ("v1", "norm", (0, "enc"), None, (True, None))]
    _bot.queue_meta[qid] = {"size_bytes": 1000, "media_seconds": 90}
    monkeypatch.setattr(_bot, "queue_dedup_enabled", True)
    monkeypatch.setattr(_bot, "queue_dedup_scope", "queue_only")
    def no_history():
        raise AssertionError("queue-only dedup must not read history")
    monkeypatch.setattr(history_utils, "history_records_for_dedup", no_history)
    with patch("bot.workers.handlers.queue.reply_message", new=AsyncMock()) as reply, \
         patch("bot.workers.handlers.queue.tg_gate.send_status_message", new=AsyncMock(return_value=None)):
        msg = _make_media_msg("Fixture episode.mp4", msg_id=127, file_unique_id="another-uid",
                              file_size=1000, duration=90)
        assert await pencode(msg) is False
        assert "Possible duplicate by title" in reply.await_args.args[1]
    assert list(_bot.queue) == [qid]


# ======================================================================
# P15: Priority Lanes (-pri high|low) & /sortq series
# ======================================================================


@pytest.mark.asyncio
async def test_priority_lanes_and_sortq_series():
    from bot.workers.handlers.queue import _active_queue_uids, pencode, sort_queue

    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _active_queue_uids.clear()

        with patch("bot.workers.handlers.queue.save2db", new=AsyncMock()), \
             patch("bot.workers.handlers.queue.reply_message", new=AsyncMock()), \
             patch("bot.workers.handlers.queue.tg_gate.send_status_message", new=AsyncMock(return_value=None)):

            # Slot 0 (active)
            await pencode(_make_media_msg("Active_Ep0.mkv", msg_id=1, file_unique_id="U0"))
            # Normal episodes out of order
            await pencode(_make_media_msg("[Sub] Frieren - 10 [1080p].mkv", msg_id=2, file_unique_id="U2"))
            await pencode(_make_media_msg("[Sub] Frieren - 02 [1080p].mkv", msg_id=3, file_unique_id="U3"))
            # Low priority item
            await pencode(_make_media_msg("Low_Bonus.mkv", msg_id=4, file_unique_id="U4"), args="-pri low")
            # High priority item -> must jump right after slot 0!
            await pencode(_make_media_msg("[Sub] Bleach - 05.mkv", msg_id=5, file_unique_id="U5"), args="-pri high")
            # Another normal item -> must land BEFORE Low_Bonus!
            await pencode(_make_media_msg("[Sub] Frieren - 01 [1080p].mkv", msg_id=6, file_unique_id="U6"))

            names_before = [v[0] for v in _bot.queue.values()]
            assert names_before[0] == "Active_Ep0.mkv"
            assert names_before[1] == "[Sub] Bleach - 05.mkv"  # HIGH lane
            assert names_before[-1] == "Low_Bonus.mkv"          # LOW lane

            # Now run /sortq series -> slot 0 stays pinned, HIGH stays #1, NORMAL Frieren sorts 01, 02, 10, LOW stays tail!
            ev = _make_owner_event()
            await sort_queue(ev, "series")
            names_after = [v[0] for v in _bot.queue.values()]
            assert names_after == [
                "Active_Ep0.mkv",
                "[Sub] Bleach - 05.mkv",
                "[Sub] Frieren - 01 [1080p].mkv",
                "[Sub] Frieren - 02 [1080p].mkv",
                "[Sub] Frieren - 10 [1080p].mkv",
                "Low_Bonus.mkv",
            ]
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _active_queue_uids.clear()


# ======================================================================
# P14: /qfilter, /qbulk, and 1-Step /qundo
# ======================================================================


@pytest.mark.asyncio
async def test_qfilter_qbulk_and_qundo_lifecycle():
    from bot.utils.queue_query import clear_queue_undo_snapshot, match_queue_items
    from bot.workers.handlers.queue import (
        qbulk_cmd,
        qfilter_callback,
        qfilter_cmd,
        qundo_cmd,
    )

    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    try:
        clear_queue_undo_snapshot()
        _bot.queue.clear()
        _bot.queue_meta.clear()

        _bot.queue[(1, 0)] = _make_queue_entry("Active_Frieren_00.mkv")
        _bot.queue[(1, 1)] = _make_queue_entry("Frieren_01_1080p.mkv")
        _bot.queue[(1, 2)] = _make_queue_entry("Frieren_02_1080p.mkv")
        _bot.queue[(1, 3)] = _make_queue_entry("Movie_Big_4K.mkv")
        _bot.queue[(1, 4)] = _make_queue_entry("Clip_Small.mp4")

        _bot.queue_meta[(1, 0)] = {"size_bytes": 2 * 1024**3, "preset": "anime"}
        _bot.queue_meta[(1, 1)] = {"size_bytes": 800 * 1024**2, "preset": "anime", "spoiler": True}
        _bot.queue_meta[(1, 2)] = {"size_bytes": 900 * 1024**2, "preset": "anime", "target_size_label": "tg2g"}
        _bot.queue_meta[(1, 3)] = {"size_bytes": 3 * 1024**3, "priority": 2}
        _bot.queue_meta[(1, 4)] = {"size_bytes": 150 * 1024**2, "priority": 0}

        items = list(_bot.queue.items())
        # Never matches active slot 0!
        m_frieren = match_queue_items(items, _bot.queue_meta, "Frieren preset:anime")
        assert [k for _, k, _ in m_frieren] == [(1, 1), (1, 2)]
        assert [k for _, k, _ in match_queue_items(items, _bot.queue_meta, "size>1G pri:high")] == [(1, 3)]
        assert [k for _, k, _ in match_queue_items(items, _bot.queue_meta, "size<300M pri:low")] == [(1, 4)]
        assert [k for _, k, _ in match_queue_items(items, _bot.queue_meta, "spoiler:on")] == [(1, 1)]
        assert [k for _, k, _ in match_queue_items(items, _bot.queue_meta, "target:tg2g")] == [(1, 2)]
        assert [k for _, k, _ in match_queue_items(items, _bot.queue_meta, "re:Movie_.*4K range:2-4")] == [(1, 3)]

        save_mock = AsyncMock()
        ev = _make_owner_event()
        with patch("bot.workers.handlers.queue.save2db", new=save_mock), \
             patch("bot.workers.handlers.queue.save2db_queue_and_batches", new=save_mock), \
             patch("bot.workers.handlers.queue.clean_batch", new=AsyncMock()), \
             patch("bot.workers.handlers.queue.reply_message", new=AsyncMock()) as rep_mock, \
             patch("bot.workers.handlers.queue.edit_message", new=AsyncMock()):

            # /qfilter renders Promote All + Remove All buttons
            await qfilter_cmd(ev, "Frieren")
            qf_btns = rep_mock.await_args.kwargs["buttons"][0]
            assert _btn_data(qf_btns[0]).startswith("qf_top_")
            assert _btn_data(qf_btns[1]).startswith("qf_del_")

            # /qbulk del Frieren -> removes (1,1) & (1,2) in single atomic save2db_queue_and_batches, preserves active (1,0)!
            save_mock.reset_mock()
            await qbulk_cmd(ev, "del Frieren")
            assert (1, 0) in _bot.queue
            assert (1, 1) not in _bot.queue and (1, 2) not in _bot.queue
            assert len(_bot.queue) == 3
            assert save_mock.await_count == 1  # single atomic queue+batches commit

            # /qundo restores deleted Frieren jobs + their metadata cleanly!
            save_mock.reset_mock()
            await qundo_cmd(ev, "")
            assert list(_bot.queue.keys()) == [(1, 0), (1, 1), (1, 2), (1, 3), (1, 4)]
            assert _bot.queue_meta[(1, 1)].get("spoiler") is True
            assert save_mock.await_count == 1

            # /qbulk target tg2g size>1G sets target metadata atomically
            await qbulk_cmd(ev, "target tg2g size>1G")
            assert "tg2g" in _bot.queue_meta[(1, 3)]["target_size_label"]

            # Clicking qf_top_<tok> promotes matching items right after slot 0
            q = _make_query(_btn_data(qf_btns[0]))
            await qfilter_callback(MagicMock(), q)
            keys_after_top = list(_bot.queue.keys())
            assert keys_after_top[0] == (1, 0)
            assert keys_after_top[1:3] == [(1, 1), (1, 2)]
    finally:
        clear_queue_undo_snapshot()
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)


# ======================================================================
# P17: Persistent Smart /failed Dead-Letter Queue
# ======================================================================


@pytest.mark.asyncio
async def test_failed_jobs_classification_persistence_and_smart_actions(tmp_path):
    from bot.workers.auto import transcode
    from bot.workers.handlers.media_tools import _build_failed_view, failed_callback

    orig_failed = list(_bot.failed_jobs)
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    store_file = str(tmp_path / ".failed_jobs.json")
    try:
        _bot.failed_jobs.clear()
        _bot.queue.clear()
        _bot.queue_meta.clear()

        assert transcode.classify_failure_category("Connection reset by peer", "DOWNLOAD") == ("TRANSIENT_NET", True)
        assert transcode.classify_failure_category("FFmpeg exited with code -9", "ENCODE") == ("OOM", True)
        assert transcode.classify_failure_category("Stall watchdog triggered", "STALL") == ("STALL", True)
        assert transcode.classify_failure_category("Unknown encoder 'libfoo'", "ENCODER_ERROR") == ("CODEC_CONFIG", False)
        assert transcode.classify_failure_category("moov atom not found", "INPUT_INVALID") == ("CORRUPT_MEDIA", False)
        assert transcode.classify_failure_category("413 Request Entity Too Large", "UPLOAD") == ("UPLOAD_REJECTED", False)

        with patch.object(transcode, "FAILED_JOBS_FILE", store_file), \
             patch.object(transcode, "schedule_mongo_mirror"):
            transcode._record_failed_job(
                (55, 1), "net_fail.mkv", "Timed out downloading",
                job_val=_make_queue_entry("net_fail.mkv"), err_type="DOWNLOAD",
            )
            transcode._record_failed_job(
                (55, 2), "corrupt.mkv", "moov atom not found",
                job_val=_make_queue_entry("corrupt.mkv"), err_type="INPUT_INVALID",
            )
            transcode._record_failed_job(
                (55, 3), "oom_4k.mkv", "Killed by OOM exit code -9",
                job_val=_make_queue_entry("oom_4k.mkv"), err_type="OOM",
            )
            assert os.path.isfile(store_file)

            # Simulate container restart & reload from disk
            _bot.failed_jobs.clear()
            loaded = transcode.load_failed_jobs_from_disk(store_file)
            assert loaded == 3
            assert _bot.failed_jobs[0]["queue_id"] == (55, 1)
            assert _bot.failed_jobs[0]["category"] == "TRANSIENT_NET"
            assert _bot.failed_jobs[1]["category"] == "CORRUPT_MEDIA"
            assert _bot.failed_jobs[2]["category"] == "OOM"

            # View shows Retry Transient (2) and Clear Permanent (1)
            html, btns = _build_failed_view()
            cb_datas = [_btn_data(b) for row in btns for b in row]
            assert "fail_retry_trans" in cb_datas
            assert "fail_clr_perm" in cb_datas
            assert "TRANSIENT_NET" in html and "CORRUPT_MEDIA" in html

            # Retry Transient requeues ONLY (55,1) & (55,3), leaving (55,2) permanent
            with patch("bot.workers.handlers.media_tools.save2db", new=AsyncMock()), \
                 patch("bot.workers.handlers.media_tools.edit_message", new=AsyncMock()) as edit:
                await failed_callback(MagicMock(), _make_query("fail_retry_trans"))
                assert (55, 1) in _bot.queue and (55, 3) in _bot.queue
                assert (55, 2) not in _bot.queue
                assert [j["queue_id"] for j in _bot.failed_jobs] == [(55, 2)]

                # Clear Permanent requires review, then removes only (55,2).
                await failed_callback(MagicMock(), _make_query("fail_clr_perm"))
                assert [j["queue_id"] for j in _bot.failed_jobs] == [(55, 2)]
                confirm = _btn_data(edit.call_args.kwargs["buttons"][0][0])
                assert confirm.startswith("fail_confirm_clear_")
                await failed_callback(MagicMock(), _make_query(confirm))
                assert len(_bot.failed_jobs) == 0
    finally:
        _bot.failed_jobs[:] = orig_failed
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)


def test_stage3_callbacks_registered():
    from bot.workers.handlers.e_callbacks import (
        _resolve_callback_handler,
        get_callback_registry,
    )

    assert _resolve_callback_handler("qf_top_deadbeef") is not None
    assert _resolve_callback_handler("dupf_deadbeef") is not None
    assert _resolve_callback_handler("hlth_ref") is not None
    assert _resolve_callback_handler("fail_retry_trans") is not None
    assert _resolve_callback_handler("fail_clr_perm") is not None
    reg = get_callback_registry()
    assert reg["callback_handlers"] == 38


def test_failed_view_labels_source_policy_and_retains_manual_recovery(monkeypatch):
    """Snapshot existence must not imply a source is immediately retryable."""
    from bot.workers.handlers.media_tools import _build_failed_view

    def record(i, name, reason, recovery, *, entry=True):
        return {
            "queue_id": (55, i),
            "name": name,
            "reason": reason,
            "err_type": "DOWNLOAD",
            "category": "TRANSIENT_NET",
            "is_transient": True,
            "recovery_category": recovery,
            "timestamp": 1700000000,
            "job_entry": _make_queue_entry(name) if entry else None,
        }

    failures = [
        record(1, "source-auth.mkv", "Cookie, login, or password required — only public non-paywalled videos are supported.", "transient_network"),
        record(2, "source-gone.mkv", "Video unavailable", "permanent_source_gone"),
        record(3, "transient.mkv", "Connection reset by peer", "transient_network"),
        record(4, "no-snapshot.mkv", "Cookie, login, or password required", "auth_or_policy", entry=False),
    ]
    before = [dict(item) for item in failures]
    monkeypatch.setattr(_bot, "failed_jobs", failures)
    html, buttons = _build_failed_view()
    assert "transient: <code>1</code> · permanent: <code>3</code>" in html
    assert "Source access/policy blocked: 2." in html
    assert "Unavailable source: 1." in html
    assert "Snapshots kept; add an authorized public replacement or local file." in html
    assert "<code>AUTH_OR_POLICY</code> | 🔒 Source access blocked; record kept" in html
    assert "<code>PERMANENT_SOURCE_GONE</code> | ⛔ Source unavailable; snapshot kept" in html
    assert "<code>TRANSIENT_NET</code> | 🔁 Retryable" in html
    assert "<code>AUTH_OR_POLICY</code> | ⚠️ No snapshot" in html
    assert html.count("🔁 Retryable") == 1
    callbacks = [_btn_data(button) for row in buttons for button in row]
    assert "fail_retry_trans" in callbacks and "fail_all" in callbacks
    assert failures == before


def test_failed_view_separates_transient_record_count_from_retryable_snapshots(monkeypatch):
    from bot.workers.handlers.media_tools import _build_failed_view

    records = [
        {"queue_id": (55, 101), "name": "ready.mkv", "reason": "HTTP 503",
         "err_type": "DOWNLOAD", "category": "TRANSIENT_NET", "is_transient": True,
         "recovery_category": "transient_network", "job_entry": _make_queue_entry("ready.mkv")},
        {"queue_id": (55, 102), "name": "missing-snapshot.mkv", "reason": "HTTP 503",
         "err_type": "DOWNLOAD", "category": "TRANSIENT_NET", "is_transient": True,
         "recovery_category": "transient_network", "job_entry": None},
        {"queue_id": (55, 103), "name": "auth.mkv", "reason": "Cookie, login, or password required",
         "err_type": "DOWNLOAD", "category": "TRANSIENT_NET", "is_transient": True,
         "recovery_category": "transient_network", "job_entry": None},
    ]
    before = [dict(row) for row in records]
    monkeypatch.setattr(_bot, "failed_jobs", records)
    html, buttons = _build_failed_view()
    assert "<code>3</code> recorded · transient: <code>2</code> · permanent: <code>1</code>" in html
    assert "Transient eligible to retry: 1 of 2. Other transient records remain stored." in html
    assert "No snapshot" in html
    retry = [button for row in buttons for button in row if _btn_data(button) == "fail_retry_trans"]
    assert len(retry) == 1
    assert "Retry Transient (1)" in retry[0].text
    assert records == before


@pytest.mark.asyncio
async def test_failed_clear_confirmation_bound_one_shot_and_stale_records(monkeypatch):
    from bot.workers.handlers import media_tools

    original = {"queue_id": (55, 701), "name": "a.mkv", "reason": "HTTP 503",
                "err_type": "DOWNLOAD", "job_entry": _make_queue_entry("a.mkv")}
    replacement = {"queue_id": (55, 702), "name": "b.mkv", "reason": "HTTP 503",
                   "err_type": "DOWNLOAD", "job_entry": _make_queue_entry("b.mkv")}
    records = [original]
    monkeypatch.setattr(_bot, "failed_jobs", records)
    monkeypatch.setattr(media_tools, "_FAILED_CLEAR_CONFIRMATIONS", {})
    edit = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(media_tools, "edit_message", edit)
    monkeypatch.setattr(media_tools, "safe_callback_answer", answer)
    client = MagicMock()

    async def issue():
        await media_tools.failed_callback(client, _make_query("fail_clr"))
        return _btn_data(edit.call_args.kwargs["buttons"][0][0])

    confirm = await issue()
    assert records == [original]
    assert confirm.startswith("fail_confirm_clear_")
    # Different message identity cannot consume a confirmation.
    await media_tools.failed_callback(client, _make_query(confirm, msg_id=100))
    assert records == [original]
    records.append(replacement)
    # The exact reviewed set is stale, so even the correct owner/message
    # cannot clear the newly arrived record or the old record.
    await media_tools.failed_callback(client, _make_query(confirm))
    assert records == [original, replacement]
    assert any("Nothing was cleared" in str(call) for call in answer.call_args_list)
    assert not media_tools._FAILED_CLEAR_CONFIRMATIONS
    await media_tools.failed_callback(client, _make_query(confirm))
    assert records == [original, replacement]

    confirm = await issue()
    cancel = confirm.replace("fail_confirm_clear_", "fail_cancel_clear_")
    await media_tools.failed_callback(client, _make_query(cancel))
    assert records == [original, replacement]
    assert not media_tools._FAILED_CLEAR_CONFIRMATIONS

    confirm = await issue()
    token = confirm.removeprefix("fail_confirm_clear_")
    identity, scope, snapshot, deadline = media_tools._FAILED_CLEAR_CONFIRMATIONS[token]
    media_tools._FAILED_CLEAR_CONFIRMATIONS[token] = (identity, scope, snapshot, deadline - 1000)
    await media_tools.failed_callback(client, _make_query(confirm))
    assert records == [original, replacement]
    assert not media_tools._FAILED_CLEAR_CONFIRMATIONS
