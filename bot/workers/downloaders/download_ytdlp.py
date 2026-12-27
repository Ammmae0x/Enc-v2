"""Implementation for download ytdlp."""

from . import download as facade


class YtDlp:
    async def start2(self, dl, file, message, e):
        try:
            await self.log_download()
            self.time = ttt = facade.time.time()
            if self.yt_height is not None:
                from bot.utils.ytdlp_utils import download
                target = await facade.asyncio.to_thread(facade.safe_join_under, self.dl_folder or "downloads", dl)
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

                from bot.utils.host_circuit_breaker import with_mirrors

                async def fetch(url):
                    return await download(
                        url, target, self.yt_height, cancelled=lambda: self.is_cancelled,
                        on_progress=_on_yt_progress, on_meta=_on_yt_meta,
                        **({"public_mirror": True} if url != self.uri else {}),
                    )

                self.path = await with_mirrors(self.uri, fetch)
                self.un_register()
                return self.path
            await facade.asyncio.sleep(3)
            is_http_uri = str(self.uri or "").lower().startswith(("http://", "https://"))
            qmeta = (facade._bot.queue_meta or {}).get(self.id) if hasattr(facade._bot, "queue_meta") else None
            force_direct_public = bool(
                is_http_uri
                and isinstance(qmeta, dict)
                and qmeta.get("source") == "web"
            )
            if not self.aria2 or force_direct_public:
                if is_http_uri:
                    dl_res = await self._download_http_direct(dl, e)
                    await self.wait()
                    self.un_register()
                    return dl_res
                self.download_error = "E404: Aria2 is currently not available."
                raise Exception(self.download_error)
            dl_base = str(facade.safe_resolve_under(".", self.dl_folder or "downloads/"))
            downloads = await facade.sync_to_async(
                self.aria2.add, self.uri, {"dir": dl_base}
            )
            self.uri_gid = downloads[0].gid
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
            self.download_error = self.download_error or str(err) or "Download error"
            await self.clean_download()
            self.un_register()
            await facade.logger(err)
            return None
