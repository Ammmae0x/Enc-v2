"""Optional owner dashboard. No server or secrets are created on import."""

import os

from aiohttp import web

from bot import LOGS
from bot.config import conf, is_railway_environment

_runner = None
_health_runner = None


def owner_status():
    if _runner is None or not conf.WEB_DASHBOARD_ENABLED:
        return "Dashboard is offline."
    return f"Dashboard on port {conf.WEB_DASHBOARD_PORT}. Use /web for a one-time login code."


async def start_dashboard():
    global _runner, _health_runner
    if _runner:
        return
    if conf.WEB_DASHBOARD_ENABLED:
        from .server import create_app

        app = create_app(conf.WEB_DASHBOARD_TOKEN)
    elif is_railway_environment():
        from .health import add_health_routes

        app = web.Application()
        add_health_routes(app)
    else:
        return
    port = conf.WEB_DASHBOARD_PORT
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
    health_runner = None
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        railway_port = os.environ.get("PORT", "")
        probe_port = int(railway_port) if railway_port.isdecimal() and len(railway_port) <= 5 else 0
        if is_railway_environment() and 0 < probe_port < 65536 and probe_port != port:
            from .health import add_health_routes

            health_app = web.Application()
            add_health_routes(health_app)
            health_runner = web.AppRunner(health_app, access_log=None, shutdown_timeout=2)
            await health_runner.setup()
            await web.TCPSite(health_runner, "0.0.0.0", probe_port).start()
        _health_runner = health_runner
        _runner = runner
        LOGS.info("Dashboard listening on port %s", conf.WEB_DASHBOARD_PORT)
    except OSError as exc:
        LOGS.warning(
            "Dashboard unavailable on port %s (%s)",
            conf.WEB_DASHBOARD_PORT,
            exc.strerror,
        )
    finally:
        if _runner is not runner:
            await runner.cleanup()
            if health_runner:
                await health_runner.cleanup()


async def stop_dashboard():
    global _runner, _health_runner
    health_runner, _health_runner = _health_runner, None
    if health_runner:
        await health_runner.cleanup()
    runner, _runner = _runner, None
    if runner:
        await runner.cleanup()
