"""Offline guards: research harnesses must not connect to a real deployment."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

_RESEARCH = Path("docs/research")

@pytest.mark.parametrize("name", ["endurance_1gb_cgroup.py", "soak_12k_mongo_sqlite.py"])
def test_disposable_lab_guard_fails_before_database_or_bot_access(name):
    tree = ast.parse((_RESEARCH / name).read_text(encoding="utf-8"))
    guard = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_require_disposable_lab")
    entry = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name in ("main", "run_soak"))
    guard_call = next(i for i, n in enumerate(entry.body) if isinstance(n, ast.Expr)
                     and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
                     and n.value.func.id == "_require_disposable_lab")
    first_import = next(i for i, n in enumerate(entry.body) if isinstance(n, (ast.Import, ast.ImportFrom)))
    assert guard_call < first_import
    module = ast.Module(body=[guard], type_ignores=[])
    for values, uri in [
        ({}, "mongodb://127.0.0.1:27019"),
        ({"ENCV2_LAB_ONLY": "1"}, "mongodb://production.example:27017"),
        ({"ENCV2_LAB_ONLY": "1"}, "mongodb+srv://user:password@production.example"),
        ({"ENCV2_LAB_ONLY": "1", "DATABASE_URL": "mongodb://production"}, "mongodb://127.0.0.1:27019"),
        ({"ENCV2_LAB_ONLY": "1", "RAILWAY_SERVICE_ID": "test"}, "mongodb://encv2-mongo-test:27017"),
    ]:
        env = dict(values)
        ns = {"os": SimpleNamespace(environ=env)}
        exec(compile(module, name, "exec"), ns)
        with pytest.raises(RuntimeError):
            ns["_require_disposable_lab"](uri)
        assert env == values
    env = {"ENCV2_LAB_ONLY": "1", "BOT_TOKEN": "must-not-use-real-token"}
    ns = {"os": SimpleNamespace(environ=env)}
    exec(compile(module, name, "exec"), ns)
    ns["_require_disposable_lab"]("mongodb://127.0.0.1:27019")
    assert env["BOT_TOKEN"].startswith("123:")
    assert env["BOT_TOKEN"] != "must-not-use-real-token"
