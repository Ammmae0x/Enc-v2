"""Run under the pinned archive via milestone2/oracle.sh ../milestone3/contracts.py."""

import asyncio
import json
from pathlib import Path
import re

import bot.__main__  # noqa: F401
from bot.config import _bot
from bot.web import api, rbac

root = Path(__file__).resolve().parent
routes = []
for m, p in re.findall(
    r"^\| `(GET|HEAD|POST)` \| `([^`]+)`",
    (root.parent / "ARCHITECTURE_V3.md").read_text(),
    re.M,
):
    path = p.replace(r"\|", "|")
    perm = rbac.required_permission(m, path)
    routes.append([m, path, perm, [k for k in rbac.ROLES if rbac.role_allows(k, perm)]])
assert len(routes) == 154
(root / "routes.json").write_text(json.dumps(routes, indent=1) + "\n")
paths = [
    p
    for p in Path("bot/web").rglob("*")
    if p.suffix in (".html", ".js", ".css", ".png", ".svg", ".webmanifest")
]
(root.parent / "v3/src/assets.rs").write_text(
    "pub fn asset(path:&str)->Option<&'static [u8]>{match path{\n"
    + "".join(
        f'"/{p.relative_to("bot/web")}"=>Some(include_bytes!("../../{p}")),\n'
        for p in sorted(paths)
    )
    + "_=>None}}\n"
)


async def collect():
    settings = await api.snapshot("/api/settings", {})
    (root / "settings.json").write_text(
        json.dumps(settings, indent=1, sort_keys=True) + "\n"
    )
    _bot.queue.clear()
    for i in range(2500):
        q = (1, i + 1)
        _bot.queue[q] = [f"Fixture episode {i:04d}.mkv", (1, None), []]
        _bot.queue_meta[q] = {"priority": 1, "size_bytes": 10000000 + i}
    data = {}
    for page in (0, 30, 50, 250):
        obj = await api.snapshot(
            "/api/queue", {"page": "1", "page_size": str(page)} if page else {}
        )
        data[page] = {k: v for k, v in obj.items() if k != "items"} | dict(
            first=obj["items"][0]
        )
    (root / "projections.json").write_text(json.dumps(data, indent=1) + "\n")


asyncio.run(collect())
