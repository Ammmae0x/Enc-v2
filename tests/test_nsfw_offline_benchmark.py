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
from bot.utils.media_profile import parse_ffprobe_payload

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
    assert result["precision_scored"] == .5
    assert result["f1_scored"] == .5
    assert result["accuracy_all_labelled"] == pytest.approx(1/3, abs=1e-6)
    assert result["positive_recall_all_labelled_ci95"][0] < 1/3 < result["positive_recall_all_labelled_ci95"][1]
    negative_only = bench.summary([{"label": "sfw", "status": "no_flag"}] * 2)
    assert negative_only["positive_recall_all_labelled"] is None
    assert negative_only["positive_recall_all_labelled_ci95"] is None
    assert negative_only["precision_scored"] is None
    assert negative_only["negative_specificity_all_labelled_ci95"][0] == pytest.approx(.34238, abs=.001)
    assert negative_only["negative_specificity_all_labelled_ci95"][1] == 1


def test_manifest_rejects_invalid_timestamp_and_missing_files_without_paths(tmp_path):
    video = tmp_path / "private-name.mp4"
    video.touch()
    manifest = tmp_path / "manifest.json"
    entry = {"path": video.name, "label": "sfw", "timestamps": [0.5, 1.5]}
    manifest.write_text(json.dumps([entry]))
    assert bench.load_manifest(manifest, "balanced") == [(video, "sfw", [0.5, 1.5])]
    manifest.write_text(json.dumps([{"path": video.name, "label": "sfw"}]))
    assert bench.load_manifest(manifest, "balanced") == [(video, "sfw", None)]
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
    manifest.write_text(json.dumps([
        {"path": source.name, "label": "sfw", "timestamps": [0.15, 0.5, 0.8]},
        {"path": source.name, "label": "sfw"},
    ]))
    result = subprocess.run([os.sys.executable, str(SCRIPT), "--manifest", str(manifest),
                             "--mode", "balanced", "--model", model, "--cap", "512"],
                            capture_output=True, text=True, check=True, timeout=30)
    assert source.name not in result.stdout and source.name not in result.stderr
    data = json.loads(result.stdout)
    assert data["results"][0]["sampled"] == 3
    assert len(data["results"][0]["nsfw_scores"]) == 3
    assert data["results"][0]["status"] == "no_flag"
    automatic = data["results"][1]
    assert automatic["plan"] == "automatic" and automatic["planned"] == 4
    # The real bounded decoder may miss a frame under CPU contention. The
    # plan is deterministic; incomplete negative evidence must remain unavailable.
    assert 1 <= automatic["sampled"] <= 4
    complete = automatic["sampled"] == 4
    assert automatic["status"] == ("no_flag" if complete else "unavailable")
    assert data["summary"]["tn"] == (2 if complete else 1)
    assert data["summary"]["unavailable_negative"] == (0 if complete else 1)
    assert data["entries"] == 2 and data["unique_sources"] == 1
    assert data["repeated_sources"] is True
    assert data["summary"]["negative_specificity_all_labelled_ci95"] is None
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


@pytest.mark.parametrize("fmt,streams,expected_cap", [
    ({"start_time": "1", "duration": "30"}, [
        {"codec_type": "audio", "duration": "30"},
        {"codec_type": "video", "width": 1080, "height": 1920, "start_time": "4", "duration": "10"},
    ], 384),
    ({}, [
        {"codec_type": "video", "width": 400, "height": 400, "disposition": {"attached_pic": 1}},
        {"codec_type": "video", "width": 3840, "height": 2160, "tags": {"DURATION": "00:00:09.000"}},
        {"codec_type": "audio", "duration": "15"},
    ], 768),
    ({"duration": "10"}, [
        {"codec_type": "video", "width": 640, "height": 360, "duration": "0.2"},
    ], 384),
])
def test_automatic_plan_matches_runtime_on_primary_video(monkeypatch, tmp_path, fmt, streams, expected_cap):
    payload = {"format": fmt, "streams": streams}
    fake = Mock(return_value=Mock(returncode=0, stdout=json.dumps(payload).encode()))
    monkeypatch.setattr(bench.subprocess, "run", fake)
    actual = bench.automatic_plan(tmp_path / "private.mp4", "thorough")
    expected = nsfw_visual._plan(parse_ffprobe_payload(payload, "synthetic"), "thorough")
    assert actual == expected
    assert actual[1] == expected_cap
    assert "-protocol_whitelist" in fake.call_args.args[0]


