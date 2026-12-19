"""Bundle 4 regression & integration tests covering Track 4A (T6) and Track 4B (T9)."""

from __future__ import annotations

import json
import os
from contextlib import ExitStack
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import (
    autorule_utils,
    backup_utils,
    db_utils,
    os_utils,
    preset_utils,
    queue_utils,
    sheet_utils,
    ui_utils,
)
from bot.utils import caption_template as ct
from bot.utils.bot_utils import Qbit_c
from bot.workers.auto import pipeline, transcode
from bot.workers.handlers import queue as queue_handler
from bot.workers.uploaders import coordinator as coord
from bot.workers.uploaders.upload import Uploader


class _TagBalanceHTMLParser(HTMLParser):
    """Strict HTML tag-nesting verifier for clamped Telegram HTML captions."""

    VOID_TAGS = frozenset({"br", "hr", "img", "wbr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        low = tag.lower()
        if low not in self.VOID_TAGS:
            self.stack.append(low)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if not self.stack:
            self.errors.append(f"Unexpected closing </{low}>")
            return
        if self.stack[-1] != low:
            self.errors.append(f"Mismatched </{low}> (expected </{self.stack[-1]}>)")
            return
        self.stack.pop()

    def assert_balanced(self) -> None:
        assert not self.errors, f"HTML errors: {self.errors}"
        assert not self.stack, f"Unclosed HTML tags: {self.stack}"


def _assert_balanced_html_utf16(text: str, max_utf16: int = 1024) -> None:
    assert ui_utils.utf16_len(text) <= max_utf16
    parser = _TagBalanceHTMLParser()
    parser.feed(text)
    parser.close()
    parser.assert_balanced()


# ======================================================================
# Track 4A (T6): Backup /qexport, /qimport, Pre-Clear Snapshots & Safety
# ======================================================================


async def test_f16_batch_queue_roundtrip_and_replace_pruning(tmp_path, monkeypatch):
    """F16: /qexport & /qimport batch_queue round-trip + replace pruning + atomic save2db_queue_and_batches."""
    save2db_mock = AsyncMock(return_value=True)
    save_atomic_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save2db_mock)
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", save_atomic_mock)

    # Seed a Batch. job in queue + batch_queue
    bqid = (-100700, 11)
    qinfo = Qbit_c(count=2, flist=["ep01.mkv", "ep02.mkv"])
    qinfo.name = "Season.01.Batch"
    qinfo.hash = "deadbeef"
    _bot.queue[bqid] = ["Batch.Season.01", (123456789, MagicMock()), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[bqid] = {"file_unique_id": "UID_BATCH_1"}
    _bot.batch_queue[bqid] = [qinfo, {0: 1, 1: None}]

    payload = await db_utils.export_portable_backup()
    assert len(payload["batch_queue"]) == 1
    assert payload["batch_queue"][0]["name"] == "Season.01.Batch"
    assert payload["batch_queue"][0]["selection"] == {"0": 1, "1": None}

    raw_json = backup_utils.serialize_backup_json(payload)
    parsed = json.loads(raw_json)

    # Clear live state, then restore via merge -> reconstructs Qbit_c & int-keyed selection + save2db('batches')
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()

    summary = await db_utils.import_portable_backup(parsed, mode="merge")
    assert summary["batches_restored"] == 1
    assert bqid in _bot.batch_queue
    restored_qinfo, restored_sel = _bot.batch_queue[bqid]
    assert restored_qinfo.name == "Season.01.Batch"
    assert restored_qinfo.hash == "deadbeef"
    assert restored_qinfo.count == 2
    assert restored_qinfo.file_list == ["ep01.mkv", "ep02.mkv"]
    assert restored_sel == {0: 1, 1: None}
    assert save_atomic_mock.await_count == 1
    assert save2db_mock.await_count == 0

    # Now test replace mode pruning stale batch_queue, job_map_overrides, _job_attempts, and prefetch
    save2db_mock.reset_mock()
    save_atomic_mock.reset_mock()
    stale_qid = (-100700, 99)
    active_qid = (-100700, 1)
    _bot.queue[active_qid] = ["active.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue[stale_qid] = ["stale.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.batch_queue[stale_qid] = [Qbit_c(count=1, flist=["s.mkv"]), {0: 0}]
    _bot.job_map_overrides[stale_qid] = {"audio": [0]}
    _bot.job_map_overrides[f"{stale_qid[0]}:{stale_qid[1]}"] = {"audio": [0]}
    _bot.job_map_overrides[active_qid] = {"audio": [1]}
    transcode._job_attempts[stale_qid] = 2
    transcode._job_attempts[active_qid] = 1
    transcode.einfo.queue_id = active_qid

    cancelled_targets = []
    monkeypatch.setattr(
        "bot.workers.downloaders.dl_helpers.cancel_prefetch",
        lambda target_qid=None, force=False: cancelled_targets.append((target_qid, force)),
    )

    replace_payload = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {"queue_id": [-100700, 55], "queue_id_is_tuple": True, "entry": ["fresh.mkv", [123456789, None], ["", "", ["tg", "None"], None, [True, None]]]},
        ],
    }
    rep_summary = await backup_utils.restore_backup_payload(
        replace_payload,
        mode="replace",
        presets_path=str(tmp_path / "p.json"),
        autorules_path=str(tmp_path / "a.json"),
        settings_path=str(tmp_path / "s.json"),
    )
    assert rep_summary["preserved_active"] is True
    assert stale_qid not in _bot.batch_queue
    assert stale_qid not in _bot.job_map_overrides
    assert f"{stale_qid[0]}:{stale_qid[1]}" not in _bot.job_map_overrides
    assert stale_qid not in transcode._job_attempts
    assert active_qid in _bot.job_map_overrides
    assert active_qid in transcode._job_attempts
    assert any(tq == stale_qid for tq, _ in cancelled_targets)
    assert save_atomic_mock.await_count == 1
    assert save2db_mock.await_count == 0


async def test_f17_validate_rejects_unhashable_failed_job_queue_id_before_merge(tmp_path):
    """F17: Unhashable/invalid list queue_id in failed_jobs is rejected by validate_backup_payload before merge."""
    for bad_fqid in (
        [1, [2]],
        [1, 2, 3],
        [{"nested": 1}],
        [],
    ):
        bad_payload = {
            "schema": backup_utils.BACKUP_SCHEMA_NAME,
            "version": 1,
            "failed_jobs": [
                {
                    "queue_id": bad_fqid,
                    "queue_id_is_tuple": False,
                    "name": "bad.mkv",
                    "reason": "boom",
                    "err_type": "ERROR",
                }
            ],
        }
        ok, err, bundle = backup_utils.validate_backup_payload(bad_payload)
        assert ok is False and err and bundle is None
        with pytest.raises(ValueError):
            await backup_utils.restore_backup_payload(
                bad_payload,
                mode="merge",
                presets_path=str(tmp_path / "p.json"),
                autorules_path=str(tmp_path / "a.json"),
                settings_path=str(tmp_path / "s.json"),
                persist_db=False,
            )

    # Valid 2-element list normalizes to hashable tuple so merge succeeds without TypeError
    _bot.failed_jobs.append({"queue_id": (-100, 1), "name": "prev.mkv"})
    good_payload = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "failed_jobs": [
            {"queue_id": [-100, 2], "queue_id_is_tuple": False, "name": "new.mkv", "reason": "oom", "err_type": "OOM"}
        ],
    }
    ok, err, bundle = backup_utils.validate_backup_payload(good_payload)
    assert ok is True and err is None and bundle is not None
    summary = await backup_utils.restore_backup_payload(
        bundle,
        mode="merge",
        presets_path=str(tmp_path / "p.json"),
        autorules_path=str(tmp_path / "a.json"),
        settings_path=str(tmp_path / "s.json"),
        persist_db=False,
    )
    assert summary["failed_jobs_restored"] == 1
    assert any(item["queue_id"] == (-100, 2) for item in _bot.failed_jobs)


