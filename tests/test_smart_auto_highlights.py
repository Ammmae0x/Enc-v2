"""Tests for Smart Adaptive Auto-Highlights Reel synced with 10-screenshot gallery."""

from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import sample_utils, screenshot_utils
from bot.workers.handlers import media_tools


def test_compute_auto_sample_plan_guard_and_tiers():
    # Guard skips None, <= 0, NaN, and durations below default 90s threshold
    assert sample_utils.compute_auto_sample_plan(None, min_duration=90) is None
    assert sample_utils.compute_auto_sample_plan(0.0, min_duration=90) is None
    assert sample_utils.compute_auto_sample_plan(-15.0, min_duration=90) is None
    assert sample_utils.compute_auto_sample_plan(float("nan"), min_duration=90) is None
    assert sample_utils.compute_auto_sample_plan(89.9, min_duration=90) is None

    # Tier 1: 2m (120s) -> 4 clips x 5s (~20s)
    p_2m = sample_utils.compute_auto_sample_plan(120.0, min_duration=90)
    assert p_2m == (4, 5.0)

    # Tier 1b: 4m (240s) -> 5 clips x 5s (25s)
    p_4m = sample_utils.compute_auto_sample_plan(240.0, min_duration=90)
    assert p_4m == (5, 5.0)

    # Tier 2: 8m (480s) -> 7 clips x 6s (42s)
    p_8m = sample_utils.compute_auto_sample_plan(480.0, min_duration=90)
    assert p_8m == (7, 6.0)

    # Tier 2b: 12m (720s) -> 8 clips x 5.5s (44s)
    p_12m = sample_utils.compute_auto_sample_plan(720.0, min_duration=90)
    assert p_12m == (8, 5.5)

    # Tier 3: 45m (2700s) -> 10 clips x 6s = 60s
    p_45m = sample_utils.compute_auto_sample_plan(2700.0, min_duration=90)
    assert p_45m == (10, 6.0)

    # Lowered min duration (25s clip with min=10s) clamps cleanly <= 25% & < usable window
    p_tiny = sample_utils.compute_auto_sample_plan(25.0, min_duration=10)
    assert p_tiny is not None
    n_tiny, c_tiny = p_tiny
    assert n_tiny >= 1 and c_tiny >= 1.0
    assert (n_tiny * c_tiny) <= 25.0 * 0.25 + 0.05
    assert (n_tiny * c_tiny) < 25.0 * 0.9


@pytest.mark.parametrize("duration_s,exp_count", [(120.0, 4), (480.0, 7), (2700.0, 10)])
def test_synced_segments_match_screenshot_timestamps_and_never_overlap(duration_s, exp_count):
    opts, plan = sample_utils.build_auto_sample_options(duration_s, "-res 720 -q 26", min_duration=90)
    assert opts is not None and plan is not None
    assert plan[0] == exp_count
    assert opts.sync_timestamps is True

    segs = sample_utils.compute_sample_segments(duration_s, opts)
    shots = screenshot_utils.calculate_screenshot_timestamps(duration_s, count=exp_count)

    assert len(segs) == exp_count == len(shots)
    usable_start = duration_s * 0.05
    usable_end = duration_s * 0.95
    for idx, ((st, dur), shot_ts) in enumerate(zip(segs, shots)):
        assert usable_start <= st < st + dur <= usable_end
        mid = st + dur / 2.0
        assert mid == pytest.approx(shot_ts, abs=0.02)
        if idx > 0:
            prev_st, prev_dur = segs[idx - 1]
            assert st >= prev_st + prev_dur


def test_format_auto_sample_caption_matches_spec():
    cap = sample_utils.format_auto_sample_caption(
        "Show - 01.mkv",
        6135.0,  # 01:42:15
        10,
        6.0,
        segments=[(100.0, 6.0)] * 10,
    )
    assert "Highlight Reel" in cap
    assert "10 × 6s ≈ 60s" in cap
    assert "Source:" in cap
    assert "01:42:15" in cap


