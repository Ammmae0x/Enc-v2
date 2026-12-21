"""A transient file error on one screenshot does not drop the surviving album."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.workers.uploaders import gallery


async def test_gallery_skips_frame_that_cannot_be_statted(tmp_path, monkeypatch):
    unavailable = tmp_path / "unavailable.jpg"
    good = tmp_path / "good.jpg"
    for file in (unavailable, good):
        file.write_bytes(b"fixture")
    real_io = gallery.file_io

    async def flaky_metadata(fn, *args, **kwargs):
        if fn in (os.stat, os.path.getsize) and args == (str(unavailable),):
            raise FileNotFoundError(str(unavailable))
        return await real_io(fn, *args, **kwargs)

    send = AsyncMock(return_value=SimpleNamespace(id=17))

    async def direct_gate(method, *args, max_retries, **kwargs):
        return await method(*args, **kwargs)

    monkeypatch.setattr(gallery, "file_io", flaky_metadata)
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(gallery, "prepare_hd_photo", lambda src, *args, **kwargs: src)
    monkeypatch.setattr(gallery, "pyro", SimpleNamespace(send_photo=send))
    monkeypatch.setattr(gallery.tg_gate, "execute_media_group", direct_gate)
    result = await gallery.upload_screenshot_gallery(
        -1001, [(0.2, str(unavailable)), (0.3, str(good))], title="Clip",
    )
    assert [message.id for message in result] == [17]
    send.assert_awaited_once()
    assert send.await_args.kwargs["photo"] == str(good)
    assert send.await_args.kwargs["caption"] == "📸 Screenshots — `Clip`"
