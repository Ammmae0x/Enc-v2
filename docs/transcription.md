# Experimental offline English transcription

This opt-in **local CLI pilot** is not connected to the bot queue or web dashboard.
It creates timestamped SRT and plain TXT sidecars for authorized local audio or
video files. It never changes the video, overwrites an existing sidecar, sends
media anywhere, or downloads a model at runtime.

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
    --memory-mib 512 --timeout 900
```

- First audio stream by default; choose a zero-based audio stream using
  `--audio-track`. English only, transcription rather than translation.
- CPU INT8, one inference thread and one worker. FFmpeg decodes only 45-second
  core windows with up to three seconds of context on either side; recognition
  operates on 16 kHz mono PCM. The native PyAV file reader is not needed.
- Word timestamps are assigned to one window according to their midpoint and
  converted to non-overlapping subtitle cues. VAD and confidence thresholds
  reduce non-speech hallucinations; they cannot guarantee perfect recognition.
  Speech around a window boundary can still be omitted or repeated if model
  timestamps disagree.
- Default maximum source duration is 30 minutes; set `--max-duration` to a
  value of at most 7200 seconds. Larger inputs are rejected, not truncated.
- A Linux supervisor samples worker and child RSS, enforces a total deadline,
  and checks visible container memory headroom (128 MiB reserve). It publishes
  sidecars only after successful completion. This is **not** a hard kernel
  memory guarantee. Run it separately from encoding; never enable concurrent
  transcription without measuring total container RAM.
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

Before automatic bot integration, verify the exact deployed Python/runtime
and model, real container headroom, longer varied authorized speech fixtures,
cancellation and source lifetime. The current bot, live dashboard and
production configuration are unchanged.
