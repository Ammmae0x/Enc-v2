import asyncio
import copy
import io
import time

from bot import pyro, rss_dict_lock
from bot.config import _bot, conf
from bot.workers.auto.schedule import addjob, scheduler
from bot.workers.handlers.queue import enleech, enleech2

from .bot_utils import (
    acquire_pause_lease,
    check_cmds,
    get_html,
    release_pause_lease,
    sync_to_async,
    track_background_task,
)
from .db_utils import save2db2
from .log_utils import log
from .msg_utils import send_rss


def feedparse(src, *args, **kwargs):
    from feedparser import parse

    if isinstance(src, (str, bytes)):
        src = io.BytesIO(src.encode("utf-8") if isinstance(src, str) else src)
    return parse(src, *args, **kwargs)

RSS_JOB_ID = "0"
_rss_poll_slot = asyncio.Lock()
_lookup_retries: dict[str, tuple[dict, float, int]] = {}
_retry_clock = time.monotonic


def pause_rss_job() -> None:
    try:
        if hasattr(scheduler, "pause_job"):
            scheduler.pause_job(RSS_JOB_ID)
    except Exception:
        pass


def remove_rss_job() -> None:
    try:
        if hasattr(scheduler, "remove_job"):
            scheduler.remove_job(RSS_JOB_ID)
    except Exception:
        pass


def resume_rss_job() -> None:
    try:
        if hasattr(scheduler, "get_job") and scheduler.get_job(RSS_JOB_ID) is not None:
            scheduler.resume_job(RSS_JOB_ID)
        else:
            schedule_rss()
        if not getattr(scheduler, "running", False) and hasattr(scheduler, "start"):
            scheduler.start()
    except Exception:
        pass


async def persist_rss_locked(title, entry, save):
    """Replace or delete one feed while the caller holds rss_dict_lock."""
    previous = _bot.rss_dict.copy()
    if entry is None:
        _bot.rss_dict.pop(title, None)
    else:
        _bot.rss_dict[title] = entry
    committed = False
    try:
        committed = await save(copy.deepcopy(_bot.rss_dict), "rss") is not False
        return committed
    except Exception:
        return False
    finally:
        # Also restore on cancellation, leaving cancellation to the caller.
        if not committed:
            _bot.rss_dict.clear()
            _bot.rss_dict.update(previous)


def rss_entry_link(entry) -> str:
    """Use a downloadable enclosure when present, regardless of link order."""
    for relation in ("enclosure", "alternate"):
        for link in entry.get("links") or ():
            if link.get("rel") == relation and isinstance(link.get("href"), str):
                if href := link["href"].strip():
                    return href
    return str(entry.get("link") or "").strip()


def _matches_rss_cursor(last_feed, last_title, entry_link, entry_title) -> bool:
    """Match an entry against the saved cursor by link first, falling back to title only when link is missing."""
    lf = str(last_feed or "").strip()
    el = str(entry_link or "").strip()
    if lf and el:
        return lf == el
    lt = str(last_title or "").strip()
    et = str(entry_title or "").strip()
    return bool(lt and et and lt == et)


def _entry_matches_cursor(data, entry, link, title) -> bool:
    old_link, old_title = data.get("last_feed"), data.get("last_title")
    if _matches_rss_cursor(old_link, old_title, link, title):
        return True
    # Older versions stored the second href, which may have been the article.
    # Require that exact legacy href and the same title, not the title alone.
    links = entry.get("links") or ()
    if len(links) < 2 or not old_link or not old_title:
        return False
    return (
        bool(link)
        and str(old_link).strip() == str(links[1].get("href") or "").strip()
        and str(old_title).strip() == str(title or "").strip()
    )


def rss_poll_running() -> bool:
    """Shared scheduled/manual poll ownership on the bot event loop."""
    return _rss_poll_slot.locked()


