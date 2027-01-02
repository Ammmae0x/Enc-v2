"""Implementation for intake uploads."""

from __future__ import annotations

from . import intake as facade


async def probe_url(data):
    """Inspect bounded local ranges. Never let ffprobe follow remote redirects or playlists."""
    import shutil
    import tempfile

    import aiofiles
    import aiohttp

    from bot.utils.file_io import file_io
    from bot.utils.media_profile import build_media_inspection, inspect_local_media
    from bot.utils.public_http import request

    url = await facade.resolve_and_validate_public_http_url(data.get("url"), fail_closed_on_dns_error=True)
    explicit_yt = "yt" in data
    if explicit_yt and type(data.get("yt")) is not bool:
        raise facade.APIError("Invalid extractor option", 400)
    from bot.utils import media_registry
    from bot.utils.ytdlp_utils import (
        extract_collection,
        looks_like_collection_url,
        partition_duplicates,
    )

    use_yt = bool(data.get("yt")) if explicit_yt else False
    if not explicit_yt:
        detected = await facade.detect_url_intake_mode(url)
        use_yt = bool(detected["yt"])
    if use_yt or looks_like_collection_url(url):
        max_items, start, end, order = facade._parse_optional_collection_args(data)
        try:
            extracted = await extract_collection(
                url,
                max_items=max_items,
                start=start,
                end=end,
                order=order,
            )
        except (ValueError, RuntimeError) as exc:
            raw_status = getattr(exc, "http_status", None)
            if type(raw_status) is not int:
                raw_status = getattr(exc, "status", None)
            http_status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
            classified = media_registry.classify_media_error(str(exc), http_status=http_status)
            raise facade.APIError(classified["summary"], 400) from exc
        seen_ids, hist_records = facade._history_dedup_inputs()
        async with facade.queue_lock:
            fresh, skipped = partition_duplicates(
                extracted["items"],
                facade._bot.queue,
                facade._bot.queue_meta,
                seen_ids,
                hist_records,
            )
        return {
            "ok": True,
            "detected_mode": extracted["kind"],
            "collection": {
                "kind": extracted["kind"],
                "title": extracted["title"],
                "uploader": extracted["uploader"],
                "extractor": extracted["extractor"],
                "total_discovered": extracted["total_discovered"],
                "selected": extracted.get("selected", len(extracted["items"])),
                "new_count": len(fresh),
                "duplicate_count": len(skipped),
                "truncated": extracted["truncated"],
                "sample": [
                    {
                        "title": item["title"],
                        "duration": item["duration"],
                        "url": item["canonical_url"],
                    }
                    for item in fresh[:5]
                ],
            },
        }
    limit = 8 << 20
    reserve = int(float(facade.conf.DISK_MIN_FREE_GB or 0) * (1 << 30))
    if (await facade.asyncio.to_thread(shutil.disk_usage, ".")).free < reserve + 2 * limit:
        raise facade.APIError("Insufficient free space for inspection", 503)
    directory = None

    def create_owned_directory():
        nonlocal directory
        directory = tempfile.mkdtemp(dir=".")

    try:
        # A cancelled to_thread can still create the directory after the
        # await finishes. Keep ownership through the creation and cleanup.
        await file_io(create_owned_directory)
        path = facade.posixpath.join(directory, "probe.media")
        probe_cd = ""
        async with facade.asyncio.timeout(30), aiofiles.open(path, "wb") as file:
            start = 0
            for _ in range(2):
                headers = {"Range": f"bytes={start}-{start + limit - 1}", "Accept-Encoding": "identity"}
                async with request("GET", url, headers=headers) as response:
                    if response.status not in (200, 206) or (start and response.status != 206):
                        raise facade.APIError("Media range unavailable")
                    if not probe_cd:
                        probe_cd = str(response.headers.get("Content-Disposition") or "").strip()
                    # Content-Range offsets are remote only. Append at most two bounded chunks.
                    left = limit
                    async for chunk in response.content.iter_chunked(131072):
                        await file.write(chunk[:left])
                        left -= len(chunk)
                        if left <= 0:
                            break
                    total = response.headers.get("Content-Range", "").split("/")[-1]
                    if start or not total.isdigit() or not limit < int(total) <= 1 << 40:
                        break
                    start = max(limit, int(total) - limit)
        profile = await inspect_local_media(path)
        report = await build_media_inspection(
            path,
            filename=facade._derive_url_filename(url, content_disposition=probe_cd or None),
            profile=profile,
        )
        return {"ok": True, "detected_mode": "direct", "inspection": report}
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        raise facade.APIError("Media probe failed") from exc
    finally:
        if directory is not None:
            await file_io(shutil.rmtree, directory, ignore_errors=True)


