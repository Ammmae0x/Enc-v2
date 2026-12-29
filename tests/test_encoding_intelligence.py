import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.startup import after
from bot.utils import (
    audio_utils,
    content_classifier,
    ffmpeg_errors,
    intel_settings,
    os_utils,
)
from bot.utils import media_sampling as ms
from bot.utils import quality_utils as quality
from bot.utils import video_intel as vi
from bot.utils.media_profile import parse_ffprobe_payload
from bot.workers.handlers import settings


@pytest.fixture
def profile():
    return parse_ffprobe_payload(
        {
            "format": {"duration": "300", "bit_rate": "900000"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "width": 1280,
                    "height": 720,
                    "avg_frame_rate": "120/1",
                    "codec_name": "h264",
                    "pix_fmt": "yuv420p",
                    "bit_rate": "600000",
                    "color_space": "bt709",
                    "color_range": "tv",
                    "color_transfer": "bt709",
                    "color_primaries": "bt709",
                    "sample_aspect_ratio": "4:3",
                    "side_data_list": [{"rotation": 90}],
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "channels": 2,
                    "bit_rate": "96000",
                    "tags": {"language": "en"},
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "channels": 2,
                    "bit_rate": "96000",
                    "tags": {"language": "ja"},
                    "disposition": {"default": 1},
                },
                {
                    "index": 3,
                    "codec_type": "subtitle",
                    "codec_name": "hdmv_pgs_subtitle",
                },
                {"index": 4, "codec_type": "subtitle", "codec_name": "subrip"},
            ],
        },
        "input",
    )


def cmd(*args):
    return ["ffmpeg", "-i", "src", "-c:v", "libx265", *args, "test.mp4", "-y"]


def options(**kwargs):
    return dict(intel_settings.DEFAULTS, **kwargs)


@pytest.mark.parametrize("error", [TypeError, ValueError])
async def test_restart_uninspectable_handler(monkeypatch, error):
    term = AsyncMock()
    monkeypatch.setattr(type(term), "__signature__", property(Mock(side_effect=error)), raising=False)
    monkeypatch.setattr(after, "on_termination", term)
    monkeypatch.setattr(os_utils, "clean_inactive_workspace_dirs", Mock())
    await os_utils._graceful_restart_drain()
    term.assert_awaited_once_with(exit_process=False, send_goodbye=False)


async def test_cancelled_restart(monkeypatch):
    term = AsyncMock(side_effect=asyncio.CancelledError)
    clean = Mock()
    launch = Mock()
    monkeypatch.setattr(after, "on_termination", term)
    monkeypatch.setattr(os_utils, "clean_inactive_workspace_dirs", clean)
    monkeypatch.setattr(os_utils, "_exec_bot_process", launch)
    await os_utils.re_x("restart", "123")
    term.assert_awaited_once_with(exit_process=False, send_goodbye=False)
    clean.assert_called_once_with(preserve_journal=True)
    launch.assert_called_once_with("restart", "123")
    monkeypatch.setattr(
        os_utils,
        "_graceful_restart_drain",
        AsyncMock(side_effect=asyncio.CancelledError),
    )
    with pytest.raises(asyncio.CancelledError):
        await os_utils.re_x("restart", "456")
    launch.assert_called_with("restart", "456")


def test_exec_or_die(monkeypatch):
    monkeypatch.setattr(logging, "shutdown", Mock())
    monkeypatch.setattr(os_utils.os, "execl", Mock(side_effect=KeyboardInterrupt))
    stop = Mock(side_effect=SystemExit(1))
    monkeypatch.setattr(os_utils.os, "_exit", stop)
    with pytest.raises(SystemExit):
        os_utils._exec_bot_process()
    stop.assert_called_once_with(1)


@pytest.mark.parametrize("fps", [23.976, 24, 25, 30, 50, 60, 90, 120])
def test_fps(profile, fps):
    profile["fps"] = fps
    a = cmd("-vf", "scale=-2:720")
    b = vi.transform(a, "test.mp4", profile, options(smart_fps_cap=True), {})
    if fps <= 60:
        assert b == a
    else:
        assert b.count("-vf") == 1 and vi.option(b, "-vf") == "scale=-2:720,fps=60"


def test_display_tags_gop(profile):
    s = options(
        auto_rotation_fix=True, preserve_color_tags=True, stream_faststart_gop=True
    )
    a = vi.transform(cmd("-vf", "scale=1280:720"), "test.mp4", profile, s, {})
    assert "setsar=1" in vi.option(a, "-vf") and "720:-2" in vi.option(a, "-vf")
    assert (
        vi.option(a, "-colorspace") == "bt709" and vi.option(a, "-color_range") == "tv"
    )
    assert vi.option(a, "-g") == "300" and "+faststart" in a
    b = vi.transform(
        cmd("-vf", "tonemap=hable", "-g", "50", "-movflags", "+faststart"),
        "test.mp4",
        profile,
        s,
        {},
    )
    assert "-color_trc" not in b and b.count("-g") == b.count("-movflags") == 1


