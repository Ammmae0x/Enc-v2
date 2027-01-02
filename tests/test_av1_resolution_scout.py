"""Report-only original-display metric witness for different output geometries."""
from decimal import Decimal
from fractions import Fraction
import json
import hashlib

import pytest

from bot.utils.av1_resolution_scout import (
    retention_decision, retention_stats_name, retention_vmaf_argv,
)


def _profile(w, h, codec, fmt):
    color = dict(color_range="tv", color_space="bt709", color_transfer="bt709", color_primaries="bt709")
    return dict(width=w, height=h, vcodec=codec, pix_fmt=fmt, **color,
                video_streams=[dict(width=w, height=h, codec_name=codec, pix_fmt=fmt,
                                    codec_type="video", sample_aspect_ratio="1:1", **color)])


def proof(fps=30):
    pts = tuple((Decimal(i) / fps).quantize(Decimal(".001")) for i in range(4 * fps))
    hashes = tuple(hashlib.sha256(str(i).encode()).hexdigest() for i in range(4 * fps))
    return dict(original_profile=_profile(1920, 1080, "h264", "yuv420p"),
                stage_profile=_profile(1920, 1080, "ffv1", "yuv420p"),
                reference_profile=_profile(1280, 720, "hevc", "yuv420p10le"),
                candidate_profile=_profile(1600, 900, "av1", "yuv420p10le"),
                source_pts=pts, stage_pts=pts, reference_pts=pts, candidate_pts=pts,
                source_frame_hashes=hashes, stage_frame_hashes=hashes,
                reference_bytes=100, candidate_bytes=95)


def stats(*, candidate=False, secondary=False, fps=30):
    w, h = (1600, 900) if candidate else (1280, 720)
    key = (f"cambi_hrs_1080_cmxv_17_vlt_0.06_encbd_10_ench_{h}_encw_{w}" if secondary
           else f"cambi_encbd_10_ench_{h}_encw_{w}")
    score = 88 if candidate else 86
    frames = []
    for i in range(4 * fps):
        metrics = dict(vmaf=score + int(secondary), float_ssim=.99,
                       psnr_y=35, psnr_cb=34, psnr_cr=33)
        metrics[key] = .2 if candidate else .3
        if not secondary:
            metrics.update(cambi_source=.1, cambi_full_reference=.1 if candidate else .2)
        frames.append(dict(frameNum=i, metrics=metrics))
    return {"frames": frames}


def reports(fps=30):
    return [stats(fps=fps), stats(secondary=True, fps=fps), stats(candidate=True, fps=fps),
            stats(candidate=True, secondary=True, fps=fps)]


def decide(rows=None, kwargs=None):
    return retention_decision(*(json.dumps(r) for r in (rows if rows is not None else reports())),
                              **(kwargs if kwargs is not None else proof()))


@pytest.mark.parametrize("candidate", [False, True])
@pytest.mark.parametrize("secondary", [False, True])
def test_fixed_display_geometry_and_model_command(candidate, secondary):
    cmd = retention_vmaf_argv("source.mkv", "encoded.mkv", candidate=candidate, secondary=secondary)
    w, h = (1600, 900) if candidate else (1280, 720)
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "scale=1920:1080:flags=lanczos" in graph and "hqdn3d" not in graph
    assert f"enc_width={w}" in graph and f"enc_height={h}" in graph and "enc_bitdepth=10" in graph
    assert "vmaf_v1.0.16_3d0h" in graph if secondary else "vmaf_v0.6.1" in graph
    assert ("full_ref=true" in graph) is not secondary
    assert cmd.count("-protocol_whitelist") == 2
    assert retention_stats_name(candidate=candidate, secondary=secondary) in graph


def test_resolution_proof_requires_both_quality_and_size():
    result = decide()
    assert result["status"] == "full_sample_passed"
    assert result["reference_shape"] == [1280, 720] and result["candidate_shape"] == [1600, 900]
    assert result["quality_status"] == "full_sample_passed"
    assert result["size_status"] == "passed"
    assert result["mean_delta"]["vmaf"] == 2 and result["mean_delta"]["vmaf_v1"] == 2
    oversized = proof()
    oversized["candidate_bytes"] = 101
    result = decide(kwargs=oversized)
    assert result["status"] == "rejected" and result["quality_status"] == "full_sample_passed"
    assert result["size_status"] == "rejected"


@pytest.mark.parametrize("model", [2, 3])
def test_single_weak_frame_cannot_be_hidden_by_mean(model):
    rows = reports()
    rows[model]["frames"][0]["metrics"]["vmaf"] = 80
    result = decide(rows)
    assert result["status"] == "rejected"
    assert (result["weak_frames"] if model == 2 else result["secondary_vmaf"]["weak_frames"]) == 1


