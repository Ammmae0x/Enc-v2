# Adaptive AV1 report: exact size and early fidelity evidence

![Actual formatter excerpts before and after](av1-preview-report-details.svg)

This is a **report-only presentation change**. The existing decision, encoder proposal, gates, memory budget, queue and production preset are unchanged. The shared PSNR scout can reject before the expensive independent full-quality metrics, but the old Telegram report only printed a generic fidelity rejection. It also rounded size deltas to one decimal place and omitted the first discarded candidate's bytes.

The formatter now displays:

- exact reference/candidate bytes, signed byte difference, and the percentage to two decimals;
- the discarded first candidate's size and signed difference if a bounded size retry ran;
- measured finite Y/Cb/Cr worst shared-scout PSNR deltas **only when full-quality results are absent**, labelled not full fidelity. Missing or malformed values are omitted; complete full results retain their existing five-metric display without duplicate scout lines.

## Actual neutral report verification

Ran the old/new formatter on the exact same report objects captured from earlier local experiments, not fabricated screenshots or private video:

| Input | Original decision | New visible evidence |
|---|---|---|
| [720×1280 repeated motion](av1-portrait720-distinct-crf.md) | `local_psnr` | 200,617→154,490 bytes; Y/Cb/Cr +0.475/+0.688/−0.178 dB, early scout only |
| [30-minute repeated montage](av1-evidence-map.md) | `sample_size` | Discarded candidate +2,612 B; retry 29,931→29,948 B, **+17 B**, +0.06% |
| [600s 720×1280 distinct](av1-portrait720-distinct-crf.md) | `full_sample_evidence`, report only | Full metric entries preserved, exact bytes now visible, no duplicated shared-scout result |

Actual output lengths old→new: motion 478→604 characters, montage 529→575, full distinct 1,062→1,153; all below the Telegram message limit. Tests also cover a one-byte loss that rounds to +0.00%, quick-only positive shared scout, five invalid delta values and no duplicate full-quality report. No source paths, raw errors or personal data are displayed.
