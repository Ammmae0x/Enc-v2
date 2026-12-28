from pathlib import Path
import subprocess
import tempfile
import json

root = Path(__file__).resolve().parent
exe = root.parent / "milestone2/target/debug/media"
assert (
    "8.1.3"
    in subprocess.check_output(["ffmpeg", "-version"], text=True).splitlines()[0]
)
samples = {}
for codec in ("avc", "hevc", "av1"):
    with tempfile.TemporaryDirectory() as work:

        def synth(*args):
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-filter_threads",
                    "1",
                    "-f",
                    "lavfi",
                    "-i",
                    *args,
                ],
                cwd=work,
                check=True,
            )

        synth(
            "testsrc2=size=640x360:rate=24",
            "-f",
            "lavfi",
            "-i",
            "anullsrc",
            "-t",
            "6",
            "-threads",
            "2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-f",
            "matroska",
            "input",
        )
        synth("color=c=red:size=32x32", "-frames:v", "1", "logo.png")
        Path(work, "subs.srt").write_text("1\n00:00:01,500 --> 00:00:03,500\nTest\n")
        data = json.loads(subprocess.check_output([exe, codec], cwd=work))
        assert sorted(s["codec_name"] for s in data["probe"]["streams"]) == sorted(
            ["aac", "mov_text", "h264" if codec == "avc" else codec]
        )
        assert abs(float(data["probe"]["format"]["duration"]) - 4) < 0.1
        print(codec, data["encode_ms"], data["total_ms"], data["p99_ns"])
        samples[codec] = data
(root / "raw.json").write_text(json.dumps(samples, indent=1) + "\n")
