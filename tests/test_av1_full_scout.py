"""Full sampled fidelity uses exact paired metrics and never admits a codec."""
import json

import pytest

from bot.utils.av1_full_scout import (
    FULL_METRICS, full_scout_decision, full_vmaf_argv, parse_full_scout_stats,
)


def stats(fps=24, *, vmaf_loss=0, cr_loss=0):
    frames = []
    for i in range(4 * fps):
        metrics = dict.fromkeys(FULL_METRICS, 40.0)
        metrics.update(vmaf=95.0 - (vmaf_loss if i == 0 else 0), float_ssim=.99,
                       psnr_cr=40.0 - (cr_loss if i < fps else 0))
        frames.append({"frameNum": i, "metrics": metrics})
    return json.dumps({"frames": frames})


@pytest.mark.parametrize("fps", [24, 25, 30, 60])
def test_identical_metrics_only_pass_sample_gate(fps):
    report = full_scout_decision(stats(fps), stats(fps), fps)
    assert report["status"] == "full_sample_passed"
    assert report["weak_frames"] == 0
    assert all(value == 0 for value in report["worst_second_delta"].values())
    assert all(value == 0 for value in report["mean_delta"].values())
    assert all(value == 0 for value in report["negative_second_windows"].values())


def test_local_chroma_or_single_weak_frame_rejects():
    assert full_scout_decision(stats(), stats(cr_loss=.02), 24)["status"] == "rejected"
    report = full_scout_decision(stats(), stats(vmaf_loss=2.01), 24)
    assert report["status"] == "rejected" and report["weak_frames"] == 1


@pytest.mark.parametrize("mutate", [
    lambda frames: frames.pop(),
    lambda frames: frames[1].update(frameNum=0),
    lambda frames: frames[0]["metrics"].pop("psnr_cr"),
    lambda frames: frames[0]["metrics"].update(vmaf=float("nan")),
    lambda frames: frames[0]["metrics"].update(vmaf=10**400),
])
def test_invalid_stats_fail_closed(mutate):
    payload = json.loads(stats())
    mutate(payload["frames"])
    with pytest.raises(ValueError):
        parse_full_scout_stats(json.dumps(payload), 24)


def test_fixed_local_paths_and_no_double_filter():
    base = full_vmaf_argv("source file.mkv", "encoded.mkv")
    assert base.count("-protocol_whitelist") == 2
    graph = base[base.index("-filter_complex") + 1]
    assert graph.count("hqdn3d") == 1
    assert "n_subsample=1" in graph and "reference-vmaf.json" in graph
    pre = full_vmaf_argv("source", "encoded", prefiltered=True, candidate=True)
    graph = pre[pre.index("-filter_complex") + 1]
    assert "hqdn3d" not in graph and "candidate-vmaf.json" in graph


def test_full_direct_metric_witness_seeks_only_the_original():
    cmd = full_vmaf_argv("original", "encoded", source_window_offset=9)
    assert cmd.count("-ss") == cmd.count("-t") == 1
    assert cmd[cmd.index("-ss"):cmd.index("-i") + 2] == ["-ss", "9", "-t", "4", "-i", "original"]
    assert cmd.count("-i") == 2


@pytest.mark.parametrize("offset", [-1, True, 1.2])
def test_invalid_full_direct_window(offset):
    with pytest.raises(ValueError, match="Unqualified direct"):
        full_vmaf_argv("original", "encoded", source_window_offset=offset)


def test_full_direct_window_cannot_reseek_filtered_sample():
    with pytest.raises(ValueError, match="Unqualified direct"):
        full_vmaf_argv("original", "encoded", source_window_offset=9, prefiltered=True)


@pytest.mark.parametrize(("needle", "replacement"), [
    ('"vmaf": 95.0', '"vmaf": 80.0, "vmaf": 95.0'),
    ('"frameNum": 0', '"frameNum": 999, "frameNum": 0'),
    ('"metrics": {', '"metrics": {}, "metrics": {'),
])
def test_full_decision_rejects_duplicate_fields_instead_of_last_value(needle, replacement):
    valid = stats()
    malformed = valid.replace(needle, replacement, 1)
    assert malformed != valid
    with pytest.raises(ValueError, match="Ambiguous full fidelity stats"):
        full_scout_decision(valid, malformed, 24)


