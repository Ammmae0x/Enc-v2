import asyncio
import json
import math
import ntpath
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
from collections import deque
from os import cpu_count
from pathlib import Path
from subprocess import run as bashrun

import anitopy
import psutil
import pymediainfo

try:
    from PIL import Image, ImageStat
except ImportError:
    Image = None
    ImageStat = None

from bot import ffmpeg_file, signal, version_file
from .bot_utils import post_to_tgph, sync_to_async
from .log_utils import log, logger


async def enshell(cmd, max_stderr=65536, max_stdout=1048576):
    """Run shell or exec command with concurrent pipe reading, bounded memory, and cancellation cleanup."""
    if isinstance(cmd, (list, tuple)):
        process = await asyncio.create_subprocess_exec(
            *[str(a) for a in cmd], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    else:
        process = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    stdout_chunks = []
    stdout_total = 0
    stderr_buf = bytearray()

    async def _read_stdout():
        nonlocal stdout_total
        try:
            while True:
                chunk = await process.stdout.read(8192)
                if not chunk:
                    break
                stdout_total += len(chunk)
                if stdout_total <= max_stdout:
                    stdout_chunks.append(chunk)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _read_stderr():
        try:
            while True:
                chunk = await process.stderr.read(8192)
                if not chunk:
                    break
                stderr_buf.extend(chunk)
                if max_stderr > 0 and len(stderr_buf) > max_stderr:
                    excess = len(stderr_buf) - max_stderr
                    del stderr_buf[:excess]
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    stdout_task = asyncio.create_task(_read_stdout())
    stderr_task = asyncio.create_task(_read_stderr())
    try:
        await asyncio.gather(stdout_task, stderr_task)
        await process.wait()
    except asyncio.CancelledError:
        for t in (stdout_task, stderr_task):
            if not t.done():
                t.cancel()
        if process.returncode is None:
            try:
                process.kill()
            except Exception:
                pass
        for t in (stdout_task, stderr_task):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await process.wait()
        except Exception:
            pass
        raise
    return (process, b"".join(stdout_chunks).decode(errors="replace"), bytes(stderr_buf).decode(errors="replace"))


async def is_running(proc):
    await asyncio.sleep(1e-6)
    return proc.returncode is None


async def info(file, full=False):
    try:
        out = await sync_to_async(
            pymediainfo.MediaInfo.parse, file, output="HTML", full=full
        )
        if len(out) > 65536:
            out = (
                out[:65430]
                + "<strong>...<strong><br><br><strong>(TRUNCATED DUE TO CONTENT EXCEEDING MAX LENGTH)<strong>"
            )
        page = await post_to_tgph("MediaInfo", out)
        return page["url"]
    except Exception as _exc:
        await logger(_exc)


def p_dl(link, pic):
    return bashrun(["wget", str(link), "-O", str(pic)]).returncode


def check_ext(path, ext=".mkv", get_split=False, override=False):
    """Checks path and if no extension is found and or given, defaults to 'mkv'."""
    root, ext_ = os.path.splitext(path)
    if not ext_ or override:
        path = root + ext
    else:
        ext = ext_
    if get_split:
        return path, root, ext
    return path


def s_remove(*filenames, folders=False):
    """Deletes a single or tuple of files silently and return no errors if not found"""
    if folders:
        for _dir in filenames:
            try:
                shutil.rmtree(_dir)
            except Exception as e:
                log(e=f"s_remove: Failed to remove folder {_dir}: {e}")
        return
    for filename in filenames:
        try:
            os.remove(filename)
        except OSError as e:
            if e.errno != 2:
                log(e=f"s_remove: Failed to remove {filename}: {e}")


async def parse_dl(path):
    if not path:
        return None
    _dir, filename = os.path.split(path)
    parsed = anitopy.parse(filename)
    final = "\n\n**Video/file information:\n▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬**"
    if parsed:
        for key, value in parsed.items():
            final += f"\n**{key}:** `{value}`"
    return final


def kill_process(process):
    target_name = os.path.basename(str(process or "").strip("\"'"))
    if not target_name:
        return
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            processName = proc.info.get("name") or proc.name()
            if processName == target_name or os.path.splitext(processName)[0] == os.path.splitext(target_name)[0]:
                try:
                    os.kill(proc.pid, signal.SIGKILL)
                except (AttributeError, OSError):
                    proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError, OSError):
            continue


