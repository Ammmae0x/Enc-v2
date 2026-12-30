"""Deterministic tests of the bounded packet cadence witness."""
from io import BytesIO
import unittest
from research_av1_cadence_scan import scan_packet_pts


def scan(lines, **kwargs):
    return scan_packet_pts(BytesIO(lines), fps_num=30, **kwargs)


class TestPacketCadence(unittest.TestCase):
    def test_cfr_quantization_and_decode_order(self):
        result = scan(b"0.000\n0.100\n0.033\n0.067\n0.133\n", reorder=2)
        self.assertEqual(result["status"], "no_irregularity_observed")
        self.assertEqual(result["observed_points"], 5)
        self.assertFalse(result["runtime_admission"])

    def test_irregular_source_observed(self):
        result = scan(b"0.000\n0.050\n0.067\n0.100\n")
        self.assertEqual(result["status"], "irregular")
        self.assertEqual(result["outlier_count"], 2)

    def test_late_out_of_order_inconclusive(self):
        result = scan(b"0.100\n0.133\n0.167\n0.000\n", reorder=1)
        self.assertEqual(result["reason"], "non_monotonic_or_duplicate")
        self.assertEqual(result["status"], "inconclusive")

    def test_duplicate_inconclusive(self):
        self.assertEqual(scan(b"0\n0\n")["reason"], "non_monotonic_or_duplicate")

    def test_invalid_input_inconclusive(self):
        for value in (b"N/A", b"NaN", b"Infinity", b"abc", b"86401", b"1e-99999999999"):
            with self.subTest(value=value):
                self.assertEqual(scan(value+b"\n")["status"], "inconclusive")

    def test_bounds(self):
        self.assertEqual(scan(b"1"*129+b"\n")["reason"], "line_limit")
        self.assertEqual(scan(b"0\n.033\n.067\n", packet_limit=2)["reason"], "packet_limit")
        self.assertEqual(scan(b"0\n")["reason"], "insufficient_points")

    def test_fractional_cfr(self):
        result=scan_packet_pts(BytesIO(b"0.000\n0.033\n0.067\n0.100\n"), fps_num=30000, fps_den=1001)
        self.assertEqual(result["status"],"no_irregularity_observed")


if __name__ == "__main__":
    unittest.main()
