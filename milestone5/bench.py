from pathlib import Path
import subprocess
import tempfile
import json
import time
import sys

root = Path(__file__).resolve().parent
release = sys.argv[1:] == ["--release"]
exe = root.parent / "milestone2/target" / ("release" if release else "debug") / "media"


def rss(pid):
    try:
        return next(
            int(line.split()[1])
            for line in Path(f"/proc/{pid}/status").read_text().splitlines()
            if line.startswith("VmRSS:")
        )
    except (OSError, StopIteration):
        return 0


def measure(codec, work):
    import psutil

    points = []
    with (
        tempfile.TemporaryFile() as output,
        subprocess.Popen([exe, codec], cwd=work, stdout=output) as child,
    ):
        start = time.monotonic()
        while child.poll() is None:
            try:
                children = [p.pid for p in psutil.Process(child.pid).children()]
            except psutil.NoSuchProcess:
                children = []
            points.append(
                [
                    round((time.monotonic() - start) * 1000, 2),
                    rss(child.pid),
                    sum(rss(pid) for pid in children),
                ]
            )
            time.sleep(0.005)
        assert child.returncode == 0
        output.seek(0)
        data = json.load(output)
        assert any(point[2] for point in points)
        data["samples_ms_parent_child_kib"] = points
        return data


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
        data = (
            measure(codec, work)
            if release
            else json.loads(subprocess.check_output([exe, codec], cwd=work))
        )
        assert sorted(s["codec_name"] for s in data["probe"]["streams"]) == sorted(
            ["aac", "mov_text", "h264" if codec == "avc" else codec]
        )
        assert abs(float(data["probe"]["format"]["duration"]) - 4) < 0.1
        print(codec, data["encode_ms"], data["total_ms"], data["p99_ns"])
        samples[codec] = data
(root.parent / "milestone7/media.json" if release else root / "raw.json").write_text(
    json.dumps(samples, indent=1) + "\n"
)
