"""Pure policy and conversion tests for the opt-in AV1 trial."""
import shlex
import unittest

from bot.utils.av1_trial import (
    TRIAL_CADENCE_NAME,
    TRIAL_CADENCE_TEMPLATE,
    TRIAL_LOW_WORKERS_NAME,
    TRIAL_LOW_WORKERS_TEMPLATE,
    TRIAL_NAME,
    TRIAL_TEMPLATE,
    build_reference_hevc_fallback,
    is_trial_template,
    source_qualifies,
    trial_source_geometry_class,
    trial_source_rejection_detail,
    trial_source_research_classes,
)
from bot.utils.av1_admission import lower_measured_av1_parallelism, measured_scaled_av1_floor, optional_av1_retry_command


HD = {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p",
      "bit_depth": 8, "fps": 30.0, "rotation": 0,
      "is_hdr": False, "field_order": "progressive"}


class TestTrialPolicy(unittest.TestCase):
    def test_exact_opt_in_and_source_recognizer(self):
        self.assertTrue(is_trial_template(TRIAL_NAME, TRIAL_TEMPLATE))
        self.assertFalse(is_trial_template(TRIAL_NAME, TRIAL_TEMPLATE.replace("43", "42")))
        self.assertFalse(is_trial_template("custom", TRIAL_TEMPLATE))
        self.assertTrue(source_qualifies(HD))
        for changes in ({"vcodec": "hevc"}, {"fps": 60.0}, {"rotation": 90}, {"is_hdr": True},
                        {"width": 3840, "height": 2160}, {"bit_depth": 10}):
            with self.subTest(changes=changes):
                self.assertFalse(source_qualifies(dict(HD, **changes)))
        self.assertFalse(source_qualifies(None))

    def test_nominal_rate_above_trial_range_rejected_despite_average_30(self):
        cmd = shlex.split(TRIAL_TEMPLATE.format("in.mp4", "out.mkv"))
        for nominal in ("60/1", "60000/1001", "30001/1000"):
            with self.subTest(nominal=nominal):
                profile = dict(HD, avg_frame_rate="30/1", r_frame_rate=nominal)
                self.assertFalse(source_qualifies(profile))
                self.assertIsNone(measured_scaled_av1_floor(cmd, profile))

    def test_nominal_rate_in_range_or_unknown_retains_existing_trial_policy(self):
        for nominal in ("30/1", "30000/1001", "0/0", None, "N/A"):
            with self.subTest(nominal=nominal):
                self.assertTrue(source_qualifies(dict(HD, r_frame_rate=nominal)))

    def test_selected_raw_rate_conflicts_cannot_admit_the_trial(self):
        base = dict(HD, r_frame_rate="30/1", avg_frame_rate="30/1",
                    format={"format_name": "matroska,webm"})
        cases = [
            ({"r_frame_rate": "60/1", "avg_frame_rate": "30/1"}, False, False, "nominal_frame_rate"),
            ({"r_frame_rate": "30001/1000"}, False, False, "nominal_frame_rate"),
            ({"r_frame_rate": "30/1", "avg_frame_rate": "60/1"}, False, False, "frame_rate"),
            ({"avg_frame_rate": "24/1"}, False, False, "frame_rate"),
            ({"r_frame_rate": "30000/1001", "avg_frame_rate": "30000/1001"}, True, False, "cadence_scope"),
            ({"r_frame_rate": "30/1", "avg_frame_rate": "30/1"}, True, True, "stream_layout_or_recipe"),
            ({}, True, True, "stream_layout_or_recipe"),
            ({"r_frame_rate": "0/0", "avg_frame_rate": "N/A"}, True, False, "cadence_scope"),
        ]
        for raw, ordinary, cadence, detail in cases:
            with self.subTest(raw=raw):
                stream = {"time_base": "1/1000", "field_order": "progressive", **raw}
                profile = dict(base, video_streams=[stream])
                for template in (TRIAL_TEMPLATE, TRIAL_LOW_WORKERS_TEMPLATE):
                    self.assertEqual(source_qualifies(profile, template), ordinary)
                self.assertEqual(source_qualifies(profile, TRIAL_CADENCE_TEMPLATE), cadence)
                self.assertEqual(trial_source_rejection_detail(profile, TRIAL_CADENCE_TEMPLATE), detail)

        for average in ("24/1", "60000/1001", "30001/1000"):
            with self.subTest(average=average):
                profile = dict(base, avg_frame_rate=average)
                self.assertFalse(source_qualifies(profile))
                self.assertEqual(trial_source_rejection_detail(profile), "frame_rate")

        # Research categories use the same raw nominal evidence, without
        # exposing the stream's raw value or claiming admission.
        profile = dict(base, width=1280, height=720,
                       video_streams=[{"r_frame_rate": "60000/1001"}])
        self.assertEqual(trial_source_research_classes(profile)[1], "nominal_above_30")

    def test_raw_selected_source_contradictions_cannot_admit_trial(self):
        base = dict(HD, r_frame_rate="30/1", avg_frame_rate="30/1",
                    format={"format_name": "matroska,webm"})
        rejected = [
            ({"width": 3840, "height": 2160}, "geometry"),
            ({"width": "1920"}, "geometry"),
            ({"codec_name": "hevc"}, "codec"),
            ({"pix_fmt": "yuv420p10le"}, "pixel_format_or_depth"),
            ({"bits_per_raw_sample": "10"}, "pixel_format_or_depth"),
            ({"color_transfer": "smpte2084"}, "hdr"),
            ({"color_transfer": "arib-std-b67"}, "hdr"),
            ({"side_data_list": [{"rotation": 90}]}, "rotation"),
            ({"tags": {"rotate": "-90"}}, "rotation"),
            ({"tags": {"rotate": "invalid"}}, "rotation"),
            ({"disposition": {"attached_pic": 1}}, "stream_layout_or_recipe"),
            ({"codec_type": "audio"}, "stream_layout_or_recipe"),
        ]
        for raw, reason in rejected:
            with self.subTest(raw=raw):
                stream = {"time_base": "1/1000", "field_order": "progressive",
                          "codec_type": "video", **raw}
                source = dict(base, video_streams=[stream])
                for template in (TRIAL_TEMPLATE, TRIAL_LOW_WORKERS_TEMPLATE, TRIAL_CADENCE_TEMPLATE):
                    self.assertFalse(source_qualifies(source, template))
                    self.assertEqual(trial_source_rejection_detail(source, template), reason)
        for raw in ({}, {"width": 1920, "height": 1080, "codec_name": "h264",
                         "pix_fmt": "yuv420p", "bits_per_raw_sample": "8",
                         "color_transfer": "bt709", "tags": {"rotate": "0"},
                         "side_data_list": [{"rotation": 0}],
                         "disposition": {"attached_pic": 0}}):
            source = dict(base, video_streams=[{"time_base": "1/1000",
                          "field_order": "progressive", **raw}])
            for template in (TRIAL_TEMPLATE, TRIAL_LOW_WORKERS_TEMPLATE, TRIAL_CADENCE_TEMPLATE):
                self.assertTrue(source_qualifies(source, template))

    def test_optional_av1_retry_rejects_conflicting_selected_source_metadata(self):
        cmd = shlex.split(
            "ffmpeg -threads 2 -i in.mkv -vf "
            "\"scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4\" "
            "-filter_threads 2 -c:v libsvtav1 -preset 9 -crf 38 -pix_fmt yuv420p10le "
            "-threads 2 -svtav1-params lp=1:lookahead=8 -map 0:V:0 out.mkv"
        )
        memory = {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
                  "effective_limit_bytes": 1024**3, "available_bytes": 600 * 1024**2}
        raw = {"width": 1920, "height": 1080, "codec_name": "h264", "pix_fmt": "yuv420p",
               "r_frame_rate": "30/1", "avg_frame_rate": "30/1", "field_order": "progressive"}
        for change in (
            {"width": 3840, "height": 2160}, {"codec_name": "hevc"},
            {"pix_fmt": "yuv420p10le"}, {"bits_per_raw_sample": "10"},
            {"r_frame_rate": "60/1"}, {"avg_frame_rate": "60/1"},
            {"disposition": {"attached_pic": 1}},
        ):
            with self.subTest(change=change):
                source = dict(HD, video_streams=[dict(raw, **change)])
                # The optional gate must not change foreground admission behavior.
                assert measured_scaled_av1_floor(cmd, source) == 512 * 1024**2
                for auto in (True, False):
                    chosen, reason = optional_av1_retry_command(cmd, source, memory, auto_tune=auto)
                    assert chosen is None and "conflicting source metadata" in reason
                larger = dict(memory, effective_limit_bytes=2 * 1024**3)
                assert optional_av1_retry_command(cmd, source, larger, auto_tune=True) == (cmd, None)
        for source in (HD, dict(HD, video_streams=[raw]),
                       dict(HD, video_streams=[{"avg_frame_rate": "0/0"}])):
            assert optional_av1_retry_command(cmd, source, memory, auto_tune=True) == (cmd, None)

    def test_known_anamorphic_pixels_do_not_admit_square_pixel_trial(self):
        base = dict(HD, r_frame_rate="30/1", avg_frame_rate="30/1",
                    format={"format_name": "matroska,webm"})
        for flat, raw, qualifies in (
            (None, "4:3", False), (None, "2:1", False),
            ("3:4", "1:1", False), ("1:1", "3:4", False),
            (None, "1:1", True), ("1:1", "N/A", True),
            (None, "0:1", True), (None, None, True),
        ):
            with self.subTest(flat=flat, raw=raw):
                stream = {"time_base": "1/1000", "field_order": "progressive",
                          "sample_aspect_ratio": raw}
                source = dict(base, sample_aspect_ratio=flat, video_streams=[stream])
                for template in (TRIAL_TEMPLATE, TRIAL_LOW_WORKERS_TEMPLATE, TRIAL_CADENCE_TEMPLATE):
                    self.assertEqual(source_qualifies(source, template), qualifies)
                    if not qualifies:
                        self.assertEqual(trial_source_rejection_detail(source, template), "aspect_ratio")

    def test_rejected_geometry_classes_are_fixed_and_bounded(self):
        cases = [
            (1280, 720, "landscape_720_or_less"),
            (1920, 800, "landscape_hd_wide"),
            (1440, 1080, "landscape_hd_other"),
            (2560, 1440, "landscape_qhd"),
            (3840, 2160, "landscape_uhd"),
            (7680, 4320, "landscape_larger"),
            (1080, 1920, "portrait_hd"),
            (2160, 3840, "portrait_large"),
            (1080, 1080, "square"),
            (False, 1080, "unknown"),
            (0, 1080, "unknown"),
            (20000, 1080, "unknown"),
            ("private-value", 1080, "unknown"),
        ]
        for width, height, expected in cases:
            with self.subTest(expected=expected):
                profile = dict(HD, width=width, height=height, path="private-path")
                self.assertEqual(trial_source_geometry_class(profile), expected)
        self.assertEqual(trial_source_geometry_class(None), "unknown")

    def test_geometry_research_classes_are_bounded_and_do_not_admit(self):
        cases = [
            (dict(HD, width=640, height=360, fps=60), ("up_to_360", "above_30", "h264_8bit")),
            (dict(HD, width=854, height=480, fps=24), ("up_to_480", "below_30", "h264_8bit")),
            (dict(HD, width=1280, height=720, r_frame_rate="60000/1001"), ("up_to_720", "nominal_above_30", "h264_8bit")),
            (dict(HD, width=1280, height=720, vcodec="hevc", pix_fmt="yuv420p10le", bit_depth=10),
             ("up_to_720", "around_30", "hevc_10bit")),
            (dict(HD, width=1280, height=720, fps=float("nan"), vcodec="private-codec"),
             ("up_to_720", "unknown", "other")),
            (dict(HD, width=1920, height=800), ("other_geometry", "around_30", "h264_8bit")),
            (dict(HD, width="private-width", height=800, fps=True, vcodec=None),
             ("unknown", "unknown", "unknown")),
            (None, ("unknown", "unknown", "unknown")),
        ]
        for profile, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(trial_source_research_classes(profile), expected)
                self.assertFalse(source_qualifies(profile))

    def test_rejection_detail_is_bounded_and_does_not_admit(self):
        controls = [
            (None, "profile_unavailable"),
            (dict(HD, width=1280, height=720), "geometry"),
            (dict(HD, vcodec="hevc"), "codec"),
            (dict(HD, bit_depth=10), "pixel_format_or_depth"),
            (dict(HD, fps=24.0), "frame_rate"),
            (dict(HD, fps=30.0, avg_frame_rate="30/1", r_frame_rate="60/1"), "nominal_frame_rate"),
            (dict(HD, fps=30.0, r_frame_rate="60000/1001"), "nominal_frame_rate"),
            (dict(HD, fps=float("nan")), "frame_rate"),
            (dict(HD, rotation=90), "rotation"),
            (dict(HD, color_transfer="smpte2084"), "hdr"),
            (dict(HD, interlaced=True), "field_order"),
            (dict(HD, field_order="tt"), "field_order"),
            (dict(HD, vcodec="private-source-id"), "codec"),
        ]
        for profile, detail in controls:
            with self.subTest(detail=detail):
                self.assertFalse(source_qualifies(profile))
                self.assertEqual(trial_source_rejection_detail(profile), detail)
        # This helper is not an admission predicate and never replaces the gate.
        self.assertTrue(source_qualifies(HD))
        self.assertEqual(trial_source_rejection_detail(HD), "stream_layout_or_recipe")

    def test_raw_primary_field_order_rejected_even_without_flattened_field(self):
        for order in ("tb", "tt", "bt", "bb"):
            with self.subTest(order=order):
                profile = dict(HD, video_streams=[{"codec_type": "video", "field_order": order}])
                self.assertFalse(source_qualifies(profile))
                self.assertEqual(trial_source_rejection_detail(profile), "field_order")
        for order in ("progressive", "unknown", None):
            profile = dict(HD, video_streams=[{"codec_type": "video", "field_order": order}])
            self.assertTrue(source_qualifies(profile))

    def test_low_workers_exact_distinct_opt_in_and_same_floor(self):
        self.assertTrue(is_trial_template(TRIAL_LOW_WORKERS_NAME, TRIAL_LOW_WORKERS_TEMPLATE))
        self.assertFalse(is_trial_template(TRIAL_NAME, TRIAL_LOW_WORKERS_TEMPLATE))
        self.assertFalse(is_trial_template(TRIAL_LOW_WORKERS_NAME, TRIAL_TEMPLATE))
        self.assertFalse(is_trial_template(TRIAL_LOW_WORKERS_NAME, TRIAL_LOW_WORKERS_TEMPLATE.replace("43", "42")))
        self.assertFalse(is_trial_template("custom", TRIAL_LOW_WORKERS_TEMPLATE))
        cmd = shlex.split(TRIAL_LOW_WORKERS_TEMPLATE.format("in.mkv", "out.mkv"))
        self.assertEqual(measured_scaled_av1_floor(cmd, HD), 576 * 1024**2)
        fractional = dict(HD, fps=30000 / 1001, r_frame_rate="30000/1001", avg_frame_rate="30000/1001")
        self.assertEqual(measured_scaled_av1_floor(cmd, fractional), 576 * 1024**2)
        self.assertIsNone(measured_scaled_av1_floor(cmd, dict(HD, r_frame_rate="60/1", avg_frame_rate="30/1")))
        self.assertIsNone(measured_scaled_av1_floor(cmd, dict(HD, video_streams=[{"field_order": "tb"}])))
        for flag in ("-threads:v", "-filter_threads"):
            mixed = cmd.copy()
            mixed[mixed.index(flag) + 1] = "2"
            self.assertIsNone(measured_scaled_av1_floor(mixed, HD))

    def test_cadence_trial_requires_measured_matroska_scope_and_exact_pair(self):
        profile = dict(HD, format={"format_name": "matroska,webm"},
                       video_streams=[{"time_base": "1/1000", "field_order": "progressive"}],
                       r_frame_rate="30/1", avg_frame_rate="30/1")
        self.assertTrue(is_trial_template(TRIAL_CADENCE_NAME, TRIAL_CADENCE_TEMPLATE))
        self.assertFalse(is_trial_template(TRIAL_LOW_WORKERS_NAME, TRIAL_CADENCE_TEMPLATE))
        self.assertTrue(source_qualifies(profile, TRIAL_CADENCE_TEMPLATE))
        self.assertFalse(source_qualifies(HD, TRIAL_CADENCE_TEMPLATE))
        self.assertEqual(trial_source_rejection_detail(HD, TRIAL_CADENCE_TEMPLATE), "cadence_scope")
        base = shlex.split(TRIAL_CADENCE_TEMPLATE.format("in.mkv", "out.mkv"))
        self.assertEqual(measured_scaled_av1_floor(base, profile), 576 * 1024**2)
        self.assertIsNone(lower_measured_av1_parallelism(base, profile))
        memory = {"source": "cgroup_v2", "explicit_limit": True,
                  "stat_complete": True, "effective_limit_bytes": 1024**3,
                  "available_bytes": 800 * 1024**2}
        accepted, _ = optional_av1_retry_command(base, profile, memory, auto_tune=True)
        self.assertIsNone(accepted)
        workers2 = base.copy()
        workers2[workers2.index("-threads:v") + 1] = "2"
        workers2[workers2.index("-filter_threads") + 1] = "2"
        self.assertEqual(measured_scaled_av1_floor(workers2, profile), 576 * 1024**2)
        for changes in (
            {"format": {"format_name": "mov,mp4"}},
            {"video_streams": [{"time_base": "1/90000", "field_order": "progressive"}]},
            {"video_streams": [{"time_base": "1/1000", "field_order": "tb"}]},
            {"r_frame_rate": "60/1"}, {"avg_frame_rate": "30000/1001"},
        ):
            self.assertIsNone(measured_scaled_av1_floor(base, dict(profile, **changes)))
        for extra in (["-fps_mode", "passthrough"], ["-enc_time_base", "1:1000"],
                      ["-f", "mp4"], ["-copyts"], ["-ss", "1"]):
            cmd = base[:-2] + extra + base[-2:]
            self.assertIsNone(measured_scaled_av1_floor(cmd, profile))
        wrong_output = base.copy()
        wrong_output[-2] = "out.mp4"
        self.assertIsNone(measured_scaled_av1_floor(wrong_output, profile))
        other_profile = base.copy()
        other_profile[other_profile.index("-crf") + 1] = "38"
        self.assertIsNone(measured_scaled_av1_floor(other_profile, profile))
        mixed = base.copy()
        mixed[mixed.index("-filter_threads") + 1] = "2"
        self.assertIsNone(measured_scaled_av1_floor(mixed, profile))
        fallback = build_reference_hevc_fallback(mixed, profile)
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback[fallback.index("-c:v") + 1], "libx265")
        self.assertEqual(fallback[fallback.index("-fps_mode:v:0") + 1], "passthrough")
        self.assertEqual(fallback[fallback.index("-enc_time_base:v:0") + 1], "demux")
        self.assertIsNone(build_reference_hevc_fallback(mixed, HD))
        self.assertIsNone(build_reference_hevc_fallback(wrong_output, profile))

    def test_late_hevc_conversion_preserves_maps_and_filters(self):
        original = shlex.split(TRIAL_TEMPLATE.format("in.mkv", "out.mkv"))
        original[-2:-2] = ["-g", "120", "-metadata", "title=Neutral", "-map_metadata", "-1"]
        original_copy = original.copy()
        self.assertIsNone(measured_scaled_av1_floor(original, HD))
        result = build_reference_hevc_fallback(original, HD)
        self.assertEqual(original, original_copy)
        self.assertIsNotNone(result)
        self.assertEqual(result[result.index("-c:v") + 1], "libx265")
        self.assertEqual(result[result.index("-crf") + 1], "28")
        self.assertEqual(result[result.index("-preset") + 1], "fast")
        self.assertNotIn("-svtav1-params", result)
        self.assertEqual(result[result.index("-pix_fmt") + 1], "yuv420p10le")
        self.assertEqual(result[result.index("-vf") + 1], original[original.index("-vf") + 1])
        self.assertEqual(result[result.index("-x265-params") + 1],
                         "pools=2:frame-threads=1:rc-lookahead=15:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0")
        for flag in ("-map", "-c:a", "-b:a", "-vbr", "-ac", "-g", "-metadata", "-map_metadata"):
            self.assertEqual([result[i+1] for i, t in enumerate(result[:-1]) if t == flag],
                             [original[i+1] for i, t in enumerate(original[:-1]) if t == flag])
        self.assertEqual(result[-2:], original[-2:])

    def test_unknown_command_not_rewritten(self):
        for extra in (["-c:v:1", "libsvtav1"], ["-map", "0:V:0"],
                      ["-b:v", "1M"], ["-crf", "30"], ["-pix_fmt:v", "yuv420p"]):
            with self.subTest(extra=extra):
                cmd = shlex.split(TRIAL_TEMPLATE.format("in.mkv", "out.mkv"))
                cmd[-2:-2] = extra
                self.assertIsNone(build_reference_hevc_fallback(cmd, HD))
        self.assertIsNone(build_reference_hevc_fallback(TRIAL_TEMPLATE, HD))


