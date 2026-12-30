# Bounded packet-guided ordering for adaptive AV1 preview

![Measured source-window proxy, preview speed and two-hour bounded seeks](../images/av1-packet-guided-preview.svg)

The report-only adaptive preview already chooses three distinct four-second
windows. On verified zero-origin sources at least 45 seconds long, it can
now inspect a small, bounded set of packet metadata for those **same**
windows. It uses packet-byte distance from the median solely to prioritize
which window should be evaluated first. Incomplete packet counts,
irregular PTS, malformed metadata, unknown origin, timeout, or insufficient
memory keep the original chronological order. None of these measurements
is a quality metric or an AV1 admission criterion.

## Measured local evidence

A neutral 45-second HEVC10 source (SHA-256
`07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c`) had
measured packet sums 1,860,818 bytes (offset 6s), 1,451,923 bytes (22s)
and 1,867,002 bytes (38s). The outlier at 22s was evaluated first.
The original preview rejected that same sample after first checking
6s. Byte counts for the rejected sample were identical in both routes:
x265 664,120, AV1 690,199 bytes.

| Actual local preview | Previous order wall | Guided order wall | Outcome |
| --- | ---: | ---: | --- |
| Neutral 45s HEVC10 | 33.668s | 14.554s | Same size rejection, 56.8% faster |
| Independent neutral 60s HEVC10 low-motion | 13.597s | 13.135s | Both reject on first sample, 3.4% faster |

Actual FFmpeg extraction, encodes, decoded witnesses and quality metrics
ran locally using known source metadata and simulated memory preflight.
The order-only packet reads themselves matched complete local packet
traversal in all nine sampled windows across three 45/60s neutral
fixtures, about 0.013–0.039 seconds per read.

For a separate generated 7,200-second (two-hour) neutral fixture,
82,489,270 bytes, a full packet traversal read 172,800 packets in
1.590 seconds. Three seek-only reads at 1080s, 3600s and 6120s
took 0.063 seconds total and returned 34,574 bytes of JSON metadata.
Each had the same 96 selected packet rows as a full traversal.
This is bounded metadata output, not a claim about exact disk reads or
production Railway timing. The production preview uses a maximum
2-second read deadline, 131072 output bytes and existing memory guard
for each optional query.

No production media, codec, preset, queue or admission rules were changed.
This proxy only changes sample order; every successful non-rejection still
requires full aligned quality evidence and the existing net-saving check.


See also: [measured direct source seek for native HEVC10 quick preview](av1-direct-source-preview.md).


See also: [mixed-motion chroma and sample coverage counterexample](av1-mixed-chroma-holdout.md).
