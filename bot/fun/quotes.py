import time

from .emojis import enmoji


def __getattr__(name: str):
    if name == "RandomWords":
        from random_word import RandomWords

        globals()["RandomWords"] = RandomWords
        return RandomWords
    if name == "quote":
        from quote import quote

        globals()["quote"] = quote
        return quote
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def enquotes():
    rw_cls = globals().get("RandomWords") or __getattr__("RandomWords")
    quote_fn = globals().get("quote") or __getattr__("quote")

    em = enmoji()
    res = ""
    output = ""
    start = time.time()
    attempts = 0
    max_attempts = 3
    while not res and attempts < max_attempts:
        attempts += 1
        try:
            if (time.time() - start) >= 4:
                return f"{em} **Nubuki-all:** `The feature 'quote' is currently broken, and has therefore been temporarily disabled.`"
            r = rw_cls()
            w = r.get_random_word()
            res = quote_fn(w, limit=1)
            if res:
                result = res[-1]["quote"]
                result2 = res[-1]["author"]
                output = (result[:2045] + "…") if len(result) > 2046 else result
                output = f"{em} **{result2}:** `{output}`"
        except Exception:
            if attempts < max_attempts:
                time.sleep(0.25)
    return output or f"{em} **Nubuki-all:** `The feature 'quote' is currently unavailable.`"
