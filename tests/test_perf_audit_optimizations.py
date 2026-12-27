"""Unit and regression tests for End-to-End Performance & Quality Audit optimizations."""

from __future__ import annotations

import asyncio
import os
import pickle
import shlex
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import (
    ani_utils,
    db_utils,
    msg_utils,
    os_utils,
    preset_utils,
    sample_utils,
    screenshot_utils,
    video_filters,
)
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import transcode as transcode_mod
from bot.workers.encoders import encode as encode_mod
from bot.workers.uploaders import coordinator as coord_mod
from bot.workers.uploaders import gallery as gallery_mod

USER_FFMPEG_TEMPLATE = (
    'ffmpeg -i "{}" -c:v libx265 -preset fast -crf 28 -pix_fmt yuv420p '
    '-x265-params "pools=2:frame-threads=1:rc-lookahead=15:aq-mode=3:no-sao=1:deblock=-1,-1" '
    '-vf "scale=-2:\'min(720,ih)\'" -map 0:v:0 -map 0:a? -map 0:s? '
    '-c:a libopus -b:a 96k -ac 2 -c:s copy "{}"'
)


def test_apply_cgroup_tune_filter_threads_x265_pools_and_user_template():
    # 1. User's primary command gets -filter_threads bounded and preserves pools=2 & frame-threads=1
    cmd_user = USER_FFMPEG_TEMPLATE.format("in.mkv", "out.mkv")
    tuned_user, note_user = encode_mod.apply_cgroup_tune(
        cmd_user,
        src_width=1920,
        src_height=1080,
        cgroup_mem_bytes=4 * 1024**3,
        cgroup_vcpus=2.0,
    )
    toks_user = shlex.split(tuned_user, posix=True)
    assert toks_user.count("-threads") == 1 and toks_user[toks_user.index("-threads") + 1] == "2"
    assert toks_user[toks_user.index("-filter_threads") + 1] == "2"
    x265_user = toks_user[toks_user.index("-x265-params") + 1]
    assert "pools=2" in x265_user and "frame-threads=1" in x265_user
    assert note_user and "filter_threads=2" in note_user

    # 2. libx265 WITHOUT -x265-params still gets pools=<vcpus> even on 8 GiB / 1080p
    cmd_no_x265 = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-vf", "scale=-2:720", "out.mkv"]
    tuned_8g, note_8g = encode_mod.apply_cgroup_tune(
        cmd_no_x265,
        src_width=1920,
        src_height=1080,
        cgroup_mem_bytes=8 * 1024**3,
        cgroup_vcpus=3.0,
    )
    assert tuned_8g[tuned_8g.index("-filter_threads") + 1] == "2"
    assert "pools=3" in tuned_8g[tuned_8g.index("-x265-params") + 1]
    assert note_8g and "x265:pools=3" in note_8g

    # 3. Tuned opt-in preset commands inject pools=<vcpus> + filter_threads without overriding frame-threads=2
    for pname in ("hevc720_fast", "hevc720_10bit"):
        raw_p = preset_utils.BUILTIN_PRESETS[pname]["command"].format("in.mkv", "out.mkv")
        tuned_p, _ = encode_mod.apply_cgroup_tune(
            raw_p,
            src_width=1920,
            src_height=1080,
            cgroup_mem_bytes=8 * 1024**3,
            cgroup_vcpus=2.0,
        )
        tp = shlex.split(tuned_p, posix=True)
        assert tp[tp.index("-filter_threads") + 1] == "2"
        xp = tp[tp.index("-x265-params") + 1]
        assert "pools=2" in xp and "frame-threads=2" in xp and "rskip=2" in xp

        # inject_vf_filter(..., before_scale=True) places crop BEFORE scale=...:flags=lanczos cleanly
        cropped = video_filters.inject_vf_filter(raw_p, "crop=1920:800:0:140", before_scale=True)
        ct = shlex.split(cropped, posix=True)
        vf_val = ct[ct.index("-vf") + 1]
        assert vf_val.startswith("crop=1920:800:0:140,scale=")
        assert "flags=lanczos" in vf_val

    # 4. Oversized -filter_threads / missing -filter_complex_threads are bounded too
    cmd_fc = [
        "ffmpeg", "-i", "in.mkv", "-filter_threads", "16",
        "-filter_complex", "[0:v]scale=1280:-2[v]", "-map", "[v]", "-c:v", "libx265", "out.mkv",
    ]
    tuned_fc, _ = encode_mod.apply_cgroup_tune(
        cmd_fc,
        src_height=1080,
        cgroup_mem_bytes=8 * 1024**3,
        cgroup_vcpus=2.0,
    )
    assert tuned_fc[tuned_fc.index("-filter_threads") + 1] == "2"
    assert tuned_fc[tuned_fc.index("-filter_complex_threads") + 1] == "2"


