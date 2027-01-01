"""Original-pixel retention staging and fail-closed raw hash witnesses."""
from fractions import Fraction
import hashlib

import pytest

from bot.utils.av1_resolution_stage import (
    MAX_RETENTION_HASH_BYTES,
    MAX_RETENTION_STAGE_BYTES,
    parse_retention_framehash,
    read_retention_hash,
    retention_framehash_argv,
    retention_stage_argv,
    verify_retention_stage_hashes,
)


def _witness(*, frames=120, origin=0, changed=None, fps=30, frame_bytes=3110400, timebase=1000):
    headers = ["#format: frame checksums", "#version: 2", "#hash: SHA256",
               f"#tb 0: 1/{timebase}", "#media_type 0: video", "#codec_id 0: rawvideo",
               "#dimensions 0: 1920x1080", "#sar 0: 1/1"]
    rows = []
    for i in range(frames):
        pts = origin + round(i * timebase / fps)
        h = hashlib.sha256(str(i).encode()).hexdigest()
        if i == changed:
            h = "a" * 64
        rows.append(f"0, {pts}, {pts}, {round(timebase / fps)}, {frame_bytes}, {h}")
    return "\n".join(headers + rows) + "\n"


def test_stage_command_is_unfiltered_bounded_and_no_overwrite():
    argv = retention_stage_argv("source.mkv", "stage.mkv", 16)
    assert argv[argv.index("-ss") + 1] == "16"
    assert argv[argv.index("-frames:v") + 1] == "120"
    assert argv[argv.index("-fs") + 1] == str(MAX_RETENTION_STAGE_BYTES)
    assert "-vf" not in argv and "-filter_complex" not in argv
    assert "-n" in argv and "-y" not in argv
    assert argv[argv.index("-c:v") + 1] == "ffv1"
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"


def test_witness_commands_independently_decode_full_stage_and_bounded_source():
    original = retention_framehash_argv("source.mkv", "source.sha", start=16)
    stage = retention_framehash_argv("stage.mkv", "stage.sha")
    assert original[original.index("-ss") + 1] == "16"
    assert original[original.index("-t") + 1] == "4" and "-frames:v" not in original
    assert "-ss" not in stage and "-t" not in stage and "-frames:v" not in stage
    for argv in (original, stage):
        assert argv[argv.index("-hash") + 1] == "sha256"
        assert argv[argv.index("-fs") + 1] == str(MAX_RETENTION_HASH_BYTES)
        assert argv[argv.index("-pix_fmt") + 1] == "yuv420p"
        assert "-vf" not in argv and "-n" in argv


@pytest.mark.parametrize("offset", [None, True, -1, 1.5, 604801])
def test_reject_invalid_stage_offsets(offset):
    with pytest.raises(ValueError):
        retention_stage_argv("source.mkv", "stage.mkv", offset)


@pytest.mark.parametrize("source,output", [("a", "a"), ("https://example.test/video", "b"),
                                           ("a", "https://example.test/output")])
def test_local_distinct_paths_only(source, output):
    with pytest.raises(ValueError):
        retention_stage_argv(source, output, 0)


def test_stage_witness_compares_pixels_and_exact_normalized_times():
    rows = verify_retention_stage_hashes(_witness(origin=16000), _witness())
    assert len(rows) == 120
    assert rows[0][0] == 0 and rows[1][0] == Fraction(33, 1000)


@pytest.mark.parametrize("bad", [
    _witness(frames=119),
    _witness(frames=121),
    _witness().replace("1920x1080", "1600x900"),
    _witness().replace("3110400", "6220800"),
    _witness().replace("#sar 0: 1/1", "#sar 0: 4/3"),
    _witness().replace("#hash: SHA256", "#hash: MD5"),
    _witness().replace("#tb 0: 1/1000", "#tb 0: 0/1000"),
    _witness().replace("#tb 0: 1/1000", "#tb 0: 1/1000\n#tb 0: 1/1000"),
    _witness().replace("0, 33, 33,", "0, 0, 0,"),
    _witness().replace("0, 33, 33,", "0, 37, 37,"),
    _witness().replace("0, 33, 33, 33,", "0, 33, 33, 0,"),
    _witness().replace("#hash: SHA256", "#hash: SHA256\n#hash: SHA256"),
    "x" * (MAX_RETENTION_HASH_BYTES + 1),
])
def test_bad_witness_rejected(bad):
    with pytest.raises(ValueError):
        parse_retention_framehash(bad)