def test_mean_gain_does_not_hide_negative_local_window():
    fps = 24
    candidate = json.loads(stats(fps))
    for i, frame in enumerate(candidate["frames"]):
        frame["metrics"]["vmaf"] += -0.25 if i < fps else 1.0
    report = full_scout_decision(stats(fps), json.dumps(candidate), fps)
    assert report["status"] == "rejected" and report["weak_frames"] == 0
    assert report["mean_delta"]["vmaf"] == pytest.approx(0.6875)
    assert report["worst_second_delta"]["vmaf"] == pytest.approx(-0.25)
    assert report["negative_second_windows"]["vmaf"] == 1


@pytest.mark.parametrize("candidate", [False, True])
def test_original_detail_uses_distinct_scale_only_local_stats(candidate):
    argv = full_vmaf_argv("source.mkv", "encoded.mkv", candidate=candidate,
                         original_detail=True)
    graph = argv[argv.index("-filter_complex") + 1]
    assert "flags=lanczos" in graph and "hqdn3d" not in graph and "n_subsample=1" in graph
    assert ("candidate-original-vmaf.json" if candidate else "reference-original-vmaf.json") in graph
    assert argv.count("-protocol_whitelist") == 2


@pytest.mark.parametrize("kwargs", [{"prefiltered": True}, {"source_window_offset": 9}])
def test_original_detail_declines_filtered_or_direct_source(kwargs):
    with pytest.raises(ValueError, match="unfiltered lossless stage"):
        full_vmaf_argv("source.mkv", "encoded.mkv", original_detail=True, **kwargs)


@pytest.mark.parametrize("fps", [24, 25, 30, 60])
def test_weak_frame_diagnostics_preserve_gate_and_rank_worst_exact_frames(fps):
    reference = stats(fps)
    candidate = json.loads(reference)
    frames = candidate["frames"]
    # The mean and every local VMAF block can remain positive even when
    # individual aligned decoded frames lose visible detail.
    for frame in frames:
        frame["metrics"]["vmaf"] += 4.0
    losses = {1: -2.5, fps: -4.0, fps + 2: -4.0, 2 * fps + 1: -3.0,
              3 * fps + 1: -2.0}
    for i, delta in losses.items():
        frames[i]["metrics"]["vmaf"] = 95.0 + delta
    for i in range(len(frames)):
        if fps <= i < 2 * fps or i >= 3 * fps:
            frames[i]["metrics"]["psnr_cr"] -= .25
    report = full_scout_decision(reference, json.dumps(candidate), fps)
    assert report["status"] == "rejected" and report["weak_frames"] == 4
    assert report["mean_delta"]["vmaf"] > 0 and report["worst_second_delta"]["vmaf"] > 0
    assert report["weak_frame_examples"] == [
        {"frame": fps, "delta": -4.0}, {"frame": fps + 2, "delta": -4.0},
        {"frame": 2 * fps + 1, "delta": -3.0},
    ]
    assert report["negative_window_indices"]["psnr_cr"] == [1, 3]
    assert report["negative_second_windows"]["psnr_cr"] == 2
    assert report["negative_window_indices"]["vmaf"] == []


def test_identical_full_fidelity_has_no_tail_diagnostics():
    report = full_scout_decision(stats(), stats(), 24)
    assert report["status"] == "full_sample_passed"
    assert report["weak_frame_examples"] == []
    assert all(not indices for indices in report["negative_window_indices"].values())