def test_audio_flags(profile):
    flags = [
        "-b:a",
        "-ab",
        "-vbr",
        "-ac",
        "-ar",
        "-compression_level",
        "-application",
        "-q:a",
        "-profile:a",
        "-b:a:0",
    ]
    a = cmd(
        "-map", "0:a", "-c:a", "libopus", *[x for flag in flags for x in (flag, "2")]
    )
    b, _ = audio_utils.apply_smart_audio_policy(a, profile, "copy_compact")
    assert vi.option(b, "-c:a") == "copy"
    assert not set(b).intersection(flags)


def test_languages_and_subtitles(profile):
    assert vi.language("eng") == vi.language("en")
    assert vi.language("fre") == vi.language("fra")
    for code, index in (("eng", 1), ("jpn", 2), ("ara", 2)):
        b = vi.transform(
            cmd("-map", "0"),
            "test.mp4",
            profile,
            options(audio_lang_filter=code, subtitle_hygiene=True),
            {},
        )
        assert f"0:{index}" in b and "0:3" not in b and "mov_text" in b and "0:4" in b
    assert vi.select(profile["audio_streams"][:1], "ara", True)[0]["index"] == 1


def test_low_rate(profile):
    profile["subtitle_streams"] = []
    info = {}
    b = vi.transform(
        cmd(), "test.mp4", profile, options(smart_low_bitrate_bypass=True), info
    )
    assert "copy" in b and info["bypass_reason"]
    profile["vbitrate_bps"] = 701000
    assert not vi.low_rate(profile, options())


@pytest.mark.parametrize(
    "name,category",
    [
        ("Anime", "anime"),
        ("movie", "live_action"),
        ("screen_recording", "screencast"),
        ("gameplay", "gaming"),
        ("NBA", "sports"),
        ("lecture", "lecture"),
        ("official MV", "music_video"),
        ("natgeo", "documentary"),
        ("tiktok", "mobile_vertical"),
        ("Brazzers", "nsfw"),
        ("unknown", "general"),
    ],
)
def test_classification(profile, name, category):
    profile.update(width=1280, height=720)
    assert content_classifier.classify(name, profile)[0] == category
    a = cmd("-x265-params", "aq-mode=1")
    res = vi.transform(
        a,
        "test.mp4",
        profile,
        options(content_classifier_mode="auto_tune"),
        {"category": category},
    )
    if category == "general":
        assert res == a
    else:
        db = str(vi.RULES[category][2])
        if "," not in db:
            db += "," + db
        assert res == cmd("-x265-params", f"aq-mode=1:deblock={db}")


async def test_probes_and_tuner(monkeypatch):
    assert ms.interlaced("Multi frame detection: TFF: 50 BFF: 40 Progressive: 10")
    assert not ms.interlaced("Multi frame detection: TFF: 2 BFF: 0 Progressive: 120")
    log = "black_start:0 black_end:3 silence_start: 0 silence_end: 2"
    assert ms.edge(log, 20, False) == 1.75
    assert ms.edge("black_start:0 black_end:3", 20, False) == 0
    monkeypatch.setattr(ms, "run", AsyncMock(return_value=log))
    assert await ms.edges("src", 40) == (0, 0)
    assert await ms.edges("src", 120) == (1.75, 0)
    mock = AsyncMock(return_value=1100)
    monkeypatch.setattr(ms, "sample", mock)
    assert await ms.crf_delta(cmd(), "test.mp4", 300, 1000) == 3
    assert mock.await_count == 3
    mock.return_value = 100
    assert await ms.crf_delta(cmd(), "test.mp4", 300, 1000) == -2
    assert await ms.crf_delta(cmd(), "test.mp4", 110, 1000) == 0


async def test_sanity(profile, tmp_path, monkeypatch):
    out = tmp_path / "file"
    out.write_bytes(b"data")
    monkeypatch.setattr(quality, "probe_media_profile", AsyncMock(return_value=profile))
    profile["video_streams"][0]["nb_frames"] = "1"
    assert (await quality.sanity(out, 300, True))[0]
    assert not (await quality.sanity(out, 320, True))[0]
    profile["has_audio"] = False
    assert not (await quality.sanity(out, 300, True))[0]
    profile["video_streams"][0]["nb_frames"] = "0"
    assert not (await quality.sanity(out, 300, False))[0]
    profile["video_streams"] = []
    assert not (await quality.sanity(out, 300, False))[0]


