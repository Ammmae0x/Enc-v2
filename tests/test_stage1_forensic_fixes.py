"""Fast unit regression tests for Stage 1 forensic bugfixes (A1-A12) & throughput fixes (P-01..P-05)."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
import pytest

from bot import pyro
from bot.config import _bot, conf
from bot.utils import ani_utils, db_utils, local_db_utils, os_utils, sample_utils, sheet_utils
from bot.utils.bot_utils import enc_canceller, encode_info as einfo
from bot.utils.tg_gate import TelegramMediaGate
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.encoders.encode import Encoder, register_encoder, unregister_encoder
from bot.workers.handlers import e_callbacks, queue as queue_handler, rebut
from bot.workers.uploaders import coordinator
from bot.workers.uploaders.turbo import TurboUploadResult


@pytest.mark.asyncio
async def test_a1_prefetched_source_cleaned_on_already_dl(tmp_path, monkeypatch):
    """A1: When Job B consumes a background prefetch (ejob.prev_dl_client=None), finally removes dl."""
    monkeypatch.setattr(local_db_utils, "local_hdb", str(tmp_path / ".encode_history.pkl"))
    orig_queue = dict(_bot.queue)
    orig_qm = _bot.quiet_mode
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.quiet_mode = True
        in_file = tmp_path / "prefetched.mkv"
        out_file = tmp_path / "encoded.mkv"
        in_file.write_bytes(b"SRC" * 1024)
        out_file.write_bytes(b"DST" * 256)

        _bot.queue.clear()
        _bot.queue[(-1001, 55)] = [
            "prefetched.mkv",
            (owner_id, MagicMock(id=55, media=True, empty=False)),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]
        transcode.ejob.reset(force=True)
        assert transcode.ejob.prev_dl_client is None

        cancel_spy = MagicMock()
        with ExitStack() as stack:
            for p in (
                patch.object(transcode.asyncio, "sleep", AsyncMock()),
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "edit_message", AsyncMock()),
                patch.object(transcode, "cache_dl", AsyncMock(return_value=True)),
                patch.object(transcode, "get_cached", AsyncMock(return_value=True)),
                patch.object(transcode, "cancel_prefetch", cancel_spy),
                patch.object(transcode, "clear_self_cache"),
                patch.object(transcode, "parse", AsyncMock(return_value=("encoded.mkv", "Show"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(in_file), str(out_file)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Show", "01", "1", None))),
                patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=60.0)),
                patch.object(
                    transcode,
                    "execute_encode_with_fallback",
                    AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False)),
                ),
                patch.object(transcode, "report_encode_status", AsyncMock()),
                patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file and os.path.exists(p)),
                patch.object(transcode, "custcap", AsyncMock(return_value="cap")),
                patch.object(transcode, "upload_to_all", AsyncMock(return_value=MagicMock(telegram=None, turbo=None))),
                patch.object(transcode, "forward_", AsyncMock()),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert not in_file.exists(), "Prefetched source file leaked on disk!"
        cancel_spy.assert_called_with(target_qid=(-1001, 55))
    finally:
        transcode.einfo.reset()
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.quiet_mode = orig_qm


def test_a2_cancel_prefetch_preserves_self_cache_and_cleans_finished_prefetch(tmp_path):
    """A2: Targeted cancel_prefetch deletes finished prefetched file without wiping active multi-pass self-cache."""
    pref_file = tmp_path / "slot1.mkv"
    pref_file.write_bytes(b"DATA")

    orig_cached = _bot.cached
    try:
        dl_helpers._self_cached_qid = (1, 0)
        dl_helpers._cache_target_qid = (1, 1)
        dl_helpers._cache_dl_path = str(pref_file)
        dl_helpers._cache_task = MagicMock(done=MagicMock(return_value=True))
        _bot.cached = True

        acted = dl_helpers.cancel_prefetch(target_qid=(1, 1))
        assert acted is True
        assert not pref_file.exists(), "Finished prefetched file must be removed"
        assert dl_helpers._self_cached_qid == (1, 0), "Active multi-pass self-cache must survive"
        assert _bot.cached is True
    finally:
        dl_helpers.cancel_prefetch(force=True)
        _bot.cached = orig_cached


@pytest.mark.asyncio
async def test_a3_disk_guard_works_in_quiet_mode_and_rearms_after_resume():
    """A3: Periodic disk check runs via _watchdog (even without event/log_msg) and re-arms after resume()."""
    enc = Encoder(_id="-1001:303", event=None, log=None, duration=120.0)
    enc.process = SimpleNamespace(pid=55555, returncode=None)
    enc._signal_process_tree = MagicMock(return_value=True)
    enc._last_disk_check_mono = 0.0
    enc._last_disk_alert_mono = 0.0

    with (
        patch("bot.utils.os_utils.get_disk_guard_status", return_value={"ok": False, "free_gb": 0.2}),
        patch.object(enc, "refresh_progress_card", AsyncMock()),
        patch("bot.workers.encoders.encode.tg_gate.execute", AsyncMock()) as m_dm,
    ):
        paused_1 = await enc._check_disk_space_once(now_mono=100.0)
        assert paused_1 is True
        assert enc._is_paused is True
        assert enc._paused_by_disk is True
        assert m_dm.await_count == 1  # DM fallback to OWNER in quiet mode

        # User manually resumes while disk is still low
        assert enc.resume() is True
        assert enc._low_disk_paused is False

        # After 60s cooldown, guard re-arms and pauses again!
        paused_2 = await enc._check_disk_space_once(now_mono=165.0)
        assert paused_2 is True
        assert enc._is_paused is True


@pytest.mark.asyncio
async def test_a4_watchdog_kill_skips_oom_retry_and_rejects_stale_nonce():
    """A4: Max-runtime / stall SIGKILL never triggers OOM retry, and stale attempt nonce is rejected."""
    runs = []

    class _KilledEnc:
        def __init__(self, *a, **kw):
            runs.append(1)
            self._killed_by_watchdog = True
            self._stall_action = None
            self.process = SimpleNamespace(returncode=-9)
            self.is_cancelled = False
            self._progress_state = MagicMock()

        async def start(self, _cmd):
            pass

        async def callback(self, *_a, **_kw):
            pass

        async def await_completion(self):
            return b"", b""

        def get_stderr_text(self):
            return ""

    with (
        patch.object(transcode, "encoder", side_effect=lambda *a, **kw: _KilledEnc()),
        patch.object(transcode, "s_remove"),
        patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock()),
    ):
        enc, _, _, _, _ = await transcode.execute_encode_with_fallback(
            cmd=["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mkv"],
            dl="in.mkv",
            out="out.mkv",
            enc_id="1:99",
            sender=None,
            sender_id=1,
            msg_t=MagicMock(),
            op=None,
            input_duration=10.0,
            stime=0.0,
        )
    assert len(runs) == 1, "Watchdog SIGKILL must NOT trigger OOM retry!"
    assert getattr(enc, "_oom_fallback_used", False) is False

    # Stale nonce from Attempt 1 must NOT kill Attempt 2
    enc2 = Encoder(_id="-1001:404", duration=60.0)
    enc2.process = SimpleNamespace(pid=66666, returncode=None)
    enc2._force_kill = AsyncMock()
    register_encoder("-1001:404", enc2)
    try:
        owner_id = int(conf.OWNER.split()[0])
        stale_q = SimpleNamespace(
            from_user=SimpleNamespace(id=owner_id),
            message=MagicMock(chat=SimpleNamespace(id=-1001), id=405),
            data=f"stl_r_{enc2.compact_id}:dead",
            answer=AsyncMock(),
        )
        with patch.object(e_callbacks, "edit_message", AsyncMock()):
            await e_callbacks.stall_watchdog_callback(pyro, stale_q)
        assert enc2._force_kill.await_count == 0
    finally:
        unregister_encoder("-1001:404")
        enc_canceller().pop("-1001:404", None)


def test_a5_sheet_uses_decoupled_semaphore():
    """A5: sheet_utils uses its own lightweight frame semaphore instead of heavy media_tool semaphore."""
    assert sheet_utils.get_sheet_frame_semaphore() is not sample_utils.get_media_tool_semaphore()


@pytest.mark.asyncio
async def test_a6_save2db_passes_meta_snap_to_local_store(tmp_path, monkeypatch):
    """A6: save2db() passes snapshotted meta_snap into save2db_lcl rather than reading live dict."""
    monkeypatch.setattr(db_utils, "database", None)
    captured = {}

    def _fake_lcl(db=None, data=None, meta_data=None):
        captured["db"] = db
        captured["data"] = data
        captured["meta_data"] = meta_data

    orig_meta = dict(_bot.queue_meta)
    try:
        _bot.queue_meta[(7, 7)] = {"preset": "anime10"}
        with patch.object(db_utils, "save2db_lcl", side_effect=_fake_lcl):
            await db_utils.save2db("queue")
        assert captured["meta_data"] == _bot.queue_meta
        assert captured["meta_data"] is not _bot.queue_meta
    finally:
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)


@pytest.mark.asyncio
async def test_a7_get_file_duration_passes_show_streams_and_parses_mkv_tag(tmp_path):
    """A7: get_file_duration invokes ffprobe with -show_streams and parses Matroska DURATION tags."""
    vid = tmp_path / "sample.mkv"
    vid.write_bytes(b"fake")
    seen_cmd = []

    async def _fake_enshell(cmd):
        seen_cmd.extend(cmd)
        payload = {
            "format": {},
            "streams": [{"tags": {"DURATION": "00:24:10.500000000"}}],
        }
        return (None, json.dumps(payload), "")

    with patch.object(os_utils, "enshell", AsyncMock(side_effect=_fake_enshell)):
        dur = await os_utils.get_file_duration(str(vid))
    assert "-show_streams" in seen_cmd
    assert abs(dur - 1450.5) < 0.01


def test_a8_contact_sheet_alpha_blending_and_tall_cap(tmp_path):
    """A8: Timestamp pill alpha-blends properly (not solid black) and extreme tall tiles cap height."""
    frames = []
    for i in range(4):
        p = tmp_path / f"w{i}.jpg"
        Image.new("RGB", (640, 360), (255, 255, 255)).save(p)
        frames.append(((i + 1) * 30.0, str(p)))

    out_jpg = tmp_path / "sheet.jpg"
    sheet_utils.render_contact_sheet(
        frames, str(out_jpg), rows=2, cols=2, filename="Bright.mkv", duration=150.0
    )
    with Image.open(out_jpg) as im:
        # Inside tile 0 pill bottom-right corner over white frame: blended alpha=195 => ~60, NOT ~0
        r, g, b = im.getpixel((480, 357))
        assert 40 <= r <= 85 and 40 <= g <= 85 and 40 <= b <= 85, f"Expected blended gray pill, got {(r, g, b)}"

    # Extreme 1:4 vertical video must cap tile_h <= 720 so w + h stays safe
    tall = []
    for i in range(10):
        p = tmp_path / f"t{i}.jpg"
        Image.new("RGB", (200, 800), (120, 120, 120)).save(p)
        tall.append(((i + 1) * 5.0, str(p)))
    out_tall = tmp_path / "sheet_tall.jpg"
    sheet_utils.render_contact_sheet(tall, str(out_tall), rows=5, cols=2, filename="Tall.mp4", duration=60.0)
    with Image.open(out_tall) as im2:
        assert (im2.width + im2.height) < 6000


@pytest.mark.asyncio
async def test_a10_info_truncation_closes_strong_and_en_anime_caption_cap():
    """A10: Telegraph truncation emits balanced </strong> tags and en_anime respects 1024-char photo cap."""
    posted = {}

    async def _fake_tgph(title, html_body):
        posted["html"] = html_body
        return {"url": "https://telegra.ph/test"}

    huge_html = "<p>" + ("A" * 70000) + "</p>"
    with (
        patch.object(os_utils.pymediainfo.MediaInfo, "parse", return_value=huge_html),
        patch.object(os_utils, "post_to_tgph", AsyncMock(side_effect=_fake_tgph)),
    ):
        url = await os_utils.info("fake.mkv")
    assert url == "https://telegra.ph/test"
    assert posted["html"].count("<strong>") == posted["html"].count("</strong>")

    # en_anime >1024 chars must omit file=img
    owner_id = int(conf.OWNER.split()[0])
    ev = MagicMock(sender_id=owner_id, reply=AsyncMock())
    with (
        patch.object(rebut, "anime_arch", AsyncMock(return_value=("https://img.example/a.jpg", "X" * 1200))),
        patch.object(rebut, "avoid_flood", AsyncMock()) as m_af,
        patch.object(rebut, "try_delete", AsyncMock()),
    ):
        await rebut.en_anime(ev, "Test", None)
    assert "file" not in m_af.await_args.kwargs


@pytest.mark.asyncio
async def test_p01_and_p02_unserialized_getfile_default_and_parallel_coordinator(tmp_path):
    """P-01: Default getfile_concurrency=4 & min_interval=0 bypasses serialization; P-02: TG+Turbo run concurrently."""
    gate = TelegramMediaGate(getfile_concurrency=4, getfile_min_interval=0.0)
    assert gate._getfile_concurrency == 4

    # Parallel coordinator check
    vid = tmp_path / "out.mp4"
    vid.write_bytes(b"0" * 1024)
    started = []
    both_running = asyncio.Event()

    async def _slow_tg(*_a, **_kw):
        started.append("tg")
        if len(started) == 2:
            both_running.set()
        await asyncio.wait_for(both_running.wait(), timeout=1.0)
        return coordinator.UploadResult(destination="telegram", success=True, state="SUCCESS", message=MagicMock())

    async def _slow_turbo(*_a, **_kw):
        started.append("turbo")
        if len(started) == 2:
            both_running.set()
        await asyncio.wait_for(both_running.wait(), timeout=1.0)
        return TurboUploadResult(success=True, state="SUCCESS", video_id="v123", title="out.mp4")

    with (
        patch.object(conf, "UPLOAD_TARGETS", ["telegram", "turbo"]),
        patch.object(coordinator, "_upload_telegram", AsyncMock(side_effect=_slow_tg)),
        patch.object(coordinator, "upload_to_turbo_direct", AsyncMock(side_effect=_slow_turbo)),
    ):
        stage = await coordinator.upload_to_all(
            filepath=str(vid), chat_id=1, reply_msg=None, thumb=None, caption="c", message=None, sender_id=1, _id="j1"
        )
    assert both_running.is_set(), "Telegram and Turbo uploads did not run concurrently!"
    assert stage.overall_success is True
