"""Implementation for download ytdlp."""

from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

from bot.utils.download_errors import ReportedSourceAccessFailure
from bot.utils.os_utils import sanitize_filename

from . import download as facade


class YtDlp:
    async def start2(self, dl, file, message, e):
        self.host_cooldown_deferred = False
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
            from bot.utils.host_circuit_breaker import HostCoolingDownError

            if isinstance(err, HostCoolingDownError):
                self.host_cooldown_deferred = True
                self.download_error = str(err)
                await self.clean_download()
                self.un_register()
                return None
            self.download_error = self.download_error or str(err) or "Download error"
            await self.clean_download()
            self.un_register()
            # The worker already emitted an actionable, redacted error for
            # this exact typed access denial. Retain failure/cleanup semantics
            # without duplicating it as a traceback. Unrecognized errors log.
            if not isinstance(err, ReportedSourceAccessFailure):
                await facade.logger(err)
            return None
