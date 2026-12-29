"""Nearest-rank p95 and process/SQLite physical high water marks."""

import json
import statistics
from driver import ROOT

data = json.loads((ROOT / "results/raw.json").read_text())
for n in ("2500", "25000"):
    sample = data[n]
    print(n, "import", round(sample["import_ms"], 2))
    for h, (mode, runs) in zip(
        sample["hydration"], sample["policies"].items(), strict=True
    ):
        claim, release, rss, hwm, wal = zip(*runs, strict=True)
        print(
            "|",
            n,
            "|",
            mode,
            "|",
            " | ".join(
                f"{v:.2f}"
                for v in [
                    sorted(sample["selection_ms"][mode])[94],
                    statistics.median(claim),
                    sorted(claim)[94],
                    statistics.median(rss[-25:]) / 1024,
                    max(hwm) / 1024,
                    h[4] / 2**20,
                    (max(wal) - h[4]) / 2**20,
                    h[0],
                    h[1],
                ]
            ),
            "|",
        )
