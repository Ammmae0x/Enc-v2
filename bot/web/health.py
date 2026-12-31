"""Public process and dependency probes. Responses contain only state labels."""

import asyncio
import sqlite3

from aiohttp import web
from pymongo import timeout
from pymongo.errors import PyMongoError

from bot.config import _bot, conf
from bot.utils.disk_governor import headroom
from bot.utils.drain_state import drain_status


def probe_dependencies():
    from bot.utils import local_db_utils
    from bot.utils.db_utils import unhydrated_queue_stores

    sqlite_ok = False
    if local_db_utils._local_db_lock.acquire(blocking=False):
        try:
            state, closed = local_db_utils._get_state_status()
            if state is not None and not closed and state.lock.acquire(blocking=False):
                try:
                    sqlite_ok = state.db.execute("SELECT 1").fetchone() == (1,)
                except sqlite3.Error:
                    pass
                finally:
                    state.lock.release()
        finally:
            local_db_utils._local_db_lock.release()

    mongo_ok = None
    if conf.DATABASE_URL:
        from bot.startup import before

        try:
            with timeout(0.8):
                mongo_ok = bool(before.cluster.admin.command("ping").get("ok"))
            mongo_ok = mongo_ok and not unhydrated_queue_stores()
        except (AttributeError, PyMongoError):
            mongo_ok = False
    try:
        disk_ok = headroom()["ok"]
    except OSError:
        disk_ok = False
    return {"sqlite": sqlite_ok, "mongo": mongo_ok, "disk": disk_ok}


async def healthz(request):
    return web.json_response({"status": "ok"}, headers={"Cache-Control": "no-store"})


class Readiness:
    def __init__(self):
        self.task = None

    async def __call__(self, request):
        loop = asyncio.get_running_loop()
        tick = loop.time()
        await asyncio.sleep(0.01)
        responsive = loop.time() - tick < 0.25
        # Avoid queuing additional probes during overlapping orchestrator polls.
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(asyncio.to_thread(probe_dependencies))
        try:
            checks = await asyncio.wait_for(asyncio.shield(self.task), timeout=1.0)
        except (TimeoutError, RuntimeError, OSError):
            checks = {"sqlite": False, "mongo": False if conf.DATABASE_URL else None, "disk": False}
        state = drain_status()
        ready = (
            responsive and checks["sqlite"] and checks["mongo"] is not False and checks["disk"]
            and state == "running" and not _bot.shutting_down
        )
        return web.json_response(
            {"status": "ready" if ready else "unavailable", "drain": state, "loop": responsive, **checks},
            status=200 if ready else 503, headers={"Cache-Control": "no-store"},
        )


def add_health_routes(app):
    readiness = Readiness()

    async def ready(request):
        return await readiness(request)

    app.router.add_get("/healthz", healthz)
    app.router.add_get("/readyz", ready)