@pytest.mark.asyncio
async def test_another_skips_pos_in_stm_when_auto_disposition_absent():
    with patch.object(transcode_mod, "pos_in_stm", AsyncMock(return_value=(1, 0))) as m_pos:
        out_cmd = await transcode_mod.another(
            USER_FFMPEG_TEMPLATE,
            "Sample Show",
            "01",
            "1",
            "Sample Show S01E01",
            "downloads/in.mkv",
        )
    m_pos.assert_not_awaited()
    assert out_cmd == USER_FFMPEG_TEMPLATE

    tmpl_auto = USER_FFMPEG_TEMPLATE.replace(
        "-c:a libopus", "-disposition:a auto -c:a libopus"
    ).replace("-c:s copy", "-disposition:s auto -c:s copy")
    with patch.object(transcode_mod, "pos_in_stm", AsyncMock(return_value=(1, 0))) as m_pos2:
        out_auto = await transcode_mod.another(
            tmpl_auto,
            "Sample Show",
            "01",
            "1",
            "Sample Show S01E01",
            "downloads/in.mkv",
        )
    m_pos2.assert_awaited_once_with("downloads/in.mkv")
    assert "-disposition:a 0 -disposition:a:1 default" in out_auto
    assert "-disposition:s 0 -disposition:s:0 default" in out_auto


@pytest.mark.asyncio
async def test_copy_gallery_to_log_single_rpc_and_fallback():
    msgs = [
        SimpleNamespace(id=100 + i, chat=SimpleNamespace(id=-100111), copy=AsyncMock())
        for i in range(10)
    ]

    copy_mg = AsyncMock(return_value=msgs)
    with patch.object(gallery_mod.pyro, "copy_media_group", copy_mg, create=True):
        ok = await gallery_mod.copy_gallery_to_log(msgs, -100999)
    assert ok is True
    copy_mg.assert_awaited_once()
    assert copy_mg.await_args.args == (-100999,)
    assert copy_mg.await_args.kwargs["from_chat_id"] == -100111
    assert copy_mg.await_args.kwargs["message_id"] == 100
    for m in msgs:
        m.copy.assert_not_awaited()

    # Fallback to single copies if copy_media_group fails
    with patch.object(gallery_mod.pyro, "copy_media_group", AsyncMock(side_effect=RuntimeError("unsupported")), create=True):
        ok_fb = await gallery_mod.copy_gallery_to_log(msgs, -100999)
    assert ok_fb is True
    assert all(m.copy.await_count == 1 and m.copy.await_args.args == (-100999,) for m in msgs)


