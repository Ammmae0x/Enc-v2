"""Offline regression checks for research-only decoded timestamp witness."""
from decimal import Decimal
import unittest
from research_av1_pts_witness import collect_witness, qualify_output_pts

def line(t):
    return f"best_effort_timestamp_time={t}|"

class WitnessTests(unittest.TestCase):
    def test_bracket_and_normalization(self):
        r = collect_witness([line(t) for t in ('4.9','5.1','5.15','6','8.9','9.1')], Decimal(5), Decimal(9))
        self.assertEqual(r, (Decimal('0'), Decimal('.05'), Decimal('.9'), Decimal('3.8')))

    def test_exact_half_open_interval(self):
        r = collect_witness([line(t) for t in range(-1,6)], Decimal(0), Decimal(4))
        self.assertEqual(r, tuple(map(Decimal, range(4))))

    def test_missing_bracket(self):
        for ts in ((1,2,3,4),(-1,0,1,2,3),(-1,4),()):
            with self.subTest(ts=ts), self.assertRaises(ValueError):
                collect_witness(map(line,ts),Decimal(0),Decimal(4))

    def test_invalid_timestamp(self):
        for row in ('best_effort_timestamp_time=N/A','best_effort_timestamp_time=Infinity',
                    'best_effort_timestamp_time=0|best_effort_timestamp_time=1','x'*257,''):
            with self.subTest(row=row), self.assertRaises(ValueError):
                collect_witness([row],Decimal(0),Decimal(4))

    def test_nonmonotonic(self):
        for ts in ((0,2,1,4),(0,1,1,4)):
            with self.assertRaises(ValueError):
                collect_witness(map(line,ts),Decimal(0),Decimal(4))

    def test_span_bound(self):
        with self.assertRaises(ValueError):
            collect_witness(map(line,range(40)),Decimal(31),Decimal(35))

    def test_row_count_bound(self):
        vals = (Decimal(i)/1000 for i in range(4097))
        with self.assertRaises(ValueError):
            collect_witness(map(line,vals),Decimal(0),Decimal(4))

    def test_unqualified_interval(self):
        for lo,hi in ((0,3),(0,5),(Decimal('Infinity'),Decimal(5))):
            with self.assertRaises(ValueError):
                collect_witness([],Decimal(lo),Decimal(hi))


class OutputQualificationTests(unittest.TestCase):
    def test_qualified_rounding(self):
        source = tuple(map(Decimal, ('0','.033333','.066667','.100000')))
        actual = tuple(map(Decimal, ('5','5.033','5.067','5.100')))
        self.assertTrue(qualify_output_pts(source, actual, Decimal('.001')))

    def test_both_outputs_missing_same_frame(self):
        source = tuple(map(Decimal, ('0','.033333','.066667','.100000')))
        missing = tuple(map(Decimal, ('0','.033','.100')))
        self.assertFalse(qualify_output_pts(source, missing, Decimal('.001')))

    def test_wrong_cadence_same_count(self):
        source = tuple(map(Decimal, ('0','.033333','.066667','.100000')))
        actual = tuple(map(Decimal, ('0','.034','.066','.100')))
        self.assertFalse(qualify_output_pts(source, actual, Decimal('.001')))

    def test_quantization_collision_and_invalid(self):
        self.assertFalse(qualify_output_pts((Decimal(0),Decimal('.0001')),
            (Decimal(0),Decimal('.001')),Decimal('.001')))
        self.assertFalse(qualify_output_pts((Decimal(0),), (Decimal(0),),Decimal(0)))
        self.assertFalse(qualify_output_pts((Decimal(0),), (Decimal('NaN'),),Decimal('.001')))

if __name__ == '__main__':
    unittest.main()
