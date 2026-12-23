"""History media fallbacks with fake Telegram objects and real small images."""

import asyncio
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from bot.config import _bot
from bot.web import media, server


def image_bytes(fmt="JPEG"):
    output = BytesIO()
    Image.new("RGB", (16, 24), "red").save(output, format=fmt)
    return output.getvalue()


@pytest.fixture
async def history_client(monkeypatch):
    row = {"output_chat": -100, "output_msg": 81, "name": "clip.mkv"}
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})
    # Cache operations need ordered-dict methods.
    from collections import OrderedDict
    monkeypatch.setattr(media, "thumbs", OrderedDict())
    monkeypatch.setattr(media, "slots", asyncio.BoundedSemaphore(2))
    async with TestClient(TestServer(server.create_app("test-only")),
                          headers={"Authorization": "Bearer test-only"}) as client:
        yield client, media.history_id(row)


@pytest.mark.parametrize("primary", ["oversize", "corrupt", "failure", "absent"])
async def test_thumbnail_uses_real_cover_when_primary_unusable(history_client, monkeypatch, primary):
    client, key = history_client
    good = image_bytes("PNG")
    cover = NS(file_id="cover", file_size=len(good), width=16, height=24, thumbs=[])
    first = NS(file_id="thumb", file_size=700_000 if primary == "oversize" else 50,
               width=320, height=180)
    item = NS(file_size=None if primary == "absent" else 1000,
              thumbs=[] if primary == "absent" else [first], video_cover=cover)
    monkeypatch.setattr(media.tg_gate, "execute", AsyncMock(return_value=NS(video=item)))
    attempts = []

    async def stream(candidate, **kwargs):
        attempts.append(candidate.file_id)
        if candidate is first:
            if primary == "failure":
                raise OSError("expired thumbnail")
            yield b"invalid"
        else:
            yield good
    monkeypatch.setattr(media.pyro, "stream_media", stream)
    for _ in range(2):
        response = await client.get("/api/media/thumb/" + key)
        assert response.status == 200
        assert response.content_type == "image/png"
        assert await response.read() == good
    assert attempts == (["cover"] if primary in ("oversize", "absent") else ["thumb", "cover"])


async def test_compatible_watch_uses_alternate_but_download_stays_original(history_client, monkeypatch):
    client, key = history_client
    original_data, alternate_data = b"0123456789", b"ABCDEFG"
    alt = NS(file_id="avc", file_size=len(alternate_data), width=640, height=360,
             mime_type="video/mp4", file_name="alternate.mp4", codec="avc1.640028")
    unsupported = NS(file_id="hevc-alt", file_size=50, width=1920, height=1080,
                     mime_type="video/mp4", codec="h265", file_name="alternate.mp4")
    wrong_container = NS(file_id="avc-mkv", file_size=60, width=1920, height=1080,
                         mime_type="video/x-matroska", codec="avc1", file_name="alternate.mp4")
    original = NS(file_id="original", file_size=len(original_data), mime_type="video/x-matroska",
                  file_name="clip.mkv", codec="h265", alternative_videos=[unsupported, wrong_container, alt])
    msg = NS(video=original)
    monkeypatch.setattr(media.tg_gate, "execute", AsyncMock(return_value=msg))
    monkeypatch.setattr(media, "CHUNK", 4)

    async def stream(item, offset=0, limit=1):
        data = alternate_data if item is alt else original_data
        for i in range(offset, offset + limit):
            yield data[4*i:4*i+4]
    monkeypatch.setattr(media.pyro, "stream_media", stream)
    url = "/api/media/stream/" + key
    response = await client.get(url + "?compatible=1", headers={"Range": "bytes=2-5"})
    assert response.status == 206 and response.content_type == "video/mp4"
    assert response.headers["Content-Range"] == "bytes 2-5/7"
    assert await response.read() == b"CDEF"
    response = await client.get(url + "?compatible=1&download=1")
    assert response.content_type == "video/x-matroska"
    assert await response.read() == original_data
    response = await client.head(url + "?compatible=1")
    assert response.content_length == len(alternate_data)