@pytest.mark.parametrize("corruption", ["missing", "wrong_shape", "duplicate_shape", "bare"])
def test_geometry_specific_cambi_must_match_role(corruption):
    rows = reports()
    metrics = rows[2]["frames"][0]["metrics"]
    key = "cambi_encbd_10_ench_900_encw_1600"
    if corruption == "missing":
        metrics.pop(key)
    elif corruption == "wrong_shape":
        metrics["cambi_encbd_10_ench_720_encw_1280"] = metrics.pop(key)
    elif corruption == "duplicate_shape":
        metrics["cambi_encbd_10_ench_720_encw_1280"] = .2
    else:
        metrics["cambi"] = metrics.pop(key)
    with pytest.raises(ValueError, match="CAMBI encode geometry"):
        decide(rows)


def test_models_must_agree_on_non_vmaf_metrics():
    rows = reports()
    rows[3]["frames"][4]["metrics"]["psnr_cb"] = 34.01
    with pytest.raises(ValueError, match="Inconsistent spatial proof"):
        decide(rows)


def test_secondary_cambi_geometry_cannot_be_assumed():
    rows = reports()
    metrics = rows[3]["frames"][1]["metrics"]
    metrics.pop("cambi_hrs_1080_cmxv_17_vlt_0.06_encbd_10_ench_900_encw_1600")
    with pytest.raises(ValueError, match="CAMBI encode geometry"):
        decide(rows)


@pytest.mark.parametrize("corruption", ["wrong_size", "wrong_codec", "color", "cadence", "short", "shape_absent"])
def test_unqualified_witness_never_returns_quality(corruption):
    kwargs = proof()
    if corruption == "wrong_size":
        kwargs["candidate_profile"]["width"] = 1280
    elif corruption == "wrong_codec":
        kwargs["stage_profile"]["vcodec"] = "h264"
    elif corruption == "color":
        kwargs["candidate_profile"]["color_space"] = "bt470bg"
    elif corruption == "cadence":
        points = list(kwargs["candidate_pts"])
        points[2] += Decimal(".001")
        kwargs["candidate_pts"] = points
    elif corruption == "short":
        kwargs["reference_pts"] = kwargs["reference_pts"][:-1]
    else:
        kwargs["reference_profile"].pop("video_streams")
    with pytest.raises(ValueError, match="Unqualified resolution proof witness"):
        decide(kwargs=kwargs)



@pytest.mark.parametrize("kind", ["wrong_pixels", "short_hashes", "malformed_hash", "stage_cadence"])
def test_lossless_stage_needs_exact_independent_witness(kind):
    kwargs = proof()
    if kind == "stage_cadence":
        pts = list(kwargs["stage_pts"])
        pts[2] += Decimal(".001")
        kwargs["stage_pts"] = pts
    else:
        hashes = list(kwargs["stage_frame_hashes"])
        if kind == "wrong_pixels":
            hashes[30] = hashes[31]
        elif kind == "short_hashes":
            hashes.pop()
        else:
            hashes[30] = "not-a-sha256"
        kwargs["stage_frame_hashes"] = hashes
    with pytest.raises(ValueError, match="Unqualified resolution proof witness"):
        decide(kwargs=kwargs)


def test_25fps_strict_quality_size_and_cadence():
    kwargs = dict(proof(25), fps=25)
    rows = reports(25)
    assert decide(rows=rows, kwargs=kwargs)["status"] == "full_sample_passed"
    rows[2]["frames"][99]["metrics"]["vmaf"] = 80
    rejected = decide(rows=rows, kwargs=kwargs)
    assert rejected["status"] == "rejected" and rejected["weak_frames"] == 1
    with pytest.raises(ValueError):
        decide(rows=reports(30), kwargs=kwargs)
    wrong = dict(proof(25), fps=30)
    with pytest.raises(ValueError, match="Unqualified resolution proof witness"):
        decide(rows=reports(25), kwargs=wrong)


def test_hevc10_report_proof_requires_native_10bit_source_and_stage():
    q = proof(fps=24)
    q.update(fps=24, source_profile="hevc10",
             original_profile=_profile(1920, 1080, "hevc", "yuv420p10le"),
             stage_profile=_profile(1920, 1080, "ffv1", "yuv420p10le"))
    assert decide(reports(fps=24), q)["status"] == "full_sample_passed"
    q["stage_profile"] = _profile(1920, 1080, "ffv1", "yuv420p")
    with pytest.raises(ValueError, match="Unqualified resolution proof witness"):
        decide(reports(fps=24), q)


@pytest.mark.parametrize("field", ["color_range", "color_space", "color_transfer", "color_primaries"])
@pytest.mark.parametrize("value", [None, "unknown", "unspecified"])
def test_unknown_original_display_cannot_qualify_retention(field, value):
    kwargs = proof()
    # Matching unknown tags on every output used to yield a strict pass even
    # though the original-display witness lacked a color declaration.
    for key in ("original_profile", "stage_profile", "reference_profile", "candidate_profile"):
        profile = kwargs[key]
        for mapping in (profile, profile["video_streams"][0]):
            if value is None:
                mapping.pop(field)
            else:
                mapping[field] = value
    with pytest.raises(ValueError, match="Unqualified resolution proof witness"):
        decide(kwargs=kwargs)


