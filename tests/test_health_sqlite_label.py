"""The health card identifies the local queue store as SQLite."""

from bot.config import conf
from bot.utils import telemetry


def test_telegram_health_names_local_sqlite_persistence(monkeypatch):
    monkeypatch.setattr(conf, "DATABASE_URL", None)
    assert telemetry.collect_health_snapshot()["db_mode"] == "SQLite / Local"
    html, _ = telemetry.render_health_card()
    assert "<b>🗄 DB:</b> <code>SQLite / Local</code>" in html
