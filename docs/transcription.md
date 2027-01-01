# Experimental offline English transcription

The standalone CLI creates timestamped SRT and plain TXT sidecars for authorized
local audio or video files. It never changes the video, overwrites an existing
sidecar, sends media anywhere, or downloads a model at runtime.

## Docker Auto-Sub (opt-in)

The Docker image provisions Faster-Whisper 1.2.1, CTranslate2 4.6.0 and the
English-only base.en model at build time with pinned revision and file checksums.
The bot's Auto-Sub mode remains **Off** by default. When the runtime has sufficient
memory, Settings → Media OS → Studio Auto Sub Mode → **Soft** adds an English
subtitle track (SRT inside MKV, mov_text inside MP4); it does not burn text into
the picture. The bot uses the accurate profile and 512 MiB worker cap by default,
with a separate preflight headroom reserve and runtime memory supervision.
For a single pending job, Queue → Configure → Auto-Sub profile → **Low RAM (Tiny.en)**
selects the separately pinned Tiny English model. Set Auto-Sub to Soft or Hard
as usual. The Low RAM worker cap is at most 416 MiB (a smaller configured cap
still wins); the same 128 MiB headroom reserve and memory supervision apply.
If the usual preflight still reports insufficient headroom after its normal
retry, this explicit profile can retry once with a **stricter 384 MiB worker
cap**. Admission then requires 512 MiB of raw headroom; the worker uses the
exact passing cap. An operator's smaller cap is never increased.

For a confirmed source of at most 30 seconds, with a cap of at least 384 MiB,
this CT Tiny.en profile can select the balanced decoding plan after a fresh
preflight. Longer sources, uncertain duration, smaller caps, and other model
profiles retain the accurate plan. This is an evidence-limited short-clip
optimization, not a claim of equivalent accuracy on all speech.
The standard Base model and global mode remain unchanged; missing Tiny model
files or inadequate headroom skip transcription, never silently use Base.
Tiny can be less accurate on difficult speech; it is not a guaranteed fit on 1 GB.
A successful build alone is not a production inference or RAM guarantee.
Test with authorized neutral speech before enabling it for ongoing jobs.

The opt-in hook logs a bounded `[autosub] Plan status=...` and records
`auto_sub_attempt` in job decision metadata. `planned` means the command
contains the new subtitle mapping or filter, not that the encoded file
has been verified to contain subtitles. `command_unchanged` means the
helper could not modify the command (for example, explicit `-sn`);
`not_generated` means no SRT was returned (not necessarily silence).
Other statuses distinguish no audio, unverified audio metadata, ineligible
commands, hard-sub stream-copy, and hook errors. Off mode does not record
an attempt or start a model or media probe; it now records a bounded effective
policy (mode and job/global/default origin). The history and selected-result
timeline display this policy separately from attempt status and output metadata.
Historical records lacking evidence remain unlabelled rather than inferred Off.
Check the actual output subtitle track to confirm a Soft result.

![Auto-Sub policy, attempt, and delivered-tag evidence](assets/autosub-delivery-evidence.svg)

A neutral local mux-only test using the existing SoftSub mapping function and
FFmpeg 8.1.3 verified an English labelled SubRip track in MKV and mov_text
track in MP4; extracting the cue reproduced its exact text and 0.5–2 s
timestamps, and all 72 decoded video-frame hashes matched the original in
both containers. This isolates mux/metadata behavior from speech recognition:
it does not verify an STT model's inference, real delivered media, or Railway
memory headroom. No global, job, or encoder defaults are changed.
For a planned Soft result, delivery also records `output_tag_status` from the
already available output profile or exact-identity cached profile, without an
extra FFprobe. `matching_track_present` confirms the expected English text
subtitle tag and codec are present; `tag_absent`, `tag_mismatch`, `ambiguous`,
and `unverified` distinguish other outcomes. This checks metadata only, not
the origin, wording or timing of cues, and never blocks delivery.

For a separately selected **Ultra Low RAM (native Tiny.en)** job, the
image provides a pinned whisper.cpp build with a quantized English Tiny
model and Silero VAD. This profile uses two inference threads, a maximum
256 MiB worker cap (or a smaller configured cap), and the unchanged
128 MiB reserve. The model and executables are local; missing files or
insufficient headroom skip transcription. It never changes the standard
or existing Low RAM backend. Explicit Soft jobs use the early stage,
before optional video analysis. This is a lower-memory tradeoff, not a
guarantee of successful inference on a 1 GB deployment.

Local comparison on the same authorized neutral speech (CPU; no
production workload): the 30s fixture used 146.5 MiB native versus
304.9 MiB Faster-Whisper Tiny.en sampled process-tree RSS (5.17s vs
4.71s, both all 22 reference words). A 180s sparse sample with four
repeated utterances used 148.0 MiB native versus 321.3 MiB (81.55s vs
11.06s; two versus zero word errors on 88 reference words). The native
variant trades throughput and potentially recognition accuracy for
roughly half the process memory on these narrow fixtures. No general
accuracy or Railway capacity claim is made.

A separate neutral sparse three-hour WAV (four public-domain utterances
spread across the full 10,800s, mostly digital silence) completed the real
native inference pipeline within the 256 MiB worker cap: 148.1 MiB peak
sampled process-tree RSS, 142.01s wall time, 444 skipped silent windows,
all 88 reference words, and final cue ended at 02:59:50.490. This verifies
bounded memory and timestamp handling for this sparse fixture, not a
three-hour continuous-speech throughput estimate. A local 30s wrapper +
FFmpeg Soft mux also confirmed a selectable SubRip stream.

