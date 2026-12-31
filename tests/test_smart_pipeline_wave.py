from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import highlight_preview, telemetry
from bot.utils.analytics_utils import estimate_preflight
from bot.utils.container_fastpath import prepare_container_fastpath
from bot.utils.metadata_hygiene import apply_metadata, generated_chapters
from bot.workers.auto.transcode_encode_exec import _container_fastpath_allowed


@pytest.fixture
def profile():
    video = {"index": 0, "codec_type": "video", "tags": {"handler_name": "https://spam.invalid"}}
    audio = {"index": 1, "codec_type": "audio", "codec_name": "dts", "channels": 6}
    return {
        "vcodec": "h264", "width": 1280, "height": 720, "pix_fmt": "yuv420p",
        "vbitrate_bps": 1_000_000, "size_bytes": 220_000_000, "duration": 1200,
        "has_video": True, "fps": 24, "video_streams": [video], "audio_streams": [audio],
        "streams": [video, audio], "chapters": [],
        "format": {"tags": {"COMMENT": "junk", "artist": "Author", "site": "magnet:?spam"}},
    }


def test_container_keep_video_and_selected_audio(profile):
    cmd = ["ffmpeg", "-i", "in.mkv", "-map", "0:0", "-map", "0:1",
           "-c:v", "libx264", "-c:a", "copy", "out.mp4", "-y"]
    planned, enabled, note = prepare_container_fastpath(cmd, profile, source="in.mkv", output="out.mp4")
    assert enabled and "AAC" in note
    assert planned[planned.index("-c:v") + 1] == "copy"
    assert planned[planned.index("-c:a") + 1] == "aac"
    assert planned[planned.index("-movflags") + 1] == "+faststart"
    assert [planned[i + 1] for i, flag in enumerate(planned) if flag == "-map"] == ["0:0", "0:1"]
    assert not prepare_container_fastpath(cmd, profile, source="in.mkv", output="out.mp4", max_ratio=0.5)[1]


@pytest.mark.parametrize("override", [
    ["-vf", "scale=640:360"], ["-vf", "subtitles=web.srt"], ["-t", "30"],
    ["-filter_complex", "overlay"], ["-vf", "tonemap"], ["-i", "web.srt"],
])
def test_fastpath_rejects_transform(profile, override):
    cmd = ["ffmpeg", "-i", "in.mkv", *override, "-c:v", "libx264", "out.mp4"]
    assert prepare_container_fastpath(cmd, profile, source="in.mkv", output="out.mp4") == (cmd, False, "")


@pytest.mark.parametrize("job,decisions", [
    ({"hardsub": "eng"}, {}), ({"target_size_bytes": 100}, {}),
    ({}, {"auto_sub_attempt": {"mode": "hard", "status": "planned"}}),
])
def test_worker_bypasses_requested_transform(job, decisions):
    ctx = SimpleNamespace(
        policies={"smart_container_fastpath": True}, _qmeta_job=job, smart_remuxed=False,
        decisions=decisions,
    )
    assert not _container_fastpath_allowed(ctx, ladder=False, uploaded=False)


