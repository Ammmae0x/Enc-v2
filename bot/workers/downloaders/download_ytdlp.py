"""Implementation for download ytdlp."""

from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

from bot.utils.download_errors import ReportedSourceAccessFailure, ReportedSourceReviewFailure
from bot.utils.os_utils import sanitize_filename

from . import download as facade


class YtDlp:
    async def start2(self, dl, file, message, e):
        self.host_cooldown_deferred = False
        self.download_error_meta = {}
        try:
            await self.log_download()
            self.time = ttt = facade.time.time()
            from bot.utils.source_session_manager import (
                AUTH_REQUIRED_JOB_KEY,
                AUTH_REQUIRED_METHOD_KEY,
                AUTH_REQUIRED_ORIGIN_KEY,
                SourceSessionError,
                is_queue_meta_auth_required,
                source_sessions,
            )

            job_qid = getattr(self, "queue_id", None)
            marker_meta = getattr(self, "auth_required_meta", None)
            if not isinstance(marker_meta, dict) and job_qid is not None:
                raw_meta = facade._bot.queue_meta.get(job_qid)
                marker_meta = raw_meta if isinstance(raw_meta, dict) else {}
            elif not isinstance(marker_meta, dict):
                marker_meta = {}
            auth_required = is_queue_meta_auth_required(marker_meta)
            auth_lease = None
            try:
                auth_lease = source_sessions.checkout_for_queue_job(
                    job_qid,
                    self.uri,
                    auth_required=auth_required,
                    expected_origin=marker_meta.get(AUTH_REQUIRED_ORIGIN_KEY),
                    expected_method=marker_meta.get(AUTH_REQUIRED_METHOD_KEY),
                    expected_job_id=marker_meta.get(AUTH_REQUIRED_JOB_KEY),
                )
            except SourceSessionError as auth_err:
                self.download_error = auth_err.code
                self.un_register()
                return None
            if auth_required and auth_lease is None:
                self.download_error = "authorization_required"
                self.un_register()
                return None

            if auth_lease is not None:
                uri_str = str(self.uri or "")
                if (
                    not uri_str.lower().startswith("https://")
                    or urlsplit(uri_str).path.lower().endswith(".torrent")
                ):
                    source_sessions.release_queue_job(
                        job_qid, consume=True, reason="unauthorized_source"
                    )
                    self.download_error = "unauthorized_source"
                    self.un_register()
                    return None
                from bot.utils.ytdlp_utils import download

                auth_dl = dl or sanitize_filename(
                    Path(urlsplit(uri_str).path).name, default="download"
                )
                target = await facade.asyncio.to_thread(
                    facade.safe_join_under, self.dl_folder or "downloads", auth_dl
                )
                display_name = (
                    getattr(self.dashboard_progress, "display_name", None)
                    or self.file_name
                    or facade.os.path.basename(target)
                )
                self.dashboard_progress.display_name = display_name

                async def _on_auth_progress(ev):
                    await self.progress_for_ytdlp(ev, ttt, e, display_name=display_name)

                self.authorized_source_used = True
                try:
                    self.path = await download(
                        self.uri,
                        target,
                        self.yt_height if self.yt_height is not None else "best",
                        cancelled=lambda: self.is_cancelled,
                        on_progress=_on_auth_progress,
                        on_meta=None,
                        public_mirror=False,
                        source_cover=False,
                        authorized_session=auth_lease,
                    )
                finally:
                    source_sessions.release_queue_job(
                        job_qid, consume=True, reason="authorization_required"
                    )
                self.un_register()
                return self.path

            if self.yt_height is not None:
                from bot.utils.host_circuit_breaker import with_mirrors
                from bot.utils.intel_settings import get_runtime_flag
                from bot.utils.ytdlp_utils import download

                target = await facade.asyncio.to_thread(
                    facade.safe_join_under, self.dl_folder or "downloads", dl
                )
                display_name = (
                    getattr(self.dashboard_progress, "display_name", None)
                    or self.file_name
                    or facade.os.path.basename(target)
                )
                self.dashboard_progress.display_name = display_name

                async def _on_yt_progress(ev):
                    await self.progress_for_ytdlp(ev, ttt, e, display_name=display_name)

                def _on_yt_meta(meta_info):
                    if isinstance(meta_info, dict):
                        self.resolved_meta.update(meta_info)

                async def fetch(url):
                    source_cover = (
                        get_runtime_flag("hd_video_cover")
                        and (getattr(self, "cover_mode", None) or get_runtime_flag("video_cover_mode")) == "source"
                    )
                    return await download(
                        url, target, self.yt_height, cancelled=lambda: self.is_cancelled,
                        on_progress=_on_yt_progress, on_meta=_on_yt_meta,
                        **({"public_mirror": True} if url != self.uri else {}),
                        **({"source_cover": True} if source_cover else {}),
                    )

                self.path = await with_mirrors(self.uri, fetch)
                self.un_register()
                return self.path
            uri = str(self.uri or "")
            torrent_path = None
            if uri.lower().startswith(("http://", "https://")):
                if self.aria2 and urlsplit(uri).path.lower().endswith(".torrent"):
                    folder = facade.safe_resolve_under(".", self.dl_folder or "downloads/")
                    name = f"torrent-{uuid4().hex}.torrent"
                    await self._download_http_direct(name, e)
                    torrent_path = folder / name
                else:
                    name = dl or sanitize_filename(Path(urlsplit(uri).path).name, default="download")
                    dl_res = await self._download_http_direct(name, e)
                    self.file_name = dl_res.name
                    await self.wait()
                    self.un_register()
                    return dl_res
            await facade.asyncio.sleep(3)
            if not self.aria2:
                raise RuntimeError("E404: Aria2 is currently not available.")
            dl_base = str(facade.safe_resolve_under(".", self.dl_folder or "downloads/"))
            if torrent_path is not None:
                try:
                    download = await facade.sync_to_async(self.aria2.add_torrent, torrent_path, {"dir": dl_base})
                finally:
                    await facade.file_io(torrent_path.unlink, missing_ok=True)
            elif uri.lower().startswith("magnet:"):
                downloads = await facade.sync_to_async(self.aria2.add, uri, {"dir": dl_base})
                download = downloads[0]
            elif ":" not in uri and Path(uri).suffix.lower() == ".torrent":
                path = facade.safe_resolve_under(".", uri)
                download = await facade.sync_to_async(self.aria2.add_torrent, path, {"dir": dl_base})
            else:
                raise ValueError("Unsupported download URI")
            self.uri_gid = download.gid
            download = await facade.sync_to_async(self.aria2.get_download, self.uri_gid)
            while True:
                if message:
                    download = await self.progress_for_aria2(download, ttt, e)
                else:
                    download = await self.progress_for_aria2(
                        download, ttt, e, silent=True
                    )
                if not download:
                    break
                if download.is_complete:
                    break
            await self.wait()
            self.un_register()
            return download

        except facade.asyncio.CancelledError:
            self.download_error = "Download was cancelled"
            self.is_cancelled = True
            await self.clean_download()
            self.un_register(force=True)
            if self.yt_height is not None and not facade.asyncio.current_task().cancelling():
                return None
            raise

        except Exception as err:
            import re as _re

            from bot.utils.host_circuit_breaker import HostCoolingDownError

            if isinstance(err, HostCoolingDownError):
                self.host_cooldown_deferred = True
                self.download_error = str(err)
                try:
                    from bot.utils.host_telemetry import record_download_event

                    record_download_event(
                        str(getattr(self, "uri", "") or ""),
                        ok=False,
                        mode="authorized" if getattr(self, "authorized_source_used", False) else ("yt-dlp" if self.yt_height is not None else "direct-http"),
                        error_category="rate_limited",
                        stage="cooldown_defer",
                        retry_reason="host_cooldown",
                        session_state="authorized" if getattr(self, "authorized_source_used", False) else "public",
                    )
                except Exception:
                    pass
                await self.clean_download()
                self.un_register()
                return None
            meta = {}
            err_cat = getattr(err, "error_category", None)
            if isinstance(err_cat, str) and err_cat.strip():
                meta["error_category"] = err_cat.strip().lower()[:48]
            err_ev = getattr(err, "evidence_code", None)
            if isinstance(err_ev, str) and err_ev.strip():
                meta["evidence_code"] = err_ev.strip().lower()[:48]
            raw_status = getattr(err, "http_status", None)
            if type(raw_status) is not int:
                raw_status = getattr(err, "status", None)
            if type(raw_status) is int and 100 <= raw_status <= 599:
                meta["http_status"] = raw_status
            if not getattr(self, "authorized_source_used", False):
                from bot.utils.download_errors import sanitize_exc_class, sanitize_phase

                err_ext = getattr(err, "extractor", None)
                if isinstance(err_ext, str) and err_ext.strip():
                    meta["extractor"] = err_ext.strip().lower()[:48]
                err_phase = sanitize_phase(getattr(err, "phase", None))
                if err_phase:
                    meta["phase"] = err_phase
                err_exc = sanitize_exc_class(getattr(err, "exc_class", None))
                if err_exc:
                    meta["exc_class"] = err_exc
            err_ver = getattr(err, "ytdlp_version", None)
            if isinstance(err_ver, str) and err_ver.strip():
                meta["ytdlp_version"] = err_ver.strip()[:32]
            err_stage = getattr(err, "stage", None)
            if isinstance(err_stage, str) and err_stage.strip():
                meta["stage"] = err_stage.strip().lower()[:32]
            err_elapsed = getattr(err, "elapsed_ms", None)
            if isinstance(err_elapsed, (int, float)) and not isinstance(err_elapsed, bool) and err_elapsed >= 0.0:
                meta["elapsed_ms"] = round(float(err_elapsed), 1)
            err_timings = getattr(err, "stage_timings", None)
            if isinstance(err_timings, dict) and err_timings:
                meta["stage_timings"] = dict(err_timings)
            err_retry = getattr(err, "retry_decision", None)
            if isinstance(err_retry, str) and err_retry.strip():
                meta["retry_decision"] = err_retry.strip().lower()[:48]
            if meta:
                self.download_error_meta = meta
            err_text = str(err) or "Download error"
            if type(raw_status) is int and 100 <= raw_status <= 599 and ("url=" in err_text.lower() or "http://" in err_text.lower() or "https://" in err_text.lower()):
                err_msg = str(getattr(err, "message", "") or "").strip()
                err_msg = _re.sub(r"https?://\S+", "[redacted-url]", err_msg)
                err_text = f"HTTP Error {raw_status}: {err_msg}" if err_msg else f"HTTP Error {raw_status}"
            elif "https://" in err_text.lower() or "http://" in err_text.lower():
                err_text = _re.sub(r"https?://\S+", "[redacted-url]", err_text)
            self.download_error = self.download_error or err_text or "Download error"
            await self.clean_download()
            self.un_register()
            # The worker already emitted an actionable, redacted error for
            # this exact typed access denial or source-review observation. Retain failure/cleanup semantics
            # without duplicating it as a traceback. Unrecognized errors log.
            if not isinstance(err, (ReportedSourceAccessFailure, ReportedSourceReviewFailure)):
                await facade.logger(err)
            return None
