"""Display-only deployed revision metadata without touching Railway or updates."""
import subprocess
from unittest.mock import AsyncMock, Mock

from bot.utils import deployment_revision as revision


def test_railway_git_metadata_requires_a_valid_sha(tmp_path, monkeypatch):
    probe = Mock(side_effect=AssertionError("Railway metadata must not probe Git"))
    monkeypatch.setattr(revision.subprocess, "run", probe)
    sha = "1234567890abcdef" * 2 + "12345678"
    info = revision.read_revision(None, cwd=tmp_path, env={
        "RAILWAY_GIT_COMMIT_SHA": sha,
        "RAILWAY_GIT_BRANCH": "release/v2.4",
    })
    assert info.branch == "release/v2.4"
    assert info.sha == sha
    assert info.label == "1234567890ab (Railway GitHub)"
    missing_branch = revision.read_revision("wrong-local", cwd=tmp_path, env={
        "RAILWAY_GIT_COMMIT_SHA": sha.upper(),
        "RAILWAY_GIT_BRANCH": "malformed\nbranch",
    })
    assert missing_branch.branch is None and missing_branch.sha == sha
    unicode_branch = revision.read_revision(None, cwd=tmp_path, env={
        "RAILWAY_GIT_COMMIT_SHA": sha,
        "RAILWAY_GIT_BRANCH": "release/تجربة",
    })
    assert unicode_branch.branch == "release/تجربة"
    for malformed in ("not-a-commit", "0" * 40, "a" * 39, "a" * 40 + "\n"):
        info = revision.read_revision(None, cwd=tmp_path, env={
            "RAILWAY_GIT_COMMIT_SHA": malformed,
            "RAILWAY_GIT_BRANCH": "main",
        })
        assert info.sha is None and info.branch is None and info.label is None
    probe.assert_not_called()



def test_runtime_revision_preserves_the_startup_snapshot(monkeypatch):
    revision.runtime_revision.cache_clear()
    try:
        sha = "a" * 40
        monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", sha)
        monkeypatch.setenv("RAILWAY_GIT_BRANCH", "main")
        first = revision.runtime_revision(None)
        monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "b" * 40)
        assert revision.runtime_revision(None) is first
        assert first.sha == sha
    finally:
        revision.runtime_revision.cache_clear()


def test_local_git_fallback_reads_real_commit(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "local-main", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "-q",
                    "--allow-empty", "-m", "fixture"], check=True)
    sha = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    info = revision.read_revision("local-main", cwd=tmp_path, env={
        "RAILWAY_GIT_COMMIT_SHA": "bad",
        "RAILWAY_GIT_BRANCH": "misleading",
    })
    assert info.sha == sha and info.branch == "local-main"
    assert info.label == f"{sha[:12]} (local Git)"


def test_missing_local_git_is_unknown_not_fatal(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(revision.subprocess, "run", Mock(side_effect=OSError("git unavailable")))
    info = revision.read_revision("local-main", cwd=tmp_path, env={})
    assert info.branch == "local-main"
    assert info.sha is None and info.label is None


async def test_status_displays_exact_railway_commit_without_local_git(monkeypatch):
    from types import SimpleNamespace

    from bot.workers.handlers import stuff

    sha = "1234567890abcdef" * 2 + "12345678"
    info = revision.read_revision(None, env={
        "RAILWAY_GIT_COMMIT_SHA": sha,
        "RAILWAY_GIT_BRANCH": "main",
    })
    monkeypatch.setattr(stuff, "runtime_revision", lambda _: info)
    monkeypatch.setattr(stuff, "user_is_allowed", lambda _: True)
    send = AsyncMock()
    monkeypatch.setattr(stuff, "reply_message", send)
    probe = AsyncMock(side_effect=AssertionError("Railway source is not local Git"))
    monkeypatch.setattr(stuff.asyncio, "create_subprocess_exec", probe)
    await stuff.status(SimpleNamespace(sender_id=1), "", None)
    text = send.await_args.args[1]
    assert "(main)" in text and "1234567890ab (Railway GitHub)" in text
    probe.assert_not_awaited()
