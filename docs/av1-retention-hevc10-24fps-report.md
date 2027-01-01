# Native HEVC 10-bit 24fps original-display retention (report only)

![Two actual decoded synthetic source stills and measured retention metrics](assets/av1-retention-hevc10-24fps-report.svg)

This explicit extension is scoped to 1920x1080 HEVC 10-bit 4:2:0, 24fps, square pixels and verified display color. It does not admit HEVC10 to normal AV1 encoding, modify presets, or perform an encode selection. 25/30 fps H.264 8-bit remains the default source family and all original defaults remain unchanged.

```text
/crftest retention --offset 4 --fps 24 --source-profile hevc10 --reference q26-la14 --metric-workers 1
```

The source-profile/cadence combination is explicit; it cannot be silently inferred or replaced. The exact native 10-bit FFV1 stage and unfiltered raw-frame witness use 6,220,800 bytes per frame rather than the 8-bit 3,110,400-byte witness. All 96 source/stage hashes, normalized PTS, input/output geometry, BT.709 color, dual VMAF, local SSIM/PSNR, weak-frame and full-reference CAMBI checks must agree. Stage budget (160 MiB), fresh 768 MiB optional admission floor, 210 s total deadline and per-tool deadlines remain unchanged; truncated stage/hash, mismatched source or format, insufficient memory or incomplete quality measurement fail closed.

## Measured local proof

Two independently generated, silent 1080p24 synthetic moving-card fixtures were encoded to HEVC10 (8-bit synthetic artwork converted into 10-bit YUV; not camera-native HDR evidence). Both have 288 decoded frames. A 4–8 s 96-frame window was compared to the fixed x265 Q26/LA14/pools2/filter2/GOP96 reference observed on Railway at 07:53:24 UTC, January 1, 2027. AV1 P4 Q43.75 encoded at 900p, the reference at 720p, both compared against the original 1080p display, one metric worker. The isolated proof first checked the native source path; the actual patched runner then repeated fixture B with the strict profile option and real formatter.

| Sample | x265 bytes | AV1 bytes | Savings | Mean VMAF v0/v1 | Encode seconds x265/AV1 | Peak child KiB AV1/metric |
|---|---:|---:|---:|---:|---:|---:|
| A, isolated proof | 139,346 | 113,079 | 18.85% | +10.546 / +12.866 | 14.618 / 32.043 | 406,908 / 373,172 |
| B, independent isolated proof | 91,537 | 38,424 | 58.02% | +5.146 / +5.706 | 6.327 / 18.807 | 415,604 / 348,796 |
| B, patched runner | 91,537 | 38,424 | 58.02% | +5.146 / +5.706 | 9.958 / 17.713 | 415,416 / 363,492 |

All three samples had zero weak frames under both VMAF models, no negative local metric cells, and passing full-reference CAMBI. The independent patched repeat matched fixture B's decoded original-frame witness, exact byte counts and aggregate quality deltas; encoded source container file hashes differ. Local FFmpeg child maximum RSS is not aggregate Railway memory. The stage preserves native decoded pixels, not an unsupported color conversion. These short synthetic windows do not qualify a full video, other content families, or automatic production AV1. The actual live reference in Railway remained x265 during these experiments.

Exact decoded source witness SHA-256:
- A: `11f5702e08db1feb3c384ce4a14824b62681728eecff513338ca637439988698`
- B: `3738a97802048470c21114f5a9c386b1b6a940c84d61a3e3eed1feb4b71deb40`

[Raw measured results](av1-retention-hevc10-24fps-report-proof.json).
