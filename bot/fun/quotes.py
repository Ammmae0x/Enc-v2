import time

from quote import quote
from random_word import RandomWords

from .emojis import enmoji


def enquotes():
    em = enmoji()
    res = str()
    output = ""
    start = time.time()
    attempts = 0
    max_attempts = 3
    while not res and attempts < max_attempts:
        attempts += 1
        try:
            if (time.time() - start) >= 4:
                return f"{em} **Nubuki-all:** `The feature 'quote' is currently broken, and has therefore been temporarily disabled.`"
            r = RandomWords()
            w = r.get_random_word()
            res = quote(w, limit=1)
            if res:
                result = res[-1]["quote"]
                result2 = res[-1]["author"]
                output = (result[:2045] + "…") if len(result) > 2046 else result
                output = f"{em} **{result2}:** `{output}`"
        except Exception:
            if attempts < max_attempts:
                time.sleep(0.25)
    return output or f"{em} **Nubuki-all:** `The feature 'quote' is currently unavailable.`"
