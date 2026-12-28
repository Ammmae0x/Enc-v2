"""Local request budgets and redacted mutation telemetry for the single worker."""

import hashlib
import math
import time
from collections import OrderedDict, deque
from urllib.parse import urlsplit

from aiohttp import web

ACTOR = web.RequestKey("actor", str)
ROLE = web.RequestKey("role", str)
TARGET = web.RequestKey("target", str)


class Budgets:
    def __init__(self):
        self.rows = OrderedDict()

    def check(self, scope, key, capacity=5, *, spend=True):
        now = time.monotonic()
        while self.rows and next(iter(self.rows.values()))[0] <= now - 300:
            self.rows.popitem(last=False)
        pair = (scope, key)
        last, left = self.rows.get(pair, (now, capacity))
        left = min(capacity, left + (now - last) * capacity / 60)
        if left < 1:
            retry = math.ceil((1 - left) * 60 / capacity)
            raise web.HTTPTooManyRequests(headers={"Retry-After": str(retry)})
        if spend:
            self.rows[pair] = now, left - 1
            self.rows.move_to_end(pair)
            if len(self.rows) > 1024:
                self.rows.popitem(last=False)


def check_write(headers, origins):
    if headers.getall("X-Enc-Dashboard", []) != ["1"]:
        raise web.HTTPForbidden()
    values = headers.getall("Origin", []) or headers.getall("Referer", [])
    if len(values) != 1:
        raise web.HTTPForbidden()
    for name in ("Origin", "Referer"):
        supplied = headers.getall(name, [])
        if not supplied:
            continue
        raw = supplied[0]
        if len(supplied) != 1 or "\\" in raw or any(ord(c) <= 32 for c in raw):
            raise web.HTTPForbidden()
        try:
            parsed = urlsplit(raw)
            origin = f"{parsed.scheme}://{parsed.netloc}".lower()
            if (
                parsed.username is not None
                or not parsed.hostname
                or origin not in origins
            ):
                raise web.HTTPForbidden()
            if name == "Origin" and raw.lower() != origin:
                raise web.HTTPForbidden()
        except ValueError:
            raise web.HTTPForbidden() from None


def opaque(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


class Audit:
    def __init__(self):
        self.rows = deque(maxlen=500)

    def record(self, request, status):
        route = request.match_info.route.resource
        if route is None:
            return
        self.rows.appendleft(
            {
                "timestamp": int(time.time()),
                "actor": request[ACTOR],
                "role": request[ROLE],
                "action": route.canonical,
                "target": request.get(TARGET, "-"),
                "status": status,
            }
        )