@pytest.mark.asyncio
async def test_synced_montage_audioless_odd_dims_and_drawtext_fallback(tmp_path):
    src = tmp_path / "odd_silent.mkv"
    src.write_bytes(b"MKV")
    font = tmp_path / "font.ttf"
    font.write_bytes(b"TTF")
    work = tmp_path / "work"

    opts, _ = sample_utils.build_auto_sample_options(2700.0, "-res 720 -q 26", min_duration=90)
    opts.font_path = str(font)
    calls = []

    async def fake_exec(argv, timeout=300.0):
        calls.append(argv)
        if "-vf" in argv and "drawtext=" in argv[argv.index("-vf") + 1]:
            return 1, "", "No such filter: 'drawtext'"
        Path(argv[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(argv[-1]).write_bytes(b"MP4CHUNK")
        return 0, "", ""

    silent_odd_meta = {
        "duration": 2700.0,
        "width": 1279,
        "height": 719,
        "size_bytes": 400_000_000,
        "has_audio": False,
        "audio_streams": [],
        "chapters": [],
    }
    with patch("bot.utils.sample_utils.run_subprocess_exec", side_effect=fake_exec):
        out_p, segs, fallback = await sample_utils.generate_sample_montage(
            str(src), str(work), opts, output_name="odd_silent.mkv", prefetched_meta=silent_odd_meta
        )
    assert fallback is True
    assert len(segs) == 10
    assert Path(out_p).is_file()
    seg_calls = [c for c in calls if "seg_" in c[-1]]
    assert all("-an" in c for c in seg_calls)
    assert all("trunc(min(ih,720)/2)*2" in c[c.index("-vf") + 1] for c in seg_calls)


@pytest.mark.asyncio
async def test_sample_auto_min_cli_command():
    orig_auto = _bot.auto_sample
    orig_min = _bot.auto_sample_min_duration
    owner_id = int(conf.OWNER.split()[0])

    def _ev(txt, uid=owner_id):
        ev = MagicMock(sender_id=uid, chat_id=-1001, id=10, text=txt, is_reply=False)
        ev.reply = AsyncMock()
        return ev

    try:
        ev_min = _ev("/sample -auto min 150")
        await media_tools.sample_cmd(ev_min, "-auto min 150", None)
        assert _bot.auto_sample_min_duration == 150
        assert "150s" in ev_min.reply.await_args.args[0]

        ev_status = _ev("/sample -auto status")
        await media_tools.sample_cmd(ev_status, "-auto status", None)
        assert "150s" in ev_status.reply.await_args.args[0]

        ev_reset = _ev("/sample -auto min reset")
        await media_tools.sample_cmd(ev_reset, "-auto min reset", None)
        assert _bot.auto_sample_min_duration is None

        # Non-owner cannot modify min duration
        ev_stranger = _ev("/sample -auto min 10", uid=999999991)
        with patch("bot.workers.handlers.media_tools.user_is_allowed", return_value=True), \
             patch("bot.workers.handlers.media_tools.user_is_owner", return_value=False):
            await media_tools.sample_cmd(ev_stranger, "-auto min 10", None)
        assert _bot.auto_sample_min_duration is None
        assert "owner" in ev_stranger.reply.await_args.args[0].lower()
    finally:
        _bot.auto_sample = orig_auto
        _bot.auto_sample_min_duration = orig_min


@pytest.mark.asyncio
async def test_transcode_auto_sample_skips_short_and_runs_with_gallery_nonfatally(tmp_path, monkeypatch):
    from bot.workers.auto import transcode
    from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c copy {} -y\n", encoding="utf-8")

    orig_auto = _bot.auto_sample
    orig_min = _bot.auto_sample_min_duration
    orig_queue = dict(_bot.queue)
    dl_file = tmp_path / "downloads" / "ep.mkv"
    dl_file.write_bytes(b"DL")

    def _base_patches(q_key, probed_dur, sample_mock, gallery_mock, up_cls_mock=None, *, video_duration=None):
        ok_msg = MagicMock(id=777, reply=AsyncMock(return_value=MagicMock(copy=AsyncMock())), copy=AsyncMock())
        stage = UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, message=ok_msg),
            turbo=None,
        )
        dl_obj = MagicMock(is_cancelled=False, download_error=None, path=str(dl_file))
        dl_obj.start = AsyncMock(return_value=str(dl_file))
        dl_obj.clean_download = AsyncMock()
        enc_obj = MagicMock(process=SimpleNamespace(returncode=0), is_cancelled=False)
        enc_obj.start = AsyncMock()
        enc_obj.callback = AsyncMock()
        enc_obj.await_completion = AsyncMock(return_value=(b"", b""))

        def _fake_file_exists(p):
            s = str(p)
            if s.endswith((".mkv", ".mp4")):
                return True
            return Path(s).is_file()

        patches = [
            patch("bot.workers.auto.transcode.get_next_processable_job", side_effect=lambda q: (q_key, q[q_key]) if q_key in q else (None, None)),
            patch("bot.workers.auto.transcode.get_var", return_value=False),
            patch("bot.workers.auto.transcode.get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
            patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
            patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=55, delete=AsyncMock()))),
            patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
            patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
            patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
            patch("bot.workers.auto.transcode.downloader", return_value=dl_obj),
            patch("bot.workers.auto.transcode.encoder", return_value=enc_obj),
            patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("ep_out.mkv", "ep_meta"))),
            patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
            patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
            patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
            patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=probed_dur)),
            patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
            patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap")),
            patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(return_value=stage)),
            patch("bot.workers.auto.transcode.save2db", AsyncMock()),
            patch("bot.workers.auto.transcode.s_remove"),
            patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
            patch("bot.workers.auto.transcode.forward_", AsyncMock()),
            patch("bot.workers.auto.transcode.size_of", return_value=1000),
            patch("bot.workers.auto.transcode.file_exists", side_effect=_fake_file_exists),
            patch("bot.workers.auto.transcode.probe_media_details", AsyncMock(return_value={"duration": probed_dur, "video_streams": [{"duration": video_duration or probed_dur}], "width": 1920, "height": 1080, "has_audio": True, "audio_streams": [], "size_bytes": 1000, "chapters": []})),
            patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[SimpleNamespace(path=str(tmp_path / "s.jpg"), timestamp_str="00:01:00")])),
            patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", gallery_mock),
            patch("bot.utils.sample_utils.generate_sample_montage", sample_mock),
        ]
        if up_cls_mock is not None:
            patches.append(patch("bot.workers.uploaders.upload.Uploader", up_cls_mock))
        return patches

    try:
        _bot.auto_sample = True
        _bot.auto_sample_min_duration = 90

        # Case 1: 45s video plus an audio-only tail -> gallery runs, auto-sample skips the short video.
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        q1 = (-1001, 301)
        _bot.queue[q1] = ["ep.mkv", (123456789, MagicMock(empty=False, media="video")), (None, None, ("tg", "None"), None, (False, None))]
        m_sample1 = AsyncMock()
        m_gallery1 = AsyncMock(return_value=[])
        with contextlib.ExitStack() as stack:
            for p in _base_patches(q1, 180.0, m_sample1, m_gallery1, video_duration=45.0):
                stack.enter_context(p)
            await transcode.thing()
        m_gallery1.assert_awaited_once()
        m_sample1.assert_not_awaited()
        assert q1 not in _bot.queue
        assert list((tmp_path / "temp").glob("sample_*")) == []

        # Case 2: 45m (2700s) video -> runs synced 10x6s montage alongside gallery & cleans temp even on upload/sample error
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        q2 = (-1001, 302)
        _bot.queue[q2] = ["ep.mkv", (123456789, MagicMock(empty=False, media="video")), (None, None, ("tg", "None"), None, (False, None))]

        seen_sample_opts = []
        created_dirs = []

        async def _fake_montage(src, work_dir, opts, **kw):
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            created_dirs.append(Path(work_dir))
            seen_sample_opts.append(opts)
            out_s = Path(work_dir) / "ep_sample.mp4"
            out_s.write_bytes(b"MP4")
            return str(out_s), [(10.0, 6.0)] * 10, False

        m_gallery2 = AsyncMock(return_value=[])
        sample_up_calls = []

        class FakeSampleUploader:
            def __init__(self, *a, **kw):
                pass

            async def start(self, cid, path, reply, thum, cap, message, **kw):
                sample_up_calls.append((cid, cap, kw.get("force_video")))

        # Use real s_remove behavior inside temp/ while keeping global s_remove mocked except folder cleanup check
        with contextlib.ExitStack() as stack:
            patches2 = _base_patches(q2, 2700.0, AsyncMock(side_effect=_fake_montage), m_gallery2, FakeSampleUploader)
            # Let s_remove actually delete directories inside temp/sample_*
            patches2 = [p for p in patches2 if not (getattr(p, "attribute", None) == "s_remove")]
            patches2.append(patch("bot.workers.auto.transcode.s_remove", side_effect=lambda *a, **kw: [__import__("shutil").rmtree(x, ignore_errors=True) if kw.get("folders") and Path(x).is_dir() else None for x in a]))
            for p in patches2:
                stack.enter_context(p)
            await transcode.thing()

        m_gallery2.assert_awaited_once()
        assert len(seen_sample_opts) == 1
        assert seen_sample_opts[0].segments == 10
        assert seen_sample_opts[0].clip_duration == 6.0
        assert seen_sample_opts[0].sync_timestamps is True
        assert len(sample_up_calls) == 1
        assert sample_up_calls[0][2] is True
        assert "10 × 6s ≈ 60s" in sample_up_calls[0][1]
        assert created_dirs and not created_dirs[0].exists()
        assert q2 not in _bot.queue

        # Case 3: Auto-sample TimeoutError is isolated & cleans temp/sample_* without failing job
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        q3 = (-1001, 303)
        _bot.queue[q3] = ["ep.mkv", (123456789, MagicMock(empty=False, media="video")), (None, None, ("tg", "None"), None, (False, None))]
        created_dirs_3 = []

        async def _timeout_montage(src, work_dir, opts, **kw):
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            created_dirs_3.append(Path(work_dir))
            raise TimeoutError("montage timed out")

        m_gallery3 = AsyncMock(return_value=[])
        with contextlib.ExitStack() as stack:
            patches3 = _base_patches(q3, 600.0, AsyncMock(side_effect=_timeout_montage), m_gallery3)
            patches3 = [p for p in patches3 if not (getattr(p, "attribute", None) == "s_remove")]
            patches3.append(patch("bot.workers.auto.transcode.s_remove", side_effect=lambda *a, **kw: [__import__("shutil").rmtree(x, ignore_errors=True) if kw.get("folders") and Path(x).is_dir() else None for x in a]))
            for p in patches3:
                stack.enter_context(p)
            await transcode.thing()

        m_gallery3.assert_awaited_once()
        assert created_dirs_3 and not created_dirs_3[0].exists()
        assert q3 not in _bot.queue
        assert transcode.ejob.busy is False
    finally:
        _bot.auto_sample = orig_auto
        _bot.auto_sample_min_duration = orig_min
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
