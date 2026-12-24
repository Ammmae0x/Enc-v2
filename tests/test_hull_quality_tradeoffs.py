"""Synthetic rate-distortion points must honor both quality floors."""

from bot.utils.convex_hull import evaluate_hull_candidates


def _point(kbps, ssim, psnr, crf):
    return {"height": 720, "kbps": kbps, "ssim": ssim, "psnr": psnr, "crf": crf}


def _evaluate(points):
    return evaluate_hull_candidates(
        src_height=1080, ssim_floor=0.94, psnr_floor=38, measured_points=points,
    )


def test_lower_ssim_can_meet_both_floors_at_half_the_bitrate():
    chosen, hull = _evaluate([
        _point(700, 0.96, 35, 28),
        _point(900, 0.95, 40, 26),
        _point(1200, 0.945, 39, 25),
        _point(1800, 0.97, 42, 24),
    ])
    assert chosen.est_kbps == 900
    assert chosen.meets_floor and chosen.on_hull
    assert [p.est_kbps for p in hull if p.on_hull] == [700, 900, 1800]


def test_only_feasible_candidate_must_not_be_pruned():
    chosen, _ = _evaluate([
        _point(700, 0.96, 35, 28), _point(900, 0.95, 40, 26),
    ])
    assert chosen.meets_floor
    assert chosen.est_kbps == 900


def test_equal_bitrate_and_ssim_uses_higher_psnr_independent_of_input_order():
    low = _point(900, 0.95, 35, 28)
    high = _point(900, 0.95, 40, 26)
    for points in ([low, high], [high, low]):
        chosen, hull = _evaluate(points)
        assert chosen.est_psnr == 40
        assert chosen.meets_floor
        assert [p.est_psnr for p in hull if p.on_hull] == [40]


def test_rounded_quality_does_not_eliminate_candidate_that_passed_raw_floor():
    # The report rounds to four SSIM and two PSNR decimal places. The floor
    # is checked on the original measurements before that rounding.
    failed = _point(900, 0.93999, 38, 28)
    passed = _point(900, 0.94001, 38, 26)
    chosen, _ = _evaluate([failed, passed])
    assert chosen.meets_floor
    assert chosen.crf == 26
