import os
import traceback

from decouple import config
from pathlib import Path
from subprocess import check_output
from subprocess import run as bashrun


def varsgetter(files):
    evars = ""
    if files.is_file():
        with open(files, "r") as file:
            evars = file.read().rstrip()
            file.close()
    return evars


def varssaver(evars, files):
    if evars:
        with open(files, "w") as file:
            file.write(str(evars) + "\n")


def update():
    print("Default var for upstream repo & branch will used if none were given!")
    ALWAYS_DEPLOY_LATEST = config(
        "ALWAYS_DEPLOY_LATEST",
        default=False,
        cast=bool)
    AUPR = config("ALWAYS_UPDATE_PY_REQ", default=False, cast=bool)
    UPSTREAM_REPO = config(
        "UPSTREAM_REPO",
        default="https://github.com/Nubuki-all/Enc")
    UPSTREAM_BRANCH = config("UPSTREAM_BRANCH", default="main")

    r_filep = Path("filters/Auto-rename.txt")
    rvars = varsgetter(r_filep)
    update_check = Path("update")
    cmds = [
        ["git", "switch", UPSTREAM_BRANCH, "-q"],
        ["git", "pull", "-q"],
        ["git", "reset", "--hard", "@{u}", "-q"],
        ["git", "clean", "-df", "-q"]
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
        ["git", "switch", UPSTREAM_BRANCH, "-q"]
    ]

    if ALWAYS_DEPLOY_LATEST is True or update_check.is_file():
        update_rc = 1
        same_repo = False
        if os.path.exists(".git"):
            try:
                cur_remote = check_output(["git", "config", "--get", "remote.origin.url"]).decode().strip()
                same_repo = (cur_remote == UPSTREAM_REPO)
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
            bashrun(["pip3", "install", "-r", "requirements.txt"])
        if update_rc == 0:
            print('Successfully updated with latest commit from UPSTREAM_REPO')
        else:
            print('Something went wrong while updating,maybe invalid upstream repo?')
        if update_check.is_file():
            os.remove("update")
        varssaver(rvars, r_filep)
    else:
        print("Auto-update is disabled.")


try:
    if __name__ == "__main__":
        update()
except Exception:
    traceback.print_exc()
