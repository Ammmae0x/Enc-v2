import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.config import _bot
from bot.utils import autorule_utils as rules
from bot.utils import content_classifier as classifier
from bot.utils import history_utils, preset_utils
from bot.utils import intel_settings as intel
from bot.utils import media_sampling as sampling
from bot.utils import quality_utils as quality
from bot.utils import quarantine_utils as quarantine
from bot.utils import queue_intel as queue
from bot.utils import video_intel as video
from bot.utils.ui_utils import get_button_data_str
from bot.workers.auto import transcode
from bot.workers.handlers import e_callbacks, media_tools, settings


@pytest.mark.parametrize("key", intel.DEFAULTS)
def test_settings_schema_and_controls(key):
    default = intel.DEFAULTS[key]
    assert key in settings.ALLOWLISTED_SETTING_KEYS
    assert intel.validate(key, default) == default
    if key in intel.LIMITS:
        _, lo, hi = intel.LIMITS[key]
        for n in (lo, hi):
            assert intel.validate(key, n) == n
        for bad in (lo - 1, hi + 1, "nan"):
            with pytest.raises(ValueError):
                intel.validate(key, bad)
    if key in intel.ENUMS:
        with pytest.raises(ValueError):
            intel.validate(key, "bogus")
    if key not in intel.CYCLES and not isinstance(default, bool):
        return
    group = settings.intel_group(key)
    for page in range(10):
        _, buttons = settings.intel_panel(group, page)
        codes = [get_button_data_str(b) for row in buttons for b in row]
        assert all(len(code.encode()) <= 64 for code in codes)
        callback = f"cfg_cycle_{page}_{key}"
        if callback in codes:
            assert (
                e_callbacks._resolve_callback_handler(callback)
                == e_callbacks.settings_panel_callback
            )
            _, html, _ = settings.handle_settings_callback_action(callback)
            assert key in html
            assert getattr(_bot, key) == intel.next_value(key, default)
            return
    pytest.fail(key)


@pytest.mark.parametrize("name", intel.PROFILES)
def test_quick_profiles(name):
    _bot.auto_edge_trim = True
    _bot.classifier_overrides = {"demo": {"keywords": ["demo"]}}
    toast, _, buttons = settings.handle_settings_callback_action(f"cfg_profile_{name}")
    assert name in toast and buttons and not _bot.auto_edge_trim
    assert _bot.post_encode_sanity_gate
    assert "demo" in _bot.classifier_overrides
    stored = json.loads(Path(settings.SETTINGS_FILE).read_text())
    assert all(stored[k] == v for k, v in intel.PROFILES[name].items())
    if name == "railway_balanced":
        assert not stored["classifier_visual_probe"]


async def test_settings_commands_and_migration(monkeypatch):
    event = NS(sender_id=1, reply=AsyncMock())
    monkeypatch.setattr(settings, "user_is_owner", lambda _: True)
    monkeypatch.setattr(_bot, "quiet_mode", True)
    await settings.settings_cmd(event, "set quiet_mode off")
    assert not _bot.quiet_mode
    await settings.settings_cmd(event, "set smart_fps_max 97")
    assert _bot.smart_fps_max == 97
    await settings.settings_cmd(event, "reset smart_fps_max")
    assert _bot.smart_fps_max == 60
    await settings.settings_cmd(event, "profile max_quality")
    assert _bot.auto_quality_retry
    await settings.settings_cmd(event, "reset intel")
    assert not _bot.auto_quality_retry
    settings.apply_settings_dict({"visual_diff_log_channel": True})
    assert _bot.visual_diff_delivery == "both"
    settings.apply_settings_dict(
        {"visual_diff_delivery": "log_only", "visual_diff_log_channel": True}
    )
    assert _bot.visual_diff_delivery == "log_only"


