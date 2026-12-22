"""Independent preview sources survive settings changes and only share matching frames."""

from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.utils.preview_sources import resolve_preview_sources
from bot.utils.ui_utils import get_button_data_str
from bot.web import api
from bot.workers.handlers import settings


@pytest.mark.parametrize("screens,sheet", [
    ("original", "original"), ("encoded", "encoded"),
    ("original", "encoded"), ("encoded", "original"),
])
async def test_preview_paths_and_metadata_match(tmp_path, screens, sheet):
    original, encoded = tmp_path / "original.mkv", tmp_path / "encoded.mkv"
    original.touch()
    encoded.touch()
    state = SimpleNamespace(screenshot_source=screens, contact_sheet_source=sheet)
    result = await resolve_preview_sources(state, str(original), str(encoded), want_sheet=True)
    out_profile = {"duration": 25, "width": 640}
    assert result.screenshot_path == str(original if screens == "original" else encoded)
    assert result.sheet_path == str(original if sheet == "original" else encoded)
    assert result.can_share_frames is (screens == sheet)
    assert result.sheet_metadata(out_profile) is (out_profile if sheet == "encoded" else None)
    assert result.screenshot_duration(out_profile, 60) == (60 if screens == "original" else 25)


async def test_default_original_and_missing_original_fallback(tmp_path):
    source = tmp_path / "source.mkv"
    output = tmp_path / "encoded.mkv"
    output.touch()
    result = await resolve_preview_sources(SimpleNamespace(), str(source), str(output), want_sheet=True)
    assert result.screenshot_path == result.sheet_path == str(output)
    assert result.can_share_frames
    source.touch()
    result = await resolve_preview_sources(SimpleNamespace(), str(source), str(output), want_sheet=True)
    assert result.screenshot_path == result.sheet_path == str(source)
    assert result.can_share_frames


def test_web_source_settings_persist_and_are_independent(tmp_path, monkeypatch):
    store = str(tmp_path / "settings.json")
    monkeypatch.setattr(settings, "SETTINGS_FILE", store)
    monkeypatch.setattr(_bot, "screenshot_source", "original")
    monkeypatch.setattr(_bot, "contact_sheet_source", "original")
    assert api.current_settings()["screenshot_source"] == "original"
    assert api.current_settings()["contact_sheet_source"] == "original"
    api.apply_changes({"screenshot_source": "encoded"})
    assert api.current_settings()["contact_sheet_source"] == "original"
    with pytest.raises(ValueError):
        api.apply_changes({"screenshot_source": "original", "contact_sheet_source": "random"})
    assert api.current_settings()["screenshot_source"] == "encoded"
    _bot.screenshot_source = "original"
    settings.init_settings_on_startup(store)
    assert api.current_settings()["screenshot_source"] == "encoded"
    settings.apply_profile("safe_default", store)
    assert api.current_settings()["screenshot_source"] == "encoded"


def test_telegram_media_settings_can_change_each_source(tmp_path, monkeypatch):
    monkeypatch.setattr(_bot, "screenshot_source", "original")
    monkeypatch.setattr(_bot, "contact_sheet_source", "original")
    html, buttons = settings.render_settings_panel("media")
    assert "Screenshots Source" in html and "Contact Sheet Source" in html
    assert "cfg_stp_screensrc_media" in {get_button_data_str(b) for row in buttons for b in row}
    settings.handle_settings_callback_action("cfg_stp_sheetsrc_media", settings_path=str(tmp_path / "settings.json"))
    assert _bot.contact_sheet_source == "encoded"
    assert _bot.screenshot_source == "original"


async def test_original_contact_sheet_and_encoded_screenshots_use_different_pixels(tmp_path, monkeypatch):
    import shutil

    from PIL import Image

    from bot.utils.sample_utils import run_subprocess_exec
    from bot.utils.screenshot_utils import generate_screenshots
    from bot.utils.sheet_utils import SheetOptions, generate_contact_sheet

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools required")
    monkeypatch.chdir(tmp_path)
    original, encoded = tmp_path / "original.mkv", tmp_path / "encoded.mkv"
    for path, color, size in ((original, "red", "144x96"), (encoded, "blue", "96x64")):
        rc, _, error = await run_subprocess_exec([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s={size}:d=4:r=12",
            "-c:v", "libx264", "-threads", "1", str(path),
        ])
        assert rc == 0, error
    state = SimpleNamespace(screenshot_source="encoded", contact_sheet_source="original")
    selection = await resolve_preview_sources(state, str(original), str(encoded), want_sheet=True)
    screenshots = await generate_screenshots(
        selection.screenshot_path, count=1, work_dir=str(tmp_path / "screens"), overlay_timestamps=False,
    )
    assert len(screenshots) == 1
    with Image.open(screenshots[0][1]) as img:
        r, _, b = img.convert("RGB").getpixel((img.width // 2, img.height // 2))
        assert b > r + 100
    sheet_path, metadata = await generate_contact_sheet(
        selection.sheet_path, str(tmp_path / "sheet"),
        SheetOptions(rows=2, cols=2),
        prefetched_meta=selection.sheet_metadata({"duration": 4, "width": 96}),
    )
    assert metadata["width"] == 144
    with Image.open(sheet_path) as img:
        thumb = img.convert("RGB").resize((64, 64))
        rgb = (thumb.getpixel((x, y)) for x in range(64) for y in range(64))
        assert sum(r > b + 100 for r, _, b in rgb) > 512
