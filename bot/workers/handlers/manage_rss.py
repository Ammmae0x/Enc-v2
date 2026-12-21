"""Telegram RSS subscription, list, inspect, edit, and delete handlers."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from bot.utils.rss_utils import persist_rss_locked

_RSS_SAVE_ERROR = "Failed to persist RSS changes. Subscriptions unchanged."


@asynccontextmanager
async def _rss_write(event, lock):
    try:
        async with lock:
            yield
    except asyncio.CancelledError:
        try:
            await event.reply(_RSS_SAVE_ERROR)
        except Exception:
            pass
        raise


async def rss_handler(event, args, client):
    """
    Base command for rss:
        *Arguments:
            -d (TITLE): To delete already an subscribed feed.
            -e (TITLE): To edit configurations for already subscribed rss feed.
            -g (TITLE, AMOUNT): To get previous feeds for given TITLE. (Amount corresponds to AMOUNT)
            -l (NO REQUIRED ARGS) To list subscribed feeds.
            -s (TITLE, LINK): To subscribe an rss feed.

        for additional help send the above arguments with -h/--help or without additional params.
        *listed in the order priority.
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    arg, args = facade.get_args(
        ["-d", "store_true"],
        ["-e", "store_true"],
        ["-g", "store_true"],
        ["-l", "store_true"],
        ["-s", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.d or arg.e or arg.g or arg.l or arg.s):
        return await facade.avoid_flood(event.reply, f"`{facade.rss_handler.__doc__}`")
    if arg.d:
        await facade.event_handler(
            event, facade.del_rss, client, True, default_args=args, use_default_args=True
        )
    elif arg.e:
        await facade.event_handler(
            event, facade.rss_editor, client, True, default_args=args, use_default_args=True
        )
    elif arg.g:
        await facade.event_handler(
            event, facade.rss_get, client, True, default_args=args, use_default_args=True
        )
    elif arg.l:
        await facade.event_handler(
            event, facade.rss_list, client, default_args=args, use_default_args=True
        )
    elif arg.s:
        await facade.event_handler(
            event, facade.rss_sub, client, True, default_args=args, use_default_args=True
        )

async def rss_list(event, args, client):
    """
    Get list of subscribed rss feeds
        Args:
            None.
        Returns:
            List of subscribed rss feeds.
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return
    async with facade.rss_dict_lock:
        rss_items = facade.copy.deepcopy(list(facade._bot.rss_dict.items()))
    if not rss_items:
        return await event.reply("<b> No subscriptions!</b>", parse_mode="html")
    list_feed = ""
    pre_event = event

    def parse_filter(ftr: str):
        if not ftr:
            return None
        return ", ".join(["(" + ", ".join(map(str, sublist)) + ")" for sublist in ftr])

    for i, (title, data) in zip(facade.itertools.count(1), rss_items):
        list_feed += (
            f"\n\n{i}.<b>Title:</b> <code>{facade.html_escape(title)}</code>\n"
            f"<b>Feed Url: </b><code>{facade.html_escape(data['link'])}</code>\n"
        )
        list_feed += f"<b>Chat:</b> <code>{facade.html_escape(data['chat'] or 'Default')}</code>\n"
        list_feed += f"<b>Command:</b> <code>{facade.html_escape(data['command'])}</code>\n"
        list_feed += f"<b>Direct:</b> <code>{facade.html_escape(data.get('direct', True))}</code>\n"
        list_feed += (
            f"<b>Include filter:</b> <code>{facade.html_escape(parse_filter(data['inf']))}</code>\n"
        )
        list_feed += (
            f"<b>Exclude filter:</b> <code>{facade.html_escape(parse_filter(data['exf']))}</code>\n"
        )
        list_feed += f"<b>Paused:</b> <code>{facade.html_escape(data['paused'])}</code>"

    lmsg = await facade.split_text(list_feed.strip("\n"), "\n\n", True)
    for i, msg in zip(facade.itertools.count(1), lmsg):
        msg = f"<b>Your subscriptions</b> #{i}" + msg
        pre_event = await facade.avoid_flood(pre_event.reply, msg, parse_mode="html")
        await facade.asyncio.sleep(1)

async def rss_get(event, args, client):
    """
    Get the links of titles in rss:
    Arguments:
        [Title] - Title used in subscribing rss
        -a [Amount] - Amount of links to grab
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return
    arg, args = facade.get_args(
        "-a",
        ["-g", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not arg.a:
        if len(args.split()) != 2:
            return await event.reply(f"`{facade.rss_get.__doc__}`")
        args, arg.a = args.split()
    if not arg.a.isdigit():
        return await event.reply("Second argument must be a digit.")

    title = args
    count = int(arg.a)
    async with facade.rss_dict_lock:
        data = dict(facade._bot.rss_dict.get(title) or {})
    if not (data and count > 0):
        return await event.reply(f"`{facade.rss_get.__doc__}`")
    try:
        title_esc = facade.html_escape(title)
        imsg = await event.reply(
            f"Getting the last <b>{count}</b> item(s) from {title_esc}...",
            parse_mode="html",
        )
        pre_event = imsg
        from bot.utils.public_http import validate_public_http_url

        feed_url = await facade.asyncio.to_thread(validate_public_http_url, data.get("link"))
        html = await facade.get_html(feed_url)
        rss_d = await facade.sync_to_async(facade.feedparse, html)
        item_info = ""
        for item_num in range(count):
            try:
                link = rss_d.entries[item_num]["links"][1]["href"]
            except IndexError:
                link = rss_d.entries[item_num]["link"]
            item_info += f"<b>Name: </b><code>{facade.html_escape(rss_d.entries[item_num]['title'])}</code>\n"
            item_info += f"<b>Link: </b><code>{facade.html_escape(link)}</code>\n\n"
        for msg in await facade.split_text(item_info, "\n\n"):
            pre_event = await facade.avoid_flood(pre_event.reply, msg, parse_mode="html")
            await facade.asyncio.sleep(2)
        await facade.avoid_flood(
            imsg.edit,
            f"Here are the last <b>{count}</b> item(s) from {title_esc}:",
            parse_mode="html",
        )
    except IndexError:
        await facade.avoid_flood(
            imsg.edit, "Parse depth exceeded. Try again with a lower value."
        )
    except Exception as e:
        await facade.logger(e)
        await facade.avoid_flood(event.reply, f"error! - `{e!s}`")

async def rss_editor(event, args, client):
    """
    Edit subscribed rss feeds!
    simply pass the rss title with the following arguements:
        Additional args:
            -c (/command): command to prefix the rss link
            --exf (what_to_exclude): keyword of words to fiter out*
            --inf (what_to_include): keywords to include*
            --chat (chat_id)* chat to send rss overides RSS_CHAT pass 'default' to reset.
            -p () to pause the rss feed
            -r () to resume the rss feed
            --nodirect () disables rss direct
            --direct () enables rss direct

        *format = "x or y|z"
        *to unset pass 'disable' or 'off'
        where:
            or - means either of both values
            | - means and
        or '.' for current chat
        Returns:
            success message on successfully editing the rss configuration
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return
    arg, args = facade.get_args(
        "-c",
        "-l",
        "--exf",
        "--inf",
        "--chat",
        ["-e", "store_true"],
        ["-p", "store_true"],
        ["-r", "store_true"],
        ["--direct", "store_true"],
        ["--nodirect", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not args:
        return await event.reply("Please pass the title of the rss item to edit")
    rss_missing = False
    async with facade.rss_dict_lock:
        if not facade._bot.rss_dict.get(args):
            rss_missing = True
        else:
            data = {}  # Apply only edited fields to the latest feed under the lock.
    if rss_missing:
        return await event.reply(f"Could not find rss with title - {args}.")
    if not (
        arg.c
        or arg.l
        or arg.exf
        or arg.inf
        or arg.p
        or arg.r
        or arg.chat
        or arg.direct
        or arg.nodirect
    ):
        return await event.reply("Please supply at least one additional arguement.")
    if arg.chat:
        for chat in arg.chat.split():
            chat = chat.split(":")[0]
            if not (chat.lstrip("-").isdigit() or chat.casefold() in ("default", ".")):
                return await facade.avoid_flood(
                    event.reply,
                    f"Chat must be a Telegram chat id (with -100 if a group or channel) or default\nNot '{chat}'",
                )
    if arg.c:
        if not arg.c.startswith("/"):
            return await event.reply("'-c': arguement must start with '/'")
        data["command"] = arg.c
    if arg.l:
        from bot.web.intake import validate_public_http_url

        try:
            data["link"] = validate_public_http_url(arg.l)
        except Exception as exc:
            return await event.reply(f"Invalid RSS URL: {exc}")
    if arg.chat:
        _default = False
        data["chat"] = []
        for chat in arg.chat.split():
            if chat == ".":
                cid = facade.extract_chat_id(event)
                if cid is None:
                    continue
                chat = str(cid)
            if chat.casefold() != "default":
                data["chat"].append(chat)
            else:
                if _default:
                    continue
                data["chat"].append(None)
                _default = True
    if arg.direct and arg.nodirect:
        await facade.avoid_flood(event.reply, "**Warning:** Ignoring '--direct'")
    if arg.direct or arg.nodirect:
        data["direct"] = False if arg.nodirect else arg.direct
    if arg.exf:
        exf_lists = []
        if arg.exf.casefold() not in ("disable", "off"):
            filters_list = arg.exf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                exf_lists.append(y)
        data["exf"] = exf_lists
    if arg.inf:
        inf_lists = []
        if arg.inf.casefold() not in ("disable", "off"):
            filters_list = arg.inf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                inf_lists.append(y)
        data["inf"] = inf_lists
    if arg.p:
        data["paused"] = True
    elif arg.r:
        data["allow_rss_spam"] = True
        data["paused"] = False
    async with _rss_write(event, facade.rss_dict_lock):
        current = facade._bot.rss_dict.get(args)
        if current is not None:
            saved = await persist_rss_locked(args, {**current, **data}, facade.save2db2)
    if current is None:
        return await event.reply(f"Could not find rss with title - {args}.")
    if not saved:
        return await event.reply(_RSS_SAVE_ERROR)
    if arg.r and not arg.p:
        if facade.scheduler.state == 2:
            facade.scheduler.resume()
        elif not facade.scheduler.running:
            facade.schedule_rss()
            facade.scheduler.start()
    await event.reply(
        f"Edited rss configurations for rss feed with title - `{args}` successfully!"
    )

async def del_rss(event, args, client):
    """
    Removes feed with designated title from list of subscribed feeds
        Args:
            TITLE (str): subscribed rss feed title to remove


        Returns:
            Success message on successfull removal
            Not found message if TITLE passed was not found
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return
    rss_missing = False
    async with _rss_write(event, facade.rss_dict_lock):
        if not facade._bot.rss_dict.get(args):
            rss_missing = True
        else:
            saved = await persist_rss_locked(args, None, facade.save2db2)
    if rss_missing:
        return await event.reply(f"'{args}' not found in list of subscribed rss feeds!")
    if not saved:
        return await event.reply(_RSS_SAVE_ERROR)
    msg = f"Succesfully removed '{args}' from subscribed feeds!"
    await event.reply(msg)
    await facade.logger(e=msg)

async def rss_sub(event, args, client):
    """
    Subscribe rss feeds!
    simply pass the rss link with the following arguements:
        Args:
            -t (TITLE): New Title of the subscribed rss feed [Required]
            -c (/command): command to prefix the rss link [Required]

            [Optional]
            --exf (what_to_exclude): keyword of words to fiter out*
            --inf (what_to_include): keywords to include*
            -p () to pause the rss feed
            -r () to resume the rss feed
            --chat (chat_id)* chat to send feeds
            --nodirect () to disable rss message getting passed directly* to bot
            --direct () to enable the above
                if not specified, defaults to RSS_DIRECT env.

        *format = "x or y|z"
        where:
            or - means either of both values
            | - means and
        * --chat:
            also accepts '.' for current chat and 'default' which is the same as not specifying; defaults to RSS_CHAT
            also accepts topics send with '{chat_id}:{topic_id}'
        *only leech and qbleech commands are passed
        Returns:
            success message on successfully editing the rss configuration
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return
    arg, args = facade.get_args(
        "-c",
        "-t",
        "--exf",
        "--inf",
        "--chat",
        ["--direct", "store_true"],
        ["--nodirect", "store_true"],
        ["-p", "store_true"],
        ["-r", "store_true"],
        ["-s", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.c and arg.t and args):
        return await event.reply(f"`{facade.rss_sub.__doc__}`")
    from bot.web.intake import validate_public_http_url

    try:
        feed_link = validate_public_http_url(args)
    except Exception as exc:
        return await event.reply(f"Invalid RSS URL: {exc}")
    title = arg.t
    if not arg.c.startswith("/"):
        return await event.reply("'-c': arguement must start with '/'")
    if arg.chat:
        for chat in arg.chat.split():
            chat = chat.split(":")[0]
            if not (chat.lstrip("-").isdigit() or chat.casefold() in ("default", ".")):
                return await facade.avoid_flood(
                    event.reply,
                    f"Chat must be a Telegram chat id (with -100 if a group or channel) or default\nNot '{chat}'",
                )
    if arg.direct and arg.nodirect:
        await facade.avoid_flood(event.reply, "**Warning:** Ignoring '--direct'")
    async with facade.rss_dict_lock:
        already_subscribed = bool(facade._bot.rss_dict.get(title))
    if already_subscribed:
        return await facade.avoid_flood(
            event.reply,
            f"This title **{title}** has already been subscribed!. **Please choose another title!**",
        )
    chat = []
    if arg.chat:
        _current = False
        _default = False
        for chat_ in arg.chat.split():
            if chat_ == ".":
                if _current:
                    continue
                cid = facade.extract_chat_id(event)
                if cid is None:
                    continue
                chat_ = str(cid)
                _current = True
            if chat_.casefold() != "default":
                chat.append(chat_)
            else:
                if _default:
                    continue
                chat.append(None)
                _default = True
    else:
        chat.append(None)
    inf_lists = []
    exf_lists = []
    if arg.inf:
        filters_list = arg.inf.split("|")
        for x in filters_list:
            y = x.split(" or ")
            inf_lists.append(y)
    if arg.exf:
        filters_list = arg.exf.split("|")
        for x in filters_list:
            y = x.split(" or ")
            exf_lists.append(y)
    if arg.nodirect:
        arg.direct = False
    elif not arg.direct:
        arg.direct = facade.conf.RSS_DIRECT
    msg = ""
    try:
        html = await facade.get_html(feed_link)
        rss_d = await facade.sync_to_async(facade.feedparse, html)
        last_title = rss_d.entries[0]["title"]
        msg += "<b>Subscribed!</b>"
        msg += (
            f"\n<b>Title: </b><code>{facade.html_escape(title)}</code>\n"
            f"<b>Feed Url: </b>{facade.html_escape(feed_link)}"
        )
        msg += f"\n<b>latest record for </b>{facade.html_escape(rss_d.feed.title)}:"
        msg += f"\nName: <code>{facade.html_escape(last_title)}</code>"
        try:
            last_link = rss_d.entries[0]["links"][1]["href"]
        except IndexError:
            last_link = rss_d.entries[0]["link"]
        msg += f"\nLink:- <code>{facade.html_escape(last_link)}</code>"
        msg += f"\n<b>Chat:- </b><code>{facade.html_escape(arg.chat or 'Default')}</code>"
        msg += f"\n<b>Command:- </b><code>{facade.html_escape(arg.c)}</code>"
        msg += f"\n<b>Direct:- </b><code>{facade.html_escape(arg.direct)}</code>"
        msg += f"\n<b>Filters:-</b>\ninf: <code>{facade.html_escape(arg.inf)}</code>\nexf: <code>{facade.html_escape(arg.exf)}</code>"
        is_paused = bool(arg.p and not arg.r)
        msg += f"\n<b>Paused:- </b><code>{is_paused}</code>"
        rss_dup = False
        async with _rss_write(event, facade.rss_dict_lock):
            if facade._bot.rss_dict.get(title):
                rss_dup = True
            else:
                entry = {
                    "link": feed_link,
                    "last_feed": last_link,
                    "last_title": last_title,
                    "chat": chat,
                    "command": arg.c,
                    "direct": arg.direct,
                    "inf": inf_lists,
                    "exf": exf_lists,
                    "paused": is_paused,
                }
                saved = await persist_rss_locked(title, entry, facade.save2db2)
        if rss_dup:
            return await facade.avoid_flood(
                event.reply,
                f"This title **{title}** has already been subscribed!. **Please choose another title!**",
            )
        if not saved:
            return await event.reply(_RSS_SAVE_ERROR)
        await facade.logger(
            e="Rss Feed Added:"
            f"\nby:- {event.sender_id}"
            f"\ntitle:- {title}"
            f"\nlink:- {feed_link}"
            f"\nchat:- {arg.chat}"
            f"\ncommand:- {arg.c}"
            f"\ndirect:- {arg.direct}"
            f"\ninclude filter:- {arg.inf}"
            f"\nexclude filter:- {arg.exf}"
            f"\npaused:- {is_paused}"
        )
    except (IndexError, AttributeError) as e:
        emsg = f"The link: {feed_link} doesn't seem to be a RSS feed or it's region-blocked!"
        return await facade.avoid_flood(event.reply, emsg + "\nError: " + str(e))
    except Exception as e:
        await facade.logger(e)
        return await facade.avoid_flood(event.reply, str(e))
    if msg:
        await facade.avoid_flood(event.reply, msg, parse_mode="html")
    if is_paused:
        return
    if facade.scheduler.state == 2:
        facade.scheduler.resume()
    elif not facade.scheduler.running:
        facade.schedule_rss()
        facade.scheduler.start()
