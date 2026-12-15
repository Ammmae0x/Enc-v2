"""Regression tests for `/delthumb`, thumbnail lifecycle, and restart persistence."""

from __future__ import annotations

import base64
import pickle
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.startup import before as before_mod
from bot.utils import db_utils, local_db_utils
from bot.workers.handlers import manage as manage_mod
from bot.workers.handlers import rebut as rebut_mod


def _isolate_thumb_paths(monkeypatch, tmp_path):
    """Redirect thumbnail targets and CWD into `tmp_path` to avoid touching repo root."""
    monkeypatch.chdir(tmp_path)
    thumb_path = tmp_path / "thumb.jpg"
    thumb3_path = tmp_path / "thumb3.jpg"
    for mod in (manage_mod, rebut_mod, local_db_utils, before_mod):
        monkeypatch.setattr(mod, "thumb", str(thumb_path))
    monkeypatch.setattr(rebut_mod, "thumb3", str(thumb3_path))
    return thumb_path


def _make_event(*, sender_id=101, photo=False, raw_text="", is_private=True, reply_mock=None, send_file_mock=None, download_mock=None):
    return SimpleNamespace(
        sender_id=sender_id,
        chat_id=101,
        id=42,
        photo=photo,
        media=object() if photo else None,
        raw_text=raw_text,
        text=raw_text,
        is_private=is_private,
        reply=reply_mock or AsyncMock(),
        delete=AsyncMock(),
        client=SimpleNamespace(
            send_file=send_file_mock or AsyncMock(),
            download_media=download_mock or AsyncMock(),
        ),
    )


@pytest.mark.asyncio
async def test_delthumb_requires_owner(monkeypatch, tmp_path):
    thumb_path = _isolate_thumb_paths(monkeypatch, tmp_path)
    thumb_path.write_bytes(b"existing-thumb")
    del_store_calls = 0

    def _spy_del_store():
        nonlocal del_store_calls
        del_store_calls += 1

    try_del = AsyncMock()
    monkeypatch.setattr(manage_mod, "user_is_owner", lambda _uid: False)
    monkeypatch.setattr(manage_mod, "try_delete", try_del)
    monkeypatch.setattr(db_utils, "delete_thumb_store", _spy_del_store)

    ev = _make_event(sender_id=999)
    await manage_mod.del_thumb(ev, "", None)

    try_del.assert_awaited_once_with(ev)
    assert thumb_path.exists()
    assert del_store_calls == 0


@pytest.mark.asyncio
async def test_delthumb_removes_file_and_persists_sentinel_when_present_and_absent(monkeypatch, tmp_path):
    thumb_path = _isolate_thumb_paths(monkeypatch, tmp_path)
    thumb_path.write_bytes(b"custom-jpeg")
    mirrored: list[tuple[object, str]] = []
    replies: list[str] = []

    monkeypatch.setattr(manage_mod, "user_is_owner", lambda _uid: True)
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda d, db: mirrored.append((d, db)))

    async def _fake_reply(_ev, text, **_kw):
        replies.append(str(text))

    monkeypatch.setattr(manage_mod, "reply_message", _fake_reply)

    ev = _make_event()
    await manage_mod.del_thumb(ev, "", None)

    assert not thumb_path.exists()
    assert local_db_utils.is_local_thumb_deleted() is True
    assert mirrored[-1] == (local_db_utils.DELETED_OVERRIDE_SENTINEL, "thumb")
    assert "deleted" in replies[-1].lower()

    # Running /delthumb again with no file still persists deletion sentinel and replies clearly.
    mirrored.clear()
    await manage_mod.del_thumb(ev, "", None)

    assert local_db_utils.is_local_thumb_deleted() is True
    assert mirrored[-1] == (local_db_utils.DELETED_OVERRIDE_SENTINEL, "thumb")
    assert "no custom thumbnail" in replies[-1].lower()


def test_local_restart_respects_thumb_deletion_sentinel_even_with_conf_thumb(monkeypatch, tmp_path):
    thumb_path = _isolate_thumb_paths(monkeypatch, tmp_path)
    thumb_path.write_bytes(b"custom-thumb")
    wget_calls: list[list[str]] = []

    def _fake_subprocess_run(cmd, **_kw):
        wget_calls.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(before_mod.subprocess, "run", _fake_subprocess_run)

    # Delete locally via store helper.
    thumb_path.unlink()
    db_utils.delete_thumb_store()
    assert local_db_utils.is_local_thumb_deleted() is True

    # Simulate stray file + local reboot with conf.THUMB configured.
    thumb_path.write_bytes(b"stale-stray-thumb")
    local_db_utils.load_local_db()
    assert not thumb_path.exists()

    downloaded = before_mod.download_env_thumb_if_needed(
        thumb_url="https://example.com/thumb.jpg",
        thumb_path=str(thumb_path),
    )
    assert downloaded is False
    assert wget_calls == []
    assert not thumb_path.exists()


