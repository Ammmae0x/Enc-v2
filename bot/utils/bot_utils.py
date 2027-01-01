import functools
import math
import os
import re
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from re import match as re_match
from typing import Any

import aiohttp
import anitopy
import requests
from aiohttp import ClientSession, ClientTimeout

from bot import (
    LOGS,
    asyncio,
    caption_file,
    dt,
    ffmpeg_file,
    ffmpeg_file2,
    ffmpeg_file3,
    ffmpeg_file4,
    filter_file,
    itertools,
    get_tgp_client,
    tele,
    tgp_author,
    tgp_author_url,
    tgp_client,
    time,
)
from bot.config import _bot, conf
from bot.utils.tg_gate import tg_gate

OK = {}
suffix = conf.CMD_SUFFIX


def add_temp_user(id):
    _bot.temp_users.append(id)


def bot_is_paused():
    if _bot.paused:
        return True


def u_cancelled():
    return _bot.u_cancel


def enc_canceller():
    return _bot.e_cancel


def get_f():
    if not Path(filter_file).is_file():
        return
    return safe_read_text(filter_file, None, strip=True)


def get_bqueue():
    return _bot.batch_queue


def get_preview(list=False):
    return _bot.preview_batch if not list else _bot.preview_list


def get_previewer():
    return _bot.batch_ing[0] if _bot.batch_ing else None


def get_queue():
    return _bot.queue


def get_pause_status():
    return _bot.paused[0] if _bot.paused else None


def get_aria2():
    return _bot.aria2


def get_var(var):
    var_dict = dict()
    var_dict.update(
        {
            "groupenc": _bot.groupenc,
            "version2": _bot.version2,
            "paused": _bot.paused,
        }
    )
    return var_dict.get(var.casefold())


def get_v():
    return _bot.version2[0] if _bot.version2 else None


def if_queued():
    if _bot.queue:
        return True


_PAUSE_LEASES: dict[str, object] = {}
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def track_background_task(coro_or_task, *, name: str | None = None) -> asyncio.Task:
    """Create (or adopt) an asyncio.Task, retain a strong reference until completion, and log unhandled errors."""
    if isinstance(coro_or_task, asyncio.Task):
        task = coro_or_task
    else:
        task = asyncio.create_task(coro_or_task, name=name) if name else asyncio.create_task(coro_or_task)
    _BACKGROUND_TASKS.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _BACKGROUND_TASKS.discard(t)
        if t.cancelled():
            return
        try:
            exc = t.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            LOGS.error(
                f"[background-task] Unhandled exception in task {t.get_name()}: {exc}",
                exc_info=exc,
            )

    task.add_done_callback(_on_done)
    return task


async def cancel_background_tasks(timeout: float = 5.0) -> int:
    """Cancel all tracked background tasks and wait up to `timeout` seconds for cleanup."""
    current = asyncio.current_task()
    tasks = [t for t in list(_BACKGROUND_TASKS) if not t.done() and t is not current]
    for t in tasks:
        t.cancel()
    if not tasks:
        return 0
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
    except asyncio.TimeoutError:
        pass
    return len(tasks)


def _prune_stale_pause_leases() -> None:
    """Drop tracked pause leases whose status was removed externally (e.g. direct _bot.paused.clear())."""
    active = set(_bot.paused)
    for tok in [t for t, st in _PAUSE_LEASES.items() if st not in active]:
        _PAUSE_LEASES.pop(tok, None)


def has_active_pause_lease(status) -> bool:
    """Return True if at least one live lease owns `status` in `_bot.paused`."""
    _prune_stale_pause_leases()
    return any(st == status for st in _PAUSE_LEASES.values())


def acquire_pause_lease(status=1) -> str:
    """Acquire an exclusive ownership token for `status` in `_bot.paused`."""
    _prune_stale_pause_leases()
    token = f"{status}:{uuid.uuid4().hex}"
    _PAUSE_LEASES[token] = status
    if status not in _bot.paused:
        _bot.paused.append(status)
    return token


