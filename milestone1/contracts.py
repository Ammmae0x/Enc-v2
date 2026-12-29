"""Replay synthetic Telegram inputs against the isolated V2 checkout in cwd."""

import ast
import asyncio
import difflib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import bot.__main__ as app
from bot.workers.handlers import e_callbacks as cb
from bot.utils.callback_protocol import normalize_callback_data, validate_callback_data
from pyrogram.types import Message, CallbackQuery

GOLDEN = Path(__file__).with_name("contracts.json")


class Recorder:
    me = SimpleNamespace(username="FixtureBot")

    def __init__(self):
        self.messages = []
        self.buttons = []

    def on_message(self, filters, group=0):
        def register(fn):
            self.messages.append((group, filters))
            return fn

        return register

    def add_handler(self, handler, group):
        self.buttons.append((group, handler.filters, handler.callback.__name__))


def commands():
    for node in ast.walk(ast.parse(Path("bot/__main__.py").read_text())):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for decorator in node.decorator_list:
            for call in ast.walk(decorator):
                if not isinstance(call, ast.Call) or ast.unparse(call.func) not in (
                    "command",
                    "filters.command",
                ):
                    continue
                names = [
                    x.value if isinstance(x, ast.Constant) else x.values[0].value
                    for x in call.args[0].elts
                ]
                prefixes = (
                    ast.literal_eval(call.args[1]) if len(call.args) > 1 else ["/"]
                )
                dispatch = next(
                    (
                        ast.unparse(x.args[1])
                        for x in ast.walk(node)
                        if isinstance(x, ast.Call)
                        and ast.unparse(x.func) == "event_handler"
                    ),
                    "update2",
                )
                yield names, prefixes, dispatch


async def capture():
    client = Recorder()
    with (
        patch.object(cb, "_handlers_registered", False),
        patch.object(app, "cmd_suffix", "_m1"),
    ):
        app.register_handlers(client, client.me)
    groups = list(commands())
    assert len(client.messages) == len(groups) + 2
    rows = {}
    for idx, (names, prefixes, dispatch) in enumerate(groups):
        for name in names:
            routes = []
            for prefix in prefixes:
                for tail in ("", "@FixtureBot arg"):
                    text = prefix + name + "_m1" + tail
                    matched = [
                        i
                        for i, (g, f) in enumerate(client.messages)
                        if g == 0 and await f(client, Message(id=7, text=text))
                    ]
                    assert matched == [idx], (text, matched)
                    routes.append(text)
            for tail in ("_m1extra", "_m1@OtherBot", ""):
                assert not await client.messages[idx][1](
                    client, Message(id=7, text="/" + name + tail)
                )
            rows[name] = [name + "_cmd" if dispatch == "handler" else dispatch, routes]
    assert len(rows) == 106
    listeners = {}
    for attr in ("photo", "video", "document"):
        msg = Message(id=8, **{attr: SimpleNamespace()})
        listeners[attr] = [g for g, f in client.messages if g and await f(client, msg)]
    assert listeners == {"photo": [1], "video": [2], "document": [2]}
    callbacks = []
    samples = """cancel_download dl_info back more cancel_upload cancel_turn stats pres jskip skip epause eresume
    ihelp icommands beck status preview crfa_ crfd crfe_ trk_ dsk_ rjob_ fail_ pre_ stl_ cfmy_ cfmn_
    flex_ab_ cfg_ qm_ hst_ ar_apply_ qv_ qf_ dupf_ ytc_ web_ hlth_ noop cbo_ unknown""".split()
    assert len(samples) == len(client.buttons) == 42
    for idx, data in enumerate(samples):
        query = CallbackQuery(
            id="1", from_user=None, chat_instance="fixture", data=data
        )
        matched = [
            i
            for i, (g, f, _) in enumerate(client.buttons)
            if f is None or await f(client, query)
        ]
        assert matched == ([idx, 41] if idx < 41 else [41]), (data, matched)
        g, f, handler = client.buttons[idx]
        callbacks.append([g, f.p.pattern if f else "*", handler, data])
    long_data = "cfg_" + "字" * 32
    alias = validate_callback_data(long_data)
    assert len(alias.encode()) <= 64 and normalize_callback_data(alias) == long_data
    return {"commands": rows, "listeners": listeners, "callbacks": callbacks}


if __name__ == "__main__":
    actual = json.dumps(asyncio.run(capture()), indent=2, sort_keys=True) + "\n"
    if sys.argv[1:] == ["--capture"]:
        GOLDEN.write_text(actual)
    else:
        expected = GOLDEN.read_text()
        if expected != actual:
            raise SystemExit(
                "".join(
                    difflib.unified_diff(
                        expected.splitlines(True), actual.splitlines(True)
                    )
                )
            )
        print("V2 golden Telegram filters passed")