@pytest.mark.parametrize(("metric", "value"), [
    ("vmaf", -0.001), ("vmaf", 100.001), ("vmaf", 500.0),
    ("psnr_y", -0.001), ("psnr_cb", -1.0), ("psnr_cr", -50.0),
    ("psnr_y", 72.001), ("psnr_cb", 100.0), ("psnr_cr", 500.0),
    ("float_ssim", 1.001), ("float_ssim", -1.001), ("float_ssim", 500.0),
])
@pytest.mark.parametrize("side", ["reference", "candidate"])
def test_impossible_metric_value_cannot_qualify_quality(metric, value, side):
    """A finite but impossible score is invalid evidence, not a quality gain."""
    valid = stats()
    malformed = json.loads(valid)
    malformed["frames"][0]["metrics"][metric] = value
    invalid = json.dumps(malformed)
    with pytest.raises(ValueError, match="Unqualified full fidelity metric"):
        full_scout_decision(invalid if side == "reference" else valid,
                            invalid if side == "candidate" else valid, 24)


@pytest.mark.parametrize("value", [0.0, 100.0])
def test_vmaf_clipped_default_model_endpoints_remain_valid(value):
    payload = json.loads(stats())
    for frame in payload["frames"]:
        frame["metrics"]["vmaf"] = value
        frame["metrics"]["psnr_y"] = 0.0
        frame["metrics"]["psnr_cb"] = 0.0
        frame["metrics"]["psnr_cr"] = 0.0
    text = json.dumps(payload)
    assert full_scout_decision(text, text, 24)["status"] == "full_sample_passed"


@pytest.mark.parametrize("options", [
    {}, {"candidate": True}, {"prefiltered": True},
    {"source_window_offset": 9}, {"original_detail": True},
    {"original_detail": True, "candidate": True},
])
def test_full_metric_model_is_explicitly_pinned(options):
    argv = full_vmaf_argv("source.mkv", "encoded.mkv", **options)
    graph = argv[argv.index("-filter_complex") + 1]
    assert graph.count("libvmaf=model=version=vmaf_v0.6.1:") == 1
    assert "n_subsample=1" in graph


def _banding_stats(*, increase=0.0, source=1.0, missing=None, invalid=None):
    payload = json.loads(stats())
    for i, frame in enumerate(payload["frames"]):
        metrics = frame["metrics"]
        full_reference = 0.25 + (increase if i < 24 else 0.0)
        metrics.update(cambi=source + full_reference, cambi_source=source,
                       cambi_full_reference=full_reference)
        if missing is not None and i == 0:
            metrics.pop(missing)
        if invalid is not None and i == 0:
            metrics["cambi_full_reference"] = invalid
    return json.dumps(payload)


def test_banding_is_opt_in_and_requires_original_target():
    argv = full_vmaf_argv("source.mkv", "encoded.mkv", original_detail=True, banding=True)
    graph = argv[argv.index("-filter_complex") + 1]
    assert r"name=cambi\:full_ref=true" in graph
    assert "hqdn3d" not in graph
    with pytest.raises(ValueError, match="original-detail target"):
        full_vmaf_argv("source.mkv", "encoded.mkv", banding=True)
    normal = full_vmaf_argv("source.mkv", "encoded.mkv")
    assert "cambi" not in normal[normal.index("-filter_complex") + 1]
    assert "banding" not in full_scout_decision(stats(), stats(), 24)


@pytest.mark.parametrize(("delta", "expected"), [
    (0.1, "rejected"), (0.0, "full_sample_passed"), (-0.1, "full_sample_passed"),
])
def test_full_reference_banding_cannot_be_hidden_by_five_metric_pass(delta, expected):
    report = full_scout_decision(_banding_stats(), _banding_stats(increase=delta), 24, banding=True)
    assert report["five_metric_status"] == "full_sample_passed"
    assert report["status"] == expected
    assert report["banding"]["mean_delta"] == pytest.approx(delta / 4)
    assert report["banding"]["worst_second_delta"] == pytest.approx(max(delta, 0))
    assert report["banding"]["positive_window_indices"] == ([0] if delta > 0 else [])


@pytest.mark.parametrize("key", ["cambi", "cambi_source", "cambi_full_reference"])
def test_missing_band_metric_is_inconclusive(key):
    with pytest.raises(ValueError, match="Unqualified full-reference banding"):
        full_scout_decision(_banding_stats(), _banding_stats(missing=key), 24, banding=True)