def torrent_magnet(data):
    """Read metainfo without passing untrusted tracker/web seed URLs to RPC."""
    import hashlib

    if not data.startswith(b"d") or not data.endswith(b"e"):
        raise ValueError("Invalid torrent")
    pos = 0
    info = None
    nodes = 0

    def parse(depth=0):
        nonlocal pos, info, nodes
        nodes += 1
        if depth > 40 or nodes > 100000 or pos >= len(data):
            raise ValueError
        tag = data[pos : pos + 1]
        if tag in (b"d", b"l"):
            pos += 1
            while data[pos : pos + 1] != b"e":
                if tag == b"d":
                    key = parse(depth + 1)
                    if not isinstance(key, bytes):
                        raise ValueError
                    if depth == 0 and key == b"info":
                        start = pos
                        if info or data[pos : pos + 1] != b"d":
                            raise ValueError
                        parse(depth + 1)
                        info = data[start:pos]
                        continue
                parse(depth + 1)
            pos += 1
        elif tag == b"i":
            end = data.index(b"e", pos + 1, pos + 32)
            int(data[pos + 1 : end])
            pos = end + 1
        else:
            end = data.index(b":", pos, pos + 10)
            length = data[pos:end]
            if not length.isdigit():
                raise ValueError
            pos = end + 1 + int(length)
            if pos > len(data):
                raise ValueError
            return data[end + 1 : pos]

    parse()
    if pos != len(data) or not info or len(info) <= 2:
        raise ValueError
    return (
        "magnet:?xt=urn:btih:" + hashlib.sha1(info, usedforsecurity=False).hexdigest()
    )


def torrent_backend():
    from bot.workers.downloaders.dl_helpers import get_qbclient

    if facade.bot_utils.get_aria2():
        return "aria2"
    try:
        client = get_qbclient()
        client.auth_log_in()
        return "qbit"
    except Exception as exc:
        raise facade.APIError("Torrent backend unavailable", 503) from exc


async def enqueue_torrent(filename, data):
    from . import api

    uri = await facade.asyncio.to_thread(facade.torrent_magnet, data)
    backend = await facade.asyncio.to_thread(facade.torrent_backend)
    owner = facade._primary_owner_id()
    key = (owner, "web_" + facade.secrets.token_hex(12))
    name = facade.os_utils.sanitize_filename(filename[:-8], default="torrent")
    entry = [
        name,
        (owner, None),
        (
            facade.bot_utils.get_v(),
            await facade.asyncio.to_thread(facade.bot_utils.get_f),
            (backend, "None"),
            None,
            (True, uri),
        ),
    ]
    async with facade.queue_lock:
        before = facade.QueueSnapshot()
        facade._insert_normal_job(key, entry, {"source": "web", "source_chat_id": owner, "priority": 1})
        if not await before.persist(api.save2db):
            raise facade.web.HTTPServiceUnavailable()
        return {"ok": True, "id": api.identity(key), "revision": facade._bot.queue_version}


