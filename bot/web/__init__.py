"""Optional owner dashboard. No server or secrets are created on import."""

import secrets

from aiohttp import web

from bot import LOGS
from bot.config import conf

_runner = None
_generated = None


def owner_status():
    if _runner is None:
        return "Dashboard is offline."
    if _generated:
        return f"Dashboard on port {conf.WEB_DASHBOARD_PORT}\nTemporary token <code>{_generated}</code>\nRotates on restart."
    return f"Dashboard on port {conf.WEB_DASHBOARD_PORT}. Use the configured WEB_DASHBOARD_TOKEN."


async def start_dashboard():
    global _runner, _generated
    if _runner or not conf.WEB_DASHBOARD_ENABLED:
        return
    from .server import create_app

    token = conf.WEB_DASHBOARD_TOKEN or secrets.token_urlsafe(32)
    runner = web.AppRunner(create_app(token), access_log=None, shutdown_timeout=2)
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", conf.WEB_DASHBOARD_PORT).start()
        _runner = runner
        _generated = None if conf.WEB_DASHBOARD_TOKEN else token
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
    global _runner, _generated
    runner, _runner, _generated = _runner, None, None
    if runner:
        await runner.cleanup()
