# AV1 optional retry — contradictory source evidence

![Controlled small-cgroup retry decision](av1-optional-retry-source-scope.svg)

The optional full-length AV1 quality retry uses a measured allocation floor before launching another encoder. When the source's flattened profile matched P9/CRF38 H264 1080p30, the previous code admitted a retry at 600 MiB free (512 MiB measured floor), even when explicit selected raw metadata contradicted dimensions, codec, precision or cadence. A measured allocation floor is not evidence for those mismatched inputs.

In a verified small cgroup (≤1 GiB), explicit contradiction now skips the **optional retry**, retaining the already validated artifact. Source geometry/codec/pixel format/raw bit depth, attached picture, nominal rate greater than 30, and positive average rate outside 23.9–30 are checked. Missing/unknown raw metadata remains compatible. No change to foreground admission, configured quality/codec, or larger-cgroup behavior.

## Evidence

Controlled actual recognizer fixture: seven mismatched selected-stream cases, 600 MiB available, 512 MiB foreground floor. All seven previously returned a launch command; all seven now skip optional retry with a fixed diagnostic. Two matching/missing controls retain the command. Regression also verifies explicit auto/non-auto behavior and larger-cgroup compatibility. Six isolated local unittest methods passed and hosted CI exercises the full suite.

This is a controlled admission regression, **not a claim that the production service experienced an OOM or that any given raw metadata corruption is common**. The correct safety action is to leave the already-validated artifact intact.
