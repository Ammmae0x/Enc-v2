"""Validate offline evidence and compute medians. Never opens the live gate."""

from pathlib import Path
from statistics import median
import re

root = Path(__file__).with_name("results")


def number(line, field):
    match = re.search(rf"\b{field}(?:=|': )([\d.]+)", line)
    if not match:
        raise ValueError(field)
    return float(match[1])


def read(name, mib=32):
    lines = (root / name).read_text().splitlines()
    wz = name.startswith("wzgram")
    if wz:
        assert (
            lines[0].startswith("mode=disconnected ")
            and lines[-1] == "sha256_match=true"
        )
        idle = number(lines[0], "VmRSS")
    else:
        assert lines[0] == ("mode=replay" if mib == 32 else "mode=large")
        assert lines[1] == "bot_authorized=true"
        assert "album_count=2 thumbnail_present=true cover_present=true" in lines
        assert "sha256_match=true reference_refreshed=true" in lines
        assert (
            lines[-1]
            == f"fixture_verified=true auth_dc=2->4 file_dc=4->5 flood_wait_s=1 chunks={2 * mib + 1}"
        )
        idle = number(lines[2], "idle_max_kib")
    rates = []
    peaks = []
    for phase in ("upload", "download"):
        (line,) = [s for s in lines if s.startswith("phase=" + phase + " ")]
        size = number(line, "bytes")
        assert size == mib * 2**20 + 17
        rates.append(number(line, "MiB_s"))
        assert abs(size / 2**20 / number(line, "seconds") - rates[-1]) < 0.1
        peaks.append(number(line, "VmHWM" if wz else "hwm_kib"))
    return idle / 1024, max(peaks) / 1024, *rates


if __name__ == "__main__":
    print("Offline medians: idle MiB, peak MiB, upload MiB/s, download MiB/s")
    for name in ("wzgram", "replay", "final"):
        runs = [read(f"{name}-{n}.txt") for n in range(1, 4)]
        print(name, *(round(median(col), 3) for col in zip(*runs)))
    print("large", *(round(v, 3) for v in read("large.txt", 1900)))
    print("final-large", *(round(v, 3) for v in read("final-large.txt", 1900)))
    idle = (root / "idle.txt").read_text().splitlines()
    assert idle[0] == "mode=disconnected"
    print("stock idle MiB", number(idle[1], "idle_max_kib") / 1024)
    print("Live gate UNVERIFIED")
