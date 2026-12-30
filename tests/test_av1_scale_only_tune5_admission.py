"""Foreground-only VMAF trial memory admission for the measured 1080p30 path."""
import unittest

from bot.utils.av1_admission import (
    lower_measured_av1_parallelism,
    measured_scaled_av1_floor,
    optional_av1_retry_command,
)


MIB = 1024**2
SCALE = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos"
PARAMS = "lp=1:lookahead=8:hierarchical-levels=4:tune=5"
HD = {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p",
      "bit_depth": 8, "fps": 30.0, "rotation": 0, "is_hdr": False,
      "field_order": "progressive"}


def candidate():
    return ["ffmpeg", "-threads:v", "2", "-i", "in.mkv",
            "-c:v", "libsvtav1", "-preset", "8", "-crf", "43",
            "-pix_fmt", "yuv420p10le", "-svtav1-params", PARAMS,
            "-vf", SCALE, "-filter_threads", "2", "-threads", "2",
            "-map", "0:V:0", "-map", "0:a?", "-map", "0:s?",
            "-c:a", "libopus", "-b:a", "64k", "-vbr", "on", "-ac", "2",
            "-c:s", "copy", "out.mkv", "-y"]


class TestVmafTrialAdmission(unittest.TestCase):
    def test_exact_trial_foreground_only(self):
        cmd = candidate()
        self.assertEqual(measured_scaled_av1_floor(cmd, HD), 576 * MIB)
        self.assertIsNone(lower_measured_av1_parallelism(cmd, HD))
        memory = {"source": "cgroup_v2", "explicit_limit": True,
                  "stat_complete": True, "effective_limit_bytes": 1024**3,
                  "available_bytes": 800 * MIB}
        accepted, reason = optional_av1_retry_command(cmd, HD, memory, auto_tune=True)
        self.assertIsNone(accepted)
        self.assertIn("unverified encoder memory requirements", reason)

    def test_measured_low_workers_foreground_only(self):
        cmd = candidate()
        cmd[cmd.index("-threads:v") + 1] = "1"
        cmd[cmd.index("-filter_threads") + 1] = "1"
        self.assertEqual(measured_scaled_av1_floor(cmd, HD), 576 * MIB)
        self.assertIsNone(lower_measured_av1_parallelism(cmd, HD))
        self.assertIsNone(measured_scaled_av1_floor(cmd, dict(HD, r_frame_rate="60/1", avg_frame_rate="30/1")))
        memory = {"source": "cgroup_v2", "explicit_limit": True,
                  "stat_complete": True, "effective_limit_bytes": 1024**3,
                  "available_bytes": 800 * MIB}
        accepted, reason = optional_av1_retry_command(cmd, HD, memory, auto_tune=True)
        self.assertIsNone(accepted)
        self.assertIn("unverified encoder memory requirements", reason)

    def test_source_geometry_cadence_and_color_limits(self):
        for changes in (
            {"width": 3840, "height": 2160}, {"width": 1080, "height": 1920},
            {"fps": 24.0}, {"fps": 60.0}, {"fps": None},
            {"vcodec": "hevc"}, {"pix_fmt": "yuv420p10le", "bit_depth": 10},
            {"rotation": 90}, {"is_hdr": True}, {"interlaced": True},
            {"field_order": "tt"}, {"color_transfer": "smpte2084"},
            {"color_transfer": "arib-std-b67"},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(measured_scaled_av1_floor(candidate(), dict(HD, **changes)))

    def test_command_variants_not_qualified(self):
        for flag, value in (
            ("-crf", "42"), ("-crf", "44"), ("-preset", "9"),
            ("-pix_fmt", "yuv420p"), ("-vf", "scale=-2:720"),
            ("-svtav1-params", PARAMS.replace("lp=1", "lp=2")),
            ("-svtav1-params", PARAMS.replace("lookahead=8", "lookahead=10")),
            ("-svtav1-params", PARAMS.replace("hierarchical-levels=4", "hierarchical-levels=5")),
            ("-svtav1-params", PARAMS.replace("tune=5", "tune=4")),
            ("-svtav1-params", PARAMS + ":crf=42.25"),
            ("-svtav1-params", PARAMS + ":lp=1"),
            ("-threads:v", "1"), ("-filter_threads", "1"), ("-threads", "4"),
            ("-map", "0:v:0"),
        ):
            with self.subTest(flag=flag, value=value):
                cmd = candidate()
                cmd[cmd.index(flag) + 1] = value
                self.assertIsNone(measured_scaled_av1_floor(cmd, HD))
        for extra in (["-r", "60"], ["-g", "120"], ["-q:v", "20"],
                      ["-map", "0:V:0"], ["-b:v", "1M"], ["-s", "3840x2160"],
                      ["-pix_fmt:v", "yuv420p"], ["-tune", "0"], ["-pass", "1"]):
            with self.subTest(extra=extra):
                cmd = candidate()
                cmd[-2:-2] = extra
                self.assertIsNone(measured_scaled_av1_floor(cmd, HD))

    def test_explicit_encoder_timebase_not_measured(self):
        for extra in (
            ["-enc_time_base", "1:1000"],
            ["-enc_time_base:v:0", "demux"],
            ["-enc_time_base:a:0", "1:1000"],
            ["-enc_time_base:v:0=demux"],
        ):
            for workers in ("1", "2"):
                with self.subTest(extra=extra, workers=workers):
                    cmd = candidate()
                    cmd[cmd.index("-threads:v") + 1] = workers
                    cmd[cmd.index("-filter_threads") + 1] = workers
                    self.assertEqual(measured_scaled_av1_floor(cmd, HD), 576 * MIB)
                    cmd[-2:-2] = extra
                    self.assertIsNone(measured_scaled_av1_floor(cmd, HD))

    def test_existing_hq_floor_and_retry_unchanged(self):
        cmd = candidate()
        cmd[cmd.index("-crf") + 1] = "38"
        cmd[cmd.index("-vf") + 1] = SCALE + ",hqdn3d=1.2:1.2:4:4"
        cmd[cmd.index("-svtav1-params") + 1] = "lp=1:lookahead=8:hierarchical-levels=4"
        self.assertEqual(measured_scaled_av1_floor(cmd, HD), 512 * MIB)
        memory = {"source": "cgroup_v2", "explicit_limit": True,
                  "stat_complete": True, "effective_limit_bytes": 1024**3,
                  "available_bytes": 600 * MIB}
        self.assertEqual(optional_av1_retry_command(cmd, HD, memory, auto_tune=True),
                         (cmd, None))
