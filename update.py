import os
import traceback
import uuid

from decouple import config
from pathlib import Path
from subprocess import check_output
from subprocess import run as bashrun


def is_railway_environment() -> bool:
    """Return True when running inside a Railway deployment container."""
    return bool(
        os.environ.get("RAILWAY_ENVIRONMENT")
        or os.environ.get("RAILWAY_PROJECT_ID")
        or os.environ.get("RAILWAY_SERVICE_ID")
    )


def varsgetter(files):
    evars = ""
    if files.is_file():
        with open(files, "r", encoding="utf-8") as file:
            evars = file.read().rstrip()
    return evars


def varssaver(evars, files):
    if evars:
        target = Path(files)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as file:
                file.write(str(evars) + "\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, target)
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise


def update() -> bool:
    """Optional runtime git self-update; fast no-op on Railway or when ALWAYS_DEPLOY_LATEST is false."""
    if is_railway_environment():
        print("Railway environment detected; skipping runtime git self-update.")
        return False

    ALWAYS_DEPLOY_LATEST = config(
        "ALWAYS_DEPLOY_LATEST",
        default=False,
        cast=bool,
    )
    update_check = Path("update")
    if not (ALWAYS_DEPLOY_LATEST is True or update_check.is_file()):
        return False

    print("Default var for upstream repo & branch will used if none were given!")
    AUPR = config("ALWAYS_UPDATE_PY_REQ", default=False, cast=bool)
    UPSTREAM_REPO = config(
        "UPSTREAM_REPO",
        default="https://github.com/Nubuki-all/Enc",
    )
    UPSTREAM_BRANCH = config("UPSTREAM_BRANCH", default="main")

    r_filep = Path("filters/Auto-rename.txt")
    rvars = varsgetter(r_filep)
    cmds = [
        ["git", "switch", UPSTREAM_BRANCH, "-q"],
        ["git", "pull", "-q"],
        ["git", "reset", "--hard", "@{u}", "-q"],
        ["git", "clean", "-df", "-q"],
    ]
    cmds2 = [
        ["git", "init", "-q"],
        ["git", "config", "--global", "user.email", "117080364+Niffy-the-conqueror@users.noreply.github.com"],
        ["git", "config", "--global", "user.name", "Niffy-the-conqueror"],
        ["git", "add", "."],
        ["git", "commit", "-sm", "update", "-q"],
        ["git", "remote", "add", "origin", UPSTREAM_REPO],
        ["git", "fetch", "origin", "-q"],
        ["git", "reset", "--hard", f"origin/{UPSTREAM_BRANCH}", "-q"],
        ["git", "switch", UPSTREAM_BRANCH, "-q"],
    ]

    update_rc = 1
    same_repo = False
    if os.path.exists(".git"):
        try:
            cur_remote = check_output(["git", "config", "--get", "remote.origin.url"]).decode().strip()
            same_repo = cur_remote == UPSTREAM_REPO
        except Exception:
            same_repo = False
    if same_repo:
        for c in cmds:
            res = bashrun(c)
            update_rc = res.returncode
            if update_rc != 0:
                break
    else:
        for c in cmds2:
            res = bashrun(c)
            update_rc = res.returncode
            if update_rc != 0:
                break
    if AUPR:
        bashrun(["pip3", "install", "--no-cache-dir", "-r", "requirements.txt"])
    if update_rc == 0:
        print("Successfully updated with latest commit from UPSTREAM_REPO")
    else:
        print("Something went wrong while updating,maybe invalid upstream repo?")
    if update_check.is_file():
        os.remove("update")
    varssaver(rvars, r_filep)
    return update_rc == 0


try:
    if __name__ == "__main__":
        update()
except Exception:
    traceback.print_exc()
