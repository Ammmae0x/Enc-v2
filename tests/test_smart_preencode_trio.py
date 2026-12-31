"""Regression & integration tests for the Smart Pre-Encode Intelligence Trio (#1 + #3 + #6)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.config import _bot, conf
from bot.utils import (
    audio_utils,
    backup_utils,
    journal_utils,
    target_size,
    video_filters,
)
from bot.utils import autorule_utils as ar
from bot.utils.bot_commands import COMMAND_SPECS
from bot.workers.auto import transcode
from bot.workers.handlers import queue as queue_handler
from bot.workers.handlers import settings as settings_handler

# ======================================================================
# #1 — Post-Probe /autorule v2 (Stream Matchers & Full Pipeline Actions)
# ======================================================================


class TestAutoruleV2PostProbe:
    @pytest.mark.asyncio
    async def test_parse_and_roundtrip_all_new_matchers_and_actions(self, tmp_path):
        spec = (
            "chat:-100123456 vcodec:h265,av1 acodec:libopus,aac kbps>4500 hdr:true "
            "fps>=50 channels>2 alang:jp,eng slang:ar -> "
            "norm=-14 hardsub=0 wm=on fchannel=-100999 skip=compact"
        )
        store = str(tmp_path / ".autorules.json")
        idx, rule = ar.add_autorule(spec, path=store)
        assert idx == 1
        assert ar.rule_has_probe_matchers(rule) is True
        m = rule["matchers"]
        assert m["vcodec"] == ["hevc", "av1"]
        assert m["acodec"] == ["opus", "aac"]
        assert m["kbps"][0]["value"] == 4500.0
        assert m["hdr"] is True
        assert m["fps"][0]["value"] == 50.0
        assert m["channels"][0]["value"] == 2
        assert m["alang"] == ["jpn", "eng"]
        assert m["slang"] == ["ara"]

        a = rule["actions"]
        assert a["norm"] == "-14"
        assert a["hardsub"] == "0"
        assert a["wm"] is True
        assert a["fchannel"] == -100999
        assert a["skip"] == "compact"

        # JSON reload & /qexport + /qimport backup roundtrip
        reloaded = ar.load_autorules(path=store)
        assert len(reloaded) == 1
        assert reloaded[0]["matchers"] == rule["matchers"]
        assert reloaded[0]["actions"] == rule["actions"]

        payload = backup_utils.build_backup_payload(autorules_path=store)
        ar.clear_autorules(path=store)
        assert ar.load_autorules(path=store) == []
        res = await backup_utils.restore_backup_payload(
            payload, mode="replace", confirm_empty=True, autorules_path=store, persist_db=False
        )
        assert res["autorules_restored"] == 1
        assert ar.load_autorules(path=store)[0]["actions"]["skip"] == "compact"

    def test_hardsub_zero_vs_off_and_norm_bool_lufs(self):
        r_hs0 = ar.parse_autorule_spec("slang:ara -> hardsub=0 norm=true wm=off fchannel=off skip=copy")
        assert r_hs0["actions"]["hardsub"] == "0"
        assert r_hs0["actions"]["norm"] is True
        assert r_hs0["actions"]["wm"] is False
        assert r_hs0["actions"]["fchannel"] == 0
        assert r_hs0["actions"]["skip"] == "copy"

        r_off = ar.parse_autorule_spec("* -> norm=false hardsub=off")
        assert r_off["actions"]["norm"] is False
        assert r_off["actions"]["hardsub"] is False

    def test_post_probe_matcher_evaluation_and_deferred_test_display(self):
        rules = [
            ar.parse_autorule_spec("vcodec:hevc,av1 acodec:opus kbps<=3000 hdr:false fps<=60 channels==2 alang:jpn slang:ara -> skip=compact"),
            ar.parse_autorule_spec("channels>2 acodec:eac3 -> norm=-16 wm=on"),
        ]

        # Pre-probe message without media stream details defers cleanly instead of false failure
        pre_ctx = {
            "chat_id": 1,
            "forward_from_chat_id": None,
            "filename": "Episode.01.mkv",
            "size_bytes": 400 * 1024 * 1024,
            "height": 1080,
            "duration": 1440.0,
        }
        ev_pre = ar.evaluate_autorules(pre_ctx, rules=rules, stage="all")
        assert ev_pre["matched_rules"] == []
        assert len(ev_pre["pending_probe_rules"]) == 2
        assert "vcodec" in ev_pre["pending_probe_rules"][0]["missing_fields"]
        html = ar.format_autorule_test_html(pre_ctx, ev_pre)
        assert "Deferred Until Post-Probe (2)" in html
        assert "deferred until probe:" in html

        # Post-probe cached MediaProfile evaluation matches rule #1 cleanly
        profile = {
            "vcodec": "hevc",
            "height": 1080,
            "duration": 1440.0,
            "fps": 23.976,
            "bitrate_bps": 2_200_000,
            "color_transfer": "bt709",
            "color_primaries": "bt709",
            "audio_streams": [{"index": 1, "codec_name": "opus", "channels": 2, "tags": {"language": "jp"}}],
            "subtitle_streams": [{"index": 2, "codec_name": "ass", "tags": {"language": "ar"}}],
        }
        post_ctx = {**pre_ctx, **ar.extract_profile_autorule_fields(profile)}
        ev_post = ar.evaluate_autorules(post_ctx, rules=rules, stage="post_probe")
        assert len(ev_post["matched_rules"]) == 1
        assert ev_post["matched_rules"][0]["index"] == 1
        assert ev_post["actions"]["skip"] == "compact"

    def test_explicit_cli_flags_not_overridden_by_autorule(self):
        meta: dict = {"norm": "-14", "hardsub": "ara", "watermark": False}
        applied = ar.apply_autorule_actions_to_meta(
            meta,
            {"norm": True, "hardsub": "eng", "wm": True, "fchannel": -100123, "skip": "copy"},
            explicit_fields={"norm", "hardsub", "wm"},
        )
        assert meta["norm"] == "-14"
        assert meta["hardsub"] == "ara"
        assert meta["watermark"] is False
        assert meta["fchannel"] == -100123
        assert meta["skip"] == "copy"
        assert "norm" not in applied and "hardsub" not in applied and "wm" not in applied

    @pytest.mark.asyncio
    async def test_evaluate_post_probe_autorules_uses_cached_profile_without_reprobe(self, tmp_path, monkeypatch):
        store = str(tmp_path / ".autorules.json")
        monkeypatch.setattr(ar, "AUTORULES_FILE", store)
        ar.add_autorule("vcodec:hevc alang:jpn -> norm=on hardsub=eng fchannel=-100777 skip=compact", path=store)

        cached_meta = {
            "vcodec": "hevc",
            "height": 1080,
            "duration": 1200.0,
            "fps": 24.0,
            "bitrate_bps": 2_500_000,
            "audio_streams": [{"index": 1, "codec_name": "opus", "channels": 2, "tags": {"language": "jpn"}}],
            "subtitle_streams": [],
        }
        qid = (10, 42)
        _bot.queue_meta[qid] = {"source_chat_id": 10, "explicit_fields": []}
        probe_mock = AsyncMock(side_effect=AssertionError("should not probe when src_meta already cached"))
        monkeypatch.setattr(transcode, "probe_media_details", probe_mock)

        applied, note, _, qm = await transcode._evaluate_post_probe_autorules(
            qid,
            chat_id=10,
            name="Anime.Ep01.mkv",
            dl=str(tmp_path / "nope.mkv"),
            src_meta=cached_meta,
            input_duration=1200.0,
        )
        assert probe_mock.await_count == 0
        assert applied["skip"] == "compact"
        assert qm["norm"] is True
        assert qm["hardsub"] == "eng"
        assert qm["fchannel"] == -100777
        assert qm["skip"] == "compact"
        assert "skip=compact" in (note or "")


# ======================================================================
# #3 — Smart Audio Passthrough & Multi-Channel Surround Policy
# ======================================================================


class TestSmartAudioPolicy:
    def test_copy_compact_and_tags_bps_fallback(self):
        profile = {
            "audio_streams": [
                {"index": 1, "codec_name": "opus", "channels": 2, "tags": {"BPS-eng": "112000"}},
            ]
        }
        cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "aac", "-b:a", "192k", "-ac", "2", "out.mkv", "-y"]
        # Off policy -> untouched
        noop_cmd, noop_note = audio_utils.apply_smart_audio_policy(cmd, profile, policy="off")
        assert noop_cmd == cmd and noop_note is None

        # Copy compact -> rewrites `-c:a aac` -> `-c:a copy` and drops `-b:a`/`-ac`
        sa_cmd, sa_note = audio_utils.apply_smart_audio_policy(cmd, profile, policy="copy_compact")
        assert sa_note is not None and "copy(opus)" in sa_note
        assert sa_cmd[sa_cmd.index("-c:a") + 1] == "copy"
        assert "-b:a" not in sa_cmd and "-ac" not in sa_cmd

        # High bitrate > 144 kbps is NOT copied
        high_profile = {"audio_streams": [{"index": 1, "codec_name": "aac", "channels": 2, "bit_rate": 320_000}]}
        hc_cmd, hc_note = audio_utils.apply_smart_audio_policy(cmd, high_profile, policy="copy_compact")
        assert hc_cmd == cmd and hc_note is None

    def test_skips_when_norm_or_audio_filter_active_but_allows_video_filter_complex(self):
        profile = {"audio_streams": [{"index": 1, "codec_name": "opus", "channels": 2, "bit_rate": 96_000}]}
        cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "aac", "-b:a", "192k", "out.mkv", "-y"]

        # norm_active skips
        c1, n1 = audio_utils.apply_smart_audio_policy(cmd, profile, policy="copy_compact", norm_active=True)
        assert c1 == cmd and n1 is None

        # -af skips
        cmd_af = ["ffmpeg", "-i", "in.mkv", "-af", "volume=1.5", "-c:v", "libx265", "-c:a", "aac", "out.mkv", "-y"]
        c2, n2 = audio_utils.apply_smart_audio_policy(cmd_af, profile, policy="copy_compact")
        assert c2 == cmd_af and n2 is None

        # Video-only -filter_complex (e.g. watermark overlay) does NOT block smart audio copy
        cmd_wm = [
            "ffmpeg", "-i", "in.mkv", "-i", "wm.png",
            "-filter_complex", "[0:v][1:v]overlay=10:10[vout]",
            "-map", "[vout]", "-map", "0:a?", "-c:v", "libx265", "-c:a", "aac", "out.mkv", "-y",
        ]
        c3, n3 = audio_utils.apply_smart_audio_policy(cmd_wm, profile, policy="copy_compact")
        assert n3 is not None and c3[c3.index("-c:a") + 1] == "copy"

    def test_copy_and_surround_downmix_vs_mapping_family(self):
        # Mixed dual audio: stream 0 compact opus stereo (copy), stream 1 5.1 eac3 (surround libopus)
        mixed_profile = {
            "audio_streams": [
                {"index": 1, "codec_name": "opus", "channels": 2, "bit_rate": 128_000},
                {"index": 2, "codec_name": "eac3", "channels": 6, "bit_rate": 384_000},
            ]
        }
        cmd_surround = ["ffmpeg", "-i", "in.mkv", "-map", "0:v", "-map", "0:a", "-c:v", "libx265", "-c:a", "libopus", "-b:a", "128k", "out.mkv", "-y"]
        res_s, note_s = audio_utils.apply_smart_audio_policy(cmd_surround, mixed_profile, policy="copy_and_surround")
        assert note_s is not None and "copy:0" in note_s and "surround224k:1" in note_s
        assert res_s[res_s.index("-c:a:0") + 1] == "copy"
        assert res_s[res_s.index("-b:a:1") + 1] == "224k"
        assert res_s[res_s.index("-mapping_family:a:1") + 1] == "1"

        # Stereo template (`-ac 2`) downmixes multi-channel cleanly via `-ac:a:<rel> 2`
        cmd_stereo = ["ffmpeg", "-i", "in.mkv", "-map", "0:v", "-map", "0:a", "-c:v", "libx265", "-c:a", "aac", "-b:a", "128k", "-ac", "2", "out.mkv", "-y"]
        res_d, note_d = audio_utils.apply_smart_audio_policy(cmd_stereo, mixed_profile, policy="copy_and_surround")
        assert note_d is not None and "copy:0" in note_d and "downmix2ch:1" in note_d
        assert res_d[res_d.index("-c:a:0") + 1] == "copy"
        assert res_d[res_d.index("-ac:a:1") + 1] == "2"

    def test_smart_audio_then_g3_container_guard_rewrites_mp4_mov_avi_opus_copy(self):
        profile = {"audio_streams": [{"index": 1, "codec_name": "opus", "channels": 2, "bit_rate": 96_000}]}
        for ext in (".mp4", ".mov", ".avi"):
            out_p = f"encode/clip{ext}"
            cmd = ["ffmpeg", "-i", "downloads/src.mkv", "-c:v", "libx265", "-c:a", "aac", "-b:a", "128k", out_p, "-y"]
            sa_cmd, sa_note = audio_utils.apply_smart_audio_policy(cmd, profile, policy="copy_compact")
            assert sa_note is not None
            g_cmd, g_out, g_note = video_filters.ensure_compatible_output_container(sa_cmd, out_p, src_meta=profile)
            assert g_out == "encode/clip.mkv"
            assert g_note == f"{ext}→.mkv"
            assert g_cmd[-2] == "encode/clip.mkv"

        # Valid .mp4 + AAC (re-encoded or copied AAC) remains .mp4 untouched
        aac_profile = {"audio_streams": [{"index": 1, "codec_name": "aac", "channels": 2, "bit_rate": 128_000}]}
        mp4_aac_cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "copy", "encode/ok.mp4", "-y"]
        g2_cmd, g2_out, g2_note = video_filters.ensure_compatible_output_container(mp4_aac_cmd, "encode/ok.mp4", src_meta=aac_profile)
        assert g2_out == "encode/ok.mp4" and g2_note is None and g2_cmd == mp4_aac_cmd

    def test_queue_flag_parser_extracts_sa_and_acrf(self):
        rem, sa, acrf, err = queue_handler._extract_preencode_intel_flags(
            "-sa copy -acrf skip -pre anime10 https://example.com/v.mkv"
        )
        assert err is None
        assert sa == "copy_compact"
        assert acrf == "nudge_or_skip"
        assert rem == "-pre anime10 https://example.com/v.mkv"

        # Bare `-acrf` defaults cleanly to nudge without eating URL
        rem2, sa2, acrf2, err2 = queue_handler._extract_preencode_intel_flags("-acrf https://example.com/v.mkv")
        assert err2 is None and sa2 is None and acrf2 == "nudge" and rem2 == "https://example.com/v.mkv"

        _, _, _, bad_sa = queue_handler._extract_preencode_intel_flags("-sa bogus")
        _, _, _, bad_acrf = queue_handler._extract_preencode_intel_flags("-acrf=bogus")
        assert bad_sa is not None and bad_acrf is not None


# ======================================================================
# #6 — Pre-Encode Complexity Pre-Check & Adaptive CRF Nudge (-acrf)
# ======================================================================


class TestAdaptiveCRFPreCheck:
    @pytest.mark.asyncio
    async def test_skips_short_copy_target_and_no_crf_without_spawning(self, tmp_path, monkeypatch):
        probe_mock = AsyncMock(side_effect=AssertionError("_run_probe_slices must not run when skipped"))
        monkeypatch.setattr(target_size, "_run_probe_slices", probe_mock)

        # < 180s
        r1 = await target_size.evaluate_adaptive_crf(
            "in.mkv", "ffmpeg -i in.mkv -c:v libx265 -crf 28 out.mkv", 100_000_000, 120.0, str(tmp_path), mode="nudge"
        )
        # -c:v copy
        r2 = await target_size.evaluate_adaptive_crf(
            "in.mkv", "ffmpeg -i in.mkv -c:v copy out.mkv", 100_000_000, 600.0, str(tmp_path), mode="nudge"
        )
        # explicit -target
        r3 = await target_size.evaluate_adaptive_crf(
            "in.mkv", "ffmpeg -i in.mkv -c:v libx265 -crf 28 out.mkv", 100_000_000, 600.0, str(tmp_path),
            mode="nudge", target_bytes=50_000_000,
        )
        # no numeric CRF
        r4 = await target_size.evaluate_adaptive_crf(
            "in.mkv", "ffmpeg -i in.mkv -c:v libx265 -b:v 2000k out.mkv", 100_000_000, 600.0, str(tmp_path), mode="nudge"
        )
        assert all(r["action"] == "noop" for r in (r1, r2, r3, r4))
        assert probe_mock.await_count == 0

    @pytest.mark.asyncio
    async def test_nudge_and_skip_original_and_temp_cleanup_on_error(self, tmp_path, monkeypatch, caplog):
        meta = {"duration": 600.0, "audio_streams": [{"index": 1, "codec_name": "aac", "channels": 2, "bit_rate": 128_000}]}
        # Input 100 MB, 600s (~1.33 Mbps total). Slices = 3x2s = 6s.
        # Audio ~9.6 MB; if slice_video_bytes returns 1_100_000 (110 MB full video) -> ~122 MB (~1.22x input)
        async def _fake_slices(src, enc_args, rc_flag, slices, crf, wdir, tag, timeout_per_slice=25.0):
            assert "-threads" in enc_args and enc_args[enc_args.index("-threads") + 1] == "2"
            assert len(slices) == 3 and all(d == 2.0 for _, d in slices)
            # Write a temp file inside wdir to prove finally cleanup deletes it
            with open(os.path.join(wdir, "probe_acrf_0.mkv"), "wb") as fh:
                fh.write(b"x")
            return 1_100_000

        monkeypatch.setattr(target_size, "_run_probe_slices", _fake_slices)

        # Mode "nudge": nudges CRF upward bounded by max_crf_delta=2.5 & logs cleanly
        with caplog.at_level(logging.INFO):
            res_nudge = await target_size.evaluate_adaptive_crf(
                "in.mkv",
                ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-crf", "28", "out.mkv", "-y"],
                100_000_000,
                600.0,
                str(tmp_path),
                mode="nudge",
                max_output_ratio=0.98,
                larger_output_policy="warn",
                meta=meta,
            )
        assert res_nudge["action"] == "nudge"
        assert 28.0 < float(res_nudge["new_crf"]) <= 30.5
        assert "[acrf] Projected ratio=" in caplog.text
        assert [p for p in tmp_path.iterdir() if p.name.startswith("acrf_")] == []

        updated_cmd = target_size.replace_crf_in_command(
            ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-crf", "28", "out.mkv", "-y"],
            res_nudge["new_crf"],
        )
        assert updated_cmd[updated_cmd.index("-crf") + 1] != "28"

        # Mode "nudge_or_skip" + larger_output_policy="upload_original" short-circuits at >= 1.12x
        res_skip = await target_size.evaluate_adaptive_crf(
            "in.mkv",
            "ffmpeg -i in.mkv -c:v libx265 -crf 28 out.mkv",
            100_000_000,
            600.0,
            str(tmp_path),
            mode="nudge_or_skip",
            max_output_ratio=0.98,
            larger_output_policy="upload_original",
            meta=meta,
        )
        assert res_skip["action"] == "skip_original"
        assert "Pre-check skipped encode" in (res_skip["note"] or "")

        # Mode "nudge_or_skip" WITHOUT upload_original policy nudges instead of skipping
        res_nudge2 = await target_size.evaluate_adaptive_crf(
            "in.mkv",
            "ffmpeg -i in.mkv -c:v libx265 -crf 28 out.mkv",
            100_000_000,
            600.0,
            str(tmp_path),
            mode="nudge_or_skip",
            max_output_ratio=0.98,
            larger_output_policy="warn",
            meta=meta,
        )
        assert res_nudge2["action"] == "nudge"

        # Cancellation / error still deletes temp dir
        async def _boom(src, enc_args, rc_flag, slices, crf, wdir, tag, timeout_per_slice=25.0):
            with open(os.path.join(wdir, "leftover.mkv"), "wb") as fh:
                fh.write(b"x")
            raise asyncio.CancelledError()

        monkeypatch.setattr(target_size, "_run_probe_slices", _boom)
        with pytest.raises(asyncio.CancelledError):
            await target_size.evaluate_adaptive_crf(
                "in.mkv", "ffmpeg -i in.mkv -c:v libx265 -crf 28 out.mkv", 100_000_000, 600.0, str(tmp_path),
                mode="nudge", meta=meta,
            )
        assert [p for p in tmp_path.iterdir() if p.name.startswith("acrf_")] == []


# ======================================================================
# Settings Persistence, Backup Roundtrip & End-to-End transcode.thing()
# ======================================================================


class TestSettingsAndPipelineIntegration:
    @pytest.mark.asyncio
    async def test_settings_toggles_persistence_and_80_command_cap(self, tmp_path, monkeypatch):
        assert 91 <= len(COMMAND_SPECS) <= 100
        sfile = str(tmp_path / ".settings.json")
        monkeypatch.setattr(settings_handler, "SETTINGS_FILE", sfile)

        # Smart Audio cycles off -> copy_compact -> copy_and_surround -> off
        msg1, _, _ = settings_handler.handle_settings_callback_action("cfg_stp_smartaudio_media", settings_path=sfile)
        assert _bot.smart_audio_policy == "copy_compact" and "Copy Compact" in msg1
        msg2, html_m, _ = settings_handler.handle_settings_callback_action("cfg_stp_smartaudio_media", settings_path=sfile)
        assert _bot.smart_audio_policy == "copy_and_surround" and "Copy+Surround" in html_m and "Copy+Surround" in msg2

        # Adaptive CRF cycles off -> nudge -> nudge_or_skip -> off
        msg3, _, _ = settings_handler.handle_settings_callback_action("cfg_stp_acrf_guards", settings_path=sfile)
        assert _bot.adaptive_crf_mode == "nudge" and "Nudge" in msg3
        msg4, html_g, _ = settings_handler.handle_settings_callback_action("cfg_stp_acrf_guards", settings_path=sfile)
        assert _bot.adaptive_crf_mode == "nudge_or_skip" and "Nudge/Skip" in html_g and "Nudge/Skip" in msg4

        # Reload from .settings.json + /qexport + /qimport
        payload = backup_utils.build_backup_payload()
        _bot.smart_audio_policy = "off"
        _bot.adaptive_crf_mode = "off"
        await backup_utils.restore_backup_payload(
            payload, mode="replace", confirm_empty=True, settings_path=sfile, persist_db=False
        )
        assert _bot.smart_audio_policy == "copy_and_surround"
        assert _bot.adaptive_crf_mode == "nudge_or_skip"

        with open(sfile, encoding="utf-8") as fh:
            saved_json = json.load(fh)
        assert saved_json["smart_audio_policy"] == "copy_and_surround"
        assert saved_json["adaptive_crf_mode"] == "nudge_or_skip"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("trigger_via", ["autorule_skip", "acrf_skip"])
    async def test_transcode_skip_original_preserves_dl_and_records_history(
        self, tmp_path, monkeypatch, trigger_via
    ):
        from bot.workers.uploaders import coordinator as coord_mod

        ar_store = str(tmp_path / ".autorules.json")
        monkeypatch.setattr(ar, "AUTORULES_FILE", ar_store)
        monkeypatch.setattr(journal_utils, "JOURNAL_FILE", str(tmp_path / ".job_journal.json"))
        monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)
        monkeypatch.setattr(conf, "FCHANNEL", 0)
        monkeypatch.setattr(conf, "LOG_CHANNEL", 0)
        monkeypatch.setattr(conf, "COMP_MODE", False)

        dl_dir = tmp_path / "downloads"
        enc_dir = tmp_path / "encode"
        dl_dir.mkdir()
        enc_dir.mkdir()
        src_file = dl_dir / "source_clip.mkv"
        src_file.write_bytes(b"V" * 4096)
        out_file = enc_dir / "out.mkv"
        ff_tmpl = tmp_path / "ff.txt"
        ff_tmpl.write_text('ffmpeg -i "{}" -c:v libx265 -crf 28 "{}" -y\n', encoding="utf-8")

        if trigger_via == "autorule_skip":
            ar.add_autorule("vcodec:hevc -> skip=compact", path=ar_store)
            _bot.adaptive_crf_mode = "off"
        else:
            _bot.larger_output_policy = "upload_original"
            _bot.adaptive_crf_mode = "nudge_or_skip"

        qid = (11, 200)
        _bot.paused.clear()
        _bot.queue.clear()
        _bot.queue[qid] = ["source_clip.mkv", (12345, MagicMock(id=200, media=True, empty=False)), ("", "", ("tg", "None"), None, (False, None))]
        _bot.queue_meta[qid] = {"source_chat_id": 11, "explicit_fields": []}

        class _FakeDL:
            def __init__(self):
                self.path = str(src_file)
                self.is_cancelled = False
                self.download_error = None
                self.dl_info = False
                self.name = "source_clip.mkv"
                self.cleaned = False

            async def start(self, *a, **kw):
                return str(src_file)

            async def clean_download(self):
                self.cleaned = True

            def un_register(self, *a, **kw):
                pass

        fake_dl = _FakeDL()
        monkeypatch.setattr("bot.utils.bot_utils.ffmpeg_file", str(ff_tmpl))
        monkeypatch.setattr(transcode, "ffmpeg_file", str(ff_tmpl))
        monkeypatch.setattr(transcode, "get_disk_guard_status", lambda *a, **kw: {"ok": True, "free_gb": 50.0})
        monkeypatch.setattr(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner")))
        monkeypatch.setattr(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None))
        monkeypatch.setattr(transcode.tg_gate, "safe_edit_message", AsyncMock())
        monkeypatch.setattr(transcode.tg_gate, "execute", AsyncMock(return_value=None))
        monkeypatch.setattr(transcode, "downloader", lambda *a, **kw: fake_dl)
        monkeypatch.setattr(transcode, "cache_dl", AsyncMock(return_value=False))
        monkeypatch.setattr(transcode, "validate_input_file", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(transcode, "get_file_duration", AsyncMock(return_value=600.0))
        monkeypatch.setattr(
            transcode,
            "probe_media_details",
            AsyncMock(
                return_value={
                    "vcodec": "hevc",
                    "height": 720,
                    "duration": 600.0,
                    "fps": 24.0,
                    "bitrate_bps": 1_200_000,
                    "audio_streams": [{"index": 1, "codec_name": "opus", "channels": 2, "bit_rate": 96_000}],
                    "subtitle_streams": [],
                }
            ),
        )
        monkeypatch.setattr(transcode, "parse", AsyncMock(return_value=("out.mkv", "source_clip")))
        monkeypatch.setattr(transcode, "another", AsyncMock(return_value=('ffmpeg -i "{}" -c:v libx265 -crf 28 "{}" -y', None, None)))
        monkeypatch.setattr(
            transcode,
            "safe_join_under",
            lambda base, name: str(src_file) if base == "downloads" else str(out_file),
        )
        monkeypatch.setattr(transcode, "dynamicthumb", AsyncMock(return_value=("source_clip", None, None, None)))
        monkeypatch.setattr(transcode, "custcap", AsyncMock(return_value="Base Caption"))
        monkeypatch.setattr(transcode, "save2db", AsyncMock())
        monkeypatch.setattr(transcode, "reply_message", AsyncMock(return_value=MagicMock(id=501)))
        monkeypatch.setattr(transcode, "edit_message", AsyncMock())
        monkeypatch.setattr(transcode, "forward_", AsyncMock())
        monkeypatch.setattr(transcode, "info", AsyncMock(return_value=None))
        monkeypatch.setattr(transcode, "file_exists", lambda p: bool(p) and p != transcode.mux_file and os.path.exists(p))

        # Ensure FFmpeg encoder is NEVER launched when bypassed
        encode_spy = AsyncMock(side_effect=AssertionError("execute_encode_with_fallback must not run when skipped"))
        monkeypatch.setattr(transcode, "execute_encode_with_fallback", encode_spy)

        if trigger_via == "acrf_skip":
            monkeypatch.setattr(
                target_size,
                "evaluate_adaptive_crf",
                AsyncMock(
                    return_value={
                        "action": "skip_original",
                        "old_crf": 28.0,
                        "new_crf": None,
                        "projected_ratio": 1.21,
                        "est_total_bytes": 4956,
                        "note": "⚡ Pre-check skipped encode (projected +21% larger); kept original",
                    }
                ),
            )

        uploaded_paths: list[str] = []
        uploaded_caps: list[str] = []

        async def _fake_upload_to_all(*, filepath, caption, **_kw):
            assert os.path.isfile(filepath), "original dl must still exist during upload!"
            uploaded_paths.append(filepath)
            uploaded_caps.append(caption or "")
            return coord_mod.UploadStageResult(
                telegram=coord_mod.UploadResult(
                    destination="telegram",
                    success=True,
                    state="DONE",
                    message=SimpleNamespace(id=900, reply=AsyncMock(return_value=SimpleNamespace(id=901))),
                )
            )

        monkeypatch.setattr(transcode, "upload_to_all", _fake_upload_to_all)
        hist_spy = AsyncMock()
        monkeypatch.setattr(transcode, "record_encode_history", hist_spy)

        original_sleep = asyncio.sleep
        delays = []

        async def observed_sleep(delay, *args, **kwargs):
            # This test checks skipped-encode delivery and history, not
            # queue stability or pacing. Preserve cooperative yields.
            delays.append(delay)
            await original_sleep(0 if delay in (1, 2) else delay, *args, **kwargs)

        monkeypatch.setattr(transcode, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": observed_sleep}))
        transcode.ejob.reset(force=True)
        await transcode.thing()

        assert delays == [2, 1]
        assert encode_spy.await_count == 0
        assert len(uploaded_paths) == 1
        assert os.path.abspath(uploaded_paths[0]) == os.path.abspath(str(src_file))
        expected_snippet = "Skipped encode (autorule skip=compact)" if trigger_via == "autorule_skip" else "Pre-check skipped encode"
        assert expected_snippet in uploaded_caps[0]
        assert hist_spy.await_count == 1
        assert hist_spy.await_args.kwargs["codec"] == "copy"
        assert fake_dl.cleaned is True