Opted-in bot jobs accept source durations up to four hours by default.
Set `AUTOSUB_MAX_DURATION` to a lower number of seconds if operationally
necessary. The subprocess deadline follows the CLI's bounded duration-aware
plan (e.g. 7,320s for a two-hour and 10,920s for a three-hour faster-whisper
source). These are maximum wall-time budgets, not measured runtimes; a
long source may still exceed available RAM or the deadline. Standalone CLI
default source duration remains one hour.

### Long Low RAM disk staging

Explicit Low RAM (CT Tiny.en) jobs with a verified source duration above
180 seconds now preflight disk-backed PCM staging before inference. Each
ordinary bounded window is decoded with the existing timing, audio channel,
gain and overlap rules. Exact digital silence is represented without a
PCM file; nonzero windows are written to a private directory. The CT model
is imported/loaded only after decoding has finished, avoiding simultaneous
decoder and model residency. Each staged window is read and removed before
inference. The normal cap, 128 MiB memory reserve, accuracy profile and
duration-aware timeout remain intact. This trades temporary disk and a
separate decoding pass for resource isolation; it is not inherently faster.

The bot uses an owned private directory on the source filesystem and
requires at least 2 GiB free beyond the computed worst-case staging budget
(or a higher configured DISK_MIN_FREE_GB). The CLI accepts explicit
`--staged-pcm` with a minimum 256 MiB standalone disk reserve; RAM-backed
or unverifiable filesystems are rejected. Free space is rechecked before
each nonzero write. A successful flush and fsync are required before
loading the model; a delayed-allocation failure (such as disk full) stops
Auto-Sub without starting inference. Only cache advice is best effort,
not a guarantee of RAM reclamation. Fixed PCM staging diagnostics identify
disk headroom, unverified disk-backed workspace, I/O failure, or unexpected
window data without exposing private paths. Failure skips Auto-Sub and retains the usual encode path;
the temporary staging workspace is removed on normal exit or supervised
worker failure.

Local pinned CT Tiny.en INT8 accurate tests with a 384 MiB process-tree cap,
on a verified ext filesystem with the standalone 256 MiB disk reserve:

| Fixture | Staged wall | Sampled tree peak | PCM written | Comparison |
| --- | --- | --- | --- | --- |
| 180s dense neutral speech | 32.61s | 369.2 MiB | 7,104,000 bytes | SRT/TXT byte-identical to unstaged cap 384 |
| 10,800s sparse neutral speech | 83.42s | 323.8 MiB | 5,568,000 bytes | SRT/TXT byte-identical to unstaged cap 416 |

The three-hour recording contains four short public-domain utterances
separated by silence (444 skipped windows); it is not a continuous-speech
benchmark. An earlier unstaged 384 MiB attempt exceeded the worker budget,
but that does not establish failure on every unstaged run. The dense
180s test was a single local run; neither result establishes total Railway
container memory, throughput, or model accuracy across arbitrary speech.

### Memory-related skips

For explicitly selected Low RAM or Ultra Low RAM + Soft jobs, transcription
is attempted after source validation and before optional video analysis. A staged subtitle is
reused during the normal encode; other modes retain their existing stage.
This reduces overlap with video probes. The explicit low-memory early stage
also defers new background lookahead and drains only separable in-flight
lookahead, preserving completed ready caches and the foreground job. It does
not guarantee enough memory.

- `Insufficient container memory headroom`: the preflight did not find room
  for the worker cap and reserve. The default caps require 640 MiB (Base),
  544 MiB (Low RAM), or 384 MiB (Ultra Low RAM) of available headroom,
  not just that much total RAM. The Low RAM-specific stricter-cap retry
  requires 512 MiB; the 128 MiB reserve is unchanged.
- `Transcription stopped to preserve container memory headroom`: the
  preflight was satisfied, but the runtime supervisor stopped inference
  when available memory dropped. This is not evidence of a successful
  transcription or a container OOM. The diagnostic includes raw headroom,
  sampled worker-tree RSS, and available anonymous/file cache counters.
- `Offline transcription worker failed` can identify probe, audio decoding,
  or native inference timeout/nonzero exit with elapsed time and peak tree
  RSS; raw media/command text is not forwarded by the worker diagnostic.
- If transcription is skipped or interrupted, the normal encode can proceed
  without generated subtitles. A successful encode/upload alone does not
  establish that Auto-Sub succeeded; verify the output subtitle stream.

On a shared 1 GB container, even an early Tiny.en attempt may exhaust the
available budget. Leave the reserve and watchdog intact and provision more
memory if repeatable inference is required.

### Local CT Tiny.en short-clip audit

