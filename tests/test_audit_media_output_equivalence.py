from pathlib import Path
from shutil import which
from subprocess import run
from types import SimpleNamespace

import pytest

from bot.utils.container_fastpath import prepare_container_fastpath
from bot.utils.journal_utils import record_checkpoint
from bot.utils.media_profile import probe_media_profile
from bot.utils.track_utils import build_map_from_track_policy, get_track_policy, preferred_track_policy
from bot.workers.auto.transcode_encode_exec import _size_guard_policy, _size_guard_preserves_transformations


def _context(**kwargs):
    return SimpleNamespace(**{
        "decisions": {}, "policies": {}, "_qmeta_job": {},
        "resume": SimpleNamespace(delivered=set()), **kwargs,
    })


def test_size_fallback_requires_checkpoint_proof(tmp_path):
    ctx = _context(decisions={"expected_duration": 5}, policies={"size_guard_policy": "upload_original"})
    assert _size_guard_policy(ctx) == "warn"
    ctx.decisions["source_substitution_allowed"] = True
    assert _size_guard_policy(ctx) == "upload_original"
    journal = str(tmp_path / "journal.json")
    original = tmp_path / "one.mkv"
    replacement = tmp_path / "two.mkv"
    original.write_bytes(b"one")
    replacement.write_bytes(b"two")
    row = record_checkpoint(
        (1, 2), "ENCODED", out_path=str(original), path=journal,
        extra={"decisions": ctx.decisions},
    )
    assert row["decisions"]["source_substitution_allowed"] is True
    row = record_checkpoint((1, 2), "ENCODED", out_path=str(replacement), path=journal)
    ctx.decisions = row["decisions"]
    assert _size_guard_preserves_transformations(ctx)


@pytest.mark.parametrize("note", ["hdr_note", "watermark_note", "track_policy_note"])
def test_applied_note_blocks_source_substitution(note):
    ctx = _context(**{note: "applied"}, decisions={"source_substitution_allowed": True},
                   policies={"size_guard_policy": "upload_original"})
    assert _size_guard_policy(ctx) == "warn"
    assert _size_guard_preserves_transformations(ctx, ["ffmpeg", "-i", "in.mkv", "out.mkv"])


def test_receipted_output_cannot_be_replaced():
    ctx = _context(
        decisions={"source_substitution_allowed": True},
        resume=SimpleNamespace(delivered={"telegram"}),
    )
    assert _size_guard_preserves_transformations(ctx)


def _ffmpeg(*args):
    run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=20)


@pytest.fixture
def media(tmp_path):
    if not which("ffmpeg") or not which("ffprobe"):
        pytest.skip("FFmpeg tools required")
    source = tmp_path / "source.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=2",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=5.1:duration=2",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:duration=2",
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-threads", "1",
        "-c:a", "aac", "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn",
        "-disposition:a:0", "default", str(source),
    )
    return str(source), str(tmp_path / "out.mp4")


async def test_audio_strip_and_preferred_track_are_not_substitutable(media):
    source, output = media
    profile = await probe_media_profile(source)
    policy = preferred_track_policy(get_track_policy(), {
        "preferred_audio_languages": "eng", "preferred_keep_only": True,
    })
    mapping, note = build_map_from_track_policy(profile, policy, out_ext=".mp4")
    assert note
    for flags, expected, policy in ((mapping, 1, "upload_original"), (["-an"], 0, "prefer_smaller_remux")):
        # Use distinct output paths to avoid reading a cached probe of a previous artifact.
        path = str(Path(output).with_stem(f"out-{expected}"))
        command = ["ffmpeg", "-i", source, *flags, "-c:v", "copy", "-c:a", "copy", path]
        _ffmpeg(*command[1:])
        assert len((await probe_media_profile(path))["audio_streams"]) == expected
        assert _size_guard_policy(_context(policies={"size_guard_policy": policy}), cmd=command) == "warn"


async def test_fastpath_rejects_explicit_surround_copy_and_preserves_selected_stereo(media):
    source, output = media
    profile = await probe_media_profile(source)
    command = ["ffmpeg", "-i", source, "-map", "0:v:0", "-map", "0:a:0",
               "-c:v", "libx264", "-c:a", "copy", output]
    assert prepare_container_fastpath(command, profile, source=source, output=output, max_ratio=2) == (
        command, False, "",
    )
    _ffmpeg(*command[1:])
    assert (await probe_media_profile(output))["audio_streams"][0]["channels"] == 6
    stereo = str(Path(output).with_stem("stereo"))
    command[command.index("0:a:0")] = "0:2"
    command[-1] = stereo
    argv, enabled, _ = prepare_container_fastpath(command, profile, source=source, output=stereo, max_ratio=2)
    assert enabled
    assert argv[argv.index("-c:a") + 1] == "copy"
    assert "-ac" not in argv
    _ffmpeg(*argv[1:])
    tracks = (await probe_media_profile(stereo))["audio_streams"]
    assert [track["channels"] for track in tracks] == [2]
