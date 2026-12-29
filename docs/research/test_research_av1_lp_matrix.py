"""Offline checks for non-runtime LP research utility."""
from pathlib import Path
from decimal import Decimal
import sys
import tempfile
import unittest
from unittest.mock import patch
from research_av1_lp_matrix import (
    encode_measured, run_matrix, sha256, verify_local, video_packet_fingerprint, qualify_frame_records
)

class LpResearchTests(unittest.TestCase):
    def test_verify_exact_local_hash(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'neutral';p.write_bytes(b'neutral')
            self.assertEqual(verify_local(p,sha256(p)),p.resolve())
            with self.assertRaises(ValueError):verify_local(p,'0'*64)
            with self.assertRaises(ValueError):verify_local(p,sha256(p),3)
            with self.assertRaises(ValueError):verify_local(Path(d),'0'*64)

    def test_measured_process(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'out'
            r=encode_measured([sys.executable,'-c','from pathlib import Path;import sys;Path(sys.argv[1]).write_bytes(b"test")',str(p)],p,2)
            self.assertEqual(r['bytes'],4)
            self.assertGreater(r['peak_kib_linux'],0)

    def test_timeout_and_exit_failure(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'out'
            with self.assertRaises(TimeoutError):
                encode_measured([sys.executable,'-c','import time;time.sleep(10)'],p,.05)
            with self.assertRaises(ValueError):
                encode_measured([sys.executable,'-c','raise SystemExit(2)'],p,2)

    def test_packet_fingerprint_detects_data_order(self):
        a=[dict(pts=0,size=2,data_hash='SHA256:a'),dict(pts=1,size=2,data_hash='SHA256:b')]
        with patch('research_av1_lp_matrix.probe_json',return_value={'packets':a}):
            first=video_packet_fingerprint(Path('ffprobe'),Path('source'),2)
            with self.assertRaises(ValueError):video_packet_fingerprint(Path('ffprobe'),Path('source'),1)
        with patch('research_av1_lp_matrix.probe_json',return_value={'packets':list(reversed(a))}):
            self.assertNotEqual(first,video_packet_fingerprint(Path('ffprobe'),Path('source'),2))
        with patch('research_av1_lp_matrix.probe_json',return_value={'packets':[dict(pts=0,size=2)]}):
            with self.assertRaises(ValueError):video_packet_fingerprint(Path('ffprobe'),Path('source'),1)

    def test_reject_same_count_wrong_cadence(self):
        expected=tuple(map(Decimal,('0','.033333','.066667')))
        good=[b'0, 0, 0, 33, 12, hash',b'0, 33, 33, 33, 12, hash',b'0, 67, 67, 33, 12, hash']
        self.assertTrue(qualify_frame_records(good,expected))
        self.assertRaises(ValueError,qualify_frame_records,good[:-1],expected)
        bad=[*good[:2],b'0, 68, 68, 33, 12, hash']
        self.assertRaises(ValueError,qualify_frame_records,bad,expected)

    def test_duration_fps_bounds(self):
        p=Path('unused')
        for d,f in ((0,24),(121,30),(45,60)):
            with self.assertRaises(ValueError):run_matrix(p,p,p,d,f,p)

if __name__=='__main__':unittest.main()