async def qclean():
    try:
        try:
            if file_exists(ffmpeg_file):
                with open(ffmpeg_file, "r") as file:
                    content = file.read().strip()
                if content:
                    ffmpeg_bin = content.split()[0]
                    await sync_to_async(kill_process, ffmpeg_bin)
        except Exception as e:
            log(e=f"qclean: Failed to kill ffmpeg processes: {e}")
        dirs = ["downloads", "downloads2", "encode", "mux", "minfo", "temp"]
        for dirname in dirs:
            try:
                shutil.rmtree(dirname, ignore_errors=True)
                os.makedirs(dirname, exist_ok=True)
            except Exception as e:
                log(e=f"qclean: Failed to clean {dirname}: {e}")
    except Exception as e:
        log(e=f"qclean: Unexpected error: {e}")


async def updater(msg=None):
    try:
        with open(version_file, "r") as file:
            ver = file.read()
        await qclean()
        Path("update").touch()
        bashrun([sys.executable, "update.py"])
        with open(version_file, "r") as file:
            ver2 = file.read()

        if ver != ver2:
            vmsg = True
        else:
            vmsg = False
        if msg:
            message = str(msg.chat.id) + ":" + str(msg.id)
            os.execl(
                sys.executable, sys.executable, "-m", "bot", f"update {vmsg}", message
            )
        else:
            os.execl(sys.executable, sys.executable, "-m", "bot")
    except Exception as _exc:
        await logger(_exc)


def read_n_to_last_line(filename, n=1):
    """Returns the nth before last line of a file (n=1 gives last line)"""
    num_newlines = 0
    with open(filename, "rb") as f:
        try:
            f.seek(-2, os.SEEK_END)
            while num_newlines < n:
                f.seek(-2, os.SEEK_CUR)
                if f.read(1) == b"\n":
                    num_newlines += 1
        except OSError:
            f.seek(0)
        last_line = f.readline().decode("utf-8", errors="replace")
    return last_line


def read_last_n_lines(filename: str, n: int = 20) -> str:
    """Return the last `n` lines of a text file in chronological order cleanly."""
    if n <= 0 or not os.path.isfile(filename):
        return ""
    lines = []
    block_size = 8192
    with open(filename, "rb") as f:
        f.seek(0, os.SEEK_END)
        file_size = f.tell()
        if file_size == 0:
            return ""
        pos = file_size
        buf = b""
        while pos > 0 and buf.count(b"\n") <= n:
            read_size = min(block_size, pos)
            pos -= read_size
            f.seek(pos)
            buf = f.read(read_size) + buf
        text = buf.decode("utf-8", errors="replace")
        raw_lines = text.splitlines()
        lines = raw_lines[-n:] if n < len(raw_lines) else raw_lines
    return "\n".join(lines) + ("\n" if lines else "")


def _parse_positive_float(val) -> float:
    """Safely parse duration/numeric metadata values like 'N/A', None, or NaN as 0.0."""
    if val is None:
        return 0.0
    try:
        parsed = float(val)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    if not math.isfinite(parsed) or parsed <= 0:
        return 0.0
    return parsed


def sanitize_filename(name: str, default: str = "file") -> str:
    """Sanitize a filename so it contains no path separators, NUL bytes, drive letters, or traversal segments."""
    raw = str(name if name is not None else "").replace("\x00", "")
    norm = raw.replace("\\", "/")
    _, norm = ntpath.splitdrive(norm)
    leaf = posixpath.basename(norm).strip()
    while ".." in leaf:
        leaf = leaf.replace("..", "")
    leaf = leaf.strip(". ") if leaf in (".", "..") else leaf.strip()
    if not leaf or leaf in (".", ".."):
        return default
    return leaf