async def test_f56_clear_all_keeps_msg_backups_survive_clean_and_qimport_last(tmp_path, monkeypatch):
    """F56: PRE_CLEAR_BACKUP_DIR outside temp/, /clear all preserves msg, qclean spares backups, /qimport last restores."""
    # Verify relocated default path is outside temp/
    bdir = tmp_path / ".backups"
    monkeypatch.setattr(backup_utils, "PRE_CLEAR_BACKUP_DIR", str(bdir))
    monkeypatch.chdir(tmp_path)

    # Ensure both .backups and temp/backups survive qclean() and cleanup_safe_temp_files()
    (tmp_path / "temp" / "backups").mkdir(parents=True, exist_ok=True)
    kept_temp_bk = tmp_path / "temp" / "backups" / "keep.json"
    kept_temp_bk.write_text("{}", encoding="utf-8")
    stale_temp_file = tmp_path / "temp" / "stale_junk.tmp"
    stale_temp_file.write_text("junk", encoding="utf-8")
    old_mtime = 1000.0
    os.utime(kept_temp_bk, (old_mtime, old_mtime))
    os.utime(stale_temp_file, (old_mtime, old_mtime))

    removed_cnt, _ = os_utils.cleanup_safe_temp_files(max_age_s=60.0)
    assert removed_cnt >= 1
    assert kept_temp_bk.exists()
    assert not stale_temp_file.exists()

    await os_utils.qclean()
    assert kept_temp_bk.exists()

    # Populate queue & run /clear all -y -> keeps confirmation msg
    _bot.paused.append(0)
    _bot.queue[(-400, 1)] = ["ep1.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[(-400, 1)] = {"size_bytes": 1234, "file_unique_id": "UID_CLR_LAST"}

    monkeypatch.setattr(queue_handler, "save2db", AsyncMock())
    monkeypatch.setattr(queue_handler, "clean_batch", AsyncMock())
    confirm_msg = SimpleNamespace(id=777, delete=AsyncMock())
    reply_mock = AsyncMock(return_value=confirm_msg)
    try_delete_mock = AsyncMock()
    monkeypatch.setattr(queue_handler, "reply_message", reply_mock)
    monkeypatch.setattr(queue_handler, "try_delete", try_delete_mock)
    monkeypatch.setattr(queue_handler.asyncio, "sleep", AsyncMock())

    ev = SimpleNamespace(sender_id=123456789, chat_id=-400, reply=AsyncMock())
    await queue_handler.clearqueue(ev, "all -y", None)

    assert len(_bot.queue) == 0
    assert "/qimport last" in reply_mock.await_args.args[1]
    # Event message deleted, confirmation message KEPT
    deleted_targets = [c.args[0] for c in try_delete_mock.await_args_list]
    assert ev in deleted_targets
    assert confirm_msg not in deleted_targets

    # /qimport list shows the saved snapshot
    reply_mock.reset_mock()
    ev_list = SimpleNamespace(sender_id=123456789, chat_id=-400, is_reply=False)
    await queue_handler.qimport_cmd(ev_list, "list", None)
    assert "Available Pre-Clear Snapshots" in reply_mock.await_args.args[1]

    # /qimport last restores the snapshot
    reply_mock.reset_mock()
    monkeypatch.setattr(db_utils, "save2db", AsyncMock())
    ev_last = SimpleNamespace(sender_id=123456789, chat_id=-400, is_reply=False)
    await queue_handler.qimport_cmd(ev_last, "last", None)
    assert (-400, 1) in _bot.queue
    assert _bot.queue[(-400, 1)][0] == "ep1.mkv"
    assert "Backup Import Complete" in reply_mock.await_args.args[1]


async def test_f57_qimport_checks_telethon_document_size_limit(monkeypatch):
    """F57: qimport_cmd enforces _MAX_QIMPORT_BYTES against Telethon Document.size."""
    reply_mock = AsyncMock()
    monkeypatch.setattr(queue_handler, "reply_message", reply_mock)

    class _TeleDoc:
        size = queue_handler._MAX_QIMPORT_BYTES + 1024
        file_name = "huge_backup.json"

    rep_ev = SimpleNamespace(id=501, document=_TeleDoc())
    fake_cli = SimpleNamespace(
        get_messages=AsyncMock(side_effect=AssertionError("Should not fetch Pyrogram when Telethon .size rejects"))
    )
    ev = SimpleNamespace(
        sender_id=123456789,
        chat_id=-500,
        id=11,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=rep_ev),
    )
    await queue_handler.qimport_cmd(ev, "merge", fake_cli)
    assert "exceeds 25 MiB" in reply_mock.await_args.args[1]


