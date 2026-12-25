"""Pure regression coverage; no model, media download, or optional imports."""
import json
import struct
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts.transcribe_video import (
    MAX_DURATION,
    MAX_TIMEOUT,
    PROFILES,
    boost_quiet_pcm,
    cgroup_available_mib,
    cpp_cues,
    decode_pcm_bytes,
    faster_whisper_segments,
    local_progress,
    main,
    native_segments,
    owned_cues,
    preflight,
    probe_audio,
    read_local_progress,
    render_cues,
    time_budget,
    windows,
    write_cues,
)


class OfflineTranscriptionTests(unittest.TestCase):
    def test_windows_cover_entire_source_with_bounded_context(self):
        plan = list(windows(103))
        self.assertEqual(plan, [(0, 48, 0, 45), (42, 93, 45, 90), (87, 103, 90, 103)])
        with self.assertRaises(ValueError):
            list(windows(float("nan")))
        core, beam = PROFILES["accurate"]
        self.assertEqual(beam, 5)
        self.assertEqual(list(windows(60, core)), [(0, 27, 0, 24), (21, 51, 24, 48), (45, 60, 48, 60)])
        self.assertTrue(all(end - start <= 30 for start, end, *_ in windows(300, core)))

    def test_context_words_have_one_owner(self):
        word = lambda a, b, t: SimpleNamespace(start=a, end=b, word=t)
        # Same absolute words emitted by both overlapping model windows.
        first = SimpleNamespace(words=[word(43, 44, " good"), word(45, 46, " morning")])
        second = SimpleNamespace(words=[word(1, 2, " good"), word(3, 4, " morning")])
        cues = list(owned_cues([first], 0, 48, 0, 45))
        cues.extend(owned_cues([second], 42, 93, 45, 90))
        self.assertEqual(cues, [(43, 44, "good"), (45, 46, "morning")])

    def test_missing_and_invalid_word_timestamps_are_ignored(self):
        words = [SimpleNamespace(start=None, end=1, word="bad"),
                 SimpleNamespace(start=2, end=float("nan"), word="invalid"),
                 SimpleNamespace(start=4, end=3, word="bad")]
        self.assertEqual(list(owned_cues([SimpleNamespace(words=words)], 0, 5, 0, 5)), [])

    def test_monotonic_srt_and_plain_text(self):
        srt, text, count = render_cues([(0.2, 1.2, "Hello"), (1, 2, "world"), (1, 1.1, "skip")])
        self.assertIn("00:00:00,200 --> 00:00:01,200", srt)
        self.assertIn("00:00:01,200 --> 00:00:02,000", srt)
        self.assertEqual((text, count), ("Hello\nworld\n", 2))
        self.assertEqual(render_cues([]), ("", "", 0))

    def test_long_duration_budget_and_complete_window_coverage(self):
        self.assertEqual(time_budget(10), 900)
        self.assertEqual(time_budget(3600), 3720)
        self.assertEqual(time_budget(3600, "whispercpp"), 9120)
        self.assertEqual(time_budget(MAX_DURATION, "whispercpp"), 36120)
        self.assertEqual(time_budget(MAX_DURATION), 14520)
        self.assertLess(time_budget(MAX_DURATION, "whispercpp"), MAX_TIMEOUT)
        plan = list(windows(MAX_DURATION))
        self.assertEqual(plan[0][0], 0)
        self.assertEqual(plan[-1][1], MAX_DURATION)
        self.assertTrue(all(a[3] == b[2] for a, b in zip(plan, plan[1:])))
        self.assertTrue(all(end - start <= 51 for start, end, *_ in plan))
        with self.assertRaises(ValueError):
            time_budget(MAX_DURATION + 1)

    def test_streaming_cues_and_legacy_adapter_match(self):
        cues = [(0.2, 1.2, "Hello"), (1.2, 3, "world")]
        srt, txt = StringIO(), StringIO()
        count = write_cues(iter(cues), srt, txt)
        self.assertEqual((srt.getvalue(), txt.getvalue(), count), render_cues(cues))
        self.assertEqual(srt.getvalue(), "1\n00:00:00,200 --> 00:00:01,200\nHello\n\n2\n00:00:01,200 --> 00:00:03,000\nworld\n")
        self.assertEqual(txt.getvalue(), "Hello\nworld\n")

    def test_streams_many_cues_without_materializing_transcript(self):
        class Sink:
            count = 0
            largest = 0
            def write(self, text):
                self.count += 1
                self.largest = max(self.largest, len(text))
        srt, txt = Sink(), Sink()
        cues = ((i * .5, i * .5 + .4, "word") for i in range(28_800))
        self.assertEqual(write_cues(cues, srt, txt), 28_800)
        self.assertEqual(txt.count, 28_800)
        self.assertLess(srt.largest, 100)

    def test_native_word_offsets_and_overlap_ownership(self):
        def entry(a, b, text):
            return {"offsets": {"from": a, "to": b}, "text": text}
        def data(entries):
            return {"model": {"multilingual": False}, "params": {"language": "en"},
                    "result": {"language": "en"}, "transcription": entries}
        a = data([entry(22000, 23000, " first"), entry(24000, 25000, " second")])
        b = data([entry(1000, 2000, " first"), entry(3000, 4000, " second"),
                  entry(4000, 5000, " third"), entry(-1000, 20, " invalid")])
        self.assertEqual(list(cpp_cues(a, 0, 27, 0, 24)), [(22, 23, "first")])
        self.assertEqual(list(cpp_cues(b, 21, 51, 24, 48)), [(24, 26, "second third")])
        self.assertEqual(list(cpp_cues(data([]), 0, 27, 0, 24)), [])
        a["model"]["multilingual"] = True
        with self.assertRaises(ValueError):
            list(cpp_cues(a, 0, 27, 0, 24))

    def test_native_cues_are_bounded_and_reject_invalid_offsets(self):
        entries = [{"offsets": {"from": i*1000, "to": i*1000+200}, "text": " phrase"}
                   for i in range(10)]
        entries.append({"offsets": {"from": "bad", "to": 2000}, "text": "invalid"})
        data = {"model": {"multilingual": False}, "params": {"language": "en"},
                "result": {"language": "en"}, "transcription": entries}
        cues = list(cpp_cues(data, 0, 20, 0, 20))
        self.assertEqual(sum(len(t.split()) for _, _, t in cues), 10)
        self.assertTrue(all(b-a <= 5 and len(t) <= 48 for a,b,t in cues))

    def test_local_progress_is_monotonic_and_bounded(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(read_local_progress(root, 100, 0), 0)
            local_progress(root, 24)
            self.assertEqual(read_local_progress(root, 100, 0), 24)
            self.assertFalse((root / "progress.tmp").exists())
            for invalid in (12, 101, float("nan"), float("inf")):
                local_progress(root, invalid)
                self.assertEqual(read_local_progress(root, 100, 24), 24)
            local_progress(root, 100)
            self.assertEqual(read_local_progress(root, 100, 24), 100)

    def test_completion_only_after_successful_sidecar_publication(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "example.wav"
            source.touch()
            command = [str(source), "--model", str(root), "--output-dir", str(root), "--progress"]
            def fake_supervise(_args, output):
                (output / "captions.srt").write_text("test", encoding="utf-8")
                (output / "transcript.txt").write_text("test", encoding="utf-8")
                return {"duration": 1, "cues": 1}
            stdout, stderr = StringIO(), StringIO()
            with patch("scripts.transcribe_video.supervise", fake_supervise), \
                 patch("scripts.transcribe_video.signal.signal"), redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(main(command), 0)
            self.assertIn("100%", stderr.getvalue())
            self.assertIn('"cues": 1', stdout.getvalue())
            self.assertEqual((root / "example.txt").read_text(), "test")
            (root / "example.txt").unlink()
            (root / "example.srt").unlink()
            stderr = StringIO()
            with patch("scripts.transcribe_video.supervise", side_effect=RuntimeError("test failure")), \
                 patch("scripts.transcribe_video.signal.signal"), redirect_stderr(stderr):
                self.assertEqual(main(command), 1)
            self.assertNotIn("100%", stderr.getvalue())
            self.assertFalse((root / "example.srt").exists())
            self.assertFalse((root / "example.txt").exists())

    def test_faster_skips_exact_silence_not_low_volume(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
                (root / name).touch()
            model = Mock(supported_languages=["en"])
            model.transcribe.return_value = ([], None)
            fake_runtime = SimpleNamespace(WhisperModel=Mock(return_value=model))
            muted = Mock(size=100)
            muted.any.return_value = False
            nonzero = Mock(size=100)
            nonzero.any.return_value = True
            finished = Mock()
            args = SimpleNamespace(model=str(root), profile="accurate", audio_track=0, audio_channel="right", quiet_boost=False)
            with patch.dict(sys.modules, {"faster_whisper": fake_runtime}), \
                 patch("scripts.transcribe_video.decode_pcm", side_effect=[muted, nonzero, muted]) as decode:
                self.assertEqual(list(faster_whisper_segments(args, root / "fixture.wav", 60, finished)), [])
            model.transcribe.assert_called_once()
            self.assertTrue(all(call.args[-1] == "right" for call in decode.call_args_list))
            self.assertIs(model.transcribe.call_args.args[0], nonzero)
            self.assertEqual(finished.call_count, 3)
            self.assertEqual([call.kwargs.get("silent", False) for call in finished.call_args_list], [True, False, True])

    def test_native_validates_first_silence_and_preserves_nonzero_context(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("cli", "model.bin", "vad.bin"):
                (root / name).touch()
            (root / "cli").chmod(0o700)
            args = SimpleNamespace(whisper_cli=str(root / "cli"), model=str(root / "model.bin"),
                                   vad_model=str(root / "vad.bin"), profile="accurate", audio_track=0, native_threads=2, audio_channel="left", quiet_boost=False)
            def fake_run(command, **_kwargs):
                path = Path(command[command.index("-of") + 1] + ".json")
                path.write_text(json.dumps({
                    "model": {"multilingual": False}, "params": {"language": "en"},
                    "result": {"language": "en"}, "transcription": [
                        {"offsets": {"from": 4000, "to": 4500}, "text": "hello"}
                    ]}), encoding="utf-8")
            zeros = bytes(20)
            quiet_pcm = bytes(18) + b"\x01\x00"
            finished = Mock()
            with patch("scripts.transcribe_video.decode_pcm_bytes", side_effect=[zeros, zeros, quiet_pcm]) as decode, \
                 patch("scripts.transcribe_video.subprocess.run", side_effect=fake_run) as launches:
                cues = list(native_segments(args, root / "fixture.wav", root, 60, finished))
            self.assertEqual(launches.call_count, 2)
            self.assertTrue(all(call.args[-1] == "left" for call in decode.call_args_list))
            for call in launches.call_args_list:
                command = call.args[0]
                self.assertEqual(command[command.index("-t") + 1], "2")
            # First model's simulated hallucination on digital silence is never emitted.
            self.assertEqual(cues, [(49, 49.5, "hello")])
            self.assertEqual([call.kwargs.get("silent", False) for call in finished.call_args_list], [False, True, False])

            def invalid_model(command, **_kwargs):
                path = Path(command[command.index("-of") + 1] + ".json")
                path.write_text(json.dumps({
                    "model": {"multilingual": True}, "params": {"language": "en"},
                    "transcription": []
                }), encoding="utf-8")
            with patch("scripts.transcribe_video.decode_pcm_bytes", return_value=zeros), \
                 patch("scripts.transcribe_video.subprocess.run", side_effect=invalid_model) as launches:
                with self.assertRaisesRegex(ValueError, "English-only"):
                    list(native_segments(args, root / "fixture.wav", root, 60))
            self.assertEqual(launches.call_count, 1)

    def test_preflight_plans_without_loading_model_or_writing_sidecars(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
                (root / name).write_bytes(b"test")
            source = root / "fixture.wav"
            source.touch()
            args = SimpleNamespace(model=str(root), backend="faster-whisper", profile="accurate",
                                   audio_track=0, audio_channel="mix", quiet_boost=False, max_duration=3600, memory_mib=512, timeout=None)
            with patch("scripts.transcribe_video.shutil.which", return_value="/usr/bin/tool"), \
                 patch("scripts.transcribe_video.importlib.util.find_spec", return_value=object()), \
                 patch("scripts.transcribe_video.probe_audio", return_value=(120, 2)), \
                 patch("scripts.transcribe_video.cgroup_available_mib", return_value=768):
                report = preflight(args, source, root)
                self.assertEqual(report["status"], "preflight_passed")
                self.assertFalse(report["model_loaded"])
                self.assertEqual(report["planned_windows"], 5)
                self.assertEqual(report["inference_threads"], 1)
                self.assertEqual(report["audio_channel"], "mix")
                self.assertFalse(report["quiet_boost"])
                self.assertEqual(report["input_channels"], 2)
                self.assertEqual(report["available_container_mib"], 768)
                self.assertEqual(report["wall_timeout_seconds"], 900)
            self.assertFalse((root / "fixture.srt").exists())
            self.assertFalse((root / "fixture.txt").exists())

    def test_native_preflight_reports_requested_thread_count(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("cli", "model.bin", "vad.bin"):
                (root / name).write_bytes(b"test")
            (root / "cli").chmod(0o700)
            args = SimpleNamespace(whisper_cli=str(root / "cli"), model=str(root / "model.bin"),
                                   vad_model=str(root / "vad.bin"), backend="whispercpp", profile="accurate",
                                   audio_track=0, audio_channel="mix", quiet_boost=False, max_duration=3600, memory_mib=512, timeout=None,
                                   native_threads=2)
            with patch("scripts.transcribe_video.shutil.which", return_value="/usr/bin/tool"), \
                 patch("scripts.transcribe_video.importlib.util.find_spec", return_value=object()), \
                 patch("scripts.transcribe_video.probe_audio", return_value=(120, 2)), \
                 patch("scripts.transcribe_video.cgroup_available_mib", return_value=768):
                report = preflight(args, root / "fixture.wav", root)
            self.assertEqual(report["inference_threads"], 2)
            self.assertEqual(report["planned_windows"], 5)

    def test_native_thread_cli_validation(self):
        for options in (["--native-threads", "3", "--backend", "whispercpp"],
                        ["--native-threads", "2"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as raised:
                main(["example.wav", "--model", "example", *options])
            self.assertEqual(raised.exception.code, 2)

    def test_preflight_rejects_incomplete_runtime_and_low_memory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "fixture.wav"
            source.touch()
            args = SimpleNamespace(model=str(root), backend="faster-whisper", profile="accurate",
                                   audio_track=0, audio_channel="mix", quiet_boost=False, max_duration=3600, memory_mib=512, timeout=None)
            with patch("scripts.transcribe_video.shutil.which", return_value="/usr/bin/tool"), \
                 patch("scripts.transcribe_video.importlib.util.find_spec", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "module is missing"):
                    preflight(args, source, root)
            with patch("scripts.transcribe_video.shutil.which", return_value="/usr/bin/tool"), \
                 patch("scripts.transcribe_video.importlib.util.find_spec", return_value=object()), \
                 patch("scripts.transcribe_video.probe_audio", return_value=(120, 2)), \
                 patch("scripts.transcribe_video.cgroup_available_mib", return_value=500):
                with self.assertRaisesRegex(ValueError, "model files"):
                    preflight(args, source, root)
                for name in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
                    (root / name).write_bytes(b"test")
                with self.assertRaisesRegex(RuntimeError, "memory headroom"):
                    preflight(args, source, root)

    def test_preflight_cli_does_not_launch_worker(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "fixture.wav"
            source.touch()
            command = [str(source), "--model", str(root), "--output-dir", str(root), "--preflight"]
            with patch("scripts.transcribe_video.signal.signal"), \
                 patch("scripts.transcribe_video.preflight", return_value={"status": "preflight_passed"}), \
                 patch("scripts.transcribe_video.supervise") as run, redirect_stdout(StringIO()):
                self.assertEqual(main(command), 0)
                run.assert_not_called()
            self.assertFalse((root / "fixture.srt").exists())
            self.assertFalse((root / "fixture.txt").exists())

    def test_probe_explicit_channel_requires_stereo(self):
        def response(channels):
            return SimpleNamespace(stdout=json.dumps({
                "format": {"duration": "11.0"}, "streams": [{"index": 0, "channels": channels}]
            }).encode())
        for channels in (1, 6, None):
            with patch("scripts.transcribe_video.subprocess.run", return_value=response(channels)):
                self.assertEqual(probe_audio("fixture.wav", 0, 60, "mix"), (11.0, channels))
                for selected in ("left", "right", "recover"):
                    with self.assertRaisesRegex(ValueError, "two-channel"):
                        probe_audio("fixture.wav", 0, 60, selected)
        with patch("scripts.transcribe_video.subprocess.run", return_value=response(2)):
            for selected in ("mix", "left", "right", "recover"):
                self.assertEqual(probe_audio("fixture.wav", 0, 60, selected), (11.0, 2))

    def test_channel_filter_only_changes_for_explicit_selection(self):
        filters = {"mix": "aresample=async=1:first_pts=0",
                   "left": "pan=mono|c0=c0,aresample=async=1:first_pts=0",
                   "right": "pan=mono|c0=c1,aresample=async=1:first_pts=0"}
        for channel, expected in filters.items():
            with patch("scripts.transcribe_video.subprocess.run",
                       return_value=SimpleNamespace(stdout=b"\x01\x00")) as run:
                self.assertEqual(decode_pcm_bytes("fixture.wav", 2, 0, 1, channel), b"\x01\x00")
                command = run.call_args.args[0]
                self.assertEqual(command[command.index("-af") + 1], expected)
                self.assertEqual(command[command.index("-map") + 1], "0:a:2")
                self.assertEqual(command[command.index("-protocol_whitelist") + 1], "file,pipe")

    def test_recovery_only_for_exact_zero_nonempty_mix(self):
        zero, quiet = b"\x00\x00", b"\x01\x00"
        for mixed, left, expected, calls, recovered in (
            (quiet, zero, quiet, 1, 0),
            (b"", quiet, b"", 1, 0),
            (zero, zero, zero, 2, 0),
            (zero, quiet, quiet, 2, 1),
        ):
            stats = {"recovered_windows": 0}
            with patch("scripts.transcribe_video.subprocess.run", side_effect=[
                SimpleNamespace(stdout=mixed), SimpleNamespace(stdout=left)
            ]) as run:
                self.assertEqual(decode_pcm_bytes("fixture.wav", 0, 0, 1, "recover", stats=stats), expected)
                self.assertEqual(run.call_count, calls)
                self.assertEqual(stats["recovered_windows"], recovered)
                if calls == 2:
                    command = run.call_args.args[0]
                    self.assertTrue(command[command.index("-af") + 1].startswith("pan=mono|c0=c0,"))

    def test_quiet_gain_is_bounded_and_does_not_touch_normal_or_silent_pcm(self):
        stats = {}
        empty = b""
        silent = struct.pack("<3h", 0, 0, 0)
        normal = struct.pack("<3h", 0, -32768, 32767)
        for data in (empty, silent, normal, struct.pack("<h", 2048)):
            self.assertEqual(boost_quiet_pcm(data, stats), data)
        self.assertEqual(stats, {})
        quiet = struct.pack("<3h", 100, -100, 0)
        result = boost_quiet_pcm(quiet, stats)
        self.assertEqual(struct.unpack("<3h", result), (3200, -3200, 0))
        self.assertEqual(len(result), len(quiet))
        self.assertEqual(stats["boosted_windows"], 1)
        self.assertEqual(stats["max_boost_db"], 30.1)
        result = boost_quiet_pcm(struct.pack("<3h", 1000, -1000, 500), stats)
        self.assertEqual(struct.unpack("<3h", result), (8192, -8192, 4096))
        self.assertEqual(stats["boosted_windows"], 2)
        self.assertEqual(stats["max_boost_db"], 30.1)
        with self.assertRaisesRegex(ValueError, "16-bit"):
            boost_quiet_pcm(b"\x01")

    def test_quiet_boost_is_opt_in_and_composes_once_with_recovery(self):
        zero = struct.pack("<h", 0)
        quiet = struct.pack("<h", -100)
        with patch("scripts.transcribe_video.subprocess.run", return_value=SimpleNamespace(stdout=quiet)):
            self.assertEqual(decode_pcm_bytes("fixture.wav", 0, 0, 1), quiet)
            self.assertEqual(struct.unpack("<h", decode_pcm_bytes("fixture.wav", 0, 0, 1, quiet_boost=True)), (-3200,))
        stats = {}
        with patch("scripts.transcribe_video.subprocess.run", side_effect=[
            SimpleNamespace(stdout=zero), SimpleNamespace(stdout=quiet)
        ]):
            data = decode_pcm_bytes("fixture.wav", 0, 0, 1, "recover", stats=stats, quiet_boost=True)
        self.assertEqual(struct.unpack("<h", data), (-3200,))
        self.assertEqual(stats["boosted_windows"], 1)
        self.assertEqual(stats["recovered_windows"], 1)

    def test_finite_container_headroom(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(cgroup_available_mib(root))
            (root / "memory.max").write_text(str(1024 * 1024**2))
            (root / "memory.current").write_text(str(384 * 1024**2))
            self.assertEqual(cgroup_available_mib(root), 640)
            (root / "memory.max").write_text("max")
            self.assertIsNone(cgroup_available_mib(root))


if __name__ == "__main__":
    unittest.main()


def test_memory_abort_breakdown_is_diagnostic_and_does_not_credit_cache(tmp_path):
    from scripts.transcribe_video import memory_abort_detail

    mib = 1024**2
    (tmp_path / 'memory.max').write_text(str(1024 * mib))
    (tmp_path / 'memory.current').write_text(str(940 * mib))
    (tmp_path / 'memory.stat').write_text(f'anon {300*mib}\nfile {500*mib}\ninactive_file {400*mib}\n')
    available = cgroup_available_mib(tmp_path)
    assert available == 84  # Inactive file is still charged to the guard.
    detail = memory_abort_detail(available, 128*mib, tmp_path)
    assert detail == 'available=84.0 MiB, worker_tree=128.0 MiB, anon=300.0 MiB, file=500.0 MiB, inactive_file=400.0 MiB'


def test_native_timeout_reports_only_stage_and_reason(tmp_path):
    import subprocess

    from scripts.transcribe_video import (
        WORKER_STAGE_CODES,
        TranscriptionStageError,
        run_local_stage,
    )

    private_command = ['whisper-cli', '-f', '/private/neutral.wav']
    with patch('scripts.transcribe_video.subprocess.run', side_effect=subprocess.TimeoutExpired(private_command, 180)):
        try:
            run_local_stage('native inference', private_command, timeout=180, check=True)
            assert False, 'expected failure'
        except TranscriptionStageError as exc:
            assert exc.worker_code == WORKER_STAGE_CODES[('native inference', 'timeout')]
            assert str(exc) == 'native inference timeout'
            assert '/private/' not in str(exc)


def test_worker_stage_exit_is_specific_but_top_level_remains_failure(tmp_path):
    from scripts.transcribe_video import WORKER_STAGE_CODES, TranscriptionStageError

    args = ['neutral.wav', '--model', 'local-model', '--worker-output', str(tmp_path)]
    with patch('scripts.transcribe_video.worker', side_effect=TranscriptionStageError('audio decoding', 'nonzero exit')), redirect_stderr(StringIO()) as err:
        code = main(args)
    assert code == WORKER_STAGE_CODES[('audio decoding', 'nonzero exit')]
    assert err.getvalue().strip() == 'Transcription failed: audio decoding nonzero exit'


def test_staged_pcm_decodes_every_window_before_loading_model(tmp_path):
    import numpy as np
    for name in ('model.bin', 'config.json', 'tokenizer.json', 'vocabulary.txt'):
        (tmp_path / name).touch()
    args = SimpleNamespace(model=str(tmp_path), profile='accurate', audio_track=0,
                           audio_channel='mix', quiet_boost=False, staged_pcm=True)
    actions = []
    pcm = [b'\x00\x00', b'\x01\x00\x02\x00', b'']
    model = Mock(supported_languages=['en'])
    model.transcribe.return_value = ([], None)
    def decode(*_args, **_kwargs):
        actions.append('decode')
        return pcm.pop(0)
    def load(*_args, **_kwargs):
        actions.append('load_model')
        return model
    fake_runtime = SimpleNamespace(WhisperModel=Mock(side_effect=load))
    finished = Mock()
    stats = {}
    with patch.dict(sys.modules, {'faster_whisper': fake_runtime}), patch('scripts.transcribe_video.decode_pcm_bytes', side_effect=decode), patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'):
        assert list(faster_whisper_segments(args, tmp_path / 'neutral.wav', 60, finished, stats=stats, output=tmp_path)) == []
    assert actions == ['decode', 'decode', 'decode', 'load_model']
    assert stats['staged_pcm_bytes'] == 4 and stats['staged_pcm_windows'] == 1
    assert stats['staged_pcm_cache_advised_windows'] in (0, 1)
    np.testing.assert_array_equal(model.transcribe.call_args.args[0], np.array([1, 2], dtype=np.float32)/32768)
    assert [c.kwargs.get('silent', False) for c in finished.call_args_list] == [True, False, False]
    assert not list(tmp_path.glob('staged-pcm-*'))


def test_staged_pcm_fails_closed_if_disk_reserve_would_be_consumed(tmp_path):
    from unittest.mock import patch

    from scripts.transcribe_video import staged_pcm_budget
    with patch('scripts.transcribe_video.shutil.disk_usage', return_value=SimpleNamespace(free=256*1024**2)), patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'):
        try:
            staged_pcm_budget(180, 24, tmp_path)
            assert False, 'expected disk admission failure'
        except RuntimeError as exc:
            assert 'disk headroom' in str(exc)
    assert not list(tmp_path.iterdir())


def test_staged_pcm_rejects_memory_filesystem(tmp_path):
    from scripts.transcribe_video import staging_filesystem_type
    with patch('scripts.transcribe_video.subprocess.run', return_value=SimpleNamespace(stdout='tmpfs\n')):
        try:
            staging_filesystem_type(tmp_path)
            assert False, 'expected rejection'
        except RuntimeError as exc:
            assert 'disk-backed' in str(exc)


def test_staged_pcm_rechecks_disk_before_nonzero_write(tmp_path):
    from scripts.transcribe_video import stage_pcm_windows

    args = SimpleNamespace(audio_track=0, audio_channel='mix', quiet_boost=False, staging_reserve_mib=256)
    with patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'), patch(
        'scripts.transcribe_video.shutil.disk_usage', side_effect=[
            SimpleNamespace(free=1024**3), SimpleNamespace(free=256*1024**2)
        ]
    ), patch('scripts.transcribe_video.decode_pcm_bytes', return_value=b'\x01\x00'):
        try:
            stage_pcm_windows(args, tmp_path / 'neutral.wav', 1, 24, tmp_path)
            assert False, 'expected disk headroom failure'
        except RuntimeError as exc:
            assert 'remaining disk headroom' in str(exc)
    assert not list(tmp_path.iterdir())


def test_staged_pcm_failed_durable_write_prevents_model_load(tmp_path):
    import errno

    from scripts.transcribe_video import TranscriptionStageError
    for name in ('model.bin', 'config.json', 'tokenizer.json', 'vocabulary.txt'):
        (tmp_path / name).touch()
    args = SimpleNamespace(model=str(tmp_path), profile='accurate', audio_track=0,
                           audio_channel='mix', quiet_boost=False, staged_pcm=True)
    model = Mock(supported_languages=['en'])
    model.transcribe.return_value = ([], None)
    fake_runtime = SimpleNamespace(WhisperModel=Mock(return_value=model))
    with patch.dict(sys.modules, {'faster_whisper': fake_runtime}), patch(
        'scripts.transcribe_video.decode_pcm_bytes', return_value=b'\x01\x00'
    ), patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'), patch(
        'scripts.transcribe_video.os.fsync', side_effect=OSError(errno.ENOSPC, 'disk full', '/private/neutral.pcm')
    ):
        try:
            list(faster_whisper_segments(args, tmp_path / 'neutral.wav', 1, output=tmp_path))
            assert False, 'expected durable write failure before inference'
        except TranscriptionStageError as exc:
            assert str(exc) == 'PCM staging disk I/O failure'
            assert '/private/' not in str(exc)
    fake_runtime.WhisperModel.assert_not_called()
    assert not list(tmp_path.glob('staged-pcm-*'))


def test_staged_pcm_cache_advice_failure_is_still_nonfatal(tmp_path):
    from scripts.transcribe_video import stage_pcm_windows

    args = SimpleNamespace(audio_track=0, audio_channel='mix', quiet_boost=False, staging_reserve_mib=256)
    stats = {}
    with patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'), patch(
        'scripts.transcribe_video.shutil.disk_usage', return_value=SimpleNamespace(free=1024**3)
    ), patch('scripts.transcribe_video.decode_pcm_bytes', return_value=b'\x01\x00'), patch(
        'scripts.transcribe_video.os.posix_fadvise', side_effect=OSError('advice unavailable')
    ):
        entries = stage_pcm_windows(args, tmp_path / 'neutral.wav', 1, 24, tmp_path, stats=stats)
    path, length, silent = entries[0]
    assert path.read_bytes() == b'\x01\x00'
    assert length == 2 and not silent
    assert stats['staged_pcm_cache_advised_windows'] == 0


def test_staged_pcm_runtime_disk_error_has_fixed_exit_code(tmp_path):
    from scripts.transcribe_video import WORKER_STAGE_CODES, TranscriptionStageError

    args = ['neutral.wav', '--model', 'local-model', '--worker-output', str(tmp_path)]
    failure = TranscriptionStageError('PCM staging', 'disk I/O failure')
    with patch('scripts.transcribe_video.worker', side_effect=failure), redirect_stderr(StringIO()) as err:
        code = main(args)
    assert code == WORKER_STAGE_CODES[('PCM staging', 'disk I/O failure')]
    assert err.getvalue().strip() == 'Transcription failed: PCM staging disk I/O failure'


def test_exact_silent_ct_staging_never_loads_model(tmp_path):
    """Two confirmed silent windows need no model or inference."""
    for name in ('model.bin', 'config.json', 'tokenizer.json', 'vocabulary.txt'):
        (tmp_path / name).write_bytes(b'model')
    args = SimpleNamespace(model=str(tmp_path), profile='accurate', audio_track=0,
                           audio_channel='mix', quiet_boost=False, staged_pcm=True)
    finished = Mock()
    phase = Mock()
    fake_runtime = SimpleNamespace(WhisperModel=Mock(side_effect=AssertionError('unneeded model load')))
    with patch.dict(sys.modules, {'faster_whisper': fake_runtime}), patch(
        'scripts.transcribe_video.decode_pcm_bytes', return_value=b'\x00\x00' * 100
    ), patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'):
        assert list(faster_whisper_segments(args, tmp_path / 'neutral.wav', 30,
                                           finished, output=tmp_path, phase_changed=phase)) == []
    assert [c.args[0] for c in finished.call_args_list] == [24, 30]
    assert [c.kwargs for c in finished.call_args_list] == [{'silent': True}, {'silent': True}]
    phase.assert_not_called()
    fake_runtime.WhisperModel.assert_not_called()
    assert not list(tmp_path.glob('staged-pcm-*'))


def test_unconfirmed_ct_staging_still_runs_model_setup(tmp_path):
    """An empty decode or incomplete artifacts are not confirmed silence."""
    for name in ('model.bin', 'config.json', 'tokenizer.json', 'vocabulary.txt'):
        (tmp_path / name).write_bytes(b'model')
    args = SimpleNamespace(model=str(tmp_path), profile='accurate', audio_track=0,
                           audio_channel='mix', quiet_boost=False, staged_pcm=True)
    fake = Mock(supported_languages=['en'])
    fake_runtime = SimpleNamespace(WhisperModel=Mock(return_value=fake))
    for pcm in (b'', b'\x00\x00'):
        if pcm:
            (tmp_path / 'tokenizer.json').write_bytes(b'')
        finished = Mock()
        with patch.dict(sys.modules, {'faster_whisper': fake_runtime}), patch(
            'scripts.transcribe_video.decode_pcm_bytes', return_value=pcm
        ), patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'):
            assert list(faster_whisper_segments(args, tmp_path / 'neutral.wav', 24,
                                               finished, output=tmp_path)) == []
    assert fake_runtime.WhisperModel.call_count == 2
    fake.transcribe.assert_not_called()