def test_hygiene_chapters_and_track_metadata(profile, tmp_path):
    chapters = generated_chapters(profile, 1200, 600)
    assert chapters.count("[CHAPTER]") == 4
    assert "START=300000\nEND=600000" in chapters
    assert "END=1200000" in chapters
    assert not generated_chapters(dict(profile, chapters=[{"start": 0}]), 1200, 600)
    chapter_path = tmp_path / "chapters.ffmeta"
    chapter_path.write_text(chapters)
    cmd = ["ffmpeg", "-i", "in.mkv", "-map", "0", "-metadata", "comment=bad", "out.mp4", "-y"]
    planned = apply_metadata(
        cmd, profile, name="  Clean Show [Tracker Group].mp4 https://spam.invalid  ",
        sanitize=True, chapter_path=chapter_path, output="out.mp4",
    )
    assert "title=Clean Show" in planned
    assert "comment=bad" not in planned
    assert "COMMENT=" in planned and "handler_name=" in planned and "site=" in planned
    assert "artist=" not in planned
    assert planned[planned.index("-map_chapters") + 1] == "1"
    assert planned.index(str(chapter_path)) < planned.index("-map") < planned.index("out.mp4")


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_highlight_sequential_paths_and_cleanup(monkeypatch, tmp_path, profile, fail):
    mono = []
    source = tmp_path / "source.mkv"
    source.touch()

    async def run(args):
        mono.append(args)
        Path(args[-1]).write_bytes(b"preview data")
        if fail and len(mono) == 2:
            raise RuntimeError("Failed")
        if "-safe" in args:
            assert args[args.index("-safe") + 1] == "1"
            assert Path(args[args.index("-i") + 1]).read_text().count("file ") == 4

    async def generate():
        async with highlight_preview.highlight_preview(source, tmp_path, profile=profile) as path:
            assert Path(path).is_file()
            assert set(Path(path).parent.iterdir()) == {Path(path)}

    from bot.utils import os_utils
    monkeypatch.setattr(telemetry, "wait_for_stage3_ram_gate", AsyncMock(return_value=True))
    monkeypatch.setattr(os_utils, "get_disk_guard_status", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(highlight_preview, "_run", run)
    if fail:
        with pytest.raises(RuntimeError):
            await generate()
    else:
        await generate()
        assert len(mono) == 5
        assert all("-an" in args and args[args.index("-threads") + 1] == "1" for args in mono[:4])
        assert all(float(args[args.index("-t") + 1]) == 1.6 for args in mono[:4])
        assert sorted(float(args[args.index("-ss") + 1]) for args in mono[:4]) == [
            float(args[args.index("-ss") + 1]) for args in mono[:4]
        ]
        assert "+faststart" in mono[-1]
    assert set(tmp_path.iterdir()) == {source}


def test_preflight_calibration_uses_preset_and_resolution():
    matched = dict(preset="medium", height=720, encode_seconds=400, media_seconds=200, input_bytes=1000, output_bytes=400)
    rows = [matched] * 3 + [dict(matched, preset="slow"), dict(matched, height=1080)]
    job = {"height": 720, "preset": "medium", "media_seconds": 60, "size_bytes": 1000}
    estimate = estimate_preflight(job, records=rows, ram_bytes=1 << 30, disk_bytes=1100)
    assert estimate["encode_seconds"] == 120 and estimate["history_samples"] == 3
    assert estimate["output_bytes_min"] == 280 and estimate["output_bytes_max"] == 540
    assert estimate["calibration"] == "preset_history" and not estimate["ready"]
    fallback = estimate_preflight(job, records=rows[:2], days=[{"input_bytes": 1000, "output_bytes": 500}])
    assert fallback["encode_seconds"] == 108 and fallback["output_bytes_min"] == 350
    assert fallback["calibration"] == "heuristic" and fallback["ready"] is None


@pytest.mark.asyncio
async def test_real_highlight_is_compact_muted_mp4(tmp_path, monkeypatch):
    import shutil

    from bot.utils.disk_governor import minimum_free_gib
    from bot.utils.sample_utils import run_subprocess_exec

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required")
    monkeypatch.setattr(telemetry, "wait_for_stage3_ram_gate", AsyncMock(return_value=True))
    from bot.utils import disk_governor

    monkeypatch.setattr(disk_governor, minimum_free_gib.__name__, lambda: 0)
    source = tmp_path / "input.mp4"
    code, _, error = await run_subprocess_exec([
        "ffmpeg", "-v", "error", "-filter_threads", "1", "-f", "lavfi", "-i",
        "testsrc2=size=160x90:rate=24", "-t", "12", "-threads", "1",
        "-c:v", "libx264", str(source),
    ])
    assert code == 0, error
    async with highlight_preview.highlight_preview(source, tmp_path) as path:
        result = await highlight_preview.probe_local_media(path)
        assert 6 <= result["duration"] <= 10
        assert not result["audio_streams"] and result["height"] <= 480
        data = Path(path).read_bytes()
        assert 0 < data.index(b"moov") < data.index(b"mdat")
    assert list(tmp_path.iterdir()) == [source]
