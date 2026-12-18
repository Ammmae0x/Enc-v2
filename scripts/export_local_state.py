"""Run offline from repository root with python -m scripts.export_local_state DEST."""

import argparse
from contextlib import closing
from pathlib import Path

from bot.utils import local_db_utils as local


def export(database, destination):
    if not database.is_file():
        raise FileNotFoundError(database)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    with closing(local.State(database, {})) as state:
        state.db.execute("BEGIN")
        for name, filename in local.snapshot_paths().items():
            value = state.read(name, local._UNSET)
            if value is local._UNSET or (name == "thumb" and value is False):
                continue
            if not local._atomic_pickle_dump(value, destination / Path(filename).name):
                raise OSError(f"Could not export {name}")
        for key, value in state.read("overrides", {}).items():
            if not local.is_deleted_override_sentinel(value):
                (destination / (key + ".txt")).write_text(value, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--database", type=Path, default=Path("bot_state.sqlite3"))
    args = parser.parse_args()
    export(args.database, args.destination)
