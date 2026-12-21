from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.workers.uploaders import gallery


@pytest.mark.asyncio
@pytest.mark.parametrize("photo_mode", ["hd", "document"])
async def test_gallery_sends_one_valid_screenshot_as_a_single_message(tmp_path, monkeypatch, photo_mode):
    path = tmp_path / "shot.jpg"
    path.write_bytes(b"image fixture")
    sent = SimpleNamespace(id=456)
    methods = SimpleNamespace(
        send_photo=AsyncMock(return_value=sent),
        send_document=AsyncMock(return_value=sent),
        send_media_group=AsyncMock(side_effect=ValueError("Album requires at least two items")),
    )
    monkeypatch.setattr(gallery, "pyro", methods)
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: photo_mode)
    monkeypatch.setattr(gallery, "prepare_hd_photo", lambda source, *args, **kwargs: source)

    async def gate(method, *args, max_retries, **kwargs):
        assert max_retries == 3
        return await method(*args, **kwargs)

    monkeypatch.setattr(gallery.tg_gate, "execute_media_group", gate)
    result = await gallery.upload_screenshot_gallery(
        -1001,
        [(0.2, str(path)), (0.3, str(tmp_path / "missing.jpg"))],
        reply_to_message_id=123, title="Clip", has_spoiler=True,
    )

    assert result == [sent]
    methods.send_media_group.assert_not_awaited()
    method = methods.send_document if photo_mode == "document" else methods.send_photo
    method.assert_awaited_once()
    assert method.await_args.args == (-1001,)
    kwargs = method.await_args.kwargs
    assert kwargs["document" if photo_mode == "document" else "photo"] == str(path)
    assert kwargs["caption"] == "📸 Screenshots — `Clip`"
    assert kwargs.get("has_spoiler", False) is (photo_mode != "document")
    reply = kwargs.get("reply_parameters")
    assert (reply.message_id if reply is not None else kwargs.get("reply_to_message_id")) == 123
    assert not path.exists()


@pytest.mark.asyncio
async def test_single_screenshot_retries_without_invalid_reply_parent(tmp_path, monkeypatch):
    path = tmp_path / "shot.jpg"
    path.write_bytes(b"image fixture")
    sent = SimpleNamespace(id=456)
    send_photo = AsyncMock(side_effect=[gallery.pyro_errors.BadRequest("REPLY_MESSAGE_NOT_FOUND"), sent])
    monkeypatch.setattr(gallery, "pyro", SimpleNamespace(send_photo=send_photo))
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(gallery, "prepare_hd_photo", lambda source, *args, **kwargs: source)

    async def gate(method, *args, max_retries, **kwargs):
        return await method(*args, **kwargs)

    monkeypatch.setattr(gallery.tg_gate, "execute_media_group", gate)
    assert await gallery.upload_screenshot_gallery(
        -1001, [(0.2, str(path))], reply_to_message_id=123
    ) == [sent]
    first, second = send_photo.await_args_list
    assert {"reply_parameters", "reply_to_message_id"} & first.kwargs.keys()
    assert not {"reply_parameters", "reply_to_message_id"} & second.kwargs.keys()
    assert not path.exists()
