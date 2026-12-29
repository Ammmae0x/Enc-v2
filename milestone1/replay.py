"""Build the replay-only binary against a private copy of the locked sender."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parent
meta = json.loads(
    subprocess.check_output(
        ["cargo", "metadata", "--locked", "--format-version=1"], cwd=root
    )
)
(sender,) = [
    Path(p["manifest_path"]).parent
    for p in meta["packages"]
    if p["name"] == "grammers-mtsender" and p["version"] == "0.12.0"
]
# No registry or live build inputs are edited.
target = Path(meta["target_directory"])
target.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory(dir=target) as scratch:
    tmp = Path(scratch)
    shutil.copytree(sender, tmp / "sender")
    with (tmp / "sender/src/sender_pool.rs").open("a") as source:
        source.write((root / "fixture_runner.rs").read_text())
    shutil.copytree(root / "src", tmp / "src")
    shutil.copytree(root / "fixtures", tmp / "fixtures")
    shutil.copy(root / "Cargo.lock", tmp)
    manifest = (
        (root / "Cargo.toml")
        .read_text()
        .replace(
            'grammers-tl-types = "=0.12.0"',
            'grammers-tl-types = {version="=0.12.0",features=["deserializable-functions"]}',
        )
        .replace('name = "enc-transport-probe"', 'name = "enc-offline-replay"')
    )
    (tmp / "Cargo.toml").write_text(
        manifest + '\n[patch.crates-io]\ngrammers-mtsender = { path="sender" }\n'
    )
    (tmp / "build.rs").write_text('fn main(){println!("cargo:rustc-cfg=replay");}')
    step = sys.argv[1:] or ["build"]
    if step not in (["build"], ["test"], ["clippy"]):
        raise SystemExit("expected build, test or clippy")
    args = [
        "cargo",
        *step,
        "--offline",
        "--release",
        "-j2",
        "--target-dir",
        str(target),
    ]
    if step == ["clippy"]:
        args += ["--all-targets", "--", "-D", "warnings"]
    subprocess.run(args, cwd=tmp, check=True)