def release_pause_lease_now(token: str | None) -> bool:
    """Idempotently release a pause lease without awaiting (safe in finally / cancellation paths)."""
    if not token:
        return False
    status = _PAUSE_LEASES.pop(token, None)
    if status is None:
        return False
    _prune_stale_pause_leases()
    if not any(st == status for st in _PAUSE_LEASES.values()):
        _bot.paused[:] = [x for x in _bot.paused if x != status]
    return True


async def release_pause_lease(token: str | None, delay: float = 0) -> bool:
    """Release an owned pause lease after an optional delay; always releases without swallowing CancelledError."""
    if not token or token not in _PAUSE_LEASES:
        return False
    released = False
    try:
        if delay and delay > 0:
            await asyncio.sleep(delay)
    finally:
        released = release_pause_lease_now(token)
    return released


def pause(unpause=False, status=1):
    if unpause:
        _PAUSE_LEASES.clear()
        return _bot.paused.clear()
    if status == 0 and status not in _bot.paused:
        return _bot.paused.insert(0, status)
    return _bot.paused.append(status)


async def rm_pause(match=None, time=0):
    if bot_is_paused():
        if match and match in _bot.paused:
            if time and time > 0:
                await asyncio.sleep(time)
            if not has_active_pause_lease(match):
                _bot.paused[:] = [x for x in _bot.paused if x != match]
        elif not match:
            if time and time > 0:
                await asyncio.sleep(time)
            pause(unpause=True)


def rm_temp_user(id):
    _bot.temp_users.remove(id)


class Qbit_c:
    def __init__(self, count=None, flist=None, error=None):
        self.count = count
        self.file_list = flist
        self.error = error
        self.hash = None
        self.name = None

    def __str__(self):
        return self.error or self.name


class Encode_info:
    def __init__(self):
        self.previous = None
        self.reset()

    def __str__(self):
        return self.current

    def reset(self):
        self.current = None
        self.batch = False
        self.cached_dl = False
        self.qbit = False
        self.select = None
        self.uri = None
        self.queue_id = None
        self._current = None


encode_info = Encode_info()


class Encode_job:
    def __init__(self):
        self.reset(force=True)

    class Jobs:
        def __init__(self):
            self.f1 = True
            self.f2 = _has_nonempty_file(ffmpeg_file2)
            self.f3 = _has_nonempty_file(ffmpeg_file3)
            self.f4 = _has_nonempty_file(ffmpeg_file4)

    def jobs(self, list=False):
        job = []
        for x in (self.ins.f1, self.ins.f2, self.ins.f3, self.ins.f4):
            job.append(x) if x else None
        if list:
            return job
        return len(job)

    def complete(self):
        for i in self.jobs(list=True):
            self.done()

    def done(self):
        if self.ins.f1:
            self.ins.f1 = None
        elif self.ins.f2:
            self.ins.f2 = None
        elif self.ins.f3:
            self.ins.f3 = None
        elif self.ins.f4:
            self.ins.f4 = None

    def get_pending(self):
        list = []
        if self.ins.f1:
            list.append(ffmpeg_file)
        if self.ins.f2:
            list.append(ffmpeg_file2)
        if self.ins.f3:
            list.append(ffmpeg_file3)
        if self.ins.f4:
            list.append(ffmpeg_file4)
        return list

    def get_pending_index(self):
        if self.ins.f1:
            return 1
        elif self.ins.f2:
            return 2
        elif self.ins.f3:
            return 3
        elif self.ins.f4:
            return 4

    def get_pending_pos(self):
        if self.ins.f1:
            return
        elif self.ins.f2:
            return "2nd"
        elif self.ins.f3:
            return "3rd"
        elif self.ins.f4:
            return "4th"

    def pending(self):
        if self.ins.f1:
            return ffmpeg_file
        elif self.ins.f2:
            return ffmpeg_file2
        elif self.ins.f3:
            return ffmpeg_file3
        elif self.ins.f4:
            return ffmpeg_file4

    def capture_snapshots(self):
        """Capture immutable in-memory snapshots of all pending FFmpeg config files."""
        snapshots = {}
        for path in self.get_pending():
            content = safe_read_text(path, None)
            if content is not None:
                snapshots[path] = content.rstrip()
        self.snapshots = snapshots
        return snapshots

    def get_template(self, param_file: str) -> str:
        """Return immutable pass snapshot if captured, else read from disk."""
        if hasattr(self, "snapshots") and param_file in self.snapshots:
            return self.snapshots[param_file]
        val = safe_read_text(param_file, "")
        return (val or "").rstrip()

    def reset(self, force=False):
        if not force and self.busy:
            return
        self.ins = self.Jobs()
        self.busy = False
        self.id = None
        self.owner_qid = None
        self.sminfo = None
        self.prev_dl_client = None
        self.snapshots = {}


