"""Stage 3 tests: Multi-resolution ladder (/ladder) & Smart Pre-Encode Inspector (/probe + Dashboard)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import journal_utils, media_profile
from bot.web import api as web_api
from bot.web.server import create_app
from bot.workers.auto.transcode_ladder import (
    apply_ladder_height_to_cmd,
    build_ladder_output_path,
    filter_ladder_rungs,
    format_ladder_caption,
    parse_ladder_heights,
    run_ladder_job,
)
from bot.workers.handlers import media_tools
from bot.workers.handlers import queue as queue_facade

# ---------------------------------------------------------------------------
# 1. /ladder parsing, no-upscale filtering, and command rewriting
# ---------------------------------------------------------------------------


def test_parse_ladder_heights_valid_and_deduplicated():
    assert parse_ladder_heights("1080p,720p,480p") == [1080, 720, 480]
    assert parse_ladder_heights("480 720, 720p") == [720, 480]
    assert parse_ladder_heights("360p,1080p,720p,480p") == [1080, 720, 480, 360]


@pytest.mark.parametrize(
    "bad_spec",
    [
        "",
        "720p",
        "720p,720",
        "1080p,720p,480p,360p,240p",
        "720x,480p",
        "100p,480p",
        "8000p,1080p",
    ],
)
def test_parse_ladder_heights_rejects_invalid_specs(bad_spec):
    with pytest.raises(ValueError):
        parse_ladder_heights(bad_spec)


def test_filter_ladder_rungs_never_upscales_and_falls_back():
    assert filter_ladder_rungs([1080, 720, 480], 720) == [720, 480]
    assert filter_ladder_rungs([1080, 720], 480) == [480]
    assert filter_ladder_rungs([480, 720], 0) == [720, 480]


def test_apply_ladder_height_to_cmd_replaces_scale_or_injects():
    base = [
        "ffmpeg",
        "-i",
        "downloads/in.mkv",
        "-vf",
        "crop=1920:800:0:140,scale=-2:1080,gradfun=strength=1.2:radius=8",
        "-c:v",
        "libx265",
        "encode/out.mkv",
    ]
    rewritten = apply_ladder_height_to_cmd(
        base, 720, old_out="encode/out.mkv", new_out="encode/out_[720p].mkv"
    )
    vf_val = rewritten[rewritten.index("-vf") + 1]
    assert vf_val == "crop=1920:800:0:140,scale=-2:720,gradfun=strength=1.2:radius=8"
    assert rewritten[-1] == "encode/out_[720p].mkv"

    no_vf = ["ffmpeg", "-i", "downloads/in.mkv", "-c:v", "libx265", "encode/out.mkv"]
    injected = apply_ladder_height_to_cmd(
        no_vf, 480, old_out="encode/out.mkv", new_out="encode/out_[480p].mkv"
    )
    assert "-vf" in injected
    assert injected[injected.index("-vf") + 1] == "scale=-2:480"
    assert injected[-1] == "encode/out_[480p].mkv"


def test_format_ladder_caption_and_output_path():
    assert build_ladder_output_path("encode/ep01.mkv", 720) == "encode/ep01_[720p].mkv"
    assert format_ladder_caption("Episode 1", 720) == "[720p] Episode 1"
    assert format_ladder_caption("Episode 1", 720, parse_mode="html") == "<b>[720p]</b> Episode 1"
    assert format_ladder_caption("[720p] Episode 1", 720) == "[720p] Episode 1"


# ---------------------------------------------------------------------------
# 2. Single-download sequential ladder execution & checkpoint resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_ladder_job_single_download_and_checkpoint_resume(tmp_path):
    dl = tmp_path / "source.mkv"
    dl.write_bytes(b"0" * 4096)
    base_out = str(tmp_path / "encoded.mkv")
    journal_path = str(tmp_path / "journal.json")
    qid = (-1001234, 42)
    base_cmd = ["ffmpeg", "-i", str(dl), "-c:v", "libx265", base_out]

    encoded_rungs: list[int] = []
    delivered: list[tuple[int, str]] = []

    async def encode_first_run(rung_cmd, rung_out, rung_h):
        encoded_rungs.append(rung_h)
        if rung_h == 720:
            return "shutdown"
        assert f"scale=-2:{rung_h}" in rung_cmd[rung_cmd.index("-vf") + 1]
        Path(rung_out).write_bytes(b"1" * 1024)
        return "ok"

    async def deliver_fn(rung_out, rung_cap, rung_h):
        assert os.path.isfile(rung_out)
        assert os.path.isfile(dl)
        delivered.append((rung_h, rung_cap))
        return True

    def checkpoint_fn(done_list, _idx, rung_bytes):
        journal_utils.record_checkpoint(
            qid,
            "DOWNLOADED",
            pass_index=0,
            dl_path=str(dl),
            source_name="source.mkv",
            extra={"ladder_completed": list(done_list), "ladder_rung_bytes": rung_bytes},
            path=journal_path,
        )

    first = await run_ladder_job(
        dl_path=str(dl),
        requested_rungs=[1080, 720, 480],
        src_height=1080,
        base_cmd=base_cmd,
        base_out=base_out,
        base_caption="Show Ep 1",
        encode_fn=encode_first_run,
        deliver_fn=deliver_fn,
        checkpoint_fn=checkpoint_fn,
    )
    assert first["status"] == "shutdown"
    assert first["all_done"] is False
    assert first["completed_rungs"] == [1080]
    assert delivered == [(1080, "[1080p] Show Ep 1")]
    assert os.path.isfile(dl)
    assert not os.path.exists(build_ladder_output_path(base_out, 1080))

    # Simulate restart: load checkpoint and verify pass 0 was NOT marked completed
    assert journal_utils.get_completed_passes(qid, source_name="source.mkv", path=journal_path) == []
    ckpt = journal_utils.load_valid_checkpoint(
        qid, pass_index=0, source_name="source.mkv", path=journal_path
    )
    assert ckpt is not None
    assert ckpt["ladder_completed"] == [1080]
    assert ckpt["ladder_rung_bytes"] == {"1080": 1024}

    resumed_rungs: list[int] = []

    async def encode_second_run(rung_cmd, rung_out, rung_h):
        resumed_rungs.append(rung_h)
        Path(rung_out).write_bytes(b"2" * 1024)
        return "ok"

    second = await run_ladder_job(
        dl_path=str(dl),
        requested_rungs=[1080, 720, 480],
        src_height=1080,
        base_cmd=base_cmd,
        base_out=base_out,
        base_caption="Show Ep 1",
        encode_fn=encode_second_run,
        deliver_fn=deliver_fn,
        checkpoint_fn=checkpoint_fn,
        completed_rungs=ckpt["ladder_completed"],
        completed_rung_bytes=ckpt["ladder_rung_bytes"],
    )
    assert second["status"] == "ok"
    assert second["total_output_bytes"] == 3072
    assert second["all_done"] is True
    assert resumed_rungs == [720, 480]
    assert second["completed_rungs"] == [480, 720, 1080]
    assert delivered == [
        (1080, "[1080p] Show Ep 1"),
        (720, "[720p] Show Ep 1"),
        (480, "[480p] Show Ep 1"),
    ]


# ---------------------------------------------------------------------------
# 3. /ladder Telegram command enqueuing (reply media, direct URL, SSRF block)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ladder_cmd_enqueues_reply_and_blocks_ssrf(monkeypatch):
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    _bot.queue.clear()
    _bot.queue_meta.clear()
    replies: list[str] = []

    async def fake_reply(_ev, text, **_kw):
        replies.append(str(text))

    monkeypatch.setattr(queue_facade, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(queue_facade, "reply_message", fake_reply)
    monkeypatch.setattr(queue_facade, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(queue_facade, "get_filename", lambda _m: "Anime_Ep01.mkv")

    try:
        rep_msg = SimpleNamespace(id=55, file=object())
        media_msg = SimpleNamespace(
            id=55,
            empty=False,
            video=SimpleNamespace(file_size=123_456_789),
            document=None,
        )
        client = SimpleNamespace(get_messages=AsyncMock(return_value=media_msg))
        event = SimpleNamespace(
            sender_id=1001,
            chat_id=-100999,
            id=88,
            is_reply=True,
            get_reply_message=AsyncMock(return_value=rep_msg),
        )

        await queue_facade.ladder_cmd(event, "1080p,720p,480p", client)
        assert (-100999, 55) in _bot.queue
        assert _bot.queue_meta[(-100999, 55)]["ladder"] == [1080, 720, 480]
        assert "1080p, 720p, 480p" in replies[-1]

        # SSRF URL must be rejected without mutating queue
        before_len = len(_bot.queue)
        ssrf_event = SimpleNamespace(
            sender_id=1001,
            chat_id=-100999,
            id=89,
            is_reply=False,
            get_reply_message=AsyncMock(return_value=None),
        )
        await queue_facade.ladder_cmd(ssrf_event, "720p,480p http://127.0.0.1/secret.mkv", client)
        assert len(_bot.queue) == before_len
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)


# ---------------------------------------------------------------------------
# 4. Smart Pre-Encode Media Inspector (build_media_inspection & /probe)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_media_inspection_schema_and_html():
    profile = {
        "path": "downloads/[SubsPlease] Show - 01 (1080p).mkv",
        "duration": 1440.0,
        "width": 1920,
        "height": 1080,
        "vcodec": "hevc",
        "pix_fmt": "yuv420p10le",
        "bit_depth": 10,
        "color_primaries": "bt2020",
        "color_space": "bt2020nc",
        "color_transfer": "smpte2084",
        "fps": 23.976,
        "vbitrate_bps": 4_200_000.0,
        "bitrate_bps": 4_500_000.0,
        "size_bytes": 800_000_000,
        "video_streams": [{"codec_name": "hevc", "field_order": "progressive"}],
        "audio_tracks": [
            {"index": 1, "codec_name": "flac", "channels": 2, "language": "jpn", "bit_rate": 900_000}
        ],
        "subtitle_tracks": [{"index": 2, "codec_name": "ass", "language": "eng", "title": "English"}],
        "chapters": [
            {"start": 0.0, "end": 90.0, "title": "Opening"},
            {"start": 90.0, "end": 1350.0, "title": "Part A"},
            {"start": 1350.0, "end": 1440.0, "title": "Ending"},
        ],
        "format": {"tags": {}},
    }
    report = await media_profile.build_media_inspection(
        "downloads/[SubsPlease] Show - 01 (1080p).mkv",
        profile=profile,
    )
    assert report["video"]["codec"] == "hevc"
    assert report["video"]["resolution"] == "1920x1080"
    assert report["video"]["bit_depth"] == 10
    assert report["video"]["is_hdr"] is True
    assert report["video"]["hdr_label"] == "HDR10"
    assert report["video"]["interlaced_hint"] is False
    assert report["audio"][0]["codec"] == "flac"
    assert report["subtitles"][0]["codec"] == "ass"
    assert report["chapters"]["count"] == 3
    assert report["chapters"]["op_ed_count"] == 2
    assert report["classification"]["category"] == "anime"
    assert report["recommendation"]["preset"]
    assert isinstance(report["recommendation"]["crf"], int)
    assert "Media Inspector" in report["html"]
    assert "HDR10" in report["html"]
    assert "OP/ED" in report["html"]


@pytest.mark.asyncio
async def test_probe_cmd_renders_html_card_and_cleans_up(tmp_path, monkeypatch):
    sample_file = tmp_path / "clip.mkv"
    sample_file.write_bytes(b"0" * 64)
    work_dir = tmp_path / "probe_work"
    work_dir.mkdir()
    edited: list[str] = []
    cleaned_dl = AsyncMock()
    cleaned_dirs: list[str] = []

    async def fake_acquire(_ev, _toks, _cli, _wd, _st):
        return (
            str(sample_file),
            "clip.mkv",
            SimpleNamespace(clean_download=cleaned_dl),
            None,
        )

    async def fake_edit(_msg, text, **_kw):
        edited.append(str(text))

    async def fake_rmtree(path):
        cleaned_dirs.append(str(path))

    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _e: 1)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=SimpleNamespace(id=10)))
    monkeypatch.setattr(media_tools, "safe_join_under", lambda *_a: str(work_dir))
    monkeypatch.setattr(media_tools, "_acquire_media_source", fake_acquire)
    monkeypatch.setattr(media_tools, "edit_message", fake_edit)
    monkeypatch.setattr(media_tools, "async_rmtree", fake_rmtree)
    monkeypatch.setattr(
        media_profile,
        "build_media_inspection",
        AsyncMock(return_value={"html": "<b>🔍 Media Inspector</b> · <code>clip.mkv</code>"}),
    )

    event = SimpleNamespace(sender_id=1, chat_id=-100, id=7)
    await media_tools.probe_cmd(event, "", SimpleNamespace())

    assert edited and "Media Inspector" in edited[-1]
    assert cleaned_dl.await_count == 1
    assert cleaned_dirs == [str(work_dir)]


# ---------------------------------------------------------------------------
# 5. Dashboard GET /api/queue/inspect auth & response schema
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dashboard_queue_inspect_auth_and_modes(tmp_path, monkeypatch):
    token = "stage3-inspect-secret"
    app = create_app(token)
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    _bot.queue.clear()
    _bot.queue_meta.clear()

    qid = (-100777, 101)
    _bot.queue[qid] = ["Stage3_Demo.mkv", (1, None), (0, 0, ("tg", "None"), None, (True, None))]
    _bot.queue_meta[qid] = {"ladder": [1080, 720], "height": 1080, "category": "anime"}
    job_id = web_api.identity(qid)

    try:
        async with TestClient(TestServer(app)) as client:
            # 1. Unauthenticated -> 401
            r_unauth = await client.get(f"/api/queue/inspect?id={job_id}")
            assert r_unauth.status == 401

            headers = {"Authorization": f"Bearer {token}"}

            # 2. Missing id -> 400
            r_bad = await client.get("/api/queue/inspect", headers=headers)
            assert r_bad.status == 400

            # 3. Unknown id -> 404
            r_miss = await client.get("/api/queue/inspect?id=nonexistent", headers=headers)
            assert r_miss.status == 404

            # 4. Queued metadata fallback (no local file) -> 200 probed=False
            r_meta = await client.get(f"/api/queue/inspect?id={job_id}", headers=headers)
            assert r_meta.status == 200
            body_meta = await r_meta.json()
            assert body_meta["ok"] is True
            assert body_meta["probed"] is False
            assert body_meta["ladder"] == [1080, 720]
            assert body_meta["inspection"]["classification"]["category"] == "anime"

            # 5. Local staged file present -> 200 probed=True
            staged = tmp_path / "Stage3_Demo.mkv"
            staged.write_bytes(b"x" * 128)
            monkeypatch.setattr(web_api.os_utils, "safe_join_under", lambda *_a: str(staged))
            monkeypatch.setattr(
                media_profile,
                "build_media_inspection",
                AsyncMock(
                    return_value={
                        "filename": "Stage3_Demo.mkv",
                        "duration": 120.0,
                        "size_bytes": 128,
                        "video": {
                            "codec": "h264",
                            "resolution": "1920x1080",
                            "fps": 24.0,
                            "bit_depth": 8,
                            "is_hdr": False,
                            "hdr_label": "SDR",
                            "bitrate_kbps": 2500,
                            "interlaced_hint": False,
                        },
                        "audio": [],
                        "subtitles": [],
                        "chapters": {"count": 0, "op_ed_count": 0, "op_ed_titles": [], "items": []},
                        "classification": {"category": "anime", "confidence": 0.9},
                        "recommendation": {"preset": "anime10", "crf": 26, "summary": "", "reason": ""},
                        "html": "<b>ok</b>",
                    }
                ),
            )
            r_probed = await client.get(f"/api/queue/inspect?id={job_id}", headers=headers)
            assert r_probed.status == 200
            body_probed = await r_probed.json()
            assert body_probed["ok"] is True
            assert body_probed["probed"] is True
            assert body_probed["inspection"]["video"]["codec"] == "h264"
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
