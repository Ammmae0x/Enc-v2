"""Offline deterministic tests for the AV1 child RSS research summary."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from research_av1_soak_summary import load_result, summarize


class TestSoakSummary(unittest.TestCase):
    def record(self):
        return {"seconds": 40, "peak_kib": 2000,
                "rss_samples": [{"seconds": t, "RssAnon": 100 + 2 * t} for t in range(0, 40, 2)]}

    def test_completed_slope_and_teardown(self):
        r = summarize(self.record())
        self.assertTrue(r["encode_complete"])
        self.assertFalse(r["runtime_admission"])
        self.assertEqual(r["reported_child_peak_kib"], 2000)
        self.assertAlmostEqual(r["postwarm_slope_kib_per_second"], 2)
        self.assertAlmostEqual(r["second_half_slope_kib_per_second"], 2)
        self.assertEqual(r["sampled_anon_peak_kib"], 168)
        self.assertEqual(r["usable_samples"], 18)

    def test_partial_never_infers_child_peak(self):
        rec = self.record()
        rec.pop("seconds")
        rec.pop("peak_kib")
        rec.update(stage="encode", elapsed=40)
        r = summarize(rec)
        self.assertFalse(r["encode_complete"])
        self.assertIsNone(r["reported_child_peak_kib"])
        self.assertEqual(r["sampled_anon_peak_kib"], 176)
        self.assertFalse(r["runtime_admission"])

    def test_duplicate_and_nonfinite_times_fail(self):
        for t in (0, float("nan"), 41, 10**400):
            rec = self.record()
            rec["rss_samples"][1]["seconds"] = t
            with self.subTest(t=t), self.assertRaises(ValueError):
                summarize(rec)

    def test_lost_proc_sample_is_omitted(self):
        rec = self.record()
        rec["rss_samples"][4].pop("RssAnon")
        self.assertEqual(summarize(rec)["usable_samples"], 17)

    def test_bad_rss_rejected(self):
        rec = self.record()
        rec["rss_samples"][1]["RssAnon"] = -1
        with self.assertRaises(ValueError):
            summarize(rec)

    def test_contradictory_checkpoint_rejected(self):
        rec = self.record()
        rec.update(stage="encode", elapsed=40)
        with self.assertRaises(ValueError):
            summarize(rec)


    def test_explicit_file_accepts_single_record_only(self):
        with TemporaryDirectory() as td:
            p = Path(td) / "soak.json"
            p.write_text(json.dumps([self.record()]))
            self.assertTrue(load_result(p)["encode_complete"])
            p.write_text(json.dumps([self.record(), self.record()]))
            with self.assertRaises(ValueError):
                load_result(p)

    def test_file_size_bound(self):
        with TemporaryDirectory() as td:
            p = Path(td) / "soak.json"
            p.write_bytes(b" " * (2 * 1024 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, "size bound"):
                load_result(p)

    def test_insufficient_samples_before_teardown(self):
        rec = {"seconds": 6, "peak_kib": 100,
               "rss_samples": [{"seconds": t, "RssAnon": 100} for t in (0, 2, 4)]}
        with self.assertRaises(ValueError):
            summarize(rec)


if __name__ == "__main__":
    unittest.main()