def _has_nonempty_file(filepath: str) -> bool:
    try:
        return Path(filepath).is_file() and os.path.getsize(filepath) > 0
    except OSError:
        return False


def safe_read_text(filepath: str, default: str | None = "", *, strip: bool = False) -> str | None:
    """Read UTF-8 text file safely, returning `default` if missing or unreadable."""
    if not filepath:
        return default
    try:
        with open(filepath, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        return text.strip() if strip else text
    except (OSError, UnicodeError, ValueError):
        return default


def _atomic_write_impl(filepath: str, mode: str, payload: Any, encoding: str | None, *, chunks=False) -> None:
    parent = os.path.dirname(os.path.abspath(filepath)) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path = os.path.join(parent, f".{os.path.basename(filepath)}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    kwargs = {"encoding": encoding} if encoding is not None else {}
    try:
        with open(tmp_path, mode, **kwargs) as fh:
            if chunks:
                fh.writelines(payload)
            else:
                fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, filepath)
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_text(filepath: str, content: str) -> None:
    """Atomically write text file using a temp file in the same directory and os.replace()."""
    _atomic_write_impl(filepath, "w", content, "utf-8")


def atomic_write_chunks(filepath: str, chunks) -> None:
    """Publish only after the entire byte stream has been written and synced."""
    _atomic_write_impl(filepath, "wb", chunks, None, chunks=True)


def atomic_write_bytes(filepath: str, content: bytes) -> None:
    """Atomically write binary file using a temp file in the same directory and os.replace()."""
    _atomic_write_impl(filepath, "wb", content, None)


encode_job = Encode_job()


def my_decorator(f):
    @functools.wraps(f)
    def patch_parse(filename, options=None):
        if len(filename.split(".")) > 2:
            root, ext = os.path.splitext(filename)
            filename = root.replace(".", " ") + ext
        if "varyg" in filename.casefold():
            filename = "[VARYG] " + filename
        kwargs = {"filename": filename}
        if options:
            kwargs.update({"options": options})
        try:
            return f(**kwargs)
        except Exception:
            return {}

    return patch_parse


anitopy.parse = my_decorator(anitopy.parse)

sdict = dict()
sdict.update(
    {
        3: "Not a video.",
        2: "DONE!",
        1: "✅",
        0: "❌",
        None: "NOT SET!",
    }
)


THREADPOOL = ThreadPoolExecutor(max_workers=16)
MAGNET_REGEX = r"magnet:\?xt=urn:[a-z0-9]+:[a-zA-Z0-9]{32}"
URL_REGEX = r"^(https?://|ftp://)?(www\.)?[^/\s]+\.[^/\s:]+(:\d+)?(/[^?\s]*[\s\S]*)?(\?[^#\s]*[\s\S]*)?(#.*)?$"
SIZE_UNITS = ["B", "KB", "MB", "GB", "TB", "PB"]


video_mimetype = [
    "video/x-flv",
    "video/mp4",
    "application/x-mpegURL",
    "video/MP2T",
    "video/3gpp",
    "video/quicktime",
    "video/x-msvideo",
    "video/x-ms-wmv",
    "video/x-matroska",
    "video/webm",
    "video/x-m4v",
    "video/quicktime",
    "video/mpeg",
]


def is_magnet(magnet_link):
    return bool(re_match(MAGNET_REGEX, magnet_link))


def is_url(url):
    url = re_match(URL_REGEX, url)
    return bool(url)


def replace_proxy(url):
    file = "replace_proxy.txt"
    if not (url and Path(file).is_file()):
        return url
    raw = safe_read_text(file, None)
    if raw is None:
        return url
    rep_proxies = raw.splitlines()
    for rep_proxy in rep_proxies:
        if not (rep_proxy and len(rep_proxy.split()) > 1):
            return url
        d_search, proxy = rep_proxy.split()
        if not url.startswith(d_search):
            continue
        if proxy.endswith("="):
            url = f"{proxy}{url}"
        else:
            url = url.replace(d_search, proxy)
        break
    return url


def check_cmds(command: str, *matches: str):
    def check_cmd(command: str, match: str):
        match += suffix
        c = command.split(match, maxsplit=1)
        return len(c) == 2 and not c[1]

    for match in matches:
        if check_cmd(command, match):
            return True
    return False


def gfn(fn):
    "gets module path"
    return ".".join([fn.__module__, fn.__qualname__])


def string_escape(s: str, encoding="utf-8"):
    "unescape escaped characters in string"
    # https://stackoverflow.com/questions/14820429/how-do-i-decodestring-escape-in-python-3
    return (
        (
            s.encode("latin1")  # To bytes, required by 'unicode-escape'
            # Perform the actual octal-escaping decode
            .decode("unicode-escape")
            .encode("latin1")  # 1:1 mapping back to bytes
            .decode(encoding)
        )
        if s
        else s
    )


def list_to_str(lst: list, sep=" ", start: int = None, md=True):
    string = ""
    t_start = start if isinstance(start, int) else 1
    for i, count in zip(lst, itertools.count(t_start)):
        if start is None:
            string += str(i) + sep
            continue
        entry = f"`{i}`"
        string += f"{count}. {entry} {sep}"

    return string.rstrip(sep)


def txt_to_str(txt: str):
    return safe_read_text(txt, None, strip=True)


def is_audio_file(filename: str):
    audio_file_extensions = (
        ".aac",
        ".mp3",
        ".m4a",
        ".flac",
        ".opus",
        ".wav",
    )
    if filename.endswith(audio_file_extensions):
        return True


def is_subtitle_file(filename: str):
    sub_file_extensions = (
        ".ass",
        ".srt",
        ".txt",
        ".pgs",
    )
    if filename.endswith(sub_file_extensions):
        return True


def is_video_file(filename: str):
    video_file_extensions = (
        ".3g2",
        ".3gp",
        ".3gp2",
        ".3gpp",
        ".avc",
        ".avd",
        ".avi",
        ".evo",
        ".fli",
        ".flv",
        ".flx",
        ".m4u",
        ".m4v",
        ".mkv",
        ".mov",
        ".movie",
        ".mp21",
        ".mp21",
        ".mp2v",
        ".mp4",
        ".mp4v",
        ".mpeg",
        ".mpeg1",
        ".mpeg4",
        ".mpf",
        ".mpg",
        ".mpg2",
        ".xvid",
    )
    if filename.endswith(video_file_extensions):
        return True


def is_supported_file(filename: str):
    for support in (is_audio_file, is_subtitle_file, is_video_file):
        if support(filename):
            return True
    return False


def get_readable_file_size(size_in_bytes: int) -> str:
    if size_in_bytes is None:
        return "0B"
    index = 0
    while size_in_bytes >= 1024:
        size_in_bytes /= 1024
        index += 1
    try:
        return f"{round(size_in_bytes, 2)}{SIZE_UNITS[index]}"
    except IndexError:
        return "File too large"


_MAX_HTML_BYTES = 5 * 1024 * 1024
_MAX_HTML_REDIRECTS = 5


async def _read_bounded_text(res, limit: int = _MAX_HTML_BYTES) -> str:
    content = getattr(res, "content", None)
    if content is None or not hasattr(content, "iter_chunked"):
        text = await res.text()
        if len(text.encode("utf-8", errors="ignore")) > limit:
            raise ValueError(f"HTML response exceeded {limit} byte limit")
        return text
    chunks: list[bytes] = []
    total = 0
    async for chunk in content.iter_chunked(65536):
        total += len(chunk)
        if total > limit:
            raise ValueError(f"HTML response exceeded {limit} byte limit")
        chunks.append(chunk)
    charset = getattr(res, "charset", None) or "utf-8"
    return b"".join(chunks).decode(charset, errors="replace")


async def get_html(link, timeout: float = 30.0):
    from urllib.parse import urljoin

    from bot.web.intake import resolve_and_validate_public_http_url

    target_url = str(replace_proxy(str(link)))
    req_timeout = ClientTimeout(total=timeout, connect=min(10.0, timeout))
    if ClientSession is not aiohttp.ClientSession:
        target_url = await resolve_and_validate_public_http_url(
            target_url, fail_closed_on_dns_error=True
        )
        async with ClientSession(trust_env=True, timeout=req_timeout) as session:
            async with session.get(target_url) as res:
                return await _read_bounded_text(res)

    from bot.utils.http_pool import get_http_session

    session = await get_http_session()
    current_url = target_url
    for _hop in range(_MAX_HTML_REDIRECTS + 1):
        current_url = await resolve_and_validate_public_http_url(
            current_url, fail_closed_on_dns_error=True
        )
        req_kwargs = {"timeout": req_timeout, "allow_redirects": False}
        async with session.get(current_url, **req_kwargs) as res:
            if res.status in (301, 302, 303, 307, 308):
                loc = res.headers.get("Location")
                if not loc or _hop >= _MAX_HTML_REDIRECTS:
                    raise ValueError("Too many or invalid redirects")
                current_url = urljoin(current_url, loc)
                continue
            return await _read_bounded_text(res)
    raise ValueError("Too many redirects")


def create_api_token(retries=10):
    telgrph_tkn_err_msg = "Couldn't not successfully create telegraph api token!."
    while retries:
        try:
            tgp_client.create_api_token("Mediainfo")
            break
        except (requests.exceptions.RequestException, ValueError, KeyError, ConnectionError) as e:
            retries -= 1
            if not retries:
                LOGS.warning(f"{telgrph_tkn_err_msg} ({e})")
                break
            time.sleep(1)
    return retries


_token_task = None


async def _request_token():
    from urllib.parse import urljoin

    from bot.web.intake import resolve_and_validate_public_http_url
    from bot.web.ops import APIError

    from .http_pool import get_http_session

    session = await get_http_session()
    base_url = tgp_client.telegraph_api_url.rstrip("/") + "/createAccount"
    for attempt in range(3):
        try:
            cur_url = base_url
            req_params = {"short_name": "Mediainfo"}
            for _ in range(5):
                cur_url = await resolve_and_validate_public_http_url(
                    cur_url, fail_closed_on_dns_error=True
                )
                async with session.get(
                    cur_url,
                    params=req_params,
                    timeout=ClientTimeout(total=6),
                    allow_redirects=False,
                ) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        loc = response.headers.get("Location")
                        if not loc:
                            return False
                        cur_url = urljoin(cur_url, loc)
                        req_params = None
                        continue
                    response.raise_for_status()
                    account = (await response.json())["result"]
                    tgp_client.access_token = account["access_token"]
                    tgp_client.account = account
                    tgp_client.use_api = True
                    return True
            return False
        except APIError:
            return False
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError):
            if attempt < 2:
                await asyncio.sleep(attempt + 1)
    return False


