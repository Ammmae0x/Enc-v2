"""Fast unit tests for Stage 2 core upgrades: E-01 MediaProfile/FramePool, E-03 Journal, E-17 Auto-Split, E-05 Target-Size."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
import pytest

from bot.config import _bot, conf
from bot.utils import (
    journal_utils,
    local_db_utils,
    media_profile,
    os_utils,
    sample_utils,
    sheet_utils,
    target_size,
)
from bot.workers.auto import transcode
from bot.workers.uploaders import coordinator


@pytest.mark.asyncio
async def test_e01_media_profile_single_probe_lru_cache_and_invalidation(tmp_path):
    """E-01: Multiple probes on the same untouched file invoke ffprobe only ONCE; file rewrite invalidates cache."""
    media_profile.clear_media_profile_cache()
    vid = tmp_path / "ep01.mkv"
    vid.write_bytes(b"A" * 4096)

    probe_calls = 0
    payload = {
        "format": {"duration": "1440.5", "size": "4096", "bit_rate": "22755"},
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080},
            {"codec_type": "audio", "codec_name": "opus", "bit_rate": "128000"},
        ],
        "chapters": [{"start_time": "0", "end_time": "90", "tags": {"title": "OP"}}],
    }

    async def _fake_enshell(cmd):
        nonlocal probe_calls
        probe_calls += 1
        return (None, json.dumps(payload), "")

    with patch.object(os_utils, "enshell", AsyncMock(side_effect=_fake_enshell)):
        ok1, _ = await os_utils.validate_input_file(str(vid))
        dur = await os_utils.get_file_duration(str(vid))
        det = await sample_utils.probe_media_details(str(vid))
        ok2, _ = await os_utils.validate_output_file(str(vid), input_duration=1440.5)

    assert ok1 is True and ok2 is True
    assert abs(dur - 1440.5) < 0.01
    assert det["width"] == 1920 and det["vcodec"] == "hevc" and len(det["chapters"]) == 1
    assert probe_calls == 1, f"Expected 1 cached ffprobe call, got {probe_calls}"

    # Modify file size -> must invalidate cache and re-probe
    vid.write_bytes(b"B" * 8192)
    with patch.object(os_utils, "enshell", AsyncMock(side_effect=_fake_enshell)):
        await media_profile.probe_media_profile(str(vid))
    assert probe_calls == 2


@pytest.mark.asyncio
async def test_e01_sheet_reuses_prefetched_frames_without_ffmpeg(tmp_path):
    """E-01: generate_contact_sheet with prefetched_frames skips generate_screenshots completely."""
    frames = []
    for i in range(4):
        p = tmp_path / f"f{i}.jpg"
        Image.new("RGB", (320, 180), (40 * i, 80, 120)).save(p)
        frames.append(((i + 1) * 15.0, str(p)))

    meta = {"duration": 100.0, "width": 1280, "height": 720, "vcodec": "hevc", "audio_streams": [], "size_bytes": 50_000_000}
    with patch.object(sheet_utils, "generate_screenshots", AsyncMock()) as m_gen:
        out_p, _ = await sheet_utils.generate_contact_sheet(
            "video.mkv",
            str(tmp_path / "sheet_work"),
            sheet_utils.SheetOptions(rows=2, cols=2),
            display_name="Ep01.mkv",
            prefetched_meta=meta,
            prefetched_frames=frames,
        )
    assert m_gen.await_count == 0
    assert os.path.isfile(out_p)
    # Caller-owned pool frames must NOT be deleted by sheet_utils
    assert all(os.path.isfile(p) for _, p in frames)


def test_e03_journal_checkpoint_validation_downgrade_and_workspace_protection(tmp_path, monkeypatch):
    """E-03: Journal validates size/mtime/template_hash, downgrades stale template, and protects active files."""
    jfile = str(tmp_path / ".job_journal.json")
    dl_dir = tmp_path / "downloads"
    enc_dir = tmp_path / "encode"
    dl_dir.mkdir()
    enc_dir.mkdir()

    dl_f = dl_dir / "ep01.mkv"
    out_f = enc_dir / "ep01_out.mkv"
    orphan_f = enc_dir / "orphan.mkv"
    dl_f.write_bytes(b"DL" * 1024)
    out_f.write_bytes(b"OUT" * 512)
    orphan_f.write_bytes(b"OLD" * 256)

    h1 = journal_utils.make_template_hash("ffmpeg -i {} -crf 22 {}")
    h2 = journal_utils.make_template_hash("ffmpeg -i {} -crf 26 {}")
    journal_utils.record_checkpoint((1, 10), "ENCODED", pass_index=0, dl_path=str(dl_f), out_path=str(out_f), template_hash=h1, path=jfile)

    # Exact match -> ENCODED
    ck = journal_utils.load_valid_checkpoint((1, 10), pass_index=0, template_hash=h1, path=jfile)
    assert ck is not None and ck["stage"] == "ENCODED" and ck["out_path"] == str(out_f)

    # Template edited -> safely downgrades to DOWNLOADED so encode reruns without re-downloading
    ck_changed = journal_utils.load_valid_checkpoint((1, 10), pass_index=0, template_hash=h2, path=jfile)
    assert ck_changed is not None and ck_changed["stage"] == "DOWNLOADED"

    # Workspace cleanup preserves checkpointed files while removing unreferenced orphans
    orig_q = dict(_bot.queue)
    try:
        _bot.queue.clear()
        _bot.queue[(1, 10)] = ["ep01.mkv", (1, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        monkeypatch.setattr(journal_utils, "JOURNAL_FILE", jfile)
        removed, _ = os_utils.clean_inactive_workspace_dirs(dirs=(str(dl_dir), str(enc_dir)), preserve_journal=True)
        assert removed == 1
        assert dl_f.exists() and out_f.exists() and not orphan_f.exists()
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)


@pytest.mark.asyncio
async def test_e03_transcode_resumes_from_encoded_checkpoint_without_downloading_or_encoding(tmp_path, monkeypatch):
    """E-03: thing() jumps straight to upload when a valid ENCODED checkpoint exists."""
    jfile = str(tmp_path / ".job_journal.json")
    monkeypatch.setattr(journal_utils, "JOURNAL_FILE", jfile)
    monkeypatch.setattr(local_db_utils, "local_hdb", str(tmp_path / ".encode_history.pkl"))

    dl_f = tmp_path / "src.mkv"
    out_f = tmp_path / "dst.mkv"
    dl_f.write_bytes(b"A" * 4096)
    out_f.write_bytes(b"B" * 2048)

    tpl = "ffmpeg -i {} {}"
    journal_utils.record_checkpoint(
        (-1001, 77),
        "ENCODED",
        pass_index=0,
        dl_path=str(dl_f),
        out_path=str(out_f),
        template_hash=journal_utils.make_template_hash(tpl),
        path=jfile,
    )

    orig_q = dict(_bot.queue)
    orig_qm = _bot.quiet_mode
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.quiet_mode = True
        _bot.queue.clear()
        _bot.queue[(-1001, 77)] = [
            "src.mkv",
            (owner_id, MagicMock(id=77, media=True, empty=False)),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]
        transcode.ejob.reset(force=True)
        dl_spy = MagicMock()
        enc_spy = AsyncMock()
        up_spy = AsyncMock(return_value=MagicMock(telegram=None, turbo=None))

        with ExitStack() as stack:
            for p in (
                patch.object(transcode.asyncio, "sleep", AsyncMock()),
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "edit_message", AsyncMock()),
                patch.object(transcode, "downloader", dl_spy),
                patch.object(transcode, "execute_encode_with_fallback", enc_spy),
                patch.object(transcode.ejob, "get_template", return_value=tpl),
                patch.object(transcode, "parse", AsyncMock(return_value=("dst.mkv", "Src"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(dl_f), str(out_f)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Src", "01", "1", None))),
                patch.object(transcode, "another", AsyncMock(return_value=(tpl, None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=120.0)),
                patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file and os.path.exists(p)),
                patch.object(transcode, "custcap", AsyncMock(return_value="cap")),
                patch.object(transcode, "upload_to_all", up_spy),
                patch.object(transcode, "forward_", AsyncMock()),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert dl_spy.call_count == 0, "Should NOT re-download on ENCODED resume!"
        assert enc_spy.await_count == 0, "Should NOT re-encode on ENCODED resume!"
        assert up_spy.await_count == 1
        assert journal_utils.load_valid_checkpoint((-1001, 77), path=jfile) is None
    finally:
        transcode.einfo.reset()
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.quiet_mode = orig_qm


@pytest.mark.asyncio
async def test_e17_auto_split_uploads_oversized_output_into_multiple_parts(tmp_path):
    """E-17: Files exceeding 1.95 GiB trigger lossless split and upload Part 1/2 + Part 2/2 cleanly."""
    big = tmp_path / "movie_4k.mkv"
    big.write_bytes(b"X" * 2048)
    part1 = tmp_path / "movie_4k [Part 01].mkv"
    part2 = tmp_path / "movie_4k [Part 02].mkv"
    part1.write_bytes(b"P1" * 512)
    part2.write_bytes(b"P2" * 512)

    uploaded_caps = []
    uploaded_paths = []

    class _FakeUp:
        def __init__(self, *_a):
            self.is_cancelled = False
            self.upload_error = None

        async def start(self, chat_id, path, reply_msg, thumb, caption, message):
            uploaded_paths.append(path)
            uploaded_caps.append(caption)
            return MagicMock(id=len(uploaded_paths))

    with (
        patch.object(_bot, "auto_split_2gb", True),
        patch.object(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 1000),
        patch.object(sample_utils, "split_file_for_telegram_limit", AsyncMock(return_value=[str(part1), str(part2)])),
        patch.object(coordinator, "TelegramUploader", _FakeUp),
    ):
        res = await coordinator._upload_telegram(
            str(big), 123, None, None, "Movie Caption", None, 1, "job_split"
        )

    assert res.success is True
    assert res.part_count == 2
    assert uploaded_paths == [str(part1), str(part2)]
    assert "[Part 1/2]" in uploaded_caps[0] and "[Part 2/2]" in uploaded_caps[1]


def test_e05_target_size_parser_and_secant_crf_math():
    """E-05: parse_target_size_spec handles tg2g/M/G and secant CRF converges accurately."""
    b_tg, lbl_tg = target_size.parse_target_size_spec("tg2g")
    assert b_tg == 1920 * 1024 * 1024 and "tg2g" in lbl_tg

    b_500, _ = target_size.parse_target_size_spec("500M")
    assert b_500 == 500 * 1024 * 1024

    b_14g, _ = target_size.parse_target_size_spec("1.4G")
    assert abs(b_14g - int(1.4 * 1024**3)) <= 1024

    with pytest.raises(ValueError):
        target_size.parse_target_size_spec("2M")

    # Known exponential curve: size(crf) = 1000 MB * 2^(-(crf - 22)/6)
    # At crf=22 -> 1000 MB, crf=28 -> 500 MB; target 707.1 MB should yield crf ≈ 25.0!
    crf_est, est_b = target_size.compute_secant_crf(22.0, 1000_000_000, 28.0, 500_000_000, 707_106_781)
    assert abs(crf_est - 25.0) <= 0.15
    assert abs(est_b - 707_106_781) / 707_106_781 < 0.03
