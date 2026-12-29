"""Named AV1 sample previews never change the active encoding recipe."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import preset_utils, sample_utils
from bot.workers.handlers import media_tools, media_trim


@pytest.mark.parametrize("flag", ["-profile", "--profile"])
def test_profile_option_leaves_other_crf_and_positional_options_intact(flag):
    name, rest = sample_utils.parse_crftest_profile_args(
        f'{flag} av1_railway720_fast 38,40 -n 2 "neutral clip.mkv"'
    )
    assert name == "av1_railway720_fast"
    assert sample_utils.parse_crftest_args(rest, base_template=preset_utils.BUILTIN_PRESETS[name]["command"]) == (
        [38, 40], 2, 5.0, None, ["neutral clip.mkv"],
    )


@pytest.mark.parametrize("args", [
    "-profile", "-profile -n 2",
    "-profile av1_railway720 -profile av1_railway720_fast",
    "-profile arbitrary",
])
def test_invalid_preview_profile_rejected(args):
    with pytest.raises(ValueError):
        sample_utils.parse_crftest_profile_args(args)


def test_no_preview_option_retains_legacy_arguments():
    args = '24,27,30 "neutral clip.mkv"'
    assert sample_utils.parse_crftest_profile_args(args) == (None, args)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "defaults"), [
    ("av1_railway720", [38, 40, 42]),
    ("av1_railway720_hq", [36, 38, 40]),
    ("av1_railway720_fast", [36, 38, 40]),
    ("av1_railway720_uhd8", [36, 38, 40]),
    ("av1_railway720_hq_lowmem", [36, 38, 40]),
])
async def test_named_preview_uses_exact_stock_profile_without_apply(monkeypatch, name, defaults):
    active = Mock(side_effect=AssertionError("preview must not read or change active recipe"))
    monkeypatch.setattr(media_tools, "_get_active_ffmpeg_template", active)
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=SimpleNamespace(id=2)))
    monkeypatch.setattr(media_tools, "_acquire_media_source",
                        AsyncMock(return_value=("neutral-source", "neutral", None, None)))
    command = preset_utils.BUILTIN_PRESETS[name]["command"]
    monkeypatch.setattr(preset_utils, "get_preset", lambda key: {"command": command, "custom": False} if key == name else None)
    run = AsyncMock(return_value={"vcodec": "libsvtav1", "results": [{"crf": q} for q in defaults]})
    monkeypatch.setattr(media_tools, "run_crftest", run)
    monkeypatch.setattr(media_tools, "format_crftest_report", lambda *_: "report")
    edit = AsyncMock()
    monkeypatch.setattr(media_tools, "edit_message", edit)
    monkeypatch.setattr(media_tools, "async_rmtree", AsyncMock())
    monkeypatch.setattr(media_tools, "ui_button", lambda label, data, style: data)
    persist = AsyncMock(side_effect=AssertionError("preview must be read-only"))
    monkeypatch.setattr(media_trim, "persist_override", persist)

    await media_trim.crftest_cmd(SimpleNamespace(id=1), f"-profile {name}", None)
    assert run.await_args.args[2:4] == (defaults, command)
    assert edit.await_args.kwargs["buttons"] == [["crfd"]]
    assert name in edit.await_args.args[1] and "unchanged" in edit.await_args.args[1]
    active.assert_not_called()
    persist.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [None, {"custom": True, "command": "ffmpeg altered"},
                                   {"custom": False, "command": "ffmpeg altered"}])
async def test_unavailable_or_modified_profile_rejected_before_acquire(monkeypatch, entry):
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(preset_utils, "get_preset", lambda _: entry)
    acquire = AsyncMock()
    reply = AsyncMock()
    monkeypatch.setattr(media_tools, "_acquire_media_source", acquire)
    monkeypatch.setattr(media_tools, "reply_message", reply)
    await media_trim.crftest_cmd(SimpleNamespace(id=1), "-profile av1_railway720_fast", None)
    acquire.assert_not_awaited()
    assert "Invalid argument" in reply.await_args.args[1]



def test_catalog_lookup_is_read_only_for_unchanged_builtins(monkeypatch, tmp_path):
    catalog = tmp_path / "presets.json"
    monkeypatch.setattr(preset_utils, "PRESETS_FILE", str(catalog))
    for name in ("av1_railway720", "av1_railway720_hq", "av1_railway720_fast", "av1_railway720_uhd8", "av1_railway720_hq_lowmem"):
        assert sample_utils.crftest_profile_template(name) == preset_utils.BUILTIN_PRESETS[name]["command"]
    assert not catalog.exists()


def test_hq_lowmem_preview_preserves_measured_encoder_options():
    template = sample_utils.crftest_profile_template("av1_railway720_hq_lowmem")
    settings = sample_utils.extract_base_encoder_settings(template)
    assert "lp=2:lookahead=10:hierarchical-levels=4" in settings["extra_v_args"]
    assert settings["thread_caps"] == {
        "decoder_threads": 2, "filter_threads": 2, "encoder_threads": 2,
    }
