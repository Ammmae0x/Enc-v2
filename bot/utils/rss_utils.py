import asyncio
import copy

from feedparser import parse as feedparse

from bot import pyro, rss_dict_lock
from bot.config import _bot, conf
from bot.workers.auto.schedule import addjob, scheduler
from bot.workers.handlers.queue import enleech, enleech2

from .bot_utils import check_cmds, get_html, pause, rm_pause, track_background_task
from .db_utils import save2db2
from .log_utils import log
from .msg_utils import send_rss


async def rss_monitor():
    """
    An asynchronous function to get rss links
    """
    if not conf.RSS_CHAT or str(conf.RSS_CHAT).strip() == "0":
        log(e="RSS_CHAT not added! Shutting down rss scheduler...")
        scheduler.shutdown(wait=False)
        return
    async with rss_dict_lock:
        feed_items = copy.deepcopy(list(_bot.rss_dict.items()))
    if len(feed_items) == 0:
        scheduler.pause()
        return
    pause(status="rss")
    all_paused = True
    try:
        for title, data in feed_items:
            try:
                if data.get("paused"):
                    continue
                html = await get_html(data["link"])
                if not html:
                    all_paused = False
                    continue
                rss_d = feedparse(html)
                if not rss_d or not getattr(rss_d, "entries", None):
                    all_paused = False
                    continue
                try:
                    last_link = rss_d.entries[0]["links"][1]["href"]
                except (IndexError, KeyError, TypeError):
                    last_link = rss_d.entries[0]["link"]
                finally:
                    all_paused = False
                last_title = rss_d.entries[0]["title"]
                if data["last_feed"] == last_link or data["last_title"] == last_title:
                    continue
                if not _bot.rss_ran_once:
                    data["allow_rss_spam"] = True
                feed_count = 0
                feed_list = []
                while True:
                    try:
                        item_title = rss_d.entries[feed_count]["title"]
                        try:
                            url = rss_d.entries[feed_count]["links"][1]["href"]
                        except (IndexError, KeyError, TypeError):
                            url = rss_d.entries[feed_count]["link"]
                        if data["last_feed"] == url or data["last_title"] == item_title:
                            break
                    except IndexError:
                        log(
                            e=f"Reached Max index no. {feed_count} for this feed: {title}. Maybe you need to use less RSS_DELAY to not miss some torrents"
                        )
                        if not data.get("allow_rss_spam"):
                            log(e="Due to spam prevention, RSS feed has been reset.")
                            feed_list = []
                        break
                    parse = True
                    for flist in data.get("inf") or []:
                        if all(x not in item_title.lower() for x in flist):
                            parse = False
                            break
                    if parse:
                        for flist in data.get("exf") or []:
                            if any(x in item_title.lower() for x in flist):
                                parse = False
                                break
                    if not parse:
                        feed_count += 1
                        continue
                    cmd = data["command"].split(maxsplit=1)
                    cmd.insert(1, url)
                    feed_msg = " ".join(cmd)
                    if not feed_msg.startswith("/"):
                        feed_msg = f"/{feed_msg}"
                    feed_list.append(feed_msg)
                    feed_count += 1
                for feed_msg in reversed(feed_list):
                    event = await send_rss(feed_msg, data["chat"])
                    if event and data.get("direct", True):
                        await fake_event_handler(event)
                    await asyncio.sleep(1)
                rss_snapshot = None
                async with rss_dict_lock:
                    if title in _bot.rss_dict:
                        _bot.rss_dict[title].update(
                            {
                                "allow_rss_spam": False,
                                "last_feed": last_link,
                                "last_title": last_title,
                            }
                        )
                        rss_snapshot = copy.deepcopy(_bot.rss_dict)
                if rss_snapshot is not None:
                    await save2db2(rss_snapshot, "rss")
                log(e=f"Feed Name: {title}")
                log(e=f"Last item: {last_link}")
            except Exception as e:
                log(e=f"{e} - Feed Name: {title} - Feed Link: {data['link']}")
                continue
    finally:
        await rm_pause("rss")
    if all_paused:
        scheduler.pause()
        log(e="No active rss feed\nRss Monitor has been paused!")
    elif not _bot.rss_ran_once:
        _bot.rss_ran_once = True


async def fake_event_handler(event):
    """
    Passes the rss message to the bot as a new event.
        Args:
            event (telethon.events): _description_
    """
    command, args = event.text.split(maxsplit=1)
    if not check_cmds(command, "/l", "/ql", "/qbleech", "/leech"):
        return
    if check_cmds(command, "/l", "/leech"):
        track_background_task(enleech(event, args, pyro, True), name="rss_enleech")
    elif check_cmds(command, "/ql", "/qbleech"):
        track_background_task(enleech2(event, args, pyro, True), name="rss_enleech2")
    await asyncio.sleep(3)


def schedule_rss():
    addjob(conf.RSS_DELAY, rss_monitor)


schedule_rss()
# scheduler.start()