async def test_f58_force_dup_composite_qid_roundtrip_vs_normal_uid_dedup(tmp_path, monkeypatch):
    """F58: force_dup composite qid survives export->import roundtrip while normal duplicate UID is skipped."""
    monkeypatch.setattr(queue_handler, "save2db", AsyncMock())
    monkeypatch.setattr(queue_handler, "user_is_allowed", lambda uid: True)
    monkeypatch.setattr(queue_handler, "get_var", lambda k: True)
    monkeypatch.setattr(queue_handler, "add_multi", AsyncMock())
    monkeypatch.setattr(db_utils, "save2db", AsyncMock())

    msg = SimpleNamespace(
        id=808,
        chat=SimpleNamespace(id=-100808),
        from_user=SimpleNamespace(id=123456789),
        video=SimpleNamespace(
            file_name="Same_Ep01.mkv",
            file_unique_id="UID_SHARED_DUP",
            file_size=50_000_000,
            duration=1200,
            height=1080,
        ),
        document=None,
        reply=AsyncMock(),
    )
    assert await queue_handler.pencode(msg, sender_id=123456789) is True
    assert await queue_handler.pencode(msg, sender_id=123456789, force_dup=True) is True
    assert len(_bot.queue) == 2

    composite_qids = [k for k in _bot.queue if isinstance(k[1], str) and k[1].startswith("808_")]
    assert len(composite_qids) == 1
    comp_qid = composite_qids[0]
    assert _bot.queue_meta[comp_qid].get("force_dup") is True

    # Export and re-import into a queue that already has the original item + an extra non-force_dup duplicate UID
    payload = await db_utils.export_portable_backup()
    payload["queue"].append(
        {
            "queue_id": [-100808, 999],
            "queue_id_is_tuple": True,
            "entry": ["Normal_Dup.mkv", [123456789, None], ["", "", ["tg", "None"], None, [True, None]]],
        }
    )
    payload["queue_meta"].append(
        {
            "queue_id": [-100808, 999],
            "queue_id_is_tuple": True,
            "meta": {"file_unique_id": "UID_SHARED_DUP"},
        }
    )

    _bot.queue.clear()
    _bot.queue_meta.clear()
    queue_handler.sync_active_queue_uids()

    summary = await backup_utils.restore_backup_payload(
        payload,
        mode="merge",
        presets_path=str(tmp_path / "p.json"),
        autorules_path=str(tmp_path / "a.json"),
        settings_path=str(tmp_path / "s.json"),
        persist_db=False,
    )
    assert (-100808, 808) in _bot.queue
    assert comp_qid in _bot.queue
    assert (-100808, 999) not in _bot.queue
    assert summary["queue_added"] == 2
    assert summary["queue_skipped_uid"] == 1


