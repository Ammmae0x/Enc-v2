"""Offline regression tests for single-URL deduplication and boot duplicate-queue pruning."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import bot.startup.after as after_mod
from bot.config import _bot
from bot.utils import db_utils, local_db_utils, ytdlp_utils as yt
from bot.web import intake
from bot.workers.handlers import queue as qfacade
from bot.workers.handlers import queue_enqueue as qe

PH_WWW = "https://www.pornhub.com/view_video.php?viewkey=6ae9d76aaecb8"
PH_MOBILE = "https://m.pornhub.com/view_video.php?viewkey=6ae9d76aaecb8&utm_source=share"
PH_EMBED = "https://de.pornhub.org/embed/6ae9d76aaecb8"
PH_OTHER = "https://www.pornhub.com/view_video.php?viewkey=fffffffffffff"


def _make_entry(name: str, url: str, owner_id: int = 123456789):
    return [name, (owner_id, None), ("-c:v libx265", "720", ("yt-dlp", "None"), None, (True, url))]


# ---------------------------------------------------------------------------
# 1. Pure helper: find_duplicate_queue_qids()
# ---------------------------------------------------------------------------


def test_find_duplicate_queue_qids_preserves_first_and_protected_and_checks_history():
    uid_main = yt.dedup_url_key(PH_WWW)
    uid_hist = yt.dedup_url_key(PH_OTHER)
    queue = {
        (1, "p1"): _make_entry("first_ph.mkv", PH_WWW),
        (1, "p2"): _make_entry("dup_mobile.mkv", PH_MOBILE),
        (1, "p3"): _make_entry("dup_embed.mkv", PH_EMBED),
        (1, "p4"): _make_entry("in_history.mkv", PH_OTHER),
        (1, "p5"): _make_entry("unique.mkv", "https://example.com/videos/unique1.mp4"),
        (1, "p6"): _make_entry("dup_direct.mkv", "https://example.com/videos/unique1.mp4"),
        (1, "p7"): _make_entry("before_protected.mkv", "https://example.com/videos/active.mp4"),
        (1, "p8"): _make_entry("protected_active.mkv", "https://example.com/videos/active.mp4"),
        (1, "p9"): _make_entry("meta_only_dup.mkv", "local_placeholder"),
    }
    queue_meta = {
        (1, "p1"): {"file_unique_id": uid_main},
        (1, "p9"): {"source_url": PH_EMBED},
    }
    orig_keys = list(queue.keys())
    orig_meta_keys = list(queue_meta.keys())

    # Active/in-flight job p8 must win even though p7 appeared earlier; p1 wins over p2/p3/p9; p4 matches history.
    to_remove = yt.find_duplicate_queue_qids(
        queue,
        queue_meta,
        history_seen={uid_hist: {"name": "done.mkv", "ts": 100.0}},
        history_records=(),
        protected_qids={(1, "p8")},
    )
    assert to_remove == [(1, "p2"), (1, "p3"), (1, "p4"), (1, "p6"), (1, "p7"), (1, "p9")]
    # Pure helper must never mutate inputs.
    assert list(queue.keys()) == orig_keys
    assert list(queue_meta.keys()) == orig_meta_keys

    # Also detects history match via history_records source_url/yt_url (not just seen_unique_ids).
    rec_dups = yt.find_duplicate_queue_qids(
        {(1, "h1"): _make_entry("hist_rec.mkv", PH_MOBILE)},
        {},
        history_seen={},
        history_records=({"yt_url": PH_EMBED},),
    )
    assert rec_dups == [(1, "h1")]


def test_collect_existing_dedup_keys_accepts_history_scope_alias():
    uid_q = yt.dedup_url_key(PH_WWW)
    uid_h = yt.dedup_url_key(PH_OTHER)
    q = {(1, "q1"): _make_entry("a.mkv", PH_WWW)}
    keys_hist = yt.collect_existing_dedup_keys(
        queue=q,
        queue_meta={(1, "q1"): {"file_unique_id": uid_q}},
        history_seen={uid_h: {}},
        scope="history",
    )
    assert uid_h in keys_hist
    assert uid_q not in keys_hist

    keys_queue = yt.collect_existing_dedup_keys(
        queue=q,
        queue_meta={},
        history_seen={uid_h: {}},
        scope="queue",
    )
    assert uid_q in keys_queue
    assert uid_h not in keys_queue


# ---------------------------------------------------------------------------
# 2. Web Dashboard single-URL deduplication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_single_url_dedup_queue_history_and_force(monkeypatch):
    fake_bot = SimpleNamespace(
        queue={},
        queue_meta={},
        batch_queue={},
        job_map_overrides={},
        encode_history={"seen_unique_ids": {}},
        queue_version=1,
    )
    saves = []

    async def _fake_save():
        saves.append(len(fake_bot.queue))
        return True

    monkeypatch.setattr(intake, "_bot", fake_bot)
    monkeypatch.setattr("bot.utils.queue_utils._bot", fake_bot)
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))
    monkeypatch.setattr(intake, "detect_url_intake_mode", AsyncMock(return_value={"mode": "yt-dlp", "yt": True}))
    monkeypatch.setattr(intake.bot_utils, "get_v", lambda: "-c:v libx265")
    monkeypatch.setattr(intake.bot_utils, "get_f", lambda: "720")
    monkeypatch.setattr(intake, "_history_dedup_inputs", lambda: (fake_bot.encode_history["seen_unique_ids"], ()))
    monkeypatch.setattr(intake, "bump_queue_version", lambda: setattr(fake_bot, "queue_version", fake_bot.queue_version + 1))
    monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, q: (u, q or "best")))
    monkeypatch.setattr(yt, "looks_like_collection_url", lambda u: False)

    # First single-URL enqueue succeeds and stores canonical file_unique_id.
    res1 = await intake.enqueue_direct_url(
        {"url": PH_WWW, "yt": True, "quality": "best"},
        identity_fn=lambda qid: str(qid),
        save_fn=_fake_save,
    )
    assert res1["ok"] is True
    assert len(fake_bot.queue) == 1
    first_qid = next(iter(fake_bot.queue))
    assert fake_bot.queue_meta[first_qid]["file_unique_id"] == yt.dedup_url_key(PH_WWW)

    # Exact duplicate rejected.
    res_dup = await intake.enqueue_direct_url(
        {"url": PH_WWW, "yt": True, "quality": "best"},
        identity_fn=lambda qid: str(qid),
        save_fn=_fake_save,
    )
    assert res_dup["ok"] is True
    assert res_dup["duplicate"] is True
    assert res_dup["enqueued"] == 0
    assert res_dup["duplicates_skipped"] == 1
    assert res_dup["name"] is None
    assert "duplicate" in res_dup["message"].lower()
    assert len(fake_bot.queue) == 1

    # Mobile & embed variants rejected as duplicates too.
    for variant in (PH_MOBILE, PH_EMBED):
        rv = await intake.enqueue_direct_url(
            {"url": variant, "yt": True, "quality": "best"},
            identity_fn=lambda qid: str(qid),
            save_fn=_fake_save,
        )
        assert rv["duplicate"] is True and rv["enqueued"] == 0 and rv["duplicates_skipped"] == 1
    assert len(fake_bot.queue) == 1

    # History duplicate rejected even when queue is empty.
    fake_bot.queue.clear()
    fake_bot.queue_meta.clear()
    fake_bot.encode_history["seen_unique_ids"][yt.dedup_url_key(PH_WWW)] = {"name": "done.mkv", "ts": 10.0}
    res_hist = await intake.enqueue_direct_url(
        {"url": PH_MOBILE, "yt": True, "quality": "best"},
        identity_fn=lambda qid: str(qid),
        save_fn=_fake_save,
    )
    assert res_hist["duplicate"] is True and res_hist["enqueued"] == 0 and res_hist["duplicates_skipped"] == 1
    assert len(fake_bot.queue) == 0

    # force=True bypasses dedup cleanly and persists force_dup=True for boot survival.
    res_force = await intake.enqueue_direct_url(
        {"url": PH_WWW, "yt": True, "quality": "best", "force": True},
        identity_fn=lambda qid: str(qid),
        save_fn=_fake_save,
    )
    assert res_force["ok"] is True and not res_force.get("duplicate")
    assert len(fake_bot.queue) == 1
    forced_web_qid = next(iter(fake_bot.queue))
    assert fake_bot.queue_meta[forced_web_qid]["force_dup"] is True

    # Direct HTTP (non-yt-dlp) also stores file_unique_id and deduplicates.
    direct_url = "https://cdn.example.com/files/episode1.mkv"
    monkeypatch.setattr(intake, "detect_url_intake_mode", AsyncMock(return_value={"mode": "direct", "yt": False}))
    res_d1 = await intake.enqueue_direct_url(
        {"url": direct_url, "yt": False},
        identity_fn=lambda qid: str(qid),
        save_fn=_fake_save,
    )
    assert res_d1["ok"] is True and len(fake_bot.queue) == 2
    res_d2 = await intake.enqueue_direct_url(
        {"url": direct_url, "yt": False},
        identity_fn=lambda qid: str(qid),
        save_fn=_fake_save,
    )
    assert res_d2["duplicate"] is True and res_d2["enqueued"] == 0 and len(fake_bot.queue) == 2


# ---------------------------------------------------------------------------
# 3. Telegram enleech single-URL deduplication (queue + history)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telegram_enleech_single_url_dedup_queue_and_history(monkeypatch):
    owner_id = 123456789
    fake_bot = SimpleNamespace(
        queue={},
        queue_meta={},
        batch_queue={},
        encode_history={"seen_unique_ids": {}},
        sas=True,
        ytdlp_default_quality="best",
        queue_version=1,
    )
    replies: list[str] = []

    class _FakeEvent:
        chat_id = 100
        sender_id = owner_id
        id = 50
        is_reply = False
        reply_to = None

        async def reply(self, msg, **kw):
            replies.append(str(msg))
            return SimpleNamespace(id=51)

    monkeypatch.setattr(qfacade, "_bot", fake_bot)
    monkeypatch.setattr("bot.utils.queue_utils._bot", fake_bot)
    monkeypatch.setattr(qfacade, "get_queue", lambda: fake_bot.queue)
    monkeypatch.setattr(qfacade, "user_is_allowed", lambda uid: True)
    monkeypatch.setattr(qfacade, "is_url", lambda s: str(s).startswith(("http://", "https://")))
    monkeypatch.setattr(qfacade, "is_magnet", lambda s: False)
    monkeypatch.setattr(qfacade, "is_video_file", lambda name: True)
    monkeypatch.setattr(qfacade, "get_leech_name", AsyncMock(return_value=SimpleNamespace(name="ep1.mkv", size=1024, error=None)))
    monkeypatch.setattr(qfacade, "get_v", lambda: "-c:v libx265")
    monkeypatch.setattr(qfacade, "get_f", lambda: "720")
    monkeypatch.setattr(qfacade, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(qfacade, "bot_is_paused", lambda: True)
    monkeypatch.setattr(qfacade, "_apply_enqueue_autorules", lambda **kw: (kw.get("preset_name"), kw.get("target_size_bytes"), kw.get("target_size_label"), kw.get("spoiler_flag"), kw.get("priority_val", 1), kw.get("tonemap_flag"), kw.get("autocrop_flag"), []))
    monkeypatch.setattr("bot.web.intake.detect_url_intake_mode", AsyncMock(return_value={"mode": "direct", "yt": False}))
    monkeypatch.setattr("bot.utils.history_utils.history_records_for_dedup", lambda: ())

    direct_url = "https://cdn.example.com/shows/ep1.mkv"

    # 1. First direct HTTP enqueue succeeds and stores file_unique_id.
    await qe.enleech(_FakeEvent(), direct_url, None)
    assert len(fake_bot.queue) == 1
    qid = next(iter(fake_bot.queue))
    assert fake_bot.queue_meta[qid]["file_unique_id"] == yt.dedup_url_key(direct_url)

    # 2. Second direct HTTP enqueue with different filename is blocked by queue URL dedup.
    monkeypatch.setattr(qfacade, "get_leech_name", AsyncMock(return_value=SimpleNamespace(name="ep1_renamed.mkv", size=1024, error=None)))
    replies.clear()
    await qe.enleech(_FakeEvent(), direct_url, None)
    assert len(fake_bot.queue) == 1
    assert replies and "duplicate" in replies[0].lower()

    # 3. History match blocks even when queue is empty (e.g. PornHub mobile variant).
    fake_bot.queue.clear()
    fake_bot.queue_meta.clear()
    fake_bot.encode_history["seen_unique_ids"][yt.dedup_url_key(PH_WWW)] = {"name": "done.mkv", "ts": 10.0}
    monkeypatch.setattr("bot.web.intake.detect_url_intake_mode", AsyncMock(return_value={"mode": "yt-dlp", "yt": True}))
    monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, q: (u, q or "best")))
    monkeypatch.setattr(yt, "looks_like_collection_url", lambda u: False)
    replies.clear()
    await qe.enleech(_FakeEvent(), PH_MOBILE, None)
    assert len(fake_bot.queue) == 0
    assert replies and "duplicate" in replies[0].lower() and "history" in replies[0].lower()

    # 4. force_dup=True bypasses dedup and persists force_dup=True in queue_meta.
    await qe.enleech(_FakeEvent(), PH_MOBILE, None, force_dup=True)
    assert len(fake_bot.queue) == 1
    forced_tg_qid = next(iter(fake_bot.queue))
    assert fake_bot.queue_meta[forced_tg_qid]["force_dup"] is True


# ---------------------------------------------------------------------------
# 4. Startup automatic duplicate-queue pruning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_boot_auto_prune_removes_duplicates_and_noops_when_clean(monkeypatch):
    uid_hist = yt.dedup_url_key(PH_OTHER)
    orig_q = dict(_bot.queue)
    orig_m = dict(_bot.queue_meta)
    orig_b = dict(_bot.batch_queue)
    orig_h = _bot.encode_history
    orig_v = _bot.queue_version

    try:
        # Empty queue -> zero-cost no-op.
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.batch_queue.clear()
        save_mock = AsyncMock(return_value=True)
        with patch.object(db_utils, "save2db_queue_and_batches", save_mock):
            assert await after_mod.prune_duplicate_queue_on_boot() == 0
        save_mock.assert_not_awaited()

        # Duplicate + history + distinct entries -> prunes only duplicates and dangling batch entry.
        _bot.queue.update(
            {
                (1, "k1"): _make_entry("keep_first.mkv", PH_WWW),
                (1, "k2"): _make_entry("dup_mobile.mkv", PH_MOBILE),
                (1, "k3"): _make_entry("in_hist.mkv", PH_OTHER),
                (1, "k4"): _make_entry("unique.mkv", "https://example.com/unique.mp4"),
            }
        )
        _bot.queue_meta.update(
            {
                (1, "k1"): {"file_unique_id": yt.dedup_url_key(PH_WWW)},
                (1, "k2"): {"file_unique_id": yt.dedup_url_key(PH_MOBILE)},
                (1, "k3"): {"file_unique_id": uid_hist},
                (1, "k4"): {"file_unique_id": yt.dedup_url_key("https://example.com/unique.mp4")},
            }
        )
        _bot.batch_queue[(1, "k2")] = [None, {}]
        _bot.encode_history = {"seen_unique_ids": {uid_hist: {"name": "done.mkv", "ts": 1.0}}}
        ver_before = _bot.queue_version

        with (
            patch.object(db_utils, "save2db_queue_and_batches", save_mock),
            patch("bot.utils.history_utils.history_records_for_dedup", return_value=()),
            patch("bot.utils.queue_utils.get_protected_qids", return_value=set()),
            patch.object(after_mod.conf, "DATABASE_URL", ""),
        ):
            pruned = await after_mod.prune_duplicate_queue_on_boot()

        assert pruned == 2
        assert list(_bot.queue.keys()) == [(1, "k1"), (1, "k4")]
        assert list(_bot.queue_meta.keys()) == [(1, "k1"), (1, "k4")]
        assert (1, "k2") not in _bot.batch_queue
        assert _bot.queue_version > ver_before
        save_mock.assert_awaited_once()

        # Re-running is idempotent (0 duplicates -> no DB write).
        save_mock.reset_mock()
        with (
            patch.object(db_utils, "save2db_queue_and_batches", save_mock),
            patch("bot.utils.history_utils.history_records_for_dedup", return_value=()),
            patch("bot.utils.queue_utils.get_protected_qids", return_value=set()),
            patch.object(after_mod.conf, "DATABASE_URL", ""),
        ):
            assert await after_mod.prune_duplicate_queue_on_boot() == 0
        save_mock.assert_not_awaited()

        # Unhydrated MongoDB queue skips pruning completely.
        _bot.queue[(1, "k5")] = _make_entry("dup_again.mkv", PH_EMBED)
        try:
            local_db_utils.mark_store_unhydrated("queue")
            with (
                patch.object(after_mod.conf, "DATABASE_URL", "mongodb://fake"),
                patch.object(db_utils, "save2db_queue_and_batches", save_mock),
            ):
                assert await after_mod.prune_duplicate_queue_on_boot() == 0
            assert (1, "k5") in _bot.queue
            save_mock.assert_not_awaited()
        finally:
            local_db_utils.mark_store_hydrated("queue")
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_m)
        _bot.batch_queue.clear()
        _bot.batch_queue.update(orig_b)
        _bot.encode_history = orig_h
        _bot.queue_version = orig_v


@pytest.mark.parametrize("scope", ["both", "history_only", "queue_only"])
@pytest.mark.parametrize("receipt_state", [
    {"record": {"pending": True}},
    {"record": {"pending": False, "message_ids": [42]}},
    "malformed-but-present",
])
def test_duplicate_removal_preserves_durable_delivery_state(scope, receipt_state):
    # A row can have a successful history entry but still owe settlement.
    # Never remove its recovery certificate with routine dedup.
    recovery, copy = (1, "recovery"), (1, "copy")
    queue = {recovery: None, copy: None}
    meta = {
        recovery: {"file_unique_id": "neutral-source", "delivery_receipts_v1": receipt_state},
        copy: {"file_unique_id": "neutral-source"},
    }
    seen = {"neutral-source": {"name": "encoded.mkv"}}
    assert yt.find_duplicate_queue_qids(queue, meta, seen, scope=scope) == [copy]


def test_failed_history_does_not_make_pending_queue_a_duplicate():
    queue = {(1, "pending"): None, (1, "completed-copy"): None}
    meta = {
        (1, "pending"): {"file_unique_id": "failed-source"},
        (1, "completed-copy"): {"file_unique_id": "finished-source"},
    }
    records = [
        {"file_unique_id": "failed-source", "status": "failed"},
        {"file_unique_id": "failed-source", "status": "completed", "success": False},
        {"file_unique_id": "failed-source", "quarantined": True},
        {"file_unique_id": "finished-source", "status": "success"},
    ]
    assert yt.find_duplicate_queue_qids(queue, meta, history_records=records, scope="history_only") == [
        (1, "completed-copy")
    ]


def test_find_duplicate_queue_qids_respects_force_dup_and_scope():
    uid_hist = yt.dedup_url_key(PH_OTHER)
    queue = {
        (1, "q_first"): _make_entry("first.mkv", PH_WWW),
        (1, "q_forced_copy"): _make_entry("forced.mkv", PH_MOBILE),
        (1, "q_third_non_forced"): _make_entry("third.mkv", PH_EMBED),
        (1, "q_hist_normal"): _make_entry("hist_normal.mkv", PH_OTHER),
        (1, "q_hist_forced"): _make_entry("hist_forced.mkv", PH_OTHER),
        (1, "q_hist_dup"): _make_entry("hist_dup.mkv", PH_OTHER),
        (1, "q_prot"): _make_entry("prot.mkv", "https://example.com/active.mp4"),
        (1, "q_before_prot"): _make_entry("before_prot.mkv", "https://example.com/active.mp4"),
    }
    meta = {
        (1, "q_forced_copy"): {"force_dup": True},
        (1, "q_hist_forced"): {"force_dup": True, "file_unique_id": uid_hist},
    }
    hist_seen = {uid_hist: {"name": "done.mkv", "ts": 1.0}}
    protected = {(1, "q_prot")}

    # scope="both": prunes non-forced intra-queue dups (q_third_non_forced, q_before_prot)
    # and non-forced history matches (q_hist_normal, q_hist_dup), while keeping force_dup and protected.
    assert yt.find_duplicate_queue_qids(
        queue, meta, hist_seen, (), protected_qids=protected, scope="both"
    ) == [(1, "q_third_non_forced"), (1, "q_hist_normal"), (1, "q_hist_dup"), (1, "q_before_prot")]

    # scope="queue_only": preserves first occurrence of PH_OTHER even though it is in history,
    # while pruning duplicate queued copies (q_hist_dup) and non-forced dups of q_first/q_prot.
    assert yt.find_duplicate_queue_qids(
        queue, meta, hist_seen, (), protected_qids=protected, scope="queue_only"
    ) == [(1, "q_third_non_forced"), (1, "q_hist_dup"), (1, "q_before_prot")]

    # scope="history_only": prunes non-forced history matches only, keeping multiple queued copies
    # not in history (q_first, q_forced_copy, q_third_non_forced, q_before_prot) and forced history copy.
    assert yt.find_duplicate_queue_qids(
        queue, meta, hist_seen, (), protected_qids=protected, scope="history_only"
    ) == [(1, "q_hist_normal"), (1, "q_hist_dup")]

    # Invalid scope safely falls back to "both".
    assert yt.find_duplicate_queue_qids(
        queue, meta, hist_seen, (), protected_qids=protected, scope="bogus"
    ) == [(1, "q_third_non_forced"), (1, "q_hist_normal"), (1, "q_hist_dup"), (1, "q_before_prot")]


@pytest.mark.asyncio
async def test_boot_auto_prune_honors_force_dup_and_configured_scope():
    uid_hist = yt.dedup_url_key(PH_OTHER)
    orig_q = dict(_bot.queue)
    orig_m = dict(_bot.queue_meta)
    orig_b = dict(_bot.batch_queue)
    orig_h = _bot.encode_history
    orig_v = _bot.queue_version
    orig_scope = getattr(_bot, "queue_dedup_scope", "both")

    def _seed():
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.batch_queue.clear()
        _bot.queue.update(
            {
                (1, "h1"): _make_entry("hist_first.mkv", PH_OTHER),
                (1, "h2"): _make_entry("hist_second.mkv", PH_OTHER),
                (1, "p1"): _make_entry("pend_first.mkv", PH_WWW),
                (1, "p2_forced"): _make_entry("pend_forced.mkv", PH_MOBILE),
                (1, "p3"): _make_entry("pend_third.mkv", PH_EMBED),
            }
        )
        _bot.queue_meta.update(
            {
                (1, "p2_forced"): {"force_dup": True},
            }
        )
        _bot.encode_history = {"seen_unique_ids": {uid_hist: {"name": "done.mkv", "ts": 1.0}}}

    try:
        # 1. queue_only: skips history_records_for_dedup(), keeps h1 (history match), prunes h2 and p3, keeps p2_forced.
        _seed()
        _bot.queue_dedup_scope = "queue_only"
        save_mock = AsyncMock(return_value=True)
        hist_mock = AsyncMock()
        with (
            patch.object(db_utils, "save2db_queue_and_batches", save_mock),
            patch("bot.utils.history_utils.history_records_for_dedup", hist_mock),
            patch("bot.utils.queue_utils.get_protected_qids", return_value=set()),
            patch.object(after_mod.conf, "DATABASE_URL", ""),
        ):
            pruned = await after_mod.prune_duplicate_queue_on_boot()
        assert pruned == 2
        assert list(_bot.queue.keys()) == [(1, "h1"), (1, "p1"), (1, "p2_forced")]
        hist_mock.assert_not_called()

        # 2. history_only: prunes h1 and h2 (in history), preserves p1, p2_forced, and p3 (not in history).
        _seed()
        _bot.queue_dedup_scope = "history_only"
        save_mock.reset_mock()
        with (
            patch.object(db_utils, "save2db_queue_and_batches", save_mock),
            patch("bot.utils.history_utils.history_records_for_dedup", return_value=()),
            patch("bot.utils.queue_utils.get_protected_qids", return_value=set()),
            patch.object(after_mod.conf, "DATABASE_URL", ""),
        ):
            pruned = await after_mod.prune_duplicate_queue_on_boot()
        assert pruned == 2
        assert list(_bot.queue.keys()) == [(1, "p1"), (1, "p2_forced"), (1, "p3")]

        # 3. both (and invalid scope fallback): prunes h1, h2, and p3, preserving p1 and p2_forced.
        for bad_or_both in ("both", "invalid_value"):
            _seed()
            _bot.queue_dedup_scope = bad_or_both
            save_mock.reset_mock()
            with (
                patch.object(db_utils, "save2db_queue_and_batches", save_mock),
                patch("bot.utils.history_utils.history_records_for_dedup", return_value=()),
                patch("bot.utils.queue_utils.get_protected_qids", return_value=set()),
                patch.object(after_mod.conf, "DATABASE_URL", ""),
            ):
                pruned = await after_mod.prune_duplicate_queue_on_boot()
            assert pruned == 3
            assert list(_bot.queue.keys()) == [(1, "p1"), (1, "p2_forced")]
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_m)
        _bot.batch_queue.clear()
        _bot.batch_queue.update(orig_b)
        _bot.encode_history = orig_h
        _bot.queue_version = orig_v
        _bot.queue_dedup_scope = orig_scope