async def rss_monitor():
    """Skip overlapping polls before fetching or delivering any entries."""
    if _rss_poll_slot.locked():
        return
    # On this event loop an uncontended asyncio lock acquires without yielding.
    # Do not queue duplicate checks behind a slow delivery.
    async with _rss_poll_slot:
        await _rss_monitor_once()


async def _rss_monitor_once():
    """Fetch RSS feeds and deliver new entries in cursor order."""
    from bot.web.intake import (
        APIError, RetryableHostnameLookup, resolve_and_validate_public_http_url,
        validate_public_http_url,
    )

    if not conf.RSS_CHAT or str(conf.RSS_CHAT).strip() == "0":
        log(e="RSS_CHAT not added! Removing RSS monitor job (keeping shared scheduler alive)...")
        remove_rss_job()
        return
    async with rss_dict_lock:
        feed_items = [(title, entry, copy.deepcopy(entry)) for title, entry in _bot.rss_dict.items()]
    current_feeds = {title: expected for title, expected, _ in feed_items}
    for title, (entry, _, _) in list(_lookup_retries.items()):
        if current_feeds.get(title) is not entry:
            del _lookup_retries[title]
    if len(feed_items) == 0:
        pause_rss_job()
        return
    pause_tok = acquire_pause_lease(status="rss")
    all_paused = True
    try:
        for title, expected, data in feed_items:
            try:
                if data.get("paused"):
                    continue
                all_paused = False
                _, retry_at, attempts = _lookup_retries.get(title, (expected, 0, 0))
                if _retry_clock() < retry_at:
                    continue
                feed_url = validate_public_http_url(data.get("link"))
                html = await get_html(feed_url)
                if not html:
                    continue
                rss_d = await sync_to_async(feedparse, html)
                if not rss_d or not getattr(rss_d, "entries", None):
                    continue
                latest = rss_d.entries[0]
                last_link = rss_entry_link(latest)
                last_title = latest.get("title", "")

                async def _persist_rss_cursor(cur_link, cur_title, *, delivered=False):
                    nonlocal expected
                    async with rss_dict_lock:
                        current = _bot.rss_dict.get(title)
                        if current is not expected:
                            # Preserve progress for a delivery already in flight when paused.
                            if not delivered or current != dict(expected, paused=True):
                                return False
                        elif current.get("paused") and not delivered:
                            return False
                        entry = dict(current, allow_rss_spam=False, init_cursor_only=False,
                                     last_feed=cur_link, last_title=cur_title)
                        if not await persist_rss_locked(title, entry, save2db2):
                            raise RuntimeError("Failed to persist RSS cursor")
                        expected = entry
                        return not entry.get("paused")

                if data.get("init_cursor_only"):
                    await _persist_rss_cursor(last_link, last_title)
                    continue
                if _entry_matches_cursor(data, latest, last_link, last_title):
                    continue
                allow_spam = bool(data.get("allow_rss_spam") or not _bot.rss_ran_once)
                feed_count = 0
                feed_list = []
                lookup_failed = False
                while True:
                    try:
                        entry = rss_d.entries[feed_count]
                        item_title = entry.get("title", "")
                        url = rss_entry_link(entry)
                        if _entry_matches_cursor(data, entry, url, item_title):
                            break
                    except IndexError:
                        log(
                            e=f"Reached Max index no. {feed_count} for this feed: {title}. Maybe you need to use less RSS_DELAY to not miss some torrents"
                        )
                        if not allow_spam:
                            log(e="Due to spam prevention, RSS feed has been reset.")
                            feed_list = []
                        break
                    if not url:
                        feed_count += 1
                        continue
                    safe_url = _validate_rss_entry_link(url, validate_public_http_url)
                    if safe_url and not safe_url.lower().startswith("magnet:?"):
                        try:
                            safe_url = await resolve_and_validate_public_http_url(
                                safe_url, fail_closed_on_dns_error=True
                            )
                        except RetryableHostnameLookup:
                            count = min(attempts + 1, 7)
                            _lookup_retries[title] = (expected, _retry_clock() + min(300, 5 * 2 ** (count - 1)), count)
                            lookup_failed = True
                            break
                        except (ValueError, APIError):
                            safe_url = None
                    if not safe_url:
                        log(e=f"Skipped unsafe RSS entry link in feed {title}")
                        feed_count += 1
                        continue
                    title_low = str(item_title or "").lower()
                    parse = True
                    for flist in data.get("inf") or []:
                        if all(str(x).lower() not in title_low for x in flist):
                            parse = False
                            break
                    if parse:
                        for flist in data.get("exf") or []:
                            if any(str(x).lower() in title_low for x in flist):
                                parse = False
                                break
                    if not parse:
                        feed_count += 1
                        continue
                    cmd = data["command"].split(maxsplit=1)
                    cmd.insert(1, safe_url)
                    feed_msg = " ".join(cmd)
                    if not feed_msg.startswith("/"):
                        feed_msg = f"/{feed_msg}"
                    feed_list.append((safe_url, item_title, feed_msg))
                    feed_count += 1

                if lookup_failed:
                    continue
                _lookup_retries.pop(title, None)
                for entry_link, entry_title, feed_msg in reversed(feed_list):
                    async with rss_dict_lock:
                        if _bot.rss_dict.get(title) is not expected or expected.get("paused"):
                            break
                    event = await send_rss(feed_msg, data["chat"])
                    if not event:
                        raise RuntimeError("RSS delivery failed, retaining previous cursor")
                    if data.get("direct", True):
                        if entry_title:
                            try:
                                event._rss_entry_title = str(entry_title).strip()
                            except (AttributeError, TypeError):
                                pass
                        enqueued = await fake_event_handler(event)
                        if enqueued is False:
                            raise RuntimeError("RSS enqueue failed, retaining previous cursor")
                    if not await _persist_rss_cursor(entry_link, entry_title, delivered=True):
                        break
                    await asyncio.sleep(1)
                else:
                    if await _persist_rss_cursor(last_link, last_title):
                        log(e=f"Feed Name: {title}")
                        log(e=f"Last item: {last_link}")
            except Exception as e:
                log(e=f"{e} - Feed Name: {title} - Feed Link: {data['link']}")
                continue
    finally:
        await release_pause_lease(pause_tok)
    if all_paused:
        # The paused snapshot may be stale after awaiting lease release.
        async with rss_dict_lock:
            if all(entry.get("paused") for entry in _bot.rss_dict.values()):
                pause_rss_job()
                log(e="No active rss feed\nRss Monitor job has been paused!")
    elif not _bot.rss_ran_once:
        _bot.rss_ran_once = True


async def fake_event_handler(event):
    """
    Passes the rss message to the bot as a new event and awaits enqueue confirmation.
        Args:
            event (telethon.events): _description_
    """
    command, args = event.text.split(maxsplit=1)
    if not check_cmds(command, "/l", "/ql", "/qbleech", "/leech"):
        return False
    if check_cmds(command, "/l", "/leech"):
        task = track_background_task(enleech(event, args, pyro, True), name="rss_enleech")
    elif check_cmds(command, "/ql", "/qbleech"):
        task = track_background_task(enleech2(event, args, pyro, True), name="rss_enleech2")
    else:
        return False
    result = await task
    if result is False:
        raise RuntimeError("RSS enqueue failed")
    return True


def _validate_rss_entry_link(raw_url, validate_http_fn) -> str | None:
    if not isinstance(raw_url, str):
        return None
    url = raw_url.strip()
    if not url or url.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return None
    if url.lower().startswith("magnet:?"):
        return url
    try:
        return validate_http_fn(url)
    except Exception:
        return None


def schedule_rss():
    addjob(conf.RSS_DELAY, rss_monitor)


schedule_rss()
# scheduler.start()
