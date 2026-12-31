"""Implementation for download direct."""

import re

from . import download as facade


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


class DirectHTTP:
    async def _download_http_direct(self, dl, e):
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
        from types import SimpleNamespace
        from urllib.parse import urljoin, urlsplit

        import aiohttp

        from bot.utils import media_registry, transfer_watchdog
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
                fd = facade.os.open(tmp_path, facade.os.O_RDWR | facade.os.O_CREAT | facade.os.O_TRUNC, 0o600)

            bytes_done = [0]
            first_bytes = [b""]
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
                        try:
                            async with session.get(
                                final_url, headers=hdrs, timeout=timeout, allow_redirects=False
                            ) as r_resp:
                                if r_resp.status in (429, 503):
                                    throttled[0] = True
                                    r_hdrs_t = getattr(r_resp, "headers", None) or {}
                                    ra_raw = str(r_hdrs_t.get("Retry-After") or "").strip()
                                    if ra_raw:
                                        try:
                                            ra_val = float(ra_raw)
                                            retry_after[0] = (
                                                ra_val
                                                if retry_after[0] is None
                                                else max(retry_after[0], ra_val)
                                            )
                                        except ValueError:
                                            pass
                                    abort.set()
                                    return False
                                if r_resp.status != 206:
                                    abort.set()
                                    return False
                                r_hdrs = getattr(r_resp, "headers", None) or {}
                                if (
                                    str(r_hdrs.get("Content-Encoding") or "identity").lower() != "identity"
                                    or not _valid_content_range(r_hdrs.get("Content-Range"), pos, end_b, total)
                                ):
                                    abort.set()
                                    return False
                                _reject_non_video_ctype(str(r_hdrs.get("Content-Type") or ""))
                                while pos <= end_b and not abort.is_set():
                                    async for chunk in r_resp.content.iter_chunked(262_144):
                                        if self.is_cancelled:
                                            abort.set()
                                            raise facade.asyncio.CancelledError()
                                        if abort.is_set():
                                            return False
                                        if pos == 0 and not first_bytes[0]:
                                            first_bytes[0] = chunk[:512]
                                            _reject_non_video_magic(first_bytes[0])
                                        take = chunk[: end_b - pos + 1]
                                        if not take:
                                            continue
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
                                        if abort.is_set():
                                            return False
                                        written = await facade.file_io(_pwrite_all, pos, take)
                                        if abort.is_set() and written < len(take):
                                            return False
                                        pos += written
                                        bytes_done[0] += written
                                        transfer_watchdog.advance(bytes_done[0])
                                        if pos > end_b:
                                            break
                                    break
                                if pos > end_b:
                                    break
                        except facade.asyncio.CancelledError:
                            raise
                        except RuntimeError:
                            abort.set()
                            raise
                        except (aiohttp.ClientError, TimeoutError, OSError):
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

        async def _stream_response_to_tmp(stream_resp, initial_remaining: int) -> int:
            stream_done = since_check = 0
            rem = initial_remaining
            out_fh = None

            def open_part():
                nonlocal out_fh
                out_fh = open(tmp_path, "wb")

            try:
                await facade.file_io(open_part)
                transfer_watchdog.restart_download_progress()
                async for chunk in stream_resp.content.iter_chunked(262_144):
                    if self.is_cancelled:
                        raise facade.asyncio.CancelledError()
                    if stream_done == 0:
                        _reject_non_video_magic(chunk[:512])
                    if since_check >= 8 << 20:
                        rem = await facade.file_io(available_bytes)
                        since_check = 0
                    if len(chunk) > rem:
                        raise RuntimeError("Insufficient disk space during HTTP download")
                    rem -= len(chunk)
                    since_check += len(chunk)
                    stream_done += await facade.file_io(out_fh.write, chunk)
                    transfer_watchdog.advance(stream_done)
            finally:
                if out_fh is not None:
                    await facade.file_io(out_fh.close)
            return stream_done

        try:
            for hop in range(6):
                redirected = False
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
                                current_url = urljoin(current_url, loc)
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
                            dl_mode = "direct-stream"
                            used_ranged = False
                            eff_range_conns = effective_range_connections(
                                policy.range_connections, url=current_url
                            )
                            eff_range_conns = transfer_watchdog.transfer_limit(eff_range_conns)
                            if (
                                "bytes" in accept_ranges and total >= (8 << 20) and eff_range_conns > 1
                                and str(headers.get("Content-Encoding") or "identity").lower() == "identity"
                            ):
                                etag = str(headers.get("ETag") or "").strip()
                                validator = etag if etag and not etag.startswith("W/") else str(headers.get("Last-Modified") or "").strip()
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
                                                fb_remaining = await facade.file_io(available_bytes)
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
                                done = await _stream_response_to_tmp(resp, remaining)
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
                )
                facade.LOGS.info(
                    "[http] download ok host=%s mode=%s size_mb=%.2f speed_mbs=%.2f duration_s=%.2f",
                    dl_host,
                    dl_mode,
                    size_mb,
                    speed_mbs,
                    elapsed,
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
            if not isinstance(exc, facade.asyncio.CancelledError) and isinstance(exc, Exception):
                try:
                    from bot.utils.host_telemetry import record_download_event

                    err_info = media_registry.classify_media_error(str(exc))
                    record_download_event(
                        (urlsplit(current_url).hostname or "").lower(),
                        ok=False,
                        mode="direct-http",
                        error_category=err_info.get("category", "failed"),
                    )
                except Exception:
                    pass
            try:
                await facade.file_io(facade.os.remove, tmp_path)
            except OSError:
                pass
            raise
