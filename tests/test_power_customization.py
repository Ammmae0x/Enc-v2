from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from bot.config import _bot
from bot.utils import batch_digest, caption_template as templates, intel_settings, video_covers
from bot.utils.autorule_utils import apply_autorule_actions_to_meta, parse_autorule_spec, save_autorules, load_autorules
from bot.utils.track_utils import build_map_from_track_policy, default_track_policy, preferred_track_policy
from bot.utils.ui_utils import get_button_data_str
from bot.utils.workflow_profiles import validate_library
from bot.web import api, rbac
from bot.web.queue_bulk import QueueFilter
from bot.web.server import create_app
from bot.workers.auto.transcode_delivery import (
    apply_output_filename_template,
    evaluate_larger_output_policy,
    ladder_delivery_path,
    try_smaller_remux,
)
from bot.workers.handlers import settings


def test_template_aliases_and_portable_filename():
    template = "{clean_title} [{res} | {codec}] ({sub_lang}) · {host}"
    context = {"clean_name": "CON.mkv"}
    assert templates.render_filename_template(template, context, "encoded.mkv") == "_CON.mkv"
    context.update(clean_name="Film: / \x00.avi", res="1080p", vcodec="HEVC")
    name = templates.render_filename_template(template, context, "encoded.mp4")
    assert name == "Film [1080p HEVC].mp4"
    assert templates.render_caption_template("<b>{title}</b> [{sub_lang}] · {size}", {
        "title": "<script>", "out_size": "50 MiB",
    }) == "<b>&lt;script&gt;</b> 50 MiB"
    assert len(templates.render_filename_template("{title}", {"title": "文" * 300}, "test.mkv").encode()) <= 220
    assert templates.render_filename_template("[{host}]", {}, "legacy.mkv") == "legacy.mkv"
    assert templates.render_caption_template("{title} [({host})]", {"title": "Film"}) == "Film"
    with pytest.raises(ValueError, match="Unknown tokens"):
        templates.preview_media_template("filename_template", "{unknown}")


async def test_outputs_use_the_completed_artifact_and_ladder_alias_cleans_up(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("encode").mkdir()
    source = Path("input.mkv")
    source.write_bytes(b"source")
    output = Path("encode/legacy.mkv")
    output.write_bytes(b"encoded")
    monkeypatch.setattr("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value={
        "width": 1920, "height": 1080, "vcodec": "hevc",
    }))
    monkeypatch.setattr("bot.utils.journal_utils.record_checkpoint", lambda *a, **k: {})
    ctx = SimpleNamespace(
        policies={"filename_template": "{title} [{res} {codec}]"},
        name="input.mkv", title="Film", sn=None, epi=None, _src_meta={}, _qmeta_job={}, _job_preset_name="fast",
        decisions={}, job_val=None, out=str(output), dl=str(source),
        resume=SimpleNamespace(delivered=set(), stage=None), post_encode_stages=(), mux_args=None,
        queue_id=(1, 2), _pass_idx=0, _tpl_hash="test", kept_original_path=False, file_name=output.name,
    )
    async with ladder_delivery_path(ctx, str(output), 30) as alias:
        assert Path(alias).name == "Film [1080p HEVC].mkv"
        assert Path(alias).read_bytes() == b"encoded"
    assert not Path(alias).exists() and output.exists()
    await apply_output_filename_template(ctx, 30, 7)
    assert Path(ctx.out).name == "Film [1080p HEVC].mkv"
    assert Path(ctx.out).read_bytes() == b"encoded"
    assert source.exists() and not output.exists()


