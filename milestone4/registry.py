import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot" / "utils"))
import media_registry as m  # noqa: E402

policies = {
    host: dict(
        root_tier=m.classify_host_tier("https://" + host + "/"),
        **{key: getattr(policy, key) for key in policy.__slots__},
    )
    for host in sorted(m.ALL_EXTRACTOR_DOMAINS)
    for policy in [m.get_host_policy("https://" + host + "/")]
}
assert len(policies) == 5639
Path(__file__).with_name("policies.json").write_text(
    json.dumps(policies, sort_keys=True, indent=1) + "\n"
)
