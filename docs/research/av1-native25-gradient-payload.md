# Native 720p25 AV1: lower CRF does not guarantee gradient fidelity

![Measured gradient and container-payload tradeoffs](av1-native25-gradient-payload.svg)

**Report only.** The running bot's sanitized launch options at 08:53 UTC
on Jan 2 were x265 fast, Q26, frame-threads=1, lookahead=14, pools=2,
filter threads=2, Lanczos cap720 then hqdn3d=1.2:1.2:4:4, 10-bit 4:2:0,
GOP100. The experiments use that video-only reference, not the active
video or any private source URL. Both fixtures are newly authored silent
SDR 1280×720 H.2648 25fps synthetic inputs. No footage was downloaded.

The exact pinned FFmpeg build was verified against the Dockerfile archive
SHA-256 `3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da`.
Each clip and output has 100 decoded frames at the same integer-25 cadence,
BT.709 limited-range color and equal 720p geometry. All frames are measured
with both pinned VMAF models, SSIM and Y/Cb/Cr PSNR, on both the common
filtered input and the scaled original. Original-scale FR CAMBI and raw
relative CAMBI (including peak) must also pass. Separate MKV file and
video packet sizes are measured. This is not a full-video or 1 GB cgroup
test; local two-logical-CPU affinity is not Railway; concurrent
exploratory work means elapsed times are recorded but not used to claim speed.

## Gradient

Reference: **29,998 B file / 26,220 B packets**.
Baseline P9 Q38 T4 follows the generic 25fps preview; P2 Q35 H2 T1 QPC3
TF-strength 0 is a cross-cadence research hypothesis only. Q32/Q30 are
post-measurement refinements, not independent holdouts.

| Trial | File bytes | Video packet bytes | Filtered Δ PSNR-Y dB | Filtered VMAF-v0 Δ | V1 weak frames filtered/original | Original raw CAMBI peak Δ | Result |
|---|---:|---:|---:|---:|---:|---:|---|
| P9 Q38 | 19,348 | 18,121 | −4.369 | −0.125 | 2/3 | −2.111379 | Reject |
| P2 Q35 | 14,494 | 13,256 | −0.314 | −0.343 | 2/2 | +0.581430 | Reject |
| P2 Q32 | 17,190 | 15,950 | +0.332 | −0.307 | 1/3 | +0.751181 | Reject |
| P2 Q30 | 19,639 | 18,395 | +0.794 | −0.354 | 0/2 | +1.100021 | Reject |

All four reduce file and packet bytes; **0/4 meet both fidelity gates**.
Lowering Q35→Q30 improves filtered Y PSNR by 1.1075 dB and removes
filtered VMAF-v1 weak frames, but raw CAMBI peak increases further and
the original still loses chroma/detail. FR CAMBI alone clips to zero
here and would hide the raw peak deterioration. Lower CRF is not a
universal remedy; do not activate the P2 recipe for native25 gradients.

## Container-size witness

The independent noise fixture is used for a post-hoc Q43 P9 trial.
The x265 MKV is 10,030 B, of which 6,349 B are video packets.
The AV1 MKV is 10,024 B, of which 8,787 B are video packets.
The file is smaller by just **6 B**, but actual video payload is
**2,438 B greater (+38.4%)**. Container overhead differs. The full
quality gate rejects the candidate independently (negative local SSIM
and Y PSNR windows, worse original banding). This is a size-boundary
example, **not** a demonstrated false positive of the complete preview
or a live encoding defect. Check packet as well as container sizes
when drawing compression conclusions, particularly on short low-bitrate
samples.

## Reproduction and limits

```sh
python docs/research/research_av1_native25_gradient.py \
  --ffmpeg-dir /path/to/checksum-verified-ffmpeg/bin \
  --output /path/to/new/empty/results
```

[Measured per-frame metric rows, commands, byte counts, and original decisions](av1-native25-gradient-payload.json)
are replayed offline by `tests/test_av1_native25_gradient_payload_report.py`.
No production setting, source policy, encoder selection, or deployment
was changed. Synthetic negative results demonstrate failure modes, not
subjective quality across real media, 60fps, HDR, or multi-hour content.

## Follow-up: bounded video-packet gate for quality-first preview

![Independent file, quality, and video payload gates](av1-native25-packet-witness.svg)

The optional quality-first adaptive preview now requires complete video-packet
evidence **after** the existing file-size and full-fidelity gates pass. The
reference and candidate each use single-threaded, local-only
`ffprobe -show_packets -show_entries packet=size`, 128 KiB output cap,
12 s timeout and the existing 320 MiB probe headroom floor. Each pair is
checked against the already-proven 4-second decoded sample and unchanged
source/reference/candidate identity. Incomplete counts, invalid sizes,
memory denial, or changed samples cannot produce quality-and-size evidence.
A larger payload rejects the report even if the container is smaller; the
successful file-size and fidelity results are still reported separately.
No production selection, quick preview behavior, or preset is changed.

The exact noise fixture was regenerated and both packet probes executed
with the pinned binary and the new parser. The original MKV and payload
counts reproduced exactly. Each real demux-only probe took 0.051 s and
peaked at 30,868 / 30,924 KiB process RSS, respectively; its output was
4,627 / 4,604 B. The local harness substituted only the memory admission
runner, so these are not Railway or full-container memory results.
The original fixture still fails fidelity independently; the controlled
orchestration regression supplies a fidelity pass to exercise the new
size rejection independently, not a claim of an actual full-gate false pass.

[Exact measured packet arrays](av1-native25-packet-witness.json) are replayed
offline, plus negative parser tests and source/candidate-identity tests.
