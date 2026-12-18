"""Regression tests for Batch 4 reliability fixes (P0-07, P1-12..P1-15, P2-03)."""

import asyncio
import inspect
import pathlib
import pickle
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot
from bot.utils import (
    ani_utils,
    batch_utils,
    db_utils,
    local_db_utils,
    msg_utils,
    queue_utils,
)
from bot.workers.auto import status as status_mod
from bot.workers.handlers import manage, rebut, stuff
from bot.workers.handlers import queue as queue_handler

# ---------------------------------------------------------------------------
# P0-07: listqueuep reachable for allowed users & bounds-checked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_07_listqueuep_executes_for_allowed_users():
    event = MagicMock()
    event.sender_id = 123456789
    event.reply = AsyncMock()

    sample_q = {(1, 1): ["Anime.Ep01.mkv", (123, None), ["v1", "flt", ("tg", "none"), None, (True, None)]]}
    with (
        patch.object(queue_handler, "user_is_allowed", return_value=True),
        patch.object(queue_handler, "get_queue", return_value=sample_q),
        patch.object(queue_handler, "qparse", AsyncMock(return_value="Parsed Anime - 01.mkv")),
        patch.object(queue_handler, "try_delete", AsyncMock()),
    ):
        await queue_handler.listqueuep(event, "-p 0", None)

    event.reply.assert_awaited()
    assert "Parsed Anime - 01.mkv" in event.reply.await_args.args[0]


# ---------------------------------------------------------------------------
# P1-12: queue_lock / status lock / empty r_queue & turn().remove safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_12_status_locks_wait_for_turn_and_turn_remove():
    assert hasattr(queue_utils, "_queue_status_lock")

    # encodestat safely snapshots queue under queue_lock
    orig_q = dict(_bot.queue)
    try:
        _bot.queue.clear()
        msg = await status_mod.encodestat()
        assert "Resting" in msg
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)

    # wait_for_turn handles r_queue cleared mid-wait without IndexError
    orig_r = list(_bot.r_queue)
    try:
        _bot.r_queue.clear()
        fake_msg = MagicMock()
        fake_msg.edit_reply_markup = AsyncMock()
        with patch.object(msg_utils.tg_gate, "execute", AsyncMock()):
            res = await msg_utils.wait_for_turn("missing_turn", fake_msg)
        assert res is None
    finally:
        _bot.r_queue.clear()
        _bot.r_queue.extend(orig_r)

    # rebut.en_rename / en_mux remove their own turn_id instead of pop(0)
    src_rename = inspect.getsource(rebut.en_rename)
    src_mux = inspect.getsource(rebut.en_mux)
    assert "turn().pop(0)" not in src_rename
    assert "turn().remove(turn_id)" in src_rename
    assert "turn().pop(0)" not in src_mux
    assert "turn().remove(turn_id)" in src_mux


# ---------------------------------------------------------------------------
# P1-13: Local cus_rename persistence & thread-safe _atomic_pickle_dump
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_13_db_snapshot_cus_rename_and_concurrent_dumps(tmp_path):
    target_file = tmp_path / "cus_rename.pkl"

    orig_cr = _bot.custom_rename
    try:
        _bot.custom_rename = "{title} - {episode}"
        with (
            patch.object(db_utils, "database", ""),
            patch.object(local_db_utils, "local_cdb", str(target_file)),
        ):
            await db_utils.save2db2(_bot.custom_rename, "cus_rename")

        assert target_file.exists()
        with open(target_file, "rb") as f:
            loaded = pickle.load(f)
        assert loaded == "{title} - {episode}"
    finally:
        _bot.custom_rename = orig_cr

    # Concurrent _atomic_pickle_dump writes to same target without .tmp collisions
    shared_pkl = tmp_path / "shared_queue.pkl"

    def _dump(i):
        local_db_utils._atomic_pickle_dump({"idx": i}, str(shared_pkl))

    await asyncio.gather(*[asyncio.to_thread(_dump, i) for i in range(12)])
    assert shared_pkl.exists()
    with open(shared_pkl, "rb") as f:
        final_obj = pickle.load(f)
    assert "idx" in final_obj


