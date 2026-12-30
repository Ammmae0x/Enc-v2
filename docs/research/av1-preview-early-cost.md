# Stop unprofitable adaptive AV1 previews early

![Measured original versus early-stop AV1 probe cost](../images/av1-preview-early-cost.svg)

For a report-only candidate, the projected net saving is the **minimum**
observed per-window encoding-time saving per second, multiplied by source
duration, minus the wall time already spent on preview work. More windows
can never increase that minimum, and elapsed cost never decreases.
Therefore once the projection is nonpositive, the later positive-net
gate has become impossible under the existing model. Stop before running
additional encodes or quality metrics, including the current PSNR scout
when the preceding evidence is already sufficient.

## Measured before/after

Pinned FFmpeg 8.1/SVT 4.3, two CPU affinity, local 20.208-second neutral
HEVC10 clip remuxed from the verified 45-second neutral fixture
`07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c`.
Same first sample offset 3s; output bytes identical (x265 884351,
AV1 816147). Real extraction, encoding, frame witnesses and (when reached)
PSNR were executed; the harness supplied known source metadata and
simulated 512 MiB headroom/preflight. No production media.

| Route | Wall time | Sample windows evaluated | Decision |
| --- | ---: | ---: | --- |
| Prior preview | 38.564s | 2 | Rejected: local PSNR |
| Early net gate | 16.326s | 1 | Rejected: unprofitable preview |

The new first sample took 7.282s x265 versus 4.121s AV1. Conservative
gross saving was approximately 15.97s, below 16.33s already spent;
the projected net bound was −0.360s. Consequently no second sample or
first-window PSNR was necessary to establish **non-admission** by the
existing cost model. The observed total reduction is 57.7%.

This does not prove which codec will be faster for every long source;
it only avoids wasted work when the preview's own positive-net criterion
cannot be met. Existing quality, size, timestamp, memory and production
admission checks are unchanged.

See also: [bounded packet-guided sample ordering and measured two-hour fixture](av1-packet-guided-preview.md).

Optional deeper verification: [full sampled fidelity preview, bounded all-frame metrics](av1-full-sample-fidelity.md).