def _valid_subtitle(data, ext):
    from bot.utils.sub_utils import decode_subtitle_text

    text = decode_subtitle_text(data).strip()
    if not text or facade.re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
        return False
    if ext in (".ass", ".ssa"):
        return bool(facade.re.search(r"(?im)^\[Script Info\][ \t]*\r?$", text))
    if ext == ".vtt":
        return bool(facade.re.match(r"WEBVTT(?:\s|$)", text))
    timestamp = r"\d{1,3}:[0-5]\d:[0-5]\d[,.]\d{1,3}"
    return bool(facade.re.search(rf"(?m)^[ \t]*{timestamp}[ \t]*-->[ \t]*{timestamp}", text))


async def attach_subtitle(fields, ext, data):
    import uuid

    from bot.utils import web_subs
    from bot.utils.db_utils import after_queue_write_reconciles
    from bot.utils.file_io import file_io

    from . import api

    mode = fields.get("mode", "softsub")
    if mode not in ("softsub", "hardsub"):
        raise facade.web.HTTPBadRequest()
    if not await facade.asyncio.to_thread(facade._valid_subtitle, data, ext):
        raise facade.web.HTTPBadRequest()
    path = f"{web_subs.ROOT}/{uuid.uuid4().hex}{ext}"
    async with facade.queue_lock:
        key = api.pending_key(
            fields.get("job_id"), int(fields.get("revision", facade._bot.queue_version)),
            allow_subtitle_recovery=True,
        )
        before = facade.QueueSnapshot()
        old = facade._bot.queue_meta.get(key) or {}
        meta = dict(old, web_subtitle=path, subtitle_mode=mode)
        meta.pop("subtitle_missing", None)

        async def discard_replaced():
            await file_io(web_subs.discard, old)

        try:
            await file_io(web_subs.store, path, data)
            facade._bot.queue_meta[key] = meta
            facade.bump_queue_version()
            if not await before.persist(api.save2db):
                raise facade.web.HTTPServiceUnavailable()
        except (Exception, facade.asyncio.CancelledError) as exc:
            outcome = getattr(exc, "outcome", "failed")
            if outcome == "committed":
                await discard_replaced()
            elif outcome == "unknown":
                after_queue_write_reconciles(discard_replaced)
            elif not isinstance(exc, FileExistsError):
                await file_io(web_subs.discard, meta)
            raise
        await discard_replaced()
        return {"ok": True, "revision": facade._bot.queue_version}


async def upload_aux(request):
    if request.content_type != "multipart/form-data" or request.headers.get(
        "Content-Encoding"
    ):
        raise facade.web.HTTPUnsupportedMediaType()
    if facade._bot.shutting_down:
        raise facade.web.HTTPServiceUnavailable()
    if (request.content_length or 0) > facade.AUX_LIMIT + 32768:
        raise facade.web.HTTPRequestEntityTooLarge(
            max_size=facade.AUX_LIMIT, actual_size=request.content_length
        )
    reader = await request.clone(client_max_size=facade.AUX_LIMIT + 32768).multipart()
    fields = {}
    filename = None
    async for part in reader:
        if (
            not hasattr(part, "filename")
            or part.name not in ("file", "job_id", "mode", "revision")
            or part.name in fields
        ):
            raise facade.web.HTTPBadRequest()
        limit = facade.AUX_LIMIT if part.name == "file" else 256
        buf = bytearray()
        while chunk := await part.read_chunk(65536):
            buf.extend(chunk)
            if len(buf) > limit:
                raise facade.web.HTTPRequestEntityTooLarge(
                    max_size=limit, actual_size=len(buf)
                )
        if part.name == "file":
            filename = part.filename
            fields["file"] = bytes(buf)
        else:
            fields[part.name] = buf.decode()
    if not filename or not fields.get("file"):
        raise facade.web.HTTPBadRequest()
    ext = facade.posixpath.splitext(filename)[1].lower()
    if ext == ".torrent":
        result = await facade.enqueue_torrent(filename, fields["file"])
    elif ext in (".srt", ".ass", ".ssa", ".vtt"):
        result = await facade.attach_subtitle(fields, ext, fields["file"])
    else:
        raise facade.web.HTTPUnsupportedMediaType()
    return facade.web.json_response(result)
