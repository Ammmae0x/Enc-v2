from bot.utils.file_io import file_io
import os
import shlex
import shutil

from bot import (
    Button,
    asyncio,
    home_dir,
    itertools,
    log_file_name,
    pyro_errors,
    thumb,
    time,
)
from bot.fun.emojis import enmoji
from bot.utils.ani_utils import airing_anim, anime_arch, custcap, dynamicthumb, parse
from bot.utils.bot_utils import (
    code,
    decode,
    get_f,
    get_filename,
    hbs,
    is_magnet,
    is_supported_file,
    is_url,
    is_video_file,
    split_text,
    sync_to_async,
    u_cancelled,
    video_mimetype,
)
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    avoid_flood,
    edit_message,
    extract_chat_id,
    extract_message_id,
    get_args,
    get_message_from_link,
    reply_message,
    report_encode_status,
    report_failed_download,
    try_delete,
    turn,
    user_is_allowed,
    user_is_dev,
    user_is_owner,
    wait_for_turn,
    waiting_for_turn,
)
from bot.utils.os_utils import (
    check_ext,
    dir_exists,
    file_exists,
    info,
    pos_in_stm,
    read_filtered_log_lines,
    read_last_n_lines,
    s_remove,
    safe_join_under,
    safe_resolve_under,
    sanitize_filename,
    size_of,
    summarize_log_file,
)
from bot.utils.tg_gate import tg_gate
from bot.utils.ui_utils import clamp_html_utf16, expandable_quote, html_escape
from bot.workers.downloaders.dl_helpers import (
    get_leech_name,
    get_torrent,
    rm_leech_file,
)
from bot.workers.downloaders.download import Downloader as downloader
from bot.workers.encoders.encode import Encoder as encoder
from bot.workers.uploaders.upload import Uploader as uploader

thumb3 = "thumb3.jpg"
aria2_err_msg = "`An error with aria2 occurred`"
no_fl_spt_msg = "`File is not a video.`"
not_vid_msg = "`Batches and Non-videos not supported`"


async def _validate_media_link(event, link):
    if not str(link or "").strip().lower().startswith(("http://", "https://")):
        return link
    from bot.web.intake import resolve_and_validate_public_http_url

    try:
        return await resolve_and_validate_public_http_url(link, fail_closed_on_dns_error=True)
    except Exception as exc:
        await event.reply(f"Media URL rejected: {exc}")
        return None


def _parse_logs_command(args: str) -> tuple[str, int, str]:
    """Parse `/logs` arguments into `(mode, count, query)`.

    Supported modes:
      - `tail`: `-t [N]` or bare integer `N` (default N=30)
      - `errors`: `-e [N]` / `--errors [N]` (default N=40)
      - `grep`: `-g <query>` / `--grep <query>` (returns last 30 matches)
      - `summary`: `-s` / `--summary`
      - `help`: unrecognized flag
    """
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    if not tokens:
        return "file", 0, ""

    first = tokens[0]
    low = first.lower()
    if low in ("-s", "--summary"):
        return "summary", 0, ""
    if low in ("-err", "--err", "--err-ring", "--ring"):
        count = 20
        if len(tokens) > 1 and tokens[1].isdigit():
            count = max(1, min(100, int(tokens[1])))
        return "err_ring", count, ""
    if low in ("-e", "--errors"):
        count = 40
        if len(tokens) > 1 and tokens[1].isdigit():
            count = max(1, min(300, int(tokens[1])))
        return "errors", count, ""
    if low in ("-g", "--grep"):
        query = " ".join(tokens[1:]).strip()
        return ("grep", 30, query) if query else ("help", 0, "")
    if low in ("-t", "--tail"):
        count = 30
        if len(tokens) > 1 and tokens[1].isdigit():
            count = max(1, min(300, int(tokens[1])))
        return "tail", count, ""
    if low.startswith("-t") and low[2:].isdigit():
        return "tail", max(1, min(300, int(low[2:]))), ""
    if first.isdigit():
        return "tail", max(1, min(300, int(first))), ""
    return "help", 0, ""


def _log_html_chunks(raw: str) -> list[str]:
    """Escape whole source characters, never split a Telegram HTML entity."""
    limit = 3400
    chunks = []
    start = used = 0
    for i, char in enumerate(raw):
        # html_escape uses quote=False; these are its only substitutions.
        units = 5 if char == "&" else 4 if char in "<>" else 2 if ord(char) > 0xFFFF else 1
        if used + units > limit:
            chunks.append(html_escape(raw[start:i]))
            start, used = i, 0
        used += units
    if start < len(raw):
        chunks.append(html_escape(raw[start:]))
    return chunks


async def _send_log_chunks(event, title_html: str, body: str) -> None:
    """Send log slices safely split inside `<pre><code>` blocks."""
    raw = (body or "").strip()
    # Search phrases can be long and expand when escaped. Leave room for
    # the page counter and the code block within Telegram's message limit.
    title_html = clamp_html_utf16(title_html, 500)
    if not raw:
        await reply_message(
            event,
            f"{title_html}\n<i>No matching log lines found.</i>",
            quote=True,
            parse_mode="html",
        )
        return

    chunks = _log_html_chunks(raw)
    pre_event = event
    total = len(chunks)
    for idx, chunk in enumerate(chunks, 1):
        hdr = f"{title_html}" if total == 1 else f"{title_html} <i>({idx}/{total})</i>"
        msg_html = f"{hdr}\n<pre><code>{chunk}</code></pre>"
        sent_msg = await reply_message(
            pre_event,
            msg_html,
            quote=True,
            parse_mode="html",
        )
        if sent_msg is not None:
            pre_event = sent_msg
        if idx < total:
            await asyncio.sleep(1.5)


