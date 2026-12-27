"""Implementation for dl torrent."""

from . import dl_helpers as facade


def clean_aria_dl(download):
    aria2 = facade.get_aria2()
    download.remove(force=True, files=True)
    if download.following_id:
        download = aria2.get_download(download.following_id)
        download.remove(force=True, files=True)


def rm_leech_file(*gids):
    for gid in gids:
        try:
            if not gid:
                continue
            aria2 = facade.get_aria2()
            download = aria2.get_download(gid)
            download.remove(force=True, files=True)
            if download.followed_by_ids:
                download = aria2.get_download(download.followed_by_ids[0])
                download.remove(force=True, files=True)
        except Exception as _exc:
            facade.log(_exc)


def get_qbclient(temp=False):
    if facade.qbClient is None:
        raise RuntimeError("qbittorrent-api is not installed in this environment.")
    port = facade.conf.QBIT_PORT if not temp else facade.conf.QBIT_PORT2
    return facade.qbClient(
        host="localhost",
        port=port,
        VERIFY_WEBUI_CERTIFICATE=False,
        REQUESTS_ARGS={"timeout": (30, 60)},
    )


async def rm_torrent_file(*hashes, qb=None):
    if not qb:
        qb = await facade.sync_to_async(facade.get_qbclient)
    for hash in hashes:
        try:
            await facade.sync_to_async(
                qb.torrents_delete, delete_files=True, torrent_hashes=hash
            )
        except Exception as _exc:
            facade.log(_exc)


async def rm_torrent_tag(*tags, qb=None):
    if not qb:
        qb = await facade.sync_to_async(facade.get_qbclient)
    for tag in tags:
        try:
            await facade.sync_to_async(qb.torrents_delete_tags, tags=tag)
        except Exception as _exc:
            facade.log(_exc)


async def get_files_from_torrent(hash, tag=None, qb=None):
    # qb.login()
    qb = await facade.sync_to_async(facade.get_qbclient) if not qb else qb
    torrent = await facade.sync_to_async(qb.torrents_info, torrent_hashes=hash, tag=tag)
    if not torrent:
        return []
    files = torrent[0].files
    file_list = [file["name"] for file in files]
    return file_list


async def get_leech_name(url):
    aria2 = facade.get_aria2()
    dinfo = facade.Qbit_c()
    download = None
    downloads = None
    try:
        url = facade.replace_proxy(url)
        downloads = await facade.sync_to_async(aria2.add, url, {"dir": f"{facade.os.getcwd()}/temp"})
        download = downloads[0] if downloads else None
        c_time = facade.time.time()
        while True:
            download = await facade.sync_to_async(aria2.get_download, downloads[0].gid)
            download = download.live
            if download.followed_by_ids:
                gid = download.followed_by_ids[0]
                download = await facade.sync_to_async(aria2.get_download, gid)
            if facade.time.time() - c_time > 300:
                dinfo.error = "E408: Getting filename timed out."
                break
            if download.status == "error":
                dinfo.error = "E" + download.error_code + ": " + download.error_message
                break
            if download.name.startswith("[METADATA]") or download.name.endswith(
                ".torrent"
            ):
                await facade.asyncio.sleep(1)
                continue
            if not download.total_length and (
                not (ext := facade.os.path.splitext(download.name)[1]) or "?" in ext
            ):
                await facade.asyncio.sleep(1)
                continue
            if not download.bittorrent:
                file_path = str(download.files[0].path.absolute())
                dir_path = str(download.dir.absolute())
                if not file_path.startswith(dir_path):
                    await facade.asyncio.sleep(1)
                    continue

            dinfo.name = download.name
            break
    except facade.asyncio.CancelledError:
        raise
    except Exception as e:
        dinfo.error = e
        await facade.logger(e)
    finally:
        target_dl = download or (downloads[0] if downloads else None)
        if target_dl is not None:
            try:
                await facade.sync_to_async(facade.clean_aria_dl, target_dl)
            except Exception:
                pass
    return dinfo


async def base_get_torrent(url):
    qinfo = facade.Qbit_c()
    tag = "qb_dl" + str(facade.uuid.uuid4())
    url = facade.replace_proxy(url)
    qb = None
    q_hash = None
    try:
        qb = await facade.sync_to_async(facade.get_qbclient, True)
        op = await facade.sync_to_async(
            qb.torrents_add,
            url,
            save_path=facade.os.getcwd() + "/temp",
            seeding_time_limit=0,
            is_paused=False,
            tags=tag,
        )
        st = facade.time.time()
        if op.lower() == "ok.":
            tor_info = await facade.sync_to_async(qb.torrents_info, tag=tag)
            if len(tor_info) == 0:
                while True:
                    tor_info = await facade.sync_to_async(qb.torrents_info, tag=tag)
                    if len(tor_info) > 0:
                        break
                    elif facade.time.time() - st >= facade.conf.QBIT_TIMEOUT:
                        qinfo.error = "Failed to add torrent…"
                        return qinfo
                    await facade.asyncio.sleep(1)
        else:
            qinfo.error = "This Torrent already added or unsupported/invalid link/file"
            return qinfo
        q_hash = tor_info[0].hash
        if tor_info[0].state == "metaDL":
            st = facade.time.time()
            while True:
                tor_info = await facade.sync_to_async(qb.torrents.info, tag=tag)
                if not tor_info:
                    qinfo.error = "Torrent disappeared while getting metadata…"
                    return qinfo
                q_hash = tor_info[0].hash
                if tor_info[0].state != "metaDL":
                    break
                elif facade.time.time() - st >= 360:
                    qinfo.error = "Failed to get metadata…"
                    return qinfo
                await facade.asyncio.sleep(1)
        if tor_info[0].state == "error":
            qinfo.error = "An unknown error occurred."
            return qinfo
        qinfo.hash = tor_info[0].hash
        q_hash = qinfo.hash
        await facade.sync_to_async(qb.torrents_pause, torrent_hashes=qinfo.hash)
        qinfo.file_list = await facade.get_files_from_torrent(qinfo.hash, tag, qb)
        qinfo.count = len(qinfo.file_list)
        name = (facade.os.path.split(qinfo.file_list[0]))[1] if qinfo.count == 1 else None
        qinfo.name = name or tor_info[0].name
    except facade.asyncio.CancelledError:
        raise
    except Exception as e:
        qinfo.error = e
        await facade.logger(e)
    finally:
        if q_hash and qb is not None:
            try:
                await facade.rm_torrent_file(q_hash, qb=qb)
            except Exception:
                pass
        if qb is not None:
            try:
                await facade.rm_torrent_tag(tag, qb=qb)
            except Exception:
                pass
    return qinfo


async def get_torrent(url):
    async with facade.qb_lock:
        return await facade.base_get_torrent(url)
