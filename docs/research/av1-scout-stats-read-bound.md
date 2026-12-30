# Bounded AV1 scout stats reads

![Measured growth-race allocation comparison](av1-scout-stats-read-bound.svg)

## Failure mode and change

The report-only paired PSNR and full VMAF scouts previously checked the size of their local stats file and then called `Path.read_text()`. Their parsers already rejected an oversized string, but if a file had grown after the size observation, the unbounded read and UTF-8 decode had already allocated the full payload. This is a controlled fault-injection case, not an observed Railway crash.

The implementation retains the fast oversized `stat` rejection and uses the existing `read_size_limited_file` helper with the observed size hint. The read itself is limited to the evidence cap plus one byte. A returned extra byte rejects before decoding. Valid exact-cap UTF-8 is accepted, invalid UTF-8 is rejected, and the existing file_io cancellation/cleanup and quality decisions remain unchanged. Both evidence sources use the same bounded reader (64 KiB PSNR, 1 MiB full metrics); no codec, frame count, quality threshold, preset, production setting, queue or deployment change.

## Local measured fault injection

`tracemalloc` around the old and new read paths, independently, using a 16 MiB file on tmpfs and a controlled stale one-byte stat observation. The old read returns the full text (the existing parser subsequently rejects); the replacement rejects without returning the text. These values are Python traced allocations during the reader, **not** FFmpeg RSS or Railway cgroup memory.

| Evidence cap | Prior peak bytes | New peak bytes | Prior result | New result |
|---|---:|---:|---|---|
| 65,536 B PSNR | 33,560,290 | 135,925 | Returned 16,777,216 chars before parser | Rejected |
| 1,048,576 B full metrics | 33,560,146 | 2,101,989 | Returned 16,777,216 chars before parser | Rejected |

Peak traced allocation declined approximately 99.6% and 93.7% in this fault test, including the helper's bounded two-read concatenation. This does not represent ordinary successful preview memory savings. The reused helper reads at most the limit plus one byte; regression tests witness actual read lengths using a real file and a stale size observation, exactly sized multi-byte UTF-8, invalid text, and both shared and full scout entrypoints. The shared temporary directory is cleaned on rejection; a failed full reference read does not start the candidate metric capture or issue a quality decision.