async def test_category_binding_and_preview(monkeypatch):
    classifier.category_command('add tutorials "My course"')
    classifier.category_command(
        "bind tutorials aq_mode=3 deblock=-1,-1 crf_delta=-2 preset=anime10 auto_spoiler=true"
    )
    assert "tutorials" in classifier.category_command("list")
    assert (
        classifier.classify("MY_course", {}, overrides=_bot.classifier_overrides)[0]
        == "tutorials"
    )
    assert (
        classifier.classify(
            "MY_course",
            {"format": {"tags": {"title": "onlyfans"}}},
            overrides=_bot.classifier_overrides,
        )[0]
        == "nsfw"
    )
    rule = rules.parse_autorule_spec("category=tutorials,gaming -> preset=fast720")
    assert rules._normalize_loaded_rule(rule)["matchers"] == rule["matchers"]
    assert (
        rules.parse_autorule_spec(rules.format_rule_summary(rule))["matchers"]
        == rule["matchers"]
    )
    impact = rules.preview_autorule_impact(
        [rule], [], [{"filename": "my course"}, {"filename": "other"}]
    )
    assert impact["needs_probe_count"] == 1 and len(impact["changed_items"]) == 1
    monkeypatch.setattr(rules, "load_autorules", list)

    async def process():
        decisions = {}
        result = await transcode._evaluate_post_probe_autorules(
            (1, 2),
            chat_id=1,
            name="my course",
            dl="",
            src_meta={"duration": 60},
            input_duration=60,
            decisions=decisions,
        )
        assert decisions["category"] == "tutorials"
        return result[0]

    assert await process() == {"preset": "anime10", "spoiler": True}
    monkeypatch.setattr(rules, "load_autorules", lambda: [rule])
    assert (await process())["preset"] == "fast720"
    _bot.queue_meta[(1, 2)] = {"explicit_fields": ["preset"], "preset": "anime10"}
    assert "preset" not in await process()
    with pytest.raises(ValueError):
        classifier.category_command("bind tutorials crf_delta=5")
    classifier.category_command("remove tutorials my course")
    assert not _bot.classifier_overrides["tutorials"]["keywords"]
    classifier.category_command("remove tutorials")
    assert not _bot.classifier_overrides