async def test_u6_persist_db_false_suppresses_mirrors_and_live_msg_not_deepcopied(tmp_path, monkeypatch):
    """U6: export_portable_backup avoids deepcopy on live Message handles and persist_db=False suppresses Mongo mirrors."""

    class _UnpicklableLiveMsg:
        def __deepcopy__(self, memo):
            raise RuntimeError("Live Message cannot be deepcopied")

    _bot.queue[(-100900, 1)] = ["live_handle.mkv", (123456789, _UnpicklableLiveMsg()), ("", "", ("tg", "None"), None, (True, None))]
    payload = await db_utils.export_portable_backup()
    assert payload["queue"][0]["entry"][1] == [123456789, None]

    # Point default stores to tmp_path so mirror gating is exercised on default-path branch too
    ar_default = str(tmp_path / ".autorules.json")
    pre_default = str(tmp_path / ".presets.json")
    set_default = str(tmp_path / ".settings.json")
    monkeypatch.setattr(autorule_utils, "AUTORULES_FILE", ar_default)
    monkeypatch.setattr(backup_utils, "AUTORULES_FILE", ar_default)
    monkeypatch.setattr(preset_utils, "PRESETS_FILE", pre_default)

    mirror_calls = []
    save2db_mock = AsyncMock()
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda data, key: mirror_calls.append((key, data)))
    monkeypatch.setattr(db_utils, "save2db", save2db_mock)

    autorule_utils.save_autorules(
        [{"matchers": {"re": ["1080p"]}, "actions": {"spoiler": True}}],
        mirror=False,
    )
    assert mirror_calls == []

    restore_in = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "presets": {"presets": {"u6_pre": {"command": 'ffmpeg -i "{}" -c:v libx265 "{}" -y'}}, "deleted_builtins": []},
        "autorules": [{"matchers": {"re": ["x265"]}, "actions": {"preset": "u6_pre"}}],
        "settings": {"quiet_mode": True},
    }
    await backup_utils.restore_backup_payload(
        restore_in,
        mode="replace",
        presets_path=pre_default,
        autorules_path=ar_default,
        settings_path=set_default,
        persist_db=False,
    )
    assert mirror_calls == []
    assert save2db_mock.await_count == 0


# ======================================================================
# Track 4B (T9): Automation, Captions, HTML Clamping & Uploader parse_mode
# ======================================================================


def test_f18_parse_autorule_spec_regex_equals_with_parens_and_colons():
    """F18: parse_autorule_spec handles `re=(?:foo|bar)` without splitting on internal `:`."""
    rule = autorule_utils.parse_autorule_spec("re=(?:foo|bar) -> spoiler=on")
    assert rule["matchers"]["re"] == ["(?:foo|bar)"]
    assert rule["actions"] == {"spoiler": True}

    rule2 = autorule_utils.parse_autorule_spec("regex=(?:a:b|c:d) -> pri=high")
    assert rule2["matchers"]["re"] == ["(?:a:b|c:d)"]
    assert rule2["actions"] == {"pri": "high"}


def test_f19_clean_filename_preserves_sword_art_online():
    """F19: clean_filename preserves English TLD-homonym words like `.Online`, `.Club`, `.Site`, `.Info`, `.VIP`."""
    assert ct.clean_filename("Sword.Art.Online - 01.mkv") == "Sword Art Online - 01.mkv"
    assert ct.clean_filename("01 - Sword.Art.Online.mkv") == "01 - Sword Art Online.mkv"
    assert ct.clean_filename("My.Club.Story.2024.mkv") == "My Club Story 2024.mkv"
    # Explicit URLs still stripped cleanly
    assert ct.clean_filename("www.Sword.Art.Online - 01.mkv") == "01.mkv"


def test_f54_caption_omission_cleanup_in_brackets_and_parens():
    """F54: Bracket/paren-anchored omission cleanup drops dangling separators cleanly."""
    tmpl = "[{?res}{res}{/res} | {?vcodec}{vcodec}{/vcodec}]\n({?res}{res}{/res} · {?vcodec}{vcodec}{/vcodec})"
    assert ct.render_caption_template(tmpl, {"res": "1080p", "vcodec": ""}) == "[1080p]\n(1080p)"
    assert ct.render_caption_template(tmpl, {"res": "", "vcodec": "HEVC"}) == "[HEVC]\n(HEVC)"
    assert ct.render_caption_template(tmpl, {"res": "", "vcodec": ""}) == ""