def safe_resolve_under(base_dir, candidate, *, allow_prefix_overlap: bool = False) -> Path:
    """Resolve `candidate` under `base_dir`, rejecting traversal ('..'), drive/absolute escapes, and symlink escapes."""
    if candidate is None:
        raise ValueError("Path cannot be None")
    raw = str(candidate)
    if not raw.strip() or "\x00" in raw:
        raise ValueError("Invalid empty or NUL path")
    norm = raw.replace("\\", "/")
    parts = [seg for seg in norm.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in parts):
        raise ValueError(f"Path traversal ('..') rejected: {candidate}")

    base_resolved = Path(base_dir or ".").resolve()
    drive, _ = ntpath.splitdrive(raw)
    if drive or norm.startswith("/") or Path(raw).is_absolute():
        cand_resolved = Path(raw).resolve()
        if not cand_resolved.is_relative_to(base_resolved):
            raise ValueError(f"Path outside base directory {base_dir}: {candidate}")
        return cand_resolved

    base_norm = str(base_dir or "").replace("\\", "/").strip("/")
    rel_norm = "/".join(parts)
    if allow_prefix_overlap and base_norm and (rel_norm == base_norm or rel_norm.startswith(base_norm + "/")):
        cand_path = Path(*parts)
    else:
        cand_path = base_resolved.joinpath(*parts) if parts else base_resolved

    cand_resolved = cand_path.resolve()
    if not cand_resolved.is_relative_to(base_resolved):
        raise ValueError(f"Resolved path escapes {base_dir}: {candidate}")
    return cand_resolved


def safe_join_under(base_dir, candidate) -> str:
    """Validate `candidate` stays contained within `base_dir` and return a normalized relative path string."""
    resolved = safe_resolve_under(base_dir, candidate, allow_prefix_overlap=True)
    base_resolved = Path(base_dir or ".").resolve()
    rel = resolved.relative_to(base_resolved)
    base_str = str(base_dir or "").replace("\\", "/")
    if base_str in ("", "."):
        if rel.as_posix() in ("", "."):
            raise ValueError(f"Candidate resolves to base directory itself: {candidate}")
        return rel.as_posix()
    prefix = base_str.rstrip("/")
    rel_str = rel.as_posix()
    if rel_str in ("", "."):
        raise ValueError(f"Candidate resolves to base directory itself: {candidate}")
    return f"{prefix}/{rel_str}"


async def get_stream_duration(file):
    if not Path(file).is_file():
        return 0
    result = 0
    try:
        out = await enshell([
            "ffprobe",
            "-hide_banner",
            "-show_streams",
            "-show_format",
            "-print_format",
            "json",
            str(file),
        ])
        details = json.loads(out[1])
        fmt = details.get("format", {})
        dur = _parse_positive_float(fmt.get("duration"))
        if dur > 0:
            return round(dur)
        for s in details.get("streams", []):
            sdur = _parse_positive_float(s.get("duration"))
            if sdur > 0:
                return round(sdur)
    except Exception as _exc:
        await logger(_exc)
    return result


async def get_video_metadata(file):
    """
    Extract duration, width, and height from a media file via ffprobe.
    Accounts for stream rotation (e.g. smartphone vertical videos).
    Returns (duration: int, width: int, height: int).
    """
    if not Path(file).is_file():
        return 0, 0, 0
    duration = 0
    width = 0
    height = 0
    try:
        out = await enshell([
            "ffprobe",
            "-hide_banner",
            "-show_streams",
            "-show_format",
            "-print_format",
            "json",
            str(file),
        ])
        details = json.loads(out[1])
        streams = details.get("streams", [])
        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)

        fmt = details.get("format", {})
        dur = _parse_positive_float(fmt.get("duration"))
        if dur <= 0 and video_stream:
            dur = _parse_positive_float(video_stream.get("duration"))
        if dur <= 0:
            for st in streams:
                dur = _parse_positive_float(st.get("duration"))
                if dur > 0:
                    break
        duration = round(dur) if dur > 0 else 0

        if video_stream:
            width = int(_parse_positive_float(video_stream.get("width")))
            height = int(_parse_positive_float(video_stream.get("height")))

            rotate = 0
            tags = video_stream.get("tags", {})
            if "rotate" in tags:
                try:
                    rotate = int(tags["rotate"])
                except (ValueError, TypeError):
                    rotate = 0
            if not rotate:
                for sd in video_stream.get("side_data_list", []):
                    if "rotation" in sd:
                        try:
                            rotate = int(sd["rotation"])
                            break
                        except (ValueError, TypeError):
                            rotate = 0
            if abs(rotate) in (90, 270):
                width, height = height, width

        return duration, width, height
    except Exception as _exc:
        await logger(_exc)
        return duration, width, height


