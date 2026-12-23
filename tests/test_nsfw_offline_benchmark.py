"""The aggregate benchmark stays local and does not treat missing scores as negatives."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock

import pytest

from bot.utils import nsfw_visual

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_nsfw.py"
SPEC = importlib.util.spec_from_file_location("enc_nsfw_benchmark", SCRIPT)
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


@pytest.mark.parametrize("scores,planned,expected", [
    ([0.85], 8, "flagged"),
    ([0.65, 0.65], 8, "flagged"),
    ([0.3, 0.4], 8, "unavailable"),
    ([0.3] * 8, 8, "no_flag"),
    ([0.99] * 9, 8, "unavailable"),
    ([float("nan")], 8, "unavailable"),
    (None, 8, "unavailable"),
])
def test_benchmark_verdict_matches_parent(scores, planned, expected):
    assert bench.verdict(scores, planned) == expected
    if nsfw_visual._valid_scores(scores) and len(scores) <= planned:
        assert (expected == "flagged") == (nsfw_visual._positive_score(scores) is not None)


def test_aggregate_exposes_unavailable_and_recall_denominator():
    rows = [{"label": label, "status": result} for label, result in (
        ("nsfw", "flagged"), ("nsfw", "no_flag"), ("nsfw", "unavailable"),
        ("sfw", "flagged"), ("sfw", "no_flag"), ("sfw", "unavailable"),
    )]
    result = bench.summary(rows)
    assert result["coverage"] == pytest.approx(2/3, abs=1e-6)
    assert result["positive_recall_scored_only"] == .5
    assert result["positive_recall_all_labelled"] == pytest.approx(1/3, abs=1e-6)
    assert result["negative_specificity_scored_only"] == .5
    assert result["negative_specificity_all_labelled"] == pytest.approx(1/3, abs=1e-6)
    assert bench.summary([{"label": "sfw", "status": "no_flag"}])["positive_recall_all_labelled"] is None


def test_manifest_rejects_invalid_timestamp_and_missing_files_without_paths(tmp_path):
    video = tmp_path / "private-name.mp4"
    video.touch()
    manifest = tmp_path / "manifest.json"
    entry = {"path": video.name, "label": "sfw", "timestamps": [0.5, 1.5]}
    manifest.write_text(json.dumps([entry]))
    assert bench.load_manifest(manifest, "balanced") == [(video, "sfw", [0.5, 1.5])]
    for changes in ({"timestamps": [1.5, 0.5]}, {"timestamps": [0.5, 0.5]},
                    {"timestamps": [True]}, {"timestamps": list(range(9))},
                    {"path": "missing-private-name.mp4"}, {"label": "other"}):
        manifest.write_text(json.dumps([{**entry, **changes}]))
        with pytest.raises(ValueError) as exc:
            bench.load_manifest(manifest, "balanced")
        assert "private-name" not in str(exc.value)


def test_cli_real_safe_synthetic_video_uses_pinned_model_without_reporting_path(tmp_path):
    model = os.environ.get("ENC_NSFW_MODEL_PATH")
    if not model or not shutil.which("ffmpeg"):
        pytest.skip("Pinned model and FFmpeg required")
    source = tmp_path / "private-safe-control.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=blue:s=128x128:d=1", "-threads", "1", "-c:v", "libx264", str(source)],
                   check=True, timeout=15)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"path": source.name, "label": "sfw", "timestamps": [0.15, 0.5, 0.8]}]))
    result = subprocess.run([os.sys.executable, str(SCRIPT), "--manifest", str(manifest),
                             "--mode", "balanced", "--model", model, "--cap", "512"],
                            capture_output=True, text=True, check=True, timeout=30)
    assert source.name not in result.stdout and source.name not in result.stderr
    data = json.loads(result.stdout)
    assert data["results"][0]["sampled"] == 3
    assert len(data["results"][0]["nsfw_scores"]) == 3
    assert data["results"][0]["status"] == "no_flag"
    assert data["summary"]["tn"] == 1
    assert data["summary"]["positive_recall_all_labelled"] is None


def test_benchmark_reaps_process_group_on_nonzero_worker(monkeypatch, tmp_path):
    proc = Mock(pid=12345, returncode=2)
    proc.communicate.return_value = (b"", None)
    proc.poll.return_value = 2
    monkeypatch.setattr(bench.subprocess, "Popen", Mock(return_value=proc))
    stop = Mock()
    monkeypatch.setattr(bench.os, "killpg", stop)
    result = bench.run_worker(tmp_path / "local.mp4", [0], "balanced", 384, {})
    assert result["status"] == "unavailable"
    stop.assert_called_once_with(12345, bench.signal.SIGKILL)


def test_benchmark_and_runtime_share_policy_source_and_boundary_rules():
    assert Path(bench.SCAN_POLICY.__file__).resolve() == Path(nsfw_visual.visual_scan_policy.__file__).resolve()
    for scores in ([.849999], [.85], [.65, .649999], [.65, .65], [.4] * 8):
        for planned in (1, 2, 8, 16):
            assert bench.verdict(scores, planned) == nsfw_visual.visual_scan_policy.verdict(scores, planned)
    assert bench.SCAN_POLICY.sample_plan(0, 60, 1920, 1080, "balanced") == nsfw_visual._plan(
        {"duration": 60, "width": 1920, "height": 1080}, "balanced")