async def test_retry_and_direct_diff(tmp_path, monkeypatch):
    out = str(tmp_path / "test.mp4")
    info = {}
    monkeypatch.setattr(quality, "metrics", AsyncMock(return_value={"ssim": 0.85}))
    monkeypatch.setattr(quality, "sanity", AsyncMock(return_value=(False, "bad")))
    execute = AsyncMock()
    for _ in range(2):
        await quality.measure_and_retry(
            "src",
            out,
            300,
            info,
            options(auto_quality_retry=True),
            ["ffmpeg", "-crf", "25", out],
            execute,
        )
    execute.assert_awaited_once()
    assert float(execute.await_args.args[0][2]) == 23
    client = SimpleNamespace(
        send_photo=AsyncMock(side_effect=[RuntimeError(), None, None])
    )
    await quality.send_strip(client, 42, ["99"], -100, "strip")
    assert [a.args[0] for a in client.send_photo.await_args_list] == [42, 99, -100]


@pytest.mark.parametrize(
    "reason,rc,word",
    [
        ("", -9, "SIGKILL"),
        ("moov atom not found", 1, "MP4"),
        ("corrupt", 1, "Corrupt"),
        ("ENOSPC", 1, "Disk"),
        ("could not find tag", 1, "MKV"),
        ("permission denied", 1, "permissions"),
        ("no such file", 1, "Missing"),
        ("no such filter", 1, "filter"),
        ("timeout", 1, "stalled"),
    ],
)
def test_errors(reason, rc, word):
    assert word in ffmpeg_errors.diagnose(reason, rc)


def test_settings(monkeypatch):
    for key, value in intel_settings.DEFAULTS.items():
        assert key in settings.ALLOWLISTED_SETTING_KEYS
        assert intel_settings.validate(key, value) == value
    assert _bot.post_encode_sanity_gate
    with pytest.raises(ValueError):
        intel_settings.validate("quality_ssim_threshold", "nan")
    monkeypatch.setattr(_bot, "smart_fps_max", 60)
    settings.update_runtime_setting("smart_fps_max", "48", persist=False)
    assert settings.snapshot_runtime_settings()["smart_fps_max"] == 48


@pytest.mark.integration
async def test_real_media_policies(tmp_path):
    src = str(tmp_path / "src.mp4")
    out = str(tmp_path / "test.mp4")
    await ms.run(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=duration=3:size=160x90:rate=90",
        "-f",
        "lavfi",
        "-i",
        "sine=duration=3",
        "-c:v",
        "libx264",
        "-threads",
        1,
        "-c:a",
        "aac",
        src,
    )
    args = await vi.prepare(
        ["ffmpeg", "-i", src, "-c:v", "libx264", "-threads", "1", "-c:a", "copy", out],
        src,
        out,
        "movie",
        options(smart_fps_cap=True, stream_faststart_gop=True, audio_lang_filter="ara"),
        {},
    )
    await ms.run(*args[1:])
    p = await vi.probe_media_profile(out)
    assert p["fps"] == 60 and p["has_audio"]
    assert await quality.sanity(out, 3, True) == (True, None)
    assert (await quality.metrics(src, out, 3))["ssim"] > 0.55
    client = SimpleNamespace(send_photo=AsyncMock())
    await quality.visual(
        src, out, 3, {}, client, 42, SimpleNamespace(OWNER="42"), options()
    )
    client.send_photo.assert_awaited_once()
    assert not __import__("pathlib").Path(client.send_photo.await_args.args[1]).exists()
    presets = [
        {
            "name": f"crf{n}",
            "command": f'ffmpeg -i "{{}}" -c:v libx264 -crf {n} -c:a copy "{{}}" -y',
        }
        for n in (20, 28)
    ]
    table = await ms.compare_presets(src, presets, tmp_path)
    assert all(x in table for x in ("SSIM", "Speed", "crf20", "crf28"))