async def ensure_token():
    global _token_task
    if tgp_client.access_token:
        return True
    if _token_task is None or _token_task.done():
        _token_task = track_background_task(_request_token(), name="telegraph_token")
    return await asyncio.shield(_token_task)


async def post_to_tgph(title, out):
    me = None
    if not tgp_author or not (tgp_author_url and is_url(tgp_author_url)):
        me = await tg_gate.get_cached_me(tele, client_key="tele")

    author = tgp_author or (getattr(me, "first_name", "Encoder") if me else "Encoder")
    author_url = (
        tgp_author_url
        if (tgp_author_url and is_url(tgp_author_url))
        else (
            f"https://t.me/{me.username}"
            if (me and getattr(me, "username", None))
            else "https://t.me"
        )
    )

    from html_telegraph_poster import errors as telegraph_errors

    retries = 10
    while retries:
        try:
            page = await sync_to_async(
                get_tgp_client().post,
                title=title,
                author=author,
                author_url=author_url,
                text=out,
            )
            return page
        except telegraph_errors.APITokenRequiredError:
            retries -= 1
            if not retries or not await ensure_token():
                raise
        except (requests.exceptions.ConnectionError, ConnectionError) as e:
            retries -= 1
            if not retries:
                raise e
            await asyncio.sleep(1)