@pytest.mark.parametrize("flag", ["-crf", "-cq", "-qp"])
async def test_retry_quality_flags(tmp_path, monkeypatch, flag):
    out = str(tmp_path / "video.mkv")
    Path(out).write_bytes(b"original")
    info = {}
    attempts = []

    async def execute(args, path):
        attempts.append(args[2])
        Path(path).write_bytes(args[2].encode())

    monkeypatch.setattr(quality, "sanity", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(
        quality,
        "metrics",
        AsyncMock(side_effect=[{"ssim": x} for x in (0.8, 0.9, 0.96, 0.96)]),
    )
    opts = dict(
        intel.DEFAULTS,
        auto_quality_retry=True,
        quality_max_retries=2,
        quality_retry_crf_step=4,
        quality_min_crf=18,
    )
    for _ in range(2):
        await quality.measure_and_retry(
            "src", out, 60, info, opts, ["ffmpeg", flag, "23", out], execute
        )
    assert attempts == ["19", "18"] and Path(out).read_bytes() == b"18"
    assert (
        info["retry_old_crf"],
        info["retry_new_crf"],
        info["retry_old_ssim"],
        info["retry_new_ssim"],
    ) == (23, 18, 0.8, 0.96)


@pytest.mark.parametrize(
    "delivery,mode,category,spoiler,expected",
    [
        ("both", "nsfw_only", "nsfw", True, [42, -100]),
        ("dm_only", "off", "nsfw", False, [42]),
        ("log_only", "always", "anime", True, [-100]),
        ("dm_only", "nsfw_only", "anime", False, [42]),
    ],
)
async def test_visual_caption(
    monkeypatch, tmp_path, delivery, mode, category, spoiler, expected
):
    src, out = tmp_path / "<src>", tmp_path / "out"
    src.write_bytes(b"aa")
    out.write_bytes(b"a")
    monkeypatch.setattr(
        quality,
        "probe_media_profile",
        AsyncMock(
            return_value={
                "width": 640,
                "height": 360,
                "size_bytes": 10,
                "bitrate_bps": 2000,
            }
        ),
    )
    monkeypatch.setattr(
        quality, "frame", AsyncMock(side_effect=lambda *_: Image.new("RGB", (48, 27)))
    )
    seen = []

    async def send(chat, path, **kw):
        with Image.open(path) as img:
            seen.append((chat, img.size, kw))

    options = {
        "visual_diff_hd": True,
        "visual_diff_frames": 4,
        "visual_diff_spoiler": mode,
        "visual_diff_delivery": delivery,
    }
    await quality.visual(
        src,
        out,
        60,
        {"category": category, "preset": "fast720", "ssim": 0.94, "psnr": 37},
        NS(send_photo=send),
        42,
        NS(OWNER="1", LOG_CHANNEL=-100),
        options,
    )
    assert [v[0] for v in seen] == expected and quality.frame.await_count == 8
    for _, size, kw in seen:
        assert size == (972, 1196)
        assert kw["has_spoiler"] is spoiler
        assert all(
            x in kw["caption"]
            for x in ("&lt;src&gt;", "50.0%", "SSIM", "PSNR", "fast720")
        )


async def test_sample_progress_and_profiles(monkeypatch, tmp_path):
    dest = tmp_path / "sample.mp4"
    dest.write_bytes(b"demo")
    runner = AsyncMock()
    monkeypatch.setattr(sampling, "run", runner)
    await sampling.sample(
        ["ffmpeg", "-i", "src", "-progress", "pipe:1", "-crf", "20", "out"],
        "out",
        dest,
        1,
        5,
    )
    assert not set(runner.await_args.args).intersection({"-progress", "pipe:1"})
    mock = AsyncMock(return_value=300)
    monkeypatch.setattr(sampling, "sample", mock)
    settings = {
        "sample_crf_min_duration": 30,
        "sample_crf_min_delta": -4,
        "sample_crf_max_delta": 5,
    }
    for profile, expected in [("quality", -4), ("balanced", -1), ("compact", 0)]:
        settings["sample_crf_profile"] = profile
        assert await sampling.crf_delta([], "test.mkv", 90, 1000, settings) == expected
    mock.return_value = 1500
    assert await sampling.crf_delta([], "test.mkv", 90, 1000, settings) == 5


@pytest.mark.parametrize(
    "height,kbps", [(480, 400), (720, 700), (1080, 1200), (2160, 4000)]
)
def test_low_rate_tiers(height, kbps):
    p = {
        "width": height * 16 // 9,
        "height": height,
        "vbitrate_bps": kbps * 1000,
        "pix_fmt": "yuv420p",
        "audio_streams": [],
        "vcodec": "h264",
    }
    assert video.low_rate(p, intel.DEFAULTS)
    modern = dict(intel.DEFAULTS, low_bitrate_codecs="modern_only")
    assert not video.low_rate(p, modern)
    assert video.low_rate(dict(p, vcodec="vp9"), modern)
    assert video.low_rate(p, dict(modern, low_bitrate_codecs="h264_plus"))
    assert not video.low_rate(dict(p, vbitrate_bps=kbps * 1000 + 1), intel.DEFAULTS)


@pytest.mark.parametrize(
    "label", ["Vol 1", "CD1", "Disc 1", "#01", "[01]", "- 01", "S01E01"]
)
def test_series(label):
    assert queue.series(f"Show {label} [1080p].mkv")[-1] == 1


@pytest.mark.parametrize(
    "label", ["1080p", "2026", "x265", "2160p", "10bit", "720p", "[2020]"]
)
def test_not_series(label):
    assert queue.series(f"Show - {label}.mkv") is None


def test_queue_policies():
    state = NS(
        queue_dedup_scope="queue_only",
        queue_dedup_size_tol_pct=5,
        queue_dedup_dur_tol_sec=3,
        queue_meta={1: {"size_bytes": 100, "media_seconds": 10}},
        quick_wins_first=True,
        quick_wins_fairness_streak=1,
    )
    items = {1: ["Title.mkv"]}
    assert queue.duplicate("Title.mp4", 13, 105, items, state.queue_meta, [], state)
    state.queue_dedup_scope = "history_only"
    assert not queue.duplicate("Title.mp4", 13, 105, items, state.queue_meta, [], state)
    assert queue.duplicate(
        "Title.mp4",
        13,
        105,
        {},
        {},
        [{"name": "Title.mkv", "input_bytes": 100, "media_seconds": 10}],
        state,
    )
    items[2] = ["Heavy"]
    state.queue_meta[2] = {"size_bytes": 3000 * 1024**2}
    assert queue.choose(list(items.items()), state, claim=True)[0] == 1
    assert queue.choose(list(items.items()), state)[0] == 2


async def test_qplan_detail(monkeypatch):
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock())
    for k in range(7):
        _bot.queue[k] = [f"clip{k}"]
        _bot.queue_meta[k] = {
            "size_bytes": (k + 1) * 300 * 1024**2,
            "media_seconds": 10 + k,
        }
    await media_tools.qplan_cmd(NS(sender_id=42), "50 detail")
    result = media_tools.reply_message.await_args.args[1]
    assert all(
        x in result for x in ("Quick", "Medium", "Heavy", "Night Window", "clip6")
    )
    assert result.count("clip") == 5