async def test_no_compatible_variant_is_explicitly_not_available(history_client, monkeypatch):
    client, key = history_client
    item = NS(file_size=10, mime_type="video/x-matroska", alternative_videos=[])
    monkeypatch.setattr(media.tg_gate, "execute", AsyncMock(return_value=NS(video=item)))
    response = await client.head("/api/media/stream/" + key + "?compatible=1")
    assert response.status == 404


def test_history_watch_and_thumbnail_controls():
    if not shutil.which("node"):
        pytest.skip("Node.js required for dashboard renderer")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(["node", str(root / "tests/history_playback_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=15)

def test_thumbnail_cache_fits_full_page_without_growing_memory(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(media, "thumbs", OrderedDict())
    for i in range(50):
        media._cache_thumbnail(str(i), b"small", "image/jpeg")
    assert len(media.thumbs) == 50
    monkeypatch.setattr(media, "THUMB_CACHE_MAX_BYTES", 6)
    media._cache_thumbnail("latest", b"last", "image/png")
    assert list(media.thumbs) == ["latest"]
    assert media.thumbs["latest"][2] == "image/png"


async def test_legacy_numeric_history_ids_and_no_reply_fetch(history_client, monkeypatch):
    client, _ = history_client
    row = {"output_chat": "-100123", "output_msg": "81", "name": "clip.mp4"}
    _bot.encode_history["records"] = [row]
    lookup = AsyncMock(return_value=NS(video=NS(file_size=10, mime_type="video/mp4")))
    monkeypatch.setattr(media.tg_gate, "execute", lookup)
    response = await client.head("/api/media/stream/" + media.history_id(row))
    assert response.status == 200
    lookup.assert_awaited_once_with(media.pyro.get_messages, -100123, 81,
                                    replies=0, max_retries=0)


@pytest.mark.parametrize("bad", [True, "81a", -1, "0", ["81"], None])
def test_unusable_legacy_message_has_no_watch_link(bad):
    assert media.history_id({"output_chat": -100, "output_msg": bad}) is None

async def test_recent_history_lookup_scans_newest_first(history_client, monkeypatch):
    client, _ = history_client
    records = [{"output_chat": -100, "output_msg": idx + 1, "timestamp": idx}
               for idx in range(2000)]
    _bot.encode_history["records"] = records
    key = media.history_id(records[-1])
    original = media.history_id
    seen = []
    def counted(row):
        seen.append(row)
        return original(row)
    monkeypatch.setattr(media, "history_id", counted)
    monkeypatch.setattr(media.tg_gate, "execute",
                        AsyncMock(return_value=NS(video=NS(file_size=10, mime_type="video/mp4"))))
    assert (await client.head("/api/media/stream/" + key)).status == 200
    assert seen == [records[-1]]


def test_history_thumbnail_does_not_crop_tall_images():
    css = (Path(__file__).resolve().parents[1] / "bot/web/app.css").read_text()
    tile_rule = css.split(".history-thumb-button{", 1)[1].split("}", 1)[0]
    image_rule = css.split(".history-thumb{", 1)[1].split("}", 1)[0]
    # The image must not define the intrinsic grid track size inside a fixed
    # thumbnail button. Keep the fallback text centered as before.
    assert "position:relative" in tile_rule
    assert "position:absolute" in image_rule
    assert "inset:0" in image_rule
    assert "object-fit:contain" in image_rule


def test_history_thumbnail_queue_prioritizes_playback():
    if not shutil.which("node"):
        pytest.skip("Node.js required for dashboard renderer")
    root = Path(__file__).resolve().parents[1]
    subprocess.run([shutil.which("node"), str(root / "tests/history_thumb_queue_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=15)
