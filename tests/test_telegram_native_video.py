import asyncio
from contextlib import asynccontextmanager
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image
from pyrogram import enums, raw
from pyrogram.parser.parser import Parser
import pytest

from bot.config import _bot
from bot.utils import intel_settings, video_covers
from bot.utils.os_utils import enshell
from bot.utils.telegram_video import build_video_presentation
from bot.utils.ui_utils import get_button_data_str, utf16_len
from bot.utils.ytdlp_worker import _source_cover_urls
from bot.web import api
from bot.workers.handlers import settings
from bot.workers.uploaders import upload


@pytest.fixture
def ffmpeg():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required")


async def _ffmpeg(*args):
    process, _, stderr = await enshell(["ffmpeg", "-v", "error", *map(str, args)])
    assert process.returncode == 0, stderr


@pytest.mark.parametrize("extension", ["jpg", "png"])
async def test_original_container_cover_uses_largest_attached_picture(tmp_path, ffmpeg, extension):
    source = tmp_path / "source.mp4"
    small, large = tmp_path / "small.jpg", tmp_path / f"large.{extension}"
    with Image.new("RGB", (400, 220), "green") as image:
        image.save(small)
    with Image.new("RGB", (1200, 680), "purple") as image:
        image.save(large)
    await _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=320x180:duration=2", "-i", small, "-i", large,
        "-map", "0:v", "-map", "1:v", "-map", "2:v",
        "-c:v:0", "libx264", "-threads:v:0", 1, "-c:v:1", "copy", "-c:v:2", "copy",
        "-disposition:v:1", "attached_pic", "-disposition:v:2", "attached_pic", source,
    )
    cover = str(tmp_path / "cover.jpg")
    assert await video_covers.prepare_original_video_cover("source", source, cover) == cover
    with Image.open(cover) as image:
        assert image.size == (1200, 680)
        r, g, b = image.getpixel((40, 40))
        assert min(r, b) > g + 100
    assert not list(tmp_path.glob(".cover-*"))


async def test_telegram_source_cover_prefers_original_photo_and_falls_back_to_largest_thumb(tmp_path):
    source = tmp_path / "source.mp4"
    source.touch()
    hi = SimpleNamespace(file_id="hi", width=1440, height=900, file_size=1500)
    med = SimpleNamespace(file_id="med", width=640, height=360, file_size=1000)
    sm = SimpleNamespace(file_id="sm", width=160, height=90, file_size=500)
    client = SimpleNamespace()

    async def download(file_id, file_name):
        if file_id == "hi":
            raise RuntimeError("file reference expired")
        with Image.new("RGB", (med.width, med.height), "orange") as image:
            image.save(file_name)
        return file_name

    client.download_media = AsyncMock(side_effect=download)
    message = SimpleNamespace(video=SimpleNamespace(video_cover=hi, thumbs=[sm, med]))
    cover = str(tmp_path / "cover.jpg")
    result = await video_covers.prepare_original_video_cover(
        "source", source, cover, message=message, client=client,
    )
    assert result == cover
    assert [call.args[0] for call in client.download_media.await_args_list] == ["hi", "med"]
    with Image.open(cover) as image:
        assert image.size == (640, 360)
    assert not list(tmp_path.glob(".cover-*"))