def test_mongo_restart_respects_deleted_sentinel_with_conf_thumb_on_fresh_disk(monkeypatch, tmp_path):
    thumb_path = _isolate_thumb_paths(monkeypatch, tmp_path)
    wget_calls: list[list[str]] = []

    def _fake_subprocess_run(cmd, **_kw):
        wget_calls.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(before_mod.subprocess, "run", _fake_subprocess_run)

    # Fresh container disk: local sentinel file does not exist yet, only Mongo has DELETED_OVERRIDE_SENTINEL.
    assert not local_db_utils.is_local_thumb_deleted()
    fake_filterdb = SimpleNamespace(
        find_one=lambda *_a, **_kw: {"thumb": pickle.dumps(local_db_utils.DELETED_OVERRIDE_SENTINEL)}
    )
    before_mod.load_db(fake_filterdb, "thumb", str(thumb_path), "thumb")

    assert local_db_utils.is_local_thumb_deleted() is True
    assert not thumb_path.exists()

    downloaded = before_mod.download_env_thumb_if_needed(
        thumb_url="https://example.com/thumb.jpg",
        thumb_path=str(thumb_path),
    )
    assert downloaded is False
    assert wget_calls == []


def test_large_custom_thumb_clears_local_deletion_sentinel_and_preserves_across_env_boot(monkeypatch, tmp_path):
    thumb_path = _isolate_thumb_paths(monkeypatch, tmp_path)
    db_utils.delete_thumb_store()
    assert local_db_utils.is_local_thumb_deleted() is True

    # Even if custom thumb exceeds 512 KiB (so Mongo mirror skips), saving it clears local deletion sentinel.
    thumb_path.write_bytes(b"X" * (600 * 1024))
    assert db_utils.save_thumb_store(str(thumb_path)) is False
    assert local_db_utils.is_local_thumb_deleted() is False

    wget_calls: list[list[str]] = []
    monkeypatch.setattr(before_mod.subprocess, "run", lambda cmd, **_kw: wget_calls.append(cmd))
    downloaded = before_mod.download_env_thumb_if_needed(
        thumb_url="https://example.com/thumb.jpg",
        thumb_path=str(thumb_path),
    )
    assert downloaded is False
    assert wget_calls == []
    assert thumb_path.stat().st_size == 600 * 1024

    # Also verify Mongo custom payload clears local deletion sentinel.
    db_utils.delete_thumb_store()
    assert local_db_utils.is_local_thumb_deleted() is True
    img_bytes = b"\xff\xd8\xff\xe0RESTORED"
    payload = {"image_b64": base64.b64encode(img_bytes).decode("ascii")}
    fake_filterdb = SimpleNamespace(find_one=lambda *_a, **_kw: {"thumb": pickle.dumps(payload)})
    before_mod.load_db(fake_filterdb, "thumb", str(thumb_path), "thumb")
    assert local_db_utils.is_local_thumb_deleted() is False
    assert thumb_path.read_bytes() == img_bytes


@pytest.mark.asyncio
async def test_save_thumb_ignores_command_captioned_photos_and_saves_normal_photos(monkeypatch, tmp_path):
    thumb_path = _isolate_thumb_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(manage_mod, "user_is_owner", lambda _uid: True)
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda *_a, **_kw: None)

    dl_calls: list[object] = []

    async def _fake_dl(media, file=None):
        dl_calls.append((media, file))
        with open(file, "wb") as fh:
            fh.write(b"new-thumb-bytes")

    for cmd_caption in ("/wm set", "  /upload --v2", "!rename foo"):
        ev = _make_event(photo=True, raw_text=cmd_caption, download_mock=_fake_dl)
        await manage_mod.save_thumb(ev, "", None)
        assert dl_calls == []
        assert not thumb_path.exists()
        ev.reply.assert_not_awaited()

    # Delete sentinel first, then send normal photo with non-command caption -> should save & clear sentinel.
    db_utils.delete_thumb_store()
    assert local_db_utils.is_local_thumb_deleted() is True

    ev_ok = _make_event(photo=True, raw_text="Episode 01 cover", download_mock=_fake_dl)
    await manage_mod.save_thumb(ev_ok, "", None)
    assert len(dl_calls) == 1
    assert thumb_path.read_bytes() == b"new-thumb-bytes"
    assert local_db_utils.is_local_thumb_deleted() is False
    ev_ok.reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_showthumb_replies_clearly_when_empty_and_dumps_when_present(monkeypatch, tmp_path):
    thumb_path = _isolate_thumb_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(rebut_mod, "user_is_allowed", lambda uid: uid == 101)
    replies: list[str] = []

    async def _fake_reply(_ev, text, **_kw):
        replies.append(str(text))

    monkeypatch.setattr(rebut_mod, "reply_message", _fake_reply)
    try_del = AsyncMock()
    monkeypatch.setattr(rebut_mod, "try_delete", try_del)

    # Unauthorized user
    ev_unauth = _make_event(sender_id=999)
    await rebut_mod.getthumb(ev_unauth, "", None)
    try_del.assert_awaited_once_with(ev_unauth)

    # Empty state
    ev = _make_event(sender_id=101)
    await rebut_mod.getthumb(ev, "", None)
    assert len(replies) == 1
    assert "no thumbnails saved" in replies[0].lower()
    ev.client.send_file.assert_not_awaited()

    # Existing thumbnail
    thumb_path.write_bytes(b"jpg-data")
    await rebut_mod.getthumb(ev, "", None)
    ev.client.send_file.assert_awaited_once()