def get_filename(message):
    doc = (
        getattr(message, "video", None)
        or getattr(message, "document", None)
        or getattr(message, "animation", None)
        or getattr(message, "audio", None)
        or getattr(message, "video_note", None)
    )
    mcap = getattr(message, "caption", None)
    mpcap = None if (mcap and "\n" in mcap) else mcap
    doc_fname = getattr(doc, "file_name", None) if doc is not None else None
    fallback = "video_" + dt.now().isoformat("_", "seconds") + ".mp4"
    raw_name = mpcap if (mpcap and not Path(caption_file).is_file()) else doc_fname
    if not raw_name:
        file_name = fallback
    else:
        from .os_utils import sanitize_filename

        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(raw_name))
        file_name = sanitize_filename(cleaned, default=fallback)
    root, ext = os.path.splitext(file_name)
    file_name = root + ".mkv" if not ext else file_name

    return file_name


async def split_text(text: str, split="\n", pre=False):
    current_list = ""
    list_size = 4000
    message_list = []
    for string in text.split(split):
        line = string + split if not pre else split + string
        if len(current_list) + len(line) <= list_size:
            current_list += line
        else:
            # Add current_list to account_list
            message_list.append(current_list)
            # Reset the current_list with a new "line".
            current_list = line
    # Add the last line into list.
    message_list.append(current_list)
    return message_list