def test_one_pixel_hash_difference_fails():
    with pytest.raises(ValueError, match="differ"):
        verify_retention_stage_hashes(_witness(), _witness(changed=33))


def test_one_millisecond_clock_difference_fails_even_if_both_near_30fps():
    a = _witness()
    b = a.replace("0, 33, 33,", "0, 34, 34,")
    assert len(parse_retention_framehash(b)) == 120
    with pytest.raises(ValueError, match="differ"):
        verify_retention_stage_hashes(a, b)


def test_bounded_reader(tmp_path):
    path = tmp_path / "hash.txt"
    path.write_text(_witness())
    assert read_retention_hash(path) == _witness()
    path.write_bytes(b"x" * (MAX_RETENTION_HASH_BYTES + 1))
    with pytest.raises(ValueError, match="Oversized"):
        read_retention_hash(path)


def _fake_stage_tools(monkeypatch, tmp_path, *, fail=None, fps=30, source_profile="h264-8bit", container="mkv"):
    import asyncio
    from decimal import Decimal
    from pathlib import Path
    import sys
    from types import SimpleNamespace

    from bot.utils import av1_adaptive_preview as adaptive
    from bot.utils.av1_resolution_stage import retention_source_settings
    codec, fmt, frame_bytes = retention_source_settings(source_profile, fps)

    source = tmp_path / f"source.{container}"
    source.write_bytes(b"neutral")
    requests = []
    sem = asyncio.Semaphore(1)
    cursor = (tuple(Fraction(i, fps) for i in range(4 * fps)) if container == "mp4"
              else tuple(Decimal(round(i * 1000 / fps)) / 1000 for i in range(4 * fps)))

    async def sample(path, runner, witness_fps, *, window_offset=None, allow_retention_25=False,
                     retention_ffv1_10bit_stage=False):
        actual = path == source
        assert witness_fps == fps
        assert allow_retention_25 is (actual and fps == 25)
        assert retention_ffv1_10bit_stage is (not actual and source_profile == "hevc10")
        stream = {"width": 1920, "height": 1080, "codec_name": codec if actual else "ffv1",
                  "pix_fmt": fmt, "sample_aspect_ratio": "1:1", "color_space": "bt709",
                  "color_range": "tv", "color_transfer": "bt709", "color_primaries": "bt709"}
        if actual and fail == "missing_sar":
            stream.pop("sample_aspect_ratio")
        if actual and fail == "non_square_sar":
            stream["sample_aspect_ratio"] = "4:3"
        if actual and fail in ("color_missing", "color_unknown"):
            if fail == "color_missing":
                stream.pop("color_primaries")
            else:
                stream["color_range"] = "unknown"
        if fail == "color" and not actual:
            stream["color_space"] = "smpte170m"
        profile = dict(width=1920, height=1080, vcodec=stream["codec_name"],
                       pix_fmt=fmt, video_streams=[stream])
        return profile, tuple(cursor) if fail != "pts" or actual else (*cursor[:1], Decimal(".034"), *cursor[2:])

    async def bounded(argv, runner, **kw):
        requests.append((argv, kw))
        assert sem.locked()
        out = Path(argv[-1])
        if "ffv1" in argv:
            if fail == "headroom":
                raise RuntimeError("headroom")
            if fail == "size":
                with out.open("wb") as handle:
                    handle.truncate(MAX_RETENTION_STAGE_BYTES + 1)
            else:
                out.write_bytes(b"stage")
            if fail == "source_changed":
                source.write_bytes(b"changed")
        elif "framehash" in argv:
            out.write_text(_witness(frames=4 * fps, fps=fps, frame_bytes=frame_bytes,
                                    changed=3 if fail == "pixels" and out.name == "stage.sha" else None,
                                    timebase=90000 if container == "mp4" else 1000))
        return "", .01

    monkeypatch.setattr(adaptive, "_sample_witness", sample)
    if container == "mp4":
        from bot.utils import av1_resolution_stage as stage_module

        async def mp4_sample(path, runner, witness_fps, *, window_offset=None, source_profile="h264-8bit",
                             retention_ffv1_10bit_stage=False):
            if fail == "clock" and path == source:
                raise ValueError("unverified source clock")
            return await sample(path, runner, witness_fps, window_offset=window_offset,
                                retention_ffv1_10bit_stage=retention_ffv1_10bit_stage)

        monkeypatch.setattr(stage_module, "mp4_clock_witness", mp4_sample)
    monkeypatch.setattr(adaptive, "_run_bounded", bounded)
    # In a complete repository sample_utils may already be imported from
    # other tests. Limit the stub to this scoped operation and restore it.
    monkeypatch.setitem(sys.modules, "bot.utils.sample_utils",
                        SimpleNamespace(get_media_tool_semaphore=lambda: sem, run_subprocess_exec=None))
    return source, requests, sem