def test_history_filters(monkeypatch):
    rows = [
        {
            "name": f"Test {i}",
            "category": "Anime",
            "preset": "fast",
            "ssim": 0.90,
            "saved_pct": 50,
            "remuxed": False,
        }
        for i in range(15)
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": [{"name": "test"}, *rows]})
    query = "test cat:anime preset:FAST min_saved:45 max_ssim:0.91 remux:no"
    assert "page:2" in history_utils.search_history(query)
    assert "Test 0" in history_utils.search_history(query + " page:2")
    for term in ("remux:yes", "max_ssim:0.89", "min_saved:60", "cat:other"):
        assert "No matching" in history_utils.search_history("test " + term)
    assert "Invalid" in history_utils.search_history("page:0")


async def test_benchmark_and_authorization(monkeypatch, tmp_path):
    names, slot, opts = media_tools.parse_abtest("current x y z #1 --at 50 --dur 15")
    assert (names, slot, opts) == (
        ["current", "x", "y", "z"],
        "1",
        {"at": 50, "duration": 15},
    )
    for args in ("a b --dur 9", "a b --at 91", "a b c d e", "a"):
        with pytest.raises(ValueError):
            media_tools.parse_abtest(args)
    from bot.utils import media_profile

    monkeypatch.setattr(
        media_profile, "probe_media_profile", AsyncMock(return_value={"duration": 120})
    )
    monkeypatch.setattr(sampling, "run", AsyncMock())
    monkeypatch.setattr(sampling, "sample", AsyncMock(side_effect=[300, 100, 500, 800]))
    monkeypatch.setattr(quality, "metrics", AsyncMock(return_value={"ssim": 0.95}))
    presets = [{"name": n, "command": 'ffmpeg -i "{}" -crf 20 "{}"'} for n in names]
    result = await sampling.compare_presets("src", presets, tmp_path, **opts)
    assert "SSIM/MB leader · x (efficiency only)" in result
    assert "Vs current sample · ΔSSIM · Speed · Size" in result
    assert any(line.startswith("x · ") and line.endswith("-66.7%") for line in result.splitlines())
    choice = preset_utils.get_preset("anime10")
    data = get_button_data_str(media_tools.comparison_buttons([choice])[0][0])
    assert (
        e_callbacks._resolve_callback_handler(data) == e_callbacks.flex_tools_callback
    )
    monkeypatch.setattr(
        media_tools, "extract_callback_identity", lambda _: (42, None, None, data)
    )
    monkeypatch.setattr(media_tools, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(preset_utils, "activate_preset", AsyncMock())
    for owner in (False, True, True):
        monkeypatch.setattr(media_tools, "user_is_owner", lambda _, owner=owner: owner)
        await media_tools.flex_callback(None, None)
        assert preset_utils.activate_preset.await_count == int(owner)


async def test_quarantine_ui():
    _bot.quarantine = {
        f"{i:012d}": {
            "held": True,
            "count": 3,
            "record": {"name": str(i), "reason": "Sanity gate"},
        }
        for i in range(10)
    }
    text, buttons = await quarantine.panel()
    assert "Sanity Gate 10" in text
    assert (
        e_callbacks._resolve_callback_handler(get_button_data_str(buttons[0][0]))
        == e_callbacks.flex_tools_callback
    )
    _, (text, buttons) = await quarantine.panel_action(
        get_button_data_str(buttons[-2][0])
    )
    assert "page 2" in text
    old = get_button_data_str(buttons[0][1])
    _, (_, buttons) = await quarantine.panel_action(old)
    assert len(_bot.quarantine) == 9
    _, (_, confirm) = await quarantine.panel_action(get_button_data_str(buttons[-1][1]))
    assert len(_bot.quarantine) == 9
    await quarantine.panel_action(get_button_data_str(confirm[0][0]))
    assert not _bot.quarantine
    assert "changed" in (await quarantine.panel_action(old))[0]


async def test_legacy_strip_client_and_fallback():
    calls = []

    async def send(chat, path):
        calls.append((chat, path))

    await quality.send_strip(
        NS(send_photo=send), 42, [42], 42, "photo", caption="Diff", spoiler=True
    )
    assert calls == [(42, "photo")]


async def test_safety_limits(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sampling, "read_container_memory", lambda: {"free_bytes": 200 * 1024**2}
    )
    _bot.sampling_min_free_ram_mb = 256
    with pytest.raises(RuntimeError, match="headroom"):
        await sampling.run("-version")
    monkeypatch.setattr(
        sampling,
        "run",
        AsyncMock(
            return_value="black_start:0 black_end:3 silence_start: 0 silence_end: 2"
        ),
    )
    assert await sampling.edges("src", 100, 1) == (0, 0)
    path = tmp_path / "video"
    path.write_bytes(b"video")
    _bot.sanity_duration_tol_pct = 5
    monkeypatch.setattr(
        quality,
        "probe_media_profile",
        AsyncMock(
            return_value={
                "duration": 104,
                "video_streams": [{"nb_frames": 50}],
                "width": 200,
                "height": 100,
            }
        ),
    )
    assert (await quality.sanity(path, 100, False))[0]
    _bot.sanity_duration_tol_pct = 2
    assert not (await quality.sanity(path, 100, False))[0]


async def test_classifier_probe_control_and_transforms(monkeypatch):
    p = {
        "duration": 60,
        "fps": 30,
        "video_streams": [{}],
        "audio_streams": [],
        "subtitle_streams": [],
        "width": 1280,
        "height": 720,
    }
    monkeypatch.setattr(classifier, "frame", AsyncMock())
    assert await classifier.detect("src", "unknown", p, visual=False) == ("general", 0)
    classifier.frame.assert_not_called()
    opts = dict(
        intel.DEFAULTS,
        content_classifier_mode="auto_tune",
        classifier_overrides={
            "custom": {"aq_mode": 3, "deblock": "-1,2", "crf_delta": -2}
        },
    )
    args = ["ffmpeg", "-i", "src", "-c:v", "libx265", "-crf", "23", "out.mkv"]
    for explicit in (False, True):
        result = video.transform(
            args,
            "out.mkv",
            p,
            opts,
            {"category": "custom", "explicit_preset": explicit},
        )
        assert video.option(result, "-crf") == ("23" if explicit else "21")
        assert "aq-mode=3:deblock=-1,2" in result


async def test_panel_auth(monkeypatch):
    for mod, func, data in (
        (settings, settings.handle_settings_callback, "cfg_profile_max_quality"),
        (media_tools, media_tools.flex_callback, "flex_q_clear_-_1_x"),
    ):
        monkeypatch.setattr(
            mod,
            "extract_callback_identity",
            lambda _, data=data: (42, None, None, data),
        )
        monkeypatch.setattr(mod, "safe_callback_answer", AsyncMock())
        monkeypatch.setattr(mod, "user_is_owner", lambda _: False)
        await func(None, None)
        assert "Owner only" in mod.safe_callback_answer.await_args.args[1]
    assert not _bot.auto_quality_retry


async def test_abtest_current_command(monkeypatch):
    from bot.utils import queue_utils

    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(
        media_tools, "_get_active_ffmpeg_template", lambda: "current-command"
    )
    monkeypatch.setattr(
        media_tools, "_get_pyro_reply_target", AsyncMock(return_value=NS(video=True))
    )
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: False)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=NS(id=12)))
    monkeypatch.setattr(
        media_tools,
        "downloader",
        lambda **_: NS(start=AsyncMock(return_value=True), path="video"),
    )
    monkeypatch.setattr(sampling, "compare_presets", AsyncMock(return_value="Winner"))
    event = NS(chat_id=42, sender_id=42, is_reply=True, get_reply_message=AsyncMock())
    await media_tools.abtest_cmd(
        event, "current anime10 fast720 --dur 12 --at 40", None
    )
    call = sampling.compare_presets.await_args
    assert call.args[1][0]["command"] == "current-command" and len(call.args[1]) == 3
    assert call.kwargs == {"duration": 12, "at": 40}
    assert not call.args[2].exists()
    assert len(media_tools.reply_message.await_args.kwargs["buttons"]) == 2


@pytest.mark.integration
async def test_four_real_encodes_and_progress_cleanup(tmp_path):
    src = tmp_path / "fixture.mkv"
    await sampling.run(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=duration=2:size=160x90:rate=12",
        "-c:v",
        "libx264",
        "-threads",
        1,
        src,
    )
    progress = tmp_path / "progress.log"
    choices = [
        {
            "name": name,
            "command": f'ffmpeg -i "{{}}" -progress "{progress}" -c:v libx264 -crf {value} "{{}}"',
        }
        for name, value in zip(
            ("current", "fine", "balanced", "small"), (18, 21, 24, 29)
        )
    ]
    table = await sampling.compare_presets(
        str(src), choices, tmp_path, duration=10, at=65
    )
    assert all(preset["name"] in table for preset in choices)
    assert "sample failed" not in table and "SSIM/MB leader" in table
    assert "Vs current sample" in table
    assert not progress.exists() and not list(tmp_path.glob("test-*.mkv"))