def test_automatic_plan_never_runs_worker_below_required_cap(tmp_path, monkeypatch, capsys):
    source = tmp_path / "local-only.mp4"
    source.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"path": source.name, "label": "nsfw"}]))
    monkeypatch.setattr(bench, "load_worker", lambda: type("Worker", (), {
        "MODELS": {"thorough": ("model", "url", 1, "sha", "MODEL")},
        "_valid_model": staticmethod(lambda *args: True),
        "_SITE_ROOTS_ENV": "ROOTS",
    })())
    monkeypatch.setattr(bench, "automatic_plan", lambda *args: ([0.5, 1.5], 768))
    run = Mock()
    monkeypatch.setattr(bench, "run_worker", run)
    bench.main(["--manifest", str(manifest), "--model", str(tmp_path / "model"), "--cap", "384"])
    data = json.loads(capsys.readouterr().out)
    assert data["results"][0]["reason"] == "cap_below_plan"
    assert data["summary"]["unavailable_positive"] == 1
    assert data["summary"]["positive_recall_all_labelled"] == 0
    run.assert_not_called()


def test_manifest_rejects_conflicting_labels_for_same_source(tmp_path):
    src = tmp_path / "private.mp4"
    src.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([
        {"path": src.name, "label": "sfw"},
        {"path": src.name, "label": "nsfw", "timestamps": [0.1]},
    ]))
    with pytest.raises(ValueError, match="Conflicting label") as exc:
        bench.load_manifest(manifest, "thorough")
    assert src.name not in str(exc.value)


def test_labelled_directories_make_safe_deterministic_local_plan(tmp_path):
    safe = tmp_path / "safe"
    positive = tmp_path / "positive"
    safe.mkdir()
    positive.mkdir()
    (safe / "b.mp4").touch()
    (safe / "a.PNG").touch()
    (safe / ".ignored.mp4").touch()
    (safe / "ignore.txt").touch()
    (safe / "nested").mkdir()
    (safe / "nested" / "not-recursive.mp4").touch()
    (positive / "fixture.mkv").touch()
    (positive / "ignored-link.mp4").symlink_to(safe / "b.mp4")
    items = bench.load_labelled_directories(safe, positive)
    assert items == [
        (safe / "a.PNG", "sfw", [0.0]),
        (safe / "b.mp4", "sfw", None),
        (positive / "fixture.mkv", "nsfw", None),
    ]
    with pytest.raises(ValueError, match="different directories"):
        bench.load_labelled_directories(safe, safe)
    with pytest.raises(ValueError, match="not available"):
        bench.load_labelled_directories(safe / "missing", None)


def test_folder_cli_requires_explicit_choice_and_keeps_labels(tmp_path, monkeypatch, capsys):
    safe = tmp_path / "safe"
    safe.mkdir()
    (safe / "private.png").touch()
    monkeypatch.setattr(bench, "load_worker", lambda: type("Worker", (), {
        "MODELS": {"thorough": ("model", "url", 1, "sha", "MODEL")},
        "_valid_model": staticmethod(lambda *args: True),
        "_SITE_ROOTS_ENV": "ROOTS",
    })())
    run = Mock(return_value={"status": "no_flag", "sampled": 1, "planned": 1})
    monkeypatch.setattr(bench, "run_worker", run)
    bench.main(["--sfw-dir", str(safe), "--model", str(tmp_path / "model")])
    output = capsys.readouterr().out
    assert "private.png" not in output
    data = json.loads(output)
    assert data["summary"]["tn"] == 1 and data["results"][0]["plan"] == "explicit"
    assert run.call_args.args[1] == [0.0]
    with pytest.raises(SystemExit):
        bench.main(["--manifest", str(tmp_path / "manifest.json"), "--sfw-dir", str(safe),
                    "--model", str(tmp_path / "model")])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_worker_can_decode_jpeg_still_at_zero_without_seek(tmp_path):
    import time
    from PIL import Image
    worker = bench.load_worker()
    source = tmp_path / "safe.jpg"
    np = pytest.importorskip("numpy")
    pixels = np.random.default_rng(22).integers(0, 256, (427, 640, 3), dtype=np.uint8)
    Image.fromarray(pixels).save(source, format="JPEG")
    frame = worker._decode_frame(str(source), 0.0, time.monotonic() + 8)
    assert len(frame) == worker.FRAME_BYTES


def test_manifest_rejects_conflicting_labels_on_hardlinked_source(tmp_path):
    source = tmp_path / "private.mp4"
    source.touch()
    alias = tmp_path / "another-private.mp4"
    os.link(source, alias)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([
        {"path": source.name, "label": "sfw"},
        {"path": alias.name, "label": "nsfw"},
    ]))
    with pytest.raises(ValueError, match="Conflicting label") as exc:
        bench.load_manifest(manifest, "balanced")
    assert source.name not in str(exc.value) and alias.name not in str(exc.value)