def get_candidate_thumbnail_timestamps(duration: float) -> list:
    """
    Generate an ordered list of candidate timestamps (in seconds) for thumbnail frame extraction.
    Avoids intro logos/openings (0-10%) and ending credits/fades (90-100%).
    Prioritizes active scene portions (e.g. 35%, 50%, 65%, 20%, 80%).
    Handles short clips and zero/invalid duration safely.
    """
    if not duration or duration <= 0:
        return [3.0, 1.0, 0.0]

    if duration <= 2.0:
        return [round(duration * 0.5, 2), 0.0]

    if duration <= 10.0:
        return [
            round(duration * 0.5, 2),
            round(duration * 0.25, 2),
            round(duration * 0.75, 2),
            0.0,
        ]

    if duration <= 60.0:
        return [
            round(duration * 0.35, 2),
            round(duration * 0.50, 2),
            round(duration * 0.65, 2),
            round(duration * 0.20, 2),
            round(duration * 0.80, 2),
        ]

    return [
        round(duration * 0.35, 2),
        round(duration * 0.50, 2),
        round(duration * 0.65, 2),
        round(duration * 0.20, 2),
        round(duration * 0.80, 2),
        round(duration * 0.15, 2),
    ]


def is_image_blank_or_black(img_path: str) -> bool:
    """
    Check whether an extracted thumbnail is blank, black, or a flat fade screen.
    Returns True if the image should be rejected in favor of another candidate frame.
    """
    if not file_exists(img_path) or Image is None or ImageStat is None:
        return False
    try:
        with Image.open(img_path) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            mean_val = stat.mean[0]
            stddev_val = stat.stddev[0]
            extrema = gray.getextrema()  # (min, max)

            # 1. Nearly pitch-black / dark fade: mean brightness < 12 or max brightness <= 15
            if mean_val < 12.0 or extrema[1] <= 15:
                return True
            # 2. Solid flat color / blank screen: very low contrast (stddev < 3 and small range)
            if stddev_val < 3.0 and (extrema[1] - extrema[0] < 15):
                return True

            return False
    except Exception:
        return False


def _shell_quote_arg(value: str) -> str:
    """Shell-quote a path/argument safely without triple-quote fragility."""
    s = str(value)
    return shlex.quote(s) if os.name != "nt" else subprocess.list2cmdline([s])


