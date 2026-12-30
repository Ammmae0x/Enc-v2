# Keep adaptive AV1 preview evidence tied to a single local source

![Controlled source mutation regression before and after](../images/av1-preview-source-identity.svg)

An adaptive preview reads the source profile, packet evidence, sample
windows, encoders and metric graphs. Native direct seek intentionally
reads the original file across multiple operations and therefore
cannot assume that a source path remains unchanged throughout the
preview. Even staged sample comparisons should not claim evidence
for a file replaced since its initial profile.

In a controlled local harness we used a real disposable file and
simulated aligned media-tool results. Five mutations were performed
between operations. Before the fix, every case returned an apparent
definite rejection with one measurement row. The actual harness outputs
are:

| Mutation | Before | After |
|---|---|---|
| same-size overwrite after reference encode | rejected / local_psnr, 1 row | inconclusive / source_changed, 0 rows |
| overwrite during paired scout | rejected / local_psnr, 1 row | inconclusive / source_changed, 0 rows |
| overwrite during full metric evaluation | rejected / local_full_quality, 1 row | inconclusive / source_changed, 0 rows |
| replace inode with same bytes | rejected / local_psnr, 1 row | inconclusive / source_changed, 0 rows |
| source disappears | rejected / local_psnr, 1 row | inconclusive / source_changed, 0 rows |
| stable file | rejected / local_psnr, 1 row | unchanged |

This is a reproducible race witness, not an observed Railway incident
or an actual codec benchmark; media tools were stubbed deliberately
so that the changing file cannot conceal the evidence-handling bug.

Capture a lightweight identity before source profiling: device, inode,
file size, nanosecond modification and change timestamps. Recheck after
waiting for the media tool, before each window and after operations
that produce evidence. Discard all accumulated rows if the identity
differs or the file disappears. The source itself is never modified.
No whole-file hash, extra decode, extra probe process, production codec
admission, memory floor, deadline, or active preset change.

The identity witness detects ordinary replacement and mutation; it
does not claim cryptographic immutability. Stable sources retain the
same quality decisions. Existing cleanup and deadline behavior remain.
