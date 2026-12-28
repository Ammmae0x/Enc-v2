"""Actual V2 middleware responses for every protected API and missing CSRF write."""

import asyncio
import json
from pathlib import Path
from aiohttp.test_utils import TestClient, TestServer
import bot.__main__  # noqa: F401
from bot.web.server import create_app

root = Path(__file__).resolve().parent


async def main():
    rows = []
    async with TestClient(TestServer(create_app("fixture-dashboard-token"))) as client:
        for m, p, _, _ in json.loads((root / "routes.json").read_text()):
            url = (
                p.replace("{kind:stream|thumb}", "thumb")
                .replace("{history_id}", "abc")
                .replace("{module_path:.*}", "ui.js")
            )
            if m == "POST":
                async with client.post(
                    url,
                    json={},
                    headers={"Authorization": "Bearer fixture-dashboard-token"},
                ) as res:
                    assert res.status == 403, (m, p, res.status)
                    rows.append([m, p, "csrf", res.status])
            if p.startswith("/api/") and p != "/api/auth/telegram":
                async with client.request(
                    m,
                    url,
                    json={},
                    headers={
                        "Origin": str(client.make_url("/")).rstrip("/"),
                        "X-Enc-Dashboard": "1",
                    },
                ) as res:
                    assert res.status == 401, (m, p, res.status)
                    rows.append([m, p, "anonymous", res.status])
    (root / "v2_denials.json").write_text(json.dumps(rows, indent=1) + "\n")


asyncio.run(main())
