"""Deterministic offline checks for research selector."""
import unittest, tempfile, time, pathlib, os
from decimal import Decimal
from research_av1_packet_windows import parse_packet_lines,scan_local,study_offsets
def row(t,s=100):return f'pts_time={t}|size={s}'
class TestSelector(unittest.TestCase):
    def test_reordered_bframes(self):
        r=parse_packet_lines([row('3.1'),row('1.2'),row('0.3'),row('2'),row('4',500)],5)
        self.assertEqual((r.high_start,r.high_bytes,r.packets),(1,800,5))
    def test_nonzero_and_negative_origin(self):
        for origin in (Decimal('50.25'),Decimal('-2.5')):
            r=parse_packet_lines([row(origin+i) for i in range(4)],4,origin)
            self.assertEqual(list(r.bins),[100]*4)
    def test_fractional_duration(self):
        r=parse_packet_lines([row(0),row(1),row(2),row(3),row('4.1',999)],Decimal('4.2'))
        self.assertEqual((r.high_start,r.high_bytes),(0,400))
    def test_extrema_offsets(self):
        r=parse_packet_lines([row(i,1000 if 12<=i<16 else 1 if 24<=i<28 else 100) for i in range(40)],40)
        self.assertEqual((r.high_start,r.low_start),(12,24))
        self.assertEqual(study_offsets(r),(4,18,33,12,24))
        self.assertLessEqual(len(study_offsets(r)),5)
    def test_fractional_plan_rejected(self):
        r=parse_packet_lines([row(i) for i in range(5)],Decimal('4.5'))
        with self.assertRaises(ValueError):study_offsets(r)
    def test_bad_rows(self):
        for bad in ('pts_time=N/A|size=1','pts_time=NaN|size=5','pts_time=0|size=-1','pts_time=0|size=99999999999','pts_time=0|pts_time=1|size=1','size=100','pts_time=-.1|size=1','pts_time=4|size=1','z'*257):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):parse_packet_lines([bad],4)
    def test_gap_and_empty(self):
        for rows in ([],[row(0),row(1),row(3)]):
            with self.assertRaises(ValueError):parse_packet_lines(rows,4)
    def test_duration_bounds(self):
        for d in (0,3,21601,'NaN','Infinity'):
            with self.assertRaises(ValueError):parse_packet_lines([],d)
    def _fake(self,script,timeout=1):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'probe';p.write_text('#!/usr/bin/env python3\n'+script);p.chmod(0o700)
            src=pathlib.Path(d)/'input';src.write_bytes(b'neutral test input')
            return scan_local(src,4,p,timeout=timeout)
    def test_child_success(self):
        r,_=self._fake("for i in range(4): print(f'pts_time={i}|size=100')")
        self.assertEqual(r.packets,4)
    def test_child_stderr_fails(self):
        with self.assertRaises(ValueError):self._fake("import sys; print('demux error',file=sys.stderr)")
    def test_child_nonzero_fails(self):
        with self.assertRaises(ValueError):self._fake("raise SystemExit(3)")
    def test_child_deadline(self):
        start=time.monotonic()
        with self.assertRaises(TimeoutError):self._fake("import time; time.sleep(10)",.08)
        self.assertLess(time.monotonic()-start,2)
    def test_child_oversize_no_newline(self):
        with self.assertRaises(ValueError):self._fake("import sys,time; sys.stdout.write('x'*4096);sys.stdout.flush();time.sleep(10)")
    def test_child_gap(self):
        with self.assertRaises(ValueError):self._fake("print('pts_time=0|size=100')")
if __name__=='__main__':unittest.main()
