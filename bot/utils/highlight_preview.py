"""Create a temporary, muted Telegram animation from four local video slices."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from bot.utils.file_io import file_io
from bot.utils.media_timing import visual_track_seek_window
from bot.utils.sample_utils import (
    SampleOptions,
    _sample_artifact_ready,
    build_concat_args,
    build_sample_segment_args,
    get_media_tool_semaphore,
    run_subprocess_exec,
)

_SLICE_SECONDS = 1.6
_SLICE_COUNT = 4
_PROCESS_LIMITS = ["-max_alloc", str(64 << 20), "-protocol_whitelist", "file"]


async def _run(argv, timeout=30):
    code, output, _ = await run_subprocess_exec(
        argv, timeout=timeout, max_stdout=256 << 10, max_stderr=4096,
    )
    if code:
        raise RuntimeError("Highlight media processing failed.")
    return output


async def probe_local_media(source, *, chapters=False):
    from bot.utils.media_profile import parse_ffprobe_payload

    output = await _run([
        "ffprobe", "-loglevel", "error", *_PROCESS_LIMITS,
        "-threads", "1", "-probesize", str(8 << 20), "-analyzeduration", "5000000",
        "-show_format", "-show_streams", *(["-show_chapters"] if chapters else []),
        "-of", "json", str(Path(source).absolute()),
    ])
    return parse_ffprobe_payload(json.loads(output), str(source))


@asynccontextmanager
async def highlight_preview(src, work_root="temp", *, profile=None):
    """Own all scratch until upload finishes, including on cancellation."""
    from bot.utils.disk_governor import minimum_free_gib
    from bot.utils.os_utils import get_disk_guard_status
    from bot.utils.telemetry import wait_for_stage3_ram_gate

    source = Path(src).absolute()
    if not await file_io(source.is_file):
        raise ValueError("A local video file is required.")
    await file_io(Path(work_root).mkdir, parents=True, exist_ok=True)
    async with get_media_tool_semaphore():
        disk = await file_io(get_disk_guard_status, work_root, minimum_free_gib() + 32 / 1024, include_folders=False)
        if not disk["ok"]:
            raise RuntimeError("Highlight preview is waiting for disk headroom.")
        if not await wait_for_stage3_ram_gate("highlight_preview", max_wait_s=0):
            raise RuntimeError("Highlight preview is waiting for RAM headroom.")
        meta = profile if profile and profile.get("has_video") else await probe_local_media(source)
        start, duration = visual_track_seek_window(meta)
        if duration < _SLICE_SECONDS * _SLICE_COUNT:
            raise ValueError("The video must contain at least 6.4 seconds of picture.")
        if not (0 < (meta.get("width") or 0) <= 4096 and 0 < (meta.get("height") or 0) <= 2160):
            raise ValueError("Highlight preview supports video up to 4096 × 2160.")
        scratch = TemporaryDirectory(dir=work_root, prefix="highlight_")
        try:
            directory = Path(scratch.name).absolute()
            opts = SampleOptions(resolution=480, max_fps=24, mute=True, stamp=False, crf=32, video_preset="ultrafast")
            names = [f"part-{i}.mp4" for i in range(_SLICE_COUNT)]
            for i, name in enumerate(names):
                if not await wait_for_stage3_ram_gate("highlight_preview", max_wait_s=0):
                    raise RuntimeError("Highlight preview is waiting for RAM headroom.")
                seek = start + (duration - _SLICE_SECONDS) * (i + 0.5) / _SLICE_COUNT
                part = directory / name
                args = build_sample_segment_args(
                    str(source), seek, _SLICE_SECONDS, str(part), opts,
                    has_audio=False, src_height=meta["height"], source_fps=meta.get("fps") or 0,
                    threads=1, faststart=False,
                )
                args[1:1] = _PROCESS_LIMITS
                args[-1:-1] = [
                    "-map_metadata", "-1", "-map_chapters", "-1", "-fs", str(4 << 20),
                    "-maxrate", "2M", "-bufsize", "2M",
                ]
                await _run(args)
                if not await file_io(_sample_artifact_ready, part):
                    raise RuntimeError("A highlight slice is empty.")
            manifest = directory / "clips.txt"
            await file_io(manifest.write_text, "".join(f"file '{name}'\n" for name in names), encoding="ascii")
            output = directory / "preview.mp4"
            args = build_concat_args(str(manifest), str(output))
            args[1:1] = [*_PROCESS_LIMITS, "-threads", "1"]
            args[args.index("-safe") + 1] = "1"
            await _run(args)
            if not await file_io(_sample_artifact_ready, output):
                raise RuntimeError("The highlight preview is empty.")
            for path in [*(directory / name for name in names), manifest]:
                await file_io(path.unlink)
            yield str(output)
        finally:
            await file_io(scratch.cleanup)


async def send_highlight(client, chat, path, reply_to, *, spoiler=False):
    from bot.utils.tg_gate import PRIORITY_NORMAL, tg_gate

    return await tg_gate.execute(
        client.send_animation, chat, animation=path, chat_id=chat, caption="Highlight preview",
        duration=6, reply_to_message_id=reply_to, has_spoiler=spoiler,
        priority=PRIORITY_NORMAL, max_retries=2,
    )