@pytest.mark.asyncio
async def test_report_encode_status_has_no_unconditional_sleeps():
    proc = SimpleNamespace(returncode=0)
    msg = MagicMock(chat_id=-1001, id=10)
    msg.edit = AsyncMock(return_value=msg)
    log_msg = MagicMock(chat_id=-1002, id=20)
    log_msg.edit = AsyncMock(return_value=log_msg)

    with (
        patch.object(msg_utils, "edit_message", AsyncMock()) as m_edit,
        patch.object(msg_utils.asyncio, "sleep", AsyncMock()) as m_sleep,
    ):
        await msg_utils.report_encode_status(
            proc,
            _id="job_1",
            stderr=b"",
            msg=msg,
            user=123,
            file="clip.mkv",
            _is="Encoding",
            log_msg=log_msg,
        )

    assert m_edit.await_count == 2
    m_sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_disk_guard_fast_skips_folder_walk_and_handles_strict_mocks():
    with patch.object(os_utils, "_dir_size_bytes", side_effect=AssertionError("must not walk")):
        d = os_utils.get_disk_guard_status(min_free_gb=0.1, include_folders=False)
        assert d["folders"] == {}
        assert d["free_gb"] > 0.0

        d_fast = await os_utils.check_disk_guard_fast(os_utils.get_disk_guard_status, min_free_gb=0.1)
        assert d_fast["folders"] == {}

    def _strict_mock(*, min_free_gb=2.0):
        return {"ok": True, "free_gb": 10.0, "min_free_gb": min_free_gb}

    d_mock = await os_utils.check_disk_guard_fast(_strict_mock, min_free_gb=3.5)
    assert d_mock == {"ok": True, "free_gb": 10.0, "min_free_gb": 3.5}


@pytest.mark.asyncio
async def test_helper_ffmpeg_cgroup_threads_and_sample_atomic_move(tmp_path):
    orig_enc = dict(encode_mod._ACTIVE_ENCODERS)
    try:
        encode_mod._ACTIVE_ENCODERS.clear()
        with patch("bot.utils.telemetry.read_container_vcpus", return_value=2.0):
            assert os_utils._helper_ffmpeg_threads() == 2
            assert screenshot_utils._helper_screenshot_threads_and_conc() == (2, 2)
            assert sample_utils._sample_ffmpeg_threads() == 2

        encode_mod._ACTIVE_ENCODERS["active_1"] = MagicMock()
        assert os_utils._helper_ffmpeg_threads() == 1
        assert screenshot_utils._helper_screenshot_threads_and_conc() == (1, 2)
        assert sample_utils._sample_ffmpeg_threads() == 1

        # _extract_frame includes -threads
        captured_args = []
        proc = MagicMock(returncode=1)
        proc.stdout.read = AsyncMock(return_value=b"")
        proc.stderr.read = AsyncMock(side_effect=[b"err", b""])
        proc.wait = AsyncMock(return_value=1)

        async def _fake_sub(*args, **_kw):
            captured_args.append(list(args))
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=_fake_sub):
            await screenshot_utils._extract_frame("in.mkv", 2.0, str(tmp_path / "f.jpg"))
        assert captured_args and "-threads" in captured_args[0]
        assert captured_args[0][captured_args[0].index("-threads") + 1] == "1"

        # get_video_thumbnail uses bounded threads=1 during active encode
        seen_thumb_cmds = []

        async def _fake_enshell(cmd):
            seen_thumb_cmds.append(cmd)
            return (MagicMock(), "", "")

        with (
            patch.object(os_utils, "get_video_metadata", AsyncMock(return_value=(60, 1280, 720))),
            patch.object(os_utils, "enshell", side_effect=_fake_enshell),
            patch.object(os_utils, "file_exists", return_value=True),
            patch.object(os_utils, "is_image_blank_or_black", return_value=False),
        ):
            await os_utils.get_video_thumbnail("in.mkv", output=str(tmp_path / "t.jpg"))
        assert seen_thumb_cmds
        assert seen_thumb_cmds[0][seen_thumb_cmds[0].index("-threads") + 1] == "1"

        # Single-segment generate_sample_montage uses os.replace (zero-copy)
        src = tmp_path / "ep.mkv"
        src.write_bytes(b"VID")
        work = tmp_path / "sample_work"

        async def _fake_exec(argv, timeout=300.0):
            out_p = argv[-1]
            os.makedirs(os.path.dirname(out_p), exist_ok=True)
            with open(out_p, "wb") as fh:
                fh.write(b"SEG")
            return 0, "", ""

        opts = sample_utils.SampleOptions(segments=1, clip_duration=4.0, stamp=False)
        meta = {"duration": 120.0, "width": 1280, "height": 720, "has_audio": False, "audio_streams": [], "chapters": []}
        with (
            patch.object(sample_utils, "run_subprocess_exec", side_effect=_fake_exec),
            patch.object(os_utils, "s_remove", create=True),
        ):
            out_p, _, _ = await sample_utils.generate_sample_montage(
                str(src), str(work), opts, output_name="ep.mkv", prefetched_meta=meta
            )
        assert os.path.isfile(out_p)
        assert not (work / "seg_000.mp4").exists()  # moved via os.replace, not copied
    finally:
        encode_mod._ACTIVE_ENCODERS.clear()
        encode_mod._ACTIVE_ENCODERS.update(orig_enc)


