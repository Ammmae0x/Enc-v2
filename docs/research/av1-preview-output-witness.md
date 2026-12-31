# AV1 preview — validate output witnesses before size/speed decisions

![Controlled preview decisions before and after](av1-preview-output-witness.svg)

A measured comparison needs a qualified reference and candidate before comparing bytes or wall time. The report-only adaptive preview previously checked reference dimensions/PTS before launching AV1, but not reference codec/precision/raw metadata. Candidate geometry was not validated before early size/speed rejection. A malformed output could therefore generate misleading measured "sample_size" evidence; an invalid reference could also allocate an unnecessary candidate encoder.

The preview now verifies expected shape, codec (HEVC reference, AV1 candidate), 10-bit output precision, selected raw metadata consistency, PTS alignment and measured portrait SAR before any size/speed decisions. Existing verified-stage checks remain in force. The source sample's selected metadata must also agree before allocating the reference. Unqualified output reports inconclusive sample alignment, without adding a size/speed finding.

## Controlled actual-pipeline evidence

Execute the real preview function with synthetic local files and controlled subprocess/witness callbacks: four mismatches at each output (codec, precision, geometry, raw dimensions). Seven invalid cases previously reported size rejection; after the fix all eight are inconclusive with zero size/speed evidence rows. Among four invalid reference cases, three previously allocated a candidate, now zero. Valid larger candidate still reports sample-size rejection. All scratch workspaces cleaned. New hosted async tests cover all eight cases; isolated direct extraction of the actual function reproduced the before/after decisions.

No measured quality gate has changed, no successful result is promoted to admission, no production codec or setting changes. This is a controlled pipeline regression, not an observed Railway failure.
