from bot.utils import media_registry as m
from dataclasses import asdict
import json
from pathlib import Path

policies = {
    host: dict(
        root_tier=m.classify_host_tier("https://" + host + "/"),
        **asdict(m.get_host_policy("https://" + host + "/")),
    )
    for host in sorted(m.ALL_EXTRACTOR_DOMAINS)
}
assert len(policies) == 3073
Path(__file__).with_name("policies.json").write_text(
    json.dumps(policies, sort_keys=True, indent=1) + "\n"
)