async def test_extractor_candidates_rank_dimensions_and_use_public_fetch(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.touch()
    high = "https://example.com/high"
    low = "https://example.com/low"
    urls = _source_cover_urls({"thumbnail": low, "thumbnails": [
        {"url": low, "width": 320, "height": 180},
        {"url": high, "width": 1280, "height": 720},
        {"url": "file:///private", "width": 6000, "height": 4000},
    ]})
    assert urls == [high, low]
    fetched = []

    @asynccontextmanager
    async def public_request(method, url, **kwargs):
        fetched.append((method, url))
        if url == high:
            raise OSError("blocked by the public address resolver")
        from io import BytesIO

        with BytesIO() as data, Image.new("RGB", (320, 180), "red") as image:
            image.save(data, "PNG")

            async def chunks(_):
                yield data.getvalue()

            yield SimpleNamespace(status=200, content_length=data.tell(),
                                  content=SimpleNamespace(iter_chunked=chunks))

    monkeypatch.setattr("bot.utils.public_http.request", public_request)
    cover = str(tmp_path / "cover.jpg")
    assert await video_covers.prepare_original_video_cover("source", source, cover, urls=urls) == cover
    assert fetched == [("GET", high), ("GET", low)]
    with Image.open(cover) as image:
        assert image.size == (320, 180)
    assert not list(tmp_path.glob(".cover-*"))


async def test_grid_4x4_skips_black_edges_and_uses_display_aspect(tmp_path, ffmpeg):
    source = tmp_path / "source.mkv"
    await _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=480x360:rate=8:duration=12",
        "-vf", "drawbox=c=black:t=fill:enable='lt(t,1.5)+gte(t,10.5)',setsar=4/3",
        "-c:v", "libx264", "-threads", 1, source,
    )
    cover = str(tmp_path / "grid.jpg")
    assert await video_covers.prepare_original_video_cover("grid_4x4", source, cover) == cover
    with Image.open(cover) as image:
        assert image.width == 4 * 624 + 5 * 8
        assert image.height == 4 * 352 + 5 * 8
        for row in range(4):
            for col in range(4):
                x, y = 8 + col * 632, 8 + row * 360
                assert max(image.getpixel((x + 120, y + 80))) > 60
        assert max(image.getpixel((636, 12))) < 45
    assert not list(tmp_path.glob(".cover-*"))


def test_grid_timestamp_labels_work_with_pillow_fixed_size_font(tmp_path, monkeypatch):
    from PIL import ImageFont

    load_default = ImageFont.load_default

    def fixed_size_font():
        return load_default()

    monkeypatch.setattr(ImageFont, "load_default", fixed_size_font)
    frame = tmp_path / "frame.jpg"
    cover = str(tmp_path / "grid.jpg")
    with Image.new("RGB", (150, 100), "red") as image:
        image.save(frame)
    assert video_covers._compose_grid([(frame, 60 + i) for i in range(16)], cover) == cover
    with Image.open(cover) as image:
        assert image.size == (640, 440)


