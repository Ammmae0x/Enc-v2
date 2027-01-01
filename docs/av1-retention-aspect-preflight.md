# Retention preflight: explain missing original aspect proof

The report-only original-display trial deliberately requires an explicit square-pixel declaration on the selected original stream. It must not assume that coded dimensions prove the source display geometry.

![Preflight path: native probe rejects missing aspect metadata before stage allocation](assets/av1-retention-aspect-preflight.svg)

Two independent public silent NASA assets exposed this distinction:

| Official source | Native geometry and clocks | Aspect metadata | Color metadata | Outcome |
|---|---|---|---|---|
| [Roman SCIPA Hyperwall Time-lapse, HD version](https://science.nasa.gov/svs/roman-scipa-hyperwall-time-lapse/) | H.264 8-bit 1920×1080, progressive, 30/1, 1/30000 | SAR and DAR absent | Explicit TV/BT.709 | Exact original profile rejected. An offline stage prepared for investigation also had no SAR; no candidate encode or quality score. |
| [Disappearing Ice, silent no-overlay version](https://science.nasa.gov/svs/disappearing-ice-101/) | H.264 8-bit 1920×1080, progressive, 30/1, 1/30 | SAR absent | Color tags absent | Preflight excluded; no candidate encode or quality score. |

Roman source SHA-256 `ead311575e157e6e6f0d789a94cab400a58138e30b0c97b2c6431df89a420b5c`, ice source SHA-256 `afd93d372ce819b1edfd4ebaa513c4421b904634379ab00d589e919a73de5d90`. Both had **only video streams**. Credit NASA Goddard Space Flight Center; Roman videographers Sophia Roberts and Scott Wiessinger; ice visualizer Cindy Starr, underlying AMSR2 data courtesy of JAXA.

The existing generic error did not distinguish a missing aspect declaration from a non-square source. The command now displays fixed, sanitized explanations for these two cases. Other rejection causes remain generic. It never includes source metadata strings, URLs or paths, never guesses SAR, never narrows the admission requirements, and still releases the optional media slot and removes scratch files before returning. A rejected original allocates no FFV1 stage. No runtime encoder selection or settings change.
