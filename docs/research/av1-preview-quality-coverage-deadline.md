# AV1 quality-first preview: distinguish encoded samples and full coverage

![Measured preview time and completion](av1-preview-quality-coverage-deadline.svg)

The same exact code path and pinned FFmpeg/SVT tool commands were run on two controlled 48s neutral H.264 BT.709 720p60 sources; the only lab override selects P2/Q32.5. Local mocked memory/semaphore adapters are not production Railway verification. Existing 540s total and 120s candidate bounds were unchanged. See the [cross-source sample study](av1-native720-gradient60-q26-q32-5-cross-source.md).

| Source | Outcome | Seconds | AV1 encode | Full metrics completed | Full quality coverage |
|---|---|---:|---:|---:|---|
| A · spiral/grid/noise | inconclusive: `preview_deadline` | 540.008 | 304.160 | 147.658 | 2/3 pass; 0 rejected; 1 not completed |
| B · linear/grid/noise | rejected: `local_original_detail` | 324.823 | 146.147 | 135.532 | 1/3 pass; 1 rejected; 1 not completed |

Source A encoded all three samples at the exact previous manually verified byte sizes, but the third sample full metric process was canceled by the total deadline. Source B completed one passing sample then correctly rejected the early window for original-domain chroma, secondary-model weak frame93, and positive banding delta. Neither aggregate size nor a completed encode alone establishes complete quality evidence.

The report now surfaces this coverage with explicit passed, rejected and not-completed counts. The codec selection, bounds, metrics, and actual encode workflow are untouched. Source A shows `2/3 passed; 0 rejected; 1 not completed`; B shows `1/3 passed; 1 rejected; 1 not completed`.

[Exact lab event and result evidence](av1-preview-quality-coverage-deadline.json).