async def getlogs(event, args, client):
    """
    Inspect or upload bot logs:
      `/logs` -> Upload full log file
      `/logs -t [N]` -> Last N lines (default 30)
      `/logs -e [N]` -> Last N warnings / errors / tracebacks (default 40)
      `/logs -g <query>` -> Search log lines matching <query>
      `/logs -s` -> Summary statistics & latest issues
    """
    user = event.sender_id
    if not (user_is_dev(user) or user_is_owner(user)):
        return await event.delete()

    cleaned_args = (args or "").strip()
    if not cleaned_args:
        return await event.reply(file=log_file_name, force_document=True)

    mode, count, query = _parse_logs_command(cleaned_args)

    if mode == "summary":
        st = await sync_to_async(summarize_log_file, log_file_name, 5)
        if not st.get("exists"):
            return await reply_message(event, "<b>📄 Log Summary:</b> Log file not found.", quote=True, parse_mode="html")
        lines = [
            "<b>📊 Bot Log Summary</b>",
            f"<b>• File:</b> <code>{html_escape(log_file_name)}</code> ({html_escape(hbs(st['size_bytes']))})",
            f"<b>• Lines:</b> <code>{st['total_lines']}</code> | <b>INFO:</b> <code>{st['info_count']}</code>",
            f"<b>• WARN:</b> <code>{st['warning_count']}</code> | <b>ERROR:</b> <code>{st['error_count']}</code> | <b>CRITICAL:</b> <code>{st['critical_count']}</code>",
        ]
        recent = st.get("recent_issues") or []
        if recent:
            lines.append("")
            lines.append(f"<b>⚠️ Recent Issues ({len(recent)}):</b>")
            lines.append(expandable_quote("\n".join(recent)))
        return await reply_message(event, "\n".join(lines), quote=True, parse_mode="html")

    if mode == "err_ring":
        from bot.utils.log_utils import format_error_ring_html

        card_html = format_error_ring_html(limit=count)
        return await reply_message(event, card_html, quote=True, parse_mode="html")

    if mode == "errors":
        text, total_matches = await sync_to_async(
            read_filtered_log_lines,
            log_file_name,
            mode="errors",
            limit=count,
        )
        hdr = f"<b>🚨 Recent Log Errors/Warnings</b> (showing last ≤{count}, total matched: <code>{total_matches}</code>)"
        return await _send_log_chunks(event, hdr, text)

    if mode == "grep":
        text, total_matches = await sync_to_async(
            read_filtered_log_lines,
            log_file_name,
            mode="grep",
            query=query,
            limit=count,
        )
        hdr = f"<b>🔎 Log Search:</b> <code>{html_escape(query)}</code> (matches: <code>{total_matches}</code>)"
        return await _send_log_chunks(event, hdr, text)

    if mode == "tail":
        text = await sync_to_async(read_last_n_lines, log_file_name, count)
        hdr = f"<b>📄 Tail Logs</b> (last <code>{count}</code> lines)"
        return await _send_log_chunks(event, hdr, text)

    usage = (
        "<b>📄 /logs Usage</b>\n"
        "• <code>/logs</code> — Upload full log file\n"
        "• <code>/logs -t [N]</code> — Last N lines (default 30)\n"
        "• <code>/logs -err [N]</code> — Live 100-entry WARNING/ERROR ring card (default 20)\n"
        "• <code>/logs -e [N]</code> — File warnings, errors &amp; tracebacks (default 40)\n"
        "• <code>/logs -g &lt;query&gt;</code> — Filter matching lines\n"
        "• <code>/logs -s</code> — Log summary &amp; recent issues"
    )
    return await reply_message(event, usage, quote=True, parse_mode="html")


async def getthumb(event, args, client):
    """Dumps all available thumbnails"""
    if not user_is_allowed(event.sender_id):
        return await try_delete(event)
    thumb2 = "thumb2.jpg"
    thumbs = []
    for thum in (thumb, thumb2, thumb3):
        if await file_io(file_exists, thum):
            thumbs.append(thum)

    if not thumbs:
        return await reply_message(
            event,
            "<b>ℹ️ No thumbnails saved.</b>\n"
            "Send any photo to set a custom thumbnail, or use <code>/delthumb</code> to clear it.",
            quote=True,
            parse_mode="html",
        )

    for thum, no in zip(thumbs, itertools.count(1)):
        cap = f"**Your Current Thumbnail. #{no}**"
        await event.client.send_file(
            event.chat_id,
            file=thum,
            force_document=False,
            caption=cap,
        )