@pytest.mark.asyncio
async def test_ani_utils_concurrent_crc32_info_and_single_stream_probe():
    active = 0
    max_active = 0

    async def _slow_crc(_path):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return "ABCD1234"

    async def _slow_info(_path):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return "https://telegra.ph/mi"

    with (
        patch.object(ani_utils, "get_cus_tag", AsyncMock(return_value="1080p")),
        patch.object(ani_utils, "get_file_tag", AsyncMock(return_value="Dual")),
        patch.object(ani_utils, "file_exists", return_value=True),
        patch.object(ani_utils, "crc32", side_effect=_slow_crc),
        patch.object(ani_utils, "info", side_effect=_slow_info),
        patch.object(ani_utils, "auto_rename", AsyncMock(return_value="Test Show")),
        patch.object(ani_utils, "text_filter", return_value=False),
        patch.object(ani_utils, "get_codec", AsyncMock(return_value="[HEVC]")),
        patch.object(ani_utils, "get_codecs", AsyncMock(return_value="[HEVC]")),
        patch.object(ani_utils, "txt_to_str", return_value=""),
    ):
        cap = await ani_utils.custcap("[Sub] Test Show - 01.mkv", "encode/out.mkv", anilist=False)
    assert max_active == 2
    assert "ABCD1234" in cap

    # parse() calls get_stream_info once even on single-audio files
    with (
        patch.object(ani_utils, "filter_name", AsyncMock(return_value=("[Sub] Test Show - 01.mkv", "auto", "auto"))),
        patch.object(ani_utils, "get_stream_info", AsyncMock(return_value=("eng", ""))) as m_gsi,
        patch.object(ani_utils, "get_cus_tag", AsyncMock(return_value="")),
        patch.object(ani_utils, "auto_rename", AsyncMock(side_effect=lambda t, *_a, **_k: t)),
        patch.object(ani_utils, "get_codec", AsyncMock(return_value="[HEVC]")),
        patch.object(ani_utils, "txt_to_str", return_value=""),
    ):
        await ani_utils.parse(
            "[Sub] Test Show - 01.mkv",
            _file="in.mkv",
            folder="downloads/",
            anilist=False,
        )
    m_gsi.assert_awaited_once_with("downloads/in.mkv")


