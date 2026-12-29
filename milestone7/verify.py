"""Static image and source checks. Does not require a Docker daemon."""

from pathlib import Path
import hashlib
import json
import re
import subprocess

root = Path(__file__).resolve().parents[1]
docker = (root / "milestone7/Dockerfile").read_text()
bases = re.findall(r"^FROM fedora:42@sha256:([0-9a-f]{64})", docker, re.M)
assert len(bases) == 2 and bases[0] == bases[1]
for field in (
    "FFMPEG_RELEASE_TAG",
    "FFMPEG_BUILD_PREFIX",
    "FFMPEG_VERSION",
    "FFMPEG_SHA256_64",
    "FFMPEG_SHA256_ARM64",
):
    value = re.search(
        rf"^ARG {field}=.*$", (root / "Dockerfile").read_text(), re.M
    ).group()
    assert value in docker
assert "USER 65532:65532" in docker and "--locked" in docker
assert docker.count("sha256sum -c -") == 2 and "--require-hashes" in docker
subprocess.run(["bash", "-n", root / "milestone7/build.sh"], check=True)
assets = {}
for path in sorted((root / "bot/web").rglob("*")):
    if path.suffix not in (".js", ".html", ".css", ".svg", ".png", ".webmanifest"):
        continue
    rel = str(path.relative_to(root))
    original = subprocess.check_output(["git", "show", "6d5b82a5:" + rel], cwd=root)
    assert original == path.read_bytes()
    if path.suffix in (".js", ".html"):
        assert not re.search(rb"\binnerHTML\b|(?<![.\w])(eval|exec)\s*\(", original), (
            rel
        )
    assets[rel] = hashlib.sha256(original).hexdigest()
assert len(assets) >= 29
print(json.dumps(assets, indent=1))