# ---------------------------------------------------------------------------
# P1-14: Awaited replies, safe beck(), empty get_batch_list, epi=None, RSS HTML
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_14_unawaited_replies_batch_list_and_ani_utils():
    # addqueue awaits event.reply when not a reply
    ev_nr = MagicMock()
    ev_nr.sender_id = 123
    ev_nr.is_reply = False
    ev_nr.reply = AsyncMock(return_value="replied")
    with patch.object(queue_handler, "user_is_allowed", return_value=True):
        out = await queue_handler.addqueue(ev_nr, None, None)
    assert out == "replied"
    ev_nr.reply.assert_awaited_once()

    # temp_unauth & temp_auth await event.reply for unauthorized users
    ev_unauth = MagicMock()
    ev_unauth.sender_id = 999
    ev_unauth.reply = AsyncMock(return_value="denied")
    with patch.object(stuff, "user_is_owner", return_value=False):
        assert await stuff.temp_unauth(ev_unauth, "1", None) == "denied"
        assert await stuff.temp_auth(ev_unauth, "1", None) == "denied"

    # stuff.beck survives sender=None & get_entity failure
    ev_beck = MagicMock()
    ev_beck.query = SimpleNamespace(user_id=99999)
    ev_beck.sender = None
    ev_beck.get_sender = AsyncMock(return_value=SimpleNamespace(first_name="Guest"))
    ev_beck.client = MagicMock()
    ev_beck.client.get_entity = AsyncMock(side_effect=RuntimeError("offline"))
    with (
        patch.object(stuff, "temp_is_allowed", return_value=False),
        patch.object(stuff, "user_is_allowed", return_value=False),
        patch.object(stuff, "edit_message", AsyncMock()) as m_edit,
    ):
        await stuff.beck(ev_beck)
    m_edit.assert_awaited_once()
    assert "Guest" in m_edit.await_args.args[1]

    # manage.update2 & v_auto_rename await, and rss_handler uses valid </code>
    msg_unauth = MagicMock()
    msg_unauth.from_user = SimpleNamespace(id=999)
    with (
        patch.object(manage, "user_is_owner", return_value=False),
        patch.object(manage, "try_delete", AsyncMock(return_value="deleted")) as m_del,
    ):
        assert await manage.update2(None, msg_unauth) == "deleted"
        m_del.assert_awaited_once()

    ev_vr = MagicMock()
    ev_vr.sender_id = 1
    ev_vr.reply = AsyncMock(return_value="void")
    with (
        patch.object(manage, "user_is_owner", return_value=True),
        patch.object(manage, "file_exists", return_value=False),
    ):
        assert await manage.v_auto_rename(ev_vr, None, None) == "void"
        ev_vr.reply.assert_awaited_once()

    assert "<code/>" not in inspect.getsource(manage.rss_handler)

    # get_batch_list returns ([], None) when empty
    with patch.object(batch_utils, "get_bqueue", return_value={}):
        items, nleft = await batch_utils.get_batch_list(get_nleft=True)
    assert items == [] and nleft is None

    # ani_utils.parse tolerates epi=None even with AniList episodes present
    fake_ani = {"title": {"english": "My Anime"}, "countryOfOrigin": "JP", "episodes": 12}
    with (
        patch.object(ani_utils, "get_ani_info", AsyncMock(return_value=fake_ani)),
        patch.object(ani_utils, "file_exists", return_value=False),
        patch.object(ani_utils, "conconvert", return_value="Dub"),
        patch.object(ani_utils, "get_file_tag", AsyncMock(return_value="Eng")),
        patch.object(ani_utils, "get_cus_tag", AsyncMock(return_value="")),
        patch.object(ani_utils, "filter_name", AsyncMock(side_effect=lambda x, y: (x, None, None))),
        patch.object(ani_utils.anitopy, "parse", return_value={"anime_title": "My Anime", "release_group": "Sub"}),
    ):
        fname, meta = await ani_utils.parse("My Anime Batch", anilist=True)
    assert fname


# ---------------------------------------------------------------------------
# P1-15: No active BaseException handlers or bare logger(Exception) calls
# ---------------------------------------------------------------------------


def test_p1_15_no_active_baseexception_or_class_logger_calls():
    import ast

    bad_hits = []
    for p in pathlib.Path("bot").rglob("*.py"):
        src = p.read_text(encoding="utf-8")
        for lineno, line in enumerate(src.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if re.search(r"\b(logger|log)\((Base)?Exception\)", stripped):
                bad_hits.append(f"{p}:{lineno}: {stripped}")
        tree = ast.parse(src, filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name) and node.type.id == "BaseException":
                has_reraise = any(isinstance(sub, ast.Raise) for sub in ast.walk(node))
                if not has_reraise:
                    bad_hits.append(f"{p}:{node.lineno}: swallowing except BaseException")
    assert bad_hits == []


# ---------------------------------------------------------------------------
# P2-03: Startup scripts & update.py safety
# ---------------------------------------------------------------------------


def test_p2_03_startup_scripts_and_updater_safe():
    run_sh = pathlib.Path("run.sh").read_text(encoding="utf-8")
    assert "|| true" in run_sh

    upd = pathlib.Path("update.py").read_text(encoding="utf-8")
    assert 'bashrun(["rm", "-rf", ".git"])' not in upd

    main_src = pathlib.Path("bot/__main__.py").read_text(encoding="utf-8")
    assert "getattr(me, 'first_name'" in main_src
