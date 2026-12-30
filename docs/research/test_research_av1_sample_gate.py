from dataclasses import replace
from decimal import Decimal
import unittest
from research_av1_sample_gate import SampleEvidence, evaluate_sample, summarize

def example(offset=0):
    ref = tuple(dict(vmaf=90.,float_ssim=.99,psnr_y=40.) for _ in range(96))
    av = tuple(dict(vmaf=91.,float_ssim=.991,psnr_y=41.) for _ in range(96))
    return SampleEvidence(offset,tuple(Decimal(i)/24 for i in range(96)),True,True,ref,av,1000,950,10.,8.)

class GateTests(unittest.TestCase):
    def test_positive_not_admitted(self):
        self.assertEqual(summarize([0,4],[example(),example(4)],24)['status'],'sampled_thresholds_passed_not_admitted')

    def test_missing_not_positive(self):
        self.assertEqual(summarize([0,4],[example()],24)['status'],'inconclusive')

    def test_early_tail_reject(self):
        s=example(); av=list(s.candidate_metrics)
        av[7]=dict(vmaf=87.,float_ssim=.991,psnr_y=41.)
        s=replace(s,candidate_metrics=tuple(av))
        self.assertEqual(summarize([0,4],[s],24)['reason'],'local_quality_threshold')

    def test_local_negative_ssim_even_when_mean_positive(self):
        s=example();av=list(s.candidate_metrics)
        for i in range(24): av[i]=dict(vmaf=91.,float_ssim=.989,psnr_y=41.)
        self.assertFalse(evaluate_sample(replace(s,candidate_metrics=tuple(av)),24)['quality_thresholds_passed'])

    def test_aggregate_bytes_and_time(self):
        self.assertEqual(summarize([0],[replace(example(),candidate_bytes=1001)],24)['reason'],'sample_bytes')
        self.assertEqual(summarize([0],[replace(example(),candidate_encode_seconds=10.0)],24)['reason'],'sample_encode_time')

    def test_local_bytes_growth_allowed_if_aggregate_smaller(self):
        result = summarize([0,4],[replace(example(),candidate_bytes=1040),example(4)],24)
        self.assertEqual(result['status'],'sampled_thresholds_passed_not_admitted')
        self.assertEqual(result['local_size_growth_offsets'], [0])
        self.assertTrue(result['findings'][0]['sample_bytes_grew'])

    def test_overlapping_windows_and_optimistic_cost_explicit(self):
        result = summarize([0,2,3],[example(),example(2),example(3)],24)
        self.assertEqual(result['sampled_seconds'], 12)
        self.assertEqual(result['unique_coverage_seconds'], 7)
        self.assertEqual(result['overlap_seconds'], 5)
        self.assertEqual(result['optimistic_encode_only_break_even_seconds'], 108.0)
        self.assertEqual(result['status'],'sampled_thresholds_passed_not_admitted')

    def test_non_boolean_witness_and_timing_are_rejected(self):
        for sample in (replace(example(), reference_pts_ok="false"),
                       replace(example(), candidate_pts_ok=1),
                       replace(example(), reference_encode_seconds=True),
                       replace(example(), candidate_encode_seconds="8"),
                       replace(example(), source_pts=(0,) * 96)):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                evaluate_sample(sample,24)

    def test_wrong_witness_and_cadence(self):
        for s in (replace(example(),candidate_pts_ok=False),replace(example(),source_pts=example().source_pts[:-1]),replace(example(),source_pts=(Decimal(0),)*96)):
            with self.assertRaises(ValueError):evaluate_sample(s,24)

    def test_vfr_unknown_rejected(self):
        with self.assertRaises(ValueError):evaluate_sample(example(),None)

    def test_nonfinite_metric(self):
        s=example();av=list(s.candidate_metrics)
        av[0]=dict(vmaf=float('nan'),float_ssim=.99,psnr_y=41.)
        with self.assertRaises(ValueError):evaluate_sample(replace(s,candidate_metrics=tuple(av)),24)

    def test_missing_metric_and_invalid_plan(self):
        s=example();av=list(s.candidate_metrics)
        av[0]=dict(vmaf=91.,float_ssim=.991)
        with self.assertRaises(ValueError):
            evaluate_sample(replace(s,candidate_metrics=tuple(av)),24)
        with self.assertRaises(ValueError):
            summarize([-1],[],24)

    def test_duplicate_or_unknown_samples(self):
        for offsets,samples in (([0,0],[example()]),([0],[example(4)]),([0],[example(),example()])):
            with self.assertRaises(ValueError):summarize(offsets,samples,24)

if __name__=='__main__':unittest.main()
