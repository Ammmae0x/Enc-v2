# Unambiguous FFprobe evidence in adaptive AV1 preview

![Controlled reproduction and fallback behavior](av1-unique-preview-witness.svg)

`_sample_witness` and `_packet_window_bytes` both consumed bounded FFprobe JSON using default JSON object handling. A duplicate property can silently replace earlier contradictory evidence. Controlled injected outputs (not an observed production incident) reproduced four accepted malformed frame/stream witnesses and three accepted malformed packet-proxy groups.

| Injected duplicate | Before | After |
|---|---|---|
| `best_effort_timestamp_time` (3 then 0) | 96-frame witness accepted | Sample witness rejected |
| `width` (640 then 1280) | Width 1280 accepted | Sample witness rejected |
| `frames` (empty then valid) | 96-frame witness accepted | Sample witness rejected |
| `streams` (empty then valid) | Stream accepted | Sample witness rejected |
| packet `pts_time` (7 then 6) | 9,600-byte proxy accepted | Original offsets retained |
| packet `size` (100,000 then 100) | 9,600-byte proxy accepted | Original offsets retained |
| `packets` (empty then valid) | 9,600-byte proxy accepted | Original offsets retained |

An object-pairs hook now rejects duplicate keys at any nesting level in these two evidence payloads. The existing error boundaries remain authoritative: frame/stream witnesses fail, direct-source handling can use the existing verified extraction fallback, and optional packet ordering falls back to the original offsets. No new admission or quality policy; no output codec changes. Healthy witness metadata and all 96 normalized PTS, and the healthy packet sum, were identical before and after in the controlled check.

Regression tests cover the exact four sample conflicts and three proxy conflicts through the parser and original-order fallback. These are additional checks, not replacement or removal of existing cadence, source verification, or size/fidelity tests.
