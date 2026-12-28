from bot.workers.downloaders import dl_helpers, dl_prefetch, download, download_direct


def test_download_facade_identity_and_shared_state(monkeypatch):
    assert download.Downloader._download_http_direct is download_direct.DirectHTTP._download_http_direct
    assert dl_helpers.PrefetchManager is dl_prefetch.PrefetchManager
    monkeypatch.setattr(dl_helpers, "_last_dl_heartbeat_seq", 88)
    assert dl_helpers.record_download_heartbeat() == 89
    assert dl_helpers._last_dl_heartbeat_seq == 89
    assert "Downloader" in download.__all__
    assert "cache_dl" in dl_helpers.__all__
