# Native 720p60 QPC follow-up against effective x265 CRF26

![Measured full 60 FPS local-fidelity counterexample](../images/av1-native720p60-qpc-followup.svg)

On the 12-second neutral native H.264 8-bit 1280×720 60 FPS mixed
contrast source, test QP-scale-compression strength 2/3 to see whether
lower CRF recovers quality near x265 size. Source SHA-256
`986f6d2fd2dfdc6c6ef47f687fe0d87d9658dbd1f75230c6d334c5f200c25266`;
same filter, GOP240, SVT tune4 P9, effective x265 CRF26 LA14,
2 CPU affinity. All 720 decoded timestamps match for each full encode.

The repeated x265 reference has the same packet signature
`23ff01a886d5e99cf2c504ea6719dce6bde2d0bd464f487b969df8071156ef08`,
bytes and quality as previous tests, but new elapsed time 32.791s versus
the previous ~22s; compare time within the same run only, not as an
estimate of Railway throughput.

| Recipe | Seconds | Peak RSS KiB | Video-only bytes | Mean VMAF | Mean Cr PSNR | Weak frames |
|---|---:|---:|---:|---:|---:|---:|
| x265 CRF26 | 32.791 | 365772 | 3527446 | 93.267099 | 40.293226 | reference |
| P9 Q40 QPC2 | 19.019 | 258892 | 3787046 | 93.123153 | 38.745381 | 112/720 |
| P9 Q39 QPC3 | 18.268 | 259148 | 4078669 | 93.298777 | 39.191246 | 74/720 |
| P9 Q40 QPC3 | 18.269 | 258784 | 3543570 | 92.889187 | 38.523608 | 122/720 |

Every candidate has 12/12 negative one-second Cr windows, worst deltas
−2.017, −1.625 and −2.319 dB respectively. The closest-size Q40 QPC3
is +0.46% bytes and still has 122 weak frames. The other candidates
increase output 7.36–15.63%. **Reject all** despite local speed and
peak RSS improvements. No production source qualification, filter,
memory floor or preset changes.
