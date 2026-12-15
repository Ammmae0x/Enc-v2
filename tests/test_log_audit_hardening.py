"""Unit tests for production-log audit hardening batch (L1-L4)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.utils import ani_utils
from bot.utils.tg_gate import TelegramMediaGate
from bot.workers.downloaders.download import Downloader


# ---------------------------------------------------------------------------
# L1: anitopy list-episode normalization & .mkv exception fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l1_list_episode_and_mov_fallback_in_parse():
    raw_mov = "Anna+Curvy+(TheGorillaGrip,+Goon4Ana)+4-45.mov"
    with (
        patch.object(ani_utils, "file_exists", return_value=False),
        patch.object(ani_utils, "get_file_tag", AsyncMock(return_value=None)),
        patch.object(ani_utils, "get_cus_tag", AsyncMock(return_value=None)),
        patch.object(ani_utils, "get_codec", AsyncMock(return_value="Opus")),
        patch.object(ani_utils, "filter_name", AsyncMock(side_effect=lambda n, _f: (n, None, None))),
        patch.object(ani_utils, "auto_rename", AsyncMock(side_effect=lambda f, _o, _a: f)),
    ):
        fn1, fn2 = await ani_utils.parse(raw_mov, _file=raw_mov, anilist=False)

    assert "4-45" in fn1
    assert fn1.lower().endswith(".mkv")
    assert ".mov" not in fn1.lower()

    # Forced exception inside parse() strips raw container extension and forces .mkv
    with (
        patch.object(ani_utils.anitopy, "parse", side_effect=RuntimeError("boom")),
        patch.object(ani_utils, "logger", AsyncMock()),
    ):
        for bad_name in ("clip.mov", "old_rip.avi", "legacy.flv", "mobile.3gp"):
            out1, out2 = await ani_utils.parse(bad_name, _file=bad_name, anilist=False)
            assert out1.lower().endswith(".mkv"), bad_name
            assert out2.lower().endswith(".mkv"), bad_name
            ext = bad_name.rsplit(".", 1)[1]
            assert f".{ext}" not in out1.lower(), bad_name

        # Non-container trailing year like .2024 must be preserved before .mkv
        yr1, yr2 = await ani_utils.parse("Show.2024", _file="Show.2024", anilist=False)
        assert yr1.lower().endswith(".mkv")
        assert "Show.2024" in yr1
        assert yr1 == yr2


@pytest.mark.asyncio
async def test_l1_list_fields_handled_across_cap_and_thumb_helpers():
    list_parsed = {
        "anime_title": ["My", "Show"],
        "episode_number": ["4", "45"],
        "anime_season": ["02"],
        "release_group": ["Sub", "Grp"],
        "release_information": ["END"],
        "anime_year": ["2025"],
        "episode_title": ["Part", "One"],
        "source": ["WEB"],
    }
    with (
        patch.object(ani_utils.anitopy, "parse", return_value=list_parsed),
        patch.object(ani_utils, "file_exists", return_value=False),
        patch.object(ani_utils, "get_file_tag", AsyncMock(return_value=None)),
        patch.object(ani_utils, "get_cus_tag", AsyncMock(return_value="")),
        patch.object(ani_utils, "get_codec", AsyncMock(return_value="HEVC")),
        patch.object(ani_utils, "filter_name", AsyncMock(side_effect=lambda n, _f: (n, None, None))),
        patch.object(
            ani_utils,
            "auto_rename",
            AsyncMock(side_effect=lambda *a, **kw: (True, a[0]) if kw.get("general") else a[0]),
        ),
    ):
        with patch.object(ani_utils.conf, "EXT_CAP", True), patch.object(ani_utils.conf, "FL_CAP", False):
            cap_ext = await ani_utils.custcap("x.mkv", "x.mkv", anilist=False)
        assert "4-45" in cap_ext

        cap_simple = await ani_utils.simplecap("x.mkv", "x.mkv", anilist=False)
        assert "4-45" in cap_simple

        d_title, d_ep, d_sn, d_rg = await ani_utils.dynamicthumb("x.mkv", anilist=False)
        assert d_title == "My Show"
        assert d_ep == "4-45"
        assert d_sn == "2"
        assert d_rg == "Sub Grp"


# ---------------------------------------------------------------------------
# L2: Transient ConnectionError / OSError / TimeoutError retries in Downloader
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l2_downloader_retries_transient_errors_and_succeeds(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "video.mkv"
    msg = SimpleNamespace(id=101, media="MessageMediaType.VIDEO", video=SimpleNamespace(file_id="fid"))

    for exc in (ConnectionError("Session is stopped"), asyncio.TimeoutError(), OSError("reset by peer")):
        dl = Downloader(sender=123, lc=None, _id="dl_retry", folder=str(tmp_path))
        dl.log_download = AsyncMock()
        dl.wait = AsyncMock()
        clean_spy = AsyncMock()
        dl.clean_download = clean_spy

        calls = 0

        async def _flaky_dl(*_a, _err=exc, **_kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _err
            out_file.write_bytes(b"ok-bytes")
            return str(out_file)

        sleeps: list[float] = []

        async def _fake_sleep(sec):
            sleeps.append(sec)

        with (
            patch("bot.workers.downloaders.download.pyro.download_media", side_effect=_flaky_dl),
            patch("bot.workers.downloaders.download.asyncio.sleep", side_effect=_fake_sleep),
        ):
            res = await dl.start(dl="video.mkv", file=None, message=msg, e=None)

        assert res == str(out_file)
        assert calls == 2
        assert sleeps == [2.0]
        clean_spy.assert_awaited_once()
        out_file.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_l2_downloader_exhausts_transient_retries_and_honors_cancel(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    msg = SimpleNamespace(id=102, media="MessageMediaType.VIDEO", video=SimpleNamespace(file_id="fid"))

    # Exhaustion path
    dl = Downloader(sender=123, lc=None, _id="dl_exhaust", folder=str(tmp_path))
    dl.log_download = AsyncMock()
    dl.clean_download = AsyncMock()
    dl.un_register = MagicMock()
    sleeps: list[float] = []

    async def _fake_sleep(sec):
        sleeps.append(sec)

    with (
        patch(
            "bot.workers.downloaders.download.pyro.download_media",
            AsyncMock(side_effect=ConnectionError("Session is stopped")),
        ) as m_dl,
        patch("bot.workers.downloaders.download.asyncio.sleep", side_effect=_fake_sleep),
        patch("bot.workers.downloaders.download.logger", AsyncMock()) as m_logger,
    ):
        res = await dl.start(dl="fail.mkv", file=None, message=msg, e=None)

    assert res is None
    assert m_dl.await_count == 3
    assert sleeps == [2.0, 4.0]
    assert "ConnectionError" in (dl.download_error or "")
    assert dl.clean_download.await_count == 3
    dl.un_register.assert_called_once()
    m_logger.assert_awaited_once()

    # Immediate abort when is_cancelled=True
    dl_cancel = Downloader(sender=123, lc=None, _id="dl_abort", folder=str(tmp_path))
    dl_cancel.log_download = AsyncMock()
    dl_cancel.clean_download = AsyncMock()
    dl_cancel.un_register = MagicMock()

    async def _cancel_during_dl(*_a, **_kw):
        dl_cancel.is_cancelled = True
        raise ConnectionError("Session is stopped")

    with (
        patch("bot.workers.downloaders.download.pyro.download_media", side_effect=_cancel_during_dl) as m_dlc,
        patch("bot.workers.downloaders.download.asyncio.sleep", AsyncMock()) as m_sleep,
    ):
        res_c = await dl_cancel.start(dl="abort.mkv", file=None, message=msg, e=None)

    assert res_c is None
    assert m_dlc.call_count == 1
    m_sleep.assert_not_awaited()
    dl_cancel.un_register.assert_called_once()

    # CancelledError re-raises immediately
    dl_ce = Downloader(sender=123, lc=None, _id="dl_ce", folder=str(tmp_path))
    dl_ce.log_download = AsyncMock()
    dl_ce.clean_download = AsyncMock()
    dl_ce.un_register = MagicMock()
    with patch(
        "bot.workers.downloaders.download.pyro.download_media",
        AsyncMock(side_effect=asyncio.CancelledError()),
    ):
        with pytest.raises(asyncio.CancelledError):
            await dl_ce.start(dl="ce.mkv", file=None, message=msg, e=None)
    dl_ce.un_register.assert_called_once_with(force=True)


# ---------------------------------------------------------------------------
# L3: Time-based idle decay on per-DC GetFile AIMD state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l3_per_dc_aimd_idle_decay_and_active_dc_telemetry(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr("bot.utils.tg_gate.time.monotonic", lambda: clock[0])

    gate = TelegramMediaGate(
        getfile_concurrency=2,
        getfile_min_interval=0.08,
        getfile_adaptive=True,
        getfile_idle_decay_seconds=300.0,
    )

    # DC 2 disconnects at t=1000.0 -> penalized (eff_conc=1, interval>0.08)
    gate.record_getfile_disconnect(ConnectionResetError("Connection closed by the server"), dc_id=2)
    stats_1000 = gate.get_per_dc_stats()
    assert stats_1000[2]["effective_concurrency"] == 1
    assert stats_1000[2]["dynamic_interval"] == pytest.approx(0.31, abs=1e-4)

    # At t=1010.0, DC 4 handles an active download -> log_download_complete reports DC 4's healthy state (2, 0.080s)
    clock[0] = 1010.0
    snap = gate.snapshot_aimd_counters()
    async with gate.getfile_slot(dc_id=4):
        gate.record_getfile_success(dc_id=4)

    with caplog.at_level(logging.INFO, logger="bot.utils.tg_gate"):
        gate.log_download_complete("ep04.mkv", 50 * 1024 * 1024, 5.0, snap)

    assert "eff_conc=2, eff_interval=0.080s" in caplog.text

    # Before 300s (t=1299.0), DC 2 remains penalized
    clock[0] = 1299.0
    stats_pre = gate.get_per_dc_stats()
    assert stats_pre[2]["effective_concurrency"] == 1
    assert stats_pre[2]["dynamic_interval"] == pytest.approx(0.31, abs=1e-4)

    # After >= 300s idle (t=1305.0), DC 2 decays back to baseline cleanly
    clock[0] = 1305.0
    eff_c, eff_iv = gate._aggregate_aimd_state()
    assert eff_c == 2
    assert eff_iv == pytest.approx(0.08, abs=1e-6)

    stats_post = gate.get_per_dc_stats()
    assert stats_post[2]["effective_concurrency"] == 2
    assert stats_post[2]["dynamic_interval"] == pytest.approx(0.08, abs=1e-6)

    # Re-acquiring DC 2 slot also reflects decayed baseline without residual cooldown
    gate.record_getfile_disconnect(ConnectionResetError("again"), dc_id=2)
    assert gate.get_per_dc_stats()[2]["effective_concurrency"] == 1
    clock[0] += 301.0
    async with gate.getfile_slot(dc_id=2):
        pass
    assert gate.get_per_dc_stats()[2]["effective_concurrency"] == 2
    assert gate.get_per_dc_stats()[2]["dynamic_interval"] == pytest.approx(0.08, abs=1e-6)


# ---------------------------------------------------------------------------
# L4: AniList lexical match guard against false-positive non-anime renames
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query, media, expected",
    [
        ("Frieren", {"title": {"english": "Frieren: Beyond Journey's End", "romaji": "Sousou no Frieren"}}, True),
        ("Attack on Titan", {"title": {"english": "Attack on Titan", "romaji": "Shingeki no Kyojin"}}, True),
        ("Re Zero", {"title": {"english": "Re:ZERO -Starting Life in Another World-"}}, True),
        ("Solo Leveling", {"title": {"english": "Solo Leveling", "romaji": "Ore dake Level Up na Ken"}}, True),
        ("Dandadan", {"title": {"english": "DAN DA DAN", "romaji": "Dandadan"}}, True),
        ("My Anime", {"title": {"english": "My Anime"}}, True),
        (
            "Anna+Curvy+(TheGorillaGrip,+Goon4Ana)",
            {"title": {"english": "Beautifulday", "romaji": "Beautifulday"}},
            False,
        ),
        ("f47ac10b-58cc-4372-a567-0e02b2c3d479", {"title": {"english": "The Big O"}}, False),
        ("VID_20250412_183022", {"title": {"english": "Cowboy Bebop"}}, False),
    ],
)
def test_l4_is_valid_anilist_match_matrix(query, media, expected):
    assert ani_utils._is_valid_anilist_match(query, media) is expected


@pytest.mark.asyncio
async def test_l4_parse_and_dynamicthumb_reject_bogus_anilist_matches():
    bogus_media = {
        "id": 999,
        "title": {"english": "Cowboy Bebop", "romaji": "Cowboy Bebop", "native": "カウボーイビバップ"},
        "countryOfOrigin": "JP",
        "episodes": 26,
        "coverImage": {"extraLarge": "https://img.anili.st/media/999"},
    }
    valid_media = {
        "id": 154587,
        "title": {"english": "Frieren: Beyond Journey's End", "romaji": "Sousou no Frieren"},
        "countryOfOrigin": "JP",
        "episodes": 28,
        "coverImage": {"extraLarge": "https://img.anili.st/media/154587"},
    }

    with (
        patch.object(ani_utils, "file_exists", return_value=False),
        patch.object(ani_utils, "get_file_tag", AsyncMock(return_value=None)),
        patch.object(ani_utils, "get_cus_tag", AsyncMock(return_value=None)),
        patch.object(ani_utils, "get_codec", AsyncMock(return_value="HEVC")),
        patch.object(ani_utils, "conconvert", return_value="Jpn"),
        patch.object(ani_utils, "filter_name", AsyncMock(side_effect=lambda n, _f: (n, None, None))),
        patch.object(ani_utils, "auto_rename", AsyncMock(side_effect=lambda *a, **_kw: (True, a[0]) if _kw.get("general") else a[0])),
        patch.object(ani_utils, "p_dl") as m_pdl,
    ):
        # 1. UUID filename returning Cowboy Bebop is rejected cleanly in parse() & dynamicthumb()
        with patch.object(ani_utils, "get_ani_info", AsyncMock(return_value=bogus_media)):
            fn1, fn2 = await ani_utils.parse(
                "f47ac10b-58cc-4372-a567-0e02b2c3d479.mp4",
                _file="f47ac10b-58cc-4372-a567-0e02b2c3d479.mp4",
                anilist=True,
            )
            assert "Cowboy Bebop" not in fn1
            assert "Cowboy Bebop" not in fn2
            await ani_utils.dynamicthumb("f47ac10b-58cc-4372-a567-0e02b2c3d479.mp4", anilist=True)
            m_pdl.assert_not_called()

        # 2. Legitimate anime title Frieren accepts AniList match & downloads cover
        with patch.object(ani_utils, "get_ani_info", AsyncMock(return_value=valid_media)):
            fn_ok, _ = await ani_utils.parse("[Sub] Frieren - 01.mkv", _file="Frieren - 01.mkv", anilist=True)
            assert "Frieren" in fn_ok
            await ani_utils.dynamicthumb("[Sub] Frieren - 01.mkv", anilist=True)
            m_pdl.assert_called_once()
