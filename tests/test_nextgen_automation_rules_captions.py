"""Unit tests for Stage 2 Zero-Touch Automation: `/autorule`, `/capfmt`, and `/cleanname`."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot.utils import autorule_utils as ar
from bot.utils import caption_template as ct

# ======================================================================
# 1. Declarative Auto-Rule Router (`bot/utils/autorule_utils.py`)
# ======================================================================


class TestAutoruleParsing:
    @pytest.mark.parametrize(
        "spec,expected",
        [
            ("512B", 512),
            ("10K", 10 * 1024),
            ("500M", 500 * 1024**2),
            ("2.5G", round(2.5 * 1024**3)),
            ("1.5GB", round(1.5 * 1024**3)),
            ("1T", 1024**4),
            ("1048576", 1048576),
        ],
    )
    def test_parse_size_bytes(self, spec, expected):
        assert ar.parse_size_bytes(spec) == expected

    @pytest.mark.parametrize("bad", ["", "0M", "-5G", "abc", "10XB", "M"])
    def test_parse_size_bytes_invalid(self, bad):
        with pytest.raises(ValueError):
            ar.parse_size_bytes(bad)

    @pytest.mark.parametrize(
        "spec,expected",
        [
            ("45s", 45.0),
            ("10m", 600.0),
            ("60m", 3600.0),
            ("1.5h", 5400.0),
            ("1h30m", 5400.0),
            ("1h2m3s", 3723.0),
            ("120", 120.0),
        ],
    )
    def test_parse_duration_seconds(self, spec, expected):
        assert ar.parse_duration_seconds(spec) == pytest.approx(expected)

    @pytest.mark.parametrize("bad", ["", "0m", "-10s", "60d", "abc"])
    def test_parse_duration_seconds_invalid(self, bad):
        with pytest.raises(ValueError):
            ar.parse_duration_seconds(bad)

    def test_parse_full_rule_all_matchers_and_actions(self):
        spec = (
            r'chat:-100123456,-100999 re:\bS\d+E\d+\b re:"My Show" '
            "size>500M size<=2.5G height>=1080 height<=2160 dur>10m dur<2h "
            "-> preset=anime10 target=tg2g spoiler=on pri=high autocrop=on tonemap=hable"
        )
        rule = ar.parse_autorule_spec(spec)
        m = rule["matchers"]
        a = rule["actions"]

        assert m["chat"] == [-100123456, -100999]
        assert m["re"] == [r"\bS\d+E\d+\b", "My Show"]
        assert len(m["size"]) == 2
        assert m["size"][0]["op"] == ">"
        assert m["size"][1]["op"] == "<="
        assert len(m["height"]) == 2
        assert m["height"][0] == {"op": ">=", "value": 1080, "raw": "1080"}
        assert len(m["dur"]) == 2
        assert m["dur"][0]["seconds"] == pytest.approx(600.0)
        assert m["dur"][1]["seconds"] == pytest.approx(7200.0)

        assert a == {
            "preset": "anime10",
            "target": "tg2g",
            "spoiler": True,
            "pri": "high",
            "autocrop": True,
            "tonemap": "hable",
        }
        assert ar.rule_has_probe_matchers(rule) is True
        assert "->" in rule["raw"]

    def test_parse_wildcard_rule_and_aliases(self):
        rule = ar.parse_autorule_spec("* => pri=low spoiler=off autocrop=off tonemap=preserve")
        assert rule["matchers"] == {}
        assert rule["actions"] == {
            "pri": "low",
            "spoiler": False,
            "autocrop": False,
            "tonemap": "preserve",
        }
        assert ar.rule_has_probe_matchers(rule) is False

    @pytest.mark.parametrize(
        "bad_spec",
        [
            "",
            "size>1G preset=anime10",  # missing arrow
            "-> preset=anime10",  # empty matchers
            "size>1G ->",  # empty actions
            "re:[unclosed -> preset=anime10",  # invalid regex
            "chat:notanumber -> preset=anime10",  # invalid chat id
            "size>1G -> tonemap=bogus",  # invalid tonemap
            "size>1G -> target=1K",  # target below 5MB min
            "size>1G -> pri=urgent",  # invalid priority
            "size>1G -> spoiler=maybe",  # invalid bool
            "size>1G -> unknown=123",  # unknown action
            "bogus:123 -> preset=anime10",  # unknown matcher
            're:"unclosed quote -> preset=anime10',  # unclosed quote
        ],
    )
    def test_parse_invalid_rules_rejected(self, bad_spec):
        with pytest.raises(ValueError):
            ar.parse_autorule_spec(bad_spec)


class TestAutorulePersistenceAndEvaluation:
    def test_ordered_persistence_roundtrip_and_delete(self, tmp_path):
        store = str(tmp_path / ".autorules.json")
        idx1, r1 = ar.add_autorule("chat:-1001 size>2G -> target=tg2g", path=store)
        idx2, r2 = ar.add_autorule("re:anime -> preset=anime10 pri=high", path=store)
        idx3, r3 = ar.add_autorule("height>=1080 -> autocrop=on", path=store)

        assert (idx1, idx2, idx3) == (1, 2, 3)
        loaded = ar.load_autorules(path=store)
        assert len(loaded) == 3
        assert loaded[0]["actions"] == {"target": "tg2g"}
        assert loaded[1]["actions"] == {"preset": "anime10", "pri": "high"}
        assert loaded[2]["actions"] == {"autocrop": True}

        removed = ar.delete_autorule(2, path=store)
        assert removed["actions"]["preset"] == "anime10"
        after = ar.load_autorules(path=store)
        assert len(after) == 2
        assert after[0]["actions"] == {"target": "tg2g"}
        assert after[1]["actions"] == {"autocrop": True}

        with pytest.raises(IndexError):
            ar.delete_autorule(0, path=store)
        with pytest.raises(IndexError):
            ar.delete_autorule(5, path=store)

        assert ar.clear_autorules(path=store) == 2
        assert ar.load_autorules(path=store) == []

    def test_save_triggers_mongo_mirror_on_default_path(self, tmp_path, monkeypatch):
        default_store = str(tmp_path / ".autorules.json")
        monkeypatch.setattr(ar, "AUTORULES_FILE", default_store)
        mirror_calls = []

        from bot.utils import db_utils

        monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda data, key: mirror_calls.append((key, data)))
        ar.add_autorule("size>1G -> target=tg2g")
        assert len(mirror_calls) == 1
        assert mirror_calls[0][0] == "autorules"
        assert "tg2g" in mirror_calls[0][1]

    def test_enqueue_vs_post_probe_and_explicit_override_precedence(self, tmp_path):
        store = str(tmp_path / ".autorules.json")
        # Rule #1: post-probe higher priority preset
        ar.add_autorule("height>=1080 dur>60m -> preset=svtav1 autocrop=on", path=store)
        # Rule #2: enqueue rule matching forwarded chat & size
        ar.add_autorule("chat:-100777 size>2G -> preset=fast720 target=tg2g spoiler=on pri=low", path=store)
        # Rule #3: regex rule setting tonemap and conflicting target
        ar.add_autorule("re:HDR10 -> tonemap=mobius target=500M", path=store)

        enqueue_ctx = {
            "chat_id": 123456789,
            "forward_from_chat_id": -100777,
            "filename": "Epic.Movie.2024.2160p.HDR10.mkv",
            "size_bytes": int(2.6 * 1024**3),
        }
        # Enqueue stage: Rule #1 deferred, Rules #2 and #3 evaluated; user explicitly passed -pre mobile_h264
        res_enq = ar.evaluate_autorules(
            enqueue_ctx,
            stage="enqueue",
            explicit_fields={"preset"},
            path=store,
        )
        assert len(res_enq["pending_probe_rules"]) == 1
        assert res_enq["pending_probe_rules"][0]["index"] == 1
        assert "preset" not in res_enq["actions"]  # explicit CLI flag protected
        assert "preset" in res_enq["skipped_explicit"]
        assert res_enq["actions"]["target"] == "tg2g"  # Rule #2 wins over Rule #3's 500M
        assert res_enq["actions"]["spoiler"] is True
        assert res_enq["actions"]["pri"] == "low"
        assert res_enq["actions"]["tonemap"] == "mobius"  # orthogonal action from Rule #3

        # Post-probe stage WITHOUT explicit preset: Rule #1 (higher order) wins preset over Rule #2!
        probe_ctx = dict(enqueue_ctx, height=2160, duration=5400.0)
        res_probe = ar.evaluate_autorules(probe_ctx, stage="post_probe", path=store)
        assert res_probe["actions"]["preset"] == "svtav1"
        assert res_probe["action_sources"]["preset"] == 1
        assert res_probe["actions"]["autocrop"] is True
        assert res_probe["actions"]["target"] == "tg2g"
        assert res_probe["actions"]["tonemap"] == "mobius"

        # Post-probe stage WITH explicit preset & autocrop: neither overridden
        res_probe_exp = ar.evaluate_autorules(
            probe_ctx,
            stage="post_probe",
            explicit_fields={"preset", "autocrop"},
            path=store,
        )
        assert "preset" not in res_probe_exp["actions"]
        assert "autocrop" not in res_probe_exp["actions"]
        assert res_probe_exp["actions"]["target"] == "tg2g"

    def test_apply_autorule_actions_to_meta(self):
        meta = {}
        applied = ar.apply_autorule_actions_to_meta(
            meta,
            {
                "preset": "anime10",
                "target": "tg2g",
                "spoiler": False,
                "pri": "high",
                "autocrop": True,
                "tonemap": "hable",
            },
            explicit_fields={"tonemap"},
        )
        assert meta["preset"] == "anime10"
        assert meta["target_size_bytes"] == 1920 * 1024 * 1024
        assert "tg2g" in meta["target_size_label"]
        assert meta["spoiler"] is False
        assert meta["priority"] == 2
        assert meta["autocrop"] is True
        assert "tonemap" not in meta
        assert "tonemap" not in applied

    def test_extract_message_context_pyrogram_and_telethon(self):
        pyro_msg = SimpleNamespace(
            chat=SimpleNamespace(id=11111),
            forward_from_chat=SimpleNamespace(id=-100555444),
            video=SimpleNamespace(file_name="Clip_1080p.mp4", file_size=750_000_000, height=1080, duration=1200),
            document=None,
        )
        p_ctx = ar.extract_message_autorule_context(pyro_msg)
        assert p_ctx["chat_id"] == 11111
        assert p_ctx["forward_from_chat_id"] == -100555444
        assert p_ctx["filename"] == "Clip_1080p.mp4"
        assert p_ctx["size_bytes"] == 750_000_000
        assert p_ctx["height"] == 1080
        assert p_ctx["duration"] == 1200.0

        tele_msg = SimpleNamespace(
            chat_id=22222,
            fwd_from=SimpleNamespace(from_id=SimpleNamespace(channel_id=987654321)),
            file=SimpleNamespace(name="Movie.mkv", size=3_000_000_000, height=None, duration=None),
        )
        t_ctx = ar.extract_message_autorule_context(tele_msg)
        assert t_ctx["chat_id"] == 22222
        assert t_ctx["forward_from_chat_id"] == -100987654321
        assert t_ctx["filename"] == "Movie.mkv"
        assert t_ctx["size_bytes"] == 3_000_000_000
        assert t_ctx["height"] is None
        assert t_ctx["duration"] is None

    def test_load_autorules_rejects_malformed_json_entries(self, tmp_path):
        import json

        store = tmp_path / ".autorules.json"
        payload = {
            "version": 1,
            "rules": [
                {"matchers": {"size": [{"op": ">", "bytes": "not_a_num"}]}, "actions": {"preset": "anime10"}},
                {"matchers": {"height": [{"op": "BOGUS", "value": 1080}]}, "actions": {"preset": "anime10"}},
                {"matchers": {"chat": [True]}, "actions": {"spoiler": True}},
                {"matchers": {"dur": [{"op": ">", "seconds": -5}]}, "actions": {"pri": "high"}},
                {"matchers": {"re": ["[unclosed"]}, "actions": {"spoiler": True}},
                {"matchers": {"size": [{"op": ">", "bytes": 1000}]}, "actions": {"unknown_action": "x"}},
                {"matchers": {"unknown_matcher": [1]}, "actions": {"spoiler": True}},
                {"matchers": {"size": [{"op": ">", "bytes": 1024}]}, "actions": {"spoiler": "yes_not_bool"}},
                # One valid rule must survive untouched
                {"matchers": {"size": [{"op": ">", "bytes": 1048576, "raw": "1M"}]}, "actions": {"spoiler": True}},
            ],
        }
        store.write_text(json.dumps(payload), encoding="utf-8")
        loaded = ar.load_autorules(path=str(store))
        assert len(loaded) == 1
        assert loaded[0]["actions"] == {"spoiler": True}

    def test_html_formatters_escape_and_show_pending(self, tmp_path):
        store = str(tmp_path / ".autorules.json")
        ar.add_autorule("re:<tag> -> spoiler=on", path=store)
        ar.add_autorule("height>=1080 -> preset=anime10", path=store)
        rules = ar.load_autorules(path=store)

        list_html = ar.format_autorule_list_html(rules)
        assert "&lt;tag&gt;" in list_html
        assert "[post-probe]" in list_html

        ctx = {"chat_id": 1, "forward_from_chat_id": None, "filename": "x<tag>.mkv", "size_bytes": 500, "height": None, "duration": None}
        ev = ar.evaluate_autorules(ctx, rules=rules, stage="all")
        test_html = ar.format_autorule_test_html(ctx, ev)
        assert "Matched Rules (1)" in test_html
        assert "Deferred Until Post-Probe (1)" in test_html
        assert "spoiler=on" in test_html


# ======================================================================
# 2. Rich Caption Template Engine & Smart Filename Cleaner
# ======================================================================


class TestCaptionTemplateEngine:
    def test_all_tokens_render_accurately(self):
        ctx = dict(ct.SAMPLE_CAPTION_CONTEXT, part_tag="[Part 1/2]", clean_title="A clean title")
        ctx.update({alias: ctx[key] for alias, key in ct.TOKEN_ALIASES.items()})
        tmpl = "\n".join(f"{tok}={{{tok}}}" for tok in ct.SUPPORTED_TOKENS)
        rendered = ct.render_caption_template(tmpl, ctx)
        for tok in ct.SUPPORTED_TOKENS:
            assert f"{tok}={ctx[tok]}" in rendered

    def test_non_eval_safety_blocks_attribute_and_code_injection(self):
        tmpl = (
            "{title} | {title.__class__.__mro__} | {__import__('os').system('echo pwn')} "
            "| {0.__class__} | {unknown_var}"
        )
        rendered = ct.render_caption_template(tmpl, {"title": "Safe Title"})
        assert rendered.startswith("Safe Title |")
        assert "object" not in rendered
        assert "str" not in rendered
        assert "{title.__class__.__mro__}" in rendered
        assert "{unknown_var}" in rendered

    def test_conditional_blocks_omit_cleanly_without_dangling_separators(self):
        tmpl = (
            "{title} {?season}S{season}{/season}{?episode}E{episode}{/episode}\n"
            "{res} | {?bitdepth}{bitdepth}{/bitdepth} | {?hdr}{hdr}{/hdr} | {acodec}\n"
            "{?preset}Preset: {preset}{/preset}\n"
            "{?mediainfo_link}MI: {mediainfo_link}{/mediainfo_link}"
        )
        rendered = ct.render_caption_template(
            tmpl,
            {
                "title": "Dune",
                "season": "",
                "episode": "",
                "res": "1080p",
                "bitdepth": "10-bit",
                "hdr": "",
                "acodec": "Opus",
                "preset": "",
                "mediainfo_link": "",
            },
        )
        assert rendered == "Dune\n1080p | 10-bit | Opus"

    def test_nested_conditional_blocks_and_empty_brackets_cleanup(self):
        tmpl = (
            "{title}{?season} S{season}{?episode}E{episode}{/episode}{/season} [{?hdr}{hdr}{/hdr}]\n"
            "{?part_tag}{part_tag} - {/part_tag}{res} · {vcodec}"
        )
        r1 = ct.render_caption_template(
            tmpl,
            {"title": "Show", "season": "02", "episode": "07", "hdr": "", "part_tag": "", "res": "1080p", "vcodec": "HEVC"},
        )
        assert r1 == "Show S02E07\n1080p · HEVC"

        r2 = ct.render_caption_template(
            tmpl,
            {"title": "Show", "season": "", "episode": "07", "hdr": "HDR10", "part_tag": "[Part 1/2]", "res": "1080p", "vcodec": "HEVC"},
        )
        assert r2 == "Show [HDR10]\n[Part 1/2] - 1080p · HEVC"

    def test_default_sample_template_with_minimal_metadata(self):
        rendered = ct.render_caption_template(
            ct.DEFAULT_SAMPLE_TEMPLATE,
            {"title": "Clip", "res": "720p", "vcodec": "HEVC"},
        )
        assert "Clip" in rendered
        assert "720p · HEVC" in rendered
        assert "🔊" not in rendered
        assert "📦" not in rendered
        assert "MediaInfo" not in rendered

        # No orphan `🎞` line when both res and vcodec are empty
        rendered_no_vid = ct.render_caption_template(
            ct.DEFAULT_SAMPLE_TEMPLATE,
            {"title": "AudioOnly", "in_size": "100 MiB", "out_size": "40 MiB"},
        )
        assert "🎞" not in rendered_no_vid
        assert "AudioOnly" in rendered_no_vid
        assert "100 MiB → 40 MiB" in rendered_no_vid

    def test_saved_pct_omitted_when_output_larger_than_input(self):
        ctx = ct.build_caption_context(
            filename="Clip.mkv",
            input_bytes=100_000_000,
            output_bytes=115_000_000,
        )
        assert ctx["saved_pct"] == ""
        rendered = ct.render_caption_template(ct.DEFAULT_SAMPLE_TEMPLATE, ctx)
        assert "--" not in rendered

    def test_validate_caption_template_syntax_and_unknowns(self):
        ok, unk, err = ct.validate_caption_template("{title} {?season}S{season}{/season}")
        assert ok is True
        assert unk == []
        assert err is None

        ok2, unk2, err2 = ct.validate_caption_template("{title} {bogus}")
        assert ok2 is True
        assert unk2 == ["bogus"]
        assert err2 is None

        ok3, _, err3 = ct.validate_caption_template("{?season}S{season}")
        assert ok3 is False
        assert "Unclosed" in err3

        ok4, _, err4 = ct.validate_caption_template("{?season}S{season}{/episode}")
        assert ok4 is False
        assert "Mismatched" in err4

        ok5, _, err5 = ct.validate_caption_template("hello {/season}")
        assert ok5 is False
        assert "Unexpected" in err5

    def test_utf16_clamping_ascii_and_surrogate_pair_emojis(self):
        long_ascii = "A" * 1500
        clamped_ascii = ct.render_caption_template("{title}", {"title": long_ascii})
        assert ct.utf16_len(clamped_ascii) <= 1020
        assert clamped_ascii.endswith("…")

        # Each 🎬 (U+1F3AC) is 2 UTF-16 code units; 600 emojis = 1200 UTF-16 units
        emoji_str = "🎬" * 600
        clamped_emoji = ct.clamp_caption_utf16(emoji_str, max_utf16=1020)
        assert ct.utf16_len(clamped_emoji) <= 1020
        assert clamped_emoji.endswith("…")
        # Must be valid UTF-8 / UTF-16 with no broken surrogates
        clamped_emoji.encode("utf-8")
        assert clamped_emoji.count("🎬") == 509  # 509 * 2 + 1 = 1019 <= 1020

        # Arabic + emoji mix
        mixed = ("فيلم رائع 🔥 " * 150).strip()
        clamped_mixed = ct.render_caption_template("{title}", {"title": mixed})
        assert ct.utf16_len(clamped_mixed) <= 1020

    def test_build_caption_context_from_media_profile(self):
        out_prof = {
            "width": 1920,
            "height": 800,  # autocropped widescreen 1080p
            "vcodec": "hevc",
            "bit_depth": 10,
            "color_transfer": "smpte2084",
            "duration": 3725.0,
            "audio_tracks": [
                {"codec_name": "opus", "language": "jpn"},
                {"codec_name": "aac", "language": "eng"},
                {"codec_name": "aac", "language": "und"},
            ],
            "subtitle_tracks": [
                {"codec_name": "ass", "language": "eng"},
                {"codec_name": "subrip", "language": "ara"},
            ],
        }
        ctx = ct.build_caption_context(
            filename="www.Site.com - My.Anime.S02E05.1080p.x264.mkv",
            output_filename="My.Anime.S02E05.1080p.x264.mkv",
            out_profile=out_prof,
            input_bytes=1_000_000_000,
            output_bytes=350_000_000,
            encode_seconds=185.0,
            preset="anime10",
            crc32_val="deadbeef",
            mediainfo_link="https://telegra.ph/test",
            part_tag="[Part 1/2]",
        )
        assert ctx["res"] == "1080p"
        assert ctx["vcodec"] == "HEVC"
        assert ctx["bitdepth"] == "10-bit"
        assert ctx["hdr"] == "HDR10"
        assert ctx["acodec"] == "Opus"
        assert ctx["alang"] == "jpn, eng"
        assert ctx["slang"] == "eng, ara"
        assert ctx["duration"] == "1:02:05"
        assert ctx["saved_pct"] == "65.0%"
        assert ctx["preset"] == "anime10"
        assert ctx["crc32"] == "DEADBEEF"
        assert ctx["mediainfo_link"] == "https://telegra.ph/test"
        assert ctx["part_tag"] == "[Part 1/2]"
        assert "www.Site.com" not in ctx["clean_name"]
        assert "x264" not in ctx["clean_name"]


class TestSmartFilenameCleaner:
    def test_strips_website_prefixes_and_mismatched_codecs(self):
        raw = "www.1TamilMV.org - Movie.Name.2024.1080p.WEB-DL.DDP5.1.x264.AAC.mkv"
        cleaned = ct.clean_filename(raw, target_vcodec="libx265")
        assert cleaned == "Movie Name 2024 1080p WEB-DL DDP5.1 AAC.mkv"

    def test_strips_stacked_promo_and_channel_handles(self):
        raw = "[www.SiteName.xyz] Free at MoviesHub - @MyChannel_HD - Cool___Show__S01E02__H.264 - @PromoChan.mp4"
        cleaned = ct.clean_filename(raw, target_vcodec="hevc")
        assert cleaned == "Cool Show S01E02.mp4"

    def test_strips_hevc_when_reencoding_to_h264_and_preserves_when_copy(self):
        raw = "Awesome.Film.2023.1080p.HEVC.x265.mkv"
        assert ct.clean_filename(raw, target_vcodec="libx264") == "Awesome Film 2023 1080p.mkv"
        assert "HEVC" in ct.clean_filename(raw, target_vcodec="copy")
        assert "HEVC" in ct.clean_filename(raw, target_vcodec=None)

    def test_preserves_arabic_unicode_and_dr_stone_title_dot(self):
        ar_name = "www.ArabSeed.com - فيلم.رائع.2024.1080p.x264.mp4"
        assert ct.clean_filename(ar_name, target_vcodec="libx265") == "فيلم رائع 2024 1080p.mp4"

        dr_stone = "Dr. Stone - 01 [1080p x264].mkv"
        assert ct.clean_filename(dr_stone, target_vcodec="libx265") == "Dr. Stone - 01 [1080p].mkv"

    def test_handles_underscored_domain_prefix_and_empty_brackets(self):
        raw = "Site.com_Download from Hub - [SubGroup] Title___01 [x264] ().mkv"
        cleaned = ct.clean_filename(raw, target_vcodec="libx265")
        assert cleaned == "[SubGroup] Title 01.mkv"

    def test_does_not_strip_real_dot_separated_titles_with_word_suffixes(self):
        assert (
            ct.clean_filename("The.Last.of.Us - S01E01.1080p.x264.mkv", target_vcodec="libx265")
            == "The Last of Us - S01E01 1080p.mkv"
        )
        assert ct.clean_filename("Attack.on.Titan.HD - 01.mkv") == "Attack on Titan HD - 01.mkv"
        assert ct.clean_filename("My.Show.HD_01.1080p.mkv") == "My Show HD 01 1080p.mkv"
        assert ct.clean_filename("Catch.Me - 01.mkv") == "Catch Me - 01.mkv"
        assert ct.clean_filename("Concert.Live - Part 1.mkv") == "Concert Live - Part 1.mkv"
        assert ct.clean_filename("Anime.TV - 01.mkv") == "Anime TV - 01.mkv"
        assert ct.clean_filename("Show - The.Last.of.Us.mkv") == "Show - The Last of Us.mkv"
        # Explicit www. / https:// prefixes with .tv / .live still stripped
        assert ct.clean_filename("www.MoviesHub.tv - Clip.mkv") == "Clip.mkv"
        assert ct.clean_filename("[www.Site.live] Clip.mkv") == "Clip.mkv"

    def test_never_returns_empty_on_all_junk_input(self):
        raw = "www.Site.com.mkv"
        cleaned = ct.clean_filename(raw, target_vcodec="libx265")
        assert cleaned.endswith(".mkv")
        assert len(cleaned) > 4


# ======================================================================
# 3. Phase B Integration & Wiring Tests (Commands, Queue, Transcode, Pipeline)
# ======================================================================


class _FakeReplyEvent:
    def __init__(self, sender_id=123456789, chat_id=123456789, reply_msg=None):
        self.sender_id = sender_id
        self.chat_id = chat_id
        self.is_reply = reply_msg is not None
        self._reply_msg = reply_msg
        self.replies = []
        self.deleted = False

    async def get_reply_message(self):
        return self._reply_msg

    async def reply(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(text=text, id=999)

    async def delete(self):
        self.deleted = True


class TestAutomationCommandHandlers:
    async def test_autorule_cmd_add_list_test_del_clear(self, monkeypatch):
        from bot.workers.handlers import automation

        sent = []

        async def _fake_reply(event, text, **kwargs):
            sent.append((text, kwargs))
            return SimpleNamespace(text=text)

        monkeypatch.setattr(automation, "reply_message", _fake_reply)

        ev = _FakeReplyEvent(sender_id=123456789)
        await automation.autorule_cmd(ev, "list")
        assert "0" in sent[-1][0]

        await automation.autorule_cmd(ev, "add chat:-100555 size>1G -> preset=anime10 target=tg2g spoiler=on")
        assert "Added Auto-Rule #1" in sent[-1][0]

        await automation.autorule_cmd(ev, "add height>=1080 -> autocrop=on")
        assert "Added Auto-Rule #2" in sent[-1][0]

        await automation.autorule_cmd(ev, "list")
        assert "preset=anime10" in sent[-1][0]
        assert "[post-probe]" in sent[-1][0]

        # Reply to a forwarded video document with /autorule test
        rep_media = SimpleNamespace(
            chat=SimpleNamespace(id=123456789),
            forward_from_chat=SimpleNamespace(id=-100555),
            video=None,
            document=SimpleNamespace(file_name="Anime_Ep01.mkv", file_size=2 * 1024**3),
        )
        ev_test = _FakeReplyEvent(sender_id=123456789, reply_msg=rep_media)
        await automation.autorule_cmd(ev_test, "test")
        assert "Matched Rules (1)" in sent[-1][0]
        assert "Deferred Until Post-Probe (1)" in sent[-1][0]
        assert "preset=anime10" in sent[-1][0]

        # Delete rule #1 and verify only #2 remains
        await automation.autorule_cmd(ev, "del 1")
        assert "Deleted Auto-Rule #1" in sent[-1][0]
        assert len(ar.load_autorules()) == 1

        # Clear remaining rules
        await automation.autorule_cmd(ev, "clear")
        assert "Cleared <code>1</code>" in sent[-1][0]
        assert ar.load_autorules() == []

    async def test_capfmt_and_cleanname_commands_persist_in_settings(self, monkeypatch, tmp_path):
        from bot.config import _bot
        from bot.workers.handlers import automation, settings

        sent = []

        async def _fake_reply(event, text, **kwargs):
            sent.append((text, kwargs))
            return SimpleNamespace(text=text)

        monkeypatch.setattr(automation, "reply_message", _fake_reply)
        ev = _FakeReplyEvent(sender_id=123456789)

        # /capfmt show default
        await automation.capfmt_cmd(ev, "show")
        assert "Default built-in captioner" in sent[-1][0]

        # /capfmt set invalid template rejected
        await automation.capfmt_cmd(ev, "set {?season}unclosed")
        assert "Invalid Template" in sent[-1][0]
        assert _bot.caption_template == ""

        # /capfmt set valid template persisted
        await automation.capfmt_cmd(ev, r"set 🎬 {title}\n{?res}🎞 {res}{/res}")
        assert "Caption Template Saved" in sent[-1][0]
        assert "\n" in _bot.caption_template

        # /capfmt test uses last_caption_context when available
        _bot.last_caption_context = {"title": "LiveJob", "res": "2160p"}
        await automation.capfmt_cmd(ev, "test")
        assert "LiveJob" in sent[-1][0]
        assert "2160p" in sent[-1][0]
        assert "latest encode" in sent[-1][0]

        # /cleanname on persists
        await automation.cleanname_cmd(ev, "on")
        assert _bot.clean_filename_enabled is True

        # Simulate restart by wiping in-memory state and reloading from .settings.json
        _bot.caption_template = ""
        _bot.clean_filename_enabled = False
        settings.init_settings_on_startup()
        assert "🎬 {title}" in _bot.caption_template
        assert _bot.clean_filename_enabled is True

        # /capfmt reset & /cleanname off
        await automation.capfmt_cmd(ev, "reset")
        assert _bot.caption_template == ""
        await automation.cleanname_cmd(ev, "off")
        assert _bot.clean_filename_enabled is False


class TestQueueAndTranscodeAutoruleIntegration:
    async def test_pencode_applies_enqueue_autorules_respects_explicit_flags_and_persists_meta(self, monkeypatch):
        from bot.config import _bot
        from bot.workers.handlers import queue as q_mod

        # Seed ordered rules:
        # #1 matches forwarded channel & >2G -> preset=anime10 target=tg2g spoiler=on pri=high autocrop=on tonemap=hable
        # #2 probe-only rule -> must NOT fire at enqueue
        ar.add_autorule(
            "chat:-100888 size>2G -> preset=anime10 target=tg2g spoiler=on pri=high autocrop=on tonemap=hable"
        )
        ar.add_autorule("height>=1080 -> preset=svtav1")

        # Seed existing active job (pos 0) and normal job (pos 1) to test pri=high lane insertion!
        _bot.queue[(123456789, 1)] = ["active.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]
        _bot.queue[(123456789, 2)] = ["normal.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]

        async def _noop_save(*a, **kw):
            return None

        monkeypatch.setattr(q_mod, "save2db", _noop_save)
        monkeypatch.setattr(q_mod.tg_gate, "send_status_message", lambda *a, **kw: _noop_save())
        monkeypatch.setattr(q_mod.tg_gate, "execute", lambda *a, **kw: _noop_save())

        # Case 1: Forwarded video with NO CLI flags -> all enqueue autorules apply & jumps to pos 1 (HIGH pri)!
        msg1 = SimpleNamespace(
            id=10,
            from_user=SimpleNamespace(id=123456789),
            chat=SimpleNamespace(id=123456789),
            forward_from_chat=SimpleNamespace(id=-100888),
            video=SimpleNamespace(
                file_name="Big_Movie.mkv",
                file_size=int(2.6 * 1024**3),
                file_unique_id="uid_big_1",
                duration=3600,
                height=1080,
            ),
            document=None,
        )
        ok1 = await q_mod.pencode(msg1)
        assert ok1 is True
        qid1 = (123456789, 10)
        assert list(_bot.queue.keys())[1] == qid1  # HIGH priority inserted right after active job
        m1 = _bot.queue_meta[qid1]
        assert m1["preset"] == "anime10"  # NOT svtav1 (height>=1080 deferred to post-probe!)
        assert m1["target_size_bytes"] == 1920 * 1024 * 1024
        assert m1["spoiler"] is True
        assert m1["priority"] == 2
        assert m1["autocrop"] is True
        assert m1["tonemap"] == "hable"
        assert m1["source_chat_id"] == 123456789
        assert m1["forward_from_chat_id"] == -100888
        assert "explicit_fields" not in m1

        # Case 2: Same channel/size WITH explicit CLI flags `-pre fast720 -pri low -tonemap off`
        msg2 = SimpleNamespace(
            id=11,
            from_user=SimpleNamespace(id=123456789),
            chat=SimpleNamespace(id=123456789),
            forward_from_chat=SimpleNamespace(id=-100888),
            video=SimpleNamespace(
                file_name="Big_Movie_2.mkv",
                file_size=int(2.6 * 1024**3),
                file_unique_id="uid_big_2",
                duration=3600,
                height=1080,
            ),
            document=None,
        )
        ok2 = await q_mod.pencode(msg2, args="-pre fast720 -pri low -tonemap off", sender_id=123456789)
        assert ok2 is True
        qid2 = (123456789, 11)
        m2 = _bot.queue_meta[qid2]
        assert m2["preset"] == "fast720"  # explicit flag preserved
        assert m2["priority"] == 0  # explicit -pri low preserved
        assert m2["tonemap"] == "off"  # explicit -tonemap off preserved
        assert m2["target_size_bytes"] == 1920 * 1024 * 1024  # non-overridden autorule still applied!
        assert m2["spoiler"] is True
        assert m2["autocrop"] is True
        assert set(m2["explicit_fields"]) == {"preset", "pri", "tonemap"}

    async def test_post_probe_autorules_across_restart_and_explicit_protection(self, tmp_path, monkeypatch):
        from bot.config import _bot
        from bot.workers.auto import transcode as tc

        # Rule #1 (higher priority, post-probe): 1080p+ & >60m -> preset=svtav1 autocrop=on spoiler=off
        # Rule #2 (lower priority, enqueue): chat:-100888 -> preset=fast720 spoiler=on
        ar.add_autorule("chat:-100888 height>=1080 dur>60m -> preset=svtav1 autocrop=on spoiler=off")
        ar.add_autorule("chat:-100888 -> preset=fast720 spoiler=on")

        dl_file = tmp_path / "movie.mkv"
        dl_file.write_bytes(b"\x00" * 4096)

        async def _fake_probe(path):
            return {"width": 3840, "height": 2160, "duration": 5400.0}

        monkeypatch.setattr(tc, "probe_media_details", _fake_probe)

        # Simulate persisted queue_meta restored after restart (no explicit flags)
        qid1 = (123456789, 101)
        _bot.queue_meta[qid1] = {
            "source_chat_id": 123456789,
            "forward_from_chat_id": -100888,
            "preset": "fast720",
            "spoiler": True,
        }
        applied1, note1, src_meta1, qm1 = await tc._evaluate_post_probe_autorules(
            qid1,
            chat_id=123456789,
            name="movie.mkv",
            dl=str(dl_file),
            src_meta=None,
            input_duration=5400.0,
        )
        assert applied1["preset"] == "svtav1"  # Rule #1 overrides enqueue Rule #2
        assert applied1["autocrop"] is True
        assert applied1["spoiler"] is False
        assert qm1["preset"] == "svtav1"
        assert qm1["spoiler"] is False
        assert "preset=svtav1" in note1
        assert src_meta1["height"] == 2160

        # Simulate job where user explicitly passed `-pre mobile_h264 -spoiler`
        qid2 = (123456789, 102)
        _bot.queue_meta[qid2] = {
            "source_chat_id": 123456789,
            "forward_from_chat_id": -100888,
            "preset": "mobile_h264",
            "spoiler": True,
            "explicit_fields": ["preset", "spoiler"],
        }
        applied2, _, _, qm2 = await tc._evaluate_post_probe_autorules(
            qid2,
            chat_id=123456789,
            name="movie.mkv",
            dl=str(dl_file),
            src_meta={"width": 3840, "height": 2160, "duration": 5400.0},
            input_duration=5400.0,
        )
        assert "preset" not in applied2
        assert "spoiler" not in applied2
        assert applied2["autocrop"] is True
        assert qm2["preset"] == "mobile_h264"
        assert qm2["spoiler"] is True


class TestCaptionAndCleannamePipelineWiring:
    async def test_cleanname_and_custom_caption_in_serial_and_overlapped_context(self, tmp_path, monkeypatch):
        from bot.config import _bot
        from bot.utils import bot_utils, media_profile
        from bot.workers.auto import pipeline as pl
        from bot.workers.auto import transcode as tc
        from bot.workers.uploaders import coordinator as coord

        # 1. Smart Filename Cleaner wiring
        raw_name = "www.Site.com - Free at Hub - My.Movie.2024.1080p.x264.mkv"
        hevc_cmd = 'ffmpeg -i "{}" -c:v libx265 -crf 24 "{}" -y'
        _bot.clean_filename_enabled = False
        assert tc._resolve_effective_parse_name(raw_name, hevc_cmd) == raw_name
        _bot.clean_filename_enabled = True
        assert tc._resolve_effective_parse_name(raw_name, hevc_cmd) == "My Movie 2024 1080p.mkv"
        # Explicit `-n` direct override is never touched
        assert tc._resolve_effective_parse_name(raw_name, hevc_cmd, direct_override="forced.mkv") == raw_name

        # 2. Custom /capfmt caption builder skips crc32/mediainfo when unused and caches last_caption_context
        out_file = tmp_path / "My Movie 2024 1080p.mkv"
        out_file.write_bytes(b"\x00" * 2048)

        crc_calls = []
        info_calls = []

        async def _fake_crc(p):
            crc_calls.append(p)
            return "CAFEBABE"

        async def _fake_info(p):
            info_calls.append(p)
            return "https://telegra.ph/mi"

        async def _fake_probe_prof(p, **kw):
            return {
                "width": 1920,
                "height": 1080,
                "vcodec": "hevc",
                "bit_depth": 10,
                "color_transfer": "smpte2084",
                "duration": 1500.0,
                "audio_tracks": [{"codec_name": "opus", "language": "jpn"}],
                "subtitle_tracks": [{"codec_name": "ass", "language": "eng"}],
            }

        monkeypatch.setattr(bot_utils, "crc32", _fake_crc)
        monkeypatch.setattr(tc, "info", _fake_info)
        monkeypatch.setattr(media_profile, "probe_media_profile", _fake_probe_prof)

        _bot.caption_template = (
            "🎬 {title}{?part_tag} {part_tag}{/part_tag}\n"
            "🎞 {res} · {vcodec} {bitdepth}{?hdr} · {hdr}{/hdr}\n"
            "📦 {in_size} → {out_size} (-{saved_pct})"
        )
        pcap, cap_ctx, cap_tmpl = await tc._build_effective_job_caption(
            name=raw_name,
            fname=out_file.name,
            out=str(out_file),
            title="My Movie",
            sn=None,
            epi=None,
            ani=False,
            v=None,
            f=None,
            n=None,
            param_file="ffmpeg.txt",
            parse_extra={},
            src_meta=None,
            input_bytes=10_000_000,
            output_bytes=4_000_000,
            encode_seconds=95.0,
            preset_name="anime10",
            nani=hevc_cmd,
            smart_remuxed=False,
        )
        assert crc_calls == []
        assert info_calls == []
        assert "🎬 My Movie" in pcap
        assert "1080p · HEVC 10-bit · HDR10" in pcap
        assert "(-60.0%)" in pcap
        assert ct.utf16_len(pcap) <= 1020
        assert _bot.last_caption_context["title"] == "My Movie"

        # 3. Overlapped Stage 3 UploadJobContext freezes caption_template & caption_context
        ctx = pl.UploadJobContext(
            queue_id=(1, 2),
            chat_id=1,
            target_chat_id=1,
            target_c_id=1,
            enc_id="1:2",
            name=raw_name,
            fname=out_file.name,
            out=str(out_file),
            caption=pcap,
            caption_template=cap_tmpl,
            caption_context=cap_ctx,
            autorule_note="preset=anime10",
        )
        assert ctx.caption == pcap
        assert ctx.caption_template == cap_tmpl
        assert ctx.caption_context["title"] == "My Movie"
        with pytest.raises(TypeError):
            ctx.caption_context["title"] = "mutated"  # frozen MappingProxyType

        # 4. Split upload in coordinator.py dynamically renders `{part_tag}` per part!
        uploaded_caps = []

        class _FakeTGUploader:
            def __init__(self, sender_id, enc_id):
                self.is_cancelled = False
                self.upload_error = None
                self.part_label = None

            async def start(self, chat_id, path, reply_msg, thumb, caption, message, **kw):
                uploaded_caps.append(caption)
                return SimpleNamespace(id=len(uploaded_caps))

        p1 = tmp_path / "part1.mkv"
        p2 = tmp_path / "part2.mkv"
        p1.write_bytes(b"1")
        p2.write_bytes(b"2")

        from bot.utils import sample_utils

        monkeypatch.setattr(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 100)

        async def _fake_split(fp, sd):
            return [str(p1), str(p2)]

        monkeypatch.setattr(sample_utils, "split_file_for_telegram_limit", _fake_split)
        monkeypatch.setattr(coord, "TelegramUploader", _FakeTGUploader)

        res = await coord.upload_to_all(
            filepath=str(out_file),
            chat_id=1,
            reply_msg=None,
            thumb="",
            caption=pcap,
            message=None,
            sender_id=1,
            _id="1:2",
            targets=["telegram"],
            caption_template=ctx.caption_template,
            caption_context=ctx.caption_context,
        )
        assert res.telegram is not None and res.telegram.success is True
        assert res.telegram.part_count == 2
        assert uploaded_caps[0].startswith("🎬 My Movie [Part 1/2]")
        assert uploaded_caps[1].startswith("🎬 My Movie [Part 2/2]")

    async def test_db_utils_and_boot_restore_and_main_registration(self, monkeypatch):
        from pathlib import Path

        from bot.utils import db_utils

        updates = []
        fake_filterdb = SimpleNamespace(
            update_one=lambda flt, upd, upsert=False: updates.append((flt, upd, upsert))
        )
        monkeypatch.setattr(db_utils, "database", "mongodb://fake")
        monkeypatch.setattr(db_utils, "filterdb", fake_filterdb)

        await db_utils.save2db2('{"version": 1, "rules": []}', "autorules")
        assert len(updates) == 1
        assert "autorules" in updates[0][1]["$set"]

        before_src = Path("bot/startup/before.py").read_text(encoding="utf-8")
        assert 'load_db(filterdb, "autorules", ".autorules.json")' in before_src

        main_src = Path("bot/__main__.py").read_text(encoding="utf-8")
        for cmd_name in ('"autorule"', '"capfmt"', '"cleanname"'):
            assert cmd_name in main_src
