"""Implementation for download direct."""

import errno
import re

from . import download as facade


_WRITE_COALESCE_BYTES = 1 << 20
_MAGIC_SNIFF_BYTES = 512


def _is_strong_etag(value: str) -> bool:
    text = str(value or "").strip()
    return len(text) >= 2 and text.startswith('"') and text.endswith('"')


def _valid_content_range(value, start, end, total):
    """Require the exact byte interval requested from the same sized resource."""
    if not isinstance(value, str):
        return False
    match = re.fullmatch(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", value.strip(), re.IGNORECASE)
    # Compare normalized decimals; an oversized untrusted header must
    # not raise during integer conversion or prevent clean fallback.
    return bool(match and all(
        (part.lstrip("0") or "0") == str(expected)
        for part, expected in zip(match.groups(), (start, end, total), strict=True)
    ))


class _DirectStatusError(RuntimeError):
    """Sanitized HTTP status error without raw URL/query leakage."""

    def __init__(self, status: int, message: str = "", headers=None) -> None:
        clean_msg = re.sub(r"https?://\S+", "[redacted-url]", str(message or "")).strip()
        super().__init__(f"HTTP Error {status}: {clean_msg}" if clean_msg else f"HTTP Error {status}")
        self.status = status
        self.http_status = status
        if headers is not None:
            self.headers = headers


def _extract_http_status(exc: BaseException) -> int | None:
    raw = getattr(exc, "http_status", None)
    if type(raw) is not int:
        raw = getattr(exc, "status", None)
    return raw if type(raw) is int and 100 <= raw <= 599 else None


def _sanitize_direct_error(exc: Exception) -> Exception:
    status = _extract_http_status(exc)
    text = str(exc or "")
    low = text.lower()
    if status is not None and ("url=" in low or "http://" in low or "https://" in low):
        raw_hdrs = getattr(exc, "headers", None)
        safe_hdrs = None
        if raw_hdrs is not None and hasattr(raw_hdrs, "get"):
            ra = raw_hdrs.get("Retry-After") or raw_hdrs.get("retry-after")
            if ra not in (None, ""):
                safe_hdrs = {"Retry-After": str(ra).strip()[:64]}
        return _DirectStatusError(status, getattr(exc, "message", "") or "", headers=safe_hdrs)
    return exc


class DirectHTTP:
    def _ensure_not_auth_restricted(self):
        from bot.utils.source_session_manager import (
            is_queue_meta_auth_required,
            source_sessions,
        )

        job_qid = getattr(self, "queue_id", None)
        qmeta = facade._bot.queue_meta.get(job_qid) if job_qid is not None else None
        if (
            getattr(self, "auth_required_meta", None)
            or is_queue_meta_auth_required(qmeta)
            or source_sessions.is_queue_job_restricted(job_qid)
        ):
            self.download_error = "authorization_required"
            raise PermissionError("authorization_required")

    async def _download_http_direct(self, dl, e):
        DirectHTTP._ensure_not_auth_restricted(self)
        from bot.utils.host_circuit_breaker import with_mirrors
        from bot.utils.transfer_watchdog import watch

        async def fetch(url):
            for attempt in range(2):
                try:
                    async with watch(90):
                        return await DirectHTTP._fetch_http(self, url, dl, e)
                except TimeoutError:
                    if self.is_cancelled or attempt:
                        raise

        return await with_mirrors(self.uri, fetch)

    async def _fetch_http(self, source, dl, e):
        """SSRF-safe high-speed streaming/ranged HTTP(S) downloader (with keep-alive pool)."""
        DirectHTTP._ensure_not_auth_restricted(self)
        from types import SimpleNamespace
        from urllib.parse import urljoin, urlsplit

        import aiohttp

        from bot.utils import media_registry, transfer_watchdog
        from bot.utils.host_circuit_breaker import breaker, parse_retry_after
        from bot.utils.http_pool import get_http_session
        from bot.utils.ytdlp_utils import effective_range_connections
        from bot.web.intake import resolve_and_validate_public_http_url

        if not source or not str(source).lower().startswith(("http://", "https://")):
            self.download_error = "E404: Aria2 is currently not available."
            raise Exception(self.download_error)

        base_folder = self.dl_folder or "downloads/"
        target_path = facade.safe_join_under(base_folder, dl)
        await facade.file_io(facade.os.makedirs, facade.os.path.dirname(target_path) or ".", exist_ok=True)
        tmp_path = f"{target_path}.part"
        self.path = target_path
        session = await get_http_session()
        policy = media_registry.get_host_policy(str(source))
        stall_s = max(45.0, min(60.0, float(policy.stall_timeout_s)))
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=stall_s)
        current_url = str(source)
        from bot.utils.disk_governor import minimum_free_gib

        reserve = int(minimum_free_gib() * (1 << 30))
        t0 = facade.time.monotonic()

        def available_bytes():
            return facade.shutil.disk_usage(base_folder).free - reserve

        req_headers = {"User-Agent": media_registry.DEFAULT_BROWSER_UA, "Accept-Encoding": "identity"}
        if policy.referer:
            req_headers["Referer"] = policy.referer
        if policy.origin:
            req_headers["Origin"] = policy.origin

        def _reject_non_video_ctype(ctype_val: str) -> None:
            ct = str(ctype_val or "").lower().split(";", 1)[0].strip()
            if ct.startswith(("text/html", "application/xhtml+xml")):
                raise RuntimeError(
                    "Server returned an HTML/challenge page instead of a playable video"
                )
            if ct.startswith("image/"):
                raise RuntimeError(
                    "Server returned an image or non-video payload instead of a playable video"
                )
            if ct in ("application/json", "text/plain", "text/xml", "application/xml") or ct.endswith("+json"):
                raise RuntimeError(
                    "Server returned a JSON/text error payload instead of a playable video"
                )

        def _reject_non_video_magic(head: bytes) -> None:
            if media_registry.looks_like_html_or_error_page(head):
                raise RuntimeError(
                    "Server returned an HTML/challenge page instead of a playable video"
                )
            if media_registry.looks_like_image_magic(head):
                raise RuntimeError(
                    "Server returned an image or non-video payload instead of a playable video"
                )

        async def _try_ranged_direct(
            final_url: str,
            total: int,
            max_conns: int,
            initial_remaining: int | None = None,
            validator: str | None = None,
        ) -> tuple[bool, bool, float | None]:
            if total < (8 << 20) or max_conns <= 1:
                return False, False, None
            strong_validator = _is_strong_etag(validator or "")
            num_workers = min(max_conns, max(2, (total + (4 << 20) - 1) // (4 << 20)))
            slice_size = max(4 << 20, (total + num_workers - 1) // num_workers)
            slices: list[tuple[int, int]] = []
            off = 0
            while off < total:
                end = min(total - 1, off + slice_size - 1)
                slices.append((off, end))
                off = end + 1

            fd = None

            def open_part():
                nonlocal fd
                flags = facade.os.O_RDWR | facade.os.O_CREAT | facade.os.O_TRUNC | getattr(facade.os, "O_NOFOLLOW", 0)
                fd = facade.os.open(tmp_path, flags, 0o600)

            bytes_done = [0]
            head_buf = bytearray()
            head_checked = [False]
            throttled = [False]
            retry_after: list[float | None] = [None]
            abort = facade.asyncio.Event()
            rem_bytes = [
                await facade.file_io(available_bytes) if initial_remaining is None else initial_remaining
            ]
            since_disk_check = [0]
            disk_check_interval = 4 << 20
            q: facade.asyncio.Queue[tuple[int, int]] = facade.asyncio.Queue()
            for sl in slices:
                q.put_nowait(sl)

            def _pwrite_all(offset_pos: int, chunk: bytes) -> int:
                if abort.is_set():
                    return 0
                mv = memoryview(chunk)
                w_off = 0
                while w_off < len(mv):
                    if abort.is_set():
                        return w_off
                    n = facade.os.pwrite(fd, mv[w_off:], offset_pos + w_off)
                    if n <= 0:
                        raise OSError("Short write to download file")
                    w_off += n
                return w_off

            async def _worker() -> bool:
                while not abort.is_set():
                    try:
                        start_b, end_b = q.get_nowait()
                    except facade.asyncio.QueueEmpty:
                        return True
                    pos = start_b
                    for attempt in range(3):
                        if self.is_cancelled:
                            abort.set()
                            raise facade.asyncio.CancelledError()
                        hdrs = {**req_headers, "Range": f"bytes={pos}-{end_b}"}
                        if validator:
                            hdrs["If-Range"] = validator
                        write_buf = bytearray()
                        flushed_pos = pos
                        buffered_pos = pos
                        try:
                            async with session.get(
                                final_url, headers=hdrs, timeout=timeout, allow_redirects=False
                            ) as r_resp:
                                if r_resp.status in (429, 503):
                                    throttled[0] = True
                                    r_hdrs_t = getattr(r_resp, "headers", None) or {}
                                    ra_val = parse_retry_after(r_hdrs_t)
                                    if ra_val > 0.0:
                                        retry_after[0] = (
                                            ra_val
                                            if retry_after[0] is None
                                            else max(retry_after[0], ra_val)
                                        )
                                    abort.set()
                                    return False
                                r_hdrs_pre = getattr(r_resp, "headers", None) or {}
                                if r_resp.status in (401, 404, 410) or (
                                    r_resp.status == 403
                                    and str(r_hdrs_pre.get("Accept-Ranges") or "").strip().lower() != "none"
                                ):
                                    abort.set()
                                    raise _DirectStatusError(
                                        r_resp.status,
                                        getattr(r_resp, "reason", "") or "",
                                    )
                                if r_resp.status != 206:
                                    abort.set()
                                    return False
                                r_hdrs = getattr(r_resp, "headers", None) or {}
                                r_etag = str(r_hdrs.get("ETag") or "").strip()
                                r_lm = str(r_hdrs.get("Last-Modified") or "").strip()
                                validator_mismatch = (
                                    (strong_validator and r_etag != validator)
                                    # A 206 status alone cannot prove the server
                                    # honored If-Range. Require the selected date
                                    # on every slice, including when it is absent.
                                    or (not strong_validator and validator and r_lm != validator)
                                )
                                if (
                                    str(r_hdrs.get("Content-Encoding") or "identity").lower() != "identity"
                                    or not _valid_content_range(r_hdrs.get("Content-Range"), pos, end_b, total)
                                    or validator_mismatch
                                ):
                                    abort.set()
                                    return False
                                _reject_non_video_ctype(str(r_hdrs.get("Content-Type") or ""))
                                while buffered_pos <= end_b and not abort.is_set():
                                    async for chunk in r_resp.content.iter_chunked(262_144):
                                        if self.is_cancelled:
                                            abort.set()
                                            raise facade.asyncio.CancelledError()
                                        if abort.is_set():
                                            return False
                                        take = chunk[: end_b - buffered_pos + 1]
                                        if not take:
                                            continue
                                        if start_b == 0 and not head_checked[0]:
                                            need = _MAGIC_SNIFF_BYTES - len(head_buf)
                                            if need > 0:
                                                head_buf.extend(take[:need])
                                            _reject_non_video_magic(bytes(head_buf))
                                            if len(head_buf) >= _MAGIC_SNIFF_BYTES:
                                                head_checked[0] = True
                                        if since_disk_check[0] >= disk_check_interval or len(take) > rem_bytes[0]:
                                            rem_bytes[0] = await facade.file_io(available_bytes)
                                            since_disk_check[0] = 0
                                            if abort.is_set():
                                                return False
                                        if len(take) > rem_bytes[0]:
                                            abort.set()
                                            raise RuntimeError("Insufficient disk space during HTTP download")
                                        rem_bytes[0] -= len(take)
                                        since_disk_check[0] += len(take)
                                        write_buf.extend(take)
                                        buffered_pos += len(take)
                                        bytes_done[0] += len(take)
                                        transfer_watchdog.advance(bytes_done[0])
                                        if len(write_buf) >= _WRITE_COALESCE_BYTES or buffered_pos > end_b:
                                            if abort.is_set():
                                                return False
                                            payload = bytes(write_buf)
                                            write_buf.clear()
                                            written = await facade.file_io(_pwrite_all, flushed_pos, payload)
                                            flushed_pos += written
                                            pos = flushed_pos
                                            if abort.is_set() and written < len(payload):
                                                return False
                                        if buffered_pos > end_b:
                                            break
                                    if write_buf and not abort.is_set():
                                        payload = bytes(write_buf)
                                        write_buf.clear()
                                        written = await facade.file_io(_pwrite_all, flushed_pos, payload)
                                        flushed_pos += written
                                        pos = flushed_pos
                                        if abort.is_set() and written < len(payload):
                                            return False
                                    break
                                if pos > end_b:
                                    break
                                # Rewind bytes_done to exact flushed offset if retrying a truncated 206
                                delta_lost = buffered_pos - flushed_pos
                                if delta_lost > 0:
                                    bytes_done[0] = max(0, bytes_done[0] - delta_lost)
                                if attempt < 2 and not abort.is_set():
                                    await facade.asyncio.sleep(min(2.0, 0.25 * (1 << attempt)))
                        except facade.asyncio.CancelledError:
                            raise
                        except RuntimeError:
                            abort.set()
                            raise
                        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                                abort.set()
                                raise RuntimeError("Insufficient disk space during HTTP download") from exc
                            if write_buf and not abort.is_set():
                                payload = bytes(write_buf)
                                write_buf.clear()
                                try:
                                    written = await facade.file_io(_pwrite_all, flushed_pos, payload)
                                    flushed_pos += written
                                    pos = flushed_pos
                                except OSError as w_exc:
                                    if w_exc.errno == errno.ENOSPC:
                                        abort.set()
                                        raise RuntimeError("Insufficient disk space during HTTP download") from w_exc
                            delta_lost = buffered_pos - flushed_pos
                            if delta_lost > 0:
                                bytes_done[0] = max(0, bytes_done[0] - delta_lost)
                            if attempt >= 2:
                                abort.set()
                                return False
                            await facade.asyncio.sleep(float(1 << attempt))
                return not abort.is_set()

            tasks = []
            try:
                await facade.file_io(open_part)
                transfer_watchdog.restart_download_progress()
                tasks = [
                    facade.asyncio.create_task(_worker(), name=f"http-range-{idx}")
                    for idx in range(num_workers)
                ]
                results = await facade.asyncio.gather(*tasks)
                if head_buf and not head_checked[0]:
                    _reject_non_video_magic(bytes(head_buf))
                if all(results) and bytes_done[0] == total:
                    return True, False, None
                return False, throttled[0], retry_after[0]
            except BaseException:
                abort.set()
                raise
            finally:
                abort.set()
                pending = [t for t in tasks if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    # Wait for every sibling task (including in-flight file_io pwrites)
                    # to finish before closing the shared fd, even under repeated cancel.
                    drain = facade.asyncio.gather(*pending, return_exceptions=True)
                    while not drain.done():
                        try:
                            await facade.asyncio.shield(drain)
                        except facade.asyncio.CancelledError:
                            continue
                if fd is not None:
                    await facade.file_io(facade.os.close, fd)

        async def _stream_response_to_tmp(
            stream_resp,
            initial_remaining: int,
            *,
            resume_from: int = 0,
        ) -> int:
            stream_done = resume_from
            since_check = 0
            rem = initial_remaining
            out_fh = None
            write_buf = bytearray()
            head_buf = bytearray()
            head_checked = resume_from > 0

            def open_part():
                nonlocal out_fh
                out_fh = open(tmp_path, "wb", buffering=0)

            def open_resume():
                nonlocal out_fh
                fh = open(tmp_path, "r+b", buffering=0)
                fh.seek(resume_from)
                fh.truncate(resume_from)
                out_fh = fh

            def _write_all(payload: bytes) -> int:
                mv = memoryview(payload)
                w_off = 0
                while w_off < len(mv):
                    n = out_fh.write(mv[w_off:])
                    if n is None or n <= 0:
                        raise OSError("Short write to download file")
                    w_off += n
                return w_off

            try:
                await facade.file_io(open_resume if resume_from > 0 else open_part)
                if resume_from == 0:
                    transfer_watchdog.restart_download_progress()
                async for chunk in stream_resp.content.iter_chunked(262_144):
                    if self.is_cancelled:
                        raise facade.asyncio.CancelledError()
                    if not chunk:
                        continue
                    if not head_checked:
                        need = _MAGIC_SNIFF_BYTES - len(head_buf)
                        if need > 0:
                            head_buf.extend(chunk[:need])
                        _reject_non_video_magic(bytes(head_buf))
                        if len(head_buf) >= _MAGIC_SNIFF_BYTES:
                            head_checked = True
                    if since_check >= 8 << 20:
                        rem = await facade.file_io(available_bytes)
                        since_check = 0
                    if len(chunk) > rem:
                        raise RuntimeError("Insufficient disk space during HTTP download")
                    rem -= len(chunk)
                    since_check += len(chunk)
                    write_buf.extend(chunk)
                    transfer_watchdog.advance(stream_done + len(write_buf))
                    if len(write_buf) >= _WRITE_COALESCE_BYTES:
                        payload = bytes(write_buf)
                        write_buf.clear()
                        stream_done += await facade.file_io(_write_all, payload)
                if not head_checked and head_buf:
                    _reject_non_video_magic(bytes(head_buf))
                if write_buf:
                    payload = bytes(write_buf)
                    write_buf.clear()
                    stream_done += await facade.file_io(_write_all, payload)
            except (aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError, TimeoutError):
                if not head_checked and head_buf:
                    _reject_non_video_magic(bytes(head_buf))
                if write_buf:
                    payload = bytes(write_buf)
                    write_buf.clear()
                    try:
                        stream_done += await facade.file_io(_write_all, payload)
                    except OSError:
                        pass
                raise
            finally:
                if out_fh is not None:
                    await facade.file_io(out_fh.close)
            return stream_done

        async def _resume_stream_with_range(
            resume_url: str,
            start_at: int,
            total: int,
            validator: str,
        ) -> int | None:
            pos = start_at
            for _ in range(2):
                if self.is_cancelled:
                    raise facade.asyncio.CancelledError()
                resume_url = await resolve_and_validate_public_http_url(
                    resume_url, fail_closed_on_dns_error=True
                )
                r_hdrs_req = {
                    **req_headers,
                    "Range": f"bytes={pos}-{total - 1}",
                    "If-Range": validator,
                }
                try:
                    async with session.get(
                        resume_url, headers=r_hdrs_req, timeout=timeout, allow_redirects=False
                    ) as r_resp:
                        if r_resp.status in (401, 403, 404, 410, 429, 503):
                            r_hdrs_e = getattr(r_resp, "headers", None) or {}
                            ra_e = r_hdrs_e.get("Retry-After") or r_hdrs_e.get("retry-after")
                            safe_hdrs = (
                                {"Retry-After": str(ra_e).strip()[:64]}
                                if ra_e not in (None, "")
                                else None
                            )
                            raise _DirectStatusError(
                                r_resp.status,
                                getattr(r_resp, "reason", "") or "",
                                headers=safe_hdrs,
                            )
                        if r_resp.status != 206:
                            return None
                        r_hdrs = getattr(r_resp, "headers", None) or {}
                        r_etag = str(r_hdrs.get("ETag") or "").strip()
                        if (
                            str(r_hdrs.get("Content-Encoding") or "identity").lower() != "identity"
                            or r_etag != validator
                            or not _valid_content_range(r_hdrs.get("Content-Range"), pos, total - 1, total)
                        ):
                            return None
                        _reject_non_video_ctype(str(r_hdrs.get("Content-Type") or ""))
                        r_remaining = await facade.file_io(available_bytes)
                        pos = await _stream_response_to_tmp(r_resp, r_remaining, resume_from=pos)
                        if pos == total:
                            return pos
                        if pos <= start_at:
                            return None
                except (aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError, TimeoutError):
                    try:
                        disk_size = await facade.file_io(facade.os.path.getsize, tmp_path)
                    except OSError:
                        return None
                    if disk_size <= pos or disk_size > total:
                        return None
                    pos = disk_size
            return pos if pos == total else None

        seen_urls: set[str] = {current_url}
        try:
            for hop in range(6):
                redirected = False
                done = 0
                total = 0
                for disc_attempt in range(2):
                    if self.is_cancelled:
                        raise facade.asyncio.CancelledError()
                    current_url = await resolve_and_validate_public_http_url(
                        current_url, fail_closed_on_dns_error=True
                    )
                    try:
                        async with session.get(
                            current_url, headers=req_headers, timeout=timeout, allow_redirects=False
                        ) as resp:
                            if resp.status in (301, 302, 303, 307, 308):
                                loc = resp.headers.get("Location")
                                if not loc or hop >= 5:
                                    raise RuntimeError("Too many or invalid redirects")
                                next_url = urljoin(current_url, loc)
                                if next_url in seen_urls:
                                    raise RuntimeError("Redirect loop detected")
                                seen_urls.add(next_url)
                                prev_p = urlsplit(current_url)
                                next_p = urlsplit(next_url)
                                if (
                                    prev_p.scheme.lower() != next_p.scheme.lower()
                                    or (prev_p.hostname or "").lower() != (next_p.hostname or "").lower()
                                    or prev_p.port != next_p.port
                                ):
                                    from bot.utils.ytdlp_worker import _prepare_public_redirect_headers

                                    req_headers = _prepare_public_redirect_headers(
                                        req_headers, current_url, next_url
                                    )
                                current_url = next_url
                                redirected = True
                                break
                            resp.raise_for_status()
                            if resp.status != 200:
                                raise RuntimeError(f"HTTP download returned status {resp.status}")
                            headers = getattr(resp, "headers", None) or {}
                            _reject_non_video_ctype(str(headers.get("Content-Type") or ""))
                            cd_val = str(headers.get("Content-Disposition") or "").strip()
                            if cd_val:
                                self.content_disposition = cd_val
                                self.resolved_meta["content_disposition"] = cd_val
                            total = int(resp.content_length or 0)
                            remaining = await facade.file_io(available_bytes)
                            if total > remaining:
                                raise RuntimeError("Insufficient disk space for HTTP download")

                            accept_ranges = str(headers.get("Accept-Ranges") or "").lower()
                            content_enc = str(headers.get("Content-Encoding") or "identity").lower()
                            etag = str(headers.get("ETag") or "").strip()
                            validator = (
                                etag
                                if etag and not etag.startswith("W/")
                                else str(headers.get("Last-Modified") or "").strip()
                            )
                            dl_mode = "direct-stream"
                            used_ranged = False
                            eff_range_conns = effective_range_connections(
                                policy.range_connections, url=current_url
                            )
                            eff_range_conns = transfer_watchdog.transfer_limit(eff_range_conns)
                            host_cap = breaker.range_concurrency_cap(current_url)
                            if host_cap is not None:
                                eff_range_conns = min(eff_range_conns, host_cap)
                            if (
                                "bytes" in accept_ranges and total >= (8 << 20) and eff_range_conns > 1
                                and content_enc == "identity"
                            ):
                                resp.close()
                                step_conns = [eff_range_conns]
                                cur_c = eff_range_conns
                                while cur_c > 2:
                                    nxt_c = max(2, cur_c // 2)
                                    if nxt_c not in step_conns:
                                        step_conns.append(nxt_c)
                                    cur_c = nxt_c
                                last_throttled = False
                                for conns in step_conns:
                                    ok, was_throttled, ra_s = await _try_ranged_direct(
                                        current_url, total, conns, initial_remaining=remaining,
                                        validator=validator or None,
                                    )
                                    if ok:
                                        used_ranged = True
                                        dl_mode = f"direct-ranged-{conns}"
                                        done = total
                                        break
                                    last_throttled = was_throttled
                                    if not was_throttled:
                                        break
                                    wait_s = max(
                                        0.1,
                                        min(
                                            5.0,
                                            float(
                                                ra_s
                                                if ra_s is not None
                                                else (policy.throttle_backoff_s or 1.5)
                                            ),
                                        ),
                                    )
                                    if self.is_cancelled:
                                        raise facade.asyncio.CancelledError()
                                    facade.LOGS.warning(
                                        "[http] ranged throttle host=%s conns=%d; backing off %.1fs",
                                        (urlsplit(current_url).hostname or "").lower(),
                                        conns,
                                        wait_s,
                                    )
                                    await facade.asyncio.sleep(wait_s)
                                if not used_ranged:
                                    dl_mode = "direct-single-throttled" if last_throttled else "direct-fallback"
                                    # Fall back cleanly to single-stream download on this URL.
                                    for fb_attempt in range(2):
                                        if self.is_cancelled:
                                            raise facade.asyncio.CancelledError()
                                        if await facade.file_io(facade.os.path.exists, tmp_path):
                                            await facade.file_io(facade.os.remove, tmp_path)
                                        current_url = await resolve_and_validate_public_http_url(
                                            current_url, fail_closed_on_dns_error=True
                                        )
                                        try:
                                            async with session.get(
                                                current_url,
                                                headers=req_headers,
                                                timeout=timeout,
                                                allow_redirects=False,
                                            ) as retry_resp:
                                                retry_resp.raise_for_status()
                                                if retry_resp.status != 200:
                                                    raise RuntimeError(f"HTTP fallback returned status {retry_resp.status}")
                                                fb_hdrs = getattr(retry_resp, "headers", None) or {}
                                                _reject_non_video_ctype(str(fb_hdrs.get("Content-Type") or ""))
                                                fb_cd = str(fb_hdrs.get("Content-Disposition") or "").strip()
                                                if fb_cd and not self.content_disposition:
                                                    self.content_disposition = fb_cd
                                                    self.resolved_meta["content_disposition"] = fb_cd
                                                total = int(retry_resp.content_length or 0)
                                                content_enc = str(fb_hdrs.get("Content-Encoding") or "identity").lower()
                                                fb_remaining = await facade.file_io(available_bytes)
                                                if total > fb_remaining:
                                                    raise RuntimeError("Insufficient disk space for HTTP download")
                                                done = await _stream_response_to_tmp(retry_resp, fb_remaining)
                                                break
                                        except aiohttp.ServerDisconnectedError:
                                            if fb_attempt >= 1 or self.is_cancelled:
                                                raise
                                            facade.LOGS.warning(
                                                "[http] fallback server disconnected host=%s; retrying once",
                                                (urlsplit(current_url).hostname or "").lower(),
                                            )
                            else:
                                try:
                                    done = await _stream_response_to_tmp(resp, remaining)
                                except (aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError, TimeoutError):
                                    resumed_done = None
                                    if (
                                        "bytes" in accept_ranges
                                        and content_enc == "identity"
                                        and _is_strong_etag(etag)
                                        and total > 0
                                    ):
                                        try:
                                            partial = await facade.file_io(facade.os.path.getsize, tmp_path)
                                        except OSError:
                                            partial = 0
                                        if 0 < partial < total:
                                            resumed_done = await _resume_stream_with_range(
                                                current_url, partial, total, etag
                                            )
                                    if resumed_done is not None:
                                        done = resumed_done
                                        dl_mode = "direct-resumed"
                                    else:
                                        raise
                            break
                    except aiohttp.ServerDisconnectedError:
                        if disc_attempt >= 1 or self.is_cancelled:
                            raise
                        if await facade.file_io(facade.os.path.exists, tmp_path):
                            await facade.file_io(facade.os.remove, tmp_path)
                        facade.LOGS.warning(
                            "[http] server disconnected host=%s; retrying once",
                            (urlsplit(current_url).hostname or "").lower(),
                        )
                if redirected:
                    continue
                if done <= 0:
                    raise RuntimeError("HTTP download returned empty body")
                if total > 0 and content_enc == "identity" and done != total:
                    raise RuntimeError(f"HTTP download truncated ({done}/{total} bytes)")
                await facade.file_io(facade.os.replace, tmp_path, target_path)
                self.path = target_path
                elapsed = max(0.001, facade.time.monotonic() - t0)
                size_mb = done / (1024 * 1024)
                speed_mbs = size_mb / elapsed
                dl_host = (urlsplit(current_url).hostname or "").lower()
                from bot.utils.host_telemetry import record_download_event

                record_download_event(
                    dl_host,
                    ok=True,
                    speed_mbs=speed_mbs,
                    size_mb=size_mb,
                    mode=dl_mode,
                    extractor="direct",
                    http_status=200,
                    stage="complete",
                    duration_ms=elapsed * 1000.0,
                    session_state="public",
                )
                facade.LOGS.info(
                    "[http] download ok host=%s extractor=direct mode=%s size_mb=%.2f speed_mbs=%.2f duration_ms=%.0f",
                    dl_host,
                    dl_mode,
                    size_mb,
                    speed_mbs,
                    elapsed * 1000.0,
                )
                return SimpleNamespace(
                    is_complete=True,
                    name=facade.os.path.basename(target_path),
                    total_length=done,
                    files=[SimpleNamespace(path=target_path)],
                    gid=None,
                )
            raise RuntimeError("Too many redirects")
        except BaseException as exc:
            out_exc = exc
            if not isinstance(exc, facade.asyncio.CancelledError) and isinstance(exc, Exception):
                out_exc = _sanitize_direct_error(exc)
                try:
                    from bot.utils.host_telemetry import record_download_event

                    err_status = _extract_http_status(out_exc)
                    err_info = media_registry.classify_media_error(
                        str(out_exc), http_status=err_status
                    )
                    elapsed_ms = max(0.0, (facade.time.monotonic() - t0) * 1000.0)
                    err_cat = err_info.get("category", "failed")
                    err_ev = err_info.get("evidence_code", "")
                    err_phase = (
                        "redirect_check"
                        if "redirect" in str(out_exc).lower()
                        else "direct_transfer"
                    )
                    try:
                        out_exc.error_category = err_cat
                        if err_ev:
                            out_exc.evidence_code = err_ev
                        out_exc.stage = "download"
                        out_exc.phase = err_phase
                        out_exc.extractor = "direct"
                        out_exc.exc_class = type(out_exc).__name__
                        out_exc.elapsed_ms = round(elapsed_ms, 1)
                    except (AttributeError, TypeError):
                        pass
                    record_download_event(
                        (urlsplit(current_url).hostname or "").lower(),
                        ok=False,
                        mode="direct-http",
                        error_category=err_cat,
                        evidence_code=err_ev,
                        extractor="direct",
                        http_status=err_status,
                        stage="download",
                        duration_ms=elapsed_ms,
                        session_state="public",
                    )
                except Exception:
                    pass
            try:
                await facade.file_io(facade.os.remove, tmp_path)
            except OSError:
                pass
            if out_exc is not exc:
                raise out_exc from None
            raise