def test_f20_html_capfmt_escaping_clamping_and_sheet_caption_balance():
    """F20/U4: HTML /capfmt escapes token values while balancing clamped HTML tags <= 1024 UTF-16 units."""
    tmpl = (
        "<b>{title}</b>\n"
        "<i><code>{clean_name}</code></i>\n"
        '<a href="https://example.com">Info</a> {?res}· {res}{/res}'
    )
    rendered = ct.render_caption_template(
        tmpl,
        {
            "title": "Fate <Stay> & Night 🎬" * 40,
            "clean_name": "Ep 01 <1080p> & Subs",
            "res": "1080p",
        },
        max_utf16=220,
    )
    assert "&lt;Stay&gt; &amp; Night" in rendered
    assert "<b>" in rendered and "</b>" in rendered
    _assert_balanced_html_utf16(rendered, max_utf16=220)

    # Also test ui_utils.clamp_telegram_caption directly on nested tags, entities, and astral emojis
    nested_html = (
        "<blockquote><b>Header &amp; Title</b>\n"
        "<i><code>" + ("🔥A&amp;B" * 300) + "</code></i></blockquote>"
    )
    clamped = ui_utils.clamp_telegram_caption(nested_html, 1024, parse_mode="html")
    assert clamped is not None
    assert clamped.endswith("…</code></i></blockquote>")
    _assert_balanced_html_utf16(clamped, max_utf16=1024)

    # format_sheet_caption with extreme filename & special HTML chars stays <= 1024 UTF-16 and balanced
    opts = sheet_utils.SheetOptions(rows=3, cols=3)
    meta = {"width": 1920, "height": 1080, "vcodec": "hevc", "duration": 1440.0, "size_bytes": 500_000_000}
    long_name = ("<Anime & Film 🎞>_" * 80) + ".mkv"
    sheet_cap = sheet_utils.format_sheet_caption(long_name, opts, meta)
    assert "&lt;Anime &amp; Film" in sheet_cap
    _assert_balanced_html_utf16(sheet_cap, max_utf16=1024)


async def test_u4_uploader_passes_explicit_parse_mode_and_preserves_legacy_none(tmp_path):
    """U4: Uploader forwards explicit parse_mode (HTML/DISABLED) and omits parse_mode when None."""
    from bot.utils.tg_gate import normalize_parse_mode

    f = tmp_path / "out.mkv"
    f.write_bytes(b"DATA")

    for pm, expect_kw in (
        ("html", {"parse_mode": normalize_parse_mode("html", is_pyrogram=True)}),
        ("disabled", {"parse_mode": normalize_parse_mode("disabled", is_pyrogram=True)}),
        (None, None),
    ):
        msg_doc = MagicMock()
        msg_doc.reply_document = AsyncMock(return_value=SimpleNamespace(id=101))
        up_doc = Uploader(sender=123456789, _id="u4:doc")
        with patch("bot.workers.uploaders.upload.conf.UAV", False), \
             patch("bot.workers.uploaders.upload.file_exists", return_value=False), \
             patch("bot.workers.uploaders.upload.prepare_thumbnail", AsyncMock(return_value=None)), \
             patch("bot.workers.uploaders.upload.edit_message", AsyncMock()), \
             patch("bot.workers.uploaders.upload.code"), \
             patch("bot.workers.uploaders.upload.decode"):
            res = await up_doc.start(123456789, str(f), MagicMock(), None, "<b>Hi_1</b>", msg_doc, parse_mode=pm)
        assert res is not None
        kw = msg_doc.reply_document.await_args.kwargs
        if expect_kw is None:
            assert "parse_mode" not in kw
        else:
            assert kw["parse_mode"] == expect_kw["parse_mode"]

        msg_vid = MagicMock()
        msg_vid.reply_video = AsyncMock(return_value=SimpleNamespace(id=102))
        up_vid = Uploader(sender=123456789, _id="u4:vid")
        with patch("bot.workers.uploaders.upload.conf.UAV", True), \
             patch("bot.workers.uploaders.upload.file_exists", return_value=False), \
             patch("bot.workers.uploaders.upload.get_video_metadata", AsyncMock(return_value=(10, 1280, 720))), \
             patch("bot.workers.uploaders.upload.prepare_thumbnail", AsyncMock(return_value=None)), \
             patch("bot.workers.uploaders.upload.edit_message", AsyncMock()), \
             patch("bot.workers.uploaders.upload.code"), \
             patch("bot.workers.uploaders.upload.decode"):
            res_v = await up_vid.start(123456789, str(f), MagicMock(), None, "<b>Hi_1</b>", msg_vid, parse_mode=pm)
        assert res_v is not None
        vkw = msg_vid.reply_video.await_args.kwargs
        if expect_kw is None:
            assert "parse_mode" not in vkw
        else:
            assert vkw["parse_mode"] == expect_kw["parse_mode"]