@pytest.mark.parametrize("value", [-0.01, float("nan"), float("inf"), True, "0.5", 10**400])
def test_invalid_band_metric_is_inconclusive(value):
    with pytest.raises(ValueError, match="Unqualified full-reference banding"):
        full_scout_decision(_banding_stats(), _banding_stats(invalid=value), 24, banding=True)


def test_inconsistent_source_banding_is_inconclusive():
    with pytest.raises(ValueError, match="Mismatched original-source banding"):
        full_scout_decision(_banding_stats(), _banding_stats(source=1.1), 24, banding=True)


@pytest.mark.parametrize("ssim", [-1.0, 0.0, 1.0])
def test_dimensionless_ssim_and_10bit_psnr_endpoints_remain_valid(ssim):
    payload = json.loads(stats())
    for frame in payload["frames"]:
        frame["metrics"].update(float_ssim=ssim, psnr_y=72.0, psnr_cb=72.0, psnr_cr=72.0)
    text = json.dumps(payload)
    assert full_scout_decision(text, text, 24)["status"] == "full_sample_passed"

@pytest.mark.parametrize(("distortion", "source", "full_reference"), [
    (5.0, 1.0, 0.0),  # added banding falsely hidden
    (4.0, 1.0, 2.9),
    (5.0, 4.0, 2.0),  # inflated reference can manufacture a quality gain
    (1.0, 4.0, 1.1),  # difference cannot exceed distortion
    (0.0, 0.0, 0.01),
])
@pytest.mark.parametrize("side", ["reference", "candidate"])
def test_inconsistent_banding_cannot_qualify_quality(distortion, source, full_reference, side):
    valid = _banding_stats()
    malformed = json.loads(valid)
    malformed["frames"][0]["metrics"].update(
        cambi=distortion, cambi_source=source, cambi_full_reference=full_reference,
    )
    invalid = json.dumps(malformed)
    with pytest.raises(ValueError, match="Inconsistent full-reference banding"):
        full_scout_decision(invalid if side == "reference" else valid,
                            invalid if side == "candidate" else valid, 24, banding=True)


@pytest.mark.parametrize(("distortion", "source", "full_reference"), [
    (2.0, 1.0, 1.0),
    (1.0, 2.0, 0.0),
    (1.000001, 0.000000, 1.000000),  # rounded JSON
    (1.000000, 0.000000, 1.000001),
    (1000.0, 1000.0, 0.25),  # possible independent clipping in newer libvmaf
])
def test_rounding_and_possible_clipping_remain_valid(distortion, source, full_reference):
    payload = json.loads(_banding_stats())
    for frame in payload["frames"]:
        frame["metrics"].update(cambi=distortion, cambi_source=source,
                                cambi_full_reference=full_reference)
    text = json.dumps(payload)
    assert full_scout_decision(text, text, 24, banding=True)["status"] == "full_sample_passed"


def dual_stats(*, loss=0., fault=None):
    payload = json.loads(stats(fps=30))
    for i, frame in enumerate(payload["frames"]):
        if fault == "missing" and i == 0:
            continue
        frame["metrics"]["vmaf_v1"] = 95. - loss if i == 0 else 95.
        if i == 0 and fault is not None and fault != "missing":
            frame["metrics"]["vmaf_v1"] = fault
    return json.dumps(payload)


