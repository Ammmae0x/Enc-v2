"""Offline strict fixture/metric witness tests."""
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
import unittest

from research_av1_metric_threads import parse_metrics, qualify_clips, summarize


def sample(fps=30):
    return {"frames": [
        {"frameNum": i, "metrics": {"vmaf": 95.0 + i / 1000, "float_ssim": 0.99, "psnr_y": 42.0}}
        for i in range(4 * fps)
    ]}


def runs(fps=30):
    values = parse_metrics(sample(fps), fps)
    return [
        {"threads": t, "metrics": values, "seconds": 2.0 if t == 1 else 1.5,
         "cpu_seconds": 2.4, "peak_kib_linux": 100 if t == 1 else 150}
        for t in (2, 1, 1, 2)
    ]


class MetricThreadTests(unittest.TestCase):
    def test_complete_24_and_30_fps(self):
        for fps in (24, 30):
            self.assertEqual(len(parse_metrics(sample(fps), fps)), 4 * fps)

    def test_incomplete_or_out_of_order(self):
        for mutate in (
            lambda p: p["frames"].pop(),
            lambda p: p["frames"].reverse(),
            lambda p: p["frames"][0].update(frameNum=False),
            lambda p: p["frames"][1].update(frameNum=0),
            lambda p: p["frames"][1]["metrics"].pop("vmaf"),
            lambda p: p["frames"][0]["metrics"].update(psnr_y=float("inf")),
            lambda p: p["frames"][0]["metrics"].update(float_ssim=float("nan")),
            lambda p: p["frames"][0]["metrics"].update(vmaf=True),
        ):
            data = sample()
            mutate(data)
            with self.assertRaises(ValueError):
                parse_metrics(data, 30)

    def test_unsupported_cadence(self):
        for fps in (True, 25, 30.0, 60):
            with self.assertRaises(ValueError):
                parse_metrics(sample(), fps)

    def test_summarize_exact_and_changed_measurement(self):
        data = runs()
        report = summarize(data, 30)
        self.assertTrue(report["exact_metric_equivalence"])
        self.assertFalse(report["runtime_admission"])
        self.assertEqual(report["measurements"]["1"]["max_peak_kib_linux"], 100)
        self.assertEqual(report["measurements"]["2"]["median_wall_seconds"], 1.5)
        frames = list(data[3]["metrics"])
        frames[0] = (94.0, 0.99, 42.0)
        data[3]["metrics"] = tuple(frames)
        self.assertFalse(summarize(data, 30)["exact_metric_equivalence"])

    def test_reject_incomplete_and_invalid_measurements(self):
        for mutate in (
            lambda d: d.pop(),
            lambda d: d[0].update(threads=1),
            lambda d: d[1].update(threads=True),
            lambda d: d[0].update(metrics=d[0]["metrics"][:-1]),
            lambda d: d[0].update(seconds=float("nan")),
            lambda d: d[0].update(cpu_seconds=False),
            lambda d: d[0].update(peak_kib_linux=0),
        ):
            data = deepcopy(runs())
            mutate(data)
            with self.assertRaises(ValueError):
                summarize(data, 30)

    def test_cadence_and_geometry(self):
        source = tuple((Decimal(i) / 30).quantize(Decimal(".001"), rounding=ROUND_HALF_UP)
                       for i in range(120))
        info = {"width": 1920, "height": 1080, "codec_name": "h264"}
        out = {"width": 1280, "height": 720, "codec_name": "av1",
               "pix_fmt": "yuv420p10le", "time_base": "1/1000"}
        qualify_clips(source, source, info, out, 30)
        # A source or output with one missing frame is never qualified.
        with self.assertRaises(ValueError):
            qualify_clips(source, source[:-1], info, out, 30)
        shifted = list(source)
        shifted[55] += Decimal(".01")
        with self.assertRaises(ValueError):
            qualify_clips(source, tuple(shifted), info, out, 30)
        with self.assertRaises(ValueError):
            qualify_clips(source, source, info, {**out, "pix_fmt": "yuv420p"}, 30)


if __name__ == "__main__":
    unittest.main()
