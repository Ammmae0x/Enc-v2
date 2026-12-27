"""Temporary normalized sheets must remain owned through cancellation."""
import asyncio
import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import sheet_utils


@pytest.mark.parametrize("extension", [".jpg", ".png"])
@pytest.mark.parametrize("cancel_count", [1, 3])
async def test_sheet_upload_drains_normalizer_and_cleans_only_temporary_path(
    monkeypatch, tmp_path, extension, cancel_count
):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    source = tmp_path / ("sheet" + extension)
    source.write_bytes(b"neutral sheet")
    target = source if extension == ".jpg" else tmp_path / "sheet_hd.jpg"
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep")

    def prepare(src, mode):
        try:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            assert Path(src) == source and source.is_file()
            target.write_bytes(b"neutral normalized sheet")
            return str(target)
        finally:
            finished.set()

    send = AsyncMock()
    monkeypatch.setattr(sheet_utils, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(sheet_utils, "_lazy_pil", lambda _: None)
    monkeypatch.setattr(sheet_utils, "prepare_hd_photo", prepare)
    monkeypatch.setattr(sheet_utils.pyro, "send_photo", send)
    task = asyncio.create_task(sheet_utils.upload_contact_sheet(123, str(source), "neutral"))
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done(), "sheet owner returned before normalization completed"
        assert source.exists()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)
    assert source.exists()
    assert target.exists() == (target == source)
    assert unrelated.read_text() == "keep"
    send.assert_not_awaited()


async def test_sheet_upload_cleans_normalized_file_if_cancelled_during_validation(monkeypatch, tmp_path):
    source = tmp_path / "sheet.png"
    source.write_bytes(b"neutral sheet")
    target = tmp_path / "sheet_hd.jpg"
    started = asyncio.Event()
    real_file_io = sheet_utils.file_io

    def prepare(src, mode):
        target.write_bytes(b"neutral normalized sheet")
        return str(target)

    async def block_validation(operation, *args, **kwargs):
        if operation is os.path.isfile and args == (str(target),):
            started.set()
            await asyncio.Future()
        return await real_file_io(operation, *args, **kwargs)

    monkeypatch.setattr(sheet_utils, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(sheet_utils, "_lazy_pil", lambda _: None)
    monkeypatch.setattr(sheet_utils, "prepare_hd_photo", prepare)
    monkeypatch.setattr(sheet_utils, "file_io", block_validation)
    task = asyncio.create_task(sheet_utils.upload_contact_sheet(123, str(source), "neutral"))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not target.exists()
    assert source.read_bytes() == b"neutral sheet"


@pytest.mark.parametrize("failure", [False, True])
async def test_normalized_sheet_lifetime_covers_send(monkeypatch, tmp_path, failure):
    source = tmp_path / "sheet.png"
    source.write_bytes(b"neutral sheet")
    target = tmp_path / "sheet_hd.jpg"

    def prepare(src, mode):
        target.write_bytes(b"normalized")
        return str(target)

    async def send(**kwargs):
        assert kwargs["photo"] == str(target)
        assert target.read_bytes() == b"normalized"
        if failure:
            raise RuntimeError("mock send stopped")
        return "ok"

    monkeypatch.setattr(sheet_utils, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(sheet_utils, "_lazy_pil", lambda _: None)
    monkeypatch.setattr(sheet_utils, "prepare_hd_photo", prepare)
    monkeypatch.setattr(sheet_utils.pyro, "send_photo", send)
    if failure:
        with pytest.raises(RuntimeError, match="mock send stopped"):
            await sheet_utils.upload_contact_sheet(123, str(source), "neutral")
    else:
        assert await sheet_utils.upload_contact_sheet(123, str(source), "neutral") == "ok"
    assert not target.exists()
    assert source.read_bytes() == b"neutral sheet"


@pytest.mark.parametrize("cancel_count", [1, 3])
async def test_sheet_owner_drains_header_probe_before_removing_source(monkeypatch, tmp_path, cancel_count):
    from PIL import Image

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    source = tmp_path / "sheet.png"
    with Image.new("RGB", (32, 24), "blue") as im:
        im.save(source)
    observed = []

    class BlockingImage:
        @staticmethod
        def open(path):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            try:
                observed.append(Path(path).is_file())
                return Image.open(path)
            finally:
                finished.set()

    photo, document, normalizer = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(sheet_utils, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(sheet_utils, "_lazy_pil", lambda _: BlockingImage)
    monkeypatch.setattr(sheet_utils.pyro, "send_photo", photo)
    monkeypatch.setattr(sheet_utils.pyro, "send_document", document)
    monkeypatch.setattr(sheet_utils, "prepare_hd_photo", normalizer)

    async def owner():
        try:
            await sheet_utils.upload_contact_sheet(123, str(source), "neutral")
        finally:
            source.unlink()

    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done(), "owner returned while sheet header probe still ran"
        assert source.exists()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)
    assert observed == [True]
    assert not source.exists()
    normalizer.assert_not_called()
    photo.assert_not_awaited()
    document.assert_not_awaited()


@pytest.mark.parametrize("size, expect_document", [((32, 24), False), ((320, 8), True), ((9800, 512), True)])
async def test_sheet_header_routing_unchanged(monkeypatch, tmp_path, size, expect_document):
    from PIL import Image

    source = tmp_path / "sheet.png"
    with Image.new("RGB", size, "blue") as im:
        im.save(source)
    photo, document = AsyncMock(return_value="photo"), AsyncMock(return_value="document")
    monkeypatch.setattr(sheet_utils, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(sheet_utils, "_lazy_pil", lambda _: Image)
    monkeypatch.setattr(sheet_utils, "prepare_hd_photo", lambda src, mode: src)
    monkeypatch.setattr(sheet_utils.pyro, "send_photo", photo)
    monkeypatch.setattr(sheet_utils.pyro, "send_document", document)

    result = await sheet_utils.upload_contact_sheet(123, str(source), "neutral")
    assert result == ("document" if expect_document else "photo")
    assert photo.await_count == int(not expect_document)
    assert document.await_count == int(expect_document)
    assert source.is_file()
