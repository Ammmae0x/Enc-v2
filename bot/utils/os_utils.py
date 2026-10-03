import asyncio
import json
import os
import shutil
import sys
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
    """Run shell or exec command with concurrent pipe reading and bounded memory to prevent deadlock."""
    if isinstance(cmd, (list, tuple)):
        process = await asyncio.create_subprocess_exec(
            *[str(a) for a in cmd], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    else:
        process = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    # Read stdout and stderr concurrently with caps to prevent unbounded memory and pipe deadlocks
    stdout_chunks = []
    stdout_total = 0
    stderr_chunks = []
    stderr_total = 0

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
        except Exception:
            pass

    async def _read_stderr():
        nonlocal stderr_chunks, stderr_total
        try:
            while True:
                chunk = await process.stderr.read(8192)
                if not chunk:
                    break
                stderr_total += len(chunk)
                if stderr_total <= max_stderr:
                    stderr_chunks.append(chunk)
                else:
                    # Keep only the tail
                    stderr_chunks = [chunk]
                    stderr_total = len(chunk)
        except Exception:
            pass

    await asyncio.gather(_read_stdout(), _read_stderr())
    await process.wait()
    return (process, b"".join(stdout_chunks).decode(errors="replace"), b"".join(stderr_chunks).decode(errors="replace"))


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
    except Exception:
        await logger(Exception)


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
    try:
        for proc in psutil.process_iter():
            processName = proc.name()
            processID = proc.pid
            print(processName, " - ", processID)
            if processName == process:
                os.kill(processID, signal.SIGKILL)
    except Exception:
        pass


async def qclean():
    try:
        dirs = ["downloads", "downloads2", "encode", "mux", "minfo"]
        for dirname in dirs:
            try:
                shutil.rmtree(dirname)
                os.makedirs(dirname, exist_ok=True)
            except Exception as e:
                log(e=f"qclean: Failed to clean {dirname}: {e}")
        try:
            with open(ffmpeg_file, "r") as file:
                ffmpeg = file.read().rstrip().split()[0]
            await sync_to_async(kill_process, ffmpeg)
        except Exception as e:
            log(e=f"qclean: Failed to kill ffmpeg processes: {e}")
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
    except Exception:
        await logger(Exception)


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
        last_line = f.readline().decode()
    return last_line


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
        if fmt.get("duration"):
            result = round(float(fmt["duration"]))
        else:
            for s in details.get("streams", []):
                if s.get("duration"):
                    result = round(float(s["duration"]))
                    break
    except Exception:
        await logger(Exception)
    finally:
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
        if fmt.get("duration"):
            try:
                duration = round(float(fmt["duration"]))
            except (ValueError, TypeError):
                duration = 0
        elif video_stream and video_stream.get("duration"):
            try:
                duration = round(float(video_stream["duration"]))
            except (ValueError, TypeError):
                duration = 0

        if video_stream:
            width = int(video_stream.get("width", 0))
            height = int(video_stream.get("height", 0))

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
    except Exception:
        await logger(Exception)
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
            cmd = (
                f'ffmpeg -hide_banner -loglevel error -ss {ts} -i """{file}""" '
                f'-vf "{scale_filter}" -q:v 2 -frames:v 1 -threads {threads} '
                f'"""{output}""" -y'
            )
            await enshell(cmd)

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
        fallback_cmd = (
            f'ffmpeg -hide_banner -loglevel error -ss {fallback_ts} -i """{file}""" '
            f'-vf "{fallback_scale_filter}" -q:v 2 -frames:v 1 -threads {threads} '
            f'"""{output}""" -y'
        )
        await enshell(fallback_cmd)

        if not file_exists(output):
            return None
        if with_dur:
            return (output, dur)
        return output
    except Exception:
        await logger(Exception)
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
        await enshell(
            f'ffmpeg -hide_banner -loglevel error -i """{input_path}""" -vf "{scale_filter}" -q:v 2 """{output_path}""" -y'
        )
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
    except Exception:
        await logger(Exception)
        return None


async def get_stream_info(file):
    try:
        if not Path(file).is_file():
            return None, None
        if Path(file + ".aria2").is_file():
            return None, None
        out = await enshell(
            f'ffprobe -hide_banner -show_streams -print_format json """{file}"""'
        )
        details = json.loads(out[1])
        a_lang = ""
        s_lang = ""
        for stream in details["streams"]:
            stream["index"]
            try:
                stream["codec_name"]
            except BaseException:
                continue
            stream_type = stream["codec_type"]
            if stream_type not in ("audio", "subtitle"):
                continue
            if stream_type == "audio":
                try:
                    a_lang += stream["tags"]["language"] + "|"
                except BaseException:
                    a_lang += "?|"
            elif stream_type == "subtitle":
                try:
                    s_lang += stream["tags"]["language"] + "|"
                except BaseException:
                    s_lang += "?|"
    except KeyError as k_e:
        if not str(k_e) == "'streams'":
            await logger(Exception)
        else:
            return None, None
            log("[NOTICE] No stream was found.")
    except Exception:
        await logger(Exception)
    return (a_lang.strip("|"), s_lang.strip("|"))


async def pos_in_stm(file, lang1="eng", lang2="eng-us", get="both"):
    try:
        if not (Path(file)).is_file():
            return None, None
        a_pos = ""
        s_pos = ""
        _ainfo, _sinfo = await get_stream_info(file)
        i = 0
        for audio in _ainfo.split("|"):
            if audio == lang1 or audio == lang2:
                a_pos = i
                break
            i = i + 1
        i = 0
        for subs in _sinfo.split("|"):
            if subs == lang1 or subs == lang2:
                s_pos = i
                break
            i = i + 1
    except Exception:
        await logger(Exception)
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
            duration = float(fmt.get("duration", 0))
            if duration == 0:
                for s in streams:
                    if s.get("duration"):
                        duration = float(s["duration"])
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
            out_dur = float(fmt.get("duration", 0))
            if out_dur == 0:
                for s in streams:
                    if s.get("duration"):
                        out_dur = float(s["duration"])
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
        dur = float(details.get("format", {}).get("duration", 0))
        return dur
    except Exception:
        return 0


def size_of(file):
    return int(Path(file).stat().st_size)