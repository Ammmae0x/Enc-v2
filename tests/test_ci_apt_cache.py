"""No network: a fresh plan is authoritative, never the cache itself."""
import hashlib

import pytest

from scripts.ci_apt_cache import parse_plan, reuse_archives


def plan_line(name, data):
    return f"'https://archive.example/{name}' {name} {len(data)} SHA256:{hashlib.sha256(data).hexdigest()}"


def test_only_expected_intact_archives_are_reused(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()
    good = b"original"
    bad = b"replaced"
    (cache / "valid_1_amd64.deb").write_bytes(good)
    (cache / "bad_1_amd64.deb").write_bytes(bad)
    (cache / "unlisted_1_amd64.deb").write_bytes(good)
    (cache / "link_1_amd64.deb").symlink_to(cache / "valid_1_amd64.deb")
    plan = parse_plan("\n".join(plan_line(name, good) for name in (
        "valid_1_amd64.deb", "bad_1_amd64.deb", "link_1_amd64.deb", "missing_1_amd64.deb",
    )))
    assert reuse_archives(plan, cache, dst) == 1
    assert list(dst.iterdir()) == [dst / "valid_1_amd64.deb"]
    assert (dst / "valid_1_amd64.deb").read_bytes() == good


@pytest.mark.parametrize("line", [
    "'https://archive.example/a' ../evil.deb 10 SHA256:" + "a" * 64,
    "'https://archive.example/a' a.deb 10 MD5Sum:" + "a" * 32,
    "'https://archive.example/a' a.deb 0 SHA256:" + "a" * 64,
    "'file:///tmp/evil' a.deb 10 SHA256:" + "a" * 64,
    "'https://archive.example/a' a.deb 10",
])
def test_unsupported_plan_rejects_reuse(line):
    with pytest.raises(ValueError):
        parse_plan(line)


def test_hosted_runner_mirror_plan_uses_signed_expected_hash():
    data = b"archive"
    line = plan_line("pkg_1_amd64.deb", data).replace(
        "https://archive.example/", "mirror+file:/etc/apt/apt-mirrors.txt/pool/"
    ).replace("SHA256:", "sha256:")
    assert parse_plan(line) == {"pkg_1_amd64.deb": (len(data), hashlib.sha256(data).hexdigest())}
    unexpected = line.replace("/etc/apt/apt-mirrors.txt/", "/tmp/untrusted-mirrors/")
    with pytest.raises(ValueError, match="unsupported archive URI scheme"):
        parse_plan(unexpected)


def test_duplicate_conflicting_hashes_rejected():
    with pytest.raises(ValueError):
        parse_plan(plan_line("a.deb", b"123") + "\n" + plan_line("a.deb", b"456"))


def test_apt_cache_integration_variants(tmp_path, monkeypatch):
    """Exercise the real shell orchestration using a local fake APT."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    if sys.platform != "linux" or not shutil.which("bash"):
        pytest.skip("Linux CI shell")
    root = Path(__file__).resolve().parents[1]
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    sudo = fake_bin / "sudo"
    sudo.write_text(
        "#!" + sys.executable + "\n" + r'''
import hashlib
import os
from pathlib import Path
import shutil
import sys
args = sys.argv[1:]
state = Path(os.environ["STATE"])
name, data = "package_1_amd64.deb", b"original"
if args[0] == "rm":
    shutil.rmtree(args[-1])
    sys.exit(0)
if args[0] == "chown":
    sys.exit(0)
assert args[0] == "apt-get", args
if "--print-uris" in args:
    digest = hashlib.sha256(data).hexdigest()
    prefix = "MD5Sum" if os.environ.get("BAD_PLAN") == "yes" else "SHA256"
    print(f"'mirror+file:/etc/apt/apt-mirrors.txt/pool/{name}' {name} {len(data)} {prefix}:{digest}")
    sys.exit(0)
if "--download-only" in args:
    stage = Path(next(x.split("=", 1)[1] for x in args if x.startswith("Dir::Cache::archives=")))
    (stage / name).write_bytes(data)
    (state / "downloaded").touch()
    sys.exit(0)
if any(x.startswith("Dir::Cache::archives=") for x in args):
    stage = Path(next(x.split("=", 1)[1] for x in args if x.startswith("Dir::Cache::archives=")))
    if (stage / name).exists():
        assert (stage / name).read_bytes() == data
        (state / "reused").touch()
    else:
        (state / "downloaded").touch()
else:
    (state / "normal").touch()
'''
    )
    sudo.chmod(0o755)

    for variant in ("warm", "corrupt", "main_cold", "unsupported", "cold_pr"):
        state = tmp_path / variant
        state.mkdir()
        cache = state / "cache"
        if variant in ("warm", "corrupt", "unsupported"):
            cache.mkdir()
            (cache / "package_1_amd64.deb").write_bytes(
                b"replaced" if variant == "corrupt" else b"original"
            )
        env = dict(
            os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
            STATE=str(state), CI_APT_CACHE=str(cache),
            CI_APT_CACHE_WRITE="true" if variant == "main_cold" else "false",
            BAD_PLAN="yes" if variant == "unsupported" else "no",
            GITHUB_OUTPUT=str(state / "github-output"),
        )
        result = subprocess.run(
            ["bash", "-c", "source scripts/ci_apt_install.sh; cached_apt_install"],
            cwd=root, env=env, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0, (variant, result)
        assert (state / "reused").exists() == (variant in ("warm", "main_cold"))
        assert (state / "downloaded").exists() == (variant in ("corrupt", "main_cold"))
        assert (state / "normal").exists() == (variant in ("unsupported", "cold_pr"))
        if variant == "main_cold":
            assert (cache / "package_1_amd64.deb").read_bytes() == b"original"
            assert (state / "github-output").read_text() == "apt_cache_ready=true\n"
        else:
            assert not (state / "github-output").exists()