def code(data, infile=None, outfile=None, user=None, stime=None, index=None):
    if not index:
        OK.update({len(OK): data})
        return str(len(OK) - 1)
    OK.update({index: (data, infile, outfile, user, stime)})
    # Safety: if OK dict grows beyond 200 entries, purge oldest 100
    # This prevents memory growth from leaked entries over long runs.
    if len(OK) > 200:
        keys = list(OK.keys())
        for k in keys[:100]:
            OK.pop(k, None)
    return


# def code(data):
# OK.update({len(OK): data})
# return str(len(OK) - 1)


def decode(key: str | int, pop=False):
    key = int(key) if isinstance(key, str) and key.isdigit() else key
    if pop:
        return OK.pop(key, None)
    return OK.get(key)


def value_check(value):
    if not value:
        return "-"
    return value


def stdr(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if len(str(minutes)) == 1:
        minutes = "0" + str(minutes)
    if len(str(hours)) == 1:
        hours = "0" + str(hours)
    if len(str(seconds)) == 1:
        seconds = "0" + str(seconds)
    dur = (
        ((str(hours) + ":") if hours else "00:")
        + ((str(minutes) + ":") if minutes else "00:")
        + ((str(seconds)) if seconds else "")
    )
    return dur


def time_formatter(seconds: float) -> str:
    """humanize time"""
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    tmp = (
        ((str(days) + "d, ") if days else "")
        + ((str(hours) + "h, ") if hours else "")
        + ((str(minutes) + "m, ") if minutes else "")
        + ((str(seconds) + "s, ") if seconds else "")
    )
    return tmp[:-2]


def TimeFormatter(milliseconds: int) -> str:
    seconds, milliseconds = divmod(int(milliseconds), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    tmp = (
        ((str(days) + "d, ") if days else "")
        + ((str(hours) + "h, ") if hours else "")
        + ((str(minutes) + "m, ") if minutes else "")
        + ((str(seconds) + "s, ") if seconds else "")
    )
    return tmp[:-2]


def ts(milliseconds: int) -> str:
    seconds, milliseconds = divmod(int(milliseconds), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    tmp = (
        ((str(days) + "d, ") if days else "")
        + ((str(hours) + "h, ") if hours else "")
        + ((str(minutes) + "m, ") if minutes else "")
        + ((str(seconds) + "s, ") if seconds else "")
        + ((str(milliseconds) + "ms, ") if milliseconds else "")
    )
    return tmp[:-2]


def hbs(size: int):
    if not size or (isinstance(size, float) and not math.isfinite(size)):
        return ""
    negative = size < 0
    size = abs(size)
    units = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    return f"{'-' if negative else ''}{round(size, 2)} {units[index]}"


def _crc32_sync(filename: str, chunksize: int = 65536) -> str:
    with open(filename, "rb") as f:
        checksum = 0
        while chunk := f.read(chunksize):
            checksum = zlib.crc32(chunk, checksum)
        return "%X" % (checksum & 0xFFFFFFFF)


async def crc32(filename: str, chunksize=65536):
    """Compute the CRC-32 checksum of the contents of the given filename"""
    return await sync_to_async(_crc32_sync, filename, chunksize)


async def get_codecs(files):
    out = ""
    for file in files:
        out += await get_codec(file)
        out += ", "
    return out.strip(", ")


async def get_codec(file="ffmpeg.txt", cmd_override: str | None = None):
    """Get file codec from ffmpeg encoding parameters"""
    if cmd_override and str(cmd_override).strip():
        ff_code = str(cmd_override)
    elif not file:
        return ""
    else:
        ff_code = encode_job.get_template(file)
    s_check = dict()
    __out = ""
    s_check.update(
        {
            "360": "360p",
            "480": "480p",
            "720": "720p",
            "1080": "1080p",
            "x264": "AVC",
            "x265": "HEVC",
            "libsvtav1": "AV1",
            "svt_av1": "AV1",
        }
    )
    for key, value in s_check.items():
        if key in ff_code:
            __out += f"[{value}] "
    return __out.strip()


async def auto_rename(
    parsed_name: str, original_name: str, refunc: str, caption=False, general=False
) -> str:
    """
    Auto-rename file/caption name, if it matches given string or list of strings seperated by newlines
    """
    out_name = ""
    caption = True if general else caption
    orig_cf = str(original_name or "").casefold()
    if refunc:
        for ren in refunc.split("\n"):
            ren = ren.strip()
            if not ren or "|" not in ren:
                continue
            parts = [p.strip() for p in ren.split("|")]
            if len(parts) < 2:
                continue
            de_name = parts[0]
            re_name = parts[1]
            if orig_cf == de_name.casefold():
                out_name = re_name
            else:
                continue
            if caption and len(parts) > 2:
                cap_name = parts[2]
                if str(cap_name) == "0":
                    out_name = parsed_name
                elif str(cap_name) == "1":
                    out_name = re_name
                else:
                    out_name = cap_name
            if general:
                if len(parts) > 2:
                    key = parts[2]
                    if str(key) == "00":
                        return False, original_name
                    elif str(key) == "0":
                        return False, out_name
                    elif str(key) == "1":
                        return True, out_name
                    else:
                        return True, key
                else:
                    return True, original_name

    if general:
        return True, original_name
    if not out_name:
        out_name = parsed_name
    elif str(out_name) == "00":
        out_name = original_name
    return out_name


async def text_filter():
    """Read three filter (.txt) files and returns the contents"""
    return await asyncio.to_thread(_read_filters)


def _read_filters():
    return tuple(
        safe_read_text(str(p), None, strip=True)
        for p in (
            Path("filters/Namefilter.txt"),
            Path("filters/Releasefilter.txt"),
            Path("filters/Release_caption.txt"),
        )
    )


async def sync_to_async(func, *args, wait=True, **kwargs):
    pfunc = partial(func, *args, **kwargs)
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(THREADPOOL, pfunc)
    return await future if wait else future