@pytest.mark.parametrize("send", [True, False])
async def test_goodbye_precedes_disconnect(monkeypatch, send):
    from bot.utils import db_utils, http_pool
    from bot.workers.auto.pipeline import upload_pipeline

    calls = []

    async def goodbye(*args, **kwargs):
        await asyncio.sleep(0)
        calls.append("goodbye")

    async def disconnect_coro():
        await asyncio.sleep(0.01)
        calls.append("disconnect")
        raise asyncio.CancelledError

    def disconnect():
        # Shutdown accepts both shielded futures and direct coroutines.
        return asyncio.shield(disconnect_coro()) if send else disconnect_coro()

    monkeypatch.setattr(after, "_terminating", False)
    monkeypatch.setattr(after, "_find_queue_worker_tasks", list)
    monkeypatch.setattr(
        after, "tele", SimpleNamespace(send_message=Mock())
    )
    monkeypatch.setattr(after, "pyro", SimpleNamespace(stop=disconnect))
    monkeypatch.setattr(after.conf, "LOG_CHANNEL", -1001)
    monkeypatch.setattr(after.tg_gate, "execute", goodbye)
    monkeypatch.setattr(after, "cancel_background_tasks", AsyncMock())
    monkeypatch.setattr(after, "kill_all_active_encoders", AsyncMock())
    monkeypatch.setattr(upload_pipeline, "begin_shutdown", Mock())
    monkeypatch.setattr(upload_pipeline, "shutdown", AsyncMock())
    monkeypatch.setattr(settings, "save_settings_store", Mock())
    monkeypatch.setattr(db_utils, "save2db", AsyncMock())
    monkeypatch.setattr(http_pool, "close_http_session", AsyncMock())
    await after.on_termination(False, send_goodbye=send)
    assert calls == (["goodbye", "disconnect"] if send else ["disconnect"])
    http_pool.close_http_session.assert_awaited_once()


async def test_probe_timeout_reaps(monkeypatch):
    proc = SimpleNamespace(
        returncode=None,
        kill=Mock(),
        communicate=AsyncMock(),
        stdout=SimpleNamespace(read=AsyncMock(side_effect=TimeoutError)),
    )
    monkeypatch.setattr(
        ms.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)
    )
    with pytest.raises(TimeoutError):
        await ms.run("-version", required=True)
    proc.kill.assert_called_once()
    proc.communicate.assert_awaited_once()


async def test_edge_budget_and_tune_cleanup(monkeypatch):
    probe = AsyncMock(
        return_value="black_start:0 black_end:15 silence_start: 0 silence_end: 15"
    )
    monkeypatch.setattr(ms, "run", probe)
    assert await ms.edges("src", 60) == (0, 0)
    sample = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(ms, "sample", sample)
    with pytest.raises(TimeoutError):
        await ms.crf_delta(cmd(), "test.mp4", 300, 1200)
    assert not sample.await_args.args[2].parent.exists()


def test_select_then_hygiene(profile):
    s = options(audio_lang_filter="en", subtitle_hygiene=True)
    args = vi.tracks(
        cmd("-map", "0")[:-2], profile, dict(s, subtitle_hygiene=False), ".mp4"
    )
    b = vi.transform(
        args + ["test.mp4", "-y"], "test.mp4", profile, s, {"audio_selected": True}
    )
    assert "0:1?" in b and "0:2?" not in b and "0:4" in b and "mov_text" in b


def test_preserve_mappings_for_copy(profile):
    profile["subtitle_streams"] = []
    args = cmd(
        "-map", "0:v:0", "-map", "0:a?", "-c:a", "aac", "-b:a", "128k", "-crf", "22"
    )
    b = vi.transform(
        args, "test.mp4", profile, options(smart_low_bitrate_bypass=True), {}
    )
    assert "copy" in b and "0:a?" in b and "-b:a" not in b and "-crf" not in b


def test_auto_tune_and_deinterlace(profile):
    b = vi.transform(
        cmd(),
        "test.mp4",
        profile,
        options(content_classifier_mode="auto_tune", auto_deinterlace=True),
        {"interlaced": True, "category": "anime"},
    )
    assert vi.option(b, "-vf") == "bwdif=mode=0:parity=-1:deint=1"
    assert "aq-mode=3" in vi.option(b, "-x265-params")


@pytest.mark.parametrize(("codec", "codec_flag", "original", "delta", "explicit", "expected"), [
    ("libsvtav1", "-c:v", 55, 2, False, 57),
    ("libsvtav1", "-c:v:0", 55, -2, False, 53),
    ("libsvtav1", "-codec:v:0", 62, 3, False, 63),
    ("libsvtav1", "-c:v", 55, 2, True, 55),
    ("libsvtav1", "-c:v", 38, 2, False, 40),
    ("libaom-av1", "-c:v", 54, 2, False, 56),
    ("libx265", "-c:v", 50, 3, False, 51),
    ("libx264", "-c:v", 50, 3, False, 51),
])
def test_category_crf_override_respects_software_encoder_range(
    profile, codec, codec_flag, original, delta, explicit, expected,
):
    settings = options(
        content_classifier_mode="auto_tune",
        classifier_overrides={"custom": {"crf_delta": delta}},
    )
    original_cmd = ["ffmpeg", "-i", "src", codec_flag, codec, "-crf", str(original), "test.mp4", "-y"]
    result = vi.transform(original_cmd, "test.mp4", profile, settings,
                          {"category": "custom", "explicit_preset": explicit})
    assert vi.option(result, "-crf") == str(expected)
    assert vi.option(original_cmd, "-crf") == str(original)