def test_dual_model_only_explicit_scope_and_strict_secondary_tail():
    normal = full_vmaf_argv("source", "encoded")
    dual = full_vmaf_argv("source", "encoded", dual_model=True)
    graph = dual[dual.index("-filter_complex") + 1]
    assert "vmaf_v1.0.16_3d0h" not in normal[normal.index("-filter_complex") + 1]
    assert r"version=vmaf_v0.6.1\:name=vmaf|version=vmaf_v1.0.16_3d0h\:name=vmaf_v1" in graph
    same = full_scout_decision(dual_stats(), dual_stats(), 30, dual_model=True)
    assert same["status"] == "full_sample_passed" and same["secondary_vmaf"]["weak_frames"] == 0
    bad = full_scout_decision(dual_stats(), dual_stats(loss=2.1), 30, dual_model=True)
    assert bad["status"] == "rejected" and bad["weak_frames"] == 0
    assert bad["secondary_vmaf"]["weak_frames"] == 1
    assert bad["negative_second_windows"]["vmaf_v1"] == 1
    # A single bad frame is not hidden by improvements in the rest of its block.
    candidate = json.loads(dual_stats(loss=2.1))
    for frame in candidate["frames"][1:]:
        frame["metrics"]["vmaf_v1"] = 96.
    tail = full_scout_decision(dual_stats(), json.dumps(candidate), 30, dual_model=True)
    assert tail["mean_delta"]["vmaf_v1"] > 0 and tail["negative_second_windows"]["vmaf_v1"] == 0
    assert tail["status"] == "rejected" and tail["secondary_vmaf"]["weak_frames"] == 1
    assert "secondary_vmaf" not in full_scout_decision(stats(30), stats(30), 30)


@pytest.mark.parametrize("fault", ["missing", float("nan"), float("inf"), True, -0.1, 100.01, "95"])
def test_dual_metrics_missing_or_invalid_fail_closed(fault):
    with pytest.raises(ValueError):
        full_scout_decision(dual_stats(), dual_stats(fault=fault), 30, dual_model=True)


@pytest.mark.parametrize("metric", ["vmaf", "vmaf_v1"])
@pytest.mark.parametrize(("loss", "expected", "weak"), [
    ("62.4", "full_sample_passed", 0),
    ("62.399999", "rejected", 1),
])
def test_exact_decimal_weak_frame_threshold(metric, loss, expected, weak):
    reference = json.loads(dual_stats())
    candidate = json.loads(dual_stats())
    reference["frames"][0]["metrics"][metric] = 64.4
    candidate["frames"][0]["metrics"][metric] = float(loss)
    # A positive second means the individual-frame gate is decisive.
    candidate["frames"][1]["metrics"][metric] = 98.0
    report = full_scout_decision(json.dumps(reference), json.dumps(candidate), 30,
                                 dual_model=True)
    assert report["negative_second_windows"][metric] == 0
    assert report["status"] == expected
    observed = (report["weak_frames"] if metric == "vmaf"
                else report["secondary_vmaf"]["weak_frames"])
    assert observed == weak


@pytest.mark.parametrize(("last", "expected", "negative"), [
    (0.3, "full_sample_passed", 0),
    (0.299999, "rejected", 1),
])
def test_decimal_balanced_local_fidelity_has_no_artificial_negative(last, expected, negative):
    reference = json.loads(stats())
    candidate = json.loads(stats())
    for i, ref, cand in [(0, 0.1, 0.2), (1, 0.4, last)]:
        reference["frames"][i]["metrics"]["float_ssim"] = ref
        candidate["frames"][i]["metrics"]["float_ssim"] = cand
    report = full_scout_decision(json.dumps(reference), json.dumps(candidate), 24)
    assert report["status"] == expected
    assert report["negative_second_windows"]["float_ssim"] == negative
    if negative == 0:
        assert report["worst_second_delta"]["float_ssim"] == 0


@pytest.mark.parametrize(("last", "expected", "positive"), [
    (0.8, "full_sample_passed", []),
    (0.800001, "rejected", [0]),
])
def test_decimal_balanced_cambi_has_no_artificial_increase(last, expected, positive):
    reference = json.loads(_banding_stats(source=0.0))
    candidate = json.loads(_banding_stats(source=0.0))
    for i, ref, cand in [(0, 1.0, 1.1), (1, 0.9, last)]:
        reference["frames"][i]["metrics"].update(cambi=ref, cambi_full_reference=ref)
        candidate["frames"][i]["metrics"].update(cambi=cand, cambi_full_reference=cand)
    report = full_scout_decision(json.dumps(reference), json.dumps(candidate), 24,
                                 banding=True)
    assert report["status"] == expected
    assert report["banding"]["positive_window_indices"] == positive
    if not positive:
        assert report["banding"]["mean_delta"] == 0
        assert report["banding"]["worst_second_delta"] == 0