def test_verified_stage_owns_slot_identity_and_temp_cleanup(monkeypatch, tmp_path):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path)

    async def check():
        async with verified_retention_stage(source, tmp_path, 16) as proof:
            assert sem.locked()
            assert proof["stage"].is_file() and proof["stage_bytes"] == 5
            assert len(proof["source_frame_hashes"]) == 120
            assert proof["source_frame_hashes"] == proof["stage_frame_hashes"]
            assert proof["source_pts"] == proof["stage_pts"]
            assert [kw["floor"] for _, kw in calls] == [768, 768, 768]
            assert all(kw["strict_stderr"] for _, kw in calls)
            stage = proof["stage"]
        assert not stage.exists() and not sem.locked()

    asyncio.run(check())
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("failure", ["headroom", "size", "source_changed", "color", "pixels", "pts"])
def test_stage_refuses_bad_proof_and_cleans_up(monkeypatch, tmp_path, failure):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path, fail=failure)

    async def check():
        with pytest.raises((ValueError, RuntimeError)):
            async with verified_retention_stage(source, tmp_path, 16):
                pytest.fail("unverified stage yielded")
        assert not sem.locked()

    asyncio.run(check())
    assert list(tmp_path.iterdir()) == [source]
    if failure == "headroom":
        assert len(calls) == 1


def test_stage_changed_after_yield_is_rejected_and_cleaned(monkeypatch, tmp_path):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, _, sem = _fake_stage_tools(monkeypatch, tmp_path)

    async def check():
        with pytest.raises(ValueError, match="stage changed"):
            async with verified_retention_stage(source, tmp_path, 16) as proof:
                proof["stage"].write_bytes(b"modified")
        assert not sem.locked()

    asyncio.run(check())
    assert list(tmp_path.iterdir()) == [source]


def test_retention_stage_cancellation_keeps_cleanup_and_releases_slot(monkeypatch, tmp_path):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, _, sem = _fake_stage_tools(monkeypatch, tmp_path)

    async def check():
        ready = asyncio.Event()

        async def work():
            async with verified_retention_stage(source, tmp_path, 16):
                ready.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(work())
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not sem.locked()

    asyncio.run(check())
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("fps", [True, 24, 60, 25.0, "25", None])
def test_explicit_retention_fps_rejects_unknown(fps):
    with pytest.raises(ValueError):
        retention_stage_argv("source.mkv", "stage.mkv", 4, fps=fps)
    with pytest.raises(ValueError):
        parse_retention_framehash(_witness(), fps=fps)


def test_25fps_exact_stage_and_independent_hash_witness(monkeypatch, tmp_path):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path, fps=25)

    async def check():
        async with verified_retention_stage(source, tmp_path, 4, fps=25) as proof:
            assert len(proof["source_frame_hashes"]) == 100
            assert proof["source_pts"][1] == Fraction(1, 25)
            assert sem.locked()
            stage = proof["stage"]
        assert not sem.locked() and not stage.exists()

    asyncio.run(check())
    argv = calls[0][0]
    assert argv[argv.index("-frames:v") + 1] == "100"
    assert argv[argv.index("-ss") + 1] == "4"
    assert all(kw["floor"] == 768 for _, kw in calls)
    assert "-frames:v" not in calls[1][0] and "-frames:v" not in calls[2][0]


@pytest.mark.parametrize("frames", [99, 101, 120])
def test_25fps_short_or_extra_witness_rejected(frames):
    with pytest.raises(ValueError):
        parse_retention_framehash(_witness(frames=frames, fps=25), fps=25)


def test_25fps_does_not_accept_30fps_cadence():
    with pytest.raises(ValueError):
        parse_retention_framehash(_witness(frames=100, fps=30), fps=25)
    with pytest.raises(ValueError):
        parse_retention_framehash(_witness(frames=100, fps=25))


