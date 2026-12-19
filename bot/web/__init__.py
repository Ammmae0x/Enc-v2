"""Optional owner dashboard. No server or secrets are created on import."""

from aiohttp import web

from bot import LOGS
from bot.config import conf

_runner = None


def owner_status():
    if _runner is None:
        return "Dashboard is offline."
    return f"Dashboard on port {conf.WEB_DASHBOARD_PORT}. Use /web for a one-time login code."


async def start_dashboard():
    global _runner
    if _runner or not conf.WEB_DASHBOARD_ENABLED:
        return
    from .server import create_app

    token = conf.WEB_DASHBOARD_TOKEN
    runner = web.AppRunner(create_app(token), access_log=None, shutdown_timeout=2)
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", conf.WEB_DASHBOARD_PORT).start()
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


async def stop_dashboard():
    global _runner
    runner, _runner = _runner, None
    if runner:
        await runner.cleanup()