@pytest.mark.parametrize("side", [2, 3, 4])
async def test_custom_grid_extracts_one_tile_at_a_time_and_removes_scratch(tmp_path, monkeypatch, side):
    source, output = tmp_path / "source.mkv", tmp_path / "cover.jpg"
    source.touch()
    monkeypatch.setattr(video_covers, "probe_media_profile", AsyncMock(return_value={
        "duration": 100, "width": 160, "height": 100, "vcodec": "hevc",
    }))
    timestamps = []
    busy = False

    async def extract(_source, target, **kwargs):
        nonlocal busy
        assert not busy
        busy = True
        timestamps.append(kwargs["timestamp"])
        with Image.new("RGB", (160, 100), "#dd6644") as tile:
            tile.save(target)
        busy = False
        return True

    monkeypatch.setattr(video_covers, "_extract_still", extract)
    monkeypatch.setattr(video_covers, "is_image_blank_or_black", lambda _: False)
    assert await video_covers.prepare_original_video_cover(
        "grid_4x4", source, str(output), grid_layout=f"{side}x{side}",
        grid_timestamps=False, grid_header=True, grid_companion=side == 3,
    ) == str(output)
    with Image.open(output) as image:
        assert image.size == (160 * side + 8 * (side + 1), 100 * side + 8 * (side + 1) + 36)
    assert len(timestamps) == side * side
    assert set(tmp_path.iterdir()) == {source, output}


def test_rank_languages_keep_original_and_set_subtitle_default():
    def stream(index, codec_type, language, **disposition):
        return {"index": index, "codec_type": codec_type, "codec_name": "aac",
                "tags": {"language": language}, "disposition": disposition}
    profile = {"streams": [
        stream(0, "video", "und"), stream(1, "audio", "eng", default=1),
        stream(2, "audio", "jpn", original=1), stream(3, "audio", "ara"),
        stream(4, "subtitle", "eng", default=1), stream(5, "subtitle", "ara"), stream(6, "subtitle", "spa"),
    ]}
    settings_values = {
        "preferred_audio_languages": "orig,ar", "preferred_subtitle_languages": "ar",
        "preferred_default_subtitle": True, "preferred_keep_only": True,
    }
    policy = preferred_track_policy(default_track_policy(), settings_values)
    args, _ = build_map_from_track_policy(profile, policy)
    assert args == ["-map", "0:0", "-map", "0:2", "-map", "0:3", "-map", "0:5", "-map", "0:4",
                    "-disposition:s", "-default", "-disposition:s:0", "+default"]
    policy["keep_only_preferred"] = False
    args, _ = build_map_from_track_policy(profile, policy)
    assert all(f"0:{index}" in args for index in range(7))
    assert args.index("0:5") < args.index("0:4")


@pytest.mark.parametrize("policy,action,warning", [
    ("keep_encoded", "off", False), ("warn_only", "warn", True),
    ("prefer_smaller_remux", "prefer_smaller_remux", True),
])
def test_size_guard_threshold(policy, action, warning):
    guard = evaluate_larger_output_policy(1000, 980, policy=policy, min_savings_pct=5)
    assert guard["action"] == action and bool(guard["note"]) == warning
    assert not evaluate_larger_output_policy(1000, 950, policy=policy, min_savings_pct=5)["triggered"]
    assert not evaluate_larger_output_policy(1000, 0, policy=policy, min_savings_pct=5)["triggered"]


@pytest.mark.parametrize("duration,expected", [(12, 10), (9, None)])
async def test_smaller_remux_replaces_only_complete_candidate(tmp_path, monkeypatch, duration, expected):
    source, output = tmp_path / "source.mkv", tmp_path / "output.mkv"
    source.touch()
    output.write_bytes(b"encoded" * 50)

    async def copy(*args, **kwargs):
        assert args[args.index("-c") + 1] == "copy"
        Path(args[-1]).write_bytes(b"remuxed123")

    monkeypatch.setattr("bot.utils.media_sampling.run", copy)
    monkeypatch.setattr("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value={
        "duration": duration, "vcodec": "hevc",
    }))
    original = output.read_bytes()
    assert await try_smaller_remux(source, output, len(original), 12) == expected
    assert output.read_bytes() == (b"remuxed123" if expected else original)
    assert not list(tmp_path.glob(".size-guard-*"))


