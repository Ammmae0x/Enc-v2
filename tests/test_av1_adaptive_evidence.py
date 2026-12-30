import unittest
from dataclasses import replace
from decimal import Decimal
from scripts.av1_adaptive_evidence import PairedEvidence, evaluate_window, project_candidate, scout_psnr_reject

def sample(offset, fps=30):
    ref = dict(vmaf=90., float_ssim=.99, psnr_y=40., psnr_cb=40., psnr_cr=40.)
    cand = dict(vmaf=91., float_ssim=.991, psnr_y=41., psnr_cb=41., psnr_cr=41.)
    return PairedEvidence(offset,tuple(Decimal(i)/fps for i in range(4*fps)),True,True,
        tuple(dict(ref) for _ in range(4*fps)),tuple(dict(cand) for _ in range(4*fps)),
        10000,9500,5.,4.)

class AdaptiveGate(unittest.TestCase):
    def setUp(self):
        self.samples = [sample(x) for x in (10,45,85)]
        self.plan = [10,45,85]
    def test_positive_is_not_admission(self):
        self.assertEqual(project_candidate(120,30,self.plan,self.samples,28.)['status'],'holdout_required_not_admitted')
    def test_complete_probe_time_can_erase_speedup(self):
        self.assertEqual(project_candidate(120,30,self.plan,self.samples,40.)['reason'],'probe_overhead')
    def test_omitted_overhead_rejected(self):
        with self.assertRaises(ValueError):
            project_candidate(120,30,self.plan,self.samples,2.)
    def test_chroma_regression_not_hidden_by_vmaf(self):
        s=self.samples[0]; m=list(s.candidate_metrics)
        for i in range(30): m[i]=dict(m[i],psnr_cr=39.)
        self.assertFalse(evaluate_window(replace(s,candidate_metrics=tuple(m)),30)['quality_ok'])
    def test_missing_chroma_rejected(self):
        s=self.samples[0];m=list(s.candidate_metrics);m[0]=dict(m[0]);m[0].pop('psnr_cb')
        with self.assertRaises(ValueError):evaluate_window(replace(s,candidate_metrics=tuple(m)),30)
    def test_rejected_candidate_still_charges_full_probe_time(self):
        bad=[replace(self.samples[0],candidate_bytes=20000),*self.samples[1:]]
        report=project_candidate(120,30,self.plan,bad,40.)
        self.assertEqual(report['observed_net_time_if_rejected_seconds'],-40.)
        with self.assertRaises(ValueError):project_candidate(120,30,self.plan,bad,2.)
    def test_local_size_and_speed_cannot_hide(self):
        for change,reason in ((dict(candidate_bytes=11000),'local_size'),(dict(candidate_seconds=5.1),'local_speed')):
            s=[replace(self.samples[0],**change),*self.samples[1:]]
            self.assertEqual(project_candidate(120,30,self.plan,s,40.)['reason'],reason)
    def test_missing_samples_inconclusive(self):
        self.assertEqual(project_candidate(120,30,self.plan,self.samples[:2],20.)['status'],'inconclusive')
    def test_unrepresentative_plan_rejected(self):
        with self.assertRaises(ValueError):project_candidate(120,30,[0,4,8],[],20.)
    def test_overlap_rejected(self):
        with self.assertRaises(ValueError):project_candidate(120,30,[10,12,85],[],20.)
    def test_60fps_witness(self):
        self.assertTrue(evaluate_window(sample(0,60),60)['quality_ok'])
        with self.assertRaises(ValueError):evaluate_window(sample(0,60),30)
    def test_weak_frame_reject(self):
        s=self.samples[0];m=list(s.candidate_metrics);m[0]=dict(m[0],vmaf=87.)
        self.assertFalse(evaluate_window(replace(s,candidate_metrics=tuple(m)),30)['quality_ok'])
    def test_scout_can_reject_but_never_admit(self):
        ref=[dict(psnr_y=40.,psnr_u=40.,psnr_v=40.) for _ in range(120)]
        cand=[dict(psnr_y=41.,psnr_u=41.,psnr_v=41.) for _ in range(120)]
        self.assertEqual(scout_psnr_reject(ref,cand,30)['status'],'full_evidence_required')
        for idx in range(30):cand[idx]['psnr_v']=39.86
        self.assertEqual(scout_psnr_reject(ref,cand,30)['status'],'rejected')
    def test_scout_rounding_guard_and_missing_frames(self):
        ref=[dict(psnr_y=40.,psnr_u=40.,psnr_v=40.) for _ in range(120)]
        cand=[dict(psnr_y=40.,psnr_u=40.,psnr_v=39.98) for _ in range(120)]
        self.assertEqual(scout_psnr_reject(ref,cand,30)['status'],'full_evidence_required')
        with self.assertRaises(ValueError):scout_psnr_reject(ref,cand[:-1],30)
        cand[0]['psnr_v']=float('inf')
        with self.assertRaises(ValueError):scout_psnr_reject(ref,cand,30)
if __name__=='__main__': unittest.main()
