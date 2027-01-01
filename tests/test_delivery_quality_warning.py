"""Final quality evidence is about retained bytes, not retry policy or discarded outputs."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import quality_outcome as outcome


@pytest.mark.parametrize("settings,score,expected_threshold,expected_flag", [
    ({"auto_quality_check": True, "auto_quality_retry": False, "quality_ssim_threshold": .93}, .9239, .93, True),
    ({"auto_quality_check": True, "quality_ssim_threshold": .90, "quality_guard_enabled": True, "min_ssim_threshold": .95}, .92, .95, True),
    ({"auto_quality_check": True, "quality_ssim_threshold": .96, "quality_guard_enabled": True, "min_ssim_threshold": .93}, .95, .96, True),
    ({"auto_quality_check": True, "quality_ssim_threshold": .93}, .93, .93, False),
    ({"quality_guard_enabled": True, "min_ssim_threshold": .93}, .98, .93, False),
    ({"auto_quality_check": False, "quality_guard_enabled": False}, .8, None, None),
    ({"auto_quality_check": True, "quality_ssim_threshold": .93}, None, None, None),
    ({"auto_quality_check": True, "quality_ssim_threshold": .93}, float("nan"), None, None),
    ({"auto_quality_check": True, "quality_ssim_threshold": .93}, True, None, None),
    ({"auto_quality_check": True, "quality_ssim_threshold": "private"}, .9, None, None),
])
def test_final_warning_uses_only_current_measured_score_and_enabled_checks(settings, score, expected_threshold, expected_flag):
    info = {"ssim": score, "quality_below_threshold": True, "quality_warning_threshold": .99}
    outcome.finalize_quality_warning(info, settings)
    assert info.get("quality_warning_threshold") == expected_threshold
    assert info.get("quality_below_threshold") is expected_flag


def test_disabled_retry_still_warns_and_keeps_actual_output(monkeypatch, tmp_path):
    from bot.utils import quality_utils

    out = tmp_path / "encoded.mkv"
    out.write_bytes(b"retained")
    execute = AsyncMock()
    monkeypatch.setattr(quality_utils, "metrics", AsyncMock(return_value={"ssim": .9239, "psnr": 31}))
    settings = {"auto_quality_check": True, "auto_quality_retry": False, "quality_ssim_threshold": .93}
    info = {}
    asyncio.run(quality_utils.measure_and_retry("source.mkv", str(out), 10, info, settings, [], execute))
    outcome.finalize_quality_warning(info, settings)
    assert outcome.low_ssim_warning(info) == "⚠️ Low SSIM (0.9239 < 0.93)"
    execute.assert_not_awaited()
    assert out.read_bytes() == b"retained"


def test_final_warning_updates_after_retry_and_handles_legacy_precision():
    settings = {"auto_quality_check": True, "quality_ssim_threshold": .93}
    info = {"ssim": .9296, "quality_retry": True}
    outcome.finalize_quality_warning(info, settings)
    assert outcome.low_ssim_warning(info) == "⚠️ Low SSIM (0.9296 < 0.93)"
    info["ssim"] = .951
    outcome.finalize_quality_warning(info, settings)
    assert outcome.low_ssim_warning(info) is None
    assert info["quality_retry"] is True
    assert outcome.low_ssim_warning({"ssim": .92, "quality_below_threshold": True}, {"min_ssim_threshold": .93})
    assert outcome.low_ssim_warning({"ssim": .96, "quality_below_threshold": True, "quality_warning_threshold": .93}) is None


def test_discarded_output_quality_is_cleared_and_checkpoint_replaces_old_evidence(tmp_path):
    from bot.utils.journal_utils import record_checkpoint, load_valid_checkpoint

    info = {"ssim": .9, "psnr": 29, "quality_below_threshold": True,
            "quality_warning_threshold": .93, "quality_retry": True, "retry_old_ssim": .8,
            "quality_retry_skipped": "admission", "category": "general",
            "auto_sub_attempt": {"status": "planned"}}
    old, source = tmp_path / "old.mkv", tmp_path / "original.mkv"
    old.write_bytes(b"candidate")
    source.write_bytes(b"source")
    journal = str(tmp_path / "journal.json")
    qid = (100, 9)
    record_checkpoint(qid, "ENCODED", dl_path=str(source), out_path=str(old),
                      extra={"decisions": dict(info)}, path=journal)
    outcome.clear_discarded_quality(info)
    assert info == {"category": "general", "auto_sub_attempt": {"status": "planned"}}
    record_checkpoint(qid, "ENCODED", dl_path=str(source), out_path=str(source),
                      extra={"decisions": info}, path=journal)
    resumed = load_valid_checkpoint(qid, path=journal)
    assert resumed["decisions"] == info
    assert Path(resumed["out_path"]) == source


def test_warning_integration_precedes_checkpoint_and_both_substitution_paths_clear():
    # These stable integration markers complement the real journal test:
    # final evidence is stored after retry, and replacement bytes get clean decisions.
    root = Path(__file__).resolve().parents[1]
    code = (root / "bot/workers/auto/transcode_encode_exec.py").read_text()
    final = code.index("finalize_quality_warning(ctx.decisions, ctx.policies)")
    assert code.index("await quality_utils.measure_and_retry(", 0, final) < final
    assert code.index('record_checkpoint,\n                    ctx.queue_id,\n                    "ENCODED"', final) > final
    for start, end in [('ctx.decisions["size_guard_remuxed"] = True', '        if ctx.size_guard_note:'),
                       ('if _sg_res.get("use_original")', '    if (ctx.policies.get("auto_compare_sheet")')]:
        branch = code[code.index(start):code.index(end, code.index(start))]
        assert branch.index("clear_discarded_quality(ctx.decisions)") < branch.index('extra={"decisions": ctx.decisions}')
