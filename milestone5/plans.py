"""Small-cgroup V2 launch oracle."""

from dataclasses import asdict
from pathlib import Path
import json
from itertools import product
from unittest.mock import patch
from bot.utils import encode_ram_governor as gov

m = 1 << 20
cases = []
for codec, available, (width, height, ow, oh, deep), pressure in product(
    ["libx264", "libx265", "libsvtav1"],
    [259, 260, 299, 300, 320, 379, 380, 580],
    [
        (1280, 720, 1280, 720, False),
        (1920, 1080, 1280, 720, True),
        (1280, 720, 1920, 1080, False),
        (3840, 2160, 1280, 720, True),
    ],
    ["normal", "used", "anon", "some", "full", "oom"],
):
    used = 80 if pressure == "used" else 50
    anon = 700 if pressure == "anon" else 300
    some = 5 if pressure == "some" else 0
    full = 1 if pressure == "full" else 0
    mem = dict(
        source="cgroup_v2",
        explicit_limit=True,
        available_bytes=available * m,
        limit_bytes=1000 * m,
        pct=used,
        stat=dict(anon=anon * m, file=0),
        psi=dict(some=dict(avg10=some), full=dict(avg10=full)),
    )
    with patch.object(gov, "cooldown", return_value=pressure == "oom"):
        plan = gov.plan_launch(
            mem,
            4,
            codec,
            width,
            height,
            "yuv420p10le" if deep else "yuv420p",
            10 if deep else 8,
            out_width=ow,
            out_height=oh,
        )
    cases.append(
        dict(
            video=dict(
                codec=codec, width=width, height=height, ow=ow, oh=oh, deep=deep, cpus=4
            ),
            sample=dict(
                limit=1000 * m,
                available=available * m,
                used=used,
                non_reclaimable=anon / 10,
                some=some,
                full=full,
                cooldown=pressure == "oom",
            ),
            expected=asdict(plan),
        )
    )
Path(__file__).with_name("plans.json").write_text(
    "[\n" + ",\n".join(json.dumps(x, separators=(",", ":")) for x in cases) + "\n]\n"
)