def test_25fps_direct_probe_opt_in_only_and_exact_nonzero_origin(monkeypatch):
    import asyncio
    import json
    from bot.utils import av1_adaptive_preview as adaptive

    calls = []
    response = {"streams": [{"width": 1920, "height": 1080, "codec_name": "h264", "pix_fmt": "yuv420p"}],
                "frames": [{"best_effort_timestamp_time": str(i / 25)} for i in range(150)]}

    async def bounded(argv, runner, **kw):
        calls.append((argv, kw))
        return json.dumps(response), .01

    monkeypatch.setattr(adaptive, "_run_bounded", bounded)
    with pytest.raises(RuntimeError, match="Unqualified direct AV1 witness"):
        asyncio.run(adaptive._sample_witness("source.mkv", None, 25, window_offset=1))
    assert not calls
    _, pts = asyncio.run(adaptive._sample_witness("source.mkv", None, 25, window_offset=1,
                                                 allow_retention_25=True))
    assert len(pts) == 100 and pts[1] == Fraction(1, 25)
    assert calls[-1][0][calls[-1][0].index("-read_intervals") + 1] == "1%6"
    # A missing first frame must be rejected instead of renormalizing the wrong sample.
    response["frames"].pop(25)
    with pytest.raises(RuntimeError, match="witness failed"):
        asyncio.run(adaptive._sample_witness("source.mkv", None, 25, window_offset=1,
                                            allow_retention_25=True))


def test_native_hevc10_stage_witness_never_quantizes_to_8bit(monkeypatch, tmp_path):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path, fps=24, source_profile="hevc10")

    async def check():
        async with verified_retention_stage(source, tmp_path, 4, fps=24, source_profile="hevc10") as proof:
            assert len(proof["source_frame_hashes"]) == 96
            assert proof["stage_profile"]["pix_fmt"] == "yuv420p10le"
            assert sem.locked()
        assert not sem.locked()

    asyncio.run(check())
    assert len(calls) == 3 and all(kw["floor"] == 768 for _, kw in calls)
    for argv, _ in calls:
        assert argv[argv.index("-pix_fmt") + 1] == "yuv420p10le"
    assert calls[0][0][calls[0][0].index("-frames:v") + 1] == "96"


def test_hevc10_exact_hash_byte_width_is_required():
    args = dict(fps=24, source_profile="hevc10")
    witness = _witness(frames=96, fps=24, frame_bytes=6220800)
    assert len(verify_retention_stage_hashes(witness, witness, **args)) == 96
    with pytest.raises(ValueError):
        parse_retention_framehash(witness.replace("6220800", "3110400"), **args)
    with pytest.raises(ValueError):
        parse_retention_framehash(witness, fps=24)


@pytest.mark.parametrize("options", [{"window_offset": 4}, {"cadence_rate": (24, 1)},
                                     {"allow_retention_25": True}])
def test_native_stage_witness_refuses_untrusted_combinations(monkeypatch, options):
    import asyncio
    from bot.utils import av1_adaptive_preview as adaptive

    async def unexpected(*args, **kwargs):
        pytest.fail("Unqualified witness must refuse before spawning a tool")

    monkeypatch.setattr(adaptive, "_run_bounded", unexpected)
    with pytest.raises(RuntimeError, match="Unqualified native retention stage"):
        asyncio.run(adaptive._sample_witness("private-stage.mkv", None, 24,
                                            retention_ffv1_10bit_stage=True, **options))
    with pytest.raises(RuntimeError, match="Unqualified native retention stage"):
        asyncio.run(adaptive._sample_witness("private-stage.mkv", None, 30,
                                            retention_ffv1_10bit_stage=True))


def test_native_stage_two_threads_preserve_exact_witness_and_limits(monkeypatch):
    import asyncio
    import json
    from bot.utils import av1_adaptive_preview as adaptive

    calls = []
    stream = {"width": 1920, "height": 1080, "codec_name": "ffv1", "pix_fmt": "yuv420p10le"}
    response = {"streams": [stream], "frames": [
        {"best_effort_timestamp_time": f"{i / 24:.6f}"} for i in range(96)]}

    async def bounded(argv, runner, **kw):
        calls.append((argv, kw))
        return json.dumps(response), .01

    monkeypatch.setattr(adaptive, "_run_bounded", bounded)
    baseline = asyncio.run(adaptive._sample_witness("private-stage.mkv", None, 24))
    accelerated = asyncio.run(adaptive._sample_witness("private-stage.mkv", None, 24,
                                                       retention_ffv1_10bit_stage=True))
    assert accelerated == baseline
    assert calls[0][0][calls[0][0].index("-threads") + 1] == "1"
    assert calls[1][0][calls[1][0].index("-threads") + 1] == "2"
    assert calls[0][1] == calls[1][1] == {"floor": 320, "timeout": 12.0, "max_stdout": 131072}
    for key, invalid in (("codec_name", "hevc"), ("pix_fmt", "yuv420p"), ("width", 1280)):
        original = stream[key]
        stream[key] = invalid
        with pytest.raises(RuntimeError, match="witness failed"):
            asyncio.run(adaptive._sample_witness("private-stage.mkv", None, 24,
                                                retention_ffv1_10bit_stage=True))
        stream[key] = original
    response["frames"].pop()
    with pytest.raises(RuntimeError, match="witness failed"):
        asyncio.run(adaptive._sample_witness("private-stage.mkv", None, 24,
                                            retention_ffv1_10bit_stage=True))

