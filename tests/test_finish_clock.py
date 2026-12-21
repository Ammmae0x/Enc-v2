"""Stage 1 tests: Cairo 12-hour completion clock, UI adapters, and /logs inspection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from pyrogram.enums import ButtonStyle, ParseMode
from pyrogram.types import InlineKeyboardMarkup

from bot.utils import os_utils, time_utils, ui_utils
from bot.utils.msg_utils import (
    _extract_button_payload,
    convert_buttons_to_pyrogram,
    convert_buttons_to_telethon,
)
from bot.utils.pyro_compat import types as tl_types
from bot.utils.tg_gate import (
    _has_pyrogram_buttons,
    _prepare_edit_call_kwargs,
    normalize_parse_mode,
)
from bot.workers.handlers import rebut


def test_format_finish_clock_same_day_midnight_and_multiday():
    tz = ZoneInfo("Africa/Cairo")
    base = datetime(2026, 3, 15, 14, 23, 0, tzinfo=tz)  # 02:23 PM EET

    assert time_utils.format_finish_clock(42 * 60, now=base, tz=tz) == "3:05 PM"

    late = datetime(2026, 3, 15, 22, 0, 0, tzinfo=tz)  # 10:00 PM EET
    assert time_utils.format_finish_clock(3 * 3600 + 15 * 60, now=late, tz=tz) == "Tomorrow 1:15 AM"

    assert time_utils.format_finish_clock(48 * 3600 + 3600, now=base, tz=tz) == "+2d 3:23 PM"


def test_cairo_dst_spring_forward_and_fall_back():
    tz = ZoneInfo("Africa/Cairo")
    # 2026 spring forward in Egypt: last Friday of April (2026-04-24 00:00 EET -> 01:00 EEST = 2026-04-23 22:00 UTC)
    before_spring = datetime(2026, 4, 23, 21, 55, 0, tzinfo=UTC).astimezone(tz)
    assert time_utils.format_finish_clock(600, now=before_spring, tz=tz) == "Tomorrow 1:05 AM"

    # 2026 fall back in Egypt: last Thursday of October 24:00 EEST -> 23:00 EET (2026-10-29 21:00 UTC)
    before_fall = datetime(2026, 10, 29, 20, 55, 0, tzinfo=UTC).astimezone(tz)
    assert time_utils.format_finish_clock(600, now=before_fall, tz=tz) == "11:05 PM"


def test_egypt_rule_tz_fallback_when_zoneinfo_unavailable(monkeypatch):
    def _boom(_name):
        raise time_utils.ZoneInfoNotFoundError("no tzdata")

    time_utils.get_display_tz.cache_clear()
    try:
        monkeypatch.setattr(time_utils, "ZoneInfo", _boom)
        tz = time_utils.get_display_tz("Africa/Cairo")
        assert isinstance(tz, time_utils._EgyptRuleTZ)
        winter_dt = datetime(2026, 1, 15, 10, 0, tzinfo=UTC).astimezone(tz)
        summer_dt = datetime(2026, 7, 15, 10, 0, tzinfo=UTC).astimezone(tz)
        assert winter_dt.utcoffset() == timedelta(hours=2)
        assert summer_dt.utcoffset() == timedelta(hours=3)
    finally:
        time_utils.get_display_tz.cache_clear()


def test_format_eta_value_and_line_edge_cases():
    tz = ZoneInfo("Africa/Cairo")
    base = datetime(2026, 3, 15, 14, 0, 0, tzinfo=tz)

    assert time_utils.format_eta_value(None, now=base, tz=tz) == ("N/A", "")
    assert time_utils.format_eta_value(-5, now=base, tz=tz) == ("N/A", "")
    assert time_utils.format_eta_value(float("nan"), now=base, tz=tz) == ("N/A", "")
    assert time_utils.format_eta_value(100, paused=True, now=base, tz=tz) == ("00:01:40", " (Paused ⏸)")
    assert time_utils.format_eta_value(100, show_clock=False, now=base, tz=tz) == ("00:01:40", "")
    assert time_utils.format_eta_line(100, paused=True, now=base, tz=tz) == "00:01:40 (Paused)"
    assert time_utils.format_eta_line(100, short=True, now=base, tz=tz) == "00:01:40 → 2:01 PM"


def test_ui_button_and_cross_client_style_and_copy_adapters():
    btn_pause = ui_utils.ui_button("Pause", data=b"pause0", style="primary", icon=531234567)
    btn_cancel = ui_utils.ui_button("Cancel", data=b"cancel0", style="danger")
    btn_copy = ui_utils.ui_button("Copy Name", copy_text="show_01.mkv", style="success")
    btn_url = ui_utils.ui_button("Docs", url="https://example.com", style="primary")

    text, kind, val, extra = _extract_button_payload(btn_copy)
    assert (text, kind, val) == ("Copy Name", "copy", "show_01.mkv")
    assert extra.get("style") == "success"

    pyro_markup = convert_buttons_to_pyrogram([[btn_pause, btn_cancel], [btn_copy, btn_url]])
    assert isinstance(pyro_markup, InlineKeyboardMarkup)
    p0, p1 = pyro_markup.inline_keyboard[0]
    p2, p3 = pyro_markup.inline_keyboard[1]
    assert p0.style == ButtonStyle.PRIMARY
    assert p0.icon_custom_emoji_id == "531234567"
    assert p1.style == ButtonStyle.DANGER
    assert p2.copy_text.text == "show_01.mkv"
    assert p2.style == ButtonStyle.SUCCESS
    assert p3.url == "https://example.com"
    assert p3.style == ButtonStyle.PRIMARY

    # Roundtrip back to Telethon
    assert _has_pyrogram_buttons(pyro_markup) is True
    assert _has_pyrogram_buttons([[p2]]) is True
    assert _has_pyrogram_buttons([[btn_copy]]) is False

    tele_rows = convert_buttons_to_telethon(pyro_markup)
    copy_btn = tele_rows[1][0]
    if hasattr(tl_types, "KeyboardInlineButton") and isinstance(copy_btn, tl_types.KeyboardInlineButton):
        assert isinstance(copy_btn.type, tl_types.InlineButtonTypeCopy)
    else:
        assert isinstance(copy_btn, tl_types.KeyboardButtonCopy)
    assert ui_utils.get_button_copy_text(copy_btn) == "show_01.mkv"
    assert copy_btn.style.bg_success is True
    assert tele_rows[0][0].style.bg_primary is True
    assert tele_rows[0][0].style.icon == 531234567


def test_parse_mode_and_disable_preview_normalization():
    class _FakePyroMsg:
        __module__ = "pyrogram.types.messages_and_media.message"

        def edit_text(self, *args, **kwargs):
            pass

        def edit_caption(self, *args, **kwargs):
            pass

    class _FakeTeleMsg:
        __module__ = "telethon.tl.custom.message"

        def edit(self, *args, **kwargs):
            pass

    pm = _FakePyroMsg()
    tm = _FakeTeleMsg()

    _, pyro_kw = _prepare_edit_call_kwargs(
        pm, "<b>hi</b>", None, pm.edit_text, {"parse_mode": "html", "disable_preview": True}
    )
    assert pyro_kw["parse_mode"] == ParseMode.HTML
    assert pyro_kw["disable_web_page_preview"] is True

    # edit_caption must never receive disable_web_page_preview
    _, cap_kw = _prepare_edit_call_kwargs(
        pm, "<b>cap</b>", None, pm.edit_caption, {"parse_mode": "html", "disable_preview": True}
    )
    assert cap_kw["parse_mode"] == ParseMode.HTML
    assert "disable_web_page_preview" not in cap_kw

    _, tele_kw = _prepare_edit_call_kwargs(
        tm, "<b>hi</b>", None, tm.edit, {"parse_mode": "html", "disable_preview": True}
    )
    assert tele_kw["parse_mode"] == "html"
    assert tele_kw["link_preview"] is False
    assert normalize_parse_mode("md", True) == ParseMode.MARKDOWN


def test_download_progress_qbit_sentinel_and_aria2_timedelta():
    from bot.workers.downloaders.download import Downloader

    # Unit check on timedelta & 8640000 conversion formula matching download.py
    dl_aria = SimpleNamespace(eta=timedelta(seconds=95), completed_length=100, download_speed=10, total_length=1000)
    raw_eta = getattr(dl_aria, "eta", None)
    assert hasattr(raw_eta, "total_seconds")
    assert int(raw_eta.total_seconds()) == 95

    dl_qbit_unknown = SimpleNamespace(eta=8640000)
    raw_q = getattr(dl_qbit_unknown, "eta", None)
    q_eta = int(raw_q) if isinstance(raw_q, (int, float)) and 0 <= raw_q < 8640000 else None
    assert q_eta is None
    assert time_utils.format_eta_value(q_eta) == ("N/A", "")
    assert callable(getattr(Downloader, "progress_for_pyrogram", None))


def test_ui_utils_html_expandable_and_progress_bar():
    assert ui_utils.html_escape("Show <01> & [1080p]") == "Show &lt;01&gt; &amp; [1080p]"
    quote = ui_utils.expandable_quote("Line <1>\nLine <2>")
    assert quote == "<blockquote expandable>Line &lt;1&gt;\nLine &lt;2&gt;</blockquote>"
    bar = ui_utils.render_progress_bar(50.0, width=10)
    assert len(bar) == 12  # '[' + 10 chars + ']'


def test_log_helpers_and_parse_logs_command(tmp_path):
    log_path = tmp_path / "Logs.txt"
    log_path.write_text(
        "\n".join(
            [
                "01-Jan-26 12:00:00 - bot - INFO - Bot started",
                "01-Jan-26 12:00:05 - bot - WARNING - Slow disk write",
                "01-Jan-26 12:00:10 - bot - INFO - [Encoder] Milestone 50% | enc_id=1",
                "01-Jan-26 12:00:15 - bot - ERROR - Encode failed cleanly",
                "Traceback (most recent call last):",
                '  File "bot/workers/encoders/encode.py", line 10, in start',
                "RuntimeError: boom",
                "01-Jan-26 12:00:20 - bot - INFO - Recovered cleanly",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert os_utils.read_last_n_lines(str(log_path), 2).splitlines() == [
        "RuntimeError: boom",
        "01-Jan-26 12:00:20 - bot - INFO - Recovered cleanly",
    ]

    errs, count = os_utils.read_filtered_log_lines(str(log_path), mode="errors", limit=20)
    assert count == 3
    assert "Slow disk write" in errs
    assert "Traceback (most recent call last):" in errs
    assert "RuntimeError: boom" in errs
    assert "Recovered cleanly" not in errs

    grepped, gcount = os_utils.read_filtered_log_lines(
        str(log_path), mode="grep", query="milestone", limit=20
    )
    assert gcount == 1
    assert "Milestone 50%" in grepped

    summary = os_utils.summarize_log_file(str(log_path), max_recent=5)
    assert summary["total_lines"] == 8
    assert summary["info_count"] == 3
    assert summary["warning_count"] == 1
    assert summary["error_count"] == 1
    assert len(summary["recent_issues"]) == 2

    assert rebut._parse_logs_command("-t 25") == ("tail", 25, "")
    assert rebut._parse_logs_command("-t") == ("tail", 30, "")
    assert rebut._parse_logs_command("-e 15") == ("errors", 15, "")
    assert rebut._parse_logs_command("-g flood wait") == ("grep", 30, "flood wait")
    assert rebut._parse_logs_command("-s") == ("summary", 0, "")
    assert rebut._parse_logs_command("50") == ("tail", 50, "")
    assert rebut._parse_logs_command("-z") == ("help", 0, "")


@pytest.mark.asyncio
async def test_getlogs_summary_and_tail_fix(tmp_path):
    log_path = tmp_path / "Logs.txt"
    log_path.write_text(
        "01-Jan-26 12:00:00 - bot - INFO - line1\n"
        "01-Jan-26 12:00:01 - bot - INFO - line2\n"
        "01-Jan-26 12:00:02 - bot - WARNING - warn1\n",
        encoding="utf-8",
    )
    event = MagicMock()
    event.sender_id = 123456789
    event.reply = AsyncMock()
    event.respond = AsyncMock()
    event.delete = AsyncMock()

    with (
        patch.object(rebut, "log_file_name", str(log_path)),
        patch.object(rebut, "user_is_owner", return_value=True),
        patch.object(rebut, "reply_message", AsyncMock()) as mock_reply,
    ):
        await rebut.getlogs(event, "-t 2", None)
        sent_html = mock_reply.await_args.args[1]
        assert "line2" in sent_html
        assert "warn1" in sent_html
        assert "line1" not in sent_html  # Off-by-one fixed: exact last 2 lines

        await rebut.getlogs(event, "-s", None)
        sum_html = mock_reply.await_args.args[1]
        assert "Bot Log Summary" in sum_html
        assert "WARN:</b> <code>1</code>" in sum_html


@pytest.mark.parametrize(
    ("month", "day", "expected"),
    [(4, 23, "Tomorrow 2:30 AM"), (10, 29, "Tomorrow 12:30 AM")],
)
def test_overnight_encode_window_eta_counts_real_hours_across_clock_change(month, day, expected):
    tz = ZoneInfo("Africa/Cairo")
    now = datetime(2026, month, day, 22, 30, tzinfo=tz)
    assert time_utils.project_finish_clock_with_window(
        3 * 3600, now=now, tz=tz, window_cfg={"start": "21:00", "end": "05:00"}
    ) == expected


def test_encode_window_eta_opens_at_clock_jump_over_nonexistent_start():
    tz = ZoneInfo("Africa/Cairo")
    now = datetime(2026, 4, 23, 23, 30, tzinfo=tz)
    assert time_utils.project_finish_clock_with_window(
        15 * 60, now=now, tz=tz, window_cfg={"start": "00:30", "end": "02:30"}
    ) == "Tomorrow 1:15 AM"


def test_encode_window_eta_uses_both_occurrences_of_repeated_hour():
    tz = ZoneInfo("Africa/Cairo")
    now = datetime(2026, 10, 29, 23, 20, tzinfo=tz, fold=0)
    assert time_utils.project_finish_clock_with_window(
        30 * 60, now=now, tz=tz, window_cfg={"start": "23:00", "end": "23:30"}
    ) == "11:20 PM"


@pytest.mark.parametrize(
    ("month", "day", "expected"),
    [(4, 23, "ETA 2026-04-24 02:30 EEST"), (10, 29, "ETA 2026-10-30 00:30 EET")],
)
def test_queue_forecast_adds_elapsed_time_across_clock_change(monkeypatch, month, day, expected):
    from bot.utils import queue_intel

    tz = ZoneInfo("Africa/Cairo")
    now = datetime(2026, month, day, 22, 30, tzinfo=tz)

    class FixedClock(datetime):
        @classmethod
        def now(cls, requested_tz):
            return now.astimezone(requested_tz)

    monkeypatch.setattr(queue_intel, "datetime", FixedClock)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: tz)
    rows = [{"media_seconds": 3 * 3600, "size_bytes": 1000}]
    assert expected in queue_intel.forecast(rows, [])