async def test_grid_cleans_scratch_on_cancellation(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.touch()
    entered = asyncio.Event()

    async def extract(_, path, **kwargs):
        path.write_bytes(b"partial")
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(video_covers, "probe_media_profile", AsyncMock(return_value={"duration": 60}))
    monkeypatch.setattr(video_covers, "_extract_still", extract)
    task = asyncio.create_task(video_covers.prepare_original_video_cover("grid_4x4", source, str(tmp_path / "grid.jpg")))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("mode", ["source", "grid_4x4"])
async def test_original_cover_unavailable_returns_none_and_removes_scratch(tmp_path, monkeypatch, mode):
    source = tmp_path / "source.mp4"
    source.touch()
    monkeypatch.setattr(video_covers, "probe_media_profile", AsyncMock(return_value={"duration": 60}))
    monkeypatch.setattr(video_covers, "_extract_still", AsyncMock(return_value=False))
    assert await video_covers.prepare_original_video_cover(mode, source, str(tmp_path / "cover.jpg")) is None
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("mode", [None, "markdown", "html", "disabled"])
async def test_chapters_details_and_start_timestamp_use_installed_parser(mode):
    caption = "<b>🎥 Movie</b>" if mode == "html" else "🎥 <Movie>" if mode == "disabled" else "**🎥 Movie**"
    profile = {
        "chapters": [
            {"start": 0, "end": 42, "title": "Intro"},
            {"start": 42, "end": 3605, "title": "<i>Arrival</i> [test]"},
            {"start": 3605, "end": 3700, "title": "Return"},
            {"start": 3720, "end": 3900, "title": "Outside delivery"},
        ],
        "width": 1920, "height": 1080, "vcodec": "hevc", "fps": 24, "bit_depth": 10,
        "audio_tracks": [{"codec": "opus"}], "subtitle_tracks": [],
    }
    formatted, player = build_video_presentation(
        caption, mode, profile, 3700, chapters=True, details=True, start_at_chapter=True,
    )
    parsed = await Parser(None).parse(formatted["caption"], formatted.get("parse_mode", getattr(enums.ParseMode, (mode or "default").upper())))
    assert parsed["message"].startswith("🎥 <Movie>" if mode == "disabled" else "🎥 Movie")
    assert "00:42 <i>Arrival</i>" in parsed["message"]
    assert "01:00:05 Return" in parsed["message"]
    assert "Outside delivery" not in parsed["message"]
    assert "HEVC · 1920×1080 · 24 fps · 10-bit" in parsed["message"]
    assert any(isinstance(entity, raw.types.MessageEntityBlockquote) and entity.collapsed for entity in parsed["entities"])
    assert player == {"video_start_timestamp": 42}


def test_start_timestamp_keeps_the_beginning_when_content_starts_at_zero():
    profile = {"chapters": [
        {"start": 0, "end": 30, "title": "Main feature"},
        {"start": 30, "end": 60, "title": "Second part"},
    ]}
    assert build_video_presentation("", None, profile, 60, start_at_chapter=True) == ({}, {})


def test_intervals_and_utf16_budget_keep_long_caption():
    opt = dict(chapters=True, details=True, start_at_chapter=True)
    profile = {"width": 320, "height": 180}
    presentation, player = build_video_presentation("base", None, profile, 240, **opt)
    assert "01:00 25%" in presentation["caption"] and "03:00 75%" in presentation["caption"]
    assert not player
    original = "🎬" * 510
    assert utf16_len(original) == 1020
    assert build_video_presentation(original, None, profile, 240, **opt) == ({}, {})


@pytest.mark.parametrize("error, removed", [
    (TypeError("unexpected keyword argument 'show_caption_above_media'"), "show_caption_above_media"),
    (TypeError("unexpected keyword argument 'video_start_timestamp'"), "video_start_timestamp"),
    (upload.pyro_errors.BadRequest("VIDEO_TIMESTAMP_INVALID"), "video_start_timestamp"),
    (upload.pyro_errors.BadRequest("INVERT_MEDIA_INVALID"), "show_caption_above_media"),
    (upload.pyro_errors.BadRequest("VIDEO_COVER_INVALID"), "video_cover"),
    (upload.pyro_errors.BadRequest("ENTITY_BOUNDS_INVALID"), "caption"),
    (upload.pyro_errors.BadRequest("MEDIA_INVALID"), "all"),
])
async def test_optional_send_fallback_retries_only_the_rejected_presentation(error, removed):
    send = AsyncMock(side_effect=[error, "sent"])
    player = {"video_start_timestamp": 42, "show_caption_above_media": True}
    assert await upload._call_send_video(
        send, video="file.mp4", caption="base", presentation={"caption": "rich", "parse_mode": "HTML"},
        player=player, video_cover_path="cover.jpg",
    ) == "sent"
    first, second = [call.kwargs for call in send.await_args_list]
    assert first == {"video": "file.mp4", "caption": "rich", "parse_mode": "HTML", "video_cover": "cover.jpg", **player}
    if removed in {"all", "caption"}:
        assert second["caption"] == "base" and "parse_mode" not in second
    if removed == "all":
        assert second == {"video": "file.mp4", "caption": "base"}
    elif removed != "caption":
        assert second == {key: value for key, value in first.items() if key != removed}


@pytest.mark.parametrize("mode, override", [
    ("smart_frame", False), ("source", False), ("grid_4x4", False),
    ("source", True), ("grid_4x4", True), ("custom", False),
])
async def test_upload_modes_and_telegram_presentation(tmp_path, monkeypatch, mode, override):
    monkeypatch.chdir(tmp_path)
    video = tmp_path / "encoded.mp4"
    video.touch()
    original_cover = tmp_path / "original.jpg"
    if override:
        original_cover.touch()
    if mode == "custom":
        with Image.new("RGB", (450, 330), "orange") as image:
            image.save("thumb.jpg")
    monkeypatch.setattr(_bot, "hd_video_cover", True)
    monkeypatch.setattr(_bot, "video_cover_mode", mode)
    for feature in ("video_chapters", "expandable_details", "caption_above_media", "start_at_chapter"):
        monkeypatch.setattr(_bot, f"telegram_{feature}", True)
    monkeypatch.setattr("bot.utils.local_db_utils.is_local_thumb_deleted", lambda: False)
    monkeypatch.setattr(upload, "get_video_metadata", AsyncMock(return_value=(120, 450, 330)))
    monkeypatch.setattr(upload, "_resolve_upload_thumb", AsyncMock(return_value=None))
    monkeypatch.setattr("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value={
        "width": 450, "height": 330, "chapters": [{"start": 5, "title": "Part One"}],
    }))

    async def smart(_, *, output, **kwargs):
        with Image.new("RGB", (640, 360), "blue") as image:
            image.save(output)
        return output

    smart_cover = AsyncMock(side_effect=smart)
    monkeypatch.setattr(upload, "prepare_hd_video_cover", smart_cover)

    async def send(**kwargs):
        with Image.open(kwargs["video_cover"]) as image:
            assert image.size == ((450, 330) if mode == "custom" else (640, 360))
        assert kwargs["show_caption_above_media"] is True
        assert kwargs["video_start_timestamp"] == 5
        assert "00:05 Part One" in kwargs["caption"]
        assert "<blockquote expandable>" in kwargs["caption"]
        return "sent"

    if override:
        with Image.new("RGB", (640, 360), "red") as image:
            image.save(original_cover)
    reply = SimpleNamespace(reply_video=AsyncMock(side_effect=send))
    result = await upload.Uploader(sender=1).upload_video(
        "🎬 Movie", str(video), [], 1, reply, None, None,
        video_cover_override=str(original_cover) if override else None,
    )
    assert result == "sent"
    assert smart_cover.await_count == (0 if override or mode == "custom" else 1)
    assert original_cover.exists() is override
    assert not list(tmp_path.glob("cover_*.jpg"))
    assert (tmp_path / "thumb.jpg").exists() is (mode == "custom")


