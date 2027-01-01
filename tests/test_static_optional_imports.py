"""Explicit optional Telegram imports, without builtin dynamic code calls."""

import ast
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from bot.utils import msg_utils
from bot.utils import tg_gate


@pytest.mark.parametrize("available", ["both", "pyrogram", "neither"])
def test_optional_client_types_preserve_preference_and_fallback(monkeypatch, available):
    class WzClient:
        pass

    class PyClient:
        pass

    class WzCopy:
        pass

    class PyCopy:
        pass

    def install(name, **attrs):
        module = ModuleType(name)
        module.__dict__.update(attrs)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)

    install("wzgram", Client=WzClient)
    install("wzgram.client", Client=WzClient)
    install("wzgram.enums", ButtonStyle=SimpleNamespace(PRIMARY="w-style"),
            ParseMode=SimpleNamespace(HTML="w-html"))
    install("wzgram.types", CopyTextButton=WzCopy)
    install("pyrogram", Client=PyClient)
    install("pyrogram.client", Client=PyClient)
    install("pyrogram.enums", ButtonStyle=SimpleNamespace(PRIMARY="p-style"),
            ParseMode=SimpleNamespace(HTML="p-html"))
    install("pyrogram.types", CopyTextButton=PyCopy)
    if available in ("pyrogram", "neither"):
        for name in ("wzgram.types", "wzgram.enums", "wzgram.client", "wzgram"):
            monkeypatch.setitem(sys.modules, name, None)
    if available == "neither":
        for name in ("pyrogram.types", "pyrogram.enums", "pyrogram.client", "pyrogram"):
            monkeypatch.setitem(sys.modules, name, None)
    expected = {
        "both": ("w-style", "w-html", WzCopy, [PyClient, WzClient]),
        "pyrogram": ("p-style", "p-html", PyCopy, [PyClient]),
        "neither": ("primary", "html", None, []),
    }[available]
    assert msg_utils._resolve_pyro_button_style_value("primary") == expected[0]
    assert tg_gate.normalize_parse_mode("html", True) == expected[1]
    assert msg_utils._resolve_copy_text_button_class() is expected[2]
    assert tg_gate._telegram_client_classes() == expected[3]


def test_bot_has_no_direct_builtin_dynamic_code_calls():
    root = Path(__file__).resolve().parents[1] / "bot"
    violations = []
    for file in root.rglob("*.py"):
        for item in ast.walk(ast.parse(file.read_bytes())):
            if not isinstance(item, ast.Call):
                continue
            target = item.func
            if (
                isinstance(target, ast.Name) and target.id in {"__import__", "eval", "exec"}
                or isinstance(target, ast.Attribute) and target.attr in {"__import__", "eval", "exec"}
                and isinstance(target.value, ast.Name) and target.value.id in {"builtins", "__builtins__"}
            ):
                violations.append((file.relative_to(root), item.lineno))
    assert not violations
