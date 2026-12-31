"""Comprehensive tests for Batch A — Unattended 24/7 Resilience, Smart Scheduling & Analytics (#8, #11+#20, #15, #16, #19)."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.config import _bot, conf
from bot.utils import backup_utils, history_utils, preset_utils, queue_utils, telemetry
from bot.utils import tg_gate as tg_gate_mod
from bot.utils.bot_commands import COMMAND_SPECS
from bot.utils.time_utils import get_display_tz
from bot.workers.auto import transcode
from bot.workers.handlers import e_callbacks, media_tools
from bot.workers.handlers import settings as settings_handler


def _extract_cb_data(btn) -> str:
    """Extract callback string across Telethon <1.46, Telethon 1.46+ KeyboardInlineButton, Pyrogram/wzgram, and dict mocks."""
    if isinstance(btn, dict):
        raw = btn.get("data") if btn.get("data") is not None else btn.get("callback_data")
    else:
        raw = getattr(btn, "callback_data", None)
        if raw is None:
            raw = getattr(btn, "data", None)
        if raw is None:
            raw = getattr(getattr(btn, "type", None), "data", None)
        if raw is None:
            raw = getattr(getattr(btn, "button", None), "data", None)
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8")
    return str(raw)


# ======================================================================
# #8 — Day/Night Smart Preset Switching & Clock-Time Queue ETA
# ======================================================================


class TestDayNightAndQueueETA:
    @pytest.mark.asyncio
    async def test_night_settings_persistence_validation_and_midnight_wrap(self, tmp_path, monkeypatch):
        assert 91 <= len(COMMAND_SPECS) <= 100
        sfile = str(tmp_path / ".settings.json")
        monkeypatch.setattr(settings_handler, "SETTINGS_FILE", sfile)

        # Settings panel steppers on pipeline tab update night preset & window cleanly
        msg_p, html_p, _ = settings_handler.handle_settings_callback_action(
            "cfg_stp_nightpre_pipeline", settings_path=sfile
        )
        assert _bot.night_preset_name == "hevc720_10bit"
        assert "hevc720_10bit" in msg_p and "Night Preset" in html_p

        msg_w, _, _ = settings_handler.handle_settings_callback_action(
            "cfg_stp_nightwin_pipeline", settings_path=sfile
        )
        assert _bot.night_window == "00:00-06:00"
        assert "00:00-06:00" in msg_w

        # Midnight wrap validation & persistence roundtrip
        settings_handler.update_runtime_setting("night_window", "23:00-07:00", persist=True, settings_path=sfile)
        with pytest.raises(ValueError):
            settings_handler.update_runtime_setting("night_window", "25:00-07:00", persist=False)
        with pytest.raises(ValueError):
            settings_handler.update_runtime_setting("night_window", "02:00-02:00", persist=False)

        payload = backup_utils.build_backup_payload()
        _bot.night_preset_name = ""
        _bot.night_window = "01:00-08:00"
        await backup_utils.restore_backup_payload(
            payload, mode="replace", confirm_empty=True, settings_path=sfile, persist_db=False
        )
        assert _bot.night_preset_name == "hevc720_10bit"
        assert _bot.night_window == "23:00-07:00"

        # Midnight-wrap window active check via display timezone
        tz = get_display_tz()
        assert preset_utils.resolve_night_preset_override(
            now=datetime(2026, 12, 16, 23, 30, tzinfo=tz)
        )[0] == "hevc720_10bit"
        assert preset_utils.resolve_night_preset_override(
            now=datetime(2026, 12, 17, 2, 15, tzinfo=tz)
        )[0] == "hevc720_10bit"
        assert preset_utils.resolve_night_preset_override(
            now=datetime(2026, 12, 17, 7, 0, tzinfo=tz)
        )[0] is None
        assert preset_utils.resolve_night_preset_override(
            now=datetime(2026, 12, 16, 15, 0, tzinfo=tz)
        )[0] is None

        # Explicit job preset or autorule preset takes precedence
        assert preset_utils.resolve_night_preset_override(
            has_explicit_or_autorule_preset=True,
            now=datetime(2026, 12, 17, 2, 15, tzinfo=tz),
        )[0] is None

    @pytest.mark.asyncio
    async def test_queue_rendering_includes_cumulative_finish_clock_per_item(self, monkeypatch):
        monkeypatch.setattr(queue_utils.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Ammar")))
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.queue[(1, 10)] = ["active_ep0.mkv", (123, None), ("v1", "norm", ("tg", "None"), None, (True, None))]
        _bot.queue[(1, 11)] = ["ep1_queued.mkv", (123, None), ("v1", "norm", ("tg", "None"), None, (True, None))]
        _bot.queue[(1, 12)] = ["ep2_queued.mkv", (123, None), ("v1", "norm", ("tg", "None"), None, (True, None))]
        _bot.queue_meta[(1, 10)] = {"media_seconds": 600.0}
        _bot.queue_meta[(1, 11)] = {"media_seconds": 900.0}
        _bot.queue_meta[(1, 12)] = {"media_seconds": 1200.0}

        msg_html, _ = await queue_utils.get_queue_msg(page=1)
        assert msg_html is not None
        assert "All finish ~" in msg_html
        assert msg_html.count("<b>ETA:</b>") == 2
        assert "AM" in msg_html or "PM" in msg_html


# ======================================================================
# #11 + #20 — Mission Complete & Unattended End-of-Run Recap Card
# ======================================================================


class TestMissionCompleteRecap:
    @pytest.mark.asyncio
    async def test_normal_mode_requires_three_jobs_and_resets_session(self, monkeypatch):
        _bot.quiet_mode = False
        transcode._reset_run_session()

        sent_cards: list[tuple[tuple, dict]] = []

        async def _cap_send(fn, *args, **kwargs):
            if fn == transcode.tele.send_message:
                sent_cards.append((args, kwargs))
            return MagicMock()

        monkeypatch.setattr(transcode.tg_gate, "execute", _cap_send)

        # 2 jobs -> should NOT fire Mission Complete card in normal mode
        transcode._record_quiet_job_outcome(
            ok=True, saved_bytes=500, name="ep1.mkv", input_bytes=2000, output_bytes=1500, chat_id=-1001
        )
        transcode._record_quiet_job_outcome(
            ok=True, saved_bytes=600, name="ep2.mkv", input_bytes=3000, output_bytes=2400, chat_id=-1001
        )
        fired_2 = await transcode._maybe_send_run_recap(-1001)
        assert fired_2 is False
        assert sent_cards == []

        # 3rd job + OOM + storm event -> fires single recap card cleanly & resets
        rs = transcode._ensure_run_session()
        rs["storm_events_count"] = 2
        transcode._record_quiet_job_outcome(
            ok=False, name="bad.mkv", auto_healed=True, chat_id=-1001
        )
        fired_3 = await transcode._maybe_send_run_recap(-1001)
        assert fired_3 is True
        assert len(sent_cards) == 1
        html = sent_cards[0][0][1]
        assert "Mission Complete" in html
        assert "Completed:</b> <code>2</code> | <b>Failed:</b> <code>1</code>" in html
        assert "bad.mkv" not in html  # largest input was ep2.mkv
        assert "ep2.mkv" in html
        assert "Auto-Healed (OOM):</b> <code>1</code>" in html
        assert "FloodWait Storms:</b> <code>2</code>" in html

        # Verify action buttons exist & callback data fits Telegram <=64B cap
        tele_btns = sent_cards[0][1].get("buttons") or []
        cb_datas = []
        for row in tele_btns:
            for b in row:
                cb_datas.append(_extract_cb_data(b))
                assert len(cb_datas[-1].encode("utf-8")) <= 64
        assert "hst_chart_all" in cb_datas
        assert "fail_all" in cb_datas
        assert "dsk_tmp" in cb_datas

        # Session counters reset cleanly
        assert transcode._ensure_run_session()["completed_count"] == 0
        assert transcode._ensure_run_session()["failed_count"] == 0


# ======================================================================
# #15 — 🏆 Records Tab in /history
# ======================================================================


class TestHistoryLifetimeRecords:
    @pytest.mark.asyncio
    async def test_lifetime_records_accumulate_and_render_callback(self, monkeypatch):
        monkeypatch.setattr(history_utils, "save2db2", AsyncMock())
        await history_utils.clear_encode_history()

        await history_utils.record_encode_history(
            name="small_clean.mkv",
            input_bytes=100 * 1024 * 1024,
            output_bytes=40 * 1024 * 1024,
            elapsed_s=20.0,
            codec="libx265",
            preset="anime10",
            media_seconds=600.0,
            avg_fps=62.5,
        )
        await history_utils.record_encode_history(
            name="huge_movie.mkv",
            input_bytes=4 * 1024**3,
            output_bytes=2 * 1024**3,
            elapsed_s=600.0,
            codec="libx265",
            preset="hevc720_10bit",
            media_seconds=7200.0,
            avg_fps=28.0,
        )

        lr = history_utils.ensure_history_dict()["lifetime_records"]
        assert lr["lifetime_jobs"] == 2
        assert lr["best_savings_pct"]["name"] == "small_clean.mkv"
        assert lr["best_savings_pct"]["value"] == 60.0
        assert lr["best_savings_bytes"]["name"] == "huge_movie.mkv"
        assert lr["best_savings_bytes"]["value"] == 2 * 1024**3
        assert lr["fastest_fps"]["name"] == "small_clean.mkv"
        assert lr["fastest_fps"]["value"] == 62.5
        assert lr["largest_input_bytes"]["name"] == "huge_movie.mkv"
        assert len(json.dumps(lr).encode("utf-8")) < 2048

        html, buttons = history_utils.format_history_records_report()
        assert "Lifetime Encode Records" in html
        assert "small_clean.mkv" in html
        assert "huge_movie.mkv" in html
        assert "62.5 fps" in html
        assert any(_extract_cb_data(b) == "hst_rec" for row in buttons for b in row)
        assert e_callbacks._resolve_callback_handler("hst_rec") is e_callbacks.history_stats_callback
        assert e_callbacks._resolve_callback_handler("hst_main") is e_callbacks.history_stats_callback

        # Verify /history callback renders hst_rec cleanly
        edited: list[str] = []
        monkeypatch.setattr(media_tools, "safe_callback_answer", AsyncMock())
        monkeypatch.setattr(
            media_tools,
            "edit_message",
            AsyncMock(side_effect=lambda q, txt, **kw: edited.append(txt)),
        )
        q = SimpleNamespace(
            from_user=SimpleNamespace(id=int(conf.OWNER.split()[0])),
            chat_instance="1",
            data=b"hst_rec",
            message=MagicMock(),
        )
        await media_tools.handle_history_stats_callback(None, q)
        assert len(edited) == 1 and "Lifetime Encode Records" in edited[0]


# ======================================================================
# #16 — Poison-File Auto-Escalation & Quarantine Guard
# ======================================================================


class TestPoisonFileQuarantine:
    @pytest.mark.asyncio
    async def test_oom_retries_once_then_quarantines_and_advances_queue(self, tmp_path, monkeypatch):
        monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)
        monkeypatch.setattr(conf, "FCHANNEL", 0)
        monkeypatch.setattr(conf, "LOG_CHANNEL", 0)
        monkeypatch.setattr(conf, "COMP_MODE", False)

        dl_dir = tmp_path / "downloads"
        enc_dir = tmp_path / "encode"
        dl_dir.mkdir()
        enc_dir.mkdir()
        poison_src = dl_dir / "poison_oom.mkv"
        good_src = dl_dir / "good_next.mkv"
        poison_src.write_bytes(b"P" * 2048)
        good_src.write_bytes(b"G" * 2048)

        ff_tmpl = tmp_path / "ff.txt"
        ff_tmpl.write_text('ffmpeg -i "{}" -c:v libx265 -crf 28 -threads 8 "{}" -y\n', encoding="utf-8")

        q1 = (21, 101)
        q2 = (21, 102)
        _bot.paused.clear()
        _bot.queue.clear()
        _bot.failed_jobs.clear()
        _bot.queue[q1] = ["poison_oom.mkv", (12345, MagicMock(id=101, media=True, empty=False)), ("", "", ("tg", "None"), None, (False, None))]
        _bot.queue[q2] = ["good_next.mkv", (12345, MagicMock(id=102, media=True, empty=False)), ("", "", ("tg", "None"), None, (False, None))]

        class _SeqDL:
            def __init__(self, target_path, fname):
                self.path = str(target_path)
                self.is_cancelled = False
                self.download_error = None
                self.dl_info = False
                self.name = fname

            async def start(self, *a, **kw):
                return self.path

            async def clean_download(self):
                pass

            def un_register(self, *a, **kw):
                pass

        def _make_dl(*_a, **_kw):
            cur_id = getattr(transcode.einfo, "queue_id", None)
            if cur_id == q1 or transcode.einfo.current == "poison_oom.mkv":
                return _SeqDL(poison_src, "poison_oom.mkv")
            return _SeqDL(good_src, "good_next.mkv")

        encode_calls: dict[str, int] = {"poison": 0, "good": 0}

        class _FakeEnc:
            def __init__(self, *_a, **_kw):
                self.process = SimpleNamespace(returncode=0)
                self.is_cancelled = False
                self._killed_by_watchdog = False
                self._stall_action = None
                self._progress_state = SimpleNamespace(fps=45.0, get_processed_seconds=lambda: 0.0)
                self._oom_fallback_used = False

            async def callback(self, *_a, **_kw):
                pass

            async def start(self, cmd, *_a, **_kw):
                joined = " ".join(str(x) for x in cmd)
                if "poison_oom.mkv" in joined:
                    encode_calls["poison"] += 1
                    self.process = SimpleNamespace(returncode=-9)
                else:
                    encode_calls["good"] += 1
                    self.process = SimpleNamespace(returncode=0)
                    out_p = enc_dir / "good_next.mkv"
                    out_p.write_bytes(b"E" * 1024)

            async def await_completion(self):
                return b"", (b"Killed" if self.process.returncode == -9 else b"")

            def get_stderr_text(self):
                return "Killed" if self.process.returncode == -9 else ""

        uploaded: list[str] = []

        async def _fake_upload(*, filepath, **_kw):
            from bot.workers.uploaders import coordinator as coord_mod

            uploaded.append(os.path.basename(filepath))
            return coord_mod.UploadStageResult(
                telegram=coord_mod.UploadResult(
                    destination="telegram",
                    success=True,
                    state="DONE",
                    message=SimpleNamespace(id=999, reply=AsyncMock()),
                )
            )

        monkeypatch.setattr("bot.utils.bot_utils.ffmpeg_file", str(ff_tmpl))
        monkeypatch.setattr(transcode, "ffmpeg_file", str(ff_tmpl))
        monkeypatch.setattr(transcode, "get_disk_guard_status", lambda *a, **kw: {"ok": True, "free_gb": 50.0})
        monkeypatch.setattr(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner")))
        monkeypatch.setattr(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None))
        monkeypatch.setattr(transcode.tg_gate, "safe_edit_message", AsyncMock())
        monkeypatch.setattr(transcode.tg_gate, "execute", AsyncMock(return_value=None))
        monkeypatch.setattr(transcode, "downloader", _make_dl)
        monkeypatch.setattr(transcode, "cache_dl", AsyncMock(return_value=False))
        monkeypatch.setattr(transcode, "validate_input_file", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(transcode, "validate_output_file", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(transcode, "get_file_duration", AsyncMock(return_value=120.0))
        monkeypatch.setattr(transcode, "probe_media_details", AsyncMock(return_value={"vcodec": "h264", "height": 720, "duration": 120.0, "fps": 30.0}))
        monkeypatch.setattr(transcode, "parse", AsyncMock(side_effect=lambda nm, *_a, **_kw: (nm, os.path.splitext(nm)[0])))
        monkeypatch.setattr(transcode, "another", AsyncMock(return_value=('ffmpeg -i "{}" -c:v libx265 -crf 28 -threads 8 "{}" -y', None, None)))
        monkeypatch.setattr(transcode, "safe_join_under", lambda base, nm: str((dl_dir if base == "downloads" else enc_dir) / os.path.basename(nm)))
        monkeypatch.setattr(transcode, "dynamicthumb", AsyncMock(return_value=("title", None, None, None)))
        monkeypatch.setattr(transcode, "custcap", AsyncMock(return_value="Cap"))
        monkeypatch.setattr(transcode, "save2db", AsyncMock())
        monkeypatch.setattr(transcode, "reply_message", AsyncMock(return_value=MagicMock(id=501)))
        monkeypatch.setattr(transcode, "edit_message", AsyncMock())
        monkeypatch.setattr(transcode, "report_encode_status", AsyncMock())
        monkeypatch.setattr(transcode, "forward_", AsyncMock())
        monkeypatch.setattr(transcode, "info", AsyncMock(return_value=None))
        monkeypatch.setattr(transcode, "record_encode_history", AsyncMock())
        monkeypatch.setattr(transcode, "file_exists", lambda p: bool(p) and p != transcode.mux_file and os.path.exists(p))
        monkeypatch.setattr(transcode, "encoder", _FakeEnc)
        monkeypatch.setattr(transcode, "upload_to_all", _fake_upload)
        monkeypatch.setattr(transcode.asyncio, "sleep", AsyncMock())

        # Run job #1 (poison file with OOM) -> must escalate ONCE (2 attempts total), quarantine, and advance to q2
        transcode.ejob.reset(force=True)
        await transcode.thing()
        assert encode_calls["poison"] == 2  # initial attempt + single OOM escalation
        assert q1 not in _bot.queue
        assert any(item["queue_id"] == q1 for item in _bot.failed_jobs)
        assert q2 in _bot.queue

        # Run job #2 immediately -> succeeds without being blocked by q1
        transcode.ejob.reset(force=True)
        await transcode.thing()
        assert encode_calls["good"] == 1
        assert uploaded == ["good_next.mkv"]
        assert q2 not in _bot.queue


# ======================================================================
# #19 — FloodWait Storm Auto-Quiet Cushion (tg_gate.py & telemetry.py)
# ======================================================================


class TestFloodWaitStormCushion:
    @pytest.mark.asyncio
    async def test_storm_threshold_cushion_throttles_progress_not_forced_and_expires(self, monkeypatch, caplog):
        gate = tg_gate_mod.TelegramGate(
            max_concurrent=2,
            min_interval=0.0,
            jitter=0.0,
            edit_min_interval=5.0,
            progress_min_interval=5.0,
            min_percent_diff=0.0,
        )
        t_cur = 1000.0
        monkeypatch.setattr(tg_gate_mod.time, "monotonic", lambda: t_cur)

        # Media-plane FloodWaits never trigger storm cushion
        for _ in range(6):
            await gate.record_flood_wait(5.0, method="get_file")
        assert gate.is_flood_storm_active() is False

        # 4 control-plane waits stay below threshold (5)
        for i in range(4):
            t_cur += 10.0
            await gate.record_flood_wait(3.0, method="edit")
        assert gate.is_flood_storm_active() is False

        # 5th control-plane wait triggers 15m cushion and logs once
        with caplog.at_level(logging.WARNING):
            t_cur += 10.0
            await gate.record_flood_wait(3.0, method="send_message")
        assert gate.is_flood_storm_active() is True
        assert "[tg_gate] FloodWait storm detected" in caplog.text
        st = gate.get_flood_storm_status()
        assert st["active"] is True and st["activations"] == 1 and st["remaining_s"] > 800.0

        # /health card surfaces active FloodWait cushion
        monkeypatch.setattr(telemetry, "conf", conf)
        orig_tg_ref = tg_gate_mod.tg_gate
        monkeypatch.setattr(tg_gate_mod, "tg_gate", gate)
        health_html, _ = telemetry.render_health_card()
        assert "FloodWait Cushion" in health_html
        monkeypatch.setattr(tg_gate_mod, "tg_gate", orig_tg_ref)

        # Non-forced progress edits get throttled to >= 60s while forced edits bypass cushion
        msg = SimpleNamespace(id=77, chat=SimpleNamespace(id=-1009), edit_text=AsyncMock(return_value=SimpleNamespace(id=77)))
        r1 = await gate.safe_edit_message(msg, "Progress: 10%", min_interval=5.0, force=False, priority=tg_gate_mod.PRIORITY_PROGRESS)
        assert r1 is not None
        t_cur += 20.0  # 20s later (> 5s normal min_interval, < 60s storm cushion) -> dropped!
        r2 = await gate.safe_edit_message(msg, "Progress: 20%", min_interval=5.0, force=False, priority=tg_gate_mod.PRIORITY_PROGRESS)
        assert r2 is None

        # Force=True terminal edit executes immediately even inside storm
        r_force = await gate.safe_edit_message(msg, "Completed!", min_interval=5.0, force=True, priority=tg_gate_mod.PRIORITY_P1_IMPORTANT)
        assert r_force is not None
        assert msg.edit_text.await_count == 2

        # After 900s, cushion expires and logs once on exit
        with caplog.at_level(logging.INFO):
            t_cur += 905.0
            assert gate.is_flood_storm_active() is False
            assert gate.is_flood_storm_active() is False
        assert caplog.text.count("15m low-chatter cushion expired") == 1