Pinned Faster-Whisper 1.2.1 / CTranslate2 4.6.0, INT8, single-threaded,
worker cap 384 MiB with the same supervisor and reserve. Two small sets of
four natural utterances each were selected at row indices 0, 5, 10 and 15
from the clean and other splits of the
[LibriSpeech dummy subset](https://huggingface.co/datasets/sanchit-gandhi/librispeech_asr_dummy),
originating from [LibriSpeech](https://openslr.org/12) (CC BY 4.0). The
utterances were concatenated with one second of silence per clip. WER uses
lowercase word tokens with punctuation removed. These are single local
runs on two speakers, not a general accuracy or Railway benchmark.

| Source | Accurate wall / sampled tree peak | Balanced wall / sampled tree peak | Reference words / errors (accurate → balanced) |
| --- | --- | --- | --- |
| 25.14s clean | 8.36s / 331.2 MiB | 4.56s / 318.5 MiB | 69 / 3 → 3 |
| 25.94s other | 7.74s / 323.0 MiB | 3.64s / 313.1 MiB | 78 / 6 → 5 |
| 30s neutral speech | 6.06s / 307.1 MiB | 4.86s / 311.3 MiB | 22 / 0 → 0 |

A 180s synthetic dense speech fixture passed the accurate plan at 368.5
MiB sampled tree peak (44.7s local wall) but the balanced plan hit the
384 MiB worker threshold. A separate dense 600s loop of the two natural
speaker sets passed the accurate plan, 366.7 MiB sampled tree peak,
98.38s local wall, 147 cues, last cue ended at 00:09:59.980. Repetition does
not establish general long-form accuracy or throughput on Railway. That
result and the dense balanced failure explain why the automatic balanced
path is limited to short inputs. Short-plan selection does not alter the
worker cap or container reserve.

## Setup (isolated Linux Python environment)

The tested configuration used Python 3.12 and faster-whisper 1.2.1, a local
Systran CTranslate2 `base.en` model, FFmpeg/ffprobe and psutil. This is deliberately
not a change to the bot's dependencies or Docker image.

```sh
python -m venv .venv-stt
.venv-stt/bin/python -m pip install 'faster-whisper==1.2.1' psutil
```

Provision the official English-only
[base.en model](https://huggingface.co/Systran/faster-whisper-base.en) locally
(including model.bin, tokenizer.json, vocabulary.txt and config.json).
Then, with an existing output directory:

```sh
.venv-stt/bin/python scripts/transcribe_video.py /path/to/authorized-video.mp4 \
    --model /path/to/base-en --output-dir /path/to/output \
    --memory-mib 512 --profile balanced
```

- First audio stream by default; choose a zero-based audio stream using
  `--audio-track`. English only, transcription rather than translation.
- CPU INT8, one inference thread and one worker. The default `balanced`
  profile uses 45-second core windows and beam size 3. Optionally set
  `--profile accurate` for 24-second cores and beam size 5. Each core has
  up to three seconds of context on either side; recognition operates on
  16 kHz mono PCM. No native PyAV file reader is needed.
- Word timestamps are assigned to one window according to their midpoint and
  converted to non-overlapping subtitle cues. VAD and confidence thresholds
  reduce non-speech hallucinations; they cannot guarantee perfect recognition.
  Speech around a window boundary can still be omitted or repeated if model
  timestamps disagree.
- Default maximum source duration is one hour; set `--max-duration` to
  at most 14400 seconds (four hours). Larger inputs are rejected, not
  truncated. The default wall deadline scales with duration plus 120 seconds
  (at least 900, at most 43200 wall-clock seconds); override with `--timeout` if needed.
  Subtitle cues are streamed to temporary files as they are recognized,
  not accumulated in RAM, and published only on full success. Four hours
  is the configurable source upper limit, not a four-hour real-world benchmark.
  Add `--progress` to display confirmed completed source time on stderr after
  each window (stdout remains the final machine-readable JSON summary). Staged
  PCM decoding reports `Audio preparation: ... staged` separately, only after
  each completed window including any durable disk write. It never advances the
  transcription percentage or implies caption publication. With `--progress`,
  the final JSON additionally includes `sampled_stage_memory`: per-phase peak
  sampled process-tree RSS, minimum raw container headroom (null when not
  available), and sample count. Staged runs distinguish audio preparation,
  model import/load, and recognition; non-staged inference may combine
  recognition and decoding. Samples spanning phase changes are labeled
  `transition`, and periods with no verified phase are `startup_or_unknown`.
  These are sampled observations within the **same** container budget, not
  separate memory allocations or kernel guarantees. Very short phases may
  have no samples.
  Use `--stage-memory` for the same sampled JSON without progress messages;
  explicit Low RAM and Ultra Low RAM Auto-Sub runs log bounded numeric phase
  telemetry on successful worker completion. Unavailable headroom is unknown.
  A worker memory-guard abort additionally reports its stable sampled phase
  (or transition/unknown); the same reserve and limits still apply.
  100% is only printed after both sidecars are published; without `--progress`
  the CLI remains quiet until it finishes.
- A Linux supervisor samples worker and child RSS, enforces a total deadline,
  and checks visible container memory headroom (128 MiB reserve). The memory
  check walks the process's visible cgroup v2/v1 hierarchy and uses the smallest
  finite raw remaining budget, including ancestors with other workloads; it
  does not subtract file cache. Subtree-mounted cgroup roots are accounted for.
  If previously finite container telemetry disappears during inference (or a
  Railway worker cannot establish its memory budget), the supervisor stops the
  isolated worker rather than treating memory as unlimited. It publishes
  sidecars only after successful completion. This is **not** a hard kernel
  memory guarantee. Run it separately from encoding; never enable concurrent
  transcription without measuring total container RAM.
- Fully digital-silent windows (all zero decoded PCM, including overlap
  context) bypass inference. No energy threshold is applied: quiet or noisy
  nonzero audio is still passed to the model. Native keeps its first nonempty
  decode invocation for runtime/model validation even on silence; any
  generated words on that exact-zero input are discarded. The final JSON
  reports `silent_windows_skipped`, counting only actual avoided inference
  calls. This does not change VAD behavior on ordinary audio.
- Empty speech produces empty sidecars, not fabricated captions. Results may
  contain errors, especially with background noise, accents, overlapping
  speakers, quiet speech, or non-English speech.

## Initial test evidence

Local CPU INT8 evaluation using the public-domain JFK speech fixture from
[OpenAI Whisper](https://github.com/openai/whisper/blob/main/tests/jfk.flac).
A test video used five repetitions of that same recording and a plain visual.

| Fixture | Wall time | Peak sampled process-tree RSS |
|---|---:|---:|
| 11-second spoken recording | 3.99 s | 324 MiB |
| 57.8-second test MP4 | 11.33 s | 385.3 MiB |
| 11-second muted recording | 1.73 s | 315.2 MiB |

The repeated test MP4 produced nine timed cues with three word errors over
110 reference words (2.7% WER); the muted recording produced zero cues.
A 128 MiB watchdog test stopped the worker and left no sidecars.
These are narrow local tests on one speaker and repeated words, not a general
accuracy score or a Railway production RAM measurement.

Before enabling bot Auto-Sub, verify the exact deployed Python/runtime and
model, real container headroom, longer varied authorized speech fixtures,
cancellation and source lifetime. Post-processing can overlap the next encode
in the staged pipeline, and the original download is cleaned up after the job.
For a 1 GiB deployment the preflight may decline transcription under memory
pressure; this is deliberate rather than an indication that the model is
missing. The standalone CLI remains useful for isolated local evaluation.


## Profile comparison (local, not Railway)

A 152.695-second fixture combined 15 different utterances from the public
[LibriSpeech validation sample](https://huggingface.co/datasets/hf-internal-testing/librispeech_asr_dummy)
(read English; one speaker, 335 reference words). The word-error metric
uses lowercased words ignoring punctuation.

| Model / profile | Word errors | WER | Peak sampled tree RSS |
|---|---:|---:|---:|
| base.en balanced | 38 | 11.34% | 400.9 MiB |
| base.en accurate | 36 | 10.75% | 399.8 MiB |
| small.en accurate (isolated 768 MiB cap) | 34 | 10.15% | 692.7 MiB |

At the normal 512 MiB setting small.en was stopped before publishing sidecars.
The isolated larger-cap measurement is **not** a recommendation to increase
the production cap: on a 1 GiB service, existing bot and encoder memory plus
the reserve can make small.en infeasible. The default remains base.en with
balanced decoding. Accurate is an opt-in tradeoff: 48.7s on this fixture
versus 32.47s balanced, for a small measured improvement on one speaker.
No profile guarantees better recognition for every recording.

The final streaming writer and accurate profile processed all 73 utterances
from that dataset in a 517.535-second (8.6-minute) local recording: 111 cues,
95 errors over 1150 reference words (8.26% WER), last cue ended at 8:37.050,
peak sampled tree RSS 396.2 MiB, 147.4 seconds elapsed. This full-run timing
was observed while another isolated comparison was running and is not an
uncontended speed benchmark. The longer fixture is still clean read speech
from one speaker, not proof of accuracy for noisy or overlapping dialogue.

## Optional native backend (whisper.cpp)

The local CLI also accepts a pre-built, trusted Linux CPU
[whisper.cpp](https://github.com/ggml-org/whisper.cpp) executable and an
English-only, quantized GGML model plus a local
[Silero VAD model](https://huggingface.co/ggml-org/whisper-vad).
No native engine or model is installed automatically.

```sh
python scripts/transcribe_video.py /path/to/authorized-video.mp4 \
    --backend whispercpp \
    --whisper-cli /path/to/whisper-cli \
    --model /path/to/ggml-small.en-q5_1.bin \
    --vad-model /path/to/ggml-silero-v6.2.0.bin \
    --profile accurate --memory-mib 512 --output-dir /path/to/output
```

This backend uses at most 30 seconds of PCM per native process
(24-second cores and up to three seconds of overlap on both sides), VAD,
CPU only, one thread by default and word-level timing. It groups words into subtitle
cues after midpoint ownership and streams them to private temporary files.
It uses the same sampled memory and deadline supervisor, with an additional
native child high-water mark check. It does not replace the default
faster-whisper backend. Model loading every window can be slower; choose
the backend according to measured accuracy and available resources.

Tested with whisper.cpp v1.9.6 (commit
`96ec4d9823e9d0211944172da35f9f29134af990`), locally compiled for CPU,
and official [small.en Q5_1 weights](https://huggingface.co/ggerganov/whisper.cpp/blob/fb5ed9369c26eaf08392504d8446da431e0fffb9/ggml-small.en-q5_1.bin)
(SHA256 `bfdff4894dcb76bbf647d56263ea2a96645423f1669176f4844a1bf8e478ad30`)
with Silero v6.2.0. The native comparison used exactly the same 152.695s,
335-word LibriSpeech recording:

| Backend | Word errors / WER | Peak sampled process-tree RSS | Wall time |
|---|---:|---:|---:|
| faster-whisper base.en accurate | 36 / 10.75% | 399.8 MiB | 48.7s |
| whisper.cpp small.en Q5_1 accurate | 28 / 8.36% | 484.7 MiB | 262.49s |

Native whole-file decoding exceeded 512 MiB and was stopped; the bounded
window implementation completed at the same cap. It generated 44 cues, last
ended at 2:31.980. A four-second muted fixture produced zero cues; an
intentional 128 MiB limit cancelled without publishing sidecars. SIGTERM
cancellation was verified using a controlled local dummy child process:
the supervisor exited and removed incomplete outputs with no live descendant.
The native default deadline scales at 2.5 times source duration plus 120
seconds (up to the 12-hour wall-clock maximum, independently of the
four-hour source cap). The separate wall deadline avoids prematurely stopping
a long, slower-than-realtime quality-first job merely because its input duration
is at the source cap. Measurements were local, with a brief
concurrent muted/cancellation test, not Railway performance or a general WER
claim. The native option reduces small-model memory substantially compared
with the previous 692.7 MiB CTranslate2 small.en measurement, but is slower
than realtime on this one-thread fixture. Keep the faster base.en path
as default, and use native as an explicit quality-first option only when
the memory and time budget allow.

### Digital-silence regression

A local 180-second WAV fixture placed the same public-domain JFK utterance
at 5s and 109s, the latter attenuated to one eighth amplitude; all other
samples were exact digital zeros. The faster-whisper base.en accurate
comparison produced byte-identical SRT and TXT (two cues, both utterances
recognized) before and after the exact-silence check. Five of eight core
windows bypassed inference. This confirms that quiet nonzero audio was not
discarded on the fixture. Baseline and candidate elapsed 7.90s and 9.77s
respectively in single local runs; no wall-time or general accuracy
improvement is claimed from that comparison. VAD already handles silence
cheaply in this backend.

The pinned whisper.cpp small.en Q5_1 backend was also tested sequentially on
that same fixture, using the same 512 MiB limit. Both versions generated
six identical cues and byte-identical SRT/TXT, preserving the quiet
utterance. The candidate bypassed five of eight inference calls;
elapsed 63.98s before versus 60.92s after, with sampled process-tree peaks
481.0 MiB and 480.9 MiB respectively. This is one local comparison with
long exact-zero gaps, not a general speedup or additional accuracy claim.

### Read-only preflight

Append `--preflight` to either local CLI command to check the chosen file,
audio track, duration, configured runtime/model files, output target and
available container memory before starting. It returns JSON with the planned
number of windows, beam size, memory cap and wall timeout, without creating
sidecars or starting a speech inference worker. For example:

```sh
.venv-stt/bin/python scripts/transcribe_video.py /path/to/authorized-video.mp4 \
    --model /path/to/base-en --output-dir /path/to/output \
    --profile accurate --memory-mib 512 --preflight
```

A successful preflight has `status: preflight_passed` and
`model_loaded: false`. It checks local prerequisites, not engine binary
compatibility or model validity, true inference memory, or availability of
an isolated encoding slot. An unknown finite container budget remains a
failure on Railway, and an insufficient budget is rejected; on an unbounded
local environment the available container memory field may be null. Actual
transcription repeats the runtime memory guard. Preflight is not
a production deployment or successful inference.

### Optional two-thread native inference

For a separate local run with two available CPUs, append
`--native-threads 2` to the whisper.cpp command. The default remains one
thread and the faster-whisper backend stays unchanged. Preflight and the final
JSON report the configured inference thread count. The model size, window
size, beam, VAD, timing and sampled-memory guard are unchanged. Two threads may
use more CPU; do not enable concurrent transcription and encoding based on
this local benchmark.

Both runs used the pinned small.en Q5_1 model, accurate profile, 512 MiB cap and
the same two-CPU affinity subset. The 180-second digital-silence/normal-and-quiet
JFK fixture above produced byte-identical SRT/TXT (six cues) on one and two
threads. Wall time was 58.00s vs 44.12s (23.9% lower), with 481.4 MiB vs
482.1 MiB sampled process-tree peak. This was one local paired run, not a
Railway deployment or a general throughput guarantee.

A second paired run used the first five utterances from the same public
LibriSpeech validation sample (64.455s, 151 reference words), with the run
order reversed. One and two threads produced 19 identical cues and
byte-identical SRT/TXT; both had 13 word errors (8.61% WER).
Wall time was 104.63s vs 74.27s (29.0% lower); sampled process-tree peaks
were 483.2 and 484.0 MiB. A deliberate 128 MiB cap with two threads stopped
with exit 1 and no published or partial sidecars. These are paired local
measurements on two narrow speech fixtures, not a claim of general accuracy
or safe concurrent work in a production container.

### Stereo channel selection and exact-cancellation recovery

The default `--audio-channel mix` retains the original mono downmix.
For a selected two-channel audio track, `--audio-channel left` or
`--audio-channel right` extracts only that channel before resampling. The
opt-in `--audio-channel recover` keeps every nonzero mixed window exactly
as decoded. Only a nonempty, entirely zero decoded window (including
overlap context) is decoded a second time from the left channel. If that
channel is nonzero it is used; truly silent windows remain silent. No
energy threshold or automatic channel switching is applied to nonzero
mixes. Explicit selection/recovery is rejected for mono, multichannel, or
unknown channel-count tracks. The final JSON includes `audio_channel`,
`input_channels`, and `recovered_windows`; preflight reports the
selected channel mode and stream channel count before inference.

A local 11-second fixture used the same public-domain JFK utterance in
both stereo channels with opposite polarity. The default Mono mix was
exactly zero over the decoded window and produced empty SRT/TXT. Both
explicit channels returned the 22 reference words in one identical
subtitle cue; the ordinary in-phase stereo control was byte-identical
before and after this change. This synthetic fault is a test of phase
cancellation rather than an estimate of how often it occurs in real
recordings. Use channel selection only for explicitly chosen local media.

The actual base.en accurate recover run produced the same SRT/TXT as both
explicit channels, 22/22 words, `recovered_windows=1`, sampled tree peak
325.0 MiB under the 512 MiB cap. In-phase stereo recovery produced the same
ordinary captions with zero recoveries; a three-second truly muted stereo
fixture produced zero cues and zero recoveries. Preflight returned the
mode and two-channel count without sidecars; a mono recover request was
rejected without files. Native uses the same bounded PCM decoder;
the native process handoff was checked with a controlled dummy executable,
not a new native model accuracy benchmark.

### Optional low-volume speech boost

For especially quiet audio, append `--quiet-boost` (off by default).
After the bounded local mono decoder/channel recovery, it measures the
absolute peak of each 16-bit PCM window. Nonempty windows below about
-24 dBFS can be amplified toward -12 dBFS, with gain capped at 32x
(approximately +30 dB). It never reduces normal-volume windows or amplifies
exact digital silence. PCM sample count, source timing and underlying file
are unchanged. The cap and target prevent clipping from the gain itself;
this is not noise removal and can amplify background noise. Use it only
when a quiet recording needs it. Preflight reports the optional setting;
the final JSON includes `boosted_windows` and `max_boost_db`.

A controlled 11-second public-domain JFK sample was attenuated by factors
of 64, 128 and 256 before running actual local base.en accurate inference.
At 64 and 128, both versions recognized all 22 reference words. At 256
(peak 100 out of 32768), the ordinary path made three omissions;
the capped boost reduced the error count to one substitution (3/22 to
1/22). Testing a larger 64x cap did not improve that substitution, so the
lower 32x cap was kept. On that fixture the boosted sampled process-tree
peak was 322.1 MiB under a 512 MiB limit. A normal-volume control produced
byte-identical SRT/TXT with and without the flag, with zero boosted windows.
The default path on the quietest sample was also byte-identical to before
the change. Three seconds of exact silence produced zero cues and zero
boosts. These are local controlled fixtures, not a general accuracy claim.

For a second local control, the first three public LibriSpeech validation
utterances (24.155s; 59 reference words) were attenuated by the same 256x
factor. Actual base.en accurate inference made 4/59 vs 3/59 errors with the
opt-in boost (6.78% vs 5.08% WER); peak sampled tree 358.0 vs 348.8 MiB,
single local runs. Both produced four cues. Preflight verified the setting
without sidecars and the native handoff was checked using a controlled
dummy executable asserting the 32x PCM gain, not a native model WER test.

Follow-up native verification used the same 24.155s, 59-reference-word
quiet LibriSpeech fixture and the pinned small.en Q5_1 model, accurate
profile, two threads on a two-CPU affinity subset and a 512 MiB cap.
Without quiet boost the actual native engine made 5/59 errors (8.47% WER),
producing 56 words; with boost it made 2/59 errors (3.39%), producing
59 words. Inference wall times were 35.39s and 34.60s, with sampled
process-tree peaks 482.5 and 482.9 MiB. This is another narrow controlled
recording, not a general accuracy or production guarantee.

### Timeline regression

The local FFmpeg regression also exercises numerical stereo PCM markers
muxed five seconds after the beginning of a 30-second silent visual track.
The exact-zero opposite-polarity mix, channel recovery, and recovery with
quiet boost are compared against known sample slices across both accurate
profile windows (0–27s and 21–30s). The recovered PCM values and sample
counts are checked byte-for-byte, including leading silence and overlap.
The test uses no model, downloaded media or external service, and protects
the existing timing behavior rather than changing subtitle timing.

### Experimental optional Vosk local backend

Vosk is an explicitly selected alternative for authorized local English
speech recordings; it does not change the default Whisper backend,
Docker image, bot settings, or queue. It reads 16 kHz PCM in bounded blocks
within the existing overlapping windows and emits validated word-timed
cues. The `--staged-pcm` option completes bounded disk-backed decoding
before loading the local model, with the same disk and memory guards as
other supervised backends. No model is downloaded by the script.

For a separate local test environment, install `vosk==0.3.45` and `psutil`
and obtain the English-only `vosk-model-small-en-us-0.15` model from the
[official model list](https://alphacephei.com/vosk/models). The tested model
archive SHA-256 was
`30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498`.
Extract it locally after verifying the archive, then select the existing
model directory. Run the read-only preflight first:

```sh
python scripts/transcribe_video.py ./authorized-speech.wav --backend vosk \
  --model ./vosk-model-small-en-us-0.15 --profile accurate --memory-mib 300 \
  --staged-pcm --output-dir ./existing-output --preflight
```

Omit `--preflight` for actual inference only after the check passes. Vosk
uses the local model's decoder parameters (preflight reports a null beam
size rather than implying that Whisper beam options apply). The profile
selects window length only. The exact raw container reserve, process-tree
watchdog, source duration/timeout limits, and atomic SRT/TXT publication
remain unchanged. A successful local 30-second neutral speech fixture used
193.5 MiB sampled process-tree peak and 4.07 seconds including staged decode
and model load, produced three cues, and skipped one digital-silence window.
It recognized 21 of 22 reference words. This is not a guarantee for other
recordings, hardware, or Railway. It is not an automatic fallback.

On a 300.87-second repeated natural public-domain speech fixture, staged
Vosk with the same 300 MiB worker cap completed in 62.68s at 237.3 MiB
sampled process-tree peak, with 75 ordered cues ending at 05:00.510 and
39 word edits against 846 reference words (4.61% WER, normalized spelling).
This repeated fixture is a resource/timing regression, not representative
of all accents, noise, or spontaneous speech. It is slower than a raw
single-recognizer streaming benchmark because each bounded window decodes
and recognizes independently; that is a deliberate memory/isolation tradeoff.
A 30-second exact-digital-silence staged control completed without importing
Vosk or loading model weights: zero captions, both windows skipped, zero
staged PCM bytes, 45.2 MiB sampled process-tree peak (decoder included), and
0.46s local wall time. Nonzero audio still takes the normal recognition path.

A local paired stage-audit run used 19 read-speech utterances from the
LibriSpeech dummy validation set (one speaker, three chapters; 128.09s,
272 reference words). With accurate windows, staged PCM and `--progress`,
Vosk's sampled peaks were 48.3 MiB for audio preparation, 157.3 MiB for model
load and 232.8 MiB for recognition (300 MiB worker cap). Whisper Tiny.en CT
reported 48.2, 211.7 and 356.9 MiB respectively (384 MiB cap). Both produced
byte-identical SRT/TXT to their corresponding prior local runs without stage
memory reporting. Raw container headroom was unavailable in this local
environment, so those fields were null; this is not a Railway memory audit.

### Independent dialogue comparison (local, not deployment)

A 20M English streaming Zipformer candidate initially looked promising on
one short LibriSpeech read-speech sample. Its
[upstream documentation](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/online-transducer/zipformer-transducer-models.html#csukuangfj-sherpa-onnx-streaming-zipformer-en-20m-2023-02-17-english)
identifies LibriSpeech as its training domain, so that result was not used
to choose a default. An independent comparison on the licensed
[AMI corpus](https://huggingface.co/datasets/edinburghcstr/ami) used the
headset (ihm) test split, 32 utterances from four meetings and ten speakers,
215.70 seconds of speech and 646 reference words. Each candidate received
the same mono 16 kHz PCM segments, one CPU inference thread, and the same
case-insensitive word tokenization (letters/digits and internal apostrophes).
Word errors are the summed per-utterance Levenshtein distances, not an
average of percentages.

| Local model and profile | Word edits / WER | Peak process RSS |
| --- | ---: | ---: |
| Zipformer 20M, greedy | 469 / 72.60% | 114.8 MiB |
| Zipformer, optional existing quiet-PCM gain | 411 / 63.62% | 116.3 MiB |
| Whisper Tiny.en CT int8, beam 5 | 134 / 20.74% | 317.8 MiB |
| Whisper Tiny.en, optional existing quiet-PCM gain | 133 / 20.59% | 320.7 MiB |

The model revisions were `d42f2d9f7ca24806fb667456a18a9f1b60f70d16`
(`csukuangfj/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17`, int8
encoder/joiner, FP32 decoder, sherpa-onnx 2.0.4) and
`7d45cf02c1ed72d240c0dbf99d544d19bef1b5a3`
(`Systran/faster-whisper-tiny.en`, faster-whisper 1.2.1,
CTranslate2 4.6.0). The test row indices were:

```text
28 31 36 37 38 41 43 52
3002 3005 3010 3013 3017 3023 3025 3034
6010 6011 6012 6016 6018 6025 6027 6031
9000 9004 9007 9008 9009 9011 9016 9019
```

This is a small exploratory dialogue test using the original dataset's
utterance segmentation, not a general model leaderboard. It measures
standalone inference process RSS, not the supervised pipeline or
container-wide memory. Quiet gain changed only one net edit for Whisper
in this sample, so there is no basis for a default gain change.
Zipformer is not integrated or selected as a fallback: the memory saving
did not justify the large accuracy regression on this dialogue sample.

### Exact-silence CTranslate2 staging shortcut

When every staged window contains decoded, exact-zero PCM and the required
local model artifacts are nonempty, the CTranslate2 worker finishes those
windows without loading the recognition model. This makes no inference or
language-validation claim for an unused model. Empty decodes, missing/empty
artifacts, quiet nonzero audio, and unstaged runs retain ordinary model
setup. The preflight, raw headroom reserve, and worker cap are unchanged.

A sequential local 30-second digital-silence fixture with the pinned
Tiny.en model and a 384 MiB worker cap measured 213.1 to 37.2 MiB sampled
process-tree peak and 1.54 to 0.36 seconds, with zero cues and two confirmed
silent windows both times. A separate neutral 30-second speech fixture with
one silent window retained byte-identical SRT/TXT and the same two cues,
with model recognition still performed. These are local observations, not
a guarantee of savings for nonzero audio or production jobs.

### Experimental separate local VAD stage

For the pinned faster-whisper 1.2.1 runtime, `--staged-vad` is an opt-in
local experiment with `--staged-pcm` and the faster-whisper backend:

```sh
python scripts/transcribe_video.py ./authorized-speech.wav \
  --model ./existing-tiny.en --profile accurate --staged-pcm --staged-vad \
  --memory-mib 384 --stage-memory --output-dir ./existing-output --preflight
```

After preflight, remove `--preflight` for inference. The existing default
path, Bot and Docker configuration are unchanged. The flag rejects other
backends or runtime versions; recognition still requires a 16 kHz English
model. It retains the original 128 MiB raw container reserve, watchdog and
atomic output behavior, with an additional 8 MiB **disk** reserve for bounded
private VAD metadata (not a separate RAM allocation).

PCM staging finishes first. A disposable VAD child then applies the pinned
runtime's original `VadOptions` to each nonzero PCM window and exits.
Bounded, validated integer sample ranges are reused with the same
`collect_chunks` and `restore_speech_timestamps` methods used by the pinned
transcriber. Recognition disables its redundant in-process VAD, not the
VAD filter itself. Missing, malformed, unexpected or obsoleted plans fail
without publishing captions. Exact-zero silence still takes the earlier
shortcut. With `--stage-memory`, the VAD child appears as
`vad_preparation`, measured by the same supervisor and process-tree cap.

In a neutral 30-second fixture, the supervised baseline and split
candidate produced byte-identical SRT/TXT (two cues), with sampled
process-tree peak 305.6 and 287.3 MiB respectively; the VAD phase peaked at
120.8 MiB. Delayed and trimmed MKV fixtures containing two separated neutral
utterances also produced byte-identical SRT/TXT for the baseline and split
candidate. Remuxed English default SubRip packet timestamps and durations
matched the SRT exactly; audio/video byte-stream hashes remained unchanged.
This establishes preservation of the baseline's approximate subtitle
timing, not an improvement to its acoustic word-boundary estimates.

The same 247.70-second AMI dialogue sample described above was decoded
with accurate overlapping windows and a 384 MiB worker cap. In a
sequential repeat, both runs produced byte-identical 49-cue SRT/TXT,
matching a preceding paired run as well. Sampled process-tree peaks were
358.5 MiB (ordinary staged path) and 331.4 MiB (split VAD); the separate
VAD phase peaked at 129.4 MiB. Wall time was 27.46 versus 27.52 seconds
on that local fixture. The measured benefit was lower peak RSS, not
greater accuracy or a general speed gain. Local raw cgroup headroom was
unavailable; these figures are not Railway memory validation.

For an explicitly selected Low RAM Auto-Sub job longer than 180 seconds,
an operator can additionally set `AUTOSUB_LOW_RAM_STAGED_VAD=1` to request
this staged VAD plan. It is off by default, has no effect on Standard,
Ultra Low RAM, shorter jobs or non-staged jobs, and must receive a matching
disk/runtime preflight before recognition. The Bot's existing minimum
disk reserve (at least 2 GiB) is retained in addition to the VAD metadata
reserve. The worker cap is unchanged. If the requested preflight cannot
be validated, the job follows the existing graceful Auto-Sub skip
behavior rather than silently changing the requested model or plan.
The VAD phase appears in the existing bounded numeric stage-memory log.
This setting does not enable Auto-Sub itself and does not require any
change to the default runtime behavior.

For staged VAD, the helper gives best-effort `POSIX_FADV_DONTNEED` advice
after each bounded private PCM read, as staging already did after durable
writes. This avoids leaving all freshly read clean PCM pages resident
when the VAD helper exits and recognition starts. Advice failure is
nonfatal and creates no credit against the raw container headroom guard.
On a local Linux disk-backed 11-window AMI fixture (9,846,398 staged
bytes), a cold-cache inspection using `mincore` found 9.41 MiB of
resident staged file pages after the ordinary VAD path and zero after
read-side advice. VAD ranges were byte-identical. This is a measurement
of private file page residency, not total container memory; kernel
advice is best effort. A separate neutral speech CLI run retained
byte-identical SRT/TXT.

On the existing single retry after an explicit Low RAM/Ultra Low RAM
Auto-Sub raw-headroom preflight failure, the wrapper may also request
best-effort clean-page cache release for the regular local source file.
It does not read or change source data, follow a newly substituted
symlink, alter the initial admission, or apply any estimated memory
credit. The same bounded preflight is retried and still must pass;
other model profiles and successful initial admissions do not request
it. A local 24 MiB synthetic disk-backed file measured zero resident
pages before reading, 24 MiB after reading, and zero after the advice
using Linux `mincore`; the file bytes were unchanged. Dirty pages or
other cached files may remain, and the kernel can disregard advice.

The opt-in separate-VAD recognizer additionally releases references to
the finished window's PCM, concatenated samples and chunk views before
the next core. It requests Python collection and best-effort glibc
`malloc_trim(0)` on Linux, without changing recognition parameters or
treating reclaimed bytes as an admission credit. The metrics
`staged_vad_heap_reclaims` and `staged_vad_heap_trims` count requests and
successful allocator calls, not reclaimed bytes. Unsupported allocator
or collection failures are nonfatal; the ordinary recognition path is
unchanged.

On the 30-minute repeated AMI dialogue stress fixture, the cache-advised
split path completed at a 384 MiB cap, 339.0 MiB sampled tree peak and
191.19 seconds. A prior 340 MiB run stopped safely at 340.1 MiB; a repeat
without between-window reclamation later passed at 339.3 MiB. Two
temporary prototypes including the same window release and trim passed
at the 340 MiB cap, with 334.3 and 331.6 MiB peak respectively and
byte-identical 394-cue SRT/TXT to the successful control. Wall times
varied (180–195 seconds, other local work overlapped part of the
measurement); the benefit is modest memory margin, not a speed claim or
a guarantee that 340 MiB will fit every source. On the actual updated
CLI, the 247.70-second dialogue retained byte-identical 49-cue SRT/TXT
and measured 327.7 MiB peak with 11 successful allocator calls. These
are repeated neutral local tests, not production cgroup validation.
