"""Shared Python helper to load modular dashboard ES source files cleanly."""

from pathlib import Path

MODULE_ORDER = (
    "js/ui.js",
    "js/charts.js",
    "js/store.js",
    "js/api.js",
    "js/views/overview.js",
    "js/views/queue_job.js",
    "js/views/queue_controls.js",
    "js/views/history_media.js",
    "js/views/studio_compare.js",
    "js/views/cockpit.js",
    "js/views/queue.js",
    "js/views/studio.js",
    "js/views/workflows.js",
    "js/views/history.js",
    "js/views/rss.js",
    "js/views/ops.js",
    "js/views/settings.js",
    "js/router.js",
    "app.js",
)


def read_dashboard_js(web_root: Path | None = None) -> str:
    root = web_root or (Path(__file__).resolve().parent.parent / "bot" / "web")
    parts: list[str] = []
    for rel in MODULE_ORDER:
        p = root / rel
        if p.is_file():
            parts.append(p.read_text(encoding="utf-8"))
    return "\n".join(parts)