async def en_download(event, args, client):
    """
    Downloads the replied message: to a location (specified) locally
    Available arguments:
      End the args with '/' to specify the folder in which to download and let the bot use its filename
      or:
        --dir DIR (Must be in double quotes.)
        --home (To download to current working directory.)
      --cap (To use download with caption instead of filename.)
      if no other arg is given after dir, bot automatically downloads to given dir with default filename instead.

      *path specified directly will be downloaded as a subdir to download folder
    """
    if not user_is_owner(event.sender_id):
        return await event.delete()
    if not event.is_reply:
        return await event.reply("`Reply to a file or link to download it`")
    e = None
    d_id = None
    try:
        _dir = None
        loc = None
        link = None
        rep_event = await event.get_reply_message()
        if not rep_event:
            return await event.reply("`Could not fetch replied message.`")
        message = await client.get_messages(event.chat_id, int(rep_event.id))
        if not message or getattr(message, "empty", False) is True:
            return await event.reply("`Could not fetch replied message.`")
        if message.text and not (is_url(message.text) or is_magnet(message.text)):
            return await message.reply("`Not a valid link`")
        if message.text:
            link = await _validate_media_link(event, message.text)
            if not link:
                return
        e = await message.reply(f"{enmoji()} `Downloading…`")
        if args is not None:
            arg, args = get_args(
                ["--home", "store_true"],
                ["--cap", "store_true"],
                "--dir",
                to_parse=args,
                get_unknown=True,
            )
            args = (args or "").strip()
            if args.endswith("/"):
                _dir = args
            else:
                loc = args
            if arg.home:
                _dir = home_dir
            elif arg.dir:
                _dir = arg.dir
            if arg.cap and not message.text:
                loc = str(message.caption or "").replace("/", " ").replace("\\", " ")
        if not loc:
            loc = (
                getattr(getattr(rep_event, "file", None), "name", None)
                or get_filename(message)
                if not link
                else link
            )
        _dir = "downloads/" if not _dir else _dir
        _dir += "" if _dir.endswith("/") else "/"
        try:
            safe_resolve_under(".", _dir.rstrip("/") or ".")
            if not link:
                f_loc_checked = safe_join_under(_dir, loc)
            else:
                f_loc_checked = None
        except ValueError as path_err:
            return await edit_message(
                e,
                f"`Invalid path rejected: {path_err}`",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
        await try_delete(event)
        d_id = f"{e.chat.id}:{e.id}"
        download = downloader(_id=d_id, uri=link, folder=_dir)
        await download.start(loc, 0, message, e)
        if download.is_cancelled or download.download_error:
            return await report_failed_download(
                download, e, download.file_name, event.sender_id
            )
        f_loc = f_loc_checked if not link else safe_join_under(_dir, download.file_name)
        await edit_message(
            e,
            f"__Saved to__ `{f_loc}` __successfully!__",
            buttons=[],
            force=True,
            min_interval=0.0,
        )
    except Exception as _exc:
        await logger(_exc)
        try:
            if e:
                await edit_message(
                    e,
                    f"`❌ Download failed: {str(_exc).replace('`', '')[:300]}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
        except Exception:
            pass
    finally:
        if d_id:
            while d_id in u_cancelled():
                u_cancelled().remove(d_id)


async def getminfo(event, args, client):
    """
    Downloads the replied message and gets its media info.
    Available arguments:
        -c: to treat caption as filename
        -f or --full: To get a more verbose media info
        text: Treat text as filename
    """
    if not user_is_allowed(event.sender_id):
        return await event.delete()
    if not event.is_reply:
        return await event.reply("`Reply to a file or link to get the media info`")
    e = None
    d_id = None
    try:
        _dir = f"minfo/{event.chat_id}:{event.id}/"
        download = None
        downloaded = None
        full = None
        loc = None
        link = None
        rep_event = await event.get_reply_message()
        if not rep_event:
            return await event.reply("`Could not fetch replied message.`")
        message = await client.get_messages(event.chat_id, int(rep_event.id))
        if not message or getattr(message, "empty", False) is True:
            return await event.reply("`Could not fetch replied message.`")
        if message.text and not (is_url(message.text) or is_magnet(message.text)):
            return await message.reply("`Not a valid link`")
        if message.text:
            link = await _validate_media_link(event, message.text)
            if not link:
                return
        e = await message.reply(f"{enmoji()} `Downloading…`")
        if args:
            arg, args = get_args(
                ["-c", "store_true"],
                ["-f", "store_true"],
                ["--full", "store_true"],
                to_parse=args,
                get_unknown=True,
            )
            if arg.c and not message.text:
                loc = message.caption
            elif args:
                loc = args
            full = arg.f or arg.full
        if not loc:
            loc = (
                getattr(getattr(rep_event, "file", None), "name", None)
                or get_filename(message)
                if not link
                else link
            )
        await try_delete(event)
        d_id = f"{e.chat.id}:{e.id}"
        download = downloader(_id=d_id, uri=link, folder=_dir)
        downloaded = await download.start(loc, 0, message, e)
        if download.is_cancelled or download.download_error:
            return await report_failed_download(
                download, e, download.file_name, event.sender_id
            )
        f_loc = download.path or ((_dir + download.file_name) if download.file_name else None)
        if not f_loc:
            return await edit_message(
                e,
                "__Download did not produce a valid file path.__",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
        disp_fn = download.file_name or os.path.basename(f_loc)
        await edit_message(
            e,
            f"__Generating media info for__ `{f_loc}` __…__",
            buttons=[],
            force=True,
            min_interval=0.0,
        )
        m_info = await info(f_loc, full)
        if not m_info:
            return await edit_message(
                e,
                f"__Generating media info for__ `{f_loc}` __failed!__",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
        await edit_message(
            e,
            f"Mediainfo for: **[{disp_fn}]({m_info})**",
            buttons=[],
            force=True,
            min_interval=0.0,
        )
    except Exception as _exc:
        await logger(_exc)
        try:
            if e:
                await edit_message(
                    e,
                    f"`❌ MediaInfo failed: {str(_exc).replace('`', '')[:300]}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
        except Exception:
            pass
    finally:
        if d_id:
            while d_id in u_cancelled():
                u_cancelled().remove(d_id)
        if download and downloaded:
            await download.clean_download()
        if _dir and await file_io(os.path.isdir, _dir):
            from bot.utils.os_utils import async_rmtree

            await async_rmtree(_dir)


async def en_rename(event, args, client):
    """
    Reply to a file/link to download,rename and upload it.

    Available flags:
    -np - disables anilist parsing.
    -e {emoji} customize emoji in caption
    -q {quality} quality in codec
    -tc {caption type} specify type in caption
    -tf {file tag} specify file language tag.
    -v {int} specify a number for versionimg
    --force force rename a file to a specified filename and file type.

    To define file name send any of the below as arguments:
    "file_name" > str - custom name to rename to (if parsing is enabled this is parsed too)
    0 > int - get file name from caption.
    """
    turn_id = f"{event.chat_id}:{event.id}"
    user = event.sender_id
    if not user_is_owner(user):
        return await event.delete()
    if not event.is_reply:
        return await event.reply("`Reply to a file to rename it`")
    d_id = None
    try:
        download = None
        downloaded = None
        link = None
        loc_cleanup = None
        thumb_cleanup = None
        _parse = True
        work_folder = "temp/"
        _em = _forced = _q = _tc = _tf = _v = None
        rep_event = await event.get_reply_message()
        if not rep_event:
            return await event.reply("`Replied message could not be found.`")
        message = await client.get_messages(event.chat_id, int(rep_event.id))
        if not message:
            return await event.reply("`Replied message could not be loaded.`")
        if message.text and not (is_url(message.text) or is_magnet(message.text)):
            return await message.reply("`Not a valid link.`")
        elif not (message.text or message.document or message.video):
            return await message.reply("`Kindly Reply to a link/video.`")
        if message.text:
            link = await _validate_media_link(event, message.text)
            if not link:
                return
        if args:
            arg, args = get_args(
                ["--force", "store_true"],
                ["-np", "store_false"],
                "-e",
                "-q",
                "-tc",
                "-tf",
                "-v",
                to_parse=args,
                get_unknown=True,
            )
            _parse = arg.np if not arg.force else False
            _em = arg.e
            _forced = args if arg.force else None
            _q = arg.q
            _tc = arg.tc
            _tf = arg.tf
            _v = arg.v
        if not args and not link:
            loc = getattr(getattr(rep_event, "file", None), "name", None) or get_filename(message)
            if _forced:
                return await event.reply("**Force rename to what exactly?**")
        elif args == "0" and not link:
            loc = message.caption
            _forced = loc if _forced else None
        elif not link:
            loc = check_ext(args)
        if not link:
            __loc = loc
            __out, __none = await parse(
                loc, anilist=_parse, folder=work_folder, direct=_forced
            )
        else:
            file = await get_leech_name(link)
            if file.error:
                return await rep_event.reply(f"`{file.error}`")
            if not is_video_file(file.name):
                error = not_vid_msg
                return await rep_event.reply(error)
            __loc = __out = file.name
        _f = await file_io(get_f)
        turn().append(turn_id)
        if waiting_for_turn():
            w_msg = await message.reply(
                "`Waiting till previous process gets completed.`"
            )
            go_ahead = await wait_for_turn(turn_id, w_msg)
            if not go_ahead:
                return
        loc = sanitize_filename(__out)
        e = await message.reply(f"{enmoji()} `Downloading to {loc}…`")
        await asyncio.sleep(5)
        d_id = f"{e.chat.id}:{e.id}"
        download = downloader(_id=d_id, uri=link, folder=work_folder)
        downloaded = await download.start(loc, 0, message, e)
        if download.is_cancelled or download.download_error:
            return await report_failed_download(download, e, __out, user)
        loc = download.path or safe_join_under(work_folder, loc)
        loc_cleanup = loc
        await edit_message(
            e,
            f"Downloading to `{loc}` completed.",
            buttons=[],
            force=True,
            min_interval=0.0,
        )
        __pout, __pout1 = await parse(
            __loc,
            __out,
            anilist=_parse,
            folder=work_folder,
            cust_con=_tf,
            v=_v,
            _filter=_f,
            ccodec=_q,
            direct=_forced,
        )
        if not __pout == __out:
            await asyncio.sleep(3)
            await edit_message(
                e,
                f"Renaming:\n`{__out}`\n >>>\n`{__pout}`…",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
            ploc = safe_join_under(work_folder, __pout)
            await sync_to_async(shutil.copy2, loc, ploc)
            await file_io(s_remove, loc)
            loc = ploc
            loc_cleanup = loc
            __out = __pout
        await asyncio.sleep(5)
        thumb_file = "thumb3.jpg"
        thumb_cleanup = thumb_file
        await dynamicthumb(__loc, thumb_file, anilist=_parse, _filter=_f)
        cap = await custcap(
            __loc,
            __out,
            anilist=_parse,
            cust_type=_tc,
            folder=work_folder,
            ccd=_em,
            ver=_v,
            _filter=_f,
            ccodec=_q,
            direct=_forced,
        )
        upload = uploader(event.sender_id, d_id)
        up = await upload.start(event.chat_id, loc, e, thumb_file, cap, message)
        if not upload.is_cancelled:
            if up:
                await edit_message(
                    e,
                    f"`{__out}` __uploaded successfully.__",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
            else:
                await edit_message(
                    e,
                    f"`{__out}` __upload failed: {upload.upload_error or 'unknown error'}__",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
        else:
            await edit_message(
                e,
                f"__Upload of__ `{__out}` was cancelled.__",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
    except Exception as exc:
        await logger(exc)
        try:
            if "e" in locals() and e:
                await edit_message(
                    e,
                    f"`❌ Rename failed: {str(exc).replace('`', '')[:300]}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
        except Exception:
            pass
    finally:
        if turn(turn_id):
            try:
                turn().remove(turn_id)
            except ValueError:
                pass
        if "d_id" in locals() and d_id:
            while d_id in u_cancelled():
                u_cancelled().remove(d_id)
        if loc_cleanup:
            await file_io(s_remove, loc_cleanup)
        if thumb_cleanup:
            await file_io(s_remove, thumb_cleanup)
        if link and download and downloaded:
            rm_leech_file(download.uri_gid)


async def en_mux(event, args, client):
    """
    Remuxes/encodes a replied video/link
        - Does not recover from database during restart
    Required arguments:
        valid ffmpeg parameters without the 'ffmpeg', '-i' or output
    Optional arguments:
        All optional arguments are passed seperated from the required argument with a newline
        -i {link of file to download, tg link also supported(must be a supergroup link to file)}
        -np to turn off anilist
        -d {file_name} to change download name
        -du {chat_id} id of chat to dump resulting file.
        -c to delete command after muxing - needs no argument.
        -v tag files with versions.
        -q custom caption codec
        -qs {file_id} select file in a torrent; get file_id with /list
        -default_a {lang_iso3} iso3 of the audio language to default.
            if there are multiple matching languages the first is selected.
        -default_s {lang_iso3} same as above but for subtitles.
            the probability of this working rests on the source file having a language metadata.
        -ext {ext} force change extension (requires the preceding dot ".")
        -f set output file name.
        -tc {string} force tag caption
        -tf {string} force tag file
    """

    turn_id = f"{event.chat_id}:{event.id}"
    user = event.sender_id
    if not user_is_owner(user):
        return await event.delete()
    if not event.is_reply:
        return await event.reply("`Reply to a file to remux it`")
    try:
        # ref vars.

        ani_parse = True
        codec = None
        default_audio = None
        default_sub = None
        download = download2 = None
        downloaded = downloaded2 = None
        e_id = None
        flags = None
        forced_file = None
        input_2 = None
        t_file = None
        loc = None
        link = qb = select = None
        ver = None
        work_folder = "mux/"
        cap_tag = file_tag = force_ext = None

        rep_event = await event.get_reply_message()
        if not rep_event:
            return await event.reply("`Replied message could not be found.`")
        message = await client.get_messages(event.chat_id, int(rep_event.id))
        if not message:
            return await event.reply("`Replied message could not be loaded.`")
        if message.document:
            if message.document.mime_type not in video_mimetype:
                return
        elif message.text:
            if not (is_url(message.text) or is_magnet(message.text)):
                return await message.reply("`Invalid Link.`")
            link = await _validate_media_link(event, message.text)
            if not link:
                return
        elif not message.video:
            return
        if args is None:
            return await event.reply(
                "__ffmpeg muxing parameters are required as arguments__"
            )
        if "\n" in args:
            args, flags = args.split("\n", maxsplit=1)
            flag = get_args(
                ["-c", "store_true"],
                "-d",
                "-du",
                "-default_a",
                "-default_s",
                "-ext",
                "-f",
                "-i",
                ["-np", "store_true"],
                "-q",
                "-qs",
                "-tc",
                "-tf",
                "-v",
                to_parse=flags,
            )
        if not link:
            name = get_filename(message)
        elif flags and flag.qs:
            if not flag.qs.isdigit():
                return await event.reply(
                    "Parameter '-qs' requires digits <int> as argument."
                )
            file = await get_torrent(link)
            if file.error:
                return await event.reply(f"`{file.error}`")
            if (ind := int(flag.qs)) > (file.count - 1):
                return await event.reply(
                    f"'-qs': `{flag.qs} is more than last file_id :- {file.count - 1}\n"
                    f"Total files in folder :- {file.count}`"
                )
            if not is_video_file(file.file_list[ind]):
                return await event.reply("'-qs': " + no_fl_spt_msg)
            name = (file.file_list[ind].split("/"))[-1]
            qb = True
            select = ind
        else:
            file = await get_leech_name(link)
            if file.error:
                return await rep_event.reply(f"{file.error}")
            if not is_video_file(file.name):
                error = not_vid_msg
                return await rep_event.reply(error)
            name = file.name
        if flags:
            if flag.du:
                if not flag.du.lstrip("-").isdigit():
                    return await event.reply("'-du': chat_id is not a valid number.")
                flag.du = int(flag.du)
            if flag.np or flag.f:
                ani_parse = False
            if flag.i and (is_url(flag.i) or is_magnet(flag.i)):
                link2 = None
                if flag.i.startswith("https://t.me"):
                    message_2 = await get_message_from_link(flag.i)
                    if not message_2:
                        return await event.reply(
                            "An error occurred while fetching second input."
                        )
                    if not message_2.video and not message_2.document:
                        return await event.reply(
                            "Second input is not a video/document."
                        )
                    name_2 = get_filename(message_2)
                else:
                    link2 = await _validate_media_link(event, flag.i)
                    if not link2:
                        return
                    message_2 = None
                    file2 = await get_leech_name(link2)
                    if file2.error:
                        return await event.reply(f"{file2.error}")
                    if not is_supported_file(file2.name):
                        error = "`Input 2 is either a folder or not in the list of supported files.`"
                        return await event.reply(error)
                    name_2 = file2.name
                input_2 = safe_join_under(work_folder, name_2)
            cap_tag = flag.tc
            codec = flag.q
            default_audio = flag.default_a
            default_sub = flag.default_s
            forced_file = flag.f
            file_tag = flag.tf
            force_ext = flag.ext
            ver = flag.v

        __loc = flag.d if flags and flag.d else name
        __loc, root, ext = check_ext(__loc, get_split=True)
        _f = await file_io(get_f)
        ext = force_ext or ext
        turn().append(turn_id)
        if waiting_for_turn():
            w_msg = await message.reply(
                "`Waiting for previous process to complete.`"
            )
            go_ahead = await wait_for_turn(turn_id, w_msg)
            if not go_ahead:
                return
        e = await message.reply(f"{enmoji()} **Downloading:-** `{name}`…")
        await asyncio.sleep(5)
        d_id = f"{e.chat.id}:{e.id}"
        download = downloader(_id=d_id, uri=link, folder=work_folder, qbit=qb)
        downloaded = await download.start(name, 0, message, e, select=select)
        if download.is_cancelled or download.download_error:
            await download.clean_download()
            return await report_failed_download(download, e, name, user)
        dl = download.path
        await edit_message(
            e,
            f"Download to `{dl}` completed.",
            buttons=[],
            force=True,
            min_interval=0.0,
        )
        if input_2:
            await asyncio.sleep(3)
            await edit_message(
                e,
                f"{enmoji()} `Downloading second input to {input_2}…`",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
            await asyncio.sleep(5)
            download2 = downloader(_id=d_id, uri=link2, folder=work_folder)
            downloaded2 = await download2.start(name_2, 0, message_2, e)
            if download2.is_cancelled or download2.download_error:
                await download2.clean_download()
                return await report_failed_download(download2, e, name_2, user)
            await edit_message(
                e,
                f"Download to `{input_2}` completed.",
                buttons=[],
                force=True,
                min_interval=0.0,
            )

        await try_delete(e)
        e = await event.reply("`…`")
        t_file = safe_join_under(work_folder, root + " [Temp]" + ext)
        args = args.strip()
        try:
            parsed_args = shlex.split(args)
        except ValueError as arg_err:
            return await edit_message(
                e,
                f"`Invalid ffmpeg parameters: {arg_err}`",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
        await asyncio.sleep(3)
        text = "**Currently Muxing:**\n└`{}`\n\n`using provided parameters…`"
        cmd = ["ffmpeg", "-i", dl]
        if input_2:
            cmd.extend(["-i", input_2])
        cmd.extend(parsed_args)
        cmd.extend([t_file, "-y"])
        e_id = f"{e.chat_id}:{e.id}"
        stime = time.time()
        encode = encoder(e_id, event=event)
        entered_wait = False
        await encode.start(cmd)
        try:
            await encode.callback(dl, t_file, e, user, text, stime)
            entered_wait = True
            stderr = (await encode.await_completion())[1]
        finally:
            if not entered_wait:
                try:
                    await encode.abort_unawaited()
                except Exception:
                    pass
        await report_encode_status(
            encode.process, e_id, stderr, e, user, t_file, _is="Muxing"
        )
        if encode.process.returncode != 0:
            await file_io(s_remove, t_file)
            return
        await file_io(s_remove, dl)
        __out, __out1 = await parse(
            __loc,
            t_file.split("/")[-1],
            anilist=ani_parse,
            cust_con=file_tag,
            v=ver,
            folder=work_folder,
            _filter=_f,
            ccodec=codec,
            direct=forced_file,
        )
        loc = safe_join_under(work_folder, __out)
        b, d, c, rlsgrp = await dynamicthumb(
            __loc, thumb3, anilist=ani_parse, _filter=_f
        )

        def _subst_meta(val: str) -> str:
            res_val = val
            if "This Episode" in res_val and b:
                bo = b
                if d:
                    bo = f"Episode {d} of {b}"
                if c:
                    bo += f" Season {c}"
                res_val = res_val.replace("This Episode", bo)
            if "Fileinfo" in res_val:
                res_val = res_val.replace("Fileinfo", __out1)
            return res_val

        meta_disp_args = []
        idx = 0
        while idx < len(parsed_args):
            tok = parsed_args[idx]
            if tok == "-metadata" or tok.startswith("-metadata:"):
                if idx + 1 < len(parsed_args):
                    meta_disp_args.extend([tok, _subst_meta(parsed_args[idx + 1])])
                    idx += 2
                    continue
            elif tok.startswith("-metadata="):
                meta_disp_args.append(_subst_meta(tok))
            idx += 1
        if default_audio:
            meta_disp_args.extend(["-disposition:a", "0"])
            a_pos_in_stm = await pos_in_stm(t_file, default_audio, get="audio")
            if a_pos_in_stm or a_pos_in_stm == 0:
                meta_disp_args.extend([f"-disposition:a:{a_pos_in_stm}", "default"])
        if default_sub:
            meta_disp_args.extend(["-disposition:s", "0"])
            s_pos_in_stm = await pos_in_stm(t_file, default_sub, get="sub")
            if s_pos_in_stm or s_pos_in_stm == 0:
                meta_disp_args.extend([f"-disposition:s:{s_pos_in_stm}", "default"])
        cmd = [
            "ffmpeg",
            "-i",
            t_file,
            "-map",
            "0:v?",
            "-map",
            "0:a?",
            "-map",
            "0:s?",
            "-map",
            "0:t?",
            *meta_disp_args,
            "-codec",
            "copy",
            loc,
            "-y",
        ]
        encode = encoder(e_id, event=event)
        entered_wait = False
        await encode.start(cmd)
        try:
            entered_wait = True
            stderr = (await encode.await_completion())[1]
        finally:
            if not entered_wait:
                try:
                    await encode.abort_unawaited()
                except Exception:
                    pass
        await report_encode_status(
            encode.process, e_id, stderr, e, user, loc, _is="Editing metadata"
        )
        if encode.process.returncode != 0:
            await file_io(s_remove, t_file, loc)
            return
        await file_io(s_remove, t_file)
        cap = await custcap(
            __loc,
            __out,
            anilist=ani_parse,
            cust_type=cap_tag,
            folder=work_folder,
            ver=ver,
            _filter=_f,
            ccodec=codec,
            direct=forced_file,
        )
        await e.delete()
        await asyncio.sleep(5)
        e = await message.reply("…")
        u_id = f"{e.chat.id}:{e.id}"
        upload = uploader(user, u_id)
        up = await upload.start(event.chat_id, loc, e, thumb3, cap, message)
        if not upload.is_cancelled:
            if up:
                await edit_message(
                    e,
                    f"`{__out}` __uploaded successfully.__",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
            else:
                await edit_message(
                    e,
                    f"`{__out}` __upload failed: {upload.upload_error or 'unknown error'}__",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
        else:
            await edit_message(
                e,
                f"__Upload of__ `{__out}` __was cancelled.__",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
        if flags and up:
            if flag.c:
                await try_delete(event)
            if flag.du:
                try:
                    await tg_gate.execute(
                        up.copy,
                        chat_id=flag.du,
                        priority=tg_gate.PRIORITY_NORMAL,
                        max_retries=2,
                    )
                except Exception as e:
                    await event.reply(f"'du': `{e!s}`")
                    await logger(e)
        await file_io(s_remove, t_file, loc)
    except Exception as exc:
        await logger(exc)
        try:
            if "e" in locals() and e:
                await edit_message(
                    e,
                    f"`❌ Mux failed: {str(exc).replace('`', '')[:300]}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
        except Exception:
            pass
    finally:
        if turn(turn_id):
            try:
                turn().remove(turn_id)
            except ValueError:
                pass
        if download and downloaded:
            await download.clean_download()
        if download2 and downloaded2:
            await download2.clean_download()
        if input_2:
            await file_io(s_remove, input_2)
        if t_file:
            await file_io(s_remove, t_file)
        if loc:
            await file_io(s_remove, loc)
        if e_id:
            from bot.config import _bot

            _bot.e_cancel.pop(e_id, None)
        if "u_id" in locals() and u_id:
            while u_id in u_cancelled():
                u_cancelled().remove(u_id)
        await file_io(s_remove, thumb3)


async def en_upload(event, args, client):
    """
    Uploads a file/files from local directory or direct/torrent link
    Just pass any of the following:
        - the file (with -f) e.g -f "something.txt"
        - the folder path
        - direct link
        - torrent/magnet link
        -
            --ext (optional argument) [Low priority]
                changes the extension of a single file while uploading
            --mkv (optional argument) [High priority]
                same as above but only changes to 'mkv' same as passing --ext ".mkv"
            -s (optional argument)
                cleans command and remits no message as to what or how many files were uploaded.
            -qb (optional argument)
                forces downloading using qbtorrent (Only for torrent or magnetic links)
            -qs (optional argument)
                <int>: selects file to upload from batch torrent using qbittorrent
    __as an argument.
    """
    if not user_is_owner(event.sender_id):
        return await event.delete()
    d_id = None
    u_id = None
    try:
        download = None
        ext = None
        folder = "downloads2/" f"{event.chat_id}_{event.id}/"
        qb = select = None
        uri = None
        topic_id = None
        u_can_msg = "`Folder upload has been force cancelled`"
        if getattr(event.reply_to, "forum_topic", None):
            topic_id = (
                top
                if (top := event.reply_to.reply_to_top_id)
                else event.reply_to_msg_id
            )
        arg, args = get_args(
            "--ext",
            "-f",
            ["--mkv", "store_true"],
            "-qs",
            ["-qb", "store_true"],
            ["-s", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if arg.qs and not arg.qs.isdigit():
            return await event.reply("'-qs': `param accepts only digits`")
        if arg.s and topic_id:
            message = await client.get_messages(event.chat_id, int(topic_id))
        else:
            message = await client.get_messages(event.chat_id, int(event.id))
        chain_msg = message
        await try_delete(event) if arg.s else None

        if arg.f:
            file = arg.f
        elif is_url(args) or is_magnet(args):
            args = await _validate_media_link(event, args)
            if not args:
                return
            if arg.qs:
                file = await get_torrent(args)
                if file.error:
                    return await event.reply(f"`{file.error}`")
                if (ind := int(arg.qs)) > (file.count - 1):
                    return await event.reply(
                        f"'-qs': `{arg.qs} is more than last file_id :- {file.count - 1}\n"
                        f"Total files in folder :- {file.count}`"
                    )
                qb = True
                select = ind
            qb = arg.qb or qb
            uri = True
            dl = await message.reply(
                "`Preparing to download file from link…`",
            )
            d_id = f"{dl.chat.id}:{dl.id}"
            download = downloader(_id=d_id, uri=args, folder=folder, qbit=qb)
            await download.start(None, None, True, dl, select=select)
            if download.is_cancelled or download.download_error:
                return await report_failed_download(
                    download, dl, download.file_name, event.sender_id
                )
            await dl.delete()
            file = download.path
        else:
            file = args
        if arg.mkv:
            ext = ".mkv"
        elif arg.ext:
            ext = arg.ext if arg.ext.startswith(".") else ("." + arg.ext)
        try:
            safe_resolve_under(".", file)
        except ValueError as path_err:
            return await event.reply(f"`Invalid path rejected: {path_err}`")
        if not await file_io(file_exists, file) and not dir_exists(file):
            return await event.reply("__File or folder not found__")
        if dir_exists(file):
            from bot.utils.callback_protocol import make_callback_data

            ctrl = await event.reply("Folder upload control panel.")
            ctrl_cid = extract_chat_id(ctrl, fallback=getattr(event, "chat_id", None))
            ctrl_mid = extract_message_id(ctrl)
            _id = f"{ctrl_cid}:{ctrl_mid}" if (ctrl_cid and ctrl_mid) else str(ctrl)
            code(data=0, user=event.sender_id, index=_id)
            try:
                if ctrl:
                    await edit_message(
                        ctrl,
                        "Folder upload control panel.",
                        buttons=[[Button.inline("Cancel all", data=make_callback_data("skip", _id))]],
                        min_interval=0.0,
                        force=True,
                    )
                f_jump = event
                _no = 0
                walked_entries = await asyncio.to_thread(
                    lambda: [(p, sorted(sd), list(fl)) for p, sd, fl in os.walk(file)]
                )
                for path, subdirs, files in walked_entries:
                    if not files:
                        if not await file_io(os.listdir, path):
                            await event.reply(f"`📁 {path} is empty.`")
                        continue
                    i = len(files)
                    t = 1
                    if arg.s and topic_id:
                        await reply_message(
                            message, f"**{path.split('/')[-1]}**", quote=True
                        )
                    for name in sorted(files):
                        if _id in u_cancelled():
                            u_cancelled().remove(_id)
                            return arg.s or await reply_message(
                                event, u_can_msg, quote=True
                            )
                        item_path = os.path.join(path, name)
                        if await file_io(size_of, item_path) > 2126000000:
                            chain_msg = await reply_message(
                                chain_msg,
                                f"Uploading of `{name}` failed because file was larger than 2GB",
                                quote=True,
                            )
                            continue
                        retry_attempts = 0
                        max_folder_up_retries = 3
                        while True and _id not in u_cancelled():
                            try:
                                cap = f"`{name}`"
                                ul = await tg_gate.execute(
                                    chain_msg.reply,
                                    f"**Uploading:-**\n`{name}`\n"
                                    f"**from 📁:**\n `{path}`\n`({t}/{i})`…",
                                    max_retries=1,
                                    raise_on_flood=True,
                                )
                                if ul is None:
                                    retry_attempts += 1
                                    if retry_attempts >= max_folder_up_retries:
                                        arg.s or await reply_message(
                                            event,
                                            f"Uploading of `{name}` stopped after {retry_attempts} throttled attempts.",
                                            quote=True,
                                        )
                                        t = t + 1
                                        break
                                    await asyncio.sleep(1.5)
                                    continue
                                u_cid = extract_chat_id(ul, fallback=getattr(event, "chat_id", None))
                                u_mid = extract_message_id(ul)
                                u_id = (
                                    f"{u_cid}:{u_mid}"
                                    if (u_cid is not None and u_mid is not None)
                                    else f"{event.chat_id}:{event.id}"
                                )
                                await asyncio.sleep(1.5)
                                upload = uploader(_id=u_id)
                                upload.force_up_as_files = True
                                d_msg = await upload.start(
                                    event.chat_id,
                                    item_path,
                                    ul,
                                    thumb,
                                    cap,
                                    chain_msg,
                                )
                                while u_id in u_cancelled():
                                    u_cancelled().remove(u_id)
                                chain_msg = d_msg if d_msg else chain_msg
                                if not upload.is_cancelled:
                                    if d_msg:
                                        if ul is not None:
                                            try:
                                                await tg_gate.execute(
                                                    ul.delete,
                                                    max_retries=1,
                                                    raise_on_flood=False,
                                                )
                                            except Exception:
                                                pass
                                        _no = _no + 1
                                    else:
                                        arg.s or await edit_message(
                                            ul,
                                            f"Uploading of `{name}` failed: {upload.upload_error or 'unknown error'}",
                                            buttons=[],
                                            force=True,
                                            min_interval=0.0,
                                        )
                                else:
                                    arg.s or await edit_message(
                                        ul,
                                        f"Uploading of `{name}` was cancelled.",
                                        buttons=[],
                                        force=True,
                                        min_interval=0.0,
                                    )
                                    chain_msg = ul
                                t = t + 1
                            except pyro_errors.FloodWait as e:
                                from bot.utils.tg_gate import tg_gate as _folder_tg_gate
                                await _folder_tg_gate.record_flood_wait(e.value, method="send")
                                retry_attempts += 1
                                if retry_attempts >= max_folder_up_retries:
                                    arg.s or await reply_message(
                                        event,
                                        f"Uploading of `{name}` stopped after {retry_attempts} FloodWait retries.",
                                        quote=True,
                                    )
                                    t = t + 1
                                    break
                                await asyncio.sleep(min(float(e.value), 30.0))
                                continue
                            except pyro_errors.BadRequest as br_err:
                                retry_attempts += 1
                                if retry_attempts >= max_folder_up_retries:
                                    arg.s or await reply_message(
                                        event,
                                        f"Uploading of `{name}` failed cleanly ({br_err}).",
                                        quote=True,
                                    )
                                    t = t + 1
                                    break
                                await asyncio.sleep(1.5)
                                continue
                            break
                        else:
                            u_cancelled().remove(_id)
                            if not arg.s:
                                return await event.reply(u_can_msg)
                            return None
                    await asyncio.sleep(1.5)
                    if not arg.s:
                        _fj = await reply_message(
                            f_jump,
                            f"`All files in`:\n'`{path}`'\n`have been uploaded successfully. {enmoji()}`",
                        )
                        f_jump = _fj or f_jump
                    await asyncio.sleep(1)
            finally:
                decode(_id, pop=True)
                try:
                    while _id in u_cancelled():
                        u_cancelled().remove(_id)
                except ValueError:
                    pass
                if ctrl:
                    try:
                        await tg_gate.execute(ctrl.delete, max_retries=1, raise_on_flood=False)
                    except Exception:
                        pass

        else:
            _no = 1
            r = await reply_message(message, f"`Uploading {file}…`", quote=True)
            _none, cap = os.path.split(file)
            u_id = f"{r.chat.id}:{r.id}"
            if ext:
                fname = check_ext(cap, ext=ext, override=True)
                await asyncio.sleep(3)
                await edit_message(
                    r,
                    f"Renaming:\n`{cap}`\n >>>\n`{fname}`…",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
                out = safe_join_under(folder, fname)
                if await file_io(file_exists, out):
                    return await edit_message(
                        r,
                        f"`{out}` already exists;\nWill not overwrite!",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                    )
                await file_io(os.makedirs, os.path.dirname(out) or folder, exist_ok=True)
                await sync_to_async(shutil.copy2, file, out)
                cap = fname
                file = out
            upload = uploader(_id=u_id)
            up = await upload.start(event.chat_id, file, r, "thumb.jpg", f"`{cap}`", message)
            await file_io(s_remove, file) if ext else None
            if not upload.is_cancelled:
                if up:
                    (
                        await edit_message(
                            r,
                            f"`{cap} uploaded successfully.`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                        )
                        if not arg.s
                        else await r.delete()
                    )
                else:
                    _no = 0
                    await edit_message(
                        r,
                        f"`Uploading of {cap} failed: {upload.upload_error or 'unknown error'}`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                    )
            else:
                _no = 0
                await edit_message(
                    r,
                    f"`Uploading of {cap} has been cancelled.`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
        if uri:
            await asyncio.sleep(5)
            arg.s or await reply_message(
                event,
                f"`{_no} file(s) have been uploaded from` `{args}` `successfully. {enmoji()}`",
            )
    except Exception as e:
        await logger(e)
        await reply_message(event, str(e), quote=True)
    finally:
        for _tok in (d_id, u_id):
            if _tok:
                while _tok in u_cancelled():
                    u_cancelled().remove(_tok)
        if download:
            await download.clean_download()
        await file_io(s_remove, folder, folders=True)


async def en_list(event, args, client):
    """
    List items in a torrent along with their file_ids
    Arguments:
        torrent/magnetic link (Required)

    *Will fail if the same torrent link is being in use by qbittorrent in bot.
    """
    if not user_is_allowed(event.sender_id):
        return await try_delete(event)
    try:
        if not (is_url(args) or is_magnet(args)):
            return await event.reply(
                "Please pass a valid torrent/magnetic link as argument. "
            )
        file = await get_torrent(args)
        if file.error:
            return await event.reply(f"`{file.error}`")
        msg = ""
        for item, no in zip(file.file_list, itertools.count()):
            msg += f"{no}. `{item}`"
            msg += "\n\n"
        msg += f"**Total files:** {file.count}"
        pre_event = event
        for smsg in await split_text(msg):
            pre_event = await reply_message(pre_event, smsg, quote=True)
    except Exception as e:
        await logger(e)
        await event.reply("An error occurred:\n" f"- `{e!s}`")


async def en_airing(event, args, client):
    """
    Get airing schedule for anime.
    To use simply pass the anime title as argument
    """
    if not user_is_allowed(event.sender_id):
        return
    try:
        img, out = await airing_anim(args)
        if len(out) > 1024:
            await avoid_flood(event.reply, out)
            return
        await avoid_flood(event.reply, out, file=img)
    except Exception as e:
        await logger(e)
        await avoid_flood(event.reply, f"Error - `{e}`")
    finally:
        await try_delete(event)


async def en_anime(event, args, client):
    """
    Fetch anime info from Anilist

    Arguments:
        anime_title - Title of anime
                or:
        anime_id (-m) Add the -m flag if you're searching with a mal_id
    """
    if not user_is_allowed(event.sender_id):
        return
    try:
        arg, args = get_args(
            ["-m", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        img, out = await anime_arch(args, arg)
        if img and len(out) <= 1024:
            await avoid_flood(event.reply, out, file=img)
        else:
            await avoid_flood(event.reply, out)
    except Exception as e:
        await logger(e)
        await avoid_flood(event.reply, f"Error - `{e}`")
    finally:
        await try_delete(event)
