import time
import asyncio

from quote import quote
from random_word import RandomWords

from .emojis import enmoji
from bot.utils.bot_utils import sync_to_async


async def enquotes():
    em = enmoji()
    res = str()
    start = time.time()
    while not res:
        try:
            if (time.time() - start) >= 20:
                return f"{em} **Nubuki-all:** `The feature 'quote' is currently broken, and has therefore been temporarily disabled.`"
            r = RandomWords()
            w = await sync_to_async(r.get_random_word)
            res = await sync_to_async(quote, w, limit=1)
            if res:
                result = res[-1]["quote"]
                result2 = res[-1]["author"]
                output = (result[:2045] + "…") if len(result) > 2046 else result
                output = f"{em} **{result2}:** `{output}`"
        except Exception:
            await asyncio.sleep(0.5)
    return output
