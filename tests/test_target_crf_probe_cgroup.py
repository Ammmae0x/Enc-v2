"""Local CRF probes should use the same small-container budget as the encode."""
from pathlib import Path

import pytest

from bot.config import _bot
from bot.utils import os_utils, target_size, telemetry
from bot.workers.encoders.encode_cmd import apply_cgroup_tune


@pytest.mark.parametrize(
    "codec,params",
    [
        ("libx265", ["-x265-params", "pools=8:frame-threads=4:rc-lookahead=30:aq-mode=2"]),
        ("libx264", ["-x264-params", "threads=8:lookahead-threads=4:aq-mode=2"]),
        ("libx265", ["-x265-params", "pools=none:frame-threads=1:rc-lookahead=8", "-threads", "1"]),
    ],
)
@pytest.mark.parametrize("enabled,limit", [(True, 0), (True, 1), (True, 4), (True, 8), (False, 1)])
async def test_crf_probe_small_container_budget(tmp_path, monkeypatch, codec, params, enabled, limit):
    source = tmp_path / "input.mkv"
    source.touch()
    _bot.auto_cgroup_tune = enabled  # conftest restores dynamic state
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: {"effective_limit_bytes": limit * 1024**3})
    monkeypatch.setattr(telemetry, "read_container_vcpus", lambda: 2.0)
    monkeypatch.setattr(os_utils, "_helper_ffmpeg_threads", lambda: 2)
    seen = []

    async def fake_run(argv, **kwargs):
        seen.append(argv)
        Path(argv[-1]).write_bytes(b"sample")
        return 0, "", ""

    monkeypatch.setattr(target_size, "run_subprocess_exec", fake_run)
    enc_args = ["-c:v", codec, "-preset", "fast", "-vf", "scale=-2:720", *params]
    original = enc_args.copy()
    slices = [(0.5, 1.0), (1.5, 1.0)]
    assert await target_size._run_probe_slices(
        str(source), enc_args, "-crf", slices, 28, str(tmp_path), "synthetic",
    ) == 12
    assert enc_args == original
    for argv, (start, length) in zip(seen, slices):
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-abort_on", "empty_output",
            "-threads", "2", "-ss", f"{start:.3f}", "-i", str(source),
            "-t", f"{length:.3f}", "-map", "0:V:0", "-an", "-sn", "-dn",
            *enc_args, "-crf", "28", argv[-1],
        ]
        if enabled and 0 < limit <= 4:
            cmd, _ = apply_cgroup_tune(cmd, cgroup_mem_bytes=limit * 1024**3, cgroup_vcpus=2)
        assert argv[argv.index("ffmpeg"):] == cmd
    assert sorted(p.name for p in tmp_path.iterdir()) == ["input.mkv"]


@pytest.mark.parametrize("codec", ["libx264", "libx265"])
async def test_real_crf_probe_with_small_budget(tmp_path, monkeypatch, codec):
    import shutil

    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    run = target_size.run_subprocess_exec
    source = tmp_path / "test.mkv"
    rc, _, err = await run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=192x128:r=24:d=3",
        "-c:v", "libx264", "-threads", "1", str(source),
    ])
    assert rc == 0, err
    _bot.auto_cgroup_tune = True
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: {"effective_limit_bytes": 1024**3})
    monkeypatch.setattr(telemetry, "read_container_vcpus", lambda: 2.0)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sizes = []
    decoded = []

    async def check(argv, **kwargs):
        rc, stdout, stderr = await run(argv, **kwargs)
        assert rc == 0, stderr
        output = Path(argv[-1])
        sizes.append(output.stat().st_size)
        rc, count, stderr = await run([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
            "-show_entries", "stream=nb_read_frames", "-of", "default=nw=1:nk=1", str(output),
        ])
        assert rc == 0, stderr
        decoded.append(int(count.strip()))
        return 0, stdout, ""

    monkeypatch.setattr(target_size, "run_subprocess_exec", check)
    total = await target_size._run_probe_slices(
        str(source), ["-c:v", codec, "-preset", "fast", "-vf", "scale=-2:96"],
        "-crf", [(0, 1), (1, 1)], 28, str(work_dir), "actual",
    )
    assert total == sum(sizes) > 0
    assert decoded == [24, 24]
    assert not list(work_dir.iterdir())
