"""Single-use extraction. No untrusted input before the kernel filter is active."""

import ctypes
import errno
import io
import json
import os
from pathlib import Path
import resource
import socket
import sys
import time
import urllib.parse

resource.setrlimit(resource.RLIMIT_CPU, (30, 31))
resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
sys.dont_write_bytecode = True
os.environ["YTDLP_NO_LAZY_EXTRACTORS"] = "1"
from yt_dlp import YoutubeDL  # noqa: E402
from yt_dlp.networking.common import Response  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot" / "utils"))
import engine_adapters as engine  # noqa: E402
import filehost_extractors as files  # noqa: E402
import pornhub_extractor as profile  # noqa: E402


def restrict():
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x50000 | errno.EPERM)
    if not ctx:
        raise RuntimeError
    for (
        name
    ) in """read write readv writev fstat lseek close exit exit_group brk mmap munmap
    madvise mremap mprotect getpid gettid getuid geteuid getgid getegid getrandom
    clock_gettime gettimeofday time nanosleep clock_nanosleep futex sched_yield
    rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack restart_syscall""".split():
        nr = lib.seccomp_syscall_resolve_name(name.encode())
        if nr >= 0 and lib.seccomp_rule_add(ctx, 0x7FFF0000, nr, 0):
            raise RuntimeError
    if lib.seccomp_load(ctx):
        raise RuntimeError
    lib.seccomp_release(ctx)


def emit(row):
    raw = json.dumps(row, separators=(",", ":")).encode()
    if len(raw) > 262144:
        raise ValueError
    sys.stdout.buffer.write(raw + b"\n")
    sys.stdout.buffer.flush()


def receive():
    line = sys.stdin.buffer.readline(32769)
    if len(line) > 32768 or not line.endswith(b"\n"):
        raise ValueError
    return json.loads(line)


class Broker(YoutubeDL):
    def urlopen(self, req):
        method = getattr(req, "method", "GET")
        url = req if isinstance(req, str) else req.url
        if method not in ("GET", "HEAD") or getattr(req, "data", None):
            raise ValueError
        if any(
            str(k).lower() in ("cookie", "authorization", "proxy-authorization")
            for k in getattr(req, "headers", {})
        ):
            raise ValueError
        emit(dict(fetch=url, method=method))
        header = receive()
        size = header["size"]
        if not 0 <= size <= 4194304:
            raise ValueError
        raw = sys.stdin.buffer.read(size)
        if len(raw) != size:
            raise ValueError
        return Response(
            io.BytesIO(raw),
            url=header["url"],
            headers={"Content-Type": header["mime"], "Content-Length": str(size)},
        )

    def save_cookies(self):
        return None


def main():
    # Preload standard codecs and extractor implementations before openat is denied.
    "example.org".encode("idna")
    time.strptime("20010101", "%Y%m%d")
    urllib.parse.urlsplit("https://example.org/")
    with Broker(
        {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "cachedir": False,
            "skip_download": True,
            "ignoreconfig": True,
            "playlistend": 101,
            "extract_flat": "in_playlist",
            "js_runtimes": {},
            "remote_components": [],
            "no_color": True,
            "allow_unplayable_formats": False,
            "usenetrc": False,
            "enable_file_urls": False,
            "format": "best",
            "ignore_no_formats_error": False,
        }
    ) as ydl:
        classes = (
            files.register_filehost_extractors(ydl)
            + profile.register_pornhub_extractor(ydl)
            + engine.register_engine_adapters(ydl)
        )
        order = list(ydl._ies)
        ydl.get_info_extractor("Generic")
        restrict()
        request = receive()
        if request.get("check"):
            denied = 0
            for op in (socket.socket, lambda: open("/dev/null", "rb")):
                try:
                    op()
                except PermissionError:
                    denied += 1
            emit(
                dict(
                    denied=denied,
                    adapters=[type(x).__name__ for x in classes],
                    generic_last=all(
                        order.index(x.ie_key()) < order.index("Generic")
                        for x in classes
                    ),
                )
            )
            return
        info = ydl.extract_info(request["url"], download=False)
        entries = []
        for item in info.get("entries", [info]):
            if (
                len(entries) >= 100
                or not item
                or item.get("has_drm")
                or item.get("availability") not in (None, "public", "unlisted")
            ):
                raise ValueError
            url = item.get("url")
            if (
                not url
                or item.get("requested_formats")
                or item.get("protocol") in ("http_dash_segments", "mhtml")
            ):
                raise ValueError
            entries.append(
                {
                    "url": url,
                    "title": str(item.get("title", ""))[:256],
                    "type": item.get("_type", "video"),
                }
            )
        if not entries:
            raise ValueError
        emit(dict(entries=entries))


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        emit(dict(error="extraction rejected"))
        sys.exit(1)
