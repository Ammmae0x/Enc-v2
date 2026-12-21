"""Stage 1 tests for /sample, /crftest, /trim, /split, and post-encode auto-sample."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot import ffmpeg_file
from bot.config import _bot, conf
from bot.utils import sample_utils
from bot.workers.handlers import e_callbacks, media_tools


def _owner_event(text="/sample", sender_id=None, chat_id=-100123456, msg_id=101, is_reply=False):
    uid = sender_id if sender_id is not None else int(conf.OWNER.split()[0])
    ev = MagicMock()
    ev.sender_id = uid
    ev.chat_id = chat_id
    ev.id = msg_id
    ev.text = text
    ev.is_reply = is_reply
    ev.reply = AsyncMock(side_effect=lambda *a, **kw: SimpleNamespace(id=900, chat_id=chat_id, chat=SimpleNamespace(id=chat_id), edit=AsyncMock(), delete=AsyncMock()))
    ev.delete = AsyncMock()
    ev.get_reply_message = AsyncMock(return_value=None)
    return ev


def test_sample_defaults_and_segment_math():
    opts, pos = sample_utils.parse_sample_args("")
    assert opts.total_duration == 60.0
    assert opts.segments is None
    assert opts.trim_start_pct == 5.0
    assert opts.trim_end_pct == 5.0
    assert opts.crf == 26
    assert opts.resolution == 720
    assert opts.stamp is True
    assert opts.fast is False
    assert pos == []

    # Full 24-minute anime episode (1440s) -> usable [72s, 1368s]
    segs = sample_utils.compute_sample_segments(1440.0, opts)
    assert len(segs) == 6
    for i, (st, dur) in enumerate(segs):
        assert 72.0 <= st < st + dur <= 1368.0
        assert dur == pytest.approx(10.0, abs=0.1)
        if i > 0:
            prev_st, prev_dur = segs[i - 1]
            assert st >= prev_st + prev_dur

    # Short 12-second clip adapts cleanly without overlapping or exceeding duration
    short_opts, _ = sample_utils.parse_sample_args("-t 60 -n 6 -nostamp -mute -fast -trim 0")
    assert short_opts.stamp is False
    assert short_opts.mute is True
    assert short_opts.fast is True
    short_segs = sample_utils.compute_sample_segments(12.0, short_opts)
    assert len(short_segs) <= 6
    assert all(st >= 0 and st + dur <= 12.01 for st, dur in short_segs)


def test_sample_argv_generation_and_drawtext_filter(tmp_path):
    font = tmp_path / "testfont.ttf"
    font.write_bytes(b"TTFDATA")
    opts = sample_utils.SampleOptions(resolution=720, crf=26, stamp=True, font_path=str(font))

    argv = sample_utils.build_sample_segment_args(
        "https://example.com/ep01.mkv",
        872.0,
        10.0,
        str(tmp_path / "seg_000.mp4"),
        opts,
        has_audio=True,
        src_height=1080,
        allow_drawtext=True,
        threads=2,
    )
    assert argv[:4] == ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    assert "-reconnect" in argv
    assert "-ss" in argv and argv[argv.index("-ss") + 1] == "872.000"
    assert "-threads" in argv and argv[argv.index("-threads") + 1] == "2"
    vf_idx = argv.index("-vf")
    vf_val = argv[vf_idx + 1]
    assert "scale=-2:'trunc(min(ih,720)/2)*2'" in vf_val
    assert "drawtext=" in vf_val
    assert r"00\:14\:32" in vf_val
    assert "-movflags" in argv and "+faststart" in argv
    assert "-pix_fmt" in argv and argv[argv.index("-pix_fmt") + 1] == "yuv420p"

    # Without font file on disk, drawtext is skipped gracefully
    assert sample_utils.build_drawtext_filter(872.0, 720, str(tmp_path / "missing.ttf")) is None


@pytest.mark.asyncio
async def test_generate_sample_montage_drawtext_runtime_fallback(tmp_path):
    """If FFmpeg fails with drawtext/font error on segment 1, automatically retry without drawtext."""
    font = tmp_path / "Imprima_Love.ttf"
    font.write_bytes(b"FONT")
    src = tmp_path / "video.mkv"
    src.write_bytes(b"VIDEO")
    work = tmp_path / "work"

    calls = []

    async def fake_exec(argv, timeout=300.0):
        calls.append(argv)
        out_p = argv[-1]
        if "-vf" in argv and "drawtext=" in argv[argv.index("-vf") + 1]:
            return 1, "", "No such filter: 'drawtext'"
        Path(out_p).parent.mkdir(parents=True, exist_ok=True)
        Path(out_p).write_bytes(b"MP4CHUNK")
        return 0, "", ""

    fake_meta = {
        "duration": 600.0,
        "width": 1920,
        "height": 1080,
        "size_bytes": 100_000_000,
        "has_audio": True,
        "audio_streams": [{"bit_rate": "128000"}],
        "chapters": [],
    }
    opts = sample_utils.SampleOptions(total_duration=30.0, segments=3, stamp=True, font_path=str(font))

    with patch("bot.utils.sample_utils.probe_media_details", AsyncMock(return_value=fake_meta)), \
         patch("bot.utils.sample_utils.run_subprocess_exec", side_effect=fake_exec):
        out_path, segs, fallback_used = await sample_utils.generate_sample_montage(str(src), str(work), opts)

    assert os.path.isfile(out_path)
    assert len(segs) == 3
    assert fallback_used is True
    # 1 failed drawtext attempt + 3 clean segment retries + 1 concat pass = 5 calls
    assert len(calls) == 5
    # After fallback triggered on clip 1, clips 2 and 3 did not attempt drawtext again
    drawtext_attempts = sum(1 for c in calls if "-vf" in c and "drawtext=" in c[c.index("-vf") + 1])
    assert drawtext_attempts == 1


@pytest.mark.asyncio
async def test_crftest_table_and_apply_callback(tmp_path):
    """run_crftest projects full file size per CRF and crfa_<X> updates ffmpeg.txt atomically."""
    src = tmp_path / "movie.mkv"
    src.write_bytes(b"SRC")
    work = tmp_path / "crftest"

    crfs, points, clip_s, preset_ov, pos = sample_utils.parse_crftest_args("24,27,30 -n 3 -d 5")
    assert (crfs, points, clip_s, preset_ov, pos) == ([24, 27, 30], 3, 5.0, None, [])

    async def fake_exec(argv, timeout=300.0):
        out_p = argv[-1]
        Path(out_p).parent.mkdir(parents=True, exist_ok=True)
        if "crf_24.mp4" in out_p:
            Path(out_p).write_bytes(b"x" * 3_000_000)
        elif "crf_27.mp4" in out_p:
            Path(out_p).write_bytes(b"x" * 1_800_000)
        elif "crf_30.mp4" in out_p:
            Path(out_p).write_bytes(b"x" * 1_000_000)
        else:
            Path(out_p).write_bytes(b"x" * 2_000_000)
        return 0, "", ""

    base_meta = {
        "duration": 1500.0,
        "width": 1920,
        "height": 1080,
        "size_bytes": 500_000_000,
        "has_audio": True,
        "audio_streams": [{"bit_rate": "128000"}],
        "chapters": [],
    }
    part_meta = {"duration": 5.0}

    async def fake_probe(target, timeout=30.0):
        if "slice_" in str(target):
            return part_meta
        return base_meta

    with patch("bot.utils.sample_utils.probe_media_details", side_effect=fake_probe), \
         patch("bot.utils.sample_utils.run_subprocess_exec", side_effect=fake_exec):
        rep = await sample_utils.run_crftest(
            str(src),
            str(work),
            [24, 27, 30],
            'ffmpeg -i "{}" -preset fast -c:v libx265 -crf 25 -map 0:v "{}"',
        )

    assert len(rep["results"]) == 3
    sizes = [r["projected_bytes"] for r in rep["results"]]
    assert sizes[0] > sizes[1] > sizes[2]
    report_md = sample_utils.format_crftest_report(rep, "movie.mkv")
    assert "CRF Sample Test" in report_md
    assert "libx265" in report_md

    # Test apply_crftest_callback updating ffmpeg.txt cleanly and enforcing owner check
    orig_ffmpeg = Path(ffmpeg_file).read_text(encoding="utf-8") if Path(ffmpeg_file).exists() else None
    try:
        Path(ffmpeg_file).write_text('ffmpeg -i "{}" -preset ultrafast -c:v libx265 -crf 27 "{}"\n', encoding="utf-8")

        stranger_q = MagicMock()
        stranger_q.from_user = SimpleNamespace(id=999999999)
        stranger_q.message = SimpleNamespace(chat=SimpleNamespace(id=-1001), id=1)
        stranger_q.data = "crfa_24"
        stranger_q.id = "q_stranger"
        stranger_q.answer = AsyncMock()
        await e_callbacks.crftest_apply_callback(None, stranger_q)
        assert "Owner only" in stranger_q.answer.await_args.args[0]

        owner_q = MagicMock()
        owner_q.from_user = SimpleNamespace(id=int(conf.OWNER.split()[0]))
        owner_q.message = SimpleNamespace(chat=SimpleNamespace(id=-1001), id=2)
        owner_q.data = "crfa_24"
        owner_q.id = "q_owner"
        owner_q.answer = AsyncMock()
        with patch("bot.workers.handlers.media_tools.save2db2", AsyncMock()) as m_db:
            await e_callbacks.crftest_apply_callback(None, owner_q)
            m_db.assert_awaited_once()
        assert "-crf 24" in Path(ffmpeg_file).read_text(encoding="utf-8")
        assert "CRF 24" in owner_q.answer.await_args.args[0]
    finally:
        if orig_ffmpeg is None:
            try:
                Path(ffmpeg_file).unlink()
            except OSError:
                pass
        else:
            Path(ffmpeg_file).write_text(orig_ffmpeg, encoding="utf-8")


def test_trim_and_split_range_and_argv_logic():
    # Time parsing & trim copy argv uses relative -t (end - start) after -ss
    assert sample_utils.parse_time_to_seconds("01:24") == pytest.approx(84.0)
    assert sample_utils.parse_time_to_seconds("01:02:03.5") == pytest.approx(3723.5)

    opts, _ = sample_utils.parse_trim_args("01:24 03:50 -enc -q 22")
    assert opts.start_s == pytest.approx(84.0)
    assert opts.end_s == pytest.approx(230.0)
    assert opts.reencode is True
    assert opts.crf == 22

    copy_argv = sample_utils.build_trim_ffmpeg_args("in.mkv", "out.mp4", 84.0, 230.0, reencode=False)
    assert copy_argv[copy_argv.index("-ss") + 1] == "84.000"
    assert copy_argv[copy_argv.index("-t") + 1] == "146.000"
    assert "-c" in copy_argv and copy_argv[copy_argv.index("-c") + 1] == "copy"
    assert "+faststart" in copy_argv

    enc_argv = sample_utils.build_trim_ffmpeg_args("in.mkv", "out.mp4", 84.0, 230.0, reencode=True, crf=22)
    assert enc_argv[enc_argv.index("-ss") + 1] == "79.000"  # Hybrid pre-seek 5s early
    assert "-crf" in enc_argv and enc_argv[enc_argv.index("-crf") + 1] == "22"

    # Duration split & chapter split
    dur_ranges = sample_utils.compute_split_ranges(1500.0, chunk_seconds=600.0)
    assert dur_ranges == [
        (0.0, 600.0, "Part01"),
        (600.0, 1200.0, "Part02"),
        (1200.0, 1500.0, "Part03"),
    ]
    ch_ranges = sample_utils.compute_split_ranges(
        1500.0,
        chapters=[
            {"start": 0.0, "end": 90.0, "title": "Intro OP"},
            {"start": 90.0, "end": 1400.0, "title": "Main Episode"},
        ],
    )
    assert len(ch_ranges) == 2
    assert ch_ranges[0][2].startswith("Ch01_")


@pytest.mark.asyncio
async def test_sample_auto_toggle_and_temp_cleanup_on_failure(tmp_path, monkeypatch):
    """Toggle /sample -auto on|off cleanly and ensure temp dirs are cleaned even on FFmpeg failure."""
    orig_auto = _bot.auto_sample
    monkeypatch.chdir(tmp_path)
    (tmp_path / "temp").mkdir()
    try:
        ev_on = _owner_event("/sample -auto on")
        await media_tools.sample_cmd(ev_on, "-auto on", None)
        assert _bot.auto_sample is True

        ev_off = _owner_event("/sample -auto off")
        await media_tools.sample_cmd(ev_off, "-auto off", None)
        assert _bot.auto_sample is False

        # Trigger failing montage command; temp/sample_* folder MUST be wiped in finally:
        local_vid = tmp_path / "clip.mp4"
        local_vid.write_bytes(b"MP4")
        ev_run = _owner_event("/sample clip.mp4")

        with patch("bot.workers.handlers.media_tools.probe_media_details", AsyncMock(side_effect=RuntimeError("boom"))):
            await media_tools.sample_cmd(ev_run, "clip.mp4", None)

        leftover = list((tmp_path / "temp").glob("sample_*"))
        assert leftover == []
    finally:
        _bot.auto_sample = orig_auto


@pytest.mark.parametrize(
    ("duration", "arguments", "expected"),
    [
        (20.0, "-t 16 -n 4 -trim 10", [(2.0, 4.0), (6.0, 4.0), (10.0, 4.0), (14.0, 4.0)]),
        (12.0, "-t 60 -n 6 -trim 0", [(float(i), 2.0) for i in range(0, 12, 2)]),
    ],
)
def test_sample_segments_reserve_room_for_every_clip(duration, arguments, expected):
    opts, _ = sample_utils.parse_sample_args(arguments)
    assert sample_utils.compute_sample_segments(duration, opts) == expected


@pytest.mark.asyncio
async def test_sample_montage_preserves_available_duration_with_ffmpeg(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=12:d=12",
            "-c:v", "libx264", "-threads", "1", str(source),
        ],
        check=True,
        timeout=30,
    )
    opts, _ = sample_utils.parse_sample_args("-t 60 -n 6 -trim 0 -nostamp -nofade")
    result, _, _ = await sample_utils.generate_sample_montage(
        str(source), str(tmp_path / "montage"), opts
    )
    meta = await sample_utils.probe_media_details(result)
    assert meta["duration"] == pytest.approx(12.0, abs=0.1)
