"""Pure policy and conversion tests for the opt-in AV1 trial."""
import shlex
import unittest

from bot.utils.av1_trial import (
    TRIAL_LOW_WORKERS_NAME,
    TRIAL_LOW_WORKERS_TEMPLATE,
    TRIAL_NAME,
    TRIAL_TEMPLATE,
    build_reference_hevc_fallback,
    is_trial_template,
    source_qualifies,
    trial_source_rejection_detail,
)
from bot.utils.av1_admission import measured_scaled_av1_floor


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
