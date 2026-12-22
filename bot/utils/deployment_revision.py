"""Snapshot display-only revision metadata; never influence updates or deployment."""
import os
import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Revision:
    branch: str | None
    sha: str | None
    source: str | None

    @property
    def label(self) -> str | None:
        if not self.sha:
            return None
        origin = "Railway GitHub" if self.source == "railway" else "local Git"
        return f"{self.sha[:12]} ({origin})"


def _sha(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) and value != "0" * 40:
        return value.lower()
    return None


def _branch(value):
    # Git refs can contain non-ASCII names; reject whitespace, controls and
    # ref-invalid punctuation rather than silently mislabelling such branches.
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return None
    if not value.isprintable() or any(ch.isspace() or ch in "~^:?*[\\"
                                     for ch in value):
        return None
    if value.startswith("-") or value.endswith(".") or ".." in value or "@{" in value or value == "@":
        return None
    if any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/")):
        return None
    return value


def read_revision(local_branch, *, cwd=".", env=None) -> Revision:
    """Use the GitHub-triggered deploy SHA when Railway provides a valid one.

    The two variables describe the trigger, not a live remote query. See
    https://docs.railway.com/variables/reference#git-variables
    """
    env = os.environ if env is None else env
    sha = _sha(env.get("RAILWAY_GIT_COMMIT_SHA"))
    if sha:
        return Revision(_branch(env.get("RAILWAY_GIT_BRANCH")), sha, "railway")

    local_branch = _branch(local_branch)
    try:
        # A container without a checkout must not inherit an unrelated
        # parent directory's Git metadata.
        if (Path(cwd) / ".git").exists():
            result = subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD"], cwd=cwd,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=2, check=True,
            )
            sha = _sha(result.stdout.strip())
            if sha:
                return Revision(local_branch, sha, "git")
    except (OSError, subprocess.SubprocessError):
        pass
    return Revision(local_branch, None, None)


@lru_cache(maxsize=1)
def runtime_revision(local_branch) -> Revision:
    """Capture once so /status reports the same revision as the startup log."""
    return read_revision(local_branch)