async def test_settings_controls_are_persisted_and_profile_preserved(tmp_path, monkeypatch):
    store = str(tmp_path / "settings.json")
    monkeypatch.setattr(settings, "SETTINGS_FILE", store)
    mongo = Mock()
    monkeypatch.setattr("bot.utils.db_utils.schedule_mongo_mirror", mongo)
    assert intel_settings.DEFAULTS["hd_video_cover"] is True
    assert intel_settings.DEFAULTS["hd_photo_mode"] == "hd"
    assert intel_settings.DEFAULTS["video_cover_mode"] == "smart_frame"
    html, buttons = settings.render_settings_panel("telegram")
    assert "Grid 4x4" in html
    assert "cfg_cycle_0_video_cover_mode" in {get_button_data_str(b) for row in buttons for b in row}
    settings.handle_settings_callback_action("cfg_cycle_0_video_cover_mode", settings_path=store)
    assert _bot.video_cover_mode == "source"
    data = await api.snapshot("/api/settings", {})
    assert data["choices"]["video_cover_mode"] == ("smart_frame", "source", "grid_4x4", "custom")
    api.apply_changes({"video_cover_mode": "grid_4x4", "telegram_caption_above_media": True})
    assert mongo.call_args.args[1] == "settings"
    assert '"video_cover_mode": "grid_4x4"' in mongo.call_args.args[0]
    _bot.video_cover_mode = "smart_frame"
    settings.init_settings_on_startup(store)
    settings.apply_profile("safe_default", store)
    assert _bot.video_cover_mode == "grid_4x4"
    assert _bot.telegram_caption_above_media is True
