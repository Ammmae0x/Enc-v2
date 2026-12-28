"""Copy V2's local dedup registry. No extractor or media requests."""

import json
from bot.utils import media_registry as m
from driver import ROOT

data = dict(
    mirror=m._MIRROR_MAP,
    social=m._SOCIAL_SUBDOMAIN_CANONICAL_MAP,
    aliases=m._EXTRACTOR_ALIAS_MAP,
    tracking=sorted(m.TRACKING_PARAMS),
    base=dict.fromkeys(m._MIRROR_BASE_HOSTS_SET, True),
    domains=dict.fromkeys(m.ALL_EXTRACTOR_DOMAINS, True),
)
(ROOT / "src/queue/aliases.json").write_text(
    json.dumps(data, sort_keys=True, indent=2) + "\n"
)