async def test_f21_part_tag_case_insensitive_split_uploads_serial_and_stage3(tmp_path, monkeypatch):
    """F21 + U4: {PART_TAG} / {?PART_TAG} renders per-part and threads caption_parse_mode in serial & Stage 3."""
    tmpl = "<b>{title}</b>\n{?PART_TAG}{PART_TAG}{/PART_TAG}"
    assert ct.template_has_part_tag(tmpl) is True

    out_file = tmp_path / "split_movie.mkv"
    out_file.write_bytes(b"\x00" * 512)
    p1 = tmp_path / "p1.mkv"
    p2 = tmp_path / "p2.mkv"
    p1.write_bytes(b"1")
    p2.write_bytes(b"2")

    from bot.utils import sample_utils

    monkeypatch.setattr(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 100)
    monkeypatch.setattr(sample_utils, "split_file_for_telegram_limit", AsyncMock(return_value=[str(p1), str(p2)]))

    calls = []

    class _RecordingTGUploader:
        def __init__(self, sender_id, enc_id):
            self.is_cancelled = False
            self.upload_error = None
            self.part_label = None

        async def start(self, chat_id, path, reply_msg, thumb, caption, message, **kw):
            calls.append((caption, kw.get("parse_mode")))
            return SimpleNamespace(id=len(calls))

    monkeypatch.setattr(coord, "TelegramUploader", _RecordingTGUploader)

    cap_ctx = {"title": "A & B", "part_tag": ""}
    res = await coord.upload_to_all(
        filepath=str(out_file),
        chat_id=1,
        reply_msg=None,
        thumb="",
        caption="<b>A &amp; B</b>",
        message=None,
        sender_id=1,
        _id="f21:serial",
        targets=["telegram"],
        caption_template=tmpl,
        caption_context=cap_ctx,
        caption_parse_mode="html",
    )
    assert res.telegram is not None and res.telegram.success is True
    assert calls == [
        ("<b>A &amp; B</b>\n[Part 1/2]", "html"),
        ("<b>A &amp; B</b>\n[Part 2/2]", "html"),
    ]

    # Stage 3 UploadPipelineManager forwarding
    captured_up_calls = []

    async def _fake_upload_to_all(**kw):
        captured_up_calls.append(kw)
        return coord.UploadStageResult(
            telegram=coord.UploadResult(destination="telegram", success=True, state="DONE", message=SimpleNamespace(id=1))
        )

    monkeypatch.setattr(transcode, "upload_to_all", _fake_upload_to_all)
    monkeypatch.setattr(transcode, "forward_", AsyncMock())
    monkeypatch.setattr(transcode, "info", AsyncMock(return_value=None))
    monkeypatch.setattr(transcode, "save2db", AsyncMock())
    monkeypatch.setattr(transcode, "skip", MagicMock())
    monkeypatch.setattr(transcode, "mark_file_as_done", MagicMock())
    monkeypatch.setattr(transcode, "s_remove", MagicMock())
    monkeypatch.setattr("bot.utils.journal_utils.record_checkpoint", MagicMock())
    monkeypatch.setattr("bot.utils.journal_utils.clear_checkpoint", MagicMock())

    ctx = pipeline.UploadJobContext(
        queue_id=(1, 77),
        chat_id=1,
        target_chat_id=1,
        target_c_id=1,
        enc_id="1:77",
        name="A_&_B.mkv",
        fname=out_file.name,
        out=str(out_file),
        caption="A & B",
        caption_template="🎬 {title}{?PART_TAG} {PART_TAG}{/PART_TAG}",
        caption_context={"title": "A & B", "part_tag": ""},
        caption_parse_mode="disabled",
    )
    mgr = pipeline.UploadPipelineManager()
    await mgr._process_job(ctx)

    assert len(captured_up_calls) == 1
    assert captured_up_calls[0]["caption_template"] == "🎬 {title}{?PART_TAG} {PART_TAG}{/PART_TAG}"
    assert captured_up_calls[0]["caption_parse_mode"] == "disabled"
    assert captured_up_calls[0]["caption_context"]["title"] == "A & B"


