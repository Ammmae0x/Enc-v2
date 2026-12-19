"""Isolated yt-dlp process. The parent authorizes URLs and TCP destinations over stdio."""

import ipaddress
import json
import os
import sys
import threading
import urllib.parse

_channel = threading.Lock()


def authorize(url):
    with _channel:
        print(json.dumps(url), flush=True)
        if sys.stdin.readline() != "ok\n":
            raise PermissionError("Destination blocked")


def audit(event, args):
    if event == "socket.connect":
        address = args[1]
        if not isinstance(address, tuple):
            raise PermissionError("Unsupported connection")
        address = ipaddress.ip_address(address[0])
        authorize(
            f"https://[{address}]/" if address.version == 6 else f"https://{address}/"
        )
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):
        raise PermissionError("External media helpers disabled")


def main():
    from yt_dlp import YoutubeDL
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    config = json.loads(sys.stdin.readline())
    height = config["height"]
    reserve = config["reserve"]
    redirect = RedirectHandler.redirect_request

    def checked_redirect(self, req, fp, code, msg, headers, newurl):
        authorize(urllib.parse.urljoin(req.full_url, newurl))
        return redirect(self, req, fp, code, msg, headers, newurl)

    class GuardedDL(YoutubeDL):
        def build_request_director(self, handlers, preferences=None):
            return super().build_request_director([UrllibRH], preferences)

        def urlopen(self, req):
            authorize(req if isinstance(req, str) else req.url)
            return super().urlopen(req)

        def process_info(self, info):
            if info.get("is_live") or (info.get("height") or 0) > height:
                raise ValueError("Stream exceeds intake limits")
            authorize(info["url"])
            return super().process_info(info)

    def guard(progress):
        disk = os.statvfs(".")
        remaining = (progress.get("total_bytes") or 0) - (
            progress.get("downloaded_bytes") or 0
        )
        if disk.f_bavail * disk.f_frsize <= reserve + max(1 << 20, remaining):
            raise OSError("Insufficient disk headroom")

    sys.addaudithook(audit)
    RedirectHandler.redirect_request = checked_redirect
    with GuardedDL(
        {
            "format": f"best[height<={height}]/best[height<=?{height}]",
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "playlistend": 1,
            "cachedir": False,
            "proxy": "",
            "socket_timeout": 15,
            "retries": 1,
            "fragment_retries": 1,
            "concurrent_fragment_downloads": 1,
            "hls_prefer_native": True,
            "fixup": "never",
            "enable_file_urls": False,
            "outtmpl": "media",
            "progress_hooks": [guard],
            "js_runtimes": {},
            "buffersize": 65536,
            "noresizebuffer": True,
            "skip_unavailable_fragments": False,
        }
    ) as ydl:
        if ydl.download([config["url"]]):
            sys.exit(1)


if __name__ == "__main__":
    main()