@pytest.mark.asyncio
async def test_quiet_mode_no_fchannel_skips_unused_mediainfo_in_transcode_and_pipeline(tmp_path, monkeypatch):
    dl_dir = tmp_path / "downloads"
    enc_dir = tmp_path / "encode"
    dl_dir.mkdir()
    enc_dir.mkdir()
    src_file = dl_dir / "ep.mkv"
    src_file.write_bytes(b"SRC" * 100)
    out_file = enc_dir / "ep_out.mkv"
    ff_tmpl = tmp_path / "ffmpeg_q.txt"
    ff_tmpl.write_text('ffmpeg -i "{}" -c:v libx265 "{}" -y\n', encoding="utf-8")

    monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)
    monkeypatch.setattr(conf, "FCHANNEL", 0)
    monkeypatch.setattr(conf, "LOG_CHANNEL", 0)
    orig_qm = getattr(_bot, "quiet_mode", None)
    _bot.quiet_mode = True
    _bot.larger_output_policy = "off"
    _bot.bloat_guard = False
    _bot.paused.clear()
    _bot.queue.clear()
    _bot.queue[(9, 99)] = [
        "ep.mkv",
        (123456789, MagicMock(id=99, media=True, empty=False)),
        ("v1", "norm", ("tg", "None"), None, (False, None)),
    ]

    dl_obj = MagicMock(
        path=str(src_file),
        is_cancelled=False,
        download_error=None,
        dl_info=False,
        start=AsyncMock(return_value=str(src_file)),
        un_register=MagicMock(),
        clean_download=AsyncMock(),
    )

    class _Enc:
        def __init__(self, *_a, **_kw):
            self.process = SimpleNamespace(returncode=0)
            self.is_cancelled = False
            self._killed_by_watchdog = False
            self._stall_action = None
            self._progress_state = None
            self._oom_fallback_used = False

        async def start(self, *_a, **_kw):
            out_file.write_bytes(b"OUT" * 40)

        async def await_completion(self):
            return b"", b""

    up_mock = AsyncMock(
        return_value=coord_mod.UploadStageResult(
            telegram=coord_mod.UploadResult(
                destination="telegram",
                success=True,
                state="DONE",
                message=SimpleNamespace(id=555, reply=AsyncMock()),
            )
        )
    )
    info_mock = AsyncMock(return_value="http://mi")

    try:
        with patch("bot.utils.bot_utils.ffmpeg_file", str(ff_tmpl)), patch.object(transcode_mod, "ffmpeg_file", str(ff_tmpl)):
            transcode_mod.ejob.reset(force=True)
            with ExitStack() as stack:
                for p in (
                    patch.object(transcode_mod, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                    patch.object(transcode_mod.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                    patch.object(transcode_mod.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                    patch.object(transcode_mod.tg_gate, "safe_edit_message", AsyncMock()),
                    patch.object(transcode_mod.tg_gate, "execute", AsyncMock(return_value=None)),
                    patch.object(transcode_mod, "edit_message", AsyncMock()),
                    patch.object(transcode_mod, "reply_message", AsyncMock()),
                    patch.object(transcode_mod, "downloader", return_value=dl_obj),
                    patch.object(transcode_mod, "cache_dl", AsyncMock(return_value=False)),
                    patch.object(transcode_mod, "parse", AsyncMock(return_value=("ep_out.mkv", "ep"))),
                    patch.object(
                        transcode_mod,
                        "safe_join_under",
                        side_effect=lambda base, _fn: str(src_file) if base == "downloads" else str(out_file),
                    ),
                    patch.object(transcode_mod, "dynamicthumb", AsyncMock(return_value=("ep", None, None, None))),
                    patch.object(transcode_mod, "another", AsyncMock(return_value=('ffmpeg -i "{}" -c:v libx265 "{}" -y', None, None))),
                    patch.object(transcode_mod, "validate_input_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode_mod, "get_file_duration", AsyncMock(return_value=60.0)),
                    patch.object(transcode_mod, "validate_output_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode_mod, "probe_media_details", AsyncMock(return_value={"width": 1280, "height": 720, "duration": 60.0})),
                    patch.object(transcode_mod, "encoder", _Enc),
                    patch.object(transcode_mod, "file_exists", side_effect=lambda p: bool(p) and p != transcode_mod.mux_file and os.path.exists(p)),
                    patch.object(transcode_mod, "custcap", AsyncMock(return_value="Cap")),
                    patch.object(transcode_mod, "upload_to_all", up_mock),
                    patch.object(transcode_mod, "forward_", AsyncMock()),
                    patch.object(transcode_mod, "info", info_mock),
                    patch.object(transcode_mod, "save2db", AsyncMock()),
                    patch.object(transcode_mod.asyncio, "sleep", AsyncMock()),
                ):
                    stack.enter_context(p)
                await transcode_mod.thing()
        info_mock.assert_not_awaited()

        # Also verify Stage 3 pipeline skips info() in quiet_mode without FCHANNEL
        mgr = pipeline_mod.UploadPipelineManager()
        ctx = pipeline_mod.UploadJobContext(
            queue_id=(9, 100),
            chat_id=-1009,
            target_chat_id=-1009,
            target_c_id=-1009,
            enc_id="-1009:100",
            name="ep2.mkv",
            fname="ep2_out.mkv",
            out=str(out_file),
            dl_to_clean=str(src_file),
            org_size=300,
            out_size=120,
            quiet_mode=True,
            fchannel=0,
            log_channel=0,
        )
        out_file.write_bytes(b"OUT" * 40)
        _bot.queue[(9, 100)] = _bot.queue.get((9, 99), ["ep2.mkv", (123456789, None), None])
        info_pipe = AsyncMock(return_value="http://mi")
        with (
            patch.object(transcode_mod, "upload_to_all", up_mock),
            patch.object(transcode_mod, "info", info_pipe),
            patch.object(transcode_mod, "forward_", AsyncMock()),
            patch.object(transcode_mod, "save2db", AsyncMock()),
            patch.object(transcode_mod, "record_encode_history", AsyncMock()),
            patch.object(transcode_mod, "s_remove", MagicMock()),
            patch.object(transcode_mod, "clear_job_map_override", MagicMock()),
            patch.object(pipeline_mod, "file_exists", return_value=True),
        ):
            await mgr._process_job(ctx)
        info_pipe.assert_not_awaited()
    finally:
        if orig_qm is None:
            delattr(_bot, "quiet_mode")
        else:
            _bot.quiet_mode = orig_qm


@pytest.mark.asyncio
async def test_db_utils_pickle_helper_and_optin_presets(monkeypatch):
    encoded = db_utils._pickle_fields({"queue": {(1, 2): ["ep.mkv"]}})
    assert pickle.loads(encoded["queue"]) == {(1, 2): ["ep.mkv"]}

    # Verify save2db2 preserves sync_to_async(col.update_one, filter, {"$set": pickled}, upsert=True) contract
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "_db_write_locks", {})
    monkeypatch.setattr(db_utils, "_db_write_seq", {})
    monkeypatch.setattr(db_utils, "_db_written_seq", {})
    monkeypatch.setattr(db_utils, "_pending_write_data", {})
    fake_filterdb = SimpleNamespace(update_one=MagicMock())
    monkeypatch.setattr(db_utils, "filterdb", fake_filterdb)

    seen_calls = []

    async def _fake_sync(fn, *args, **kwargs):
        seen_calls.append((fn, args, kwargs))

    monkeypatch.setattr(db_utils, "sync_to_async", _fake_sync)
    await db_utils.save2db2({"v": 42}, "settings")
    assert len(seen_calls) == 1
    assert seen_calls[0][0] is fake_filterdb.update_one
    assert pickle.loads(seen_calls[0][1][1]["$set"]["settings"]) == {"v": 42}
    assert seen_calls[0][2] == {"upsert": True}

    for name in ("hevc720_fast", "hevc720_10bit"):
        assert name in preset_utils.BUILTIN_PRESETS
        cmd = preset_utils.BUILTIN_PRESETS[name]["command"]
        summary = preset_utils.summarize_preset_command(cmd)
        assert "libx265" in summary and "crf=28" in summary
        assert "flags=lanczos" in cmd and "trunc(" in cmd and "rskip=2" in cmd
    assert "-pix_fmt yuv420p " in preset_utils.BUILTIN_PRESETS["hevc720_fast"]["command"]
    assert "-pix_fmt yuv420p10le " in preset_utils.BUILTIN_PRESETS["hevc720_10bit"]["command"]
