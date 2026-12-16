"""Fast unit tests for Stage 4: E-22 /history stats & Pillow chart, E-23 /testcmd validator & --check guards."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
import pytest

from bot import pyro
from bot.config import _bot, conf
from bot.utils import history_utils, preset_utils, sample_utils, ui_utils
from bot.workers.handlers import e_callbacks, manage, media_tools


def test_e22_history_analytics_timeframes_breakdown_and_chart(tmp_path):
    """E-22: compute_history_analytics filters 7d/30d/all, ranks best/worst, groups by preset, and renders PNG chart."""
    orig = dict(_bot.encode_history)
    now = 1_800_000_000.0
    try:
        _bot.encode_history = {
            "total_jobs": 3,
            "total_input_bytes": 6_000_000_000,
            "total_output_bytes": 2_200_000_000,
            "total_elapsed_s": 900.0,
            "records": [
                {
                    "name": "Old_Ep01.mkv",
                    "input_bytes": 2_000_000_000,
                    "output_bytes": 1_000_000_000,
                    "saved_pct": 50.0,
                    "encode_seconds": 300.0,
                    "media_seconds": 600.0,
                    "preset": "fast720",
                    "timestamp": now - (40 * 86400),  # older than 30d
                },
                {
                    "name": "Mid_Ep02.mkv",
                    "input_bytes": 2_000_000_000,
                    "output_bytes": 700_000_000,
                    "saved_pct": 65.0,
                    "encode_seconds": 300.0,
                    "media_seconds": 600.0,
                    "preset": "anime10",
                    "timestamp": now - (12 * 86400),  # inside 30d, outside 7d
                },
                {
                    "name": "Fresh_Ep03.mkv",
                    "input_bytes": 2_000_000_000,
                    "output_bytes": 500_000_000,
                    "saved_pct": 75.0,
                    "encode_seconds": 300.0,
                    "media_seconds": 900.0,
                    "preset": "svtav1",
                    "timestamp": now - (2 * 86400),  # inside 7d
                },
            ],
        }

        st_7 = history_utils.compute_history_analytics("7d", now_ts=now)
        assert st_7["count"] == 1
        assert st_7["saved_pct"] == 75.0
        assert st_7["avg_speed_x"] == 3.0

        st_30 = history_utils.compute_history_analytics("30d", now_ts=now)
        assert st_30["count"] == 2
        assert st_30["best"]["name"] == "Fresh_Ep03.mkv"
        assert st_30["worst"]["name"] == "Mid_Ep02.mkv"

        st_all = history_utils.compute_history_analytics("all", now_ts=now)
        assert st_all["count"] == 3
        assert {g["label"] for g in st_all["groups"]} == {"fast720", "anime10", "svtav1"}

        html, btns = history_utils.format_history_stats_report("all", now_ts=now)
        assert "Encode Analytics" in html
        assert "svtav1" in html and "anime10" in html
        cb_all = [ui_utils.get_button_data(b) for row in btns for b in row]
        assert b"hst_w_7d" in cb_all and b"hst_chart_all" in cb_all

        # Render dark-theme PNG chart via Pillow
        chart_path = str(tmp_path / "analytics.png")
        out = history_utils.render_history_chart(chart_path, "all", now_ts=now)
        assert os.path.isfile(out)
        with Image.open(out) as im:
            assert im.size == (960, 520)
    finally:
        _bot.encode_history = orig


@pytest.mark.asyncio
async def test_e22_history_stats_callback_registered_and_routes():
    """E-22: hst_* callback is registered in Telethon router & registry and edits stats card cleanly."""
    assert e_callbacks._resolve_callback_handler("hst_w_7d") is e_callbacks.history_stats_callback
    assert "hst_" in e_callbacks.get_callback_registry()["media_tool_handlers"]

    owner_id = int(conf.OWNER.split()[0])
    q = SimpleNamespace(
        from_user=SimpleNamespace(id=owner_id),
        message=MagicMock(chat=SimpleNamespace(id=-1001), id=88),
        data="hst_w_30d",
        answer=AsyncMock(),
    )
    with patch.object(media_tools, "edit_message", AsyncMock()) as m_edit:
        await media_tools.handle_history_stats_callback(pyro, q)
    assert m_edit.await_count == 1
    assert "Last 30 Days" in m_edit.await_args.args[1]


@pytest.mark.asyncio
async def test_e23_validate_ffmpeg_template_pass_fail_and_check_guards(tmp_path):
    """E-23: validate_ffmpeg_template validates commands (mocked exec), rejects bad syntax, and gates /set --check."""
    # 1. Static validation rejections (instant, no subprocess)
    ok_empty, _, err_empty = await preset_utils.validate_ffmpeg_template("")
    assert ok_empty is False and "empty" in err_empty.lower()

    ok_sh, _, err_sh = await preset_utils.validate_ffmpeg_template("bash myscript.sh {} {}")
    assert ok_sh is False and "ffmpeg" in err_sh.lower()

    ok_no_ph, _, err_no_ph = await preset_utils.validate_ffmpeg_template("ffmpeg -i in.mkv out.mkv")
    assert ok_no_ph is False and "{}" in err_no_ph

    # 2. Mocked successful 2-step lavfi + template dry-run
    call_idx = 0

    async def _fake_exec_ok(argv, timeout=12.0):
        nonlocal call_idx
        call_idx += 1
        # Write non-empty target output path (the last non-flag token before -y or last token)
        target = argv[-2] if argv[-1] == "-y" else argv[-1]
        with open(target, "wb") as fh:
            fh.write(b"FAKE_MEDIA_OK" * 16)
        return (0, "", "")

    with patch.object(sample_utils, "run_subprocess_exec", AsyncMock(side_effect=_fake_exec_ok)):
        ok, elapsed, msg = await preset_utils.validate_ffmpeg_template(
            'ffmpeg -i "{}" -c:v libx265 -crf 24 "{}" -y'
        )
    assert ok is True and call_idx == 2 and "Validated" in msg and "libx265" in msg

    # 3. Mocked FFmpeg error extraction (bad encoder name)
    call_idx2 = 0

    async def _fake_exec_err(argv, timeout=12.0):
        nonlocal call_idx2
        call_idx2 += 1
        if call_idx2 == 1:
            with open(argv[-1], "wb") as fh:
                fh.write(b"SYNTH" * 16)
            return (0, "", "")
        return (1, "", "ffmpeg version 6.1\nUnknown encoder 'libx999_bad'\nConversion failed!\n")

    with patch.object(sample_utils, "run_subprocess_exec", AsyncMock(side_effect=_fake_exec_err)):
        ok_bad, _, reason = await preset_utils.validate_ffmpeg_template(
            'ffmpeg -i "{}" -c:v libx999_bad "{}" -y'
        )
    assert ok_bad is False and ("Unknown encoder" in reason or "Conversion failed" in reason)

    # 4. /set --check blocks saving on failed dry-run
    owner_id = int(conf.OWNER.split()[0])
    ev = MagicMock(sender_id=owner_id, chat_id=owner_id, is_reply=False)
    sent_msgs = []
    with (
        patch.object(preset_utils, "validate_ffmpeg_template", AsyncMock(return_value=(False, 0.3, "Unknown encoder 'bad'"))),
        patch.object(manage, "atomic_write_text") as m_write,
        patch.object(manage, "reply_message", AsyncMock(side_effect=lambda _e, txt, **_k: sent_msgs.append(txt))),
    ):
        await manage.change(ev, '--check ffmpeg -i "{}" -c:v bad "{}" -y', None)
    assert m_write.call_count == 0
    assert sent_msgs and "Not Saved" in sent_msgs[-1]