def test_explicit_output_tags_cannot_invent_missing_original_display_color():
    kwargs = proof()
    kwargs["original_profile"].pop("color_range")
    kwargs["original_profile"]["video_streams"][0].pop("color_range")
    with pytest.raises(ValueError, match="Unqualified resolution proof witness"):
        decide(kwargs=kwargs)


def _mp4_proof():
    kwargs = proof()
    points = tuple(Fraction(i, 30) for i in range(120))
    for key in ("source_pts", "stage_pts", "reference_pts", "candidate_pts"):
        kwargs[key] = points
    kwargs.update(container="mp4", reference_packet_bytes=80, candidate_packet_bytes=79)
    return kwargs


def test_mp4_size_requires_both_exact_container_and_packet_wins():
    kwargs = _mp4_proof()
    report = decide(kwargs=kwargs)
    assert report["status"] == "full_sample_passed" and report["container"] == "mp4"
    assert report["packet_size_status"] == "passed"
    kwargs["candidate_packet_bytes"] = 81
    report = decide(kwargs=kwargs)
    assert report["status"] == "rejected" and report["quality_status"] == "full_sample_passed"
    assert report["size_status"] == report["packet_size_status"] == "rejected"


@pytest.mark.parametrize("bad", [None, True, 0, 96])
def test_mp4_packet_proof_missing_or_impossible_is_unqualified(bad):
    kwargs = _mp4_proof()
    kwargs["candidate_packet_bytes"] = bad
    with pytest.raises(ValueError, match="packet"):
        decide(kwargs=kwargs)


@pytest.mark.parametrize("mode", ["decimal", "shift_one_tick", "all_shifted"])
def test_mp4_exact_clock_does_not_accept_rounded_or_shifted_timelines(mode):
    kwargs = _mp4_proof()
    points = list(kwargs["source_pts"])
    if mode == "decimal":
        kwargs["reference_pts"] = tuple(Decimal(i) / 30 for i in range(120))
    elif mode == "shift_one_tick":
        points[1] += Fraction(1, 90000)
        kwargs["reference_pts"] = points
    else:
        for key in ("source_pts", "stage_pts", "reference_pts", "candidate_pts"):
            kwargs[key] = [p + Fraction(1, 90000) for p in points]
    with pytest.raises(ValueError, match="witness"):
        decide(kwargs=kwargs)


def test_mp4_native_24fps_exact_rational_hevc10_proof():
    kwargs = proof(fps=24)
    kwargs.update(original_profile=_profile(1920, 1080, "hevc", "yuv420p10le"),
                  stage_profile=_profile(1920, 1080, "ffv1", "yuv420p10le"),
                  fps=24, source_profile="hevc10", container="mp4",
                  reference_packet_bytes=80, candidate_packet_bytes=79)
    points = tuple(Fraction(i, 24) for i in range(96))
    for key in ("source_pts", "stage_pts", "reference_pts", "candidate_pts"):
        kwargs[key] = points
    result = decide(reports(fps=24), kwargs)
    assert result["status"] == result["quality_status"] == "full_sample_passed"
    assert result["container"] == "mp4" and result["packet_size_status"] == "passed"


@pytest.mark.parametrize("spike_only", [False, True])
def test_relative_cambi_catches_regression_hidden_by_full_reference_clamp(spike_only):
    rows = reports()
    for row in (rows[0], rows[2]):
        for i, frame in enumerate(row["frames"]):
            m = frame["metrics"]
            key = next(k for k in m if k.startswith("cambi_encbd_"))
            # Both encodes improve on the original's CAMBI=1.0; FR clamps
            # each to zero, but the candidate can be worse than x265.
            m["cambi_source"] = 1.0
            m["cambi_full_reference"] = 0.0
            if row is rows[2]:
                m[key] = .4 if not spike_only or i == 45 else .2
    result = decide(rows)
    assert result["five_metric_status"] == "full_sample_passed"
    assert result["banding"]["status"] == "passed"
    assert result["relative_banding"]["status"] == "rejected"
    assert result["relative_banding"]["peak_delta"] == .1
    assert result["relative_banding"]["peak_increased"] is True
    assert result["relative_banding"]["positive_window_indices"] == ([] if spike_only else [0, 1, 2, 3])
    assert result["quality_status"] == result["status"] == "rejected"


def test_relative_cambi_exact_tie_passes():
    rows = reports()
    for frame in rows[2]["frames"]:
        m = frame["metrics"]
        m["cambi_encbd_10_ench_900_encw_1600"] = .3
        m["cambi_full_reference"] = .2
    result = decide(rows)
    assert result["relative_banding"]["status"] == "passed"
    assert result["relative_banding"]["peak_delta"] == 0
    assert result["status"] == "full_sample_passed"