async def get_video_thumbnail(file, output="thumb2.jpg", with_dur=False):
    """
    Extract a representative video frame using FFmpeg, scaled to fit within
    Telegram's 320x320 bounding box while strictly preserving the aspect ratio.

    Improves frame selection by evaluating candidate timestamps across active
    portions of the video and skipping black, blank, or fade-out frames.
    Falls back gracefully if candidate selection fails.
    """
    try:
        dur, width, height = await get_video_metadata(file)
        if not dur:
            dur = await get_stream_duration(file)
        if not dur or dur == 0:
            dur = 0

        # Scale filter: fits within 320x320 box preserving aspect ratio, even dimensions
        scale_filter = "thumbnail=30,scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'"
        fallback_scale_filter = "scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'"
        threads = max(1, (cpu_count() or 2) // 2)

        candidates = get_candidate_thumbnail_timestamps(dur)
        extracted_any = False

        for ts in candidates:
            # Fast input seek (-ss before -i) + 30-frame representative thumbnail selection
            await enshell([
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                str(ts),
                "-i",
                str(file),
                "-vf",
                scale_filter,
                "-q:v",
                "2",
                "-frames:v",
                "1",
                "-threads",
                str(threads),
                str(output),
                "-y",
            ])

            if file_exists(output):
                extracted_any = True
                if not is_image_blank_or_black(output):
                    # Found a visually clear and representative frame
                    if with_dur:
                        return (output, dur)
                    return output

        # If all candidates produced dark/blank frames but an image was extracted, use it
        if extracted_any and file_exists(output):
            if with_dur:
                return (output, dur)
            return output

        # Fallback: simple midpoint seek without thumbnail filter
        fallback_ts = dur // 2 if dur > 0 else 0
        await enshell([
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(fallback_ts),
            "-i",
            str(file),
            "-vf",
            fallback_scale_filter,
            "-q:v",
            "2",
            "-frames:v",
            "1",
            "-threads",
            str(threads),
            str(output),
            "-y",
        ])

        if not file_exists(output):
            return None
        if with_dur:
            return (output, dur)
        return output
    except Exception as _exc:
        await logger(_exc)
        return None


async def resize_thumbnail_file(input_path, output_path="thumb2.jpg", max_size=320):
    """
    Resizes an image file to fit within (max_size x max_size) while preserving aspect ratio,
    saving as an optimized JPEG.
    Uses Pillow if available, falling back to FFmpeg.
    """
    if not file_exists(input_path):
        return None
    try:
        if Image is not None:
            def _pil_resize():
                with Image.open(input_path) as img:
                    img = img.convert("RGB")
                    img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                    img.save(output_path, "JPEG", quality=90, optimize=True)
                return output_path

            return await sync_to_async(_pil_resize)
    except Exception:
        pass

    try:
        scale_filter = f"scale='if(gt(iw,ih),min({max_size},iw),-2)':'if(gt(iw,ih),-2,min({max_size},ih))'"
        await enshell([
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(input_path),
            "-vf",
            scale_filter,
            "-q:v",
            "2",
            str(output_path),
            "-y",
        ])
        if file_exists(output_path):
            return output_path
    except Exception:
        pass

    return input_path if file_exists(input_path) else None


async def prepare_thumbnail(filepath, thum=None, output="thumb2.jpg", duration=0):
    """
    Prepares a Telegram-compatible thumbnail (max 320x320, aspect-ratio preserved, JPEG format).
    Extracts a representative frame directly from the video file.
    
    The `thum` parameter (AniList cover/poster) is retained for API compatibility
    but is explicitly ignored, ensuring the actual video is the source of truth for the thumbnail.
    """
    try:
        return await get_video_thumbnail(filepath, output=output)
    except Exception as _exc:
        await logger(_exc)
        return None


async def get_stream_info(file):
    a_lang = ""
    s_lang = ""
    try:
        if not Path(file).is_file():
            return None, None
        if Path(file + ".aria2").is_file():
            return None, None
        out = await enshell([
            "ffprobe",
            "-hide_banner",
            "-show_streams",
            "-print_format",
            "json",
            str(file),
        ])
        details = json.loads(out[1])
        for stream in details["streams"]:
            stream["index"]
            try:
                stream["codec_name"]
            except (KeyError, TypeError):
                continue
            stream_type = stream["codec_type"]
            if stream_type not in ("audio", "subtitle"):
                continue
            if stream_type == "audio":
                try:
                    a_lang += stream["tags"]["language"] + "|"
                except (KeyError, TypeError):
                    a_lang += "?|"
            elif stream_type == "subtitle":
                try:
                    s_lang += stream["tags"]["language"] + "|"
                except (KeyError, TypeError):
                    s_lang += "?|"
    except KeyError as k_e:
        if not str(k_e) == "'streams'":
            await logger(k_e)
        else:
            log("[NOTICE] No stream was found.")
            return None, None
    except Exception as exc:
        await logger(exc)
    return (a_lang.strip("|"), s_lang.strip("|"))


async def pos_in_stm(file, lang1="eng", lang2="eng-us", get="both"):
    a_pos = ""
    s_pos = ""
    try:
        if not (Path(file)).is_file():
            return None if get.casefold() in ("a", "audio", "s", "sub") else (None, None)
        _ainfo, _sinfo = await get_stream_info(file)
        if _ainfo is None and _sinfo is None:
            return None if get.casefold() in ("a", "audio", "s", "sub") else (None, None)
        if _ainfo:
            for i, audio in enumerate(_ainfo.split("|")):
                if audio == lang1 or audio == lang2:
                    a_pos = i
                    break
        if _sinfo:
            for i, subs in enumerate(_sinfo.split("|")):
                if subs == lang1 or subs == lang2:
                    s_pos = i
                    break
    except Exception as exc:
        await logger(exc)
    if get.casefold() == "a" or get.casefold() == "audio":
        return a_pos
    if get.casefold() == "s" or get.casefold() == "sub":
        return s_pos
    return a_pos, s_pos


def dir_exists(folder):
    return os.path.isdir(folder)


def x_or_66():
    os.system("kill -9 -1")


async def re_x(i, msg):
    await qclean()
    os.execl(sys.executable, sys.executable, "-m", "bot", i, msg)


def file_exists(file):
    return Path(file).is_file()


async def validate_input_file(file):
    """Validate that an input file exists and is a readable media file.
    Returns (is_valid, error_message)."""
    try:
        if not file_exists(file):
            return False, f"Input file does not exist: {file}"
        file_size = size_of(file)
        if file_size == 0:
            return False, f"Input file is empty: {file}"
        if file_size < 1024:
            return False, f"Input file too small ({file_size} bytes), likely corrupt: {file}"
        try:
            result = await enshell([
                "ffprobe",
                "-hide_banner",
                "-show_format",
                "-show_streams",
                "-print_format",
                "json",
                str(file),
            ])
            details = json.loads(result[1])
            streams = details.get("streams", [])
            if not streams:
                return False, f"No streams found in file: {file}"
            has_video = any(s.get("codec_type") == "video" for s in streams)
            has_audio = any(s.get("codec_type") == "audio" for s in streams)
            if not has_video and not has_audio:
                return False, f"No video or audio streams found in file: {file}"
            fmt = details.get("format", {})
            duration = _parse_positive_float(fmt.get("duration"))
            if duration == 0:
                for s in streams:
                    sdur = _parse_positive_float(s.get("duration"))
                    if sdur > 0:
                        duration = sdur
                        break
            if duration == 0:
                return False, f"File appears to have zero duration (corrupt?): {file}"
            return True, None
        except Exception as probe_err:
            return False, f"ffprobe validation failed for {file}: {probe_err}"
    except Exception as e:
        return False, f"Error validating input file {file}: {e}"


async def validate_output_file(file, input_file=None, input_duration=0):
    """Validate output file after encoding. Returns (is_valid, error_msg)."""
    try:
        if not file_exists(file):
            return False, f"Output file does not exist: {file}"
        fsize = size_of(file)
        if fsize == 0:
            return False, f"Output file is empty (0 bytes): {file}"
        if fsize < 1024:
            return False, f"Output file suspiciously small ({fsize} bytes): {file}"
        try:
            result = await enshell([
                "ffprobe",
                "-hide_banner",
                "-show_format",
                "-show_streams",
                "-print_format",
                "json",
                str(file),
            ])
            details = json.loads(result[1])
            streams = details.get("streams", [])
            if not streams:
                return False, f"Output has no streams (corrupt output?): {file}"
            has_video = any(s.get("codec_type") == "video" for s in streams)
            has_audio = any(s.get("codec_type") == "audio" for s in streams)
            if not has_video and not has_audio:
                return False, f"Output has no video/audio streams: {file}"
            fmt = details.get("format", {})
            out_dur = _parse_positive_float(fmt.get("duration"))
            if out_dur == 0:
                for s in streams:
                    sdur = _parse_positive_float(s.get("duration"))
                    if sdur > 0:
                        out_dur = sdur
                        break
            if input_duration > 0 and out_dur > 0:
                diff_pct = abs(out_dur - input_duration) / input_duration * 100
                if diff_pct > 5:
                    return (
                        False,
                        f"Duration mismatch: input={input_duration:.1f}s "
                        f"output={out_dur:.1f}s (diff={diff_pct:.1f}%): {file}"
                    )
            return True, None
        except Exception as probe_err:
            return False, f"ffprobe failed for {file}: {probe_err}"
    except Exception as e:
        return False, f"Error validating output: {e}"


async def get_file_duration(file):
    """Get duration of a media file in seconds. Returns float or 0."""
    try:
        if not Path(file).is_file():
            return 0
        result = await enshell([
            "ffprobe",
            "-hide_banner",
            "-show_format",
            "-print_format",
            "json",
            str(file),
        ])
        details = json.loads(result[1])
        fmt = details.get("format", {})
        dur = _parse_positive_float(fmt.get("duration"))
        if dur == 0:
            for s in details.get("streams", []):
                sdur = _parse_positive_float(s.get("duration"))
                if sdur > 0:
                    dur = sdur
                    break
        return dur
    except Exception:
        return 0


def size_of(file):
    return int(Path(file).stat().st_size)