async def test_f22_qm_setp_and_qbulk_explicit_fields_precedence(tmp_path, monkeypatch):
    """F22: qm_setp_ and /qbulk record explicit_fields so post-probe autorules cannot override them."""
    autorule_utils.add_autorule("height>=1080 -> preset=svtav1 target=tg2g pri=low autocrop=on")

    # 1. qm_setp_ sets preset & reset '-' and marks 'preset' explicit (index 0 is active, index 1 is pending)
    qid_active = (123456789, 1)
    qid1 = (123456789, 10)
    _bot.queue[qid_active] = ["active.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue[qid1] = ["ep1.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[qid1] = {"source_chat_id": 123456789}
    transcode.einfo.queue_id = qid_active

    monkeypatch.setattr("bot.utils.db_utils.save2db", AsyncMock())
    monkeypatch.setattr("bot.utils.msg_utils.edit_message", AsyncMock())
    monkeypatch.setattr(queue_utils, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(queue_utils, "user_is_allowed", lambda uid: True)
    monkeypatch.setattr(queue_utils, "render_queue_item_actions", lambda *a, **kw: ("html", []))

    tok = queue_utils.register_qm_key(qid1)
    q_set = SimpleNamespace(
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(id=50, chat=SimpleNamespace(id=123456789)),
        data=f"qm_setp_{tok}_1_anime10",
        answer=AsyncMock(),
    )
    await queue_utils.handle_queue_manage_callback(None, q_set)
    assert _bot.queue_meta[qid1]["preset"] == "anime10"
    assert "preset" in _bot.queue_meta[qid1]["explicit_fields"]

    # Resetting to Default '-' keeps 'preset' in explicit_fields
    tok2 = queue_utils.register_qm_key(qid1)
    q_reset = SimpleNamespace(
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(id=50, chat=SimpleNamespace(id=123456789)),
        data=f"qm_setp_{tok2}_1_-",
        answer=AsyncMock(),
    )
    await queue_utils.handle_queue_manage_callback(None, q_reset)
    assert "preset" not in _bot.queue_meta[qid1]
    assert "preset" in _bot.queue_meta[qid1]["explicit_fields"]

    dl_file = tmp_path / "ep1.mkv"
    dl_file.write_bytes(b"\x00" * 100)
    applied1, _, _, qm1 = await transcode._evaluate_post_probe_autorules(
        qid1,
        chat_id=123456789,
        name="ep1.mkv",
        dl=str(dl_file),
        src_meta={"width": 1920, "height": 1080, "duration": 1400.0},
        input_duration=1400.0,
    )
    assert "preset" not in applied1
    assert "preset" not in qm1

    # 2. /qbulk preset/target/pri records explicit_fields
    qid2 = (123456789, 20)
    _bot.queue[qid2] = ["ep2.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[qid2] = {"source_chat_id": 123456789}

    monkeypatch.setattr(queue_handler, "save2db", AsyncMock())
    monkeypatch.setattr(preset_utils, "get_preset", lambda name: {"name": "fast720", "command": 'ffmpeg -i "{}" -c:v libx264 "{}" -y'} if name == "fast720" else None)

    ok_p, _, cnt_p = await queue_handler._execute_bulk_queue_action("preset", "ep2", action_arg="fast720", actor_id=123456789)
    ok_t, _, cnt_t = await queue_handler._execute_bulk_queue_action("target", "ep2", action_arg="500M", actor_id=123456789)
    ok_r, _, cnt_r = await queue_handler._execute_bulk_queue_action("pri", "ep2", action_arg="high", actor_id=123456789)
    assert (ok_p, ok_t, ok_r) == (True, True, True)
    assert (cnt_p, cnt_t, cnt_r) == (1, 1, 1)
    assert set(_bot.queue_meta[qid2]["explicit_fields"]) >= {"preset", "target", "pri"}

    applied2, _, _, qm2 = await transcode._evaluate_post_probe_autorules(
        qid2,
        chat_id=123456789,
        name="ep2.mkv",
        dl=str(dl_file),
        src_meta={"width": 1920, "height": 1080, "duration": 1400.0},
        input_duration=1400.0,
    )
    assert "preset" not in applied2
    assert "target" not in applied2
    assert "pri" not in applied2
    assert applied2["autocrop"] is True
    assert qm2["preset"] == "fast720"


async def test_f22_f55_u4_transcode_post_probe_parse_refresh_and_channel_tag_preserved(tmp_path, monkeypatch):
    """F22 + F55 + U4: Post-probe preset switch refreshes parse() codec metadata, clean_filename never strips parse() [@MyChannel], and caption_parse_mode threads cleanly."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir(exist_ok=True)
    (tmp_path / "encode").mkdir(exist_ok=True)
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx264 {}\n", encoding="utf-8")

    autorule_utils.add_autorule("height>=1080 -> preset=hevc10")
    monkeypatch.setattr(
        transcode,
        "resolve_job_preset_command",
        lambda qid: ("hevc10", 'ffmpeg -i "{}" -c:v libx265 -crf 24 "{}" -y')
        if "hevc10" in (_bot.queue_meta.get(qid) or {}).get("preset", "")
        else (None, None),
    )

    _bot.clean_filename_enabled = True
    _bot.caption_template = "<b>{title}</b>\n{?part_tag}{PART_TAG}{/part_tag}"
    qid = (-100999, 55)
    raw_name = "www.Site.com - Sword.Art.Online - 01 [@SourceTag].mkv"
    src_msg = MagicMock(id=55, media=True, empty=False)
    _bot.queue[qid] = [raw_name, (123456789, src_msg), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[qid] = {"source_chat_id": -100999, "file_unique_id": "UID_F22_F55"}

    dl_file = tmp_path / "downloads" / "dl.mkv"
    dl_file.write_bytes(b"\x00" * 1024)
    out_x264 = tmp_path / "encode" / "Sword Art Online - 01 [x264] [@MyChannel].mkv"
    out_hevc = tmp_path / "encode" / "Sword Art Online - 01 [HEVC] [@MyChannel].mkv"

    parse_calls = []

    async def _fake_parse(parse_name, d_fname, d_ext, **kw):
        cmd_ov = kw.get("cmd_override")
        parse_calls.append((parse_name, cmd_ov))
        if cmd_ov and "libx265" in cmd_ov:
            return out_hevc.name, "Sword Art Online S01E01 [HEVC]"
        return out_x264.name, "Sword Art Online S01E01 [x264]"

    class _FakeDownloader:
        def __init__(self, *a, **kw):
            self.is_cancelled = False
            self.download_error = None
            self.uri = None
            self.file_name = raw_name
            self.path = str(dl_file)
            self.dl_info = False

        async def start(self, *a, **kw):
            return str(dl_file)

        def un_register(self, *a, **kw):
            return None

        async def clean_download(self):
            return None

    class _FakeEncoder:
        def __init__(self, *a, **kw):
            self.is_cancelled = False
            self.enc_error = None
            self.process = SimpleNamespace(returncode=0)
            self._killed_by_watchdog = False
            self._stall_action = None
            self._progress_state = None
            self._oom_fallback_used = False

        def get_stderr_text(self) -> str:
            return ""

        async def start(self, *a, **kw):
            out_hevc.write_bytes(b"ENCODED_HEVC" * 32)

        async def await_completion(self):
            return b"", b""

        async def callback(self, *a, **kw):
            return None

    def _safe_join(base, fn):
        if base == "downloads":
            return str(dl_file)
        return str(tmp_path / "encode" / fn)

    upload_kwargs = {}

    async def _fake_upload_to_all(**kw):
        upload_kwargs.update(kw)
        return coord.UploadStageResult(
            telegram=coord.UploadResult(
                destination="telegram",
                success=True,
                state="DONE",
                message=SimpleNamespace(id=999, reply=AsyncMock()),
            )
        )

    another_cmds = []

    async def _fake_another(nani, title, epi, sn, metadata_name, dl, **kw):
        another_cmds.append((nani, metadata_name))
        return nani, None, None

    monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)
    m_msg_p = MagicMock(id=8802, chat=SimpleNamespace(id=-100999), reply=AsyncMock())
    with ExitStack() as stack:
        for p in (
            patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
            patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
            patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=m_msg_p)),
            patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock()),
            patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
            patch.object(transcode, "edit_message", AsyncMock()),
            patch.object(transcode, "reply_message", AsyncMock()),
            patch.object(transcode, "downloader", _FakeDownloader),
            patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
            patch.object(transcode, "parse", _fake_parse),
            patch.object(transcode, "safe_join_under", side_effect=_safe_join),
            patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Sword Art Online", "01", "1", None))),
            patch.object(transcode, "another", _fake_another),
            patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "get_file_duration", AsyncMock(return_value=1400.0)),
            patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "probe_media_details", AsyncMock(return_value={"width": 1920, "height": 1080, "duration": 1400.0})),
            patch.object(transcode, "probe_media_profile", AsyncMock(return_value=None), create=True),
            patch.object(transcode, "encoder", _FakeEncoder),
            patch.object(transcode, "file_exists", side_effect=lambda p: bool(p) and p != transcode.mux_file and os.path.exists(p)),
            patch.object(transcode, "upload_to_all", _fake_upload_to_all),
            patch.object(transcode, "forward_", AsyncMock()),
            patch.object(transcode, "info", AsyncMock(return_value=None)),
            patch.object(transcode, "save2db", AsyncMock()),
            patch.object(transcode, "s_remove", MagicMock()),
            patch.object(transcode.asyncio, "sleep", AsyncMock()),
        ):
            stack.enter_context(p)
        await transcode.thing()

    # F55: clean_filename ran on raw input name (stripping www.Site.com and [@SourceTag] while keeping Sword Art Online),
    # and parse() was NOT re-cleaned so [@MyChannel] survived in output path!
    assert len(parse_calls) == 2
    assert parse_calls[0][0] == "Sword Art Online - 01.mkv"
    assert parse_calls[1][0] == "Sword Art Online - 01.mkv"
    assert parse_calls[1][1] is not None and "libx265" in parse_calls[1][1]
    # F22: another() received refreshed metadata_name with [HEVC]
    assert another_cmds[-1][1] == "Sword Art Online S01E01 [HEVC]"
    assert "[@MyChannel]" in upload_kwargs["filepath"]
    assert "[HEVC]" in upload_kwargs["filepath"]
    # F21 + U4: {PART_TAG} detected and html parse_mode threaded
    assert upload_kwargs["caption_parse_mode"] == "html"
    assert upload_kwargs["caption_template"] == "<b>{title}</b>\n{?part_tag}{PART_TAG}{/part_tag}"
