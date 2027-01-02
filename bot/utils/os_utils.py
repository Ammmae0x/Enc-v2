from bot.utils.file_io import await_worker_completion, file_io
from bot.utils.process_lifecycle import reap_child, spawn_child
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
import tempfile
from collections import deque
from os import cpu_count
from pathlib import Path
from uuid import uuid4

import anitopy
import psutil

_PIL_NAMES = ("Image", "ImageFilter", "ImageOps", "ImageStat")


def _lazy_pil(name: str):
    if name in globals():
        return globals()[name]
    try:
        from PIL import Image, ImageFilter, ImageOps, ImageStat

        mapping = {
            "Image": Image,
            "ImageFilter": ImageFilter,
            "ImageOps": ImageOps,
            "ImageStat": ImageStat,
        }
        globals().update(mapping)
        return mapping[name]
    except ImportError:
        for key in _PIL_NAMES:
            globals()[key] = None
        return None


def __getattr__(name: str):
    if name == "pymediainfo":
        import pymediainfo as _pmi

        globals()["pymediainfo"] = _pmi
        return _pmi
    if name in _PIL_NAMES:
        return _lazy_pil(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

from bot import LOGS, ffmpeg_file, signal, version_file
from bot.config import _bot

from .bot_utils import post_to_tgph, sync_to_async
from .frame_selection import (  # noqa: F401
    extract_video_chapters,
    filter_timestamps_by_chapters,
    get_excluded_chapter_ranges,
    plan_chapter_safe_timestamps,
    timestamp_in_excluded_chapters,
)
from .log_utils import log, logger
from .media_sampling import display_frame_scale


async def enshell(cmd, max_stderr=65536, max_stdout=1048576):
    """Run shell or exec command with concurrent pipe reading, bounded memory, and cancellation cleanup."""
    popen_kw = {"start_new_session": True} if os.name != "nt" else {}
    if isinstance(cmd, (list, tuple)):
        process = await spawn_child(asyncio.create_subprocess_exec,
            *[str(a) for a in cmd],
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **popen_kw,
        )
    else:
        process = await spawn_child(asyncio.create_subprocess_shell,
            cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **popen_kw,
        )
    # Decode the retained byte buffers directly; joining chunks would create
    # a second full copy while both the chunks and decoded text are alive.
    stdout_buf = bytearray()
    stderr_buf = bytearray()

    async def _read_stdout():
        try:
            while True:
                chunk = await process.stdout.read(8192)
                if not chunk:
                    break
                if len(stdout_buf) < max_stdout:
                    take = min(len(chunk), max_stdout - len(stdout_buf))
                    stdout_buf.extend(chunk[:take])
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
    exit_task = asyncio.create_task(process.wait())
    readers_and_exit = asyncio.gather(stdout_task, stderr_task, exit_task)
    try:
        await asyncio.shield(readers_and_exit)
    except BaseException:
        # Keep the bounded readers draining while the child group stops.
        # Cancelling them first can leave a full pipe and lose the transport
        # cleanup on repeated cancellation.
        await reap_child(
            process, readers=(stdout_task, stderr_task, readers_and_exit),
            exit_task=exit_task,
        )
        raise
    return (process, stdout_buf.decode(errors="replace"), stderr_buf.decode(errors="replace"))


async def is_running(proc):
    await asyncio.sleep(1e-6)
    return proc.returncode is None


async def info(file, full=False):
    try:
        import pymediainfo

        out = await sync_to_async(
            pymediainfo.MediaInfo.parse, file, output="HTML", full=full
        )
        if len(out) > 65536:
            cut = out[:65400]
            last_gt = cut.rfind(">")
            if last_gt > 60000:
                cut = cut[: last_gt + 1]
            out = (
                cut
                + "<strong>...</strong><br><br><strong>(TRUNCATED DUE TO CONTENT EXCEEDING MAX LENGTH)</strong>"
            )
        page = await post_to_tgph("MediaInfo", out)
        return page["url"]
    except Exception as _exc:
        await logger(_exc)


def bashrun(args):
    return subprocess.run(args,timeout=20 if args[0]=="wget" else 120,check=False)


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
            if not _dir:
                continue
            try:
                shutil.rmtree(_dir)
            except Exception as e:
                log(e=f"s_remove: Failed to remove folder {_dir}: {e}")
        return
    for filename in filenames:
        if not filename:
            continue
        try:
            os.remove(filename)
        except OSError as e:
            if e.errno != 2:
                log(e=f"s_remove: Failed to remove {filename}: {e}")


async def async_rmtree(*paths):
    """Remove directories off-loop and settle an admitted removal before release."""
    for path in paths:
        if not path:
            continue
        try:
            # Callers may release a workspace lease or start a retry as soon
            # as cleanup returns. A cancelled executor future does not stop
            # its running rmtree; keep ownership until that operation settles.
            await file_io(shutil.rmtree, path, ignore_errors=True)
        except Exception as e:
            log(e=f"async_rmtree: Failed to remove {path}: {e}")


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
    await file_io(_clean_workspace)


def _clean_workspace():
    try:
        try:
            if file_exists(ffmpeg_file):
                with open(ffmpeg_file, "r") as file:
                    content = file.read().strip()
                if content:
                    ffmpeg_bin = content.split()[0]
                    kill_process(ffmpeg_bin)
        except Exception as e:
            log(e=f"qclean: Failed to kill ffmpeg processes: {e}")
        dirs = ["downloads", "downloads2", "encode", "mux", "minfo", "temp"]
        for dirname in dirs:
            try:
                if dirname == "temp" and os.path.isdir(dirname):
                    with os.scandir(dirname) as it:
                        for entry in it:
                            if entry.name in ("backups", "pytest-tmp"):
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                shutil.rmtree(entry.path, ignore_errors=True)
                            else:
                                try:
                                    os.remove(entry.path)
                                except OSError:
                                    pass
                else:
                    shutil.rmtree(dirname, ignore_errors=True)
                os.makedirs(dirname, exist_ok=True)
            except Exception as e:
                log(e=f"qclean: Failed to clean {dirname}: {e}")
    except Exception as e:
        log(e=f"qclean: Unexpected error: {e}")


async def _graceful_restart_drain() -> None:
    """Drain active jobs/mirrors/DB and clean only inactive workspace dirs before `os.execl`."""
    try:
        import inspect

        from bot.startup.after import on_termination

        try:
            params = inspect.signature(on_termination).parameters
        except (TypeError, ValueError):
            kwargs = {"send_goodbye": False}
        else:
            kwargs = (
                {"send_goodbye": False}
                if "send_goodbye" in params
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                else {}
            )
        await on_termination(exit_process=False, **kwargs)
    except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - restart must survive disconnect
        log(e=f"_graceful_restart_drain: Graceful shutdown failed: {exc}")
    finally:
        try:
            clean_inactive_workspace_dirs(preserve_journal=True)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - always reach exec
            log(e=f"_graceful_restart_drain: Workspace cleanup failed: {exc}")


def _exec_bot_process(*extra_args: str) -> None:
    import logging
    from contextlib import suppress

    for stream in (sys.stdout, sys.stderr):
        with suppress(Exception):
            stream.flush()
    with suppress(Exception):
        logging.shutdown()
    try:
        os.execl(sys.executable, sys.executable, "-m", "bot", *extra_args)
    except BaseException as exc:
        try:
            print(f"Bot exec failed: {exc!r}", file=sys.stderr, flush=True)
        finally:
            os._exit(1)
        raise


async def updater(msg=None):
    from bot.config import is_railway_environment

    if is_railway_environment():
        LOGS.info("[update] Runtime self-update skipped on Railway; process unchanged.")
        return False
    args = ()
    try:
        from bot.utils.bot_utils import safe_read_text

        ver = await file_io(safe_read_text, version_file, "Unknown") or "Unknown"
        await _graceful_restart_drain()
        Path("update").touch()
        bashrun([sys.executable, "update.py"])
        ver2 = await file_io(safe_read_text, version_file, "Unknown") or "Unknown"

        if ver != ver2:
            vmsg = True
        else:
            vmsg = False
        if msg:
            message = str(msg.chat.id) + ":" + str(msg.id)
            args = (f"update {vmsg}", message)
    except Exception as _exc:
        log(e=f"Update failed: {_exc}")
    finally:
        _exec_bot_process(*args)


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


_LOG_TAIL_MAX_BYTES = 256 * 1024


def read_last_n_lines(filename: str, n: int = 20) -> str:
    """Return recent log lines; bound malformed or exceptionally long tails."""
    if n <= 0 or not os.path.isfile(filename):
        return ""
    block_size = 8192
    with open(filename, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        if pos == 0:
            return ""
        remaining = _LOG_TAIL_MAX_BYTES
        newline_count = 0
        chunks = []
        while pos > 0 and newline_count <= n and remaining:
            read_size = min(block_size, pos, remaining)
            pos -= read_size
            f.seek(pos)
            chunk = f.read(read_size)
            chunks.append(chunk)
            newline_count += chunk.count(b"\n")
            remaining -= read_size
        raw_lines = b"".join(reversed(chunks)).decode("utf-8", errors="replace").splitlines()
        lines = raw_lines[-n:]
        # If the requested lines do not fit, the first visible line may
        # be only a suffix. Never silently suggest that this is the full tail.
        if pos > 0 and remaining == 0 and len(raw_lines) <= n:
            lines.insert(0, "[Earlier log text omitted: tail byte limit. Use /logs for the full file.]")
    return "\n".join(lines) + ("\n" if lines else "")


_LOG_TS_RE_PREFIX = None


def _is_log_record_line(line: str) -> bool:
    """Return True if line begins with a standard bot logger timestamp (`dd-Mon-yy HH:MM:SS - `)."""
    global _LOG_TS_RE_PREFIX
    if _LOG_TS_RE_PREFIX is None:
        import re as _re

        _LOG_TS_RE_PREFIX = _re.compile(r"^\d{2}-[A-Za-z]{3}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+-\s+")
    return bool(_LOG_TS_RE_PREFIX.match(line))


def _log_record_fields(line: str) -> tuple[str, int] | None:
    """Read the logger level from the header, not its message or traceback."""
    if not _is_log_record_line(line):
        return None
    separator = " - "
    first = line.find(separator)
    second = line.find(separator, first + len(separator))
    third = line.find(separator, second + len(separator))
    if first < 0 or second < 0 or third < 0:
        return None
    return line[second + len(separator):third], third + len(separator)


def read_filtered_log_lines(
    filename: str,
    *,
    mode: str = "errors",
    query: str | None = None,
    limit: int = 40,
) -> tuple[str, int]:
    """Stream-filter a log file in bounded memory, returning (text, total_matches)."""
    limit = max(1, min(300, int(limit)))
    if not os.path.isfile(filename):
        return "", 0
    matched: deque[str] = deque(maxlen=limit)
    total_matches = 0

    if mode == "grep":
        needle = (query or "").strip().lower()
        if not needle:
            return "", 0
        with open(filename, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.rstrip("\r\n")
                if needle in line.lower():
                    matched.append(line)
                    total_matches += 1
        return "\n".join(matched), total_matches

    in_tb = False
    tb_lines = 0
    with open(filename, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            record = _log_record_fields(line)
            if in_tb:
                if record is not None:
                    in_tb = False
                    tb_lines = 0
                else:
                    if tb_lines < 25:
                        matched.append(line)
                        tb_lines += 1
                    continue

            level, message_start = record if record is not None else ("", 0)
            is_issue = level in ("ERROR", "WARNING", "CRITICAL")
            marker = "Traceback (most recent call last):"
            if (is_issue and line.startswith(marker, message_start)) or (
                record is None and line.strip() == marker
            ):
                matched.append(line)
                total_matches += 1
                in_tb = True
                tb_lines = 0
            elif is_issue:
                matched.append(line)
                total_matches += 1

    return "\n".join(matched), total_matches


def summarize_log_file(filename: str, max_recent: int = 5) -> dict:
    """Summarize log file size, line count, severity counts, and latest issues."""
    if not os.path.isfile(filename):
        return {
            "exists": False,
            "size_bytes": 0,
            "total_lines": 0,
            "info_count": 0,
            "warning_count": 0,
            "error_count": 0,
            "critical_count": 0,
            "recent_issues": [],
        }

    size_bytes = os.path.getsize(filename)
    total_lines = 0
    info_count = 0
    warning_count = 0
    error_count = 0
    critical_count = 0
    recent_issues: deque[str] = deque(maxlen=max(1, int(max_recent)))

    with open(filename, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            total_lines += 1
            record = _log_record_fields(raw)
            level = record[0] if record is not None else ""
            if level == "INFO":
                info_count += 1
            elif level == "WARNING":
                warning_count += 1
                recent_issues.append(raw.rstrip("\r\n"))
            elif level == "ERROR":
                error_count += 1
                recent_issues.append(raw.rstrip("\r\n"))
            elif level == "CRITICAL":
                critical_count += 1
                recent_issues.append(raw.rstrip("\r\n"))

    return {
        "exists": True,
        "size_bytes": size_bytes,
        "total_lines": total_lines,
        "info_count": info_count,
        "warning_count": warning_count,
        "error_count": error_count,
        "critical_count": critical_count,
        "recent_issues": list(recent_issues),
    }


def _dir_size_bytes(path: str) -> int:
    """Safely sum regular file sizes under `path` recursively (ignoring symlinks/errors)."""
    if not path or not os.path.isdir(path):
        return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def disk_usage_metrics(usage):
    """Common byte and utilization fields for the disk-monitoring interfaces."""
    return {
        "used_bytes": usage.used,
        "limit_bytes": usage.total,
        "free_bytes": usage.free,
        "pct": round(usage.used * 100.0 / usage.total, 1) if usage.total else 0.0,
    }


def separate_media_volumes(*, stat_fn=None, disk_usage_fn=None):
    """Group distinct media mounts by device, excluding the application disk."""
    stat_fn = stat_fn or os.stat
    disk_usage_fn = disk_usage_fn or shutil.disk_usage
    try:
        root_device = stat_fn(".").st_dev
    except OSError:
        return []
    by_device = {}
    for path, label in (
        ("downloads", "Downloads"), ("downloads/.prefetch", "Prefetch"),
        ("encode", "Encode"), ("temp", "Temp"), ("thumbs", "Thumbs"),
    ):
        try:
            device = stat_fn(path).st_dev
            if device == root_device:
                continue
            existing = by_device.get(device)
            if existing is not None:
                existing["name"] += " / " + label
                continue
            entry = {"name": label, **disk_usage_metrics(disk_usage_fn(path))}
        except OSError:
            continue
        by_device[device] = entry
    return list(by_device.values())


def get_disk_guard_status(
    path: str = ".",
    min_free_gb: float | None = None,
    *,
    include_folders: bool = True,
) -> dict:
    """Return disk space metrics, folder breakdown, and DISK_MIN_FREE_GB guard status."""
    from bot.config import conf

    target = path if os.path.exists(path) else "."
    total_b, used_b, free_b = shutil.disk_usage(target)
    free_gb = free_b / (1024 ** 3)
    threshold_gb = (
        float(min_free_gb)
        if min_free_gb is not None
        else float(getattr(conf, "DISK_MIN_FREE_GB", 2.0))
    )
    used_pct = (used_b / total_b * 100.0) if total_b > 0 else 0.0
    folders = (
        {
            name: _dir_size_bytes(name)
            for name in ("downloads", "encode", "temp", "thumbs")
        }
        if include_folders
        else {}
    )
    return {
        "path": target,
        "total_bytes": total_b,
        "used_bytes": used_b,
        "free_bytes": free_b,
        "used_pct": used_pct,
        "free_gb": free_gb,
        "min_free_gb": threshold_gb,
        "ok": (threshold_gb <= 0.0) or (free_gb >= threshold_gb),
        "folders": folders,
    }


_REAL_GET_DISK_GUARD_STATUS = get_disk_guard_status


async def check_disk_guard_fast(
    status_fn=None,
    *,
    path: str = ".",
    min_free_gb: float | None = None,
) -> dict:
    """Run disk guard check off the event loop without recursive folder walks when using the real guard."""
    fn = get_disk_guard_status if status_fn is None else status_fn
    if fn is _REAL_GET_DISK_GUARD_STATUS:
        return await sync_to_async(
            fn, path=path, min_free_gb=min_free_gb, include_folders=False
        )
    kwargs = {"min_free_gb": min_free_gb}
    if path != ".":
        kwargs["path"] = path
    return await sync_to_async(fn, **kwargs)


def _remove_fs_entry(entry, stat_obj=None) -> tuple[bool, int]:
    """Remove a stale entry only while its observed identity is unleased."""
    from bot.utils.queue_utils import claim_unleased_path

    try:
        if entry.is_symlink():
            return False, 0
        observed = stat_obj or entry.stat(follow_symlinks=False)
        is_dir = entry.is_dir(follow_symlinks=False)
        if not is_dir and not entry.is_file(follow_symlinks=False):
            return False, 0
        size = _dir_size_bytes(entry.path) if is_dir else observed.st_size
        with claim_unleased_path(entry.path, observed) as acquired:
            if not acquired:
                return False, 0
            if not is_dir:
                os.remove(entry.path)
                return True, size
            claimed = Path(entry.path).with_name(f".reclaim-{uuid4().hex}")
            os.rename(entry.path, claimed)
        # Recursive deletion can be slow; settle ownership by rename first.
        shutil.rmtree(claimed, ignore_errors=True)
        return (False, 0) if claimed.exists() else (True, size)
    except OSError:
        return False, 0


def _owned(path, protected):
    path = os.path.normcase(os.path.realpath(path))
    return any(
        path == p or path.startswith(p + os.sep) or p.startswith(path + os.sep)
        for p in protected
    )


def cleanup_safe_temp_files(max_age_s: float = 3600.0, *, max_entries=None) -> tuple[int, int]:
    """Safely clean stale files inside `temp/` and stray cwd error/thumb files."""
    import time as _time

    now = _time.time()
    removed = 0
    reclaimed = 0

    try:
        from bot.utils.queue_utils import get_protected_runtime_paths

        protected = get_protected_runtime_paths()
    except Exception as exc:
        LOGS.warning("Skipping temporary cleanup: %s", exc)
        return 0, 0
    if os.path.isdir("temp") and not os.path.islink("temp"):
        try:
            with os.scandir("temp") as it:
                for index, entry in enumerate(it):
                    if max_entries is not None and index >= max_entries:
                        break
                    if entry.name.startswith(("pytest-", "bot_state.sqlite3")) or entry.name == "backups":
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if is_dir and not entry.name.startswith(
                        (
                            "tgsplit_", "sub_stage_", "gal_", "sample_", "sheet_", "fpool_",
                            "hs_job_", "cmp_", "owner_backup_", ".reclaim-",
                        )
                    ):
                        continue
                    if _owned(entry.path, protected):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if max_age_s > 0 and (now - st.st_mtime) < max_age_s:
                            continue
                        if max_entries is not None and is_dir:
                            # Pressure admission has a fixed work budget. The
                            # scheduled janitor handles recursive directories.
                            continue
                        ok, sz = _remove_fs_entry(entry, stat_obj=st)
                        if ok:
                            removed += 1
                            reclaimed += sz
                    except OSError:
                        continue
        except OSError:
            pass

    if max_entries is not None:
        return removed, reclaimed

    try:
        with os.scandir(".") as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=False):
                    continue
                nm = entry.name
                is_temp_thumb = (
                    (nm.startswith("thumb_") or nm.startswith("cover_"))
                    and nm.endswith(".jpg")
                    and nm not in ("thumb.jpg", "thumb2.jpg", "thumb3.jpg")
                )
                is_err_txt = nm.endswith("_error.txt")
                if _owned(entry.path, protected) or not (is_temp_thumb or is_err_txt):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    if max_age_s > 0 and (now - st.st_mtime) < max_age_s:
                        continue
                    ok, sz = _remove_fs_entry(entry, stat_obj=st)
                    if ok:
                        removed += 1
                        reclaimed += sz
                except OSError:
                    continue
    except OSError:
        pass

    return removed, reclaimed


def clean_inactive_workspace_dirs(
    dirs: tuple[str, ...] = ("downloads", "encode"),
    *,
    preserve_journal: bool = True,
    min_age: float = 0,
) -> tuple[int, int]:
    """Clean workspace folders (`downloads/`, `encode/`) when no active job is running.

    Preserves files referenced by valid `.job_journal.json` checkpoints when `preserve_journal=True`,
    as well as live Stage 3 paths (`upload_pipeline.active_paths()`) and active `downloads/ss_*` dirs.
    """
    protected: set[str] = set()
    pipeline_active = False
    try:
        from bot.utils.queue_utils import (
            get_protected_runtime_paths,
            is_any_stage_active,
        )

        protected = get_protected_runtime_paths(include_journal=preserve_journal)
        pipeline_active = is_any_stage_active()
    except Exception as exc:
        LOGS.warning("Skipping workspace cleanup: %s", exc)
        return 0, 0

    import time

    cutoff = time.time() - min_age

    removed = 0
    reclaimed = 0
    for folder in dirs:
        if not os.path.isdir(folder) or os.path.islink(folder):
            continue
        is_downloads_dir = os.path.basename(os.path.normpath(folder)) == "downloads"
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if (
                        pipeline_active
                        and is_downloads_dir
                        and entry.name.startswith("ss_")
                        and entry.is_dir(follow_symlinks=False)
                    ):
                        continue
                    try:
                        if (
                            entry.is_symlink()
                            or entry.name.startswith("bot_state.sqlite3")
                            or _owned(entry.path, protected)
                        ):
                            continue
                        observed = entry.stat(follow_symlinks=False)
                        if min_age and observed.st_mtime > cutoff:
                            continue
                    except OSError:
                        continue
                    ok, sz = _remove_fs_entry(entry, stat_obj=observed)
                    if ok:
                        removed += 1
                        reclaimed += sz
        except OSError:
            continue
    return removed, reclaimed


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
    if not file or not await file_io(Path(file).is_file):
        return 0
    if getattr(enshell, "__module__", None) == __name__:
        try:
            from bot.utils.media_profile import probe_media_profile
            from bot.utils.media_timing import elapsed_container_duration

            prof = await probe_media_profile(str(file))
            if isinstance(prof, dict):
                p_dur = elapsed_container_duration(prof)
                if p_dur > 0:
                    return round(p_dur)
        except Exception:
            pass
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


async def get_video_metadata(file, *, precise_duration: bool = False, video_track_only: bool = False):
    """
    Extract duration, width, and height from a media file via ffprobe.
    Accounts for stream rotation (e.g. smartphone vertical videos).
    Returns (duration, width, height); duration is rounded unless precision is requested.
    Set video_track_only for frame sampling that should ignore audio-only tails.
    """
    if not file or not await file_io(Path(file).is_file):
        return 0, 0, 0
    duration = 0
    width = 0
    height = 0
    # Route through unified MediaProfile cache in normal execution (preserve direct enshell path if mocked in tests)
    if getattr(enshell, "__module__", None) == __name__:
        try:
            from bot.utils.media_profile import probe_media_profile, visual_track_duration
            from bot.utils.media_timing import elapsed_container_duration

            prof = await probe_media_profile(str(file))
            if isinstance(prof, dict):
                p_dur = visual_track_duration(prof) if video_track_only else elapsed_container_duration(prof)
                p_w = int(_parse_positive_float(prof.get("width")))
                p_h = int(_parse_positive_float(prof.get("height")))
                if p_dur > 0 or p_w > 0 or p_h > 0:
                    return (
                        p_dur if precise_duration else round(p_dur),
                        p_w,
                        p_h,
                    )
        except Exception:
            pass
    try:
        out = await enshell([
            "ffprobe",
            "-hide_banner",
            "-show_streams",
            "-show_format",
            "-print_format",
            "json",
            f"./{file}" if str(file).startswith("-") else str(file),
        ])
        details = json.loads(out[1])
        streams = details.get("streams", [])
        video_streams = [s for s in streams if s.get("codec_type") == "video"]
        video_stream = next(
            (s for s in video_streams if not int((s.get("disposition") or {}).get("attached_pic") or 0)),
            video_streams[0] if video_streams else None,
        )

        fmt = details.get("format", {})
        dur = _parse_positive_float(fmt.get("duration"))
        if dur <= 0 and video_stream:
            dur = _parse_positive_float(video_stream.get("duration"))
        if dur <= 0:
            for st in streams:
                dur = _parse_positive_float(st.get("duration"))
                if dur > 0:
                    break
        if video_track_only:
            from bot.utils.media_profile import visual_track_duration

            dur = visual_track_duration({"duration": dur, "video_streams": video_streams})
        duration = dur if precise_duration else round(dur)

        if video_stream:
            width = int(_parse_positive_float(video_stream.get("width")))
            height = int(_parse_positive_float(video_stream.get("height")))

            rotate = 0
            tags = video_stream.get("tags", {})
            if "rotate" in tags:
                try:
                    rotate = int(float(tags["rotate"]))
                except (ValueError, TypeError):
                    rotate = 0
            if not rotate:
                for sd in video_stream.get("side_data_list", []):
                    if "rotation" in sd:
                        try:
                            rotate = int(float(sd["rotation"]))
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
    Image = _lazy_pil("Image")
    ImageStat = _lazy_pil("ImageStat")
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


def _helper_ffmpeg_threads() -> int:
    """Return conservative cgroup-aware thread count for auxiliary FFmpeg thumbnail/extraction runs."""
    import math

    active = 0
    try:
        from bot.workers.encoders.encode import _ACTIVE_ENCODERS

        active = len(_ACTIVE_ENCODERS)
    except Exception:
        active = 0
    if active > 0:
        return 1
    try:
        from bot.utils.telemetry import read_container_vcpus

        vcpus = max(1, int(math.floor(float(read_container_vcpus() or 2.0))))
    except Exception:
        vcpus = max(1, (cpu_count() or 2) // 2)
    return min(2, vcpus)


def _wrap_helper_ffmpeg_priority(argv: list[str]) -> list[str]:
    """Prefix auxiliary FFmpeg argv with nice/ionice on POSIX when available."""
    try:
        from bot.workers.encoders.encode import (
            apply_ffmpeg_ionice_args,
            apply_ffmpeg_nice_args,
        )

        return apply_ffmpeg_ionice_args(apply_ffmpeg_nice_args(list(argv)))
    except Exception:
        return list(argv)


def _score_thumbnail_frame(img_path: str):
    """Score an extracted <=320px frame for brightness, contrast, and edge sharpness.

    Returns a float score (higher is sharper/more detailed) or None if the frame
    is near-black, blown-out white, or completely flat.
    """
    Image = _lazy_pil("Image")
    ImageFilter = _lazy_pil("ImageFilter")
    ImageStat = _lazy_pil("ImageStat")
    if not file_exists(img_path) or Image is None or ImageStat is None:
        return None
    gray = None
    edges = None
    try:
        with Image.open(img_path) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            mean_val = float(stat.mean[0])
            stddev_val = float(stat.stddev[0])
            extrema = gray.getextrema()  # (min, max)
            # Reject dark fades / pitch black and blown-out white flashes
            if mean_val < 18.0 or mean_val > 238.0 or extrema[1] <= 20:
                return None
            # Reject flat single-color screens
            if stddev_val < 4.0 and (extrema[1] - extrema[0] < 18):
                return None
            if ImageFilter is not None:
                edges = gray.filter(ImageFilter.FIND_EDGES)
                edge_stat = ImageStat.Stat(edges)
                edge_var = float(edge_stat.var[0])
                edge_mean = float(edge_stat.mean[0])
            else:
                edge_var = stddev_val * stddev_val
                edge_mean = stddev_val
            return edge_var + (stddev_val * 4.0) + (edge_mean * 1.5)
    except Exception:
        return None
    finally:
        for handle in (edges, gray):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass


def get_smart_thumbnail_timestamps(duration: float) -> list[float]:
    """Return 5-6 evenly spaced candidate timestamps across 12%-82% of duration."""
    if not duration or duration <= 0:
        return [0.0]
    dur = float(duration)
    if dur <= 5.0:
        return [round(dur * p, 2) for p in (0.20, 0.50, 0.80)]
    if dur <= 30.0:
        return [round(dur * p, 2) for p in (0.12, 0.29, 0.46, 0.64, 0.82)]
    return [round(dur * p, 2) for p in (0.12, 0.26, 0.40, 0.54, 0.68, 0.82)]


_LAST_THUMB_TIMESTAMPS: dict[str, float] = {}


def _record_thumb_timestamp(output_path: str, ts: float | None) -> None:
    if not output_path or ts is None:
        return
    try:
        val = float(ts)
        if not math.isfinite(val) or val < 0:
            return
    except (TypeError, ValueError):
        return
    key = os.path.abspath(str(output_path))
    if len(_LAST_THUMB_TIMESTAMPS) >= 64:
        _LAST_THUMB_TIMESTAMPS.pop(next(iter(_LAST_THUMB_TIMESTAMPS)), None)
    _LAST_THUMB_TIMESTAMPS[key] = val


def pop_last_thumbnail_timestamp(output_path: str | None) -> float | None:
    if not output_path:
        return None
    return _LAST_THUMB_TIMESTAMPS.pop(os.path.abspath(str(output_path)), None)


def get_hd_photo_mode() -> str:
    try:
        from bot.config import _bot

        mode = str(getattr(_bot, "hd_photo_mode", "hd") or "hd").strip().lower()
        return mode if mode in ("off", "hd", "document") else "hd"
    except Exception:
        return "hd"


def _normalize_telegram_jpeg(
    src_path: str | None,
    dst_path: str,
    *,
    max_edge: int = 2560,
    max_dim_sum: int = 10000,
    max_aspect: float = 20.0,
    max_bytes: int = 8 * 1024 * 1024,
    qualities: tuple[int, ...] = (94, 90, 85),
    subsampling: int | None = None,
    source_image=None,
) -> str | None:
    """Normalize an image to a Telegram-compliant JPEG with strict Pillow handle cleanup.

    A supplied in-memory image is borrowed, never closed by this function.
    """
    Image = _lazy_pil("Image")
    ImageOps = _lazy_pil("ImageOps")
    if Image is None or (source_image is None and (not src_path or not file_exists(src_path))):
        return None
    import uuid

    os.makedirs(os.path.dirname(os.path.abspath(dst_path)) or ".", exist_ok=True)
    tmp_out = f"{dst_path}.{uuid.uuid4().hex[:8]}.tmp"
    owned_images = {}

    def track_image(image):
        if image is not source_image:
            owned_images[id(image)] = image
        return image

    def release_image(image):
        # Objects may alias each other (e.g. the RGB source is already
        # upright). Close each owned handle exactly once, never the caller's.
        owned = owned_images.pop(id(image), None)
        if owned is not None:
            try:
                owned.close()
            except Exception:
                pass

    try:
        raw_img = track_image(source_image if source_image is not None else Image.open(src_path))
        # EXIF transpose copies the entire image even if no transform is needed.
        # The source's pixels remain unchanged, whether owned or borrowed.
        needs_transpose = ImageOps is not None and raw_img.getexif().get(274, 1) in (2, 3, 4, 5, 6, 7, 8)
        work_img = track_image(ImageOps.exif_transpose(raw_img)) if needs_transpose else raw_img
        if work_img is not raw_img:
            release_image(raw_img)
        rgb_img = work_img if work_img.mode == "RGB" else track_image(work_img.convert("RGB"))
        if rgb_img is not work_img:
            release_image(work_img)
        w, h = rgb_img.size
        if w <= 0 or h <= 0:
            return None
        if max(w, h) / float(min(w, h)) > max_aspect:
            return None

        target = rgb_img
        scale = 1.0
        if max_edge > 0 and max(w, h) > max_edge:
            scale = min(scale, max_edge / float(max(w, h)))
        if max_dim_sum > 0 and (w + h) > max_dim_sum:
            scale = min(scale, max_dim_sum / float(w + h))
        if scale < 1.0:
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            if (new_w + new_h) > max_dim_sum:
                ratio = max_dim_sum / float(new_w + new_h)
                new_w = max(1, int(math.floor(new_w * ratio)))
                new_h = max(1, int(math.floor(new_h * ratio)))
            resampling = getattr(Image, "Resampling", Image).LANCZOS
            target = track_image(rgb_img.resize((new_w, new_h), resampling))
            if target is not rgb_img:
                release_image(rgb_img)

        save_extra = {"subsampling": subsampling} if subsampling is not None else {}
        saved = False
        for q in qualities:
            target.save(tmp_out, "JPEG", quality=int(q), optimize=True, **save_extra)
            saved = True
            if os.path.getsize(tmp_out) <= max_bytes:
                break
        if saved and file_exists(tmp_out) and os.path.getsize(tmp_out) > 0:
            os.replace(tmp_out, dst_path)
            return dst_path
        return None
    except Exception:
        return None
    finally:
        for handle in tuple(owned_images.values()):
            release_image(handle)
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass


def prepare_hd_photo(src_path: str, dst_path: str | None = None, mode: str = "hd") -> str | None:
    """Prepare a screenshot/sheet/diff image according to `hd_photo_mode` (`hd`, `document`, `off`)."""
    if not src_path or not file_exists(src_path):
        return None
    eff_mode = str(mode or "hd").strip().lower()
    if eff_mode not in ("off", "hd", "document"):
        eff_mode = "hd"
    if eff_mode == "document":
        if dst_path and os.path.abspath(dst_path) != os.path.abspath(src_path):
            os.makedirs(os.path.dirname(os.path.abspath(dst_path)) or ".", exist_ok=True)
            shutil.copyfile(src_path, dst_path)
            return dst_path
        return src_path

    if dst_path is None:
        ext = os.path.splitext(src_path)[1].lower()
        target_path = src_path if ext in (".jpg", ".jpeg") else f"{os.path.splitext(src_path)[0]}_{eff_mode}.jpg"
    else:
        target_path = dst_path

    return _prepare_hd_jpeg(src_path, target_path, eff_mode)


def prepare_hd_canvas(canvas, dst_path: str, mode: str = "hd") -> str | None:
    """Prepare a generated RGB canvas directly, leaving its lifetime to the caller."""
    Image = _lazy_pil("Image")
    if Image is None or not isinstance(canvas, Image.Image) or canvas.mode != "RGB":
        return None
    if mode not in ("off", "hd"):
        return None
    return _prepare_hd_jpeg(None, dst_path, mode, source_image=canvas)


def _prepare_hd_jpeg(src_path, target_path, eff_mode, *, source_image=None):
    if eff_mode == "off":
        return _normalize_telegram_jpeg(
            src_path,
            target_path,
            max_edge=1280,
            max_dim_sum=10000,
            max_aspect=20.0,
            max_bytes=9_500_000,
            qualities=(85, 78),
            source_image=source_image,
        )
    return _normalize_telegram_jpeg(
        src_path,
        target_path,
        max_edge=2560,
        max_dim_sum=10000,
        max_aspect=20.0,
        max_bytes=9_500_000,
        qualities=(95, 90, 85),
        subsampling=0,
        source_image=source_image,
    )


async def _cached_thumbnail_window(file, duration):
    from bot.utils.media_profile import cached_media_profile, probe_media_profile, visual_track_seek_window

    profile = await cached_media_profile(str(file))
    if profile is None and await file_io(os.path.isfile, str(file)):
        # A caller may supply a duration from Telegram before the local file
        # has ever been probed. That hint says nothing about where its video
        # track starts. Pay for one bounded metadata probe and reuse its cache.
        try:
            profile = await probe_media_profile(str(file), timeout=8.0)
        except (OSError, ValueError, RuntimeError, TimeoutError):
            pass
    if profile:
        start, length = visual_track_seek_window(profile)
        # The caller duration is a possibly rounded metadata hint. A known
        # delayed picture interval is more reliable than treating that hint
        # (which can be only the track length) as a container endpoint.
        if start and length > 0:
            return start, length
    return 0.0, float(duration)


async def select_best_video_thumbnail(
    file, output="thumb2.jpg", with_dur=False, duration=0, *, with_timestamp=False
):
    """Extract 5-6 downscaled frames across 12%-82% of duration and keep the sharpest valid frame.

    Scales to <=320px inside FFmpeg before Pillow scoring (<5 MB RAM) and deletes rejected
    candidates immediately. Falls back cleanly to legacy get_video_thumbnail() on error.
    """
    try:
        try:
            dur = int(float(duration or 0))
        except (ValueError, TypeError):
            dur = 0
        if dur <= 0:
            dur, _, _ = await get_video_metadata(file)
            if not dur:
                dur = await get_stream_duration(file)
        if not dur or dur < 0:
            dur = 0

        video_start, sample_dur = await _cached_thumbnail_window(file, dur)
        scale_filter = display_frame_scale(320, 320, allow_upscale=True)
        threads = min(2, max(1, _helper_ffmpeg_threads()))
        candidates = get_smart_thumbnail_timestamps(sample_dur)
        excluded: list[tuple[float, float]] = []
        if sample_dur > 0 and bool(getattr(_bot, "chapter_skip_frames", True)):
            try:
                chapters = await extract_video_chapters(str(file))
                excluded = get_excluded_chapter_ranges(chapters, sample_dur, start_time=video_start)
                if excluded:
                    candidates, excluded = plan_chapter_safe_timestamps(
                        candidates, sample_dur, excluded
                    )
            except Exception:
                excluded = []
        # Keep the existing process budget even when a fade consumes extra seeks.
        remaining = len(candidates)

        out_abs = os.path.abspath(str(output or "thumb2.jpg"))
        out_dir = os.path.dirname(out_abs)
        base_tmp = out_dir if out_dir and await file_io(os.path.isdir, out_dir) else None
        tmp_dir = None

        def create_thumbnail_dir():
            nonlocal tmp_dir
            tmp_dir = tempfile.mkdtemp(prefix="sthumb_", dir=base_tmp)

        best_path = None
        best_score = None
        best_ts = None
        fallback_path = None
        fallback_ts = None
        try:
            await file_io(create_thumbnail_dir)
            for idx, ts in enumerate(candidates):
                cand_path = os.path.join(tmp_dir, f"cand_{idx}.jpg")
                if remaining <= 0:
                    break

                async def extract(at, dest):
                    nonlocal remaining
                    if remaining <= 0 or timestamp_in_excluded_chapters(at, excluded):
                        return False
                    remaining -= 1
                    try:
                        await asyncio.wait_for(
                            enshell(
                                _wrap_helper_ffmpeg_priority(
                                    [
                                        "ffmpeg",
                                        "-hide_banner",
                                        "-loglevel",
                                        "error",
                                        "-threads",
                                        str(threads),
                                        "-filter_threads",
                                        str(threads),
                                        "-ss",
                                        str(at + video_start),
                                        "-i",
                                        str(file),
                                        "-map",
                                        "0:V:0",
                                        "-vf",
                                        scale_filter,
                                        "-q:v",
                                        "2",
                                        "-frames:v",
                                        "1",
                                        "-threads",
                                        str(threads),
                                        dest,
                                        "-y",
                                    ]
                                )
                            ),
                            timeout=30.0,
                        )
                    except TimeoutError:
                        await file_io(s_remove, dest)
                        return False
                    return await file_io(file_exists, dest)

                from .frame_selection import select_frame

                ok, chosen_ts = await select_frame(extract, ts, sample_dur, cand_path)
                if not ok:
                    continue

                # The score worker may still be reading this candidate
                # after task cancellation. Retain ownership until it exits.
                score = await await_worker_completion(sync_to_async(_score_thumbnail_frame, cand_path))
                if score is not None:
                    if best_score is None or score > best_score:
                        if best_path and best_path != cand_path:
                            await file_io(s_remove, best_path)
                        best_path = cand_path
                        best_score = score
                        best_ts = chosen_ts
                        if fallback_path and fallback_path != best_path:
                            await file_io(s_remove, fallback_path)
                            fallback_path = None
                            fallback_ts = None
                    else:
                        await file_io(s_remove, cand_path)
                else:
                    if best_path is None and fallback_path is None:
                        fallback_path = cand_path
                        fallback_ts = chosen_ts
                    else:
                        await file_io(s_remove, cand_path)

            chosen = best_path or fallback_path
            winning_ts = best_ts if best_path is not None else fallback_ts
            if winning_ts is not None:
                winning_ts += video_start
            if chosen and await file_io(file_exists, chosen):
                if out_dir:
                    await file_io(os.makedirs, out_dir, exist_ok=True)
                # Repair the winning image inside this job's owned workspace.
                # The default resize destination is shared (thumb2.jpg), not
                # necessarily the requested output; never overwrite another job.
                chosen_size = await file_io(os.path.getsize, chosen)
                if chosen_size > 200 * 1024:
                    smaller = os.path.join(tmp_dir, "resized_winner.jpg")
                    repaired = await resize_thumbnail_file(chosen, output_path=smaller)
                    if repaired == smaller and await file_io(file_exists, smaller):
                        if 0 < await file_io(os.path.getsize, smaller) < chosen_size:
                            chosen = smaller
                await file_io(shutil.copyfile, chosen, output)
                if await file_io(file_exists, output):
                    _record_thumb_timestamp(output, winning_ts)
                    if with_dur and with_timestamp:
                        return (output, dur, winning_ts)
                    if with_dur:
                        return (output, dur)
                    if with_timestamp:
                        return (output, winning_ts)
                    return output
        finally:
            if tmp_dir:
                await file_io(shutil.rmtree, tmp_dir, ignore_errors=True)
    except Exception as exc:
        await logger(exc)

    return await get_video_thumbnail(
        file,
        output=output,
        with_dur=with_dur,
        duration=duration,
        force_legacy=True,
        with_timestamp=with_timestamp,
    )


async def get_video_thumbnail(
    file,
    output="thumb2.jpg",
    with_dur=False,
    duration=0,
    *,
    force_legacy: bool = False,
    with_timestamp: bool = False,
):
    """
    Extract a representative video frame using FFmpeg, scaled to fit within
    Telegram's 320x320 bounding box while strictly preserving the aspect ratio.

    Improves frame selection by evaluating candidate timestamps across active
    portions of the video and skipping black, blank, or fade-out frames.
    Falls back gracefully if candidate selection fails.
    """
    if not force_legacy:
        try:
            from bot.config import _bot, conf

            if bool(getattr(_bot, "smart_thumb", getattr(conf, "SMART_THUMB", False))):
                if with_timestamp:
                    return await select_best_video_thumbnail(
                        file,
                        output=output,
                        with_dur=with_dur,
                        duration=duration,
                        with_timestamp=True,
                    )
                return await select_best_video_thumbnail(
                    file, output=output, with_dur=with_dur, duration=duration
                )
        except Exception:
            pass
    import uuid

    candidate_paths: set[str] = set()
    try:
        try:
            dur = round(float(duration or 0), 2)
        except (ValueError, TypeError):
            dur = 0.0
        if dur <= 0:
            dur, width, height = await get_video_metadata(file)
            if not dur:
                dur = await get_stream_duration(file)
        if not dur or dur < 0:
            dur = 0.0

        video_start, sample_dur = await _cached_thumbnail_window(file, dur)
        # Scale BEFORE thumbnail=30 so FFmpeg buffers 30 tiny <=320px frames (~2.5 MB)
        # instead of 30 raw 4K 10-bit frames (~747 MB) during active Stage 2 encoding.
        fallback_scale_filter = display_frame_scale(320, 320, allow_upscale=True)
        scale_filter = fallback_scale_filter + ",thumbnail=30"
        threads = _helper_ffmpeg_threads()

        excluded_ranges: list[tuple[float, float]] = []
        try:
            from bot.config import _bot as _b
            from bot.utils.frame_selection import (
                extract_video_chapters,
                get_excluded_chapter_ranges,
            )

            if sample_dur > 0 and bool(getattr(_b, "chapter_skip_frames", True)):
                _ch = await extract_video_chapters(file)
                excluded_ranges = get_excluded_chapter_ranges(_ch, sample_dur, start_time=video_start)
        except Exception:
            excluded_ranges = []
        candidates = get_candidate_thumbnail_timestamps(sample_dur)
        if excluded_ranges:
            filtered = [
                ts for ts in candidates if not any(s <= ts <= e for s, e in excluded_ranges)
            ]
            if filtered:
                candidates = filtered
        # Each extraction writes a unique sibling. A failed FFmpeg seek may
        # leave the old destination untouched, so existence alone is not
        # proof a frame was extracted from this video (or this timestamp).
        output_abs = os.path.abspath(str(output))

        async def extract_at(timestamp, filters):
            candidate = os.path.join(
                os.path.dirname(output_abs),
                f".enc-thumb-{uuid.uuid4().hex}{Path(output_abs).suffix or '.jpg'}",
            )
            candidate_paths.add(candidate)
            try:
                result = await asyncio.wait_for(
                    enshell(_wrap_helper_ffmpeg_priority([
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-threads",
                        str(threads),
                        "-filter_threads",
                        str(threads),
                        "-ss",
                        str(timestamp),
                        "-i",
                        str(file),
                        "-map",
                        "0:V:0",
                        "-vf",
                        filters,
                        "-q:v",
                        "2",
                        "-frames:v",
                        "1",
                        "-threads",
                        str(threads),
                        candidate,
                        "-y",
                    ])),
                    timeout=30.0,
                )
            except TimeoutError:
                return None
            code = getattr(result[0], "returncode", None) if result else None
            if isinstance(code, int) and code != 0:
                return None
            if not await file_io(os.path.isfile, candidate) or await file_io(os.path.getsize, candidate) <= 0:
                return None
            return candidate

        async def publish(candidate, timestamp):
            await file_io(os.replace, candidate, output_abs)
            _record_thumb_timestamp(output, timestamp)
            if with_dur and with_timestamp:
                return (output, dur, timestamp)
            if with_dur:
                return (output, dur)
            if with_timestamp:
                return (output, timestamp)
            return output

        last_path = None
        last_ts = None
        for ts in candidates:
            timestamp = float(ts + video_start)
            candidate = await extract_at(timestamp, scale_filter)
            if candidate is None:
                continue
            if not await await_worker_completion(sync_to_async(is_image_blank_or_black, candidate)):
                return await publish(candidate, timestamp)
            if last_path:
                await file_io(s_remove, last_path)
            last_path = candidate
            last_ts = timestamp

        # Preserve the last extracted dark frame, not an older destination
        # (and never attach a timestamp from a failed later candidate).
        if last_path:
            return await publish(last_path, last_ts)

        # Only probe the visual track after all candidates miss. An explicit
        # duration must keep the normal thumbnail path free of extra probing.
        fallback_ts = sample_dur // 2 if sample_dur > 0 else 0
        if not video_start:
            video_dur, _, _ = await get_video_metadata(file, precise_duration=True, video_track_only=True)
            if 0 < video_dur and (not dur or video_dur < dur):
                # The container midpoint may be after the last video frame.
                fallback_ts = next(
                    (ts for ts in get_candidate_thumbnail_timestamps(video_dur)
                     if not timestamp_in_excluded_chapters(ts, excluded_ranges)),
                    None,
                )
        elif timestamp_in_excluded_chapters(fallback_ts, excluded_ranges):
            fallback_ts = next((ts for ts in candidates if not timestamp_in_excluded_chapters(ts, excluded_ranges)), None)
        if fallback_ts is None:
            return None
        fallback_ts += video_start
        candidate = await extract_at(fallback_ts, fallback_scale_filter)
        if candidate is None:
            return None
        return await publish(candidate, float(fallback_ts))
    except Exception as _exc:
        await logger(_exc)
        return None
    finally:
        for candidate in candidate_paths:
            await file_io(s_remove, candidate)


async def resize_thumbnail_file(input_path, output_path="thumb2.jpg", max_size=320):
    """
    Resizes an image file to fit within (max_size x max_size) while preserving aspect ratio,
    saving as an optimized JPEG.
    Uses Pillow if available, falling back to FFmpeg.
    """
    if not await file_io(file_exists, input_path):
        return None
    try:
        Image = _lazy_pil("Image")
        if Image is not None:
            def _pil_resize():
                with Image.open(input_path) as raw:
                    if raw.mode == "RGB":
                        # Decode fully, as convert("RGB") did before, so Pillow
                        # does not switch to a lower-resolution JPEG draft.
                        # The file-backed image is ours to resize in place.
                        raw.load()
                        raw.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                        raw.save(output_path, "JPEG", quality=90, optimize=True)
                    else:
                        with raw.convert("RGB") as img:
                            raw.close()
                            img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                            img.save(output_path, "JPEG", quality=90, optimize=True)
                return output_path

            return await file_io(_pil_resize)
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
        if await file_io(file_exists, output_path):
            return output_path
    except Exception:
        pass

    return input_path if await file_io(file_exists, input_path) else None


async def prepare_thumbnail(
    filepath, thum=None, output="thumb2.jpg", duration=0, *, with_timestamp=False
):
    """
    Prepares a Telegram-compatible thumbnail (max 320x320, aspect-ratio preserved, JPEG format).
    Extracts a representative frame directly from the video file.

    The `thum` parameter (AniList cover/poster) is retained for API compatibility
    but is explicitly ignored, ensuring the actual video is the source of truth for the thumbnail.
    """
    try:
        if with_timestamp:
            if duration and float(duration) > 0:
                return await get_video_thumbnail(
                    filepath, output=output, duration=duration, with_timestamp=True
                )
            return await get_video_thumbnail(
                filepath, output=output, with_timestamp=True
            )
        if duration and float(duration) > 0:
            return await get_video_thumbnail(filepath, output=output, duration=duration)
        return await get_video_thumbnail(filepath, output=output)
    except Exception as _exc:
        await logger(_exc)
        return None


def _probe_image_dimensions(path: str) -> tuple[int, int] | None:
    Image = _lazy_pil("Image")
    if not path or not file_exists(path) or Image is None:
        return None
    img = None
    try:
        img = Image.open(path)
        return int(img.width), int(img.height)
    except Exception:
        return None
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass


async def prepare_hd_video_cover(
    filepath,
    thum=None,
    output="cover.jpg",
    duration=0,
    timestamp=None,
):
    """Prepare a high-resolution Telegram `video_cover` JPEG (<=2560px, <=8 MB, never upscaled).

    Reuses custom `thum` when >320px; otherwise extracts a single high-res frame at `timestamp`
    via FFmpeg with a square-pixel display-ratio fit and normalizes with Pillow.
    """
    import uuid

    try:
        if thum and await file_io(file_exists, thum):
            dims = await await_worker_completion(sync_to_async(_probe_image_dimensions, thum))
            if dims and max(dims) > 320:
                normalized = await await_worker_completion(sync_to_async(
                    _normalize_telegram_jpeg,
                    thum,
                    output,
                    max_edge=2560,
                    max_dim_sum=10000,
                    max_aspect=20.0,
                    max_bytes=8 * 1024 * 1024,
                    qualities=(94, 90, 85),
                ))
                if normalized and await file_io(file_exists, normalized):
                    return normalized
            # If caller explicitly passed a poster/image file (not a video), never invoke ffmpeg on it
            if str(thum).lower().endswith((".jpg", ".jpeg", ".png", ".webp")) and str(filepath or "") == str(thum):
                return None

        if not filepath or not await file_io(file_exists, filepath):
            return None

        target_ts: float | None = None
        if timestamp is not None:
            try:
                parsed = float(timestamp)
                if math.isfinite(parsed) and parsed >= 0:
                    target_ts = parsed
            except (TypeError, ValueError):
                target_ts = None

        if target_ts is None:
            try:
                dur = float(duration or 0)
            except (TypeError, ValueError):
                dur = 0.0
            if dur <= 0:
                m_dur, _, _ = await get_video_metadata(filepath)
                dur = float(m_dur or 0)
                if dur <= 0:
                    dur = float(await get_stream_duration(filepath) or 0)
            target_ts = round(dur * 0.5, 2) if dur > 0 else 0.0

        await file_io(os.makedirs, os.path.dirname(os.path.abspath(output)) or ".", exist_ok=True)
        raw_frame = f"{output}.{uuid.uuid4().hex[:8]}.raw.jpg"
        threads = min(2, max(1, _helper_ffmpeg_threads()))
        try:
            await asyncio.wait_for(
                enshell(
                    _wrap_helper_ffmpeg_priority(
                        [
                            "ffmpeg",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-threads",
                            str(threads),
                            "-filter_threads",
                            str(threads),
                            "-ss",
                            str(target_ts),
                            "-i",
                            str(filepath),
                            "-map",
                            "0:V:0",
                            "-vf",
                            display_frame_scale(2560, 2560),
                            "-q:v",
                            "2",
                            "-frames:v",
                            "1",
                            "-threads",
                            str(threads),
                            raw_frame,
                            "-y",
                        ]
                    )
                ),
                timeout=30.0,
            )
            if not await file_io(file_exists, raw_frame):
                return None
            if _lazy_pil("Image") is not None:
                normalized = await await_worker_completion(sync_to_async(
                    _normalize_telegram_jpeg,
                    raw_frame,
                    output,
                    max_edge=2560,
                    max_dim_sum=10000,
                    max_aspect=20.0,
                    max_bytes=8 * 1024 * 1024,
                    qualities=(94, 90, 85),
                ))
                return normalized if (normalized and await file_io(file_exists, normalized)) else None
            await file_io(os.replace, raw_frame, output)
            return output if await file_io(file_exists, output) else None
        except TimeoutError:
            return None
        finally:
            await file_io(s_remove, raw_frame)
    except Exception as _exc:
        await logger(_exc)
        return None


async def get_stream_info(file):
    a_lang = ""
    s_lang = ""
    try:
        if not file or not await file_io(Path(file).is_file):
            return None, None
        if await file_io(Path(str(file) + ".aria2").is_file):
            return None, None
        details = None
        if getattr(enshell, "__module__", None) == __name__:
            try:
                from bot.utils.media_profile import probe_media_profile

                prof = await probe_media_profile(str(file))
                if isinstance(prof, dict) and isinstance(prof.get("streams"), list) and prof["streams"]:
                    details = {"streams": prof["streams"]}
            except Exception:
                details = None
        if details is None:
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
        if not await file_io((Path(file)).is_file):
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
    try:
        await _graceful_restart_drain()
    finally:
        _exec_bot_process(i, msg)


def file_exists(file):
    return Path(file).is_file()


async def validate_input_file(file, *, upload_contract=None, checkpoint=False):
    """Validate that an input file exists and is a readable media file.
    Returns (is_valid, error_message). For a recovered upload input, raise
    ValueError on contract violations so the caller cannot ignore a failure.
    """
    if checkpoint:
        ok,reason=await validate_output_file(file,checkpoint=True)
        if not ok:
            raise ValueError(reason)
        return True,None
    if upload_contract is not None:
        source, duration, contract = upload_contract
        valid, reason = await validate_output_file(file, source, duration, contract=contract)
        if not valid:
            raise ValueError(reason)
        return True, None
    try:
        if not await file_io(file_exists, file):
            return False, f"Input file does not exist: {file}"
        file_size = await file_io(size_of, file)
        if file_size == 0:
            return False, f"Input file is empty: {file}"
        if file_size < 1024:
            return False, f"Input file too small ({file_size} bytes), likely corrupt: {file}"
        try:
            from bot.utils.media_profile import probe_media_profile

            profile = await probe_media_profile(str(file), raise_on_error=True)
            streams = profile.get("streams") or []
            if not streams:
                return False, f"No streams found in file: {file}"
            if not profile.get("has_video") and not profile.get("has_audio"):
                return False, f"No video or audio streams found in file: {file}"
            duration = float(profile.get("duration") or 0.0)
            if duration == 0:
                return False, f"File appears to have zero duration (corrupt?): {file}"
            return True, None
        except Exception as probe_err:
            return False, f"ffprobe validation failed for {file}: {probe_err}"
    except Exception as e:
        return False, f"Error validating input file {file}: {e}"


async def validate_output_file(file, input_file=None, input_duration=0, *, contract=None, checkpoint=False, picture_duration=None):
    """Validate output file after encoding. Returns (is_valid, error_msg)."""
    if checkpoint:
        from .journal_utils import probe_checkpoint_media

        ok=await asyncio.to_thread(probe_checkpoint_media,file)
        return ok,None if ok else "Invalid checkpoint media"
    try:
        if not await file_io(file_exists, file):
            return False, f"Output file does not exist: {file}"
        fsize = await file_io(size_of, file)
        if fsize == 0:
            return False, f"Output file is empty (0 bytes): {file}"
        if contract is not None:
            from bot.utils.media_profile import probe_media_profile
            from bot.utils.quality_utils import sanity

            need_audio = contract.get("need_audio", False)
            if "need_audio" not in contract and input_file and not contract.get("strip_audio") and await file_io(file_exists, input_file):
                source = await probe_media_profile(input_file, raise_on_error=True)
                need_audio = source["has_audio"]
                contract["need_audio"] = need_audio
            picture = contract.get("picture_duration", picture_duration)
            if picture is not None:
                return await sanity(file, input_duration, need_audio, picture_duration=picture)
            return await sanity(file, input_duration, need_audio)
        if fsize < 1024:
            return False, f"Output file suspiciously small ({fsize} bytes): {file}"
        try:
            from bot.utils.media_profile import probe_media_profile

            profile = await probe_media_profile(str(file), raise_on_error=True)
            if profile.get("av1_decode_error") is True:
                return False, "Invalid AV1 bitstream reported by output probe"
            streams = profile.get("streams") or []
            if not streams:
                return False, f"Output has no streams (corrupt output?): {file}"
            if not profile.get("has_video") and not profile.get("has_audio"):
                return False, f"Output has no video/audio streams: {file}"
            if picture_duration is not None:
                from bot.utils.media_timing import check_picture_duration

                tolerance = getattr(_bot, "sanity_duration_tol_pct", 2.5) / 100
                if reason := check_picture_duration(profile, picture_duration, tolerance):
                    return False, reason
            from bot.utils.media_timing import elapsed_container_duration

            out_dur = elapsed_container_duration(profile)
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


def _parse_tag_duration(val) -> float:
    """Parse FFprobe stream/format duration or Matroska `HH:MM:SS.nnnnnn` DURATION tag."""
    direct = _parse_positive_float(val)
    if direct > 0:
        return direct
    if not isinstance(val, str):
        return 0.0
    parts = val.strip().split(":")
    if len(parts) == 3:
        try:
            h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
            total = h * 3600.0 + m * 60.0 + s
            return total if math.isfinite(total) and total > 0 else 0.0
        except (ValueError, TypeError):
            return 0.0
    return 0.0


async def get_file_duration(file):
    """Get duration of a media file in seconds via unified cached MediaProfile. Returns float or 0."""
    try:
        if not await file_io(Path(file).is_file):
            return 0
        from bot.utils.media_profile import probe_media_profile

        from bot.utils.media_timing import elapsed_container_duration

        profile = await probe_media_profile(str(file))
        return elapsed_container_duration(profile)
    except Exception:
        return 0


def size_of(file):
    return int(Path(file).stat().st_size)