def test_autorule_presentation_round_trip(tmp_path):
    path = str(tmp_path / "rules.json")
    stored = parse_autorule_spec(
        "* -> video_cover_mode=source has_spoiler=off telegram_caption_above_media=on caption_template=\"{title} [{res}]\""
    )
    assert save_autorules([stored], path=path, mirror=False) is not False
    actions = load_autorules(path)[0]["actions"]
    assert actions == {
        "video_cover_mode": "source", "spoiler": False, "telegram_caption_above_media": True,
        "caption_template": "{title} [{res}]",
    }
    meta = {"video_cover_mode": "custom", "explicit_fields": ["video_cover_mode"]}
    apply_autorule_actions_to_meta(meta, actions, explicit_fields=meta["explicit_fields"])
    assert meta["video_cover_mode"] == "custom" and meta["spoiler"] is False


def test_workflow_bundle_apply_and_preserved_defaults(monkeypatch, tmp_path):
    bundle = validate_library({"subbed": {
        "workflow_preset": "", "workflow_delivery_chat": "-100123",
        "preferred_audio_languages": "orig,ar", "video_cover_grid_layout": "3x3",
        "spoiler_mode": False, "caption_template": "{title}",
    }})
    for key, value in bundle["subbed"].items():
        monkeypatch.setattr(_bot, key, value, raising=False)
    monkeypatch.setattr(_bot, "workflow_profiles", bundle, raising=False)
    monkeypatch.setattr(_bot, "video_cover_grid_layout", "4x4")
    monkeypatch.setattr(settings, "save_settings_store", lambda **_: True)
    settings.apply_profile("subbed", str(tmp_path / "settings.json"))
    assert _bot.video_cover_grid_layout == "3x3"
    assert {"hd_video_cover", "hd_photo_mode"} <= set(intel_settings.PROFILE_PRESERVED)
    with pytest.raises(ValueError):
        validate_library({"unsafe": {"unknown": "x"}})


async def test_queue_editor_permissions_persistence_and_stale_revision(monkeypatch):
    first, key, last = (123, 1), (123, 2), (123, 3)
    queue = {qid: [f"clip{i}.mkv", None, ("", "", ("tg",), "", None)] for i, qid in enumerate((first, key, last))}
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "queue_version", 20)
    monkeypatch.setattr(api, "get_protected_qids", lambda *a, **k: {first})
    monkeypatch.setattr(api, "load_presets", lambda: {"fast": {}})
    monkeypatch.setattr(api, "save2db", persist := AsyncMock(return_value=True))
    monkeypatch.setattr(rbac, "is_enabled", lambda: True)
    monkeypatch.setattr(rbac, "verify_key", lambda token: {"id": token, "role": token})
    async with TestClient(TestServer(create_app("test-owner-secret"))) as client:
        path = "/api/queue/configure"
        body = {"id": api.identity(key), "revision": 20, "priority": 0, "preset": "fast",
                "rename": "Show", "video_cover_mode": "source", "has_spoiler": False,
                "delivery_chat_id": "-10012345", "telegram_caption_above_media": False,
                "caption_template": "{title} [{res}]"}
        csrf = {"Origin": str(client.make_url("/").origin()), "X-Enc-Dashboard": "1"}
        for role in ("viewer", "operator"):
            assert (await client.post(path, json=body, headers={**csrf, "Authorization": f"Bearer {role}"})).status == 403
        owner = {**csrf, "Authorization": "Bearer test-owner-secret"}
        response = await client.post(path, json=body, headers=owner)
        assert response.status == 200, await response.text()
        assert list(queue) == [first, last, key]
        assert queue[key][2][3] == "Show"
        assert _bot.queue_meta[key]["spoiler"] is False
        assert _bot.queue_meta[key]["delivery_chat_id"] == "-10012345"
        assert (await client.post(path, json=body, headers=owner)).status == 409
        body.update(id=api.identity(first), revision=(await response.json())["revision"])
        assert (await client.post(path, json=body, headers=owner)).status == 409
    persist.assert_awaited_once()


def test_saved_filter_matches_known_hdr_and_large_files():
    assert QueueFilter({"status": "hdr"}).matches(["movie HDR10.mkv"], {}, "queued")
    assert not QueueFilter({"status": "hdr"}).matches(["movie HDR10.mkv"], {"is_hdr": False}, "queued")
    assert QueueFilter({"status": "large"}).matches(["movie.mkv"], {"size_bytes": 1024**3}, "queued")


async def test_batch_summary_scopes_metrics_and_retry_to_one_chat(monkeypatch):
    monkeypatch.setattr(_bot, "batch_completion_digest", True, raising=False)
    monkeypatch.setattr(batch_digest, "_RUNS", OrderedDict())
    monkeypatch.setattr(batch_digest, "_RETRIES", OrderedDict())
    send = AsyncMock(return_value=True)
    monkeypatch.setattr("bot.workers.auto.transcode_delivery._send_final_recap", send)
    batch_digest.record((1, 21), batch=False, ok=True, name="<clip>", input_bytes=2 * 1024**3, output_bytes=1024**3)
    batch_digest.record((1, 22), batch=False, ok=False, name="bad", input_bytes=0, output_bytes=0)
    batch_digest.record((2, 23), batch=False, ok=False, name="elsewhere", input_bytes=0, output_bytes=0)
    assert await batch_digest.send(1)
    assert not await batch_digest.send(1)
    chat, text, buttons, _ = send.await_args.args
    assert chat == 1 and "1.00 GiB" in text and "50.0%" in text
    assert "<blockquote expandable>" in text and "&lt;clip&gt;" in text and "elsewhere" not in text
    token = get_button_data_str(buttons[0][0]).removeprefix("fail_batch_")
    assert batch_digest.retry_payload(token) == ({(1, 22)}, None)


async def test_batch_retry_restores_only_failed_torrent_selections(monkeypatch):
    from bot.utils.bot_utils import encode_info
    from bot.workers.handlers.media_tools import _requeue_failed_jobs

    qid = (1, 31)
    torrent = SimpleNamespace(file_list=["ok.mkv", "failed.mkv", "unselected.mkv"])
    monkeypatch.setattr(_bot, "batch_completion_digest", True, raising=False)
    monkeypatch.setattr(batch_digest, "_RUNS", OrderedDict())
    monkeypatch.setattr(batch_digest, "_RETRIES", OrderedDict())
    monkeypatch.setattr(encode_info, "select", 1)
    _bot.batch_queue[qid] = [torrent, {0: 2, 1: 1, 2: 0}]
    send = AsyncMock(return_value=True)
    monkeypatch.setattr("bot.workers.auto.transcode_delivery._send_final_recap", send)
    batch_digest.record(qid, batch=True, ok=False, name="failed.mkv", input_bytes=0, output_bytes=0)
    _bot.batch_queue.clear()
    entry = ["batch", (123, None), ("", "", ("qbit", "batch."), "", ("", "magnet:test"))]
    _bot.failed_jobs.append({"queue_id": qid, "job_entry": entry})
    monkeypatch.setattr("bot.utils.db_utils.save2db_queue_and_batches", save := AsyncMock(return_value=True))
    monkeypatch.setattr("bot.workers.auto.transcode.persist_failed_jobs", lambda: True)
    assert await batch_digest.send(1, batch_id=qid)
    buttons = send.await_args.args[2]
    ids, plan = batch_digest.retry_payload(get_button_data_str(buttons[0][0]).removeprefix("fail_batch_"))
    assert await _requeue_failed_jobs(batch_ids=ids, batch_plan=plan) == (1, 0, 0)
    assert _bot.batch_queue[qid][1] == {1: 1}
    assert _bot.queue[qid] == entry and not _bot.failed_jobs
    save.assert_awaited_once()
