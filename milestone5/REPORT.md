# Milestone 5 media checkpoint

The pinned V2 plan_launch differential passed all 576 sample combinations. The matrix varies codec, available bytes, geometry, depth and pressure including OOM. PSI in this matrix is simulated. The local 8 GiB cgroup lacks memory.pressure, so actual trials use conservative plans. Tick CPU includes cgroup reads and parsing on the calling thread, excluding fd advice, scheduling and FFmpeg. See raw.json for all 3,000 observations and stream metadata.

|FFmpeg n8.1.3 synthetic clip|Through encode ms|Including output probe and gallery ms|Tick CPU p99 ms|
|---|---:|---:|---:|
|AVC|642|980|0.344|
|HEVC|3535|4303|0.291|
|SVT AV1|3091|3604|0.218|

One run each with concurrent test activity. Six seconds of generated 640×360 test pattern and silence, four seconds selected, explicit crop, scale to 240p, PNG overlay, timed subtitle, AAC and a JPEG contact sheet. Assertions cover streams, geometry, duration and nonempty thumbnail. No external media. The Rust process monitor also terminated and reaped a timed-out child. Use a private workspace per job. The runner assumes trusted executable search paths.

This checkpoint covers a subset of studio. Automatic crop voting, content-based skip, all V2 presets, complex edits, split delivery, OCR, STT, hot-stage copying, adaptive quality and visual equivalence are open. The hot-stage gate and overlap predicate alone do not prove integration. The debug runner accepts synthetic job directories only. No throughput claim on Railway.

Run from the repository with pinned FFmpeg and ffprobe on PATH.

```sh
./milestone2/oracle.sh ../milestone5/plans.py
CARGO_TARGET_DIR="$PWD/milestone2/target" cargo build --manifest-path v3/Cargo.toml --locked --bin media
python milestone5/bench.py
v3/gate.sh v3 tests/test_ram_budget_and_governor.py tests/test_bundle3_ffmpeg_media_studio.py tests/test_milestone3_studio.py tests/test_autocrop_streaming_votes.py tests/test_gallery_single_screenshot.py
```

Gate passed with 10 Rust tests, 241 V2 tests, strict Clippy, formatting, Ruff and dashboard checks.
