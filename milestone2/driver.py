"""Subprocess client for the isolated M2 fixture database."""

import hashlib
import json
import os
from pathlib import Path
import resource
import signal
import select
import subprocess
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent
PORT = 27862


def namespace():
    return "shadow-" + uuid.uuid4().hex


def load_action(path, control=None):
    with path.open("rb") as f:
        return dict(
            op="import",
            file=str(path.absolute()),
            sha256=hashlib.file_digest(f, "sha256").hexdigest(),
            control=control or {},
        )


class Driver:
    def __init__(self, bot=None, root=None, port=PORT):
        self.temp = tempfile.TemporaryDirectory()
        self.root = root or Path(self.temp.name)
        self.bot = bot or namespace()
        self.g = 0
        self.proc = subprocess.Popen(
            [
                ROOT / "target" / os.environ.get("PROFILE", "release") / "enc-state",
                self.root,
                self.bot,
                str(port),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env={"LANG": "C"},
        )
        try:
            resource.prlimit(self.proc.pid, resource.RLIMIT_CORE, (0, 0))
            self.g = self.ask("head")["generation"]
        except BaseException:
            self.__exit__()
            raise

    def ask(self, kind, *, reject=False, crash=False, **fields):
        self.proc.stdin.write(json.dumps(dict(kind=kind, **fields)) + "\n")
        self.proc.stdin.flush()
        if not select.select([self.proc.stdout], [], [], 120)[0]:
            raise TimeoutError("driver command deadline")
        line = self.proc.stdout.readline()
        if crash:
            assert not line and self.proc.wait(timeout=5) == -signal.SIGABRT
            return
        assert line, "driver exited"
        out = json.loads(line)
        assert ("error" in out) == reject, (kind, out)
        if not reject:
            self.g = out["generation"]
        return out

    def apply(
        self,
        op,
        *,
        fault="none",
        reject=False,
        base=None,
        ident=None,
        crash=False,
        **kw,
    ):
        g = self.g if base is None else base
        return self.ask(
            "apply",
            base=g,
            id=ident or f"op-{g + 1}",
            action=dict(op=op, **kw),
            fault=fault,
            reject=reject,
            crash=crash,
        )

    def export(self):
        path = self.root / namespace()
        self.ask("export", path=str(path))
        return path

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.proc.stdout.close()
        self.temp.cleanup()