def test_labelled_directories_reject_cross_label_hardlinks(tmp_path):
    safe, positive = tmp_path / "safe", tmp_path / "positive"
    safe.mkdir()
    positive.mkdir()
    source = safe / "private.png"
    source.touch()
    alias = positive / "another-private.png"
    os.link(source, alias)
    with pytest.raises(ValueError, match="Conflicting label"):
        bench.load_labelled_directories(safe, positive)


def test_same_label_hardlinks_do_not_inflate_independent_sources(tmp_path, monkeypatch, capsys):
    safe = tmp_path / "safe"
    safe.mkdir()
    source = safe / "private.png"
    source.touch()
    os.link(source, safe / "duplicate.png")
    monkeypatch.setattr(bench, "load_worker", lambda: type("Worker", (), {
        "MODELS": {"thorough": ("model", "url", 1, "sha", "MODEL")},
        "_valid_model": staticmethod(lambda *args: True),
        "_SITE_ROOTS_ENV": "ROOTS",
    })())
    monkeypatch.setattr(bench, "run_worker", Mock(return_value={"status": "no_flag", "sampled": 1, "planned": 1}))
    bench.main(["--sfw-dir", str(safe), "--model", str(tmp_path / "model")])
    data = json.loads(capsys.readouterr().out)
    assert data["entries"] == 2 and data["unique_sources"] == 1
    assert data["repeated_sources"] is True
    assert data["summary"]["negative_specificity_all_labelled_ci95"] is None


def test_benchmark_reports_separate_measured_worker_and_decoder_peaks(monkeypatch, tmp_path):
    payload = {"scores": [0.2], "decoded": 1, "inference_errors": 0,
               "peak_rss_mib": 123.4, "decoder_peak_rss_mib": 65.2,
               "not_diagnostic": "private-path"}
    proc = Mock(pid=12345, returncode=0)
    proc.communicate.return_value = (json.dumps(payload).encode(), None)
    proc.poll.return_value = 0
    monkeypatch.setattr(bench.subprocess, "Popen", Mock(return_value=proc))
    row = bench.run_worker(tmp_path / "private.mp4", [0], "balanced", 384, {})
    assert row["worker_peak_rss_mib"] == 123.4
    assert row["decoder_peak_rss_mib"] == 65.2
    assert row["decoded"] == 1 and row["inference_errors"] == 0
    payload.update(scores=[], decoded=0)
    proc.communicate.return_value = (json.dumps(payload).encode(), None)
    empty = bench.run_worker(tmp_path / "private.mp4", [0], "balanced", 384, {})
    assert empty["status"] == "unavailable" and empty["reason"] == "no_frames"
    assert "private-path" not in json.dumps(row)
    info = bench.resource_summary([row, {"status": "unavailable"}])
    assert info["worker_peak_rss_mib_max"] == 123.4
    assert info["decoder_peak_rss_mib_max"] == 65.2
    assert info["worker_peak_rss_reported"] == 1 and info["decoder_peak_rss_reported"] == 1
    missing = bench.resource_summary([{"status": "unavailable"}])
    assert missing["worker_peak_rss_mib_max"] is None
    assert missing["worker_peak_rss_reported"] == 0


def test_benchmark_keeps_sanitized_setup_failure_and_measured_rss(monkeypatch, tmp_path):
    payload = {"failure": "runtime_setup", "stage": "runtime_import",
               "error_kind": "import", "allocation_failure": False, "peak_rss_mib": 124.9,
               "decoder_peak_rss_mib": "private-path", "raw": "private-path"}
    proc = Mock(pid=12345, returncode=2)
    proc.communicate.return_value = (json.dumps(payload).encode(), None)
    proc.poll.return_value = 2
    monkeypatch.setattr(bench.subprocess, "Popen", Mock(return_value=proc))
    monkeypatch.setattr(bench.os, "killpg", Mock())
    row = bench.run_worker(tmp_path / "private.mp4", [0], "balanced", 384, {})
    assert row["status"] == "unavailable" and row["sampled"] == 0 and row["planned"] == 1
    assert row["reason"] == "runtime_setup" and row["stage"] == "runtime_import"
    assert row["worker_peak_rss_mib"] == 124.9
    assert row["decoder_peak_rss_mib"] is None
    assert "private-path" not in json.dumps(row)