@pytest.mark.parametrize("failure,reason", [
    ("missing_sar", "aspect_missing"), ("non_square_sar", "aspect_not_square"),
    ("color_missing", "color_unqualified"), ("color_unknown", "color_unqualified"),
])
def test_original_display_rejection_never_allocates_stage(monkeypatch, tmp_path, failure, reason):
    import asyncio
    from bot.utils.av1_resolution_stage import RetentionSourceProfileError, verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path, fail=failure)

    async def check():
        with pytest.raises(RetentionSourceProfileError) as exc:
            async with verified_retention_stage(source, tmp_path, 16):
                pytest.fail("unverified original display yielded")
        assert exc.value.reason == reason
    asyncio.run(check())
    assert calls == [] and not sem.locked()
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("failure", [None, "pixels", "pts", "headroom", "source_changed"])
def test_mp4_stage_exact_rational_proof_and_cleanup(monkeypatch, tmp_path, failure):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path, fail=failure, container="mp4")

    async def check():
        if failure:
            with pytest.raises((ValueError, RuntimeError)):
                async with verified_retention_stage(source, tmp_path, 16, container="mp4"):
                    pytest.fail("unexpected unqualified MP4 proof")
        else:
            async with verified_retention_stage(source, tmp_path, 16, container="mp4") as proof:
                assert proof["stage"].name == "original-1080p.mp4"
                assert proof["source_pts"][1] == Fraction(1, 30)
                assert proof["source_pts"] == proof["stage_pts"]
                assert len(proof["source_frame_hashes"]) == 120
                assert sem.locked()
        assert not sem.locked()
    asyncio.run(check())
    assert calls[0][0][-3:-1] == ["-f", "mp4"]
    assert calls[0][0][calls[0][0].index("-video_track_timescale") + 1] == "90000"
    assert calls[0][1]["floor"] == 768 and calls[0][1]["timeout"] == 30
    assert list(tmp_path.iterdir()) == [source]


def test_unqualified_mp4_source_clock_refused_before_stage(monkeypatch, tmp_path):
    import asyncio
    from bot.utils.av1_resolution_stage import RetentionSourceProfileError, verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path, fail="clock", container="mp4")

    async def check():
        with pytest.raises(RetentionSourceProfileError) as exc:
            async with verified_retention_stage(source, tmp_path, 16, container="mp4"):
                pytest.fail("unexpected clock proof")
        assert exc.value.reason == "mp4_clock_unqualified"
    asyncio.run(check())
    assert calls == [] and not sem.locked() and list(tmp_path.iterdir()) == [source]


def test_mp4_hevc10_stage_uses_native_10bit_exact_clock(monkeypatch, tmp_path):
    import asyncio
    from bot.utils.av1_resolution_stage import verified_retention_stage

    source, calls, sem = _fake_stage_tools(monkeypatch, tmp_path, fps=24, source_profile="hevc10", container="mp4")

    async def check():
        async with verified_retention_stage(source, tmp_path, 16, fps=24, source_profile="hevc10",
                                            container="mp4") as proof:
            assert proof["source_pts"][1] == Fraction(1, 24)
            assert proof["source_pts"] == proof["stage_pts"]
            assert len(proof["source_frame_hashes"]) == 96 and sem.locked()
        assert not sem.locked()
    asyncio.run(check())
    assert calls[0][0][calls[0][0].index("-pix_fmt") + 1] == "yuv420p10le"
    assert calls[0][0][calls[0][0].index("-frames:v") + 1] == "96"
    assert calls[0][0][calls[0][0].index("-video_track_timescale") + 1] == "90000"
    assert list(tmp_path.iterdir()) == [source]
