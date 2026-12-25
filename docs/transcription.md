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
The standard Base model and global mode remain unchanged; missing Tiny model
files or inadequate headroom skip transcription, never silently use Base.
Tiny can be less accurate on difficult speech; it is not a guaranteed fit on 1 GB.
A successful build alone is not a production inference or RAM guarantee.
Test with authorized neutral speech before enabling it for ongoing jobs.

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

### Memory-related skips

For explicitly selected Low RAM or Ultra Low RAM + Soft jobs, transcription
is attempted after source validation and before optional video analysis. A staged subtitle is
reused during the normal encode; other modes retain their existing stage.
This reduces overlap with video probes, but does not guarantee enough memory.

- `Insufficient container memory headroom`: the preflight did not find room
  for the worker cap and reserve. The default caps require 640 MiB (Base),
  544 MiB (Low RAM), or 384 MiB (Ultra Low RAM) of available headroom,
  not just that much total RAM.
- `Transcription stopped to preserve container memory headroom`: the
  preflight was satisfied, but the runtime supervisor stopped inference
  when available memory dropped. This is not evidence of a successful
  transcription or a container OOM.
- If transcription is skipped or interrupted, the normal encode can proceed
  without generated subtitles. A successful encode/upload alone does not
  establish that Auto-Sub succeeded; verify the output subtitle stream.

On a shared 1 GB container, even an early Tiny.en attempt may exhaust the
available budget. Leave the reserve and watchdog intact and provision more
memory if repeatable inference is required.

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
  each window (stdout remains the final machine-readable JSON summary).
  100% is only printed after both sidecars are published; without this option
  the CLI remains quiet until it finishes.
- A Linux supervisor samples worker and child RSS, enforces a total deadline,
  and checks visible container memory headroom (128 MiB reserve). It publishes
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
