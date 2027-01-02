"""Data-driven SSRF-guarded yt-dlp adapters for Tier 3 KVS/HTML5 and Tier 5 public hosts.

Self-contained (stdlib + yt_dlp only) so ytdlp_worker.py can load it under `python3 -I`.
All HTTP traffic goes through the parent YoutubeDL instance's GuardedDL.urlopen().
Never implements DRM circumvention, login/paywall bypasses, or JS/Cloudflare challenge hacks.
"""

from __future__ import annotations

import base64
import html
import ipaddress
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MAX_EXTRACTOR_BODY_BYTES = 4 * 1024 * 1024


class _BoundedResponseReader:
    """Wrap a yt-dlp HTTP response handle so cumulative reads cannot exceed limit bytes."""

    def __init__(self, inner: Any, limit: int = _MAX_EXTRACTOR_BODY_BYTES) -> None:
        self._inner = inner
        self._limit = int(limit)
        self._bytes_read = 0

    def _raise_limit(self) -> None:
        self._close_inner()
        raise ExtractorError(
            f"Response exceeded the {self._limit // (1024 * 1024)} MiB limit",
            expected=True,
        )

    def _check_header_and_remaining(self) -> int:
        hdrs = getattr(self._inner, "headers", None)
        if hdrs is not None and hasattr(hdrs, "get"):
            cl_raw = str(hdrs.get("Content-Length") or hdrs.get("content-length") or "").strip()
            if cl_raw.isascii() and cl_raw.isdigit() and int(cl_raw) > self._limit:
                self._raise_limit()
        remaining = self._limit - self._bytes_read
        if remaining < 0:
            self._raise_limit()
        return remaining

    def read(self, amt: int | None = None) -> bytes:
        remaining = self._check_header_and_remaining()
        # A finite read must not consume a lookahead byte and discard it.
        # Probe past the limit only when the requested read would cross it.
        if amt == 0:
            return b""
        target = remaining + 1 if amt is None or amt < 0 else min(int(amt), remaining + 1)
        buf = bytearray()
        while len(buf) < target:
            want = min(65536, target - len(buf))
            if want <= 0:
                break
            chunk = self._inner.read(want)
            if not chunk:
                break
            buf.extend(chunk)
        self._bytes_read += len(buf)
        if self._bytes_read > self._limit:
            self._raise_limit()
        return bytes(buf)

    def readline(self, size: int | None = -1) -> bytes:
        remaining = self._check_header_and_remaining()
        if size == 0:
            return b""
        target = remaining + 1 if size is None or size < 0 else min(int(size), remaining + 1)
        data = self._inner.readline(target)
        if not data:
            return b""
        self._bytes_read += len(data)
        if self._bytes_read > self._limit:
            self._raise_limit()
        return bytes(data)

    def readinto(self, b: Any) -> int:
        self._check_header_and_remaining()
        with memoryview(b).cast("B") as view:
            if view.nbytes == 0:
                return 0
            data = self.read(view.nbytes)
            n = len(data)
            view[:n] = data
            return n

    def _close_inner(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except (OSError, ValueError):
                pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _BoundedResponseMixin:
    """Bound all InfoExtractor webpage/JSON reads under `python3 -I` for 1 GiB RAM safety."""

    _max_response_bytes = _MAX_EXTRACTOR_BODY_BYTES

    def _webpage_read_content(self, urlh, url_or_request, video_id, *args, **kwargs):
        if urlh is not None and callable(getattr(urlh, "read", None)):
            urlh = _BoundedResponseReader(urlh, self._max_response_bytes)
        return super()._webpage_read_content(urlh, url_or_request, video_id, *args, **kwargs)

_VIDEO_EXTS = frozenset({".mp4", ".m4v", ".mkv", ".mov", ".webm", ".avi", ".ts", ".flv", ".ogv"})
_COOMER_VIDEO_EXTS = frozenset({".mp4", ".m4v", ".mkv", ".mov", ".webm"})
_NON_VIDEO_EXTS = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg",
        ".zip", ".rar", ".7z", ".tar", ".gz", ".pdf", ".txt",
        ".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg",
    }
)

_COOMER_DOMAINS = ("coomer.st", "coomer.su", "coomer.party")
_KEMONO_DOMAINS = ("kemono.cr", "kemono.su", "kemono.party")
_PIXELDRAIN_DOMAINS = ("pixeldrain.com", "pixeldrain.net", "pixeldrain.dev")
_MEDIAFIRE_DOMAINS = ("mediafire.com",)
_SENDVID_DOMAINS = ("sendvid.com",)
_TURBO_DOMAINS = ("turbo.cr",)
_CHIBISAFE_DOMAINS = ("safe.moe", "k.koyu.space", "chibisafe.app")

# Tier 2/3/4 KVS & HTML5 ecosystems lacking a working built-in yt-dlp extractor in yt-dlp 2026.12.
_KVS_FALLBACK_DOMAINS = (
    "shemalez.com",
    "thegay.com",
    "pornzog.com",
    "manysex.com",
    "uiporn.com",
    "porntrex.com",
    "hqporner.com",
    "fapello.com",
    "josporn.net",
    "tubedupe.com",
    # Live-verified Wave 1-4 expansion (KVS/HTML5 required over broken/missing built-in IE)
    "alphaporno.com",
    "alotporn.com",
    "hdporn.video",
    "hdsex.org",
    "lovehomeporn.com",
    "peekvids.com",
    "playvids.com",
    "tabootube.xxx",
    "theclassicporn.com",
    "zbporn.com",
    "livestreamfails.com",
    "loom.com",
    "megatv.com",
    "teachertube.com",
    "video.lastampa.it",
    "video.sky.it",
    "videolectures.net",
    "winsports.co",
    # Live-verified Wave 2 expansion (KVS/HTML5 required over broken/missing built-in IE)
    "daftsex.app",
    "fullxcinema.com",
    "gaytube.com",
    "megatube.xxx",
    "shemale6.com",
    "shemalestube.com",
    "strip2.co",
    "zbporn.tv",
    # Live-verified Wave 3 expansion (KVS/HTML5 unlocked or upgraded over built-in/GenericIE)
    "camshows.tv",
    "fau.tv",
    "furbooru.org",
    "hentaiworld.me",
    "jizzonme.org",
    "manebooru.art",
    "nudez.com",
    "pornway.com",
    "pornwex.tv",
    "rule34.us",
    "tantabus.ai",
    "xxxvogue.net",
    # Live-verified Wave 4 expansion (KVS/HTML5 unlocked over broken/missing built-in IE)
    "beeg.click",
    "beeg.today",
    "bigcitytv.de",
    "cbssports.com",
    "dvojka.rozhlas.cz",
    "metro.cz",
    "video.huffingtonpost.it",
    "video.lasentinella.gelocal.it",
    "video.repubblica.it",
    # Live-verified Wave 5 expansion (KVS/HTML5 unlocked over missing built-in IE)
    "daftsex.porn",
    "hornyfap.com",
    "pornorama.com",
    "xdporn.com",
    # Live-verified Wave 6 expansion (KVS/HTML5/FluidPlayer/Video.js without built-in yt-dlp IE)
    "12milf.com",
    "3dhentai.tube",
    "8kmilfs.com",
    "8kteens.com",
    "abchoes.com",
    "aflamaljins.com",
    "ah-me.com",
    "aliensfuckedme.com",
    "allmatureporn.tv",
    "amateurest.com",
    "amateurporn.me",
    "amateurtvx.com",
    "analacrobats.com",
    "analbitching.com",
    "analporn.com",
    "animationsxxx.com",
    "animesex.club",
    "anygay.com",
    "anyshemale.com",
    "arabxn.com",
    "arporntube.com",
    "asianporn.tube",
    "asianxxx.tv",
    "assfocused.com",
    "babes34.me",
    "babestare.com",
    "baddies.xxx",
    "ballsandboobs.com",
    "bigassporn.tv",
    "bigassporni.com",
    "bigcocker.com",
    "bjchicks.com",
    "blacksexvideos.xxx",
    "blowjobit.com",
    "blowjobs.pro",
    "bravoerotica.net",
    "buzz.porn",
    "cartoonporn.pro",
    "cartoonporn.tv",
    "celebsnudeworld.com",
    "celebsroulette.com",
    "chinesexxxporns.com",
    "chinesexxxtube.com",
    "clicporn.com",
    "cougarpornic.com",
    "cremz.com",
    "cuckold69.com",
    "cuckoldsporn.com",
    "daftsextube.com",
    "damplips.com",
    "danude.com",
    "deinesexfilme.com",
    "desiporn.one",
    "dirtydirtyangels.com",
    "draftsex.porn",
    "drpornofilme.com",
    "dyketube.com",
    "edgequeens.com",
    "epicgfs.com",
    "erogarga.com",
    "eropornx.com",
    "erosberry.com",
    "eroticbeauties.net",
    "faapy.com",
    "fapbraze.com",
    "fapdig.com",
    "feet9.com",
    "femdomhd.net",
    "femefun.com",
    "filmepornonline.org",
    "filmy69.pl",
    "finishhim.com",
    "fleshed.com",
    "fpo.xxx",
    "freeblackporn.net",
    "freehdinterracialporn.in",
    "freexcafe.com",
    "friskysluts.com",
    "fuqqt.com",
    "fyxxr.to",
    "gay3x.com",
    "gayjuice.com",
    "gaymenring.com",
    "gaypornhd.com",
    "gayporno.fm",
    "gayporntube.com",
    "gayxo.com",
    "gayxxxporns.com",
    "gogonu.com",
    "halloporno.net",
    "handjobhub.com",
    "hardsexvids.com",
    "hcbdsm.com",
    "hdporner.me",
    "hdpornos.xxx",
    "hdporntube.xxx",
    "hdpornvideo.net",
    "hdpussy.xxx",
    "hdtube.porn",
    "hello.porn",
    "hentai-moon.com",
    "hentai0day.com",
    "hentaianime.tv",
    "hentaied.com",
    "hentaimovie.tv",
    "hentaiplay.net",
    "hentaiprno.com",
    "hentaisex.tv",
    "heureporno.com",
    "highheelsporno.com",
    "himmangood.com",
    "hokagay.com",
    "homo.xxx",
    "hoodamateurs.com",
    "hotamateurporn.com",
    "hothdsex.xxx",
    "hotporn.tube",
    "hotshag.com",
    "hqporn.xxx",
    "ikisoda.com",
    "interracialporn.xxx",
    "inxxx.com",
    "japonporn.top",
    "javsiri.cc",
    "javx.org",
    "just.xxx",
    "katestube.com",
    "kellyfind.com",
    "kisshentaiz.com",
    "koloporno.com",
    "koreanpornmovie.com",
    "kusowanka.com",
    "kutjeporno.com",
    "legitclips.com",
    "lesbianporn8.net",
    "lesbians-porno.com",
    "letsporn.com",
    "milffabrik.com",
    "milfporn.tube",
    "milfporn8.net",
    "milftvx.com",
    "milfzr.com",
    "mixputaria.com",
    "modporn.com",
    "mypornhere.com",
    "naughtyhentai.com",
    "nu-bay.com",
    "ohsesso.com",
    "ohsexfilm.com",
    "ok.porn",
    "ok.xxx",
    "okxxx1.com",
    "onlyrule34.com",
    "oppai.stream",
    "outdoorporn.one",
    "perfectgirls.xxx",
    "perfektdamen.co",
    "perkybabes.com",
    "pinayflix.me",
    "pokingblondes.com",
    "poldertube.nl",
    "porn-center.com",
    "porn-star.com",
    "porn102.com",
    "pornb.com",
    "pornbeaver.com",
    "pornblade.com",
    "porncharlie.com",
    "porndd.com",
    "porndrake.com",
    "pornekip.com",
    "pornenix.com",
    "porngap.com",
    "pornhd.sex",
    "pornid.tv",
    "pornid.xxx",
    "pornkickme.com",
    "pornmehd.com",
    "pornmike.com",
    "pornobebe.com",
    "pornobrand.com",
    "pornodoido.com",
    "pornoente.net",
    "pornofisch.com",
    "pornogemist.nl",
    "pornohammer.com",
    "pornoits.com",
    "pornojon.com",
    "pornoklinge.com",
    "pornoritze.com",
    "pornos4.com",
    "pornos5.top",
    "pornosusi.com",
    "pornozebra.com",
    "pornpapa.com",
    "pornsack.com",
    "pornsexload.com",
    "porntommy.com",
    "pornvider.com",
    "pornwereld.com",
    "pornxxx.tv",
    "pornzone.com",
    "povgay.com",
    "projectvoyeur.com",
    "publicsexhub.com",
    "punishbang.com",
    "rat.xxx",
    "redpornotube.com",
    "relax-sex.com",
    "relaxporn.net",
    "ruleporn.com",
    "seemyporn.com",
    "sensualgirls.org",
    "serviporno.com",
    "sex-filmleri.com",
    "sexente.com",
    "sexetag.com",
    "sexfilme.net",
    "sexfilmetube.net",
    "sexsaoy.com",
    "sextube.nl",
    "sextube.video",
    "sexvid.pro",
    "sexvid.ws",
    "sexvid.xxx",
    "sexvideo5.com",
    "sexvideo9.com",
    "sexvideos-hd.com",
    "sexvids.net",
    "sexvr.com",
    "shegg.com",
    "shemale-porno.com",
    "shesfreaky.com",
    "silkengirl.com",
    "slackholes.com",
    "sleazyneasy.com",
    "swapsmut.com",
    "taboovideos.tv",
    "tatbabes.com",
    "teenporn.tube",
    "teentvx.com",
    "tgirls.xxx",
    "thetranny.com",
    "theyarehuge.com",
    "titanicporn.com",
    "titstvx.com",
    "transdoe.com",
    "transfap.com",
    "transflix.net",
    "tubepornlist.com",
    "tubewolf.com",
    "twistedporn.com",
    "upyourdooper.com",
    "usersporn.com",
    "videoxxx.tv",
    "vintageporn.tube",
    "voglioporno.com",
    "vrpornseek.com",
    "watch-hentai.com",
    "watch-my-gf.com",
    "watchanime.video",
    "wetsins.com",
    "wildfanny.com",
    "x-fetish.tube",
    "x-video.tube",
    "xcum.com",
    "xgroovy.com",
    "xlilith.com",
    "xmoviesforyou.com",
    "xtoks.com",
    "xvidioxx.com",
    "xxx-porn.net",
    "xxxasianporni.com",
    "xxxfucker.com",
    "xxxhomeporntube.com",
    "xxxjepanporn.com",
    "xxxporn300.com",
    "xxxpornvideostube.org",
    "xxxshemaleporn.com",
    "xxxtubeporni.com",
    "xxxvidso.com",
    "yesporn.vip",
    "yougoggle.com",
    "youhd-porn.com",
    "youramateurtube.com",
    "yourlesbians.com",
    "zeenite.com",
    "zzcartoon.com",
    "zzgays.com",
    # Live-verified Wave 7 expansion (KVS/HTML5/Clappr/DPlayer/Artplayer/iframe fallback)
    "0porn.org",
    "18teenporno.tv",
    "18tubehd.com",
    "19teensex.tv",
    "1porn.tv",
    "2busty.net",
    "2jav.com",
    "3dxxxtoonporn.com",
    "3movs.xxx",
    "3pornstarmovies.com",
    "4gay.com",
    "4kpornvideos.tv",
    "4porn4.com",
    "6indianxxx.mobi",
    "adult-movies.cc",
    "adultpublicporn.com",
    "adultzonexxx.info",
    "african-porn.info",
    "africanporn.tv",
    "alfaporno.ru",
    "allclassic.porn",
    "allpornomovies.net",
    "allsex.xxx",
    "alpenporno.com",
    "amaporn.com",
    "amateur-pornos.me",
    "amateur.red",
    "amateuretsexe.com",
    "amateurfrancais.fr",
    "amateurporn.ooo",
    "amorporno.net",
    "anal-pornos.com",
    "analbabes.porn",
    "analegg.com",
    "analfuck.top",
    "analpornovideos.net",
    "analpornvideos.xxx",
    "analpornxl.com",
    "analxxx.one",
    "angeltransex.com",
    "anontube.com",
    "antarvasnabf.com",
    "anyhdmovie.com",
    "anyporn.com",
    "apornvideo.com",
    "arabx.tv",
    "arabxmovies.net",
    "ashemaletv.com",
    "asianpornpussy.xxx",
    "asianssex.com",
    "asianstreetmeat.com",
    "asianviralhub.com",
    "asianxxx.one",
    "ateenporn.net",
    "ateentube.tv",
    "azerporn.com",
    "aznude.com",
    "babeporn.org",
    "babevideos.org",
    "babextube.com",
    "baddielatina.com",
    "balancetonporn.com",
    "ballzdeep.xxx",
    "bang-movies.com",
    "bangyoulater.net",
    "bannedporntube.com",
    "bbwporn.love",
    "bbwtube.porn",
    "bbwvideos.net",
    "bdsmvilla.com",
    "beeporntube.net",
    "best18porn.com",
    "best3dporn.org",
    "bestsexpornx.com",
    "bestsexpositions.com",
    "bestsexxxporn.com",
    "bigassmonster.com",
    "bigassnude.com",
    "bigassporn.love",
    "bigbootytube.xxx",
    "bigindiansex.mobi",
    "bigtitslust.com",
    "bigtitsporn.xxx",
    "bigtitstokyo.com",
    "bigtitstube.xxx",
    "bigtitsxl.com",
    "blackporn.ooo",
    "blackxxx.org",
    "blendporn.com",
    "blowjobfreeporn.com",
    "blowjobvideos.xxx",
    "boafoda.com",
    "bokepvidz.com",
    "bokepxsex.com",
    "bolly-tube.com",
    "bonporn.com",
    "boobsradar.com",
    "boom.porn",
    "boxjav.net",
    "boy18tube.com",
    "boymoviedome.com",
    "boysontube.com",
    "boyvideotube.com",
    "brattymilf.tube",
    "bravotube.net",
    "britishbukkake.com",
    "britishteenporn.info",
    "broporno.org",
    "bustygranny.org",
    "camboystube.net",
    "camporn.tube",
    "cartoonpornvids.com",
    "cartoontube.xxx",
    "ceskeporno.cz",
    "check.porn",
    "checkporno.com",
    "classicpornscenes.com",
    "clipsexhot.org",
    "cockmeter.com",
    "cockyboys.com",
    "collegegaymovies.com",
    "cosplayfreeporn.com",
    "creampiepornstars.com",
    "crocotube.com",
    "csakporno.hu",
    "cuckoldplace.xxx",
    "cuckoldplacetube.com",
    "cuckoldsporn.porn",
    "culonasxxx.cc",
    "cumcoming.com",
    "cumeatingcuckolds.com",
    "cumgloryhole.se",
    "cumshotfreeporn.com",
    "cuteboytube.com",
    "daleporno.com",
    "desibhabhiporn.com",
    "desichudaixxx.com",
    "desimyhub.net",
    "desipapa.xxx",
    "desiporn.site",
    "desisex.xxx",
    "desisexy.org",
    "desitelugusex.com",
    "deutsche-pornos-kostenlos.xxx",
    "deutschepornos-tube.org",
    "deutschepornos.tv",
    "deutschesporno.net",
    "dickefrauen.info",
    "doeda.video",
    "donpornovideos.com",
    "doodhwali.xxx",
    "drporntube.com",
    "dump.xxx",
    "dvdgayonline.com",
    "easyxporn.com",
    "einfachmilfpornos.com",
    "elitesporno.com",
    "enjoyvids.com",
    "epawg.com",
    "eroticmedia.com",
    "eroticporn.net",
    "erotictube.xxx",
    "eurotwinkmovies.com",
    "evexxx.com",
    "exeporno.club",
    "fapaine.com",
    "fapality.com",
    "faphdporn.com",
    "faponhd.com",
    "fapsrc.com",
    "faptrex.com",
    "farawaybeauties.com",
    "femdomvc.com",
    "fetishburg.com",
    "fetished.com",
    "filmeporno.org",
    "filmepornohd.xxx",
    "filmesporno.com.br",
    "filmesporno.xxx",
    "filmespornos.net",
    "filmexxx.info",
    "filmexxx.tube",
    "filmpornohd.xxx",
    "filmsexeporno.com",
    "filthflix.com",
    "findgaytube.com",
    "findhername.net",
    "folieporno.fr",
    "footfetishdaily.com",
    "footfetishvid.com",
    "footjobaddict.com",
    "footstockings.com",
    "freeporn.info",
    "freeporno.asia",
    "freesex-clips.com",
    "freesexarab.com",
    "freesexdoor.com",
    "freeteen.sex",
    "freexxporn.net",
    "frenchporn.fr",
    "fuckedtube.xxx",
    "fuckteen.xxx",
    "fuckyeahcurvygirls.com",
    "fulladultmovies.com",
    "fulldesisex.com",
    "fullhdxxx.com",
    "fullsexmovs.com",
    "fulltube.xxx",
    "fuqvids.com",
    "futanariasex.com",
    "fuxxx.co",
    "fyptt.to",
    "gay4porn.com",
    "gayarabclub.com",
    "gayasiannetwork.com",
    "gayblowjob.tv",
    "gayboyshd.com",
    "gayck.com",
    "gaydudesfucking.com",
    "gayel.com",
    "gayfuck.tv",
    "gayfuckporn.com",
    "gayguysfilm.com",
    "gaymaleporno.com",
    "gaymanflicks.com",
    "gaymobile.fr",
    "gayperv.com",
    "gayteam.net",
    "gaythebest.com",
    "gayvideos.xxx",
    "geileneuksex.nl",
    "geiltubexxx.com",
    "gfsvideos.com",
    "gizmoxxx.com",
    "go-gaytube.com",
    "gogaytube.tv",
    "goindiansex.com",
    "gold-gay.com",
    "goldgay.tv",
    "good-gay.com",
    "good-gay.tv",
    "goodpornvids.com",
    "gotcock.com",
    "grannydump.com",
    "grannymommy.com",
    "grannynude.tv",
    "grannypussy.com",
    "grannysex.tube",
    "gratis-sex-videos.net",
    "grigtube.com",
    "gulfsexxx.com",
    "hammerporno.xxx",
    "handjobcasting.com",
    "hardcoreporn.tv",
    "hardcoreville.com",
    "havefunporn.com",
    "hd-porno.tv",
    "hdbigtitstube.com",
    "hdefporn.com",
    "hdhindisex.com",
    "hdsex.xxx",
    "hdsex2.com",
    "hdteen.porn",
    "hdteentube.xxx",
    "hdtelugusex.com",
    "hdxxxporn.net",
    "heissepornos.net",
    "hentaihorizon.com",
    "hentaiprn.com",
    "hentaipulse.com",
    "hentaivideo.tube",
    "heroine-xxx.com",
    "hijabporn.xyz",
    "hindiporn.tv",
    "hindisexfilms.com",
    "hisex.pro",
    "homemadeporno.net",
    "homepornmovies.net",
    "hornygayvideos.com",
    "hot-matures.net",
    "hotcreampieporn.com",
    "hothindisex.com",
    "hotpornvideos.tv",
    "house.porn",
    "hugeboobs.tv",
    "hugetits.me",
    "icegaytube.tv",
    "igayvideos.tv",
    "indianhdporn.net",
    "indianpornfast.com",
    "indiansexmovies.com",
    "indiansexsagar.com",
    "indiansexy2.com",
    "indiantube.porn",
    "indiantvporn.com",
    "indianxxxmovies.com",
    "indianxxxporn.net",
    "iporno.xxx",
    "itpornit.com",
    "iyottube.ph",
    "japvid.xxx",
    "javenspanish.com",
    "javgiga.com",
    "javhdr.com",
    "javrom.com",
    "javstudio.net",
    "javsubbed.net",
    "javvideos.xyz",
    "javzeed.com",
    "jerk-porn.com",
    "jizz.us",
    "jizzberry.com",
    "jizzboom.com",
    "joinporno.net",
    "jpmilfs.com",
    "kainpopoy.com",
    "keekass.com",
    "kenxxx.com",
    "kostenlosexxx.com",
    "latinacore.com",
    "latinapatrol.com",
    "latinaporn.one",
    "lebianporn.net",
    "lebiansex.net",
    "lechetube.com",
    "lentaporno.me",
    "linkclipsex.com",
    "lolsex.eu",
    "lovehairypussy.com",
    "lporn.org",
    "machogaytube.com",
    "mainfuckmovies.com",
    "malina.xxx",
    "mansurfer.com",
    "masturbese.com",
    "matureclub.com",
    "maturenude.tv",
    "maturepornvideos.xxx",
    "maturepornxxxtube.me",
    "matures.tube",
    "maturesexporntube.com",
    "maturetubehere.com",
    "me-gay.com",
    "meinsex.video",
    "midiasexl.com",
    "milf-porn.xxx",
    "milf-pornos.biz",
    "milf4tube.com",
    "milfmoms.tv",
    "milfready.com",
    "milfs-xxx.com",
    "milfspornsite.com",
    "milfxxxhq.com",
    "milkyvideo.com",
    "mlookalporno.com",
    "mobporno.org",
    "momporn.video",
    "mompornonly.com",
    "momsex.tv",
    "momstube.me",
    "momxxx.org",
    "mondetube.com",
    "monstercock.info",
    "monstercockland.com",
    "morehardporn.com",
    "moviesneek.com",
    "moviessexscenes.com",
    "mporn.pro",
    "mrpornogratis.it",
    "musasporno.com",
    "musclegayclips.com",
    "muy-porno.com",
    "my18pussy.com",
    "myhentaimovie.com",
    "myhomesex.com",
    "mymusclevideo.com",
    "myred.tube",
    "mzansipornvideos.com",
    "neporn.com",
    "neuedeutschepornos.com",
    "newhdxxx.com",
    "niceteengay.com",
    "nineteenporn.com",
    "nineteentube.com",
    "nudeyoga.net",
    "ofporno.ru",
    "oldmaturegranny.com",
    "omegleporn.to",
    "only-brunettes.com",
    "onlyarabporn.com",
    "onlydesiporn.com",
    "onlygaymen.com",
    "onlyteens.porn",
    "opornolar.org",
    "oriental-tube.com",
    "otomatikporno.org",
    "overwatchporn.xxx",
    "pantiesporntubez.com",
    "pantyfreeporn.com",
    "passionepiedi.com",
    "patrolxxx.com",
    "pervertslut.com",
    "phimheosex.cc",
    "phimsexhanquoc.me",
    "phimsexhay.pro",
    "phimsexvip.vip",
    "platinporno.com",
    "play8porn.com",
    "playhdporn.com",
    "poppen-porno.net",
    "porkytube.com",
    "porn-bokep.com",
    "porn-freewatch.com",
    "porn-uk.com",
    "porn3g.info",
    "porncnn.com",
    "porncrop.org",
    "porncz.com",
    "pornd.info",
    "porndiff.com",
    "pornditt.com",
    "porndr.com",
    "porndream.net",
    "porneff.com",
    "pornes.xxx",
    "pornf.org",
    "pornforindians.net",
    "pornfriday.com",
    "porngun.net",
    "pornharbour.net",
    "pornhd.porn",
    "pornhere.net",
    "pornhills.com",
    "pornhindisex.com",
    "pornicom.com",
    "pornid.name",
    "porniox.com",
    "pornissimo.org",
    "pornjk.com",
    "pornjke.com",
    "pornki.com",
    "pornlab.cc",
    "pornluxme.com",
    "pornmedium.com",
    "pornmega.com",
    "pornmovies2.me",
    "porno-allemand.com",
    "porno-fest.ru",
    "porno-jeans.com",
    "porno-kran.ru",
    "porno-videot.com",
    "pornoadventure.com",
    "pornoafricain.com",
    "pornoamadorxxx.com",
    "pornoanne.com",
    "pornobengel.com",
    "pornoblue.org",
    "pornobomba.co",
    "pornoboss.net",
    "pornobriz.com",
    "pornocuckold.com",
    "pornoculonas.cc",
    "pornoeggs.com",
    "pornofiel.com",
    "pornofilmehd.com",
    "pornogen.ru",
    "pornognomik.info",
    "pornogramxxx.com",
    "pornogratisdiario.com",
    "pornogratuites.com",
    "pornoitaliano.com",
    "pornok.pro",
    "pornokaef.tv",
    "pornokrol.com",
    "pornolampa.net",
    "pornolandia.xxx",
    "pornolena.cc",
    "pornolove.ru",
    "pornomamki.ru",
    "pornomanoir.com",
    "pornomiks.ru",
    "pornomobi.xyz",
    "pornoperso.com",
    "pornopisa.com",
    "pornopizza.it",
    "pornoreino.com",
    "pornoschweinchen.com",
    "pornosex.vip",
    "pornosexoamador.com",
    "pornoshok.ru",
    "pornotop.cc",
    "pornototale.com",
    "pornowatch.net",
    "pornozing.net",
    "pornrain.com",
    "pornsv.com",
    "porntb.com",
    "porntubered.com",
    "pornu.net",
    "pornvcd.com",
    "pornvee.com",
    "pornvibe.org",
    "pornvideomonster.com",
    "pornvideos.tv",
    "pornvideosbest.com",
    "pornwize.com",
    "pornworms.com",
    "pornxp.eu",
    "pornxpert.com",
    "pornxxxweb.com",
    "porny.info",
    "poshgay.com",
    "povjp.com",
    "pporn.org",
    "pretty.porn",
    "prostoporno.art",
    "psplesbians.com",
    "publicfreeporn.com",
    "pussyboy.net",
    "pvideo.cz",
    "qporn.info",
    "radicaljizzlamtube.com",
    "realsexpass.com",
    "redporn.cc",
    "redwap.sex",
    "reference-sexe.com",
    "ridtube.video",
    "roadsexe.com",
    "rosextube.com",
    "rule34gen.com",
    "rupornosex.com",
    "rusfap.net",
    "rusoska.com",
    "ruvideos.net",
    "segavideo.it",
    "semyana.video",
    "severeporn.com",
    "sex2arab.com",
    "sex3x.tv",
    "sexarbada.com",
    "sexbabesvr.com",
    "sexbombo.com",
    "sexelarab.com",
    "sexgayvids.com",
    "sexhd.xxx",
    "sexlesbian.net",
    "sexlilarab.com",
    "sexmixxx.com",
    "sexmoihay.pro",
    "sexmoviesbox.com",
    "sexnet1.com",
    "sexng.com",
    "sexo9.com",
    "sexocasero.tv",
    "sexpebune.com",
    "sexpester.com",
    "sexphimx.pro",
    "sexplex.com",
    "sexporn.pro",
    "sexpornosng.com",
    "sexprime.xxx",
    "sextopone.org",
    "sextrungquoc.pro",
    "sextubespot.com",
    "sexu.site",
    "sexwithbhabhi.com",
    "sexwithgrandma.com",
    "sexy-matures.me",
    "sexy-milf.net",
    "sexy-naked.net",
    "sexy-parade.com",
    "sexybluefilm.com",
    "sexygirlsporn.net",
    "sexyhive.com",
    "sexypixel.com",
    "sexyxxxporn.net",
    "sexzindian.com",
    "sheflix.com",
    "shemale.movie",
    "shemalegape.net",
    "shemaleporntube.net",
    "shemaleporntube.xxx",
    "shemalesin.com",
    "shemaletv.net",
    "simplyanal.com",
    "simpsons-porn.com",
    "sissyflix.com",
    "skyrim-porn.com",
    "softcoretube.net",
    "solopornoitaliani.xxx",
    "sortporn.com",
    "spankjizz.com",
    "sporn.info",
    "spycock.com",
    "suptube.com",
    "surfgayvideo.com",
    "swingerpornfun.com",
    "tamilporn.tv",
    "teenporn.info",
    "teenpornhottie.com",
    "teenporno.xxx",
    "teenporntube.xxx",
    "teenpornvideo.me",
    "teenpornvideo.sex",
    "teenpornvideo.xxx",
    "teensexporno.org",
    "teenslikecocks.com",
    "teluguporn.cc",
    "teluguporn.tv",
    "thematureporn.net",
    "theporntube.net",
    "thicktube.com",
    "throatlust.com",
    "titshub.com",
    "topratedmilfs.com",
    "topstransbrasil.com.br",
    "tpornstars.com",
    "trahkino.me",
    "trannyvideosxxx.com",
    "trashyneverclassy.com",
    "trendpornvids.com",
    "tsplayground.com",
    "tubehan.com",
    "tubewankers.com",
    "twinkmovies.xxx",
    "twinkporn.one",
    "ujizz.xxx",
    "uporno.xxx",
    "userporn.com",
    "veporn.com",
    "veryfreeporn.com",
    "verygayboys.com",
    "videojav.com",
    "videoporn.tube",
    "videoputaria.com",
    "videospornogratisx.net",
    "videoxxx.sex",
    "vintagepornvideos.cc",
    "vipporns.com",
    "vrsumo.com",
    "vrxtube.com",
    "watch-porn.net",
    "watch.porn",
    "watcherotic.com",
    "weloveporn.net",
    "wetandpuffy.com",
    "wild-pornstars.com",
    "wildindiantube.info",
    "worldsex.com",
    "xcafe.com",
    "xemsexhd.pro",
    "xgaytube.com",
    "xhorno.com",
    "xl-gaytube.com",
    "xlgaytube.tv",
    "xlx.xxx",
    "xmissy.nl",
    "xsafadas.net",
    "xtits.xxx",
    "xvxxtube.com",
    "xxhdvideos.com",
    "xxxbfvideo.net",
    "xxxcasero.tv",
    "xxxculonas.com",
    "xxxflare.com",
    "xxxhdporn.org",
    "xxxi.porn",
    "xxxmaturepornsextube.com",
    "xxxmatures.me",
    "xxxmilfs.net",
    "xxxner.com",
    "xxxpenguin.com",
    "xxxporn.tube",
    "xxxporner.net",
    "xxxpornfull.com",
    "xxxrolik.net",
    "xxxshort.tv",
    "xxxziz.com",
    "yeswegays.com",
    "yougfsporn.com",
    "yourpornflare.com",
    "yporn.info",
    "yporn.org",
    "yufap.com",
    "zapzapdosexo.com",
    "zavatrash.xxx",
    "zblackporn.com",
    "zedporn.com",
    "zenra.net",
    "zhaoporn.com",
    "zoig.com",
    "zporn.info",
    "zteenporn.com",
    # Wave 8a live-verified public clip, video, and MediaCMS portals (no built-in yt-dlp extractor).
    "brighteon.com",
    "demo.mediacms.io",
    "dubz.co",
    "dubz.link",
    "dubz.live",
    "media.huettinger.de",
    "media.uvt.tn",
    "mediacms.preyer.net",
    "mediathek-sh.de",
    "video.ktu.lt",
    # Wave 8a live-verified adult tube/KVS hosts and mirrors (no built-in yt-dlp extractor).
    "erothots.co",
    "erothots.is",
    "xxbrits.com",
    "xxbrits.tv",
    # Wave 9 live-verified non-builtin adult tube/KVS hosts and flat mirrors.
    *"""
    101gaytwinks.com 18chinesehentai.live 18prontube.live 18pussy.porn 18tube.cc 18tube.me
    18tube.org 18tube.pro 18tube.sex 18tube.tv 18tube.vip 1asiporno.top 1fetish.org
    1glamour.com 1porn.org 1sylviasaint.com 1tbporno.com 1xxxpics.com 21sextury.cc
    24porno.video 3dhentai.org 44sex.com 4kporno.xxx 6porn.cc 91porny.org absoluporn.com
    absolustreaming.com accessmatures.com actiongirlsxxx.com adultpornothumbs.info
    adultpornoxxx.info adultsexporno.info adulttimefilms.com adulttimegay.net adulttube.xxx
    adultvideoshd.com adultworktube.com ahentaitv.com aicartoonporn.pro aifapper.com
    aifapper.net aifapper.org aigayporntool.com aigeneratedpornvideo.com
    aiimagetovideoporn.com aishemaleporn.com aivrpornpro.com aixxxtube.com aliengays.com
    alledepornos.com allhentaigals.com allthingsamateur.com allxhentai.net allxporno.net
    allxxxsite.com alt-fickt-jung.com alterotic.com altyaziliporno.org amateuralluretube.com
    amateurbigsex.com amateurfapper.com amateurgalore.net amateurgirlfriends.net
    amateurgirlsvideos.net amateurguysfuck.com amateurhd.com amateurjav.com
    amateurmasturbations.com amateurmex.com amateurpussytube.com amateurs-next-door.com
    amateurscrush.com amateursex.win amateursexvidz.com amateursubs.com amateursxxx.porn
    amateurvids.net amateurwivesvideos.com amateurxxx.one amature.cc amazingfilms.com
    amercanporno.info amoursextube.com analbigass.vip analcave.com analcreampie.net
    analfuckvidz.com analporn.me analporn.tv analpornobaza.fans analporntubes.com
    analsexvideos.xxx analsexvids.com analvideogif.com analvids.net angienoirfilms.com
    animatedpornoclip.info animefreehentai.com animehentaivideos.xxx animeporn.me
    animeporn.org animeporn.red animeporn.xxx animesex.me animexvideos.com.es
    anonvault.video anothergaymovie.com antarvasnapornvideos.com aphera.co arabsex.xxx
    arabsexvideo.net arabshentai.net arabxn.sex araby69.com arabysexy.com area51.porn
    armenian-porn.cc armporno.cc arquivoporno.com.br arteya.xxx asianboobsvideos.com
    asianclips.com asiancutie.vip asiangay.vip asianpornfilms.com asianporntubes.com
    asianrawvideo.com asianshemaletube.net asianss.com asiporno.click asiporno.com
    asiporno5.top ass-hole.vip ass-parade-sex.info assstretching.vip assvideogif.com
    atube.sex atube.xxx auntyxxxvideos.com autoerotic-asphyxiation.com av911.tv
    avantajados.com avideos.xxx avjav.bz axothots.com azersex.top azmen.com aznude.co
    azwakeboardassoc.com babelka.com babesbang.com baddietube.com badjav.com
    badmilfstube.com balkanjizz.com banned.porn barebackplus.com bbcpornonly.com
    bbcuckold.com bbwporn.sex bbwvideos.cc bdsexvideo.com bdsmculture.com bdsmkings.com
    bdsmporn.one bdsmporn.top bdsmporndeals.com bdsmsextapes.com bdsmstreak.net
    bdsmtubevids.com bdsmxxx.net beachvoyeurclips.com bearporn.top beauties.xxx
    bedroom-amateurgirls.com beegvideoshd.net bemefi.com bemyhole.com benefitmonkey.com
    beriporno.ru beriporno.xyz bestgayporn.com.es besthentaivideoworld.com
    bestmalevideos.com bestpornflix.com bestpornweb.site bestvideoporntube.com
    bestvrporn.net between-legs.com bezmaksasporno.com bffstube.com bfvideo.co bigassporn.me
    bigasstubes.com bigblackcockvidz.com bigboobs.xxx bigbootyporn.tv bigcockstubehd.com
    biggaysingdublin.com biggestmaturetube.com biglesbiantits.org bigsexvideos.com
    bigtitsporntubes.com bigtitsraw.com bigtitsroundassmovies.com bigtittytube.com
    bingato.com bisexualpornhdtube.com bitolgayasor.com bjraw.com bjtube.info
    blackasspornclips.com blackbrazilianshemales.com blackcholly.com blackfused.com
    blackgay.top blackgay.tube blackgaypersonals.net blackmaturevideos.com
    blackonblackcrimetube.com blackpaybacktube.com blackporn24.com blackrawed.com
    blackshemalesonly.com bladowxxx.com blondesexvidz.com blowjobit.pro blowjobporn.top
    blowjobporntubes.com blowvr.com boafoda.porn bokepboz.co bokepboz.com bokepboz.mom
    bokepboz.net bokepboz.org bokepboz.tv bokepboz.vip bokephq.cc bokephq.co bokephq.com
    bokephq.live bokephq.net bokephq.org bokephq.tv bokepi.com bokepkamu.com bokepud.in
    bondagevideoz.com boobalicious.info boobvideogif.com boppingbabes.com brasilhentai.club
    bravopornos.com breedmaterial.com britishgrannyfuck.com brunettesexvidz.com
    brutaljav.com brutalporn.tv bubbaporn.com bubblebutt.tv bubbleclips.com bubbleclips.net
    bubbleclips.org bucetaflix.com bucetaflix.site bucetinhas.net buddyporn.com
    bulkyoutube.com bunnylust.com busgay.com bustylatina.net buttfuckingbunch.com
    buzzporn.video bwcporn.top bwlesbians.com caldamoglie.com callmehot.com
    canadagayrealestateagent.com cartoonporno.art cartoonporno.cc cartoonporno.net
    cartoonporno.sbs cartoonporno.xxx cartoonpornz.com cartoonprn.com cat3movie.club
    caucasian.xxx cavporn.com celebritytube.com celebvideos.net cenasporno.com chaosgay.com
    charlesnewmandesigner.com chechenporno.pro cherrygasp.com chilenateca.com chillfap.com
    chinasexgirls.com chinasexmovies.live chinatube.com.es chinaxvideos.com.es
    chinesebdsm.com.es chinesegay.vip chubbyboobstube.com cinemaporntv.com clickamateur.com
    clickto.money clip2vip.co cliphotss.com clipspornofrais.com clipsxxx.wtf clipxvk.com
    clubblue.xyz cmilf.com cnporno.com collegeporn.xxx collegerula.com
    colombiancastingcouch.com coprofap.com cordobagay.ar cordobagay.com.ar
    cosplaypornvideos.com cosplaythots.com crankers.com creamgangs.com creampiedasians.com
    crossdresserhub.com cuckoldinterracialporn.com cuckonly.com cumshotsexvidz.com
    cumsluts.vip curebdsm.com customfetishclips.com czechdeviant.com czechgays.com
    dachix.com daddies.top daddygaymovies.com daftxxxtube.com dailyhotshots.com
    dailyxporno.com darwintube.com datamovs.com deadlockhentai.com deepthroattube.org
    deluxepornstarmovies.com desi-xnxx.cc desi.kim desi.net desibee.org desibf.net
    desichudai.org desifakesedit.work desifap.net desijerk.com desikamababa.com
    desimms.com.co desinx.com desiporn.com.co desipornvideo.net desipornvideos.xyz
    desisex.cloud desisex.top desisexclips.net desisexvdo.com desivideo.net desivideo.us
    desiwebporn.com desixxn.com desixxx.biz desixxxvideo.com desixxxvideos.cc
    desixxxzone.com detentiongirls.tube deutsche.video deutschpornokino.com devildommes.com
    dhdtube.com diaryofamilfpage.com dickflixxx.com dilfgayporn.com dirtyee.com
    dirtyrhino.com dirtyship.com dojki.tube domfap.net dominam.com domsexy.com donkparty.com
    donna-nuda.it donsfreeporn.com dontwatchporn.pro doodhwali.com dpfanatics.tube
    dpporntube.com ducksfeetlinks.com dvdgayporn.com dykedtube.com ebalkino.org ebasos.club
    ebasos.com ebasos.net ebonyassclips.com ebonysexmovies.com ebonyuncut.com ebuchka.cc
    ebumku.com ebun.tv ecoporno.cc ecoporno.ru ecoporno.top efukt.net efukt.org
    einpornodeutsche.com eispop.com elitepornos.com emogay.com empflix.cc empireamateur.com
    enjoyx.com enjoyx.me enstagirls.com epornerhd.com eroasmr.com erodama.fyi erogarga.cc
    eromeporno.com erostreaming.com erothots1.com eroticaphd.com eroticasearch.net
    eroticax.org eroticbeauties.com eroticen.com eroticen.net eroticen.pro eroticezine.com
    erotichentaihub.com eroticheseks.nl erotichna.com erotichna.live eroticmv.cc eroticmv.me
    erotictube.com.br eroticwifes.com erotik-von-nebenan.com erotika.nl erotikashow.hu
    erotikkoleksiyon.com erotique.nu erotischekontakte.org errrotica.com esvideosporno.com
    eveningerotica.com evilerotic.com evvivaporno.com excluzilla.com experiencedmom.vip
    extbdsm.com extreme.adult facefuckingtube.com fagalicious.com fansex.cc fansporno.com
    fantasygf.com fantasygf.net fantasygf.org fapabelno.com fapabelno.org fapadise.com
    fapdump.com fapdungeon.com fapello.pics fapfappy.tv fapforher.com fapguru.name
    fapguru.one fapguru.pro faphaven.com faplane.com fapmansion.com fapnut.com fapnut.net
    faponhd.net fappis.com fapreel.com fapreels.com faptape.com faptuary.com fapups.com
    fapwiz.com fapyou.com fastmobilporno.info favoritexxxvideos.com fayneporno.com fcjav.com
    feetfootporn.com femdomtube.de femdomvideos.co femdomxtube.com femdomxvideos.com
    femmenue.live fetish-maniac.club fetish4all.com fetishblue.com fetishfights.com
    fetishjob.net fetishpond.com fetishporntubes.com fetishsexpics.info fetishsexvidz.com
    fetishxxx.tube fetishxxxtu.be fetishxxxtube.de fetishz.com fightjav.com filmadult.org
    filmep.com filmesporno.blog filmesporno.co filmesporno.tv filmikiporno.tv filmnudes.com
    filmx.info filmyfantasy.com filmyporno.tv filmyxxx.pl first-time-sex.com
    firstvideobabes.com fjbtube.com flashyvideos.com fleshed.net flixjunkie.com fnxtube.com
    folieporno.com foot-fetish.club footfetishforfree.com footfetishgifs.com
    footfetishts.com footgoon.com footjobtube.com.es footsiebabes.tube foroporno.com
    forzaporno.com francetubersex.com freddiesworld.co.uk free18porn.tv
    freecumshothdtube.com freeczech.com freefemdomhdtube.com freeflashpornmovie.com
    freeflashpornmovies.com freeflashpornmovies.net freeflashpornvideo.com
    freeflashpornvideo.net freeflashpornvideos.net freegaypornvideos.org freehdvideos.xxx
    freehqpornmovies.com freemature.tube freeporn-tube.com freepornfox.com freepornhot.com
    freepornmovies.biz freepornok.com freepornvideos.com.es freesexvideos.xxx
    freesexvideosonline.info freeuseporn.com freevideo.to freexxxvideo.ru freexxxvideo.win
    freexxxvideos.cc freshfreepornvideos.com freshporno.org frpornosexe.com ftmfetish.com
    ftmplus.com fucked1tube.pro fuckedtubexxxcn.com fucking-now.com fuckpornwatch.com
    full-hentai.net fullmovies.xxx fullporn.xxx fullpornvideos.xxx funnypornomovie.info
    fuqster.com furbooru.com fussfetisch.io futanari.vip futatube.com fyptt.com fyxporn.co
    fyxstream.cc galacticbabes.com galacticsluts.com gapingbutt.com garotaporno.com
    gay-bareback.biz gay0day.net gayadpros.com gayamericanporn.com gayasian.net
    gayasiananime.com gaybangtube.com gaybears.xyz gaybisexporn.com gaybullies.com
    gaycelebstube.com gaychannel.one gayclub.cc gaycocks.org gaycruisingporn.com
    gaydickclip.com gaydisruption.com gayditt.com gaydongtube.com gayeroticmedia.com
    gayexam.com gayfap.net gayfetishxxx.com gayflood.com gayfolksmovement.org gayforfans.eu
    gayforfans.men gayforfans.tv gayforfans.uk gayforfans.xxx gayfrenchkiss.fr
    gayfucktube.click gayfuckvideos.click gayhardfuck.com gayhardtube.com gayhaus.com
    gayhits.com gayhomepics.com gayhomestays.com gayhub.com gayhub.porn gayinsitges.com
    gayisex.com gayjack.com gayjavu.com gaylatinleche.com gaymalebdsm.net gaymentality.com
    gaymoka.com gaymonstercocks.net gaymuscle.xyz gaynetwork.com gaynewengland.net
    gaynudes.fr gayoh.com gaypad.net gaypersonalss.org gayporn.de gayporn1hdxxx.pro
    gaypornarchive.com gaypornbuddies.com gayporncorner.com gaypornflicks.com
    gaypornforiphone.com gaypornhd.xxx gaypornhdin.com gayporno.blog gayporno.pics
    gayporno.tv gaypornonline.com gaypornstarstube.xxx gaypornvideo.org gaypornvideo.xxx
    gaypornvideos.club gayqueer.com gayqx.com gayrection.com gayrhodeislandsingles.com
    gayrideger.com gaysandtwinks.com gaysass.com gaysex.com.es gaysexhd.net gaysize.fr
    gaysmovie.com gayssingles.org gaytherapies.com gaythrills.com gaytrades.com gaytube.fyi
    gaytube.net gaytube.tube gaytube.tv gaytube.xxx gaytubecock.com gaytubenude.com
    gayvd.com gayvideos.com.es gayvideosnetwork.com gayvideosxxx.com gayvids.tv
    gayvisiontube.com gaywarwick.com gayweddingguide.net gayweddingsdj.com gaywellington.org
    gayxo.co gayxps.com gayxx.net geile-deutsche-pornos.com geilefilmpjes.eu
    geilegratisporno.com genshinimpact-hentai.com germanpornos.com germanpornos.de
    gettubetv.com gfycatporn.com ghettogaggerstube.com giantess.porn giantess.video
    giantesspornvideos.com gifmilf.com gifsporno.com gig.sex gigasextube.com girdlemilfs.com
    girlesonly.com girlsfapping.com girlsofdesire.org girlspoopingtube.com girlswholie.tube
    glamcore.xxx gloryholeswallow.com gloryholeswallow.net glowingdesires.com gogay.net
    goindian2.com goloeporno.name goodporno.net goonity.com gorgeoushentai.com goroporn.com
    gotanynudes.com gotanynudes.tv gothvamps.com gotrizzma.com gozarxxx.com gozaxxx.com
    grahamcluley.com grannychannel.com grannyfever.com grannymilfporn.com
    grannytubeclips.com grannyvsbbc.com grannywildporn.com gratis-sex.tv gratiskutjes.nl
    gratisneukenin.nl gratispornofilme.org gratiszeiger.com gratuit.xxx growbokep.co
    gsexytrans.com.br gtflix.cz gtflix.tv guiagaycolombia.com gujaratixxxvideos.com
    gulfsexx.com halloporno.com handjobdom.com handjobporn.top handjobsexmovies.com
    hardcore-fuck.info hardcoregaytubeporn.com hardcorehdtube.com hardcorepartyingmovies.com
    hardcoresexvidz.com hardporn.tube hardpornlinks.com hardrawsex.com hardwerk.com
    hcavideos.com hclips.net hd-pornos.net hd-pornos.tv hdgayporntube.com
    hdindianxvideos.com hdporn.gg hdporn.hu hdporn.org hdporn.watch hdporn6.com hdporn92.com
    hdporn92.to hdporner.org hdpornos.net hdsvideo.com hdtnaflix.com hdtube.sex
    hdtubexxx.net hdvideosite.com heartvids.com heavyfetish.fans hentai-cosplay-xxx.com
    hentai-vip.com hentai.yoga hentai24h.tv hentai3d.vip hentai4k.com hentaianimeporn.com
    hentaianimezone.com hentaibaza.com hentaicos.com hentaienglish.com hentaiera.com
    hentaiera.xxx hentaieye.com hentaifox.com hentaifu.net hentaigem.com hentaileague.com
    hentaimore.com hentaimuse.com hentaipassword.com hentaipic.com hentaisenpai.net
    hentaisenpai.org hentaisub.tv hentaisx.com hentaitoon.tv hentaivc.blog hentaivui.net
    hentaixxx.com.es hentaixxxmanga.net hentaiz.mobi hentaiz.tube hentay.co hentsex.com
    henvids.com herehottube.com herfirstlesbiansex.com heroero.com hetesexvideos.nl
    heydouga.com heygayporn.com hijabporn.vip hindibfclips.com hindibfvideos.com
    hindisexxvideos.xyz hip.porn hiperotica.com historicbondage.com historicerotica.net
    hobybuchanon.com hoesporntube.com hohovideos.com hollandseporno.com homemade.adult
    homemadeanalporn.com homemadegaymovies.com homemadesexvidz.com homepornfun.com
    hornyfans.to hornyfap.net hornyfap.tv hornygaymovies.com hornymilfs.info hornysharks.com
    horriblevideos.com horrorsex.net horrorvamps.com hot-cartoon.com hot-matures.com
    hot-matures.tv hotbabeserotica.com hotbabesinstockings.com hotbabessexy.com
    hotdesikahani.com hotdesivideos.com hotexboyfriend.com hotgayflicks.com hotgaysex.pics
    hotgayvideos.com hotgfvideos.com hotlesbain.net hotlush.com hotmilfmoms.info
    hotmilfs.sex hotmilfzone.com hotpornclips.com hotsouthindiansex.com hottrans.vip
    hottube.cc hotxxxpics.net ibradome.com igayporn.com igaytube.tv ilikegays.com
    illegallyblondes.com indianporn360.com indianpornxx.com indiansexmovies.club
    indiansexvideo.xxx ingyenporno.eu instagrammerin.de instragrameuse.fr
    interactiveporn.porn interracialporn.tv irlsluts.com istudiosg.com janacovanude.com
    japaneseporn.xxx japangaysex.com japanporn.tv japanpornvideos.com javenglish.cc
    javgifz.com javhd.com javhd.net javhub.com javplayer.org javsiri.com javtube.org
    javuncensored.tv javuncensored.vip javvideos.com javx.cc jeena.net jerkdolls.com
    jeuxdesexeenligne.com jiuselu72.com jiuselu74.com jockpack.com jockporn.top justporn.cc
    justporn.vip justsext.com justswallows.live justthegays.cc justthegays.me
    justthegays.porn justthegays.sex justthegays.tube justthegays.xxx kantotflix.ph
    kantotflix.tv karlikporno.com katestube.net katorsex.me kavkazporn.org kayatan.cx
    kayatan.org kellyfind.co kellyfind.net kif.tube kingbokep.cc kingbokep.com kingbokep.pro
    kingbokep.tv kitanalure.xxx klaymour.xxx krossdressing.com kutombana.video kzpizda.cc
    ladyboy.kim lalamasa.cc lalamasa.com lalamasa.mobi lalamasa.net lalamasa.org lapippa.com
    latinahomemade.com latinx.me lbfmaddiction.com lechetube.net legalporn.porn
    legalporn.xxx legalporno.movie legalporno.porn legalporno.sex legalporno.tv
    legalporno.video lesbenpornos.tv lesbi.xxx lesbian-tube.tv lesbianlustvideos.com
    lesbianraw.com lesbianvideotubes.com leslez.com lezcuties.tube lezkey.com libertines.me
    lootedpinay.com loufeng1.com loveporn.xxx lucasentertainment.com luckyhumpers.com
    lustlounge.live lustreels.net lustreels.tube lustylist.com lxtube.com m-porn.xxx
    maalmasti.com made.porn malay.sex maleserve.tv manebooru.com manebooru.net manebooru.org
    mangahentai.blog manurefetish.com marilynchambersxxx.com mastibaba.com mastibaba.site
    mature.porn mature.sex mature.xxx maturemomspornxxx.com matureporntube.tv
    maturepornvideos1xxx.pro maturepornxxxsexvideo.com maturesvr.com
    maturevideosexpornxxx.com maturexxxsexvideos.com mclassbrasil.com.br megamilftube.com
    mein.sex mencelebrities.com mhentai.vip miasfeet.com middleeastporn.vip milf.kim
    milfaffection.com milfclit.com milfcoaching.com milfdedicated.com milfdp.com milfnut.com
    milfnut.vip milfonly.com milfsex.tv milkgay.com mixedwrestling.com mixedwrestling.video
    mommahorny.com momporn.net mompov.porn moms.xxx momzr.com monporno.fr mostlyboobs.com
    mulherespeladasvip.com multporn.com multporn.net mydesixxx5.com myebonygf.com
    mylesbogf.com myporn.tube myporntape.com myxxx.tube myxxx.vip myxxxstars.com
    mzansitok.com nachovideo.com nacktefrauen360.de naijauncut.com naijaxx.com
    nakedmilfs.net nakedmusclegirls.com nakedonthestreets.com napiszex.com nastycarsex.com
    nederporn.tv needgayporn.com neporn.cc neswangy.to nevyda.com newporn.pro nextporn.com
    no-limits.biz nobita.me nohandsbj.vip nomonkey.biz noodlemagazine.net nude-milf.info
    nudebabes.tube nudeceleb.video nudecelebgifs.com nudeleted.com nudes7.com nudeshare.cc
    nudeshare.com nudewomenpics.net nunuporn.com nworship.com ohgirlfriend.com okayporno.one
    oldcocksarea.com olderfinger.com oldermommy.com olderwanker.com oldnanny.com omasex.tv
    omegleporn.me onlydudes.tv onlygay.tv onlyhentaistuff.com onlyhindisex.com onlypmv.com
    oolveris.com oppaibby.video otakufans.co overpornwatch.com painfulvideo.co
    pampaporno.com pantyhose4u.net pantyhosepinups.com paulstamatiou.com pawg.porn pawg.xxx
    pawgvideo.com picanteca.com pinayhunter.org pinaykantot.cc pinaykantot.com
    pinaysource.tv pinklov.com pinuderest.com pissvids.com planetsluts.com playporn.xxx
    podjav.com podjav.tv pomporn.com porcore.com porn-coupons.net porn-hd.xxx
    porn-video-clips.net porn15s.com porn3dx.com porn4days.biz porn4days.cc porn4days.com
    porn4days.net porn4days.org porn4days.pw porn4days.red porn6.vip porn67.com pornaar.com
    pornafilm.net pornbeurette.com pornbl.com pornbolt.com pornborne.com pornbts.com
    pornbub62.com pornbus.com pornbusy.com porncastle.com pornclips.top pornclipshd.com
    porncorporation.com porncoupons.org pornd.cc pornd.pro porndaily.video porndr.asia
    porndr.tv pornenix.net porner.xxx pornfidelity.co pornfidelity.com pornfidelity.org
    porngifs.tv porngosh.com porngutter.com pornhd8k.co pornhd8k.com.co pornhomemade.com
    pornhubxxl.com pornid.pro pornmaturetube.tv pornmonde.com pornmovies2.net pornmz.com
    pornmz.net porno-bomba.net porno-public.cc porno-report.com porno-rus.com
    porno-zhena.today porno.lease porno.vegas porno1.hu porno1.pro porno1.sex porno1.video
    porno24.to porno365.cv porno365.sexy porno666.link pornoafricano.net pornoanal.top
    pornoara.cc pornobomba.club pornobomba.me pornobomba.net pornobrasil.xxx
    pornobrasileiro.tv pornocast.vip pornoculonas.net pornocurto.com pornodevki.com
    pornodor.vip pornoente.com pornoente.tv pornofaresi.com pornografiya.net
    pornografiya.top pornogratis.fun pornogratis.vip pornohub.hu pornojet.pl pornok.hu
    pornokino.tv pornokura.ro pornoland.cc pornole.tv pornolegendado.net pornolegendado.org
    pornolegendado.vip pornolena.net pornomadina.org pornomax.hu pornomonster.com
    pornooblako.com pornooblako.space pornopark.de pornopicanton.com pornoplus.nl
    pornorak.cc pornorak.com pornorama.porn pornorama.xxx pornososki.com pornotrans.net
    pornotrans.xxx pornotribune.com pornotube.sk pornotumblr.com pornotut.cc pornouz.pro
    pornouzz.com pornovidea.sk pornovzad.xyz pornoweb.hu pornox.hu pornoxota.blog
    pornoxxx.gr pornoz.cz pornozinho.xxx pornplays.com pornsearchtube.com pornshui.com
    porntester.com porntok.io pornvideohub.sex pornvideos.is pornvideos.xxx pornworld.to
    pornxp.co pornxp.ph pornxp.vip pornxvideosbr.com pornxxxhd.cc pornxxxvideos.cc
    pornxxxvideos.net povjp.net pregnant-porn-videos.com prendiporno.tv privatesextube.vip
    prndot.com prop8isgay.com prostoporno.fun prostoporno.net prostoporno.red
    prostoporno.tube ps-videos.com ps-videos.net ps-videos.org ps-videos.vip pubjav.com
    puffynetwork.com puffynipples.video punci.tv puremature.tv pussiesgif.com qep.me
    quadrinhoseroticos.com.br queercrush.com quinn69.com r18hub.cc r18hub.com rahaporn.com
    rapbeh.cc rawdicks.com realamateurporntube.com realxgirls.com recordbate.cc
    reelsmunkey.com reviewshemales.com roidedgoon.com rossoporn.com roughfacials.com
    ru2videos.com rubias19.com rubias19.tv rubsticks.com rudeguyz.com ruhub.me rule34.com.co
    rule34vault.com rule34vault.xxx rule34video.co rule34video.io ruporn.xxx rusporno-tv.com
    rusporno.one rusporno.rest russianporno.tv russkoe-porno.xxx russkoe.xxx
    russkoeporno24.casa russkoeporno24.cc savitabhabhivideos.com se.video seexux.com
    seksvideo.org semyana.club semyanaes.top senepornobabi.com sex-4-you-wifes.com
    sex-hd.xxx sex-pornoclub.com sex-simulator.net sexbaba.co sexfilme.xxx
    sexfilmekostenlos.top sexfilmsnl.nl sexgifs.tv sexgirlpron.live sexic.net sexividio.fun
    sexjk.com sexlist.tv sexmaturetube.tv sexpebune.net sexsq.com sexvid.me sexy-egirls.com
    sexy-egirls.tv sexy-streaming.com sexyandfunny.com sexychinaporngirls.click sexyhub.org
    sexymeet.tv sexyvideo.com.co sexyxxxmovies.pro sezozz.com sfmcompile.com
    shareanynudes.com sharedcreamed.com sharedpussy.com sheeshfans.com shemalegape.com
    shemaleheaven.xxx shemalekeiraverga.com shemales.porn shemalesfucked.com shesbed.com
    shodka.net shofsex.com silkengirl.net silverdaddies.porn slutchallenge.com smutindia.com
    smutindia.net socialmediagirls.com software-fuer-engagierte.de soloq.xxx some.porn
    sosalkino.pw sosveta.com spacexxx.com spankingtube.com spankwire1.com spicy-box.com
    spicy-box.net spicygay.com sporno.cc sporno.net spornof.pro starjerk.com stickamvids.net
    streetvideos.com strip2.in strip2.me studfist.fans suckmevr.com superhentai.blog
    superporn.me svideos.xxx swallowbay.com sweetlicious.net szex.me szex.tube
    szexfilmek.com tableterotica.com tamilsexvdo.com taxi69.com tbjav.com tenshigao.com
    terrorhouse.com tgirls.com tgtsporn.com the-joi-database.com thecuckoldporn.com
    thehun.com thepornator.com theshocker.xxx thethothub.com thethothub.top thetittyfuck.com
    thickasshole.com thirsthub.cc thisxvideos.com thotchicks.com thotchicks.video
    thothd.com.co thots.cc thots.tv thotsking.com throatpie.vip tiashorts.com tikporno.blog
    tikporno.net tikporno.tv tiksexo.com tikxvideo.com tikxvideo.net tikxvideos.com
    tikxvideos.net tinyavideo.com titanmen.info titsintops.com tokfap.com topgayxxx.com
    toptubeporn.com trahkino.cc trahkino.com trahkino.net trahkino.tube trahkino.tv
    trailertrashtv.com transevil.com transfixed.tube transporn.top transtube.tv transvids.tv
    transxxxtu.be trendyfap.com trixxx.hu tryboobs.com tsthots.com tube-porno-mature.com
    tubeofmatureporn.com tubepornlist.net tubesex.cc tubev.pro tubevs.pro tubezzz.net
    tukif.com tukif.porn turkporno.com tushanal.com twinkporntubehd.com twunkporn.top
    txxx.tv txxx.video tynkl.net uiporn.net ukporn.xxx ulmf.org ultrahorny.com
    ultrathots.com uncensored-hentai.top updatedpornsites.com uplust.com uplust.net
    uplust.org urdesi.com urduchudai.com uzbekcha.cc uzbporno.com uzporn.pro
    valoranthentai.net vazounudes.com velocityxfilms.com vid2porn.com videoamateur.cc
    videobabes.club videocelebs.com videocelebs.net videocelebs.org videohive.net
    videomanysex.com videomatureporntube.com videomonstr.com videoporno.cc videopornogay.xxx
    videopornoitaliani.com videospornocolombiano.com videospornotrans.com videotxxx.com
    videoupornia.com vidtube.tv vidway.com viewmature.com villagesexvideos3.com
    vintagecuties.com viralchut.com viralthots.tv viralxxxporn.com viralxxxporn.net
    viralxxxporn.tv vireopub.org virgingaysecrets.com vkusnyaha.com vkuvk.com vkuvk.net
    voglioporno.cc voyeurmonkey.org voyeurmonkeyamateurs.com voyeurmonkeyvideos.com
    vrbgay.com vrbtrans.com vrlatina.com vrpornlist.com vsexi.net w1mp.com wa9k.com
    wankitnow.com wankoz.com watchersweb.com watchporn.co weliketosuck.com wetvibe.com
    whornyfilms.com wickedsick.tv wifetube.xxx wild-gay-college-parties.com willie.nl
    wmaf.me wrecked.tube x-tg.tube x-x-x.tube x1080hd.com xbondage.porn xerotica.com
    xfemboy.com xgluz.com xhand.com xhentaitube.com xhomealone.com xisiso.com xlecx.com
    xmegadrive.me xmissy.com xmoviesforyou.top xn--3dsq7teoyo9d.com xn--94qy09a6nz5ui.com
    xn--porn-tqa.net xnxarb.com xnxxfr.com xnxxhindi.com xnxxxvideosxxx.com xorgasmo.com
    xorgasmo.net xpaja.net xporn.tube xporno.pl xstream.cc xtok.cc xtorjack.cc xtorjack.me
    xtvporn.com xv-ru.net xvideo.gratis xvideos-xxx.net xvideos.do xvideos10.blog
    xvideos2.cc xvideosamadores.com xvideosbr.blog xvideoshd.tv xvideosonly.net
    xvideosonly.vip xvideosprive.net xvids247.com xvix.eu xxthots.com xxx-galaxy.com
    xxx-gay.club xxx-scifi.com xxxalien.com xxxalienbabes.com xxxaliengirls.com
    xxxcinema.tube xxxculonas.net xxxdarkworld.com xxxdata.net xxxfashionmodels.com
    xxxfetish.tube xxxfetishbabes.com xxxfetishstars.com xxxgalactic.com xxxgothgirls.com
    xxxmaturesexporntube.com xxxmoviesonline.com xxxnu.com xxxpawn.xxx xxxperuana.com
    xxxporner.com xxxpornstar.org xxxpornvideox.com xxxratedonline.com xxxsatanic.com
    xxxsextube.tv xxxspacebabes.com xxxspacechicks.com xxxspacegirls.net xxxsylviasaint.com
    xxxterror.com xxxvamp.com xxxvampire.com xxxvdo.org xxxvdo.vip xxxvideo.boo
    xxxvideos.asia xxxvideos.blog xxxvideos.porn xxxwwwcom.com xxxx4k.com xxxx8k.com
    xyi.mobi y3dfhentai.vip yesporn.cc yespornplease.xxx youperv.com yourlust.com
    yourporndump.com youxxxtube.net yummyporntube.com zagruz.tv zenra.co zoompussy.com
    13porno.com 2005porn.com 21porner.com 44porno.com allpornhere.com alpenrammler.com
    alyporn.com amateurgirlfriendporn.net analpetiteass.com animehentaixhub.com animeporn.best
    arabxn.watch asex.nl asiansgif.com azeraseks.online bbwgfporn.com bbwlesbianporn.com
    blackpornmovies.org bodyxcapes.com britishporn.site bukkakefreeporn.com camstank.com
    chubbyfreeporn.com clitlickinglesbianporn.com colonized.net cuckold.red
    cumshotporntubez.com deporno.net desipapa.cam dollface.video doublegif.com
    ebonypornmovies.org erotikaweb.hu erotikaweb.net fairytailporn.com fak.xxx fapfans.net
    filmeporno.tv filmepornox.org filmesporno.net.br filmexxl.org filmexxx.mobi fkbae.com
    fkbae.to footfetish.kim footjobporntubez.com freeporn.us freesexonvideo.com fucked.tv
    gayfuror.com gayguyporn.org gaymobilepornvideos.com gayplace.com gayporncartoon.com
    gaypornformobile.com gayporntwink.org gaysource.com gayxhub.com gayxxxtube.de
    gayxxxworld.com girlfriendpornhd.com grandmaporn.net gratispornosites.nl
    greekpornovideos.com groupfreeporn.com gtsporn.com gymporn.top hdpornh.com hentai.movie
    hentaivideos.net hornyraw.com hornywombat.pro hotwife.red house-porn.com igayporn.tv
    ingyenporno.tv japanies.red javcalientexhub.com javmix.com javporn24.com jerkporn.top
    jopaonline.mobi kanaalxxx.nl kosexy.com latinagif.com lesb8.com mengem.com milfxporn.net
    mixxxtv.com mobilepartyporn.com moozporn.com nenyda.com nepalisex.one nezyda.com
    nochesporno.com nuderole.com nylonporntubez.com oiporno.mobi oneporn.mobi onlynuas.com
    onporno.net pisulis.life pornafilm.de pornmixer.org pornocalcinha.com pornodom.top
    pornofilmek.tv pornopeak.net pornorusi.org pornwitch.com povbj.com premiumhd.net
    pussypornhd.com qttube.com racktube.com rimporn.top rummp.com sexalarab.me sexarab.art
    sexarab.me sexarab.vip sexfilmy9.pl sexpunt.nl sexxxvampires.com sexybunny.cc sluts.kim
    streetmeatasia.com szexbook.hu szexvideok.me trannygem.com transexporno.com
    transxxxtube.com transxxxtube.de uflashporn.com videosdesexo.com.br wifewantstoplay.com
    xaoxoi.com xvds.mobi xxdesire.com xxxarab.org xxxx.click xyzmilfs.com youxxxtube.de
    yyporn.net
    4kpornsite.com adultmovz.com african-porn.net ahpornogratuit.com amateurxxx.cc
    amazingtrannies.com analsexvideos.cc arabporn.fun arabporn.online arbiter131.com
    asianmuffin.com asiantitsporno.com barebacktube4u.com bengalifreeporn.com
    benidormhotmale.com blackporn.fun blowjobanime.com blowjobclips.com bollywoodvideosex.com
    britishporn.net bustyporn32g.com captionsporn.com chat-gay.org chinasexvideos.net
    chubbyelders.com cmnm.homosexuals.ws coozeporn.com cuckclean.com cuckold.net
    cumshotsluts.com cumtapes.com darkway.com deepinass.com desipornvideos.cc deutschporno.net
    disonesta.com dojki.tv e621.xyz ebonytgirlmodels.com faphdporn.cc fapnfuck.com
    fapwise.com fatxxxtube.com fetish-stars.com filmexxx.com freeporn.cab freeporn.cafe
    freeporn.ooo freesexvideos.tv freeshemalepornclips.com freetrannymobileporn.com
    freetsvideos.com fuckamouth.com fullxxxvideo.net fuq.one gaymedics.com gaynudes.co
    gayporn.fm gayporntube.cc gaypornvideos.tv gayvrporno.com german-porno-kostenlos.com
    gifinterracial.com hdgays.net hdporn.love hdpornwow.com hentailand.tv hentaisexvideos.com
    hentaverse.com hindiporn.net homemadetapes.com hotnewbabes.com hotpussy.win hqporners.xyz
    hugetitswomen.com hunk.ws intimatefilm.com japan-whores.com javhd.cc javhd.live javhd.pro
    javhd.video javhdz.tv javmail.net javporn.pro jokes.xxx justporn.com kissuz.top kompozme.top
    ladyboygirlfriend.com latinasexmovies.com libraryerotica.com like-em-straight.com
    lospornos.com magyarporno.tv malayporn.co mamochki.net massageporn.top mazaliporno.com
    meishiav.com milfporno.nl moannest.com mobilepornmp4.com moregayvideo.com musclemen.top
    mybeegporn.com naprivat.net nastyasiansluts.com nebyda.com nepaliporn.video
    nlsexfilmpjes.com nsfw.la nsfw.menu omgjav.com onlinestars.net pawgsonly.com pinayporn.xxx
    pinaysex.net pinayum.com.ph playav.tv porm.cc porncliphub.com porndox.com
    porndudecasting.com pornfans.org porngayclips.com pornjitt.net pornmovies.name
    pornmoviessite.com porno.szex.hu porno7.xxx pornocarioca.xxx pornodeutsch.me pornoizle.co
    pornokaef.net pornokaz.com pornolla.com pornomilfy.com pornomira.net pornopika.info
    pornostart.hu pornova.org pornozot.com pornsexies.com porntrex.porn pornua.net pornuz.ru
    pornvideosfans.com pornxxx.fun porrn.tv pporn.pro rawcouples.com rubberhotties.com
    rusex.online russkoeporno.net sex-movies.xyz sexclipz.com sexmovies.tube sexon.info
    sextop1.us sexvideos.ink sexxxx.love sexyporn.ooo sexyxxx.ooo shemalepornclips.com
    shemales.com silvergay.com sky.porn spicier.com studporn.top swagxxx.com sweetblowjob.com
    theartofhandjobs.com thepornbuttler.com tranny6.com trannyplex.com trueporner.com
    tsmovies.com tubepornhot.com twinkmpegs.com twinksmania.com twinkstube4u.com
    twodicksinhisass.com ultrahdporn.tv vanillababes.com velvetmature.com vkusnoporno.com
    wankyjob.com webtubegay.com wetlesbians.com wifesharetube.com world-gay.com wowhdporn.com
    xdporner.com xgirls.agency xmatures.com xmilf.cc xv-sex.com xvideobr.com xxx.tax
    xxxclipstube.com xxxdump.nl xxxfree.pro xxxgif.net xxxhindivideo.mobi xxxme.net xxxpornhd.cc
    xxxpub.org xxxscifi.com xxxx.cafe xxxx.show youxxxtube.dk youxxxtube.es youxxxtube.it
    youxxxtube.nl youxxxtube.pl youxxxtube.se yunofap.com
    """.split(),
)

MAX_GENERIC_HTML_BYTES = 2 * 1024 * 1024
MAX_CONFIG_JSON_BYTES = 256 * 1024
MAX_MPD_BYTES = 256 * 1024
MIN_PROGRESSIVE_MEDIA_BYTES = 500 * 1024
GENERIC_FALLBACK_TIMEOUT_S = 15.0
_GENERIC_ERROR_READ_BYTES = 32 * 1024
_GENERIC_READ_CHUNK_BYTES = 64 * 1024
_ALLOWED_CONFIG_CONTENT_TYPES = frozenset({"application/json", "text/plain"})
_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".local", ".internal")
_FORBIDDEN_HOSTNAMES = frozenset({"localhost", "metadata.google.internal", "metadata"})

_ARCHIVE_MAX_ITEMS = 1000
_ARCHIVE_MAX_PAGES = 40
_ARCHIVE_PAGE_SIZE = 50
_PIXELDRAIN_MAX_ITEMS = 1000
_PMVHAVEN_MAX_ITEMS = 2000
_PMVHAVEN_MAX_PAGES = 50
_PMVHAVEN_PAGE_SIZE = 50

_NO_REFERER_DOMAINS: frozenset[str] = frozenset(
    {
        "zenporn.com",
        "pornwereld.com",
        "pornditt.com",
        "pvideo.cz",
        "watch.porn",
        # Wave 10 empirical no-Referer HLS overrides (HTTP 200 without Referer vs 403 with)
        "kosexy.com",
        "milfxporn.net",
        "sexybunny.cc",
        # Wave 11 empirical no-Referer overrides (HTTP 200/206 without Referer vs 403 with)
        "acmilan.com",
        "chinasexvideos.net",
        "fuq.one",
        "gzt.com",
        "hotpussy.win",
        "iltirreno.it",
        "massageporn.top",
        "pinaysex.net",
        "xmilf.cc",
        "xv-sex.com",
        "yenisafak.com",
    }
)

_CF_WALL_RE = re.compile(
    r"(?:just a moment\.\.\.|cf-browser-verification|challenge-platform|cf-turnstile"
    r"|attention required!\s*\|\s*cloudflare|shield-challenge\.js|bunnyshield|cdn-challenge"
    r"|establishing a secure connection|ddos-guard|ddg-challenge|__ddg1_|verify you are human)",
    re.IGNORECASE,
)
_PAYWALL_OR_LOGIN_RE = re.compile(
    r"(?:watch full video on faphouse|buy full video|upgrade to premium to watch"
    r"|this video is private|video is available for friends only|sign in to watch this video"
    r"|please log ?in to watch|members[- ]only video|join now to watch full"
    r"|subscription required to watch|purchase to unlock|faphouse\.com/videos/)",
    re.IGNORECASE,
)
_SECRET_SCRUB_RE = re.compile(
    r"(?i)(?<![a-z0-9_])((?:accounttoken|api[_-]?key|token|ex|sig(?:nature)?|cookie|authorization)\s*[=:]\s*)([^&\s;\"',]+)"
)


def _scrub(text: Any) -> str:
    return " ".join(_SECRET_SCRUB_RE.sub(r"\1[REDACTED]", str(text or "")).split())[:240]


def _check_js_wall(
    page_html: str,
    host: str,
    *,
    headers: dict[str, Any] | None = None,
) -> None:
    if headers:
        hdr_low = {str(k).lower(): str(v).strip().lower() for k, v in headers.items()}
        if hdr_low.get("cdn-challenge") == "true" or hdr_low.get("cf-mitigated") == "challenge":
            raise ExtractorError(
                f"{host} is protected by a Cloudflare/JS challenge (public non-JS links only)",
                expected=True,
            )
        if "ddos-guard" in hdr_low.get("server", "") and page_html and len(page_html) < 20000 and _CF_WALL_RE.search(page_html[:8192]):
            raise ExtractorError(
                f"{host} is protected by a DDoS-Guard JS challenge (public non-JS links only)",
                expected=True,
            )
    if page_html and len(page_html) < 60000 and _CF_WALL_RE.search(page_html[:16384]):
        raise ExtractorError(
            f"{host} is protected by a Cloudflare/JS challenge (public non-JS links only)",
            expected=True,
        )


class _VisibleTextExtractor(HTMLParser):
    """Extract visible text outside script/style/template/noscript and HTML comments."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style", "template", "noscript"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "template", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip_depth and data:
            self.parts.append(data)


def _visible_html_text(page_html: str) -> str:
    parser = _VisibleTextExtractor()
    try:
        parser.feed(page_html[:200000])
        parser.close()
    except Exception:
        return ""
    return " ".join(parser.parts)


def _check_login_or_paywall(page_html: str, host: str, *, saw_preview_only: bool = False) -> None:
    if page_html:
        visible = _visible_html_text(page_html)
        if visible and _PAYWALL_OR_LOGIN_RE.search(visible):
            raise ExtractorError(
                f"{host} requires login, membership, or paywall unlock (public full videos only)",
                expected=True,
            )
    if saw_preview_only:
        raise ExtractorError(
            f"{host} returned only a preview/trailer clip (no playable full video)",
            expected=True,
        )


def _ext_from_name(name: str, mimetype: str = "", default: str = "mp4") -> str:
    clean = urllib.parse.urlsplit(str(name or "")).path.lower().strip()
    if "." in clean:
        dot_ext = "." + clean.rsplit(".", 1)[-1]
        if dot_ext in _VIDEO_EXTS or dot_ext in _NON_VIDEO_EXTS:
            return dot_ext[1:]
    mime = str(mimetype or "").lower().split(";", 1)[0].strip()
    if mime.startswith("video/"):
        sub = mime.split("/", 1)[1]
        mapping = {
            "quicktime": "mov",
            "x-matroska": "mkv",
            "x-msvideo": "avi",
            "x-flv": "flv",
            "x-m4v": "m4v",
            "mp2t": "ts",
        }
        return mapping.get(sub, sub if sub.isalnum() else default)
    return default


def _is_video_name(name: str, mimetype: str = "", *, allowed_exts: frozenset[str] = _VIDEO_EXTS) -> bool:
    mime = str(mimetype or "").lower().split(";", 1)[0].strip()
    if mime.startswith("video/"):
        return True
    if mime and mime != "application/octet-stream" and mime.startswith(("image/", "audio/", "text/")):
        return False
    clean = urllib.parse.urlsplit(str(name or "")).path.lower().strip()
    if "." in clean:
        dot_ext = "." + clean.rsplit(".", 1)[-1]
        if dot_ext in allowed_exts:
            return True
        if dot_ext in _NON_VIDEO_EXTS:
            return False
    return False


def _parse_iso_timestamp(raw: Any) -> tuple[float | None, str | None]:
    text = str(raw or "").strip()
    if not text:
        return None, None
    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp(), dt.strftime("%Y%m%d")
    except ValueError:
        return None, None


def _http_status(exc: BaseException) -> int | None:
    cur: BaseException | None = exc
    seen: set[int] = set()
    for _ in range(6):
        if cur is None or id(cur) in seen:
            return None
        seen.add(id(cur))
        status = getattr(cur, "status", None)
        if isinstance(status, int):
            return status
        nxt = getattr(cur, "cause", None) or cur.__cause__ or cur.__context__
        cur = nxt if isinstance(nxt, BaseException) else None
    return None


# ---------------------------------------------------------------------------
# Pure-stdlib KVS (kt_player) + HTML5 + JSON-LD VideoObject adapter helpers
# ---------------------------------------------------------------------------


_HTML_ENTITY_RE = re.compile(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")


def _unescape_html_url(raw_url: str) -> str:
    """Decode only semicolon-terminated HTML entities so params like `&timestamp=` are never corrupted."""
    text = str(raw_url or "")
    if "&" not in text:
        return text
    return _HTML_ENTITY_RE.sub(lambda m: html.unescape(m.group(0)), text)


def _kvs_decode_stdlib(video_url: str, license_code: str) -> str:
    """Pure-stdlib decoder for public unchallenged KVS `function/0/...` stream URLs."""
    raw = video_url[len("function/0/") :]
    lc = str(license_code or "").strip().replace("$", "")
    if not lc or not lc.isdigit() or len(lc) < 4:
        return raw
    parsed = urllib.parse.urlsplit(raw)
    urlparts = parsed.path.split("/")
    hash_idx = 3
    if "get_file" in urlparts:
        gf_idx = urlparts.index("get_file")
        if gf_idx + 2 < len(urlparts):
            hash_idx = gf_idx + 2
        if len(urlparts) <= hash_idx or len(urlparts[hash_idx]) < 32:
            for cand_idx in range(gf_idx + 1, min(len(urlparts), gf_idx + 5)):
                seg = urlparts[cand_idx]
                if len(seg) >= 32 and all(ch in "0123456789abcdefABCDEF" for ch in seg[:32]):
                    hash_idx = cand_idx
                    break
    elif len(urlparts) <= hash_idx or len(urlparts[hash_idx]) < 32:
        for cand_idx in range(1, min(len(urlparts), 6)):
            seg = urlparts[cand_idx]
            if len(seg) >= 32 and all(ch in "0123456789abcdefABCDEF" for ch in seg[:32]):
                hash_idx = cand_idx
                break
    if len(urlparts) <= hash_idx or len(urlparts[hash_idx]) < 32:
        return raw
    license_values = [int(ch) for ch in lc]
    modlicense = lc.replace("0", "1")
    center = len(modlicense) // 2
    front = int(modlicense[: center + 1])
    back = int(modlicense[center:])
    mod_str = str(4 * abs(front - back))[: center + 1]
    token = [
        (license_values[idx + off] + cur) % 10
        for idx, cur in enumerate(map(int, mod_str))
        for off in range(4)
        if idx + off < len(license_values)
    ]
    hash_len = 32
    if len(token) < hash_len:
        return raw
    hash_ = urlparts[hash_idx][:hash_len]
    indices = list(range(hash_len))
    accum = 0
    for src in range(hash_len - 1, -1, -1):
        accum += token[src]
        dest = (src + accum) % hash_len
        indices[src], indices[dest] = indices[dest], indices[src]
    urlparts[hash_idx] = "".join(hash_[i] for i in indices) + urlparts[hash_idx][hash_len:]
    return urllib.parse.urlunsplit(parsed._replace(path="/".join(urlparts)))


def decode_kvs_url(raw_url: str, license_code: str = "") -> str:
    """Decode obfuscated KVS `function/0/...` stream URLs with pure stdlib (yt-dlp fallback if needed)."""
    url = _unescape_html_url(str(raw_url or "")).strip().replace(r"\/", "/")
    if not url.startswith("function/0/"):
        return url
    lc = str(license_code or "").strip()
    if not lc:
        return url[len("function/0/") :]
    try:
        decoded = _kvs_decode_stdlib(url, lc)
        if decoded and decoded != url[len("function/0/") :]:
            return decoded
    except (IndexError, ValueError, TypeError):
        pass
    try:
        from yt_dlp.extractor.generic import GenericIE

        return GenericIE._kvs_get_real_url(url, lc)
    except (ImportError, AttributeError, IndexError, ValueError, TypeError):
        return url[len("function/0/") :]


def _extract_balanced_obj(text: str, brace_pos: int, max_len: int = 65536) -> str:
    """Extract a balanced `{...}` block starting at `brace_pos` respecting JS quotes/escapes."""
    if brace_pos < 0 or brace_pos >= len(text) or text[brace_pos] != "{":
        return ""
    limit = min(len(text), brace_pos + max_len)
    depth = 0
    quote = ""
    escaped = False
    for idx in range(brace_pos, limit):
        ch = text[idx]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[brace_pos : idx + 1]
    return ""


def _strip_js_named_blocks(chunk: str, names: tuple[str, ...]) -> str:
    """Remove noisy nested JS config sub-objects (e.g. `vastOptions`, `advertising`) before regex scanning."""
    out = chunk
    for name in names:
        pat = re.compile(rf"""['"]?{re.escape(name)}['"]?\s*:\s*[\{{[]""", re.IGNORECASE)
        while True:
            m = pat.search(out)
            if not m:
                break
            open_pos = m.end() - 1
            open_ch = out[open_pos]
            close_ch = "}" if open_ch == "{" else "]"
            depth = 0
            quote = ""
            escaped = False
            end_pos = -1
            for idx in range(open_pos, len(out)):
                ch = out[idx]
                if quote:
                    if escaped:
                        escaped = False
                    elif ch == "\\":
                        escaped = True
                    elif ch == quote:
                        quote = ""
                    continue
                if ch in ("'", '"'):
                    quote = ch
                elif ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
                    if depth == 0:
                        end_pos = idx + 1
                        break
            if end_pos == -1:
                break
            out = out[: m.start()] + out[end_pos:]
    return out


_DEAN_PACKED_HEAD_RE = re.compile(
    r"eval\s*\(\s*function\s*\(\s*p\s*,\s*a\s*,\s*c\s*,\s*k\s*,\s*e\s*,\s*[dr]\s*\)\s*\{"
)
_DEAN_PACKED_ARGS_RE = re.compile(
    r"""\s*\(\s*(['"])((?:\\.|(?!\1)[^\\]){1,131072})\1\s*,\s*(\d{1,3})\s*,\s*(\d{1,5})\s*,\s*(['"])((?:\\.|(?!\5)[^\\]){1,131072})\5\s*\.split\(\s*['"]\|['"]\s*\)""",
    re.DOTALL,
)
_PACKED_WORD_RE = re.compile(r"\b[0-9A-Za-z]+\b")
_ATOB_CALL_RE = re.compile(r"""(?:atob|Base64\.decode)\s*\(\s*['"]([A-Za-z0-9+/=_-]{16,1024})['"]\s*\)""")
_HEX_ESCAPE_STR_RE = re.compile(r"""['"]((?:\\x[0-9A-Fa-f]{2}|[A-Za-z0-9:/._?=&%+-]){16,2048})['"]""")
_UNI_ESCAPE_STR_RE = re.compile(r"""['"]((?:\\u00[0-9A-Fa-f]{2}|[A-Za-z0-9:/._?=&%+-]){16,2048})['"]""")
_RAW_HEX_URL_RE = re.compile(r"""['"](68747470(?:3[Aa]|733[Aa])[0-9A-Fa-f]{24,1024})['"]""")
_JS_REV_JOIN_RE = re.compile(
    r"""['"]([^'"\r\n]{16,1024})['"]\s*\.split\(\s*['"]['"]\s*\)\s*\.reverse\(\s*\)\s*\.join\(\s*['"]['"]\s*\)"""
)
_REV_CALL_RE = re.compile(r"""(?:strrev|reverse)\s*\(\s*['"]([^'"\r\n]{16,1024})['"]\s*\)""", re.IGNORECASE)
_SPA_WINDOW_STATE_RE = re.compile(
    r"""window\s*(?:\.\s*(?:__NUXT__|__INITIAL_STATE__|__PRELOADED_STATE__|__APP_STATE__)|\[\s*['"](?:__NUXT__|__INITIAL_STATE__|__PRELOADED_STATE__|__APP_STATE__)['"]\s*\])\s*=\s*\{""",
    re.IGNORECASE,
)
_CONFIG_ENDPOINT_LITERAL_RE = re.compile(
    r"""['"]((?:https?://[^'"\s<>]{4,512}|/)[^'"\s<>]{0,256}(?:/player/config|/player_config|/player/json|/video_config|/video/embed/config|/get_video(?:\.php|\?)|/get_player(?:\.php|\?)|/api/videos?/|/api/v\d+/videos?/|/ajax/video|/ajax/get_video|/ajax/player|/embed/config)[^'"\s<>]{0,256})['"]""",
    re.IGNORECASE,
)
_SKIP_CONFIG_PATH_RE = re.compile(
    r"(?:/(?:login|signin|sign-in|logout|register|signup|auth|oauth|admin|upload|delete|account|billing|checkout|pay|ads?|vast|vpaid|analytics|telemetry|track)(?:/|\?|$))",
    re.IGNORECASE,
)
_BASE62_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_MAX_PACKED_BLOCKS = 4
_MAX_PACKED_BODY_LEN = 1200
_MAX_PACKED_OUTPUT = 262_144
_MAX_ATOB_HITS = 32
_MAX_HEX_HITS = 24
_MAX_REV_HITS = 24
_MAX_IFRAME_CANDIDATES = 3
_MAX_CONFIG_CANDIDATES = 1
_MAX_SPA_JSON_BLOCKS = 4
_MAX_SPA_JSON_BYTES = 512 * 1024
_MAX_SPA_WALK_NODES = 400
_MAX_SPA_WALK_DEPTH = 8
_SPA_SKIP_KEYS = frozenset(
    {
        "advertising",
        "vast",
        "vpaid",
        "adlist",
        "vastoptions",
        "ads",
        "ima",
        "related",
        "recommendations",
        "suggested",
        "comments",
        "analytics",
        "telemetry",
        "tracking",
    }
)
_SPA_MEDIA_KEYS = frozenset(
    {
        "contenturl",
        "content_url",
        "videourl",
        "video_url",
        "videosrc",
        "video_src",
        "video_hd",
        "video_sd",
        "hlsurl",
        "hls_url",
        "mp4url",
        "mp4_url",
        "webmurl",
        "webm_url",
        "dashurl",
        "dash_url",
        "mpdurl",
        "mpd_url",
        "streamurl",
        "stream_url",
        "mediaurl",
        "media_url",
        "playbackurl",
        "playback_url",
        "playurl",
        "play_url",
        "manifesturl",
        "manifest_url",
        "sourceurl",
        "source_url",
        "source_hd",
        "source_sd",
        "directurl",
        "direct_url",
        "downloadurl",
        "download_url",
        "file",
        "src",
        "url",
        "hd_url",
        "sd_url",
        "hdurl",
        "sdurl",
        "hls",
        "hls2",
        "hls3",
        "hls4",
        "mp4",
        "dash",
        "playlist",
    }
)
_SPA_EMBED_KEYS = frozenset(
    {
        "embedurl",
        "embed_url",
        "iframeurl",
        "iframe_url",
        "playerurl",
        "player_url",
    }
)
_SPA_CONFIG_KEYS = frozenset(
    {
        "configurl",
        "config_url",
        "playerconfigurl",
        "player_config_url",
    }
)
_SPA_SIZE_BYTE_KEYS = frozenset(
    {
        "filesize",
        "file_size",
        "filesizebytes",
        "file_size_bytes",
        "sizebytes",
        "size_bytes",
        "content_length",
        "contentlength",
        "bytes",
    }
)


def _to_base_str(num: int, radix: int) -> str:
    if num == 0:
        return "0"
    digits: list[str] = []
    cur = num
    while cur > 0:
        cur, rem = divmod(cur, radix)
        digits.append(_BASE62_ALPHABET[rem])
    return "".join(reversed(digits))


def _unpack_dean_edwards_packed(page_html: str, *, _depth: int = 0) -> list[str]:
    """Safely unpack bounded Dean Edwards `p,a,c,k,e,d` blocks via pure-stdlib token substitution."""
    out: list[str] = []
    if _depth >= 2 or not page_html:
        return out
    for m in _DEAN_PACKED_HEAD_RE.finditer(page_html):
        if len(out) >= _MAX_PACKED_BLOCKS:
            break
        # Walk balanced braces across the packer function body in linear time (bounded).
        brace_pos = m.end() - 1
        depth = 0
        body_end = -1
        limit = min(len(page_html), brace_pos + _MAX_PACKED_BODY_LEN)
        for pos in range(brace_pos, limit):
            ch = page_html[pos]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    body_end = pos + 1
                    break
        if body_end == -1:
            continue
        am = _DEAN_PACKED_ARGS_RE.match(page_html, body_end)
        if not am:
            continue
        payload = am.group(2)
        try:
            radix = int(am.group(3))
            count = int(am.group(4))
        except ValueError:
            continue
        if not (2 <= radix <= 62) or not (1 <= count <= 4096):
            continue
        sym_raw = am.group(6)
        symbols = sym_raw.split("|")
        if len(symbols) > 4096:
            continue
        sym_map: dict[str, str] = {}
        eff_count = min(count, len(symbols))
        for i in range(eff_count):
            repl = symbols[i]
            if repl:
                sym_map[_to_base_str(i, radix)] = repl
        if not sym_map:
            continue
        unpacked = _PACKED_WORD_RE.sub(lambda wm: sym_map.get(wm.group(0), wm.group(0)), payload)
        if len(unpacked) > _MAX_PACKED_OUTPUT:
            unpacked = unpacked[:_MAX_PACKED_OUTPUT]
        unpacked = unpacked.replace(r"\/", "/").replace(r"\'", "'").replace(r'\"', '"')
        out.append(unpacked)
        if _depth == 0 and len(out) < _MAX_PACKED_BLOCKS and "eval(" in unpacked:
            for nested in _unpack_dean_edwards_packed(unpacked, _depth=1):
                if len(out) >= _MAX_PACKED_BLOCKS:
                    break
                out.append(nested)
    return out


def _extract_atob_media_urls(text: str) -> list[str]:
    """Decode bounded `atob("...")` / `Base64.decode("...")` literals that yield clean HTTP(S) URLs."""
    urls: list[str] = []
    for idx, m in enumerate(_ATOB_CALL_RE.finditer(text)):
        if idx >= _MAX_ATOB_HITS:
            break
        b64 = m.group(1).strip()
        if len(b64) % 4:
            b64 += "=" * (4 - len(b64) % 4)
        try:
            raw = base64.b64decode(b64.replace("-", "+").replace("_", "/"), validate=False)
        except (ValueError, TypeError):
            continue
        if not raw or len(raw) > 1024:
            continue
        try:
            decoded = raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if decoded.startswith(("http://", "https://", "//")):
            urls.append(decoded)
    return urls


def _extract_hex_media_urls(text: str) -> list[str]:
    """Decode bounded JS `\\xHH`, `\\u00HH`, and raw hex HTTP(S) media URL literals (zero eval)."""
    urls: list[str] = []
    seen: set[str] = set()

    def _keep(decoded: str) -> None:
        if len(urls) >= _MAX_HEX_HITS:
            return
        d = decoded.strip()
        if d.startswith(("http://", "https://")) and d not in seen and len(d) <= 1024:
            if any(ext in d.lower() for ext in (".m3u8", ".mpd", ".mp4", ".webm", ".m4v", "get_file")):
                seen.add(d)
                urls.append(d)

    for m in _HEX_ESCAPE_STR_RE.finditer(text):
        if len(urls) >= _MAX_HEX_HITS:
            break
        lit = m.group(1)
        if lit.count(r"\x") < 6:
            continue
        try:
            decoded = re.sub(r"\\x([0-9A-Fa-f]{2})", lambda hm: chr(int(hm.group(1), 16)), lit)
        except ValueError:
            continue
        _keep(decoded)

    for m in _UNI_ESCAPE_STR_RE.finditer(text):
        if len(urls) >= _MAX_HEX_HITS:
            break
        lit = m.group(1)
        if lit.count(r"\u00") < 6:
            continue
        try:
            decoded = re.sub(r"\\u(00[0-9A-Fa-f]{2})", lambda hm: chr(int(hm.group(1), 16)), lit)
        except ValueError:
            continue
        _keep(decoded)

    for m in _RAW_HEX_URL_RE.finditer(text):
        if len(urls) >= _MAX_HEX_HITS:
            break
        hex_str = m.group(1)
        if len(hex_str) % 2 != 0:
            continue
        try:
            decoded = bytes.fromhex(hex_str).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        _keep(decoded)

    return urls


def _extract_reversed_media_urls(text: str) -> list[str]:
    """Decode bounded reversed-string URL literals (`.split('').reverse().join('')`, `strrev(...)`)."""
    urls: list[str] = []
    seen: set[str] = set()
    for pat in (_JS_REV_JOIN_RE, _REV_CALL_RE):
        for m in pat.finditer(text):
            if len(urls) >= _MAX_REV_HITS:
                return urls
            cand = m.group(1)[::-1].strip()
            if cand.startswith(("http://", "https://", "//")) and cand not in seen and len(cand) <= 1024:
                seen.add(cand)
                urls.append(cand)
    return urls


def is_decoy_media_size(raw_size: Any, *, is_manifest: bool = False) -> bool:
    """Return True when metadata explicitly reports a progressive clip smaller than 500 KB."""
    if is_manifest or isinstance(raw_size, bool) or raw_size is None:
        return False
    try:
        size_int = int(raw_size)
    except (TypeError, ValueError):
        return False
    return 0 < size_int < MIN_PROGRESSIVE_MEDIA_BYTES


def _is_same_origin(base_url: str, cand_url: str) -> bool:
    """Strict origin match (scheme, lowercased hostname, and effective port)."""
    try:
        b = urllib.parse.urlsplit(str(base_url or ""))
        c = urllib.parse.urlsplit(str(cand_url or ""))
    except ValueError:
        return False
    b_scheme = (b.scheme or "").lower()
    c_scheme = (c.scheme or "").lower()
    if b_scheme not in ("http", "https") or b_scheme != c_scheme:
        return False
    b_host = (b.hostname or "").strip().lower().rstrip(".")
    c_host = (c.hostname or "").strip().lower().rstrip(".")
    if not b_host or b_host != c_host:
        return False
    b_port = b.port or (443 if b_scheme == "https" else 80)
    c_port = c.port or (443 if c_scheme == "https" else 80)
    return b_port == c_port


_PREVIEW_CONTAINER_RE = re.compile(
    r"(?:^|[\s_-])(?:thumb_?vid(?:eo)?s?|thumb(?:s)?[-_](?:list|grid|block|card|item|video)|"
    r"video[-_](?:thumb(?:s)?|preview(?:[-_]item)?)|hover[-_]video|preview[-_](?:video|item)|loop[-_]video|"
    r"related[-_]videos?|recommended[-_]videos?|suggested[-_]videos?|"
    r"mediabook|teaser[-_]video|trailer[-_]video)(?:$|[\s_-])",
    re.IGNORECASE,
)
_PREVIEW_CONTAINER_TAGS = frozenset({"div", "section", "article", "aside", "li", "a", "figure", "span"})


class _Html5MediaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[dict[str, Any]] = []
        self.preview_urls: set[str] = set()
        self.iframes: list[str] = []
        self.srcdoc_blocks: list[str] = []
        self.embed_urls: list[str] = []
        self.microdata_videos: list[str] = []
        self.microdata_duration: str = ""
        self.json_ld_blocks: list[str] = []
        self.next_data_blocks: list[str] = []
        self.config_urls: list[str] = []
        self.videojs_configs: list[str] = []
        self.og_title = ""
        self.og_thumb = ""
        self.fallback_thumb = ""
        self.meta_duration = ""
        self.og_videos: list[str] = []
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self._in_title = False
        self._in_h1 = False
        self._h1_done = False
        self._in_json_ld = False
        self._in_next_data = False
        self._cur_ld: list[str] = []
        self._cur_next: list[str] = []
        self._cur_next_bytes = 0
        self._preview_stack: list[tuple[str, bool]] = []
        self._preview_depth = 0
        self.saw_preview_tag = False

    def _is_preview_attrs(self, ad: dict[str, str]) -> bool:
        for attr_k in ("data-preview", "data-hover", "data-mediabook", "data-thumb-video"):
            val = ad.get(attr_k, "").lower()
            if val and val not in ("0", "false", "no"):
                return True
        cls_id = f"{ad.get('class', '')} {ad.get('id', '')}".strip()
        if cls_id and _PREVIEW_CONTAINER_RE.search(cls_id):
            return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        ad = {k.lower(): (v or "").strip() for k, v in attrs}
        if tag_l in _PREVIEW_CONTAINER_TAGS and len(self._preview_stack) < 256:
            is_prev = self._is_preview_attrs(ad)
            self._preview_stack.append((tag_l, is_prev))
            if is_prev:
                self._preview_depth += 1
            if (is_prev or self._preview_depth > 0) and len(self.preview_urls) < 128:
                for p_attr in ("data-trailer", "data-preview", "data-preview-url", "data-preview-video", "data-hover-video", "data-mediabook", "data-thumb-video", "data-video-trailer"):
                    pval = ad.get(p_attr) or ""
                    if pval and pval.startswith(("http://", "https://", "//", "/")):
                        self.preview_urls.add(pval)
        if tag_l == "title":
            self._in_title = True
        elif tag_l == "h1" and not self._h1_done and self._preview_depth == 0:
            self._in_h1 = True
        elif tag_l == "script":
            stype = ad.get("type", "").lower()
            sid = ad.get("id", "")
            if "ld+json" in stype:
                self._in_json_ld = True
                self._cur_ld = []
            elif sid == "__NEXT_DATA__" and len(self.next_data_blocks) < 2:
                self._in_next_data = True
                self._cur_next = []
                self._cur_next_bytes = 0
        elif tag_l == "iframe":
            if len(self.iframes) < 12:
                isrc = ad.get("src") or ad.get("data-src") or ad.get("data-lazy-src") or ""
                if isrc and not isrc.lower().startswith(("about:", "javascript:", "data:", "blob:")):
                    self.iframes.append(isrc)
            srcdoc = ad.get("srcdoc") or ""
            if (
                srcdoc
                and self._preview_depth == 0
                and len(self.srcdoc_blocks) < 4
                and len(srcdoc) <= 131_072
            ):
                self.srcdoc_blocks.append(srcdoc)
        elif tag_l in ("meta", "link"):
            itemprop = ad.get("itemprop", "").lower()
            val = ad.get("content") or (ad.get("href") if tag_l == "link" else "") or ""
            if itemprop and val:
                if itemprop == "contenturl" and len(self.microdata_videos) < 16:
                    self.microdata_videos.append(val)
                elif itemprop == "embedurl" and len(self.embed_urls) < 12:
                    if not val.lower().startswith(("about:", "javascript:", "data:", "blob:")):
                        self.embed_urls.append(val)
                elif itemprop == "thumbnailurl" and not self.og_thumb and val.startswith(("http://", "https://")):
                    self.og_thumb = val
                elif itemprop == "name" and not self.og_title:
                    self.og_title = val
                elif itemprop == "duration" and not self.microdata_duration:
                    self.microdata_duration = val
            if tag_l == "meta":
                prop = (ad.get("property") or ad.get("name") or "").lower()
                content = ad.get("content") or ""
                if not content:
                    return
                if prop in ("og:title", "twitter:title", "title") and not self.og_title:
                    if prop == "og:title" or not self.og_title:
                        self.og_title = content
                elif prop in ("og:image:secure_url", "og:image"):
                    if not self.og_thumb:
                        self.og_thumb = content
                elif prop in ("twitter:image", "twitter:image:src") and not self.fallback_thumb:
                    self.fallback_thumb = content
                elif prop in ("video:duration", "og:video:duration") and not self.meta_duration:
                    self.meta_duration = content
                elif prop in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"):
                    self.og_videos.append(content)
        elif tag_l in ("video", "video-js", "source", "div", "section", "main"):
            for cfg_attr in ("data-config", "data-player-url", "data-video-config", "data-ajax-url"):
                cval = ad.get(cfg_attr) or ""
                if not cval:
                    continue
                if cval.startswith("{") and len(cval) <= 65536:
                    self.videojs_configs.append(cval)
                elif len(self.config_urls) < 8 and not cval.lower().startswith(("javascript:", "data:", "blob:")):
                    self.config_urls.append(cval)
            if tag_l in ("video", "video-js", "div"):
                for cfg_attr in ("data-setup", "data-options", "data-plyr-config", "data-player-config", "data-mejsoptions"):
                    setup = ad.get(cfg_attr) or ""
                    if setup.startswith("{") and len(setup) <= 65536:
                        self.videojs_configs.append(setup)
            in_preview = self._preview_depth > 0 or self._is_preview_attrs(ad)
            if tag_l in ("video", "video-js") and not in_preview and not self.fallback_thumb:
                poster = ad.get("poster") or ad.get("data-poster") or ""
                if poster and not poster.lower().startswith(("data:", "blob:", "javascript:")):
                    self.fallback_thumb = poster
            raw_size_attr = ad.get("data-size-bytes") or ad.get("data-filesize") or ad.get("data-bytes") or ""
            if tag_l not in ("video", "video-js", "source"):
                if len(self.sources) >= 24:
                    return
                div_src = (
                    ad.get("data-video-url")
                    or ad.get("data-video-source")
                    or ad.get("data-video-src")
                    or ad.get("data-video-hd")
                    or ad.get("data-hls")
                    or ad.get("data-hls-url")
                    or ad.get("data-hls-src")
                    or ad.get("data-m3u8")
                    or ad.get("data-dash")
                    or ad.get("data-dash-url")
                    or ad.get("data-dash-src")
                    or ad.get("data-mpd")
                    or ad.get("data-mp4")
                    or ad.get("data-mp4-url")
                    or ad.get("data-mp4-src")
                    or ad.get("data-src-1080p")
                    or ad.get("data-src-720p")
                    or ad.get("data-src-hd")
                    or ad.get("data-source-hd")
                    or ad.get("data-file-hd")
                    or ad.get("data-src-sd")
                    or ad.get("data-source-sd")
                    or ad.get("data-video-sd")
                    or ad.get("data-file-sd")
                    or ad.get("data-webm")
                    or ad.get("data-stream")
                    or ad.get("data-source")
                    or ""
                )
                if not div_src and ad.get("data-url"):
                    du = ad["data-url"].lower()
                    if any(ext in du for ext in (".mp4", ".m3u8", ".mpd", ".webm", "get_file")):
                        div_src = ad["data-url"]
                if not div_src:
                    return
                if in_preview or (
                    raw_size_attr
                    and is_decoy_media_size(raw_size_attr, is_manifest=any(x in div_src.lower() for x in (".m3u8", ".mpd")))
                ):
                    self.saw_preview_tag = True
                    if len(self.preview_urls) < 128:
                        self.preview_urls.add(div_src)
                    return
                is_hd_attr = (
                    "data-fluid-hd" in ad
                    or bool(
                        ad.get("data-src-hd")
                        or ad.get("data-source-hd")
                        or ad.get("data-video-hd")
                        or ad.get("data-file-hd")
                        or ad.get("data-src-1080p")
                        or ad.get("data-src-720p")
                    )
                )
                self.sources.append(
                    {
                        "url": div_src,
                        "type": ad.get("type", ""),
                        "fluid_hd": is_hd_attr,
                        "rank": 2,
                        "label": (
                            ad.get("data-res")
                            or ad.get("data-label")
                            or ad.get("data-quality")
                            or ad.get("data-height")
                            or ("1080p" if ad.get("data-src-1080p") else "720p" if ad.get("data-src-720p") else "")
                        ),
                    }
                )
                return
            src_type = ad.get("type", "")
            if src_type.lower().startswith("image/"):
                return
            primary_src = (
                ad.get("src")
                or ad.get("data-src")
                or ad.get("data-video-url")
                or ad.get("data-video-source")
                or ad.get("data-video-src")
                or ad.get("data-video-hd")
                or ad.get("data-file")
                or ad.get("data-file-hd")
                or ad.get("data-mp4")
                or ad.get("data-mp4-url")
                or ad.get("data-mp4-src")
                or ad.get("data-hls")
                or ad.get("data-hls-url")
                or ad.get("data-hls-src")
                or ad.get("data-m3u8")
                or ad.get("data-dash")
                or ad.get("data-dash-url")
                or ad.get("data-dash-src")
                or ad.get("data-mpd")
                or ad.get("data-src-1080p")
                or ad.get("data-src-720p")
                or ad.get("data-src-hd")
                or ad.get("data-source-hd")
                or ad.get("data-src-sd")
                or ad.get("data-source-sd")
                or ad.get("data-video-sd")
                or ad.get("data-file-sd")
                or ad.get("data-webm")
                or ad.get("data-stream")
                or ""
            )
            if in_preview or (
                raw_size_attr
                and primary_src
                and is_decoy_media_size(raw_size_attr, is_manifest=any(x in primary_src.lower() for x in (".m3u8", ".mpd")))
            ):
                self.saw_preview_tag = True
                prev_cand = primary_src or ad.get("data-video") or ""
                if prev_cand and len(self.preview_urls) < 128:
                    self.preview_urls.add(prev_cand)
                return
            src_rank = 2 if primary_src else 0
            src = primary_src or ad.get("data-video") or ""
            if src:
                is_hd_attr = (
                    "data-fluid-hd" in ad
                    or bool(
                        ad.get("data-src-hd")
                        or ad.get("data-source-hd")
                        or ad.get("data-video-hd")
                        or ad.get("data-file-hd")
                        or ad.get("data-src-1080p")
                        or ad.get("data-src-720p")
                    )
                )
                self.sources.append(
                    {
                        "url": src,
                        "type": src_type,
                        "fluid_hd": is_hd_attr,
                        "rank": src_rank,
                        "label": (
                            ad.get("label")
                            or ad.get("title")
                            or ad.get("res")
                            or ad.get("data-res")
                            or ad.get("data-label")
                            or ad.get("data-quality")
                            or ad.get("data-height")
                            or ad.get("size")
                            or ("1080p" if ad.get("data-src-1080p") else "720p" if ad.get("data-src-720p") else "")
                        ),
                    }
                )

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _PREVIEW_CONTAINER_TAGS and self._preview_stack:
            for idx in range(len(self._preview_stack) - 1, -1, -1):
                if self._preview_stack[idx][0] == tag_l:
                    for _, was_prev in self._preview_stack[idx:]:
                        if was_prev and self._preview_depth > 0:
                            self._preview_depth -= 1
                    del self._preview_stack[idx:]
                    break
        if tag_l == "title":
            self._in_title = False
        elif tag_l == "h1" and self._in_h1:
            self._in_h1 = False
            self._h1_done = True
        elif tag_l == "script":
            if self._in_json_ld:
                self._in_json_ld = False
                self.json_ld_blocks.append("".join(self._cur_ld))
                self._cur_ld = []
            elif self._in_next_data:
                self._in_next_data = False
                if self._cur_next_bytes <= _MAX_SPA_JSON_BYTES:
                    self.next_data_blocks.append("".join(self._cur_next))
                self._cur_next = []
                self._cur_next_bytes = 0

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_h1 and len(self.h1_parts) < 16:
            self.h1_parts.append(data)
        elif self._in_json_ld:
            self._cur_ld.append(data)
        elif self._in_next_data:
            self._cur_next_bytes += len(data)
            if self._cur_next_bytes <= _MAX_SPA_JSON_BYTES:
                self._cur_next.append(data)


def _extract_spa_script_json_blocks(page_html: str) -> list[str]:
    """Extract bounded `window.__NUXT__` / `__INITIAL_STATE__` / `__PRELOADED_STATE__` object literals."""
    blocks: list[str] = []
    for m in _SPA_WINDOW_STATE_RE.finditer(page_html):
        if len(blocks) >= _MAX_SPA_JSON_BLOCKS:
            break
        chunk = _extract_balanced_obj(page_html, m.end() - 1, max_len=_MAX_SPA_JSON_BYTES)
        if chunk:
            blocks.append(chunk)
    return blocks


def _collect_subtree_urls(obj: Any, out: set[str], *, max_nodes: int = 64, max_depth: int = 4) -> None:
    """Bounded helper to record URLs under skipped ad/decoy JSON subtrees so regex fallbacks ignore them."""
    stack: list[tuple[Any, int]] = [(obj, 0)]
    seen = 0
    while stack and seen < max_nodes:
        cur, depth = stack.pop()
        seen += 1
        if isinstance(cur, str):
            sv = cur.strip()
            if sv.startswith(("http://", "https://", "//", "/")):
                out.add(sv)
        elif isinstance(cur, dict) and depth < max_depth:
            for val in cur.values():
                if isinstance(val, (str, dict, list)):
                    stack.append((val, depth + 1))
        elif isinstance(cur, list) and depth < max_depth:
            for item in cur[:32]:
                if isinstance(item, (str, dict, list)):
                    stack.append((item, depth + 1))


def _walk_json_media_and_embeds(
    obj: Any,
    *,
    max_nodes: int = _MAX_SPA_WALK_NODES,
    max_depth: int = _MAX_SPA_WALK_DEPTH,
    rejected_urls: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], dict[str, Any]]:
    """Iteratively walk bounded JSON state to collect playable media URLs, embed URLs, and config endpoints."""
    media_items: list[dict[str, Any]] = []
    embed_urls: list[str] = []
    config_urls: list[str] = []
    meta: dict[str, Any] = {}
    stack: list[tuple[Any, int]] = [(obj, 0)]
    visited = 0
    seen_media: set[str] = set()
    seen_embed: set[str] = set()
    seen_cfg: set[str] = set()

    while stack and visited < max_nodes:
        node, depth = stack.pop()
        visited += 1
        if depth > max_depth:
            continue
        if isinstance(node, list):
            for item in reversed(node[:64]):
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))
        elif isinstance(node, dict):
            mime = str(node.get("type") or node.get("encodingFormat") or node.get("mimeType") or node.get("mimetype") or "")
            label = str(node.get("label") or node.get("quality") or node.get("res") or "")
            height = _safe_height_int(node.get("height"))
            raw_filesize: Any = None
            for skey, sval in node.items():
                if str(skey).lower() in _SPA_SIZE_BYTE_KEYS:
                    raw_filesize = sval
                    break
            if not meta.get("title") and isinstance(node.get("name"), str) and "video" in str(node.get("@type") or "").lower():
                meta["title"] = node["name"].strip()
            for k, v in node.items():
                kl = str(k).lower()
                if kl in _SPA_SKIP_KEYS:
                    if rejected_urls is not None:
                        _collect_subtree_urls(v, rejected_urls)
                    continue
                if isinstance(v, str):
                    sv = v.strip()
                    if not sv or len(sv) > 2048:
                        continue
                    if kl in _SPA_CONFIG_KEYS and len(config_urls) < 4 and sv not in seen_cfg:
                        seen_cfg.add(sv)
                        config_urls.append(sv)
                        continue
                    if kl in _SPA_EMBED_KEYS and len(embed_urls) < 12 and sv not in seen_embed:
                        if sv.startswith(("http://", "https://", "//", "/")):
                            seen_embed.add(sv)
                            embed_urls.append(sv)
                        continue
                    if kl in _SPA_MEDIA_KEYS:
                        mime_low = mime.lower()
                        is_manifest = ".m3u8" in sv.lower() or ".mpd" in sv.lower() or "mpegurl" in mime_low or "dash+xml" in mime_low
                        has_typed_video = mime_low.startswith("video/") or is_manifest
                        dedup_k = f"{sv}\x00{1 if has_typed_video else 0}"
                        if dedup_k not in seen_media and sv.startswith(("http://", "https://", "//", "/")):
                            low = sv.lower()
                            if not (
                                is_manifest
                                or any(ext in low for ext in (".mp4", ".webm", ".m4v", ".mov", "get_file"))
                                or mime_low.startswith("video/")
                            ):
                                continue
                            if is_decoy_media_size(raw_filesize, is_manifest=is_manifest):
                                if rejected_urls is not None:
                                    rejected_urls.add(sv)
                                continue
                            seen_media.add(dedup_k)
                            media_items.append(
                                {
                                    "url": sv,
                                    "mime": mime,
                                    "label": label,
                                    "height": height,
                                    "source_rank": 2 if kl not in ("url", "file", "src") else 1,
                                }
                            )
                elif isinstance(v, (dict, list)) and depth < max_depth:
                    stack.append((v, depth + 1))
    return media_items, embed_urls, config_urls, meta


def _iter_json_ld_video_nodes(blocks: list[str], *, max_nodes: int = 80, max_depth: int = 3) -> list[dict[str, Any]]:
    """Bounded iterative walker finding schema.org VideoObject nodes in JSON-LD blocks."""
    out: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    stack: list[tuple[Any, int]] = []
    for block in blocks[:8]:
        try:
            obj = json.loads(block)
        except ValueError:
            continue
        stack.append((obj, 0))
    visited = 0
    while stack and visited < max_nodes:
        cur, depth = stack.pop()
        visited += 1
        if id(cur) in seen_ids:
            continue
        seen_ids.add(id(cur))
        if isinstance(cur, list):
            for item in reversed(cur[:32]):
                if isinstance(item, (dict, list)) and depth <= max_depth:
                    stack.append((item, depth))
        elif isinstance(cur, dict):
            tval = str(cur.get("@type") or "").lower()
            if "video" in tval:
                out.append(cur)
            if depth < max_depth:
                for nested_k in ("@graph", "mainEntity", "video", "subjectOf", "hasPart", "itemListElement"):
                    nval = cur.get(nested_k)
                    if isinstance(nval, (dict, list)):
                        stack.append((nval, depth + 1))
    return out


def _collect_json_ld_embed_urls(parser: _Html5MediaParser) -> list[str]:
    embeds: list[str] = []
    for node in _iter_json_ld_video_nodes(parser.json_ld_blocks):
        eu = node.get("embedUrl")
        if isinstance(eu, str) and eu.strip():
            embeds.append(eu.strip())
    return embeds


def _collect_spa_state(
    page_html: str,
    parser: _Html5MediaParser,
    *,
    rejected_urls: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], dict[str, Any]]:
    """Collect bounded SPA media items, embed URLs, config endpoints, and raw JS-literal state chunks."""
    media_items: list[dict[str, Any]] = []
    embed_urls: list[str] = []
    config_urls: list[str] = []
    raw_js_chunks: list[str] = []
    meta: dict[str, Any] = {}

    all_blocks = [*parser.next_data_blocks, *_extract_spa_script_json_blocks(page_html)]
    for blk in all_blocks[: _MAX_SPA_JSON_BLOCKS + 2]:
        try:
            parsed = json.loads(blk)
        except ValueError:
            raw_js_chunks.append(blk)
            continue
        m_items, e_urls, c_urls, m_meta = _walk_json_media_and_embeds(
            parsed,
            rejected_urls=rejected_urls,
        )
        media_items.extend(m_items)
        embed_urls.extend(e_urls)
        config_urls.extend(c_urls)
        for mk, mv in m_meta.items():
            if mv and not meta.get(mk):
                meta[mk] = mv
    return media_items, embed_urls, config_urls, raw_js_chunks, meta


_PREVIEW_MEDIA_URL_RE = re.compile(
    r"(?:/(?:tmb|preview|previews|previewclips|heat-preview|vpreview|hover|mediabook|clip_thumb|thumb_?vid(?:eo)?s?|trailer|trailers|teaser|teasers|storyboard|storyboards|sprites)/|heatmap_preview|"
    r"/(?:thumb(?:_?vid(?:eo)?s?|nail)?|mini[_-]?preview|preview(?:[_-](?:hover|clip|video))?|hover[_-](?:preview|video)|trailer|teaser)(?:[_-]video)?[_-]?\d*p?\.(?:mp4|webm|m3u8)|"
    r"[_-](?:thumb[_-]?vid|preview(?:[_-]?(?:clip|hover))?|hover[_-]?preview|trailer|teaser)\d*p?\.(?:mp4|webm|m3u8)|"
    r"_pr\d+\.(?:mp4|webm|m3u8)|^https?://preview\.|"
    r"faphouse\.com/.*(?:trailer|preview)|cdn\.faphouse)",
    re.IGNORECASE,
)
_AD_MEDIA_URL_RE = re.compile(
    r"(?:doubleclick\.net|googlesyndication\.com|exoclick\.com|exosrv\.com|realsrv\.com|"
    r"magsrv\.com|pemsrv\.com|twinrd(?:engine|cdn)\.com|adtng\.com|adsterra\.com|"
    r"highperformanceformat\.com|profitabledisplaynetwork\.com|monetag\.com|a-ads\.com|"
    r"ad-?maven\.com|galaksion\.com|richads\.com|bidvertiser\.com|onclkds\.com|"
    r"revcontent\.com|mgid\.com|taboola\.com|outbrain\.com|growcdnssedge\.com|"
    r"popcash\.net|plugrush\.com|clickadu\.com|hilltopads\.com|propellerads\.com|"
    r"erosadvertising\.com|trafficjunky\.(?:net|com)|juicyads\.com|tsyndicate\.com|"
    r"popads\.net|/(?:vast|vpaid|preroll|midroll|postroll|adserver|adtag|popunder|fakeplayer|decoy|advert)/|"
    r"/(?:blank|empty|dummy|decoy|loading|removed|deleted|placeholder|novideo|no[_-]video|fake[_-]?player|preroll|midroll|postroll)\.(?:mp4|webm|m4v|mov|m3u8)|"
    r"[/_-](?:popunder|fake[_-]?player|decoy|sample[_-]?ad)[/_.-])",
    re.IGNORECASE,
)
_SKIP_IFRAME_RE = re.compile(
    r"(?:doubleclick|googlesyndication|googletagmanager|recaptcha|hcaptcha|turnstile|"
    r"challenges\.cloudflare|exoclick|exosrv|realsrv|magsrv|pemsrv|twinrd|adtng|"
    r"trafficjunky|juicyads|tsyndicate|popads|adsterra|popcash|plugrush|clickadu|"
    r"hilltopads|propellerads|erosadvertising|monetag|ad-?maven|galaksion|richads|"
    r"highperformanceformat|profitabledisplaynetwork|bidvertiser|onclkds|popunder|"
    r"fakeplayer|clicktrack|facebook\.com|twitter\.com|instagram\.com|"
    r"disqus\.com|chaturbate|stripchat|bongacams|camsoda|livejasmin|myfreecams|"
    r"creative\.|banner|/ads?/|/spot/|/promo/)",
    re.IGNORECASE,
)
_EMBED_HINT_RE = re.compile(
    r"(?:/embed/|/embedframe/|/embed\?|/embed\.php|/player/|/player\.php|/iframe/|/vplay/|/e/|/v/\w)",
    re.IGNORECASE,
)
_KVS_VIDEO_ID_PATH_RE = re.compile(r"^/(?:[a-z]{2}/)?videos?/(\d{2,12})(?:/|$)", re.IGNORECASE)
_EXPLICIT_RES_P_RE = re.compile(r"(?<!\d)(\d{3,4})p(?![A-Za-z0-9])", re.IGNORECASE)
_LEAF_KNOWN_HEIGHT_RE = re.compile(
    r"[._-](240|360|480|540|720|1080|1440|2160)(?=\.[a-z0-9]+$)",
    re.IGNORECASE,
)
_KVS_VAR_RE = re.compile(
    r"""(?<![A-Za-z0-9_])(video_(?:hls(?:_url)?|url\d*|alt_url(?:_?\d+)?)(?:_(?:hd|sd|fhd|4k|hls|\d{3,4}p))?)\\?['"]?\s*[:=]\s*\\?['"]([^'"\\]+(?:(?:\\\/|\\u0026|\\u002[fF])[^'"\\]*)*)\\?['"]"""
)
_KVS_BLOCK_INIT_RE = re.compile(
    r"""(?:kt_player\s*\([^)]{0,240}?,\s*|(?:var|let|const)\s+(?:flashvars|kvs_player)\s*=\s*|window\.(?:flashvars|kvs_player)\s*=\s*)\{""",
    re.IGNORECASE,
)
_JW_SETUP_RE = re.compile(r"""jwplayer\s*\([^)]{0,120}\)\s*\.setup\s*\(\s*\{""", re.IGNORECASE)
_FLUID_INIT_RE = re.compile(r"""fluidPlayer\s*\([^,)]+,\s*\{""", re.IGNORECASE)
_VIDEOJS_INIT_RE = re.compile(r"""videojs(?:\.getPlayer)?\s*\([^,)]+,\s*\{""", re.IGNORECASE)
_CLAPPR_INIT_RE = re.compile(r"""Clappr\.Player\s*\(\s*\{""", re.IGNORECASE)
_DPLAYER_INIT_RE = re.compile(r"""new\s+DPlayer\s*\(\s*\{""", re.IGNORECASE)
_ARTPLAYER_INIT_RE = re.compile(r"""new\s+Artplayer\s*\(\s*\{""", re.IGNORECASE)
_FLOWPLAYER_INIT_RE = re.compile(r"""flowplayer\s*\([^,)]+,\s*\{""", re.IGNORECASE)
_MEJS_INIT_RE = re.compile(r"""new\s+MediaElementPlayer\s*\([^,)]+,\s*\{""", re.IGNORECASE)
_PLYR_INIT_RE = re.compile(r"""new\s+Plyr\s*\([^,)]+,\s*\{""", re.IGNORECASE)
_PLYR_SOURCE_RE = re.compile(r"""\.source\s*=\s*\{""", re.IGNORECASE)
_HLS_LOAD_SOURCE_RE = re.compile(
    r"""loadSource\s*\(\s*['"]((?:https?:(?://|\\\/\\\/)|//|/)[^'"\s<>]{4,1024})['"]\s*\)""",
    re.IGNORECASE,
)
_PLAYER_SRC_CALL_RE = re.compile(
    r"""\.src\s*\(\s*['"]((?:https?:(?://|\\\/\\\/)|//|/)[^'"\s<>]{4,1024}\.(?:mp4|m3u8|mpd|webm)(?:\?[^'"\s<>]*)?)['"]\s*\)""",
    re.IGNORECASE,
)
_CMS_MEDIA_ASSIGN_RE = re.compile(
    r"""(?<![A-Za-z0-9_])(mp4_url(?:_hd|_sd)?|videoUrl|hlsUrl|hd_url|sd_url|hq_url|lq_url|stream_url|streamUrl|media_url|src_hd|src_sd|src_(?:1080|720|480|360)p|source_url|source_hd|source_sd|source_mp4|video_hd|video_sd|video_mp4|video_webm|video_file|file_url|file_hd|file_sd|file_(?:1080|720|480|360)p|video_(?:1080|720|480|360|240)p|video_fhd|video_4k|webm_url|m3u8_url|dash_url|mpd_url|dashUrl|mpdUrl|hls_src|hls_playlist|playlist_url|mp4_hd|mp4_sd|html5_src|vsrc|videoSrc|hls[234]|direct_url|play_url|playUrl|video_src)['"]?\s*[:=]\s*['"]((?:https?:(?://|\\\/\\\/)|//|/)[^'"\s<>]{4,1024})['"]""",
    re.IGNORECASE,
)
_PLAYER_SOURCE_OBJ_RE = re.compile(r"\{[^{}]{10,1200}\}")
_PLAYER_URL_FIELD_RE = re.compile(
    r"""['"]?(?:file|src|url|video_url|mp4_url|videoUrl|hlsUrl|hd_url|sd_url|hq_url|lq_url|stream_url|streamUrl|media_url|contentUrl|m3u8_url|dash_url|mpd_url|dashUrl|mpdUrl|video_file|file_url|source_mp4|source_hd|source_sd|hls_src|hls[234]?|backup|direct_url|download_url|play_url|playUrl|video_src|videoSrc)['"]?\s*:\s*['"]((?:https?:(?://|\\\/\\\/)|//|/)[^'"]{4,1024})['"]""",
    re.IGNORECASE,
)
_PLAYER_TYPE_FIELD_RE = re.compile(r"""['"]?type['"]?\s*:\s*['"]([^'"]{2,64})['"]""", re.IGNORECASE)
_PLAYER_LABEL_FIELD_RE = re.compile(
    r"""['"]?(?:label|name|html|res|quality|title)['"]?\s*:\s*['"]([^'"]{1,32})['"]""",
    re.IGNORECASE,
)
_PLAYER_SIZE_FIELD_RE = re.compile(
    r"""['"]?(?:height|size|res|quality)['"]?\s*:\s*(\d{3,4})(?!\d)""",
    re.IGNORECASE,
)
_PLAYER_FILESIZE_FIELD_RE = re.compile(
    r"""['"]?(?:filesize|file_size|size_bytes|filesize_bytes|content_length|contentLength|bytes)['"]?\s*:\s*['"]?(\d{1,12})['"]?(?!\d)""",
    re.IGNORECASE,
)
_PLAYER_AD_KEY_RE = re.compile(
    r"""['"]?(?:vast|vpaid|adtag|ad_url|ad_video|preroll|midroll|postroll|popunder)['"]?\s*:""",
    re.IGNORECASE,
)
_DIRECT_MEDIA_LITERAL_RE = re.compile(
    r"""['"](https?:(?://|\\\/\\\/)(?:[^'"\s<>\\]|\\/)+\.(?:m3u8|mpd|mp4|webm)(?:\?(?:[^'"\s<>\\]|\\/)*)?)['"]""",
    re.IGNORECASE,
)
_CMS_HIGH_RANK_KEYS = frozenset(
    {
        "hd_url", "src_hd", "video_hd", "file_hd", "hq_url", "mp4_hd", "source_hd",
        "mp4_url_hd", "video_1080p", "video_fhd", "video_4k", "file_1080p",
        "src_1080p", "hls4", "hls2",
    }
)


def _is_preview_media_url(url: str) -> bool:
    """Return True if `url` matches obvious hover-thumbnail, teaser, trailer, or preview-clip URLs."""
    return bool(_PREVIEW_MEDIA_URL_RE.search(str(url or "")))


def _is_ad_media_url(url: str) -> bool:
    return bool(_AD_MEDIA_URL_RE.search(str(url or "")))


def extract_player_config_endpoints(
    page_html: str,
    page_url: str,
    *,
    max_endpoints: int = _MAX_CONFIG_CANDIDATES,
) -> list[str]:
    """Return bounded, SSRF-validated, strictly same-origin JSON/AJAX player-config URLs."""
    parser = _Html5MediaParser()
    parser.feed(page_html)
    parser.close()

    _, spa_embeds, spa_configs, _, _ = _collect_spa_state(page_html, parser)
    del spa_embeds
    raw_cands: list[str] = [*parser.config_urls, *spa_configs]
    for m in _CONFIG_ENDPOINT_LITERAL_RE.finditer(page_html):
        if len(raw_cands) >= 16:
            break
        raw_cands.append(m.group(1))

    out: list[str] = []
    seen: set[str] = {page_url}
    limit = max(1, min(_MAX_CONFIG_CANDIDATES, int(max_endpoints)))
    for raw_u in raw_cands:
        u = _unescape_html_url(str(raw_u or "")).strip().replace(r"\/", "/")
        if not u or u.lower().startswith(("about:", "javascript:", "data:", "blob:", "{")):
            continue
        full_u = urllib.parse.urljoin(page_url, u)
        try:
            full_u, _ = _validate_public_http_url(full_u)
        except PermissionError:
            continue
        if full_u in seen or not _is_same_origin(page_url, full_u):
            continue
        if _SKIP_CONFIG_PATH_RE.search(full_u) or _AD_MEDIA_URL_RE.search(full_u) or _SKIP_IFRAME_RE.search(full_u):
            continue
        seen.add(full_u)
        out.append(full_u)
        if len(out) >= limit:
            break
    return out


def extract_embed_iframe_candidates(
    page_html: str,
    page_url: str,
    *,
    max_candidates: int = _MAX_IFRAME_CANDIDATES,
) -> list[str]:
    """Return bounded, SSRF-validated 1-hop embed/iframe candidate URLs (same-origin preferred)."""
    parser = _Html5MediaParser()
    parser.feed(page_html)
    parser.close()

    parsed_page = urllib.parse.urlsplit(page_url)
    page_host = (parsed_page.hostname or "").strip().lower().rstrip(".")
    page_origin = f"{(parsed_page.scheme or 'https').lower()}://{parsed_page.netloc}"

    scored: list[tuple[int, str]] = []
    seen: set[str] = {page_url}

    def _consider(raw_u: str, base_score: int) -> None:
        u = _unescape_html_url(str(raw_u or "")).strip().replace(r"\/", "/")
        if not u or u.lower().startswith(("about:", "javascript:", "data:", "blob:")):
            return
        full_u = urllib.parse.urljoin(page_url, u)
        try:
            full_u, cand_host = _validate_public_http_url(full_u)
        except PermissionError:
            return
        if full_u in seen:
            return
        if _SKIP_IFRAME_RE.search(full_u):
            return
        same_origin = bool(page_host and (cand_host == page_host or cand_host.endswith("." + page_host)))
        has_embed_hint = bool(_EMBED_HINT_RE.search(full_u))
        if not same_origin and not has_embed_hint:
            return
        score = base_score + (4 if same_origin else 0) + (2 if has_embed_hint else 0)
        seen.add(full_u)
        scored.append((score, full_u))

    for iframe_src in parser.iframes:
        _consider(iframe_src, 2)

    for md_embed in parser.embed_urls:
        _consider(md_embed, 2)

    for ld_embed in _collect_json_ld_embed_urls(parser):
        _consider(ld_embed, 2)

    _, spa_embeds, _, _, _ = _collect_spa_state(page_html, parser)
    for sp_embed in spa_embeds:
        _consider(sp_embed, 2)

    # Automatic KVS /embed/<id> fallback when watch page wraps or hides flashvars.
    m_kvs = _KVS_VIDEO_ID_PATH_RE.match(parsed_page.path or "")
    if m_kvs and parsed_page.netloc:
        _consider(f"{page_origin}/embed/{m_kvs.group(1)}", 1)

    scored.sort(key=lambda item: item[0], reverse=True)
    return [u for _, u in scored[: max(1, min(_MAX_IFRAME_CANDIDATES, int(max_candidates)))]]


def _extract_height_from_url_path(path_low: str) -> int:
    """Extract height strictly from explicit `<H>p` tokens or known leaf suffixes, never folder IDs/years/hashes."""
    m = _EXPLICIT_RES_P_RE.search(str(path_low or ""))
    if m:
        val = int(m.group(1))
        if 144 <= val <= 4320:
            return val
    leaf = str(path_low or "").rstrip("/").rsplit("/", 1)[-1]
    m2 = _LEAF_KNOWN_HEIGHT_RE.search(leaf)
    if m2:
        return int(m2.group(1))
    return 0


def _extract_height_from_label(label: str) -> int:
    text = str(label or "")
    m = _EXPLICIT_RES_P_RE.search(text)
    if m:
        val = int(m.group(1))
        if 144 <= val <= 4320:
            return val
    for m2 in re.finditer(r"(?<!\d)(\d{3,4})(?!\d)", text):
        val = int(m2.group(1))
        if 144 <= val <= 4320:
            return val
    return 0


def _safe_height_int(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return _extract_height_from_label(str(raw))
    return val if 144 <= val <= 4320 else 0


def _encode_iri_url(raw_url: str) -> str:
    """Percent-encode raw non-ASCII path/query characters (e.g., Arabic/CJK/Cyrillic filenames) safely."""
    text = str(raw_url or "")
    try:
        text.encode("ascii")
        return text
    except UnicodeEncodeError:
        pass
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return text
    host = parsed.hostname or ""
    netloc = parsed.netloc
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        try:
            idna_host = host.encode("idna").decode("ascii")
            netloc = netloc.replace(host, idna_host, 1)
        except (UnicodeError, ValueError):
            pass
    path = urllib.parse.quote(parsed.path, safe="/:@!$&'()*+,;=-._~%")
    query = urllib.parse.quote(parsed.query, safe="=&:@!$'()*+,;/-._~%?")
    return urllib.parse.urlunsplit((parsed.scheme, netloc, path, query, ""))


_BIDI_CONTROL_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_MPD_DRM_MARKER_RE = re.compile(
    r"(?:<(?:[A-Za-z0-9_.-]+:)?ContentProtection\b|"
    r"urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed|"
    r"urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95|"
    r"urn:uuid:94ce86fb-07ff-4f43-adb8-93d2fa968ca2|"
    r"urn:uuid:1077efec-c0b2-4d02-ace3-3c1e52e2fb4b|"
    r"urn:mpeg:dash:mp4protection|"
    r"\bcenc:default_kid\b|"
    r"<(?:[A-Za-z0-9_.-]+:)?(?:pssh|pro)\b|"
    r"\bskd://)",
    re.IGNORECASE,
)


def _clean_bidi_title(raw: Any) -> str:
    """Unescape HTML entities, strip Unicode BiDi/RTL control chars, and collapse whitespace."""
    cleaned = _BIDI_CONTROL_RE.sub("", html.unescape(str(raw or "")))
    return " ".join(cleaned.split()).strip()


def _parse_duration_any(raw: Any) -> float | None:
    """Parse ISO-8601 (`PT1H2M3.5S`), `HH:MM:SS` / `MM:SS`, or numeric seconds into bounded float."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if 0.0 < val <= 7 * 86400 else None
    text = str(raw).strip()
    if not text:
        return None
    m_iso = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", text, re.IGNORECASE)
    if m_iso and any(m_iso.groups()):
        val = int(m_iso.group(1) or 0) * 3600 + int(m_iso.group(2) or 0) * 60 + float(m_iso.group(3) or 0)
        return val if 0.0 < val <= 7 * 86400 else None
    m_hms = re.match(r"^(?:(\d{1,3}):)?(\d{1,2}):(\d{2})(?:\.\d+)?$", text)
    if m_hms:
        val = int(m_hms.group(1) or 0) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))
        return float(val) if 0 < val <= 7 * 86400 else None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if 0.0 < val <= 7 * 86400 else None


def _format_quality_sort_key(fmt: dict[str, Any], rank: int = 1) -> tuple[int, int, int, int, int]:
    """Ascending sort key (yt-dlp picks last): HD 1080p/720p > clear adaptive master > SD/unknown."""
    h = int(fmt.get("height") or 0)
    proto = str(fmt.get("protocol") or "")
    is_manifest = proto in ("m3u8_native", "http_dash_segments")
    path_low = urllib.parse.urlsplit(str(fmt.get("url") or "")).path.lower()
    is_master_hint = is_manifest and any(tok in path_low for tok in ("master", "playlist", "index", "manifest"))
    if h >= 720:
        bucket = 3
    elif is_manifest and h == 0:
        bucket = 2
    elif h > 0:
        bucket = 1
    else:
        bucket = 0
    return (bucket, h, 1 if is_master_hint else 0, rank, 0 if is_manifest else 1)


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_non_drm_mpd(
    mpd_xml: str,
    mpd_url: str,
) -> tuple[list[dict[str, Any]], float | None, bool, bool]:
    """Parse a public non-DRM MPEG-DASH `.mpd` manifest with pure stdlib.

    Returns `(direct_formats, duration_s, is_drm_blocked, has_segmented_non_drm)`.
    Rejects any manifest containing DTD/ENTITY declarations or `<ContentProtection`/DRM markers.
    """
    text = str(mpd_xml or "").strip()
    if not text or len(text.encode("utf-8", errors="ignore")) > MAX_MPD_BYTES:
        return [], None, False, False
    head_low = text[:2048].lower()
    if "<!doctype" in head_low or "<!entity" in head_low:
        return [], None, False, False
    if _MPD_DRM_MARKER_RE.search(text):
        return [], None, True, False
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return [], None, False, False
    if _xml_local(root.tag).lower() != "mpd":
        return [], None, False, False

    duration_s = _parse_duration_any(root.attrib.get("mediaPresentationDuration"))
    mpd_base = mpd_url
    for child in root:
        if _xml_local(child.tag) == "BaseURL" and (child.text or "").strip():
            mpd_base = urllib.parse.urljoin(mpd_url, child.text.strip())
            break

    direct_formats: list[dict[str, Any]] = []
    has_segmented = False
    seen_urls: set[str] = set()
    rep_count = 0

    _audio_codec_prefixes = (
        "mp4a", "opus", "vorbis", "flac", "ac-3", "ec-3", "mp3", "aac", "alac", "dts",
    )

    for period in root:
        if _xml_local(period.tag) != "Period":
            continue
        period_base = mpd_base
        period_has_seg = False
        for p_child in period:
            pln = _xml_local(p_child.tag)
            if pln == "BaseURL" and (p_child.text or "").strip():
                period_base = urllib.parse.urljoin(mpd_base, p_child.text.strip())
            elif pln in ("SegmentTemplate", "SegmentList"):
                period_has_seg = True
        for aset in period:
            if _xml_local(aset.tag) != "AdaptationSet":
                continue
            aset_base = period_base
            aset_has_seg = period_has_seg
            for a_child in aset:
                ln = _xml_local(a_child.tag)
                if ln == "BaseURL" and (a_child.text or "").strip():
                    aset_base = urllib.parse.urljoin(period_base, a_child.text.strip())
                elif ln in ("SegmentTemplate", "SegmentList"):
                    aset_has_seg = True
            aset_mime = str(aset.attrib.get("mimeType") or "").lower().split(";", 1)[0].strip()
            aset_ct = str(aset.attrib.get("contentType") or "").lower().strip()
            if aset_ct in ("text", "image", "metadata") or aset_mime.startswith(("text/", "image/")) or aset_mime in ("application/ttml+xml", "application/x-subrip"):
                continue
            for rep in aset:
                if _xml_local(rep.tag) != "Representation":
                    continue
                rep_count += 1
                if rep_count > 64:
                    break
                rep_base = ""
                rep_has_seg = aset_has_seg
                for r_child in rep:
                    rln = _xml_local(r_child.tag)
                    if rln == "BaseURL" and (r_child.text or "").strip():
                        rep_base = urllib.parse.urljoin(aset_base, r_child.text.strip())
                    elif rln in ("SegmentTemplate", "SegmentList"):
                        rep_has_seg = True
                if rep_has_seg or not rep_base:
                    has_segmented = True
                    continue
                cand_u = _encode_iri_url(rep_base)
                try:
                    cand_u, _ = _validate_public_http_url(cand_u)
                except PermissionError:
                    continue
                if cand_u in seen_urls or _is_ad_media_url(cand_u):
                    continue
                rep_mime = str(rep.attrib.get("mimeType") or aset_mime).lower().split(";", 1)[0].strip()
                rep_ct = str(rep.attrib.get("contentType") or aset_ct).lower().strip()
                if rep_ct in ("text", "image", "metadata") or rep_mime.startswith(("text/", "image/")) or rep_mime in ("application/ttml+xml", "application/x-subrip"):
                    continue
                codecs = str(rep.attrib.get("codecs") or aset.attrib.get("codecs") or "").strip()
                codec_parts = [c.strip().lower() for c in codecs.split(",") if c.strip()]
                codecs_all_audio = bool(codec_parts) and all(
                    c.startswith(_audio_codec_prefixes) for c in codec_parts
                )
                is_audio = rep_ct == "audio" or rep_mime.startswith("audio/") or codecs_all_audio
                seen_urls.add(cand_u)
                height = 0 if is_audio else _safe_height_int(rep.attrib.get("height"))
                width = 0 if is_audio else _safe_height_int(rep.attrib.get("width"))
                bw_raw = str(rep.attrib.get("bandwidth") or "").strip()
                tbr = (
                    round(int(bw_raw) / 1000.0, 2)
                    if bw_raw.isascii() and bw_raw.isdigit() and int(bw_raw) > 0
                    else None
                )
                rep_id = str(rep.attrib.get("id") or len(direct_formats))
                ext = _ext_from_name(cand_u, rep_mime, default="m4a" if is_audio else "mp4")
                fmt: dict[str, Any] = {
                    "url": cand_u,
                    "format_id": f"mpd-{rep_id}",
                    "ext": ext,
                }
                if height:
                    fmt["height"] = height
                if width:
                    fmt["width"] = width
                if tbr is not None:
                    fmt["tbr"] = tbr
                if codecs:
                    if is_audio:
                        fmt["acodec"] = codecs
                        fmt["vcodec"] = "none"
                    else:
                        fmt["vcodec"] = codecs
                elif is_audio:
                    fmt["vcodec"] = "none"
                direct_formats.append(fmt)

    direct_formats.sort(key=lambda f: _format_quality_sort_key(f, rank=2))
    return direct_formats, duration_s, False, has_segmented


def _fetch_and_parse_mpd_formats(
    ydl: Any,
    mpd_url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = GENERIC_FALLBACK_TIMEOUT_S,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Fetch a bounded non-DRM `.mpd` manifest with SSRF checks before and after redirects."""
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError

    try:
        clean_mpd, mpd_host = _validate_public_http_url(_encode_iri_url(mpd_url))
    except PermissionError:
        return [], False, False
    req_hdrs = {str(k): str(v) for k, v in (headers or {}).items() if k and v}
    eff_timeout = max(1.0, min(GENERIC_FALLBACK_TIMEOUT_S, float(timeout_s or GENERIC_FALLBACK_TIMEOUT_S)))
    resp = None
    try:
        req = Request(clean_mpd, headers=req_hdrs, extensions={"timeout": eff_timeout})
        resp = ydl.urlopen(req)
        final_mpd = str(getattr(resp, "url", None) or clean_mpd)
        final_mpd, mpd_fhost = _validate_public_http_url(final_mpd)
        resp_hdrs = {str(k).lower(): str(v) for k, v in dict(getattr(resp, "headers", None) or {}).items()}
        _check_js_wall("", mpd_fhost, headers=resp_hdrs)
        cl_raw = resp_hdrs.get("content-length", "").strip()
        if cl_raw.isdigit() and int(cl_raw) > MAX_MPD_BYTES:
            return [], False, False
        raw_bytes, exceeded = _read_bounded_response(resp, MAX_MPD_BYTES)
        if exceeded:
            return [], False, False
        mpd_text = _decode_html_bytes(raw_bytes, resp_hdrs.get("content-type", ""))
        _check_js_wall(mpd_text, mpd_fhost, headers=resp_hdrs)
    except (PermissionError, YdlHTTPError, ExtractorError, OSError, ValueError):
        return [], False, False
    finally:
        if resp is not None:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except (OSError, ValueError):
                    pass
    del mpd_host
    direct_formats, _, is_drm, has_seg = _parse_non_drm_mpd(mpd_text, final_mpd)
    return direct_formats, is_drm, has_seg


def _extract_html5_or_kvs_detail(
    page_html: str,
    page_url: str,
    *,
    _allow_srcdoc: bool = True,
) -> tuple[dict[str, Any], PermissionError | None, bool]:
    """Extract playable public media URLs, recording any SSRF block and preview-only hit."""
    parser = _Html5MediaParser()
    parser.feed(page_html)
    parser.close()

    unpacked_chunks = _unpack_dean_edwards_packed(page_html)
    scan_corpus = "\n".join([page_html, *unpacked_chunks]) if unpacked_chunks else page_html

    formats: list[dict[str, Any]] = []
    rank_by_url: dict[str, int] = {}
    seen_urls: set[str] = set()
    rejected_spa_urls: set[str] = set()
    for pu in parser.preview_urls:
        p_norm = _unescape_html_url(str(pu or "")).strip().replace(r"\/", "/")
        if p_norm and not p_norm.startswith(("data:", "blob:", "javascript:")):
            rejected_spa_urls.add(_encode_iri_url(urllib.parse.urljoin(page_url, p_norm)))
    blocked_ssrf: PermissionError | None = None
    saw_preview_media = False
    raw_title = (
        parser.og_title
        or " ".join("".join(parser.title_parts).split())
        or " ".join("".join(parser.h1_parts).split())
    )
    title = _clean_bidi_title(raw_title)
    thumb_raw = parser.og_thumb or parser.fallback_thumb
    thumb = ""
    if thumb_raw and not thumb_raw.lower().startswith(("data:", "blob:", "javascript:")):
        cand_thumb = _encode_iri_url(urllib.parse.urljoin(page_url, _unescape_html_url(thumb_raw).strip()))
        if cand_thumb.startswith(("http://", "https://")):
            thumb = cand_thumb
    duration: float | None = _parse_duration_any(parser.meta_duration)

    def _add(
        raw_url: str,
        *,
        label: str = "",
        mime: str = "",
        height: int = 0,
        source_rank: int = 2,
        hd_hint: bool = False,
    ) -> None:
        nonlocal blocked_ssrf, saw_preview_media
        u = _unescape_html_url(str(raw_url or "")).strip().replace(r"\/", "/")
        if not u or u.startswith(("data:", "blob:", "javascript:")):
            return
        if u.lower() in ("0", "1", "true", "false", "null", "none"):
            return
        full_u = _encode_iri_url(urllib.parse.urljoin(page_url, u))
        try:
            full_u, _ = _validate_public_http_url(full_u)
        except PermissionError as exc:
            if blocked_ssrf is None:
                blocked_ssrf = exc
            return
        if full_u in rejected_spa_urls or _is_ad_media_url(full_u):
            return
        # Never treat thumbnail hover loops, teasers, trailers, or preview clips as full video sources.
        if _is_preview_media_url(full_u):
            saw_preview_media = True
            return
        eff_rank = source_rank + (1 if hd_hint else 0)
        if full_u in seen_urls:
            if eff_rank > rank_by_url.get(full_u, -1):
                rank_by_url[full_u] = eff_rank
            # Upgrade missing height if a structured player config supplies an explicit label/size.
            cand_h = height or _extract_height_from_label(label)
            if cand_h:
                for existing_fmt in formats:
                    if existing_fmt.get("url") == full_u and not existing_fmt.get("height"):
                        existing_fmt["height"] = cand_h
                        if existing_fmt.get("protocol") == "m3u8_native":
                            existing_fmt["format_id"] = f"hls-{cand_h}"
                        elif existing_fmt.get("protocol") == "http_dash_segments":
                            existing_fmt["format_id"] = f"mpd-{cand_h}"
                        else:
                            existing_fmt["format_id"] = f"http-{cand_h}"
                        break
            return
        path_low = urllib.parse.urlsplit(full_u).path.lower()
        is_hls = path_low.endswith(".m3u8") or "mpegurl" in mime.lower()
        is_mpd = path_low.endswith(".mpd") or "dash+xml" in mime.lower()
        is_vid = is_hls or is_mpd or _is_video_name(full_u, mime) or "get_file" in path_low
        if not is_vid:
            return
        seen_urls.add(full_u)
        path_height = _extract_height_from_url_path(path_low)
        h = height or _extract_height_from_label(label) or path_height
        fmt: dict[str, Any] = {
            "url": full_u,
            "format_id": f"hls-{h}" if (is_hls and h) else "hls" if is_hls else f"mpd-{h}" if (is_mpd and h) else f"http-{h}" if h else f"http-{len(formats)}",
            "ext": "mp4" if (is_hls or is_mpd) else _ext_from_name(full_u, mime),
            "protocol": "m3u8_native" if is_hls else "http_dash_segments" if is_mpd else None,
        }
        if fmt["protocol"] is None:
            fmt.pop("protocol")
        if h:
            fmt["height"] = h
        formats.append(fmt)
        rank_by_url[full_u] = eff_rank

    def _scan_kvs_block(block_text: str, default_lc: str) -> None:
        m_blc = re.search(r"""license_code\\?['"]?\s*\]?\s*[:=]\s*\\?['"]([^'"\\]+)\\?['"]""", block_text)
        eff_lc = m_blc.group(1) if m_blc else default_lc
        for m in _KVS_VAR_RE.finditer(block_text):
            key, raw_val = m.group(1), m.group(2)
            norm_val = _unescape_html_url(raw_val).strip().replace(r"\/", "/").replace(r"\u0026", "&").replace(r"\u002F", "/")
            if not norm_val or norm_val.startswith(("function/1", "#")) or norm_val in ("0", "1"):
                continue
            decoded = decode_kvs_url(norm_val, eff_lc) if norm_val.startswith("function/0/") else norm_val
            text_m = re.search(rf"""(?<![A-Za-z0-9_]){re.escape(key)}_text['"]?\s*[:=]\s*['"]([^'"]+)['"]""", block_text)
            lbl = text_m.group(1) if text_m else ""
            if not lbl:
                m_kl = re.search(r"(?:_(\d{3,4}p)|_(4k))$", key, re.IGNORECASE)
                if m_kl:
                    lbl = "2160p" if m_kl.group(2) else m_kl.group(1)
            _add(decoded, label=lbl, source_rank=3)

    def _scan_player_config_chunk(chunk: str, *, skip_blocks: tuple[str, ...] = (), rank: int = 2) -> None:
        nonlocal saw_preview_media
        cleaned = _strip_js_named_blocks(chunk, skip_blocks) if skip_blocks else chunk
        # Direct `source: '...'` / `url: '...'` top-level keys inside Clappr / Artplayer / DPlayer configs.
        for am in _CMS_MEDIA_ASSIGN_RE.finditer(cleaned):
            k_low = am.group(1).lower()
            _add(
                am.group(2),
                source_rank=rank,
                hd_hint=k_low in _CMS_HIGH_RANK_KEYS,
            )
        for om in _PLAYER_SOURCE_OBJ_RE.finditer(cleaned):
            sub = om.group(0)
            if _PLAYER_AD_KEY_RE.search(sub):
                continue
            sub_low = sub.lower()
            if (
                not any(k in sub_low for k in ("file", "src", "url", "contenturl"))
                or not any(ext in sub_low for ext in (".mp4", ".m3u8", ".mpd", ".webm", "get_file"))
            ):
                continue
            um = _PLAYER_URL_FIELD_RE.search(sub)
            if not um:
                continue
            cand_u = um.group(1)
            fm_bytes = _PLAYER_FILESIZE_FIELD_RE.search(sub)
            if fm_bytes and is_decoy_media_size(
                fm_bytes.group(1),
                is_manifest=any(ext in cand_u.lower() for ext in (".m3u8", ".mpd")),
            ):
                saw_preview_media = True
                continue
            tm = _PLAYER_TYPE_FIELD_RE.search(sub)
            lm = _PLAYER_LABEL_FIELD_RE.search(sub)
            sm = _PLAYER_SIZE_FIELD_RE.search(sub)
            _add(
                cand_u,
                label=lm.group(1) if lm else "",
                mime=tm.group(1) if tm else "",
                height=_safe_height_int(sm.group(1)) if sm else 0,
                source_rank=rank,
            )
        for dm in re.finditer(
            r"""['"]?(?:source|url|file|src)['"]?\s*:\s*['"]((?:https?:(?://|\\\/\\\/)|//|/)[^'"\s<>]{4,1024}\.(?:mp4|m3u8|mpd|webm)(?:\?[^'"\s<>]*)?)['"]""",
            cleaned,
            re.IGNORECASE,
        ):
            _add(dm.group(1), source_rank=rank)

    # 1. KVS kt_player / kvs_player / flashvars blocks (ranked above JSON-LD/HTML5)
    m_lc = re.search(r"""license_code\\?['"]?\s*\]?\s*[:=]\s*\\?['"]([^'"\\]+)\\?['"]""", scan_corpus)
    license_code = m_lc.group(1) if m_lc else ""
    for bm in _KVS_BLOCK_INIT_RE.finditer(scan_corpus):
        block = _extract_balanced_obj(scan_corpus, bm.end() - 1)
        if block:
            _scan_kvs_block(block, license_code)
    _scan_kvs_block(scan_corpus, license_code)

    # 2. JSON-LD VideoObject (including nested @graph / mainEntity / video / hasPart / itemListElement)
    for node in _iter_json_ld_video_nodes(parser.json_ld_blocks):
        if node.get("contentUrl"):
            _add(str(node["contentUrl"]), source_rank=2)
        for media_key in ("encoding", "associatedMedia"):
            media_items = node.get(media_key)
            items = media_items if isinstance(media_items, list) else [media_items] if isinstance(media_items, dict) else []
            for item in items:
                if isinstance(item, dict) and item.get("contentUrl"):
                    _add(
                        str(item["contentUrl"]),
                        mime=str(item.get("encodingFormat") or ""),
                        height=_safe_height_int(item.get("height")),
                        source_rank=2,
                    )
        if node.get("embedUrl"):
            _add(str(node["embedUrl"]), source_rank=1)
        if not title and node.get("name"):
            title = _clean_bidi_title(node["name"])
        if not thumb:
            tn = node.get("thumbnailUrl")
            if isinstance(tn, str) and tn.startswith(("http://", "https://")):
                thumb = _encode_iri_url(tn)
            elif isinstance(tn, list):
                for t_item in tn:
                    if isinstance(t_item, str) and t_item.startswith(("http://", "https://")):
                        thumb = _encode_iri_url(t_item)
                        break
        if duration is None and node.get("duration") is not None:
            duration = _parse_duration_any(node.get("duration"))

    # 2b. HTML Microdata (`<meta itemprop="contentUrl">` / `<link itemprop="contentUrl">`)
    for md_vid in parser.microdata_videos:
        _add(md_vid, source_rank=2)
    if duration is None and parser.microdata_duration:
        duration = _parse_duration_any(parser.microdata_duration)

    # 3. HTML5 <video> / <video-js> / <source> (FluidPlayer data-fluid-hd, Video.js data-setup, Plyr/MediaElement options)
    for src in parser.sources:
        _add(
            src["url"],
            label=src["label"],
            mime=src["type"],
            source_rank=int(src.get("rank", 2)),
            hd_hint=bool(src.get("fluid_hd")),
        )
    for setup_json in parser.videojs_configs:
        try:
            cfg = json.loads(setup_json)
        except ValueError:
            continue
        if isinstance(cfg, dict) and isinstance(cfg.get("sources"), list):
            for s_item in cfg["sources"]:
                if isinstance(s_item, dict) and s_item.get("src"):
                    _add(
                        str(s_item["src"]),
                        label=str(s_item.get("label") or s_item.get("res") or ""),
                        mime=str(s_item.get("type") or ""),
                        height=_safe_height_int(s_item.get("height") or s_item.get("size")),
                        source_rank=2,
                    )
        elif isinstance(cfg, (dict, list)):
            raw_rejected: set[str] = set()
            m_items, _, _, _ = _walk_json_media_and_embeds(cfg, rejected_urls=raw_rejected)
            for ru in raw_rejected:
                rejected_spa_urls.add(urllib.parse.urljoin(page_url, _unescape_html_url(ru).strip().replace(r"\/", "/")))
            for mi in m_items:
                _add(
                    mi["url"],
                    label=mi["label"],
                    mime=mi["mime"],
                    height=mi["height"],
                    source_rank=mi["source_rank"],
                )

    # 3b. Modern SPA JSON-state (`__NEXT_DATA__`, `window.__NUXT__`, `window.__INITIAL_STATE__`)
    raw_spa_rejected: set[str] = set()
    spa_media, _, _, spa_raw_chunks, spa_meta = _collect_spa_state(
        page_html,
        parser,
        rejected_urls=raw_spa_rejected,
    )
    for ru in raw_spa_rejected:
        rejected_spa_urls.add(urllib.parse.urljoin(page_url, _unescape_html_url(ru).strip().replace(r"\/", "/")))
    if not title and spa_meta.get("title"):
        title = str(spa_meta["title"])
    for mi in spa_media:
        _add(
            mi["url"],
            label=mi["label"],
            mime=mi["mime"],
            height=mi["height"],
            source_rank=mi["source_rank"],
        )
    for raw_spa in spa_raw_chunks:
        _scan_player_config_chunk(raw_spa, skip_blocks=tuple(_SPA_SKIP_KEYS), rank=2)

    # 4. Bounded JWPlayer / FluidPlayer / Video.js / Clappr / DPlayer / Artplayer / Flowplayer / MediaElement / Plyr blocks
    for pat, skip_keys in (
        (_JW_SETUP_RE, ("advertising", "related", "tracks", "captions", "sharing")),
        (_FLUID_INIT_RE, ("vastOptions", "adList", "miniPlayer")),
        (_VIDEOJS_INIT_RE, ("ads", "ima", "vast")),
        (_CLAPPR_INIT_RE, ("plugins", "ads", "advertising", "vast")),
        (_DPLAYER_INIT_RE, ("danmaku", "subtitle", "highlight")),
        (_ARTPLAYER_INIT_RE, ("subtitle", "thumbnails", "highlight", "plugins")),
        (_FLOWPLAYER_INIT_RE, ("ima", "ads", "vast", "analytics")),
        (_MEJS_INIT_RE, ("ads", "vast", "features")),
        (_PLYR_INIT_RE, ("ads", "previewThumbnails", "tracks")),
        (_PLYR_SOURCE_RE, ("ads", "previewThumbnails", "tracks")),
    ):
        for bm in pat.finditer(scan_corpus):
            cfg_chunk = _extract_balanced_obj(scan_corpus, bm.end() - 1)
            if cfg_chunk:
                _scan_player_config_chunk(cfg_chunk, skip_blocks=skip_keys, rank=3)

    # 4b. Direct `hls.loadSource(...)` and `player.src(...)` calls
    for lm in _HLS_LOAD_SOURCE_RE.finditer(scan_corpus):
        _add(lm.group(1), source_rank=3)
    for sm in _PLAYER_SRC_CALL_RE.finditer(scan_corpus):
        _add(sm.group(1), source_rank=3)

    # 5. Structured CMS / JS source objects (AVS, MechBunny, WP-Script, SmartCJ, TubeAce, AdultScriptPro, XFS, Plyr, etc.)
    _scan_player_config_chunk(
        scan_corpus,
        skip_blocks=("vastOptions", "advertising", "adList", "related", "recommendations", "suggested"),
        rank=2,
    )

    # 6. Bounded base64, hex-escaped, and reverse-string obfuscated media URL literals (SSRF-validated inside _add)
    for b64_url in _extract_atob_media_urls(scan_corpus):
        _add(b64_url, source_rank=2)
    for hex_url in _extract_hex_media_urls(scan_corpus):
        _add(hex_url, source_rank=2)
    for rev_url in _extract_reversed_media_urls(scan_corpus):
        _add(rev_url, source_rank=2)

    # 7. og:video meta tags (ranked below direct <source> / JSON-LD / KVS flashvars / player configs)
    for ogv in parser.og_videos:
        _add(ogv, source_rank=0)

    # 8. Embedded direct .m3u8 / .mpd / .mp4 / .webm fallback regex (skip JS template fragments)
    for m in _DIRECT_MEDIA_LITERAL_RE.finditer(scan_corpus):
        cand = m.group(1)
        if "+" not in cand and "{" not in cand and not cand.lower().endswith((".jpg", ".png", ".webp")):
            _add(cand, source_rank=1)

    # 9. Non-recursive bounded `<iframe srcdoc="...">` fallback (WP-Script FluidPlayer/DPlayer wrappers)
    if _allow_srcdoc and parser.srcdoc_blocks and (not formats or max(rank_by_url.values(), default=0) <= 1):
        for sd_html in parser.srcdoc_blocks[:4]:
            sd_ext, sd_ssrf, sd_prev = _extract_html5_or_kvs_detail(sd_html, page_url, _allow_srcdoc=False)
            if sd_ssrf is not None and blocked_ssrf is None:
                blocked_ssrf = sd_ssrf
            if sd_prev:
                saw_preview_media = True
            for sfmt in sd_ext.get("formats") or ():
                if isinstance(sfmt, dict) and sfmt.get("url"):
                    _add(
                        str(sfmt["url"]),
                        height=int(sfmt.get("height") or 0),
                        source_rank=2,
                    )
            if not title and sd_ext.get("title"):
                title = str(sd_ext["title"])
            if not thumb and sd_ext.get("thumbnail"):
                thumb = str(sd_ext["thumbnail"])
            if duration is None and sd_ext.get("duration") is not None:
                duration = sd_ext["duration"]
            if formats:
                break

    formats.sort(
        key=lambda f: _format_quality_sort_key(
            f,
            rank_by_url.get(str(f.get("url") or ""), 1),
        )
    )
    return (
        {"title": _clean_bidi_title(title)[:200], "thumbnail": thumb, "duration": duration, "formats": formats},
        blocked_ssrf,
        (saw_preview_media or parser.saw_preview_tag) and not formats,
    )


def _extract_from_config_response(
    body_text: str,
    config_url: str,
    content_type_base: str,
) -> tuple[dict[str, Any], PermissionError | None, bool, list[str]]:
    """Extract media formats (and optional embed candidates) from a 1-hop same-origin JSON/text config body."""
    embed_cands: list[str] = []
    if content_type_base == "application/json" or body_text.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(body_text)
        except ValueError:
            payload = None
        if payload is not None:
            m_items, e_urls, _, meta = _walk_json_media_and_embeds(payload)
            embed_cands.extend(e_urls)
            formats: list[dict[str, Any]] = []
            seen: set[str] = set()
            blocked_ssrf: PermissionError | None = None
            saw_preview = False
            for mi in m_items:
                u = _unescape_html_url(str(mi["url"] or "")).strip().replace(r"\/", "/")
                full_u = _encode_iri_url(urllib.parse.urljoin(config_url, u))
                try:
                    full_u, _ = _validate_public_http_url(full_u)
                except PermissionError as exc:
                    if blocked_ssrf is None:
                        blocked_ssrf = exc
                    continue
                if _is_ad_media_url(full_u):
                    continue
                if _is_preview_media_url(full_u):
                    saw_preview = True
                    continue
                if full_u in seen:
                    continue
                path_low = urllib.parse.urlsplit(full_u).path.lower()
                mime = mi["mime"]
                is_hls = path_low.endswith(".m3u8") or "mpegurl" in mime.lower()
                is_mpd = path_low.endswith(".mpd") or "dash+xml" in mime.lower()
                if not (is_hls or is_mpd or _is_video_name(full_u, mime) or "get_file" in path_low):
                    continue
                seen.add(full_u)
                h = mi["height"] or _extract_height_from_label(mi["label"]) or _extract_height_from_url_path(path_low)
                fmt: dict[str, Any] = {
                    "url": full_u,
                    "format_id": f"hls-{h}" if (is_hls and h) else "hls" if is_hls else f"mpd-{h}" if (is_mpd and h) else f"http-{h}" if h else f"http-{len(formats)}",
                    "ext": "mp4" if (is_hls or is_mpd) else _ext_from_name(full_u, mime),
                    "protocol": "m3u8_native" if is_hls else "http_dash_segments" if is_mpd else None,
                }
                if fmt["protocol"] is None:
                    fmt.pop("protocol")
                if h:
                    fmt["height"] = h
                formats.append(fmt)
            formats.sort(key=lambda f: _format_quality_sort_key(f, rank=2))
            return (
                {"title": _clean_bidi_title(meta.get("title") or "")[:200], "thumbnail": "", "duration": None, "formats": formats},
                blocked_ssrf,
                saw_preview and not formats,
                embed_cands,
            )
    if content_type_base == "text/plain" and any(ext in body_text.lower() for ext in (".m3u8", ".mpd", ".mp4", ".webm")):
        bare_urls = re.findall(r"""https?://[^\s"'<>]{8,1024}""", body_text)[:16]
        text_for_parse = (
            body_text + "\n" + "\n".join(f'"{u}"' for u in bare_urls)
            if bare_urls
            else body_text
        )
        res, ssrf, prev = _extract_html5_or_kvs_detail(text_for_parse, config_url)
        return res, ssrf, prev, embed_cands
    return {"title": "", "thumbnail": "", "duration": None, "formats": []}, None, False, embed_cands


def _extract_html5_or_kvs_with_ssrf(page_html: str, page_url: str) -> tuple[dict[str, Any], PermissionError | None]:
    """Extract playable public media URLs and record any SSRF block for fallback-level error reporting."""
    result, blocked_ssrf, _ = _extract_html5_or_kvs_detail(page_html, page_url)
    return result, blocked_ssrf


def extract_html5_or_kvs_sources(page_html: str, page_url: str) -> dict[str, Any]:
    """Extract playable public media URLs from KVS flashvars, player configs, JSON-LD, or HTML5 tags."""
    result, _, _ = _extract_html5_or_kvs_detail(page_html, page_url)
    return result


def _expand_manifest_formats(
    ie: InfoExtractor,
    formats: list[dict[str, Any]],
    video_id: str,
    *,
    headers: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Expand non-DRM `.mpd` DASH manifests safely, rejecting any DRM-protected manifest outright."""
    expanded: list[dict[str, Any]] = []
    req_headers = dict(headers or {})
    ydl = getattr(ie, "_downloader", None)
    custom_mpd_mock = (
        "_extract_mpd_formats" in getattr(ie, "__dict__", {})
        or type(ie)._extract_mpd_formats is not InfoExtractor._extract_mpd_formats
    )
    can_stdlib_fetch = (
        not custom_mpd_mock
        and ydl is not None
        and callable(getattr(ydl, "urlopen", None))
    )
    for fmt in formats:
        src_url = str(fmt.get("url") or "")
        path_low = urllib.parse.urlsplit(src_url).path.lower()
        is_mpd = fmt.get("protocol") == "http_dash_segments" or path_low.endswith(".mpd")
        if is_mpd and src_url:
            if can_stdlib_fetch:
                direct_mpd_fmts, is_drm, has_seg = _fetch_and_parse_mpd_formats(
                    ydl,
                    src_url,
                    headers=req_headers,
                )
                if is_drm:
                    continue
                if direct_mpd_fmts:
                    for mfmt in direct_mpd_fmts:
                        if req_headers and not mfmt.get("http_headers"):
                            mfmt = {**mfmt, "http_headers": dict(req_headers)}
                        expanded.append(mfmt)
                    if not has_seg:
                        continue
            mpd_fmts = ie._extract_mpd_formats(
                src_url,
                video_id,
                mpd_id=str(fmt.get("format_id") or "dash"),
                fatal=False,
                headers=req_headers,
            ) or []
            for mfmt in mpd_fmts:
                if isinstance(mfmt, dict):
                    if req_headers and not mfmt.get("http_headers"):
                        mfmt = {**mfmt, "http_headers": dict(req_headers)}
                    expanded.append(mfmt)
            continue
        expanded.append(fmt)
    return expanded


# ---------------------------------------------------------------------------
# Tier 5: Pixeldrain (single /u/ + list/album /l/)
# ---------------------------------------------------------------------------


class PixeldrainIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "pixeldrain"
    _VALID_URL = r"https?://(?:www\.)?(?P<host>pixeldrain\.(?:com|net|dev))/u/(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower()
        file_id = mobj.group("id")
        ua = self._effective_ua()

        try:
            meta = self._download_json(
                f"https://{host}/api/file/{urllib.parse.quote(file_id, safe='')}/info",
                file_id,
                note="Fetching Pixeldrain file metadata",
                headers={"User-Agent": ua, "Referer": f"https://{host}/"},
            )
        except ExtractorError as exc:
            status = _http_status(exc)
            if status in (404, 410):
                raise ExtractorError("Pixeldrain file not found or expired", expected=True) from exc
            if status == 429:
                raise ExtractorError("Pixeldrain rate limit or quota exceeded (429)", expected=True) from exc
            raise ExtractorError(f"Pixeldrain metadata request failed: {_scrub(exc)}", expected=True) from exc

        if not isinstance(meta, dict) or meta.get("success") is False:
            raise ExtractorError("Pixeldrain file not found or unavailable", expected=True)

        name = str(meta.get("name") or file_id).strip()
        mime = str(meta.get("mime_type") or "").strip()
        if not _is_video_name(name, mime):
            raise ExtractorError("Pixeldrain link does not contain a video file", expected=True)

        dl_url = f"https://{host}/api/file/{urllib.parse.quote(file_id, safe='')}?download"
        info: dict[str, Any] = {
            "id": file_id,
            "title": name[:200],
            "ext": _ext_from_name(name, mime),
            "url": dl_url,
            "webpage_url": f"https://{host}/u/{file_id}",
            "http_headers": {"User-Agent": ua, "Referer": f"https://{host}/"},
        }
        size = meta.get("size")
        if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
            info["filesize"] = int(size)
        ts, ud = _parse_iso_timestamp(meta.get("date_upload"))
        if ts is not None:
            info["timestamp"] = ts
            info["upload_date"] = ud
        return info


class PixeldrainListIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "pixeldrain:list"
    _VALID_URL = r"https?://(?:www\.)?(?P<host>pixeldrain\.(?:com|net|dev))/l/(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower()
        list_id = mobj.group("id")
        ua = self._effective_ua()

        try:
            data = self._download_json(
                f"https://{host}/api/list/{urllib.parse.quote(list_id, safe='')}",
                list_id,
                note="Fetching Pixeldrain list metadata",
                headers={"User-Agent": ua, "Referer": f"https://{host}/"},
            )
        except ExtractorError as exc:
            status = _http_status(exc)
            if status in (404, 410):
                raise ExtractorError("Pixeldrain list not found or expired", expected=True) from exc
            if status == 429:
                raise ExtractorError("Pixeldrain rate limit or quota exceeded (429)", expected=True) from exc
            raise ExtractorError(f"Pixeldrain list request failed: {_scrub(exc)}", expected=True) from exc

        if not isinstance(data, dict) or data.get("success") is False:
            raise ExtractorError("Pixeldrain list not found or unavailable", expected=True)

        files = data.get("files") if isinstance(data.get("files"), list) else []
        playlist_end = self.get_param("playlistend")
        fetch_cap = (
            min(_PIXELDRAIN_MAX_ITEMS, max(1, int(playlist_end)))
            if isinstance(playlist_end, int) and playlist_end > 0
            else _PIXELDRAIN_MAX_ITEMS
        )
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for fobj in files:
            if not isinstance(fobj, dict):
                continue
            fid = str(fobj.get("id") or "").strip()
            name = str(fobj.get("name") or fid).strip()
            mime = str(fobj.get("mime_type") or "").strip()
            if not fid or fid in seen or not _is_video_name(name, mime):
                continue
            seen.add(fid)
            entry: dict[str, Any] = {
                "_type": "url",
                "id": fid,
                "url": f"https://{host}/u/{fid}",
                "title": name[:200],
                "ie_key": "Pixeldrain",
                "extractor": "Pixeldrain",
            }
            ts, ud = _parse_iso_timestamp(fobj.get("date_upload"))
            if ts is not None:
                entry["timestamp"] = ts
                entry["upload_date"] = ud
            entries.append(entry)
            if len(entries) >= fetch_cap:
                break

        if not entries:
            raise ExtractorError("No video files found in Pixeldrain list", expected=True)
        return self.playlist_result(
            entries,
            playlist_id=list_id,
            playlist_title=str(data.get("title") or list_id).strip()[:200],
        )


# ---------------------------------------------------------------------------
# Tier 5: Coomer & Kemono public v1 JSON API (post + paginated creator profile)
# ---------------------------------------------------------------------------


def _canonical_archive_host(host: str) -> tuple[str, str]:
    h = host.lower().removeprefix("www.")
    if any(h == d or h.endswith("." + d) for d in _COOMER_DOMAINS):
        return "coomer.st", "Coomer"
    return "kemono.cr", "Kemono"


def _archive_video_attachments(post: dict[str, Any], api_host: str) -> list[dict[str, str]]:
    """Return strictly video attachments (.mp4/.m4v/.mkv/.mov/.webm) from a Coomer/Kemono post."""
    out: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    raw_items: list[dict[str, Any]] = []
    main_file = post.get("file")
    if isinstance(main_file, dict) and main_file.get("path"):
        raw_items.append(main_file)
    atts = post.get("attachments")
    if isinstance(atts, list):
        for att in atts:
            if isinstance(att, dict) and att.get("path"):
                raw_items.append(att)

    for obj in raw_items:
        rel = str(obj.get("path") or "").strip()
        name = str(obj.get("name") or rel.rsplit("/", 1)[-1] or "video.mp4").strip()
        if not rel or rel in seen_paths:
            continue
        if not _is_video_name(name, allowed_exts=_COOMER_VIDEO_EXTS) and not _is_video_name(
            rel, allowed_exts=_COOMER_VIDEO_EXTS
        ):
            continue
        seen_paths.add(rel)
        server = str(obj.get("server") or f"https://{api_host}").strip().rstrip("/")
        if not server.lower().startswith(("http://", "https://")):
            server = f"https://{api_host}"
        if rel.lower().startswith(("http://", "https://")):
            media_url = rel
        elif rel.startswith("//"):
            continue
        elif rel.startswith("/data/"):
            media_url = f"{server}{rel}"
        elif rel.startswith("/"):
            media_url = f"{server}/data{rel}"
        else:
            media_url = f"{server}/data/{rel}"
        try:
            media_url, _ = _validate_public_http_url(media_url)
        except PermissionError:
            continue
        out.append({"url": media_url, "name": name[:200], "path": rel})
    return out


def _archive_item_id(
    service: str,
    user_id: str,
    post_id: str,
    *,
    att_idx: int | None = None,
    multi: bool = False,
) -> str:
    """Build collision-free Coomer/Kemono item ID namespaced by service and creator."""
    base = f"{service.strip().lower()}:{user_id.strip()}:{post_id.strip()}"
    if multi and att_idx is not None:
        return f"{base}_{att_idx}"
    return base


class CoomerKemonoPostIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "coomer_kemono:post"
    _VALID_URL = (
        r"https?://(?:www\.)?(?P<host>(?:coomer\.(?:st|su|party)|kemono\.(?:cr|su|party)))"
        r"/(?P<service>[A-Za-z0-9_-]+)/user/(?P<user>[^/?#]+)/post/(?P<id>[A-Za-z0-9_-]+)"
    )

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        api_host, ext_name = _canonical_archive_host(mobj.group("host"))
        service = mobj.group("service")
        user_id = mobj.group("user")
        post_id = mobj.group("id")
        ua = self._effective_ua()

        qparams = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query, keep_blank_values=False))
        idx_raw = qparams.get("att", "").strip()
        target_idx = int(idx_raw) if idx_raw.isascii() and idx_raw.isdigit() else None

        api_url = (
            f"https://{api_host}/api/v1/{urllib.parse.quote(service, safe='')}"
            f"/user/{urllib.parse.quote(user_id, safe='')}"
            f"/post/{urllib.parse.quote(post_id, safe='')}"
        )
        headers = {
            "User-Agent": ua,
            "Accept": "text/css",
            "Referer": f"https://{api_host}/",
        }
        try:
            payload = self._download_json(api_url, post_id, note=f"Fetching {ext_name} post", headers=headers)
        except ExtractorError as exc:
            status = _http_status(exc)
            if status in (404, 410):
                raise ExtractorError(f"{ext_name} post not found", expected=True) from exc
            if status == 429:
                raise ExtractorError(f"{ext_name} rate limited (429)", expected=True) from exc
            raise ExtractorError(f"{ext_name} API error: {_scrub(exc)}", expected=True) from exc

        post = payload.get("post") if isinstance(payload, dict) and isinstance(payload.get("post"), dict) else payload
        if not isinstance(post, dict):
            raise ExtractorError(f"{ext_name} returned empty post metadata", expected=True)

        videos = _archive_video_attachments(post, api_host)
        if not videos:
            raise ExtractorError(f"No video files found in {ext_name} post", expected=True)

        post_title = str(post.get("title") or post_id).strip()[:160]
        ts, ud = _parse_iso_timestamp(post.get("published") or post.get("added"))
        safe_user_seg = urllib.parse.quote(user_id, safe="%-._~")
        canonical_post_url = f"https://{api_host}/{service}/user/{safe_user_seg}/post/{post_id}"
        namespaced_post_id = _archive_item_id(service, user_id, post_id)

        def _build_item(att: dict[str, str], idx: int) -> dict[str, Any]:
            item_id = _archive_item_id(service, user_id, post_id, att_idx=idx, multi=len(videos) > 1)
            title = att["name"] if len(videos) > 1 else (post_title or att["name"])
            item_url = f"{canonical_post_url}?att={idx}" if len(videos) > 1 else canonical_post_url
            info: dict[str, Any] = {
                "id": item_id,
                "title": title[:200],
                "ext": _ext_from_name(att["name"]),
                "url": att["url"],
                "webpage_url": item_url,
                "uploader": user_id[:120],
                "extractor": ext_name,
                "http_headers": {"User-Agent": ua, "Referer": f"https://{api_host}/"},
            }
            if ts is not None:
                info["timestamp"] = ts
                info["upload_date"] = ud
            return info

        if target_idx is not None:
            if not 0 <= target_idx < len(videos):
                raise ExtractorError(f"Requested {ext_name} attachment not found", expected=True)
            return _build_item(videos[target_idx], target_idx)

        if len(videos) == 1:
            return _build_item(videos[0], 0)

        entries = [_build_item(att, idx) for idx, att in enumerate(videos)]
        return self.playlist_result(entries, playlist_id=namespaced_post_id, playlist_title=post_title, uploader=user_id)


class CoomerKemonoProfileIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "coomer_kemono:profile"
    _VALID_URL = (
        r"https?://(?:www\.)?(?P<host>(?:coomer\.(?:st|su|party)|kemono\.(?:cr|su|party)))"
        r"/(?P<service>[A-Za-z0-9_-]+)/user/(?P<id>[^/?#]+)/?(?:\?[^#]*)?(?:#.*)?$"
    )

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        api_host, ext_name = _canonical_archive_host(mobj.group("host"))
        service = mobj.group("service")
        user_id = mobj.group("id")
        ua = self._effective_ua()

        playlist_end = self.get_param("playlistend")
        fetch_cap = (
            min(_ARCHIVE_MAX_ITEMS, max(1, int(playlist_end)))
            if isinstance(playlist_end, int) and playlist_end > 0
            else _ARCHIVE_MAX_ITEMS
        )
        headers = {
            "User-Agent": ua,
            "Accept": "text/css",
            "Referer": f"https://{api_host}/",
        }
        entries: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_pages: set[tuple[str, ...]] = set()
        offset = 0

        for page_idx in range(_ARCHIVE_MAX_PAGES):
            if len(entries) >= fetch_cap:
                break
            base_api = (
                f"https://{api_host}/api/v1/{urllib.parse.quote(service, safe='')}"
                f"/user/{urllib.parse.quote(user_id, safe='')}/posts"
            )
            page_url = f"{base_api}?o={offset}" if offset else base_api
            try:
                posts = self._download_json(
                    page_url,
                    user_id,
                    note=f"Fetching {ext_name} profile page {page_idx + 1}",
                    headers=headers,
                )
            except ExtractorError as exc:
                status = _http_status(exc)
                if page_idx > 0 and status in (400, 404):
                    break
                if status in (404, 410):
                    raise ExtractorError(f"{ext_name} creator not found", expected=True) from exc
                if status == 429:
                    raise ExtractorError(f"{ext_name} rate limited (429)", expected=True) from exc
                raise ExtractorError(f"{ext_name} profile API error: {_scrub(exc)}", expected=True) from exc

            if not isinstance(posts, list) or not posts:
                break
            raw_sig = tuple(str(p.get("id") or "") for p in posts if isinstance(p, dict))
            if not raw_sig or raw_sig in seen_pages:
                break
            seen_pages.add(raw_sig)

            for post in posts:
                if not isinstance(post, dict):
                    continue
                pid = str(post.get("id") or "").strip()
                if not pid:
                    continue
                videos = _archive_video_attachments(post, api_host)
                if not videos:
                    continue
                post_title = str(post.get("title") or pid).strip()[:160]
                ts, ud = _parse_iso_timestamp(post.get("published") or post.get("added"))
                safe_user_seg = urllib.parse.quote(user_id, safe="%-._~")
                canon_post = f"https://{api_host}/{service}/user/{safe_user_seg}/post/{pid}"
                for idx, att in enumerate(videos):
                    eid = _archive_item_id(service, user_id, pid, att_idx=idx, multi=len(videos) > 1)
                    if eid in seen_ids:
                        continue
                    seen_ids.add(eid)
                    item_url = f"{canon_post}?att={idx}" if len(videos) > 1 else canon_post
                    entry: dict[str, Any] = {
                        "_type": "url",
                        "id": eid,
                        "url": item_url,
                        "title": (att["name"] if len(videos) > 1 else post_title or att["name"])[:200],
                        "ie_key": CoomerKemonoPostIE.ie_key(),
                        "extractor": ext_name,
                        "uploader": user_id[:120],
                    }
                    if ts is not None:
                        entry["timestamp"] = ts
                        entry["upload_date"] = ud
                    entries.append(entry)
                    if len(entries) >= fetch_cap:
                        break
                if len(entries) >= fetch_cap:
                    break

            offset += len(posts)
            if len(posts) < _ARCHIVE_PAGE_SIZE:
                break

        if not entries:
            raise ExtractorError(f"No video posts found on {ext_name} profile", expected=True)
        return self.playlist_result(
            entries,
            playlist_id=f"{service}/{user_id}",
            playlist_title=f"{user_id} ({service})",
            uploader=user_id,
        )


# ---------------------------------------------------------------------------
# Tier 5: MediaFire direct public file page resolver
# ---------------------------------------------------------------------------


class MediaFireIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "mediafire"
    _VALID_URL = (
        r"https?://(?:www\.)?mediafire\.com/"
        r"(?:file(?:_premium)?/(?P<id>[A-Za-z0-9]+)(?:/[^/?#]+)?|\?(?P<qid>[A-Za-z0-9]+))"
    )

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        file_id = mobj.group("id") or mobj.group("qid")
        ua = self._effective_ua()
        try:
            page_html = self._download_webpage(
                url,
                file_id,
                note="Downloading MediaFire page",
                headers={"User-Agent": ua, "Referer": "https://www.mediafire.com/"},
            )
        except ExtractorError as exc:
            status = _http_status(exc)
            if status == 403:
                raise ExtractorError(
                    "MediaFire is protected by a Cloudflare/JS challenge (public non-JS links only)",
                    expected=True,
                ) from exc
            if status in (404, 410):
                raise ExtractorError("MediaFire file not found or removed", expected=True) from exc
            raise

        _check_js_wall(page_html, "MediaFire")
        m_dl = re.search(
            r"""href=['"](https?://download\d*\.mediafire\.com/[^'"]+)['"]""",
            page_html,
            re.IGNORECASE,
        ) or re.search(
            r"""aria-label=['"]Download file['"][^>]*href=['"](https?://[^'"]+)['"]""",
            page_html,
            re.IGNORECASE,
        ) or re.search(
            r"""id=['"]downloadButton['"][^>]*href=['"](https?://[^'"]+)['"]""",
            page_html,
            re.IGNORECASE,
        )
        if not m_dl:
            raise ExtractorError("Could not locate public download link on MediaFire page", expected=True)

        dl_url = _unescape_html_url(m_dl.group(1)).strip()
        dl_url, _ = _validate_public_http_url(dl_url)
        raw_title = self._html_search_regex(
            (r"""<div[^>]+class=['"][^'"]*dl-btn-label[^'"]*['"][^>]*title=['"]([^'"]+)['"]""", r"<title[^>]*>(.*?)</title>"),
            page_html,
            "title",
            default=urllib.parse.unquote(urllib.parse.urlsplit(dl_url).path.rsplit("/", 1)[-1] or file_id),
        )
        title = html.unescape(str(raw_title or file_id)).strip()
        if not _is_video_name(title) and not _is_video_name(dl_url):
            raise ExtractorError("MediaFire link does not contain a video file", expected=True)

        return {
            "id": file_id,
            "title": title[:200],
            "ext": _ext_from_name(dl_url if "." in dl_url.rsplit("/", 1)[-1] else title),
            "url": dl_url,
            "webpage_url": f"https://www.mediafire.com/file/{file_id}/file",
            "http_headers": {"User-Agent": ua, "Referer": "https://www.mediafire.com/"},
        }


# ---------------------------------------------------------------------------
# Tier 5: Generic Chibisafe / Lolisafe album engine
# ---------------------------------------------------------------------------


class _ChibisafeAlbumParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.title_parts: list[str] = []
        self._in_title = False
        self._in_script = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        ad = {k.lower(): (v or "").strip() for k, v in attrs}
        if tag_l in ("script", "style"):
            self._in_script += 1
            return
        if self._in_script:
            return
        if tag_l == "title":
            self._in_title = True
        elif tag_l == "a" and ad.get("href"):
            self.links.append((ad["href"], ad.get("title") or ad.get("download") or ""))
        elif tag_l in ("video", "source") and ad.get("src"):
            self.links.append((ad["src"], ad.get("title") or ""))

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in ("script", "style") and self._in_script > 0:
            self._in_script -= 1
        elif tag_l == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and not self._in_script:
            self.title_parts.append(data)


class ChibisafeAlbumIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "chibisafe:album"
    _CHIBISAFE_RE = "|".join(re.escape(d) for d in _CHIBISAFE_DOMAINS)
    _VALID_URL = rf"https?://(?:www\.)?(?P<host>{_CHIBISAFE_RE})/a/(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _parse_api_album(self, payload: dict[str, Any], host: str, album_id: str) -> dict[str, Any] | None:
        album = payload.get("album") if isinstance(payload.get("album"), dict) else payload
        files = album.get("files") if isinstance(album, dict) and isinstance(album.get("files"), list) else None
        if not files:
            return None
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for fobj in files:
            if not isinstance(fobj, dict):
                continue
            raw_u = fobj.get("url")
            raw_u = raw_u.strip() if isinstance(raw_u, str) else ""
            name = str(fobj.get("original") or fobj.get("name") or raw_u.rsplit("/", 1)[-1] or "").strip()
            mime = str(fobj.get("type") or fobj.get("mimetype") or "").strip()
            name_path = urllib.parse.urlsplit(name).path.lower().strip()
            name_non_video = "." in name_path and ("." + name_path.rsplit(".", 1)[-1]) in _NON_VIDEO_EXTS
            if not raw_u or name_non_video or not (_is_video_name(name, mime) or _is_video_name(raw_u, mime)):
                continue
            full_u = urllib.parse.urljoin(f"https://{host}/", raw_u)
            if not full_u.lower().startswith(("http://", "https://")) or full_u in seen:
                continue
            try:
                full_u, _ = _validate_public_http_url(full_u)
            except PermissionError:
                continue
            seen.add(full_u)
            fid = str(fobj.get("uuid") or fobj.get("id") or f"{album_id}_{len(entries)}")
            entries.append(
                {
                    "id": fid,
                    "title": (name or fid)[:200],
                    "ext": _ext_from_name(raw_u if "." in raw_u.rsplit("/", 1)[-1] else name, mime),
                    "url": full_u,
                    "webpage_url": full_u,
                    "http_headers": {"Referer": f"https://{host}/"},
                }
            )
        if not entries:
            return None
        return self.playlist_result(entries, playlist_id=album_id, playlist_title=str(album.get("name") or album_id)[:200])

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower()
        album_id = mobj.group("id")
        ua = self._effective_ua()
        headers = {"User-Agent": ua, "Referer": f"https://{host}/"}

        # 1. Try Chibisafe v5 public JSON API first.
        api_data = self._download_json(
            f"https://{host}/api/album/{urllib.parse.quote(album_id, safe='')}",
            album_id,
            note="Fetching Chibisafe album API",
            headers=headers,
            fatal=False,
        )
        if isinstance(api_data, dict):
            parsed = self._parse_api_album(api_data, host, album_id)
            if parsed is not None:
                return parsed

        # 2. Fall back to Lolisafe/Chibisafe HTML album parsing.
        page_html = self._download_webpage(
            f"https://{host}/a/{album_id}",
            album_id,
            note="Downloading Chibisafe album page",
            headers=headers,
        )
        _check_js_wall(page_html, host)
        parser = _ChibisafeAlbumParser()
        parser.feed(page_html)
        parser.close()

        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for href, title in parser.links:
            full_u = urllib.parse.urljoin(f"https://{host}/", href)
            if not full_u.lower().startswith(("http://", "https://")) or full_u in seen:
                continue
            if not _is_video_name(full_u):
                continue
            try:
                full_u, _ = _validate_public_http_url(full_u)
            except PermissionError:
                continue
            if full_u in seen:
                continue
            seen.add(full_u)
            leaf = urllib.parse.unquote(urllib.parse.urlsplit(full_u).path.rsplit("/", 1)[-1] or album_id)
            entries.append(
                {
                    "id": f"{album_id}_{len(entries)}",
                    "title": (title or leaf)[:200],
                    "ext": _ext_from_name(full_u),
                    "url": full_u,
                    "webpage_url": full_u,
                    "http_headers": {"Referer": f"https://{host}/"},
                }
            )
        if not entries:
            raise ExtractorError("No video files found in Chibisafe/Lolisafe album", expected=True)
        album_title = " ".join("".join(parser.title_parts).split()).strip() or album_id
        return self.playlist_result(entries, playlist_id=album_id, playlist_title=album_title[:200])


# ---------------------------------------------------------------------------
# Tier 5: Audited clean public video-host embeds (Sendvid, Turbo.cr)
# ---------------------------------------------------------------------------


class SendvidIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "sendvid"
    _VALID_URL = r"https?://(?:www\.)?sendvid\.com/(?:embed/)?(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        vid = self._match_id(url)
        ua = self._effective_ua()
        page_url = f"https://sendvid.com/{vid}"
        headers = {"User-Agent": ua, "Referer": "https://sendvid.com/"}
        page_html = self._download_webpage(
            page_url,
            vid,
            note="Downloading Sendvid page",
            headers=headers,
        )
        _check_js_wall(page_html, "Sendvid")
        extracted = extract_html5_or_kvs_sources(page_html, page_url)
        wrapper_re = re.compile(
            rf"^https?://(?:www\.)?sendvid\.com/{re.escape(vid)}\.mp4(?:\?.*)?$",
            re.IGNORECASE,
        )
        formats = [
            fmt
            for fmt in _expand_manifest_formats(self, extracted["formats"], vid, headers=headers)
            if not wrapper_re.match(str(fmt.get("url") or ""))
        ]
        m_src = re.search(r"""var\s+video_source\s*=\s*['"]([^'"]+)['"]""", page_html)
        if m_src:
            vs_url = urllib.parse.urljoin(page_url, _unescape_html_url(m_src.group(1).strip()))
            if vs_url.lower().startswith(("http://", "https://")) and not wrapper_re.match(vs_url):
                matching = [f for f in formats if f.get("url") == vs_url]
                if matching:
                    # Keep the existing format metadata (e.g. height) at highest last-wins position if height ties.
                    fmt_obj = matching[0]
                    formats = [f for f in formats if f is not fmt_obj]
                    formats.append(fmt_obj)
                    formats.sort(key=lambda f: int(f.get("height") or 0))
                else:
                    formats.append(
                        {"url": vs_url, "format_id": "video-source", "ext": "mp4"}
                    )
                    formats.sort(key=lambda f: int(f.get("height") or 0))
        if not formats:
            raise ExtractorError("Could not find public video stream on Sendvid", expected=True)
        return {
            "id": vid,
            "title": extracted["title"] or vid,
            "formats": formats,
            "thumbnail": extracted["thumbnail"] or None,
            "duration": extracted["duration"],
            "webpage_url": page_url,
            "http_headers": headers,
        }


class TurboCrIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "turbo:cr"
    _VALID_URL = r"https?://(?:www\.)?turbo\.cr/(?:v|embed)/(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        vid = self._match_id(url)
        ua = self._effective_ua()
        page_url = f"https://turbo.cr/v/{vid}"
        headers = {"User-Agent": ua, "Referer": "https://turbo.cr/"}
        page_html = self._download_webpage(
            page_url,
            vid,
            note="Downloading turbo.cr page",
            headers=headers,
        )
        _check_js_wall(page_html, "turbo.cr")
        extracted = extract_html5_or_kvs_sources(page_html, page_url)
        formats = _expand_manifest_formats(self, extracted["formats"], vid, headers=headers)
        if not formats:
            raise ExtractorError("Could not find public video stream on turbo.cr", expected=True)
        return {
            "id": vid,
            "title": extracted["title"] or vid,
            "formats": formats,
            "thumbnail": extracted["thumbnail"] or None,
            "duration": extracted["duration"],
            "webpage_url": page_url,
            "http_headers": headers,
        }


# ---------------------------------------------------------------------------
# Tier 2/3: KVS (kt_player) + HTML5 + JSON-LD fallback adapter
# ---------------------------------------------------------------------------


_KVS_FALLBACK_DOMAINS_SET: frozenset[str] = frozenset(_KVS_FALLBACK_DOMAINS)


def _match_kvs_fallback_host(url: str) -> str | None:
    """Return matching apex host from `_KVS_FALLBACK_DOMAINS_SET` in O(labels), or None."""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return None
    if not parsed.path or parsed.path == "/":
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    if host in _KVS_FALLBACK_DOMAINS_SET:
        return host
    dot = host.find(".")
    while dot != -1:
        suffix = host[dot + 1 :]
        if suffix in _KVS_FALLBACK_DOMAINS_SET:
            return suffix
        dot = host.find(".", dot + 1)
    return None


class KvsHtml5AdapterIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "kvs:html5"
    _VALID_URL = r"https?://(?:[A-Za-z0-9.-]+\.)?(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/(?P<path>.+)"

    @classmethod
    def suitable(cls, url: str) -> bool:
        return _match_kvs_fallback_host(url) is not None

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        host = _match_kvs_fallback_host(url)
        if host is None:
            mobj = self._match_valid_url(url)
            host = mobj.group("host").lower()
        ua = self._effective_ua()
        omit_referer = any(host == d or host.endswith("." + d) for d in _NO_REFERER_DOMAINS)
        origin = f"https://{host}"
        headers = {"User-Agent": ua} if omit_referer else {"User-Agent": ua, "Referer": f"{origin}/"}
        resp_hdrs: dict[str, Any] = {}
        final_url = url
        handle_fn = getattr(self, "_download_webpage_handle", None)
        if (
            callable(handle_fn)
            and "_download_webpage" not in self.__dict__
            and type(self)._download_webpage is InfoExtractor._download_webpage
        ):
            page_html, urlh = handle_fn(url, url.rsplit("/", 1)[-1] or host, note=f"Downloading {host} page", headers=headers)
            if urlh is not None:
                resp_hdrs = dict(getattr(urlh, "headers", None) or {})
                final_url = str(getattr(urlh, "url", None) or url)
        else:
            page_html = self._download_webpage(url, url.rsplit("/", 1)[-1] or host, note=f"Downloading {host} page", headers=headers)
        _check_js_wall(page_html, host, headers=resp_hdrs)
        f_parsed = urllib.parse.urlsplit(final_url)
        f_host = (f_parsed.hostname or "").strip().lower().rstrip(".")
        if f_host and any(f_host == d or f_host.endswith("." + d) for d in _NO_REFERER_DOMAINS):
            omit_referer = True
        if not omit_referer and f_parsed.netloc:
            final_origin = f"{(f_parsed.scheme or 'https').lower()}://{f_parsed.netloc}"
            media_headers = {"User-Agent": ua, "Referer": f"{final_origin}/"}
        else:
            media_headers = {"User-Agent": ua} if omit_referer else dict(headers)
        extracted, blocked_ssrf, saw_preview_only = _extract_html5_or_kvs_detail(page_html, final_url)
        embed_title = extracted["title"]
        embed_thumb = extracted["thumbnail"]
        embed_dur = extracted["duration"]
        if not extracted["formats"] and blocked_ssrf is None:
            # Bounded 1-hop same-origin JSON/AJAX player-config resolution (max 1 request).
            cfg_hdrs_req = (
                {"User-Agent": ua, "Accept": "application/json, text/plain"}
                if omit_referer
                else {"User-Agent": ua, "Referer": final_url, "Accept": "application/json, text/plain"}
            )
            for cfg_url in extract_player_config_endpoints(page_html, final_url, max_endpoints=1):
                try:
                    cfg_url, cfg_host = _validate_public_http_url(cfg_url)
                except PermissionError:
                    break
                if not _is_same_origin(final_url, cfg_url):
                    break
                try:
                    use_handle = (
                        callable(handle_fn)
                        and "_download_webpage" not in self.__dict__
                        and type(self)._download_webpage is InfoExtractor._download_webpage
                    )
                    if use_handle:
                        cfg_body, cfg_urlh = handle_fn(
                            cfg_url,
                            cfg_url.rsplit("/", 1)[-1] or cfg_host,
                            note=f"Fetching player config on {cfg_host}",
                            headers=cfg_hdrs_req,
                            fatal=False,
                        )
                        cfg_hdrs = {str(k).lower(): str(v) for k, v in dict(getattr(cfg_urlh, "headers", None) or {}).items()} if cfg_urlh is not None else {}
                        cfg_final = str(getattr(cfg_urlh, "url", None) or cfg_url)
                    else:
                        cfg_body = self._download_webpage(
                            cfg_url,
                            cfg_url.rsplit("/", 1)[-1] or cfg_host,
                            note=f"Fetching player config on {cfg_host}",
                            headers=cfg_hdrs_req,
                            fatal=False,
                        )
                        cfg_hdrs = {}
                        cfg_final = cfg_url
                except (ExtractorError, OSError, ValueError):
                    break
                if not cfg_body or len(cfg_body.encode("utf-8", errors="ignore")) > MAX_CONFIG_JSON_BYTES:
                    break
                try:
                    cfg_final, cfg_fhost = _validate_public_http_url(cfg_final)
                except PermissionError as exc:
                    if blocked_ssrf is None:
                        blocked_ssrf = exc
                    break
                if not _is_same_origin(final_url, cfg_final):
                    break
                cfg_ctype_base = cfg_hdrs.get("content-type", "").lower().split(";", 1)[0].strip()
                if use_handle and cfg_ctype_base not in _ALLOWED_CONFIG_CONTENT_TYPES:
                    break
                if not use_handle and cfg_ctype_base and cfg_ctype_base not in _ALLOWED_CONFIG_CONTENT_TYPES:
                    break
                try:
                    _check_js_wall(cfg_body, cfg_fhost, headers=cfg_hdrs)
                except ExtractorError:
                    break
                c_ext, c_ssrf, c_prev, _ = _extract_from_config_response(cfg_body, cfg_final, cfg_ctype_base or "application/json")
                if c_ext["formats"]:
                    extracted = {
                        "title": embed_title or c_ext["title"],
                        "thumbnail": embed_thumb or c_ext["thumbnail"],
                        "duration": embed_dur if embed_dur is not None else c_ext["duration"],
                        "formats": c_ext["formats"],
                    }
                    break
                if c_ssrf is not None and blocked_ssrf is None:
                    blocked_ssrf = c_ssrf
                if c_prev:
                    saw_preview_only = True
                break
        if not extracted["formats"] and blocked_ssrf is None:
            # Bounded 1-hop SSRF-guarded iframe / KVS /embed/<id> fallback (never recursive).
            embed_hdrs = {"User-Agent": ua} if omit_referer else {"User-Agent": ua, "Referer": final_url}
            for cand_url in extract_embed_iframe_candidates(page_html, final_url, max_candidates=2):
                try:
                    c_url, c_host = _validate_public_http_url(cand_url)
                except PermissionError:
                    continue
                try:
                    if (
                        callable(handle_fn)
                        and "_download_webpage" not in self.__dict__
                        and type(self)._download_webpage is InfoExtractor._download_webpage
                    ):
                        e_html, e_urlh = handle_fn(
                            c_url,
                            c_url.rsplit("/", 1)[-1] or c_host,
                            note=f"Downloading embed on {c_host}",
                            headers=embed_hdrs,
                            fatal=False,
                        )
                        e_hdrs = dict(getattr(e_urlh, "headers", None) or {}) if e_urlh is not None else {}
                        e_final = str(getattr(e_urlh, "url", None) or c_url)
                    else:
                        e_html = self._download_webpage(
                            c_url,
                            c_url.rsplit("/", 1)[-1] or c_host,
                            note=f"Downloading embed on {c_host}",
                            headers=embed_hdrs,
                            fatal=False,
                        )
                        e_hdrs = {}
                        e_final = c_url
                except (ExtractorError, OSError, ValueError):
                    continue
                if not e_html:
                    continue
                try:
                    e_final, e_host = _validate_public_http_url(e_final)
                except PermissionError as exc:
                    if blocked_ssrf is None:
                        blocked_ssrf = exc
                    continue
                try:
                    _check_js_wall(e_html, e_host, headers=e_hdrs)
                except ExtractorError:
                    continue
                e_ext, e_ssrf, e_prev = _extract_html5_or_kvs_detail(e_html, e_final)
                if e_ext["formats"]:
                    extracted = {
                        "title": embed_title or e_ext["title"],
                        "thumbnail": embed_thumb or e_ext["thumbnail"],
                        "duration": embed_dur if embed_dur is not None else e_ext["duration"],
                        "formats": e_ext["formats"],
                    }
                    if not omit_referer:
                        ep = urllib.parse.urlsplit(e_final)
                        e_orig = f"{(ep.scheme or 'https').lower()}://{ep.netloc}" if ep.netloc else ""
                        if e_orig:
                            media_headers = {"User-Agent": ua, "Referer": f"{e_orig}/"}
                    break
                if e_ssrf is not None and blocked_ssrf is None:
                    blocked_ssrf = e_ssrf
                if e_prev:
                    saw_preview_only = True
        if not extracted["formats"]:
            if blocked_ssrf is not None:
                raise blocked_ssrf
            _check_login_or_paywall(page_html, host, saw_preview_only=saw_preview_only)
            raise ExtractorError(f"No playable public video source found on {host}", expected=True)
        path_slug = f_parsed.path.strip("/").replace("/", "_")[:80] or host
        formats = _expand_manifest_formats(self, extracted["formats"], path_slug, headers=media_headers)
        if not formats:
            raise ExtractorError(f"No playable public video source found on {host}", expected=True)
        return {
            "id": path_slug,
            "title": extracted["title"] or path_slug,
            "formats": formats,
            "thumbnail": extracted["thumbnail"] or None,
            "duration": extracted["duration"],
            "webpage_url": final_url,
            "http_headers": media_headers,
        }


_NON_FALLBACK_ERROR_MARKERS = (
    "destination blocked",
    "private, loopback",
    "ssrf",
    "live stream",
    "intake limits",
    "disk headroom",
    "no space left",
    "js challenge",
    "cloudflare",
    "bunnyshield",
    "cdn-challenge",
    "shield-challenge",
    "just a moment",
    "sign in",
    "login",
    "log in",
    "cookies",
    "cookie required",
    "private video",
    "password-protected",
    "account required",
    "members only",
    "paywall",
    "drm",
    "widevine",
    "not available in your country",
    "not available in your region",
    "blocked in your country",
    "blocked in your region",
    "restricted in your country",
    "restricted in your region",
    "region-locked",
    "region locked",
    "region block",
    "too many requests",
    "not found",
    "removed",
    "deleted",
)
_NON_FALLBACK_STATUS_RE = re.compile(
    r"\b(?:http\s+error\s+|http\s+|status\s+)?(?:404|410|429)\b",
    re.IGNORECASE,
)
_NON_FALLBACK_GEO_RE = re.compile(
    r"\bgeo[-_ ]?(?:block|restrict|lock|fenc|location)",
    re.IGNORECASE,
)
_FALLBACK_ELIGIBLE_MARKERS = (
    "unsupported url",
    "no video formats found",
    "no formats found",
    "unable to extract flashvars",
    "unable to extract video",
    "unable to extract short video id",
    "no playable videos found",
)


def _validate_public_http_url(url: str) -> tuple[str, str]:
    """Validate that `url` is a public HTTP(S) URL with no embedded creds or local/private IP literals."""
    text = str(url or "").strip()
    if not text:
        raise PermissionError("Destination blocked: empty URL")
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise PermissionError("Destination blocked: malformed URL") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise PermissionError("Destination blocked: unsupported scheme")
    if parsed.username or parsed.password:
        raise PermissionError("Destination blocked: embedded credentials not allowed")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise PermissionError("Destination blocked: missing hostname")
    if host in _FORBIDDEN_HOSTNAMES or any(host.endswith(sfx) for sfx in _FORBIDDEN_HOST_SUFFIXES):
        raise PermissionError("Destination blocked: internal or local hostname")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        check_ip = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
        if (
            not check_ip.is_global
            or check_ip.is_private
            or check_ip.is_loopback
            or check_ip.is_link_local
            or check_ip.is_multicast
            or check_ip.is_reserved
            or check_ip.is_unspecified
        ):
            raise PermissionError("Destination blocked: private, loopback, or reserved IP")
    return text, host


_FALLBACK_YTDLP_PREFIX_RE = re.compile(
    r"^\s*(?:error:\s*)?\[[a-z0-9:._-]{1,48}\]\s+(?:[^\s:][^:]{0,160}:\s+)?",
    re.IGNORECASE,
)


def is_generic_fallback_eligible(exc_or_msg: Any) -> bool:
    """Return True only when built-in extractors and GenericIE failed due to missing format extraction."""
    if isinstance(exc_or_msg, PermissionError):
        return False
    exc_type = type(exc_or_msg).__name__
    cleaned = _FALLBACK_YTDLP_PREFIX_RE.sub("", str(exc_or_msg or ""), count=1)
    low = re.sub(r"https?://\S+", " ", cleaned).lower()
    if any(marker in low for marker in _NON_FALLBACK_ERROR_MARKERS):
        return False
    if _NON_FALLBACK_STATUS_RE.search(low) or _NON_FALLBACK_GEO_RE.search(low):
        return False
    if exc_type == "UnsupportedError":
        return True
    return any(marker in low for marker in _FALLBACK_ELIGIBLE_MARKERS)


def _read_bounded_response(resp: Any, max_bytes: int) -> tuple[bytes, bool]:
    """Read up to `max_bytes` from `resp`, returning `(data, exceeded_cap)` without unbounded buffering."""
    chunks: list[bytes] = []
    total = 0
    while True:
        want = min(_GENERIC_READ_CHUNK_BYTES, max_bytes - total + 1)
        chunk = resp.read(want)
        if not chunk:
            return b"".join(chunks), False
        total += len(chunk)
        if total > max_bytes:
            return b"", True
        chunks.append(chunk)


def _decode_html_bytes(data: bytes, content_type: str) -> str:
    m = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", content_type or "", re.IGNORECASE)
    if m:
        charset = m.group(1).strip()
        try:
            return data.decode(charset, errors="replace")
        except LookupError:
            pass
    head = data[:2048]
    mm = re.search(rb"""<meta[^>]{0,120}\bcharset\s*=\s*["']?([A-Za-z0-9._-]{2,32})""", head, re.IGNORECASE)
    if mm:
        charset = mm.group(1).decode("ascii", errors="ignore").strip()
        if charset:
            try:
                return data.decode(charset, errors="replace")
            except LookupError:
                pass
    return data.decode("utf-8", errors="replace")


def extract_generic_kvs_html5(
    ydl: Any,
    url: str,
    *,
    max_html_bytes: int = MAX_GENERIC_HTML_BYTES,
    timeout_s: float = GENERIC_FALLBACK_TIMEOUT_S,
) -> dict[str, Any]:
    """Fallback-only, SSRF-guarded KVS/HTML5/JSON-LD extraction for unlisted public HTTP(S) pages.

    Must only be invoked after all built-in yt-dlp extractors and GenericIE fail to produce
    playable video formats. Never bypasses JS walls, DRM, logins, or SSRF guards.
    """
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError

    clean_url, host = _validate_public_http_url(url)
    parsed = urllib.parse.urlsplit(clean_url)
    origin = f"{parsed.scheme.lower()}://{parsed.netloc}"
    ydl_hdrs = (ydl.params.get("http_headers") if hasattr(ydl, "params") and isinstance(ydl.params, dict) else None) or {}
    ua = str(ydl_hdrs.get("User-Agent") or _DEFAULT_UA)
    req_headers = {"User-Agent": ua, "Referer": f"{origin}/", "Origin": origin}
    eff_timeout = max(1.0, min(GENERIC_FALLBACK_TIMEOUT_S, float(timeout_s or GENERIC_FALLBACK_TIMEOUT_S)))

    cap = max(1024, min(MAX_GENERIC_HTML_BYTES, int(max_html_bytes)))
    req = Request(clean_url, headers=req_headers, extensions={"timeout": eff_timeout})
    resp = None
    try:
        try:
            resp = ydl.urlopen(req)
        except YdlHTTPError as err:
            err_resp = getattr(err, "response", None)
            err_hdrs: dict[str, Any] = {}
            err_body = ""
            if err_resp is not None:
                try:
                    err_hdrs = dict(getattr(err_resp, "headers", None) or {})
                    raw_err, _ = _read_bounded_response(err_resp, _GENERIC_ERROR_READ_BYTES)
                    err_body = raw_err.decode("utf-8", errors="replace")
                except (OSError, ValueError):
                    pass
                finally:
                    close_fn = getattr(err_resp, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except (OSError, ValueError):
                            pass
            _check_js_wall(err_body, host, headers=err_hdrs)
            status = getattr(err, "status", None)
            raise ExtractorError(
                f"{host} fallback fetch failed (HTTP {status})" if status else f"{host} fallback fetch failed",
                expected=True,
            ) from err

        final_url = str(getattr(resp, "url", None) or clean_url)
        if final_url != clean_url:
            final_url, host = _validate_public_http_url(final_url)
        resp_hdrs = dict(getattr(resp, "headers", None) or {})
        hdr_low = {str(k).lower(): str(v) for k, v in resp_hdrs.items()}
        ctype = hdr_low.get("content-type", "").lower()
        # Catch header-only BunnyShield / Cloudflare challenges before inspecting body.
        _check_js_wall("", host, headers=hdr_low)
        if ctype and not ctype.split(";", 1)[0].strip().startswith(("text/html", "application/xhtml+xml", "text/")):
            raise ExtractorError(f"{host} did not return an HTML page", expected=True)

        cl_raw = hdr_low.get("content-length", "").strip()
        if cl_raw.isdigit() and int(cl_raw) > cap:
            raise ExtractorError(
                f"{host} page exceeded maximum allowed HTML size ({cap} bytes)",
                expected=True,
            )
        raw_bytes, exceeded = _read_bounded_response(resp, cap)
        if exceeded:
            raise ExtractorError(
                f"{host} page exceeded maximum allowed HTML size ({cap} bytes)",
                expected=True,
            )
    finally:
        if resp is not None:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except (OSError, ValueError):
                    pass

    page_html = _decode_html_bytes(raw_bytes, ctype)
    _check_js_wall(page_html, host, headers=hdr_low)

    f_parsed = urllib.parse.urlsplit(final_url)
    final_origin = f"{f_parsed.scheme.lower()}://{f_parsed.netloc}"
    omit_referer = any(host == d or host.endswith("." + d) for d in _NO_REFERER_DOMAINS)
    media_headers = (
        {"User-Agent": ua}
        if omit_referer
        else {"User-Agent": ua, "Referer": f"{final_origin}/", "Origin": final_origin}
    )

    extracted, blocked_ssrf, saw_preview_only = _extract_html5_or_kvs_detail(page_html, final_url)
    raw_formats = extracted.get("formats") or []
    if not raw_formats and blocked_ssrf is None:
        # Bounded 1-hop same-origin JSON/AJAX player-config resolution (max 1 request).
        cfg_hdrs_req = (
            {"User-Agent": ua, "Accept": "application/json, text/plain"}
            if omit_referer
            else {"User-Agent": ua, "Referer": final_url, "Accept": "application/json, text/plain"}
        )
        for cfg_url in extract_player_config_endpoints(page_html, final_url, max_endpoints=1):
            try:
                cfg_url, cfg_host = _validate_public_http_url(cfg_url)
            except PermissionError:
                break
            if not _is_same_origin(final_url, cfg_url):
                break
            cfg_resp = None
            try:
                cfg_req = Request(cfg_url, headers=cfg_hdrs_req, extensions={"timeout": eff_timeout})
                cfg_resp = ydl.urlopen(cfg_req)
                cfg_final = str(getattr(cfg_resp, "url", None) or cfg_url)
                cfg_final, cfg_fhost = _validate_public_http_url(cfg_final)
                if not _is_same_origin(final_url, cfg_final):
                    break
                cfg_resp_hdrs = dict(getattr(cfg_resp, "headers", None) or {})
                cfg_hdr_low = {str(k).lower(): str(v) for k, v in cfg_resp_hdrs.items()}
                cfg_ctype_full = cfg_hdr_low.get("content-type", "").lower()
                cfg_ctype_base = cfg_ctype_full.split(";", 1)[0].strip()
                _check_js_wall("", cfg_fhost, headers=cfg_hdr_low)
                if cfg_ctype_base not in _ALLOWED_CONFIG_CONTENT_TYPES:
                    break
                cfg_cl = cfg_hdr_low.get("content-length", "").strip()
                if cfg_cl.isdigit() and int(cfg_cl) > MAX_CONFIG_JSON_BYTES:
                    break
                cfg_bytes, cfg_exceeded = _read_bounded_response(cfg_resp, MAX_CONFIG_JSON_BYTES)
                if cfg_exceeded:
                    break
            except PermissionError as exc:
                if blocked_ssrf is None:
                    blocked_ssrf = exc
                break
            except (YdlHTTPError, ExtractorError, OSError, ValueError):
                break
            finally:
                if cfg_resp is not None:
                    close_fn = getattr(cfg_resp, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except (OSError, ValueError):
                            pass
            cfg_text = _decode_html_bytes(cfg_bytes, cfg_ctype_full)
            try:
                _check_js_wall(cfg_text, cfg_fhost, headers=cfg_hdr_low)
            except ExtractorError:
                break
            c_ext, c_ssrf, c_prev, _ = _extract_from_config_response(cfg_text, cfg_final, cfg_ctype_base)
            if c_ext.get("formats"):
                extracted = {
                    "title": extracted.get("title") or c_ext.get("title") or "",
                    "thumbnail": extracted.get("thumbnail") or c_ext.get("thumbnail") or "",
                    "duration": extracted.get("duration") if extracted.get("duration") is not None else c_ext.get("duration"),
                    "formats": c_ext["formats"],
                }
                raw_formats = extracted["formats"]
                break
            if c_ssrf is not None and blocked_ssrf is None:
                blocked_ssrf = c_ssrf
            if c_prev:
                saw_preview_only = True
            break
    if not raw_formats and blocked_ssrf is None:
        embed_hdrs = {"User-Agent": ua} if omit_referer else {"User-Agent": ua, "Referer": final_url}
        for cand_url in extract_embed_iframe_candidates(page_html, final_url, max_candidates=2):
            try:
                c_url, c_host = _validate_public_http_url(cand_url)
            except PermissionError:
                continue
            e_resp = None
            try:
                e_req = Request(c_url, headers=embed_hdrs, extensions={"timeout": eff_timeout})
                e_resp = ydl.urlopen(e_req)
                e_final = str(getattr(e_resp, "url", None) or c_url)
                e_final, e_host = _validate_public_http_url(e_final)
                e_resp_hdrs = dict(getattr(e_resp, "headers", None) or {})
                e_hdr_low = {str(k).lower(): str(v) for k, v in e_resp_hdrs.items()}
                e_ctype = e_hdr_low.get("content-type", "").lower()
                _check_js_wall("", e_host, headers=e_hdr_low)
                if e_ctype and not e_ctype.split(";", 1)[0].strip().startswith(("text/html", "application/xhtml+xml", "text/")):
                    continue
                e_cl = e_hdr_low.get("content-length", "").strip()
                if e_cl.isdigit() and int(e_cl) > cap:
                    continue
                e_bytes, e_exceeded = _read_bounded_response(e_resp, cap)
                if e_exceeded:
                    continue
            except PermissionError as exc:
                if blocked_ssrf is None:
                    blocked_ssrf = exc
                continue
            except (YdlHTTPError, ExtractorError, OSError, ValueError):
                continue
            finally:
                if e_resp is not None:
                    close_fn = getattr(e_resp, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except (OSError, ValueError):
                            pass
            e_html = _decode_html_bytes(e_bytes, e_ctype)
            try:
                _check_js_wall(e_html, e_host, headers=e_hdr_low)
            except ExtractorError:
                continue
            e_ext, e_ssrf, e_prev = _extract_html5_or_kvs_detail(e_html, e_final)
            if e_ext.get("formats"):
                extracted = {
                    "title": extracted.get("title") or e_ext.get("title") or "",
                    "thumbnail": extracted.get("thumbnail") or e_ext.get("thumbnail") or "",
                    "duration": extracted.get("duration") if extracted.get("duration") is not None else e_ext.get("duration"),
                    "formats": e_ext["formats"],
                }
                raw_formats = extracted["formats"]
                if not omit_referer:
                    ep = urllib.parse.urlsplit(e_final)
                    if ep.netloc:
                        e_orig = f"{(ep.scheme or 'https').lower()}://{ep.netloc}"
                        media_headers = {"User-Agent": ua, "Referer": f"{e_orig}/", "Origin": e_orig}
                break
            if e_ssrf is not None and blocked_ssrf is None:
                blocked_ssrf = e_ssrf
            if e_prev:
                saw_preview_only = True
    if not raw_formats:
        if blocked_ssrf is not None:
            raise blocked_ssrf
        _check_login_or_paywall(page_html, host, saw_preview_only=saw_preview_only)
        raise ExtractorError(f"No playable public video source found on {host}", expected=True)

    path_slug = f_parsed.path.strip("/").replace("/", "_")[:80] or host
    expanded = raw_formats
    if any(
        fmt.get("protocol") == "http_dash_segments"
        or urllib.parse.urlsplit(str(fmt.get("url") or "")).path.lower().endswith(".mpd")
        for fmt in raw_formats
    ) and hasattr(ydl, "_ies_instances"):
        helper_ie = KvsHtml5AdapterIE(ydl)
        expanded = _expand_manifest_formats(helper_ie, raw_formats, path_slug, headers=media_headers)
    if not expanded:
        raise ExtractorError(f"No playable public video source found on {host}", expected=True)

    formats: list[dict[str, Any]] = []
    for fmt in expanded:
        if not isinstance(fmt, dict):
            continue
        f_url = str(fmt.get("url") or "")
        if not f_url:
            continue
        _validate_public_http_url(f_url)
        fmt_headers = dict(media_headers)
        if isinstance(fmt.get("http_headers"), dict):
            fmt_headers.update({k: v for k, v in fmt["http_headers"].items() if k and v})
        formats.append({**fmt, "http_headers": fmt_headers})

    if not formats:
        raise ExtractorError(f"No playable public video source found on {host}", expected=True)

    return {
        "id": path_slug,
        "title": extracted["title"] or path_slug,
        "formats": formats,
        "thumbnail": extracted["thumbnail"] or None,
        "duration": extracted["duration"],
        "webpage_url": final_url,
        "original_url": clean_url,
        "extractor": "generic:kvs_html5",
        "extractor_key": "GenericKvsHtml5",
        "http_headers": media_headers,
    }


def _safe_pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _parse_pmvhaven_duration(raw_seconds: Any, raw_text: Any = None) -> float | None:
    if not isinstance(raw_seconds, bool) and isinstance(raw_seconds, (int, float)) and raw_seconds > 0:
        return float(raw_seconds)
    text = str(raw_text or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if all(p.isdigit() for p in parts) and 2 <= len(parts) <= 3:
        total = 0
        for p in parts:
            total = total * 60 + int(p)
        return float(total) if total > 0 else None
    return None


def _pmvhaven_video_url(video_id: str, title: str = "") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:80].strip("-")
    if slug:
        return f"https://pmvhaven.com/video/{slug}_{video_id}"
    return f"https://pmvhaven.com/videos/{video_id}"


def _pmvhaven_entry(item: dict[str, Any], *, fallback_uploader: str = "") -> dict[str, Any] | None:
    vid = str(item.get("_id") or item.get("id") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{24}", vid):
        return None
    title = str(item.get("title") or vid).strip()[:200]
    uploader = str(item.get("uploaderUsername") or item.get("uploader") or fallback_uploader or "").strip()[:120]
    dur = _parse_pmvhaven_duration(item.get("durationSeconds"), item.get("duration"))
    ts, ud = _parse_iso_timestamp(item.get("uploadDate") or item.get("releaseDate") or item.get("createdAt"))
    thumb = str(item.get("thumbnailUrl") or "").strip()
    entry: dict[str, Any] = {
        "_type": "url",
        "ie_key": "PmvHaven",
        "extractor": "pmvhaven",
        "id": vid,
        "title": title,
        "url": _pmvhaven_video_url(vid, title),
    }
    if uploader:
        entry["uploader"] = uploader
    if dur is not None:
        entry["duration"] = dur
    if ts is not None:
        entry["timestamp"] = ts
        entry["upload_date"] = ud
    if thumb.startswith(("http://", "https://")):
        entry["thumbnail"] = thumb
    return entry


class PmvHavenIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "pmvhaven"
    _VALID_URL = (
        r"https?://(?:www\.)?pmvhaven\.com/"
        r"(?:video/(?:[^/?#]*_)?|videos/)(?P<id>[0-9a-fA-F]{24})(?:[/?#]|$)"
    )

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        vid = self._match_id(url)
        ua = self._effective_ua()
        dl_headers = {"User-Agent": ua, "Referer": "https://pmvhaven.com/"}
        api_headers = {**dl_headers, "Accept": "application/json,text/html;q=0.9,*/*;q=0.8"}
        api_url = f"https://pmvhaven.com/api/videos/{vid}"
        try:
            payload = self._download_json(
                api_url,
                vid,
                note="Fetching PMVHaven video metadata",
                headers=api_headers,
            )
        except ExtractorError as exc:
            status = _http_status(exc)
            if status in (404, 410):
                raise ExtractorError(f"PMVHaven video not found (HTTP {status}): {vid}", expected=True) from exc
            raise
        if not isinstance(payload, dict) or payload.get("success") is False:
            raise ExtractorError(f"PMVHaven video not found or unavailable: {vid}", expected=True)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else None
        if not data:
            raise ExtractorError(f"PMVHaven video metadata missing: {vid}", expected=True)

        title = str(data.get("title") or vid).strip()[:200]
        uploader = str(data.get("uploaderUsername") or data.get("uploader") or "").strip()[:120] or None
        thumb = str(data.get("thumbnailUrl") or "").strip()
        duration = _parse_pmvhaven_duration(data.get("durationSeconds"), data.get("duration"))
        ts, ud = _parse_iso_timestamp(data.get("uploadDate") or data.get("releaseDate") or data.get("createdAt"))

        formats: list[dict[str, Any]] = []
        seen_urls: set[str] = set()

        # HLS variants (exact dimensions/bandwidth/size reported by API).
        hls_added = False
        raw_variants = data.get("hlsVariants")
        for var in raw_variants if isinstance(raw_variants, list) else ():
            if not isinstance(var, dict):
                continue
            p_url = str(var.get("playlistUrl") or "").strip()
            if not p_url.lower().startswith(("http://", "https://")) or p_url in seen_urls:
                continue
            seen_urls.add(p_url)
            res_label = str(var.get("resolution") or "").strip()
            w = _safe_pos_int(var.get("width"))
            h = _safe_pos_int(var.get("height"))
            bw = _safe_pos_int(var.get("bandwidth"))
            total_sz = _safe_pos_int(var.get("totalSize"))
            fmt: dict[str, Any] = {
                "url": p_url,
                "format_id": f"hls-{res_label}" if res_label else (f"hls-{h}p" if h else f"hls-{len(formats)}"),
                "ext": "mp4",
                "protocol": "m3u8_native",
                "preference": 0,
                "http_headers": dl_headers,
            }
            if w:
                fmt["width"] = w
            if h:
                fmt["height"] = h
            if bw:
                fmt["tbr"] = round(bw / 1000.0, 1)
            if total_sz:
                fmt["filesize"] = total_sz
            formats.append(fmt)
            hls_added = True

        master_url = str(data.get("hlsMasterPlaylistUrl") or "").strip()
        if not hls_added and master_url.lower().startswith(("http://", "https://")):
            expanded = (
                self._extract_m3u8_formats(
                    master_url,
                    vid,
                    "mp4",
                    entry_protocol="m3u8_native",
                    m3u8_id="hls",
                    fatal=False,
                    headers=dl_headers,
                )
                or []
            )
            if not expanded:
                expanded = _expand_manifest_formats(
                    self,
                    [{"url": master_url, "format_id": "hls", "ext": "mp4", "protocol": "m3u8_native"}],
                    vid,
                    headers=dl_headers,
                )
            for ef in expanded:
                if not isinstance(ef, dict):
                    continue
                eu = str(ef.get("url") or "")
                if eu and eu not in seen_urls:
                    seen_urls.add(eu)
                    ef.setdefault("http_headers", dl_headers)
                    ef.setdefault("preference", 0)
                    formats.append(ef)

        # Direct progressive source MP4 (supports 206 ranged-4 and avoids HLS re-encode loss).
        video_url = str(data.get("videoUrl") or "").strip()
        if video_url.lower().startswith(("http://", "https://")) and video_url not in seen_urls:
            seen_urls.add(video_url)
            src_w = _safe_pos_int(data.get("width"))
            src_h = _safe_pos_int(data.get("height"))
            src_sz = _safe_pos_int(data.get("fileSize"))
            src_fmt: dict[str, Any] = {
                "url": video_url,
                "format_id": "source",
                "ext": _ext_from_name(video_url, str(data.get("contentType") or "video/mp4")),
                "preference": 1,
                "http_headers": dl_headers,
            }
            if src_w:
                src_fmt["width"] = src_w
            if src_h:
                src_fmt["height"] = src_h
            if src_sz:
                src_fmt["filesize"] = src_sz
                if duration and duration > 0:
                    src_fmt["tbr"] = round((src_sz * 8.0) / duration / 1000.0, 1)
            formats.append(src_fmt)

        if not formats:
            raise ExtractorError("No video formats found on PMVHaven", expected=True)

        info: dict[str, Any] = {
            "id": vid,
            "title": title,
            "formats": formats,
            "webpage_url": _pmvhaven_video_url(vid, title),
            "http_headers": dl_headers,
        }
        if uploader:
            info["uploader"] = uploader
        if thumb.startswith(("http://", "https://")):
            info["thumbnail"] = thumb
        if duration is not None:
            info["duration"] = duration
        if ts is not None:
            info["timestamp"] = ts
            info["upload_date"] = ud
        return info


class PmvHavenCollectionIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "pmvhaven:collection"
    _VALID_URL = (
        r"https?://(?:www\.)?pmvhaven\.com/"
        r"(?P<kind>playlists?|profiles?|users?)/(?P<id>[^/?#]+)/?(?:\?[^#]*)?(?:#.*)?$"
    )

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        raw_kind = mobj.group("kind").lower()
        col_id = urllib.parse.unquote(mobj.group("id")).strip()
        is_playlist = raw_kind.startswith("playlist")
        is_user_id_route = raw_kind.startswith("user")
        ua = self._effective_ua()
        headers = {
            "User-Agent": ua,
            "Referer": "https://pmvhaven.com/",
            "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        }
        playlist_end = self.get_param("playlistend")
        fetch_cap = (
            min(_PMVHAVEN_MAX_ITEMS, max(1, int(playlist_end)))
            if isinstance(playlist_end, int) and not isinstance(playlist_end, bool) and playlist_end > 0
            else _PMVHAVEN_MAX_ITEMS
        )

        entries: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        col_title = col_id
        owner = "" if is_playlist else col_id

        if is_playlist:
            enc_id = urllib.parse.quote(col_id, safe="")
            for page in range(1, _PMVHAVEN_MAX_PAGES + 1):
                if len(entries) >= fetch_cap:
                    break
                api_url = f"https://pmvhaven.com/api/playlists/{enc_id}?page={page}&limit={_PMVHAVEN_PAGE_SIZE}"
                try:
                    payload = self._download_json(
                        api_url,
                        col_id,
                        note=f"Fetching PMVHaven playlist page {page}",
                        headers=headers,
                    )
                except ExtractorError as exc:
                    status = _http_status(exc)
                    if page > 1 and status in (400, 404):
                        break
                    if status == 404:
                        raise ExtractorError(f"PMVHaven playlist not found (HTTP 404): {col_id}", expected=True) from exc
                    raise
                if not isinstance(payload, dict) or payload.get("success") is False:
                    if page == 1:
                        raise ExtractorError(f"PMVHaven playlist not found or unavailable: {col_id}", expected=True)
                    break
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                if page == 1:
                    col_title = str(data.get("name") or data.get("title") or col_id).strip()[:200]
                    owner = str(data.get("ownerUsername") or data.get("owner") or "").strip()[:120]
                items = data.get("videoDetails") or []
                if not isinstance(items, list) or not items:
                    break
                new_count = 0
                for raw in items:
                    if not isinstance(raw, dict):
                        continue
                    entry = _pmvhaven_entry(raw, fallback_uploader=owner)
                    if entry is None or entry["id"] in seen_ids:
                        continue
                    seen_ids.add(entry["id"])
                    entries.append(entry)
                    new_count += 1
                    if len(entries) >= fetch_cap:
                        break
                if new_count == 0 or len(entries) >= fetch_cap:
                    break
                pag = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else (
                    data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
                )
                total_pages = _safe_pos_int(pag.get("totalPages"))
                if pag.get("hasMore") is False or pag.get("hasNext") is False:
                    break
                if total_pages is not None and page >= total_pages:
                    break
            if not entries:
                raise ExtractorError("No public videos found in PMVHaven playlist", expected=True)
            res = self.playlist_result(entries[:fetch_cap], playlist_id=col_id, playlist_title=col_title, uploader=owner or None)
            res["extractor"] = "pmvhaven:playlist"
            res["extractor_key"] = "PmvHavenPlaylist"
            return res

        # Profile / user collection: resolve 24-hex ObjectId to username first when needed.
        username = col_id
        if is_user_id_route or re.fullmatch(r"[0-9a-fA-F]{24}", col_id):
            enc_uid = urllib.parse.quote(col_id, safe="")
            try:
                user_payload = self._download_json(
                    f"https://pmvhaven.com/api/users/{enc_uid}",
                    col_id,
                    note="Resolving PMVHaven user profile",
                    headers=headers,
                )
                u_data = user_payload.get("data") if isinstance(user_payload, dict) and isinstance(user_payload.get("data"), dict) else {}
                resolved = str(u_data.get("username") or "").strip()
                if resolved:
                    username = resolved
            except ExtractorError as exc:
                status = _http_status(exc)
                if is_user_id_route and status == 404:
                    raise ExtractorError(f"PMVHaven user not found (HTTP 404): {col_id}", expected=True) from exc
                if is_user_id_route:
                    raise
        col_title = username
        owner = username
        enc_user = urllib.parse.quote(username, safe="")
        for page in range(1, _PMVHAVEN_MAX_PAGES + 1):
            if len(entries) >= fetch_cap:
                break
            api_url = (
                f"https://pmvhaven.com/api/videos?uploader={enc_user}"
                f"&page={page}&limit={_PMVHAVEN_PAGE_SIZE}"
            )
            try:
                payload = self._download_json(
                    api_url,
                    username,
                    note=f"Fetching PMVHaven profile page {page}",
                    headers=headers,
                )
            except ExtractorError as exc:
                status = _http_status(exc)
                if page > 1 and status in (400, 404):
                    break
                if status == 404:
                    raise ExtractorError(f"PMVHaven profile not found (HTTP 404): {username}", expected=True) from exc
                raise
            if not isinstance(payload, dict) or payload.get("success") is False:
                if page == 1:
                    raise ExtractorError(f"PMVHaven profile not found or unavailable: {username}", expected=True)
                break
            items = payload.get("videos") if isinstance(payload.get("videos"), list) else (
                payload.get("data") if isinstance(payload.get("data"), list) else []
            )
            if not items:
                break
            new_count = 0
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                entry = _pmvhaven_entry(raw, fallback_uploader=username)
                if entry is None or entry["id"] in seen_ids:
                    continue
                seen_ids.add(entry["id"])
                entries.append(entry)
                new_count += 1
                if len(entries) >= fetch_cap:
                    break
            if new_count == 0 or len(entries) >= fetch_cap:
                break
            pag = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
            total_pages = _safe_pos_int(pag.get("totalPages"))
            if pag.get("hasNext") is False or pag.get("hasMore") is False:
                break
            if total_pages is not None and page >= total_pages:
                break
        if not entries:
            raise ExtractorError("No public videos found in PMVHaven profile", expected=True)
        res = self.playlist_result(entries[:fetch_cap], playlist_id=username, playlist_title=col_title, uploader=owner or None)
        res["extractor"] = "pmvhaven:profile"
        res["extractor_key"] = "PmvHavenProfile"
        return res


# ---------------------------------------------------------------------------
# Tier 2: RexPorn public HTML player adapter
# ---------------------------------------------------------------------------


class RexPornIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "rexporn"
    _VALID_URL = r"https?://(?:www\.)?rexporn\.pro/watch/(?P<id>\d+)"
    _SYNC_TAG_RE = re.compile(r"<div\b[^>]*\bid=['\"]sync['\"][^>]*>", re.IGNORECASE)
    _ATTR_RE = re.compile(r"\b(data-[a-z]+)=['\"]([^'\"]*)['\"]", re.IGNORECASE)

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _real_extract(self, url: str) -> dict[str, Any]:
        vid = self._match_id(url)
        ua = self._effective_ua()
        page_url = f"https://rexporn.pro/watch/{vid}"
        headers = {"User-Agent": ua, "Referer": "https://rexporn.pro/"}

        try:
            page_html = self._download_webpage(
                page_url,
                vid,
                note="Downloading RexPorn page",
                headers=headers,
            )
        except ExtractorError as exc:
            status = _http_status(exc)
            if status in (404, 410):
                raise ExtractorError("RexPorn video not found or removed", expected=True) from exc
            if status == 403:
                raise ExtractorError("RexPorn access forbidden (HTTP 403)", expected=True) from exc
            raise

        _check_js_wall(page_html, "RexPorn")
        m_sync = self._SYNC_TAG_RE.search(page_html)
        if not m_sync:
            raise ExtractorError("Could not locate public video metadata on RexPorn page", expected=True)

        attrs = {k.lower(): html.unescape(v).strip() for k, v in self._ATTR_RE.findall(m_sync.group(0))}
        data_id = attrs.get("data-id", "")
        server_node = attrs.get("data-n", "")
        raw_qualities = attrs.get("data-q", "")
        if not (data_id.isascii() and data_id.isdigit()) or not re.fullmatch(r"[A-Za-z0-9-]+", server_node) or not raw_qualities:
            raise ExtractorError("RexPorn player metadata is incomplete or invalid", expected=True)

        v_id_num = int(data_id)
        v_folder = 1000 * (v_id_num // 1000)
        formats: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        media_headers = {"User-Agent": ua, "Referer": page_url}

        for entry in raw_qualities.split(","):
            parts = [p.strip() for p in entry.split(";")]
            if len(parts) < 6:
                continue
            res, _hash, _label, _br, exp, sig = parts[:6]
            res_low = res.lower()
            if not re.fullmatch(r"\d{3,4}p", res_low):
                continue
            if not (exp.isascii() and exp.isdigit()) or not re.fullmatch(r"[A-Za-z0-9_-]+", sig):
                continue
            height = int(res_low[:-1])
            if not (144 <= height <= 4320):
                continue
            prefix = "" if res_low == "720p" else "_4k" if res_low == "2160p" else f"_{res_low}"
            media_url = f"https://{server_node}.vstor.top/whpvid/{exp}/{sig}/{v_folder}/{v_id_num}/{v_id_num}{prefix}.mp4"
            if media_url in seen_urls:
                continue
            seen_urls.add(media_url)
            formats.append(
                {
                    "url": media_url,
                    "format_id": f"http-{height}",
                    "ext": "mp4",
                    "height": height,
                    "http_headers": dict(media_headers),
                }
            )

        if not formats:
            raise ExtractorError("No playable public video formats found on RexPorn", expected=True)
        formats.sort(key=lambda f: int(f.get("height") or 0))

        raw_title = self._html_search_regex(
            (r"<h1[^>]*>(.*?)</h1>", r"<title[^>]*>(.*?)</title>"),
            page_html,
            "title",
            default=vid,
        )
        title = html.unescape(str(raw_title or vid)).strip() or vid
        thumb = self._og_search_thumbnail(page_html, default=None)
        if not (isinstance(thumb, str) and thumb.startswith(("http://", "https://"))):
            thumb = None

        return {
            "id": vid,
            "title": title[:200],
            "formats": formats,
            "thumbnail": thumb,
            "webpage_url": page_url,
            "http_headers": media_headers,
        }


def register_engine_adapters(ydl: Any) -> list[InfoExtractor]:
    """Register native Tier 5 adapters ahead of GenericIE without shadowing built-in extractors."""
    high_priority = [
        PixeldrainListIE(ydl),
        PixeldrainIE(ydl),
        CoomerKemonoPostIE(ydl),
        CoomerKemonoProfileIE(ydl),
        PmvHavenCollectionIE(ydl),
        PmvHavenIE(ydl),
        MediaFireIE(ydl),
        ChibisafeAlbumIE(ydl),
        SendvidIE(ydl),
        TurboCrIE(ydl),
        RexPornIE(ydl),
    ]
    fallback_before_generic = [KvsHtml5AdapterIE(ydl)]
    ies = getattr(ydl, "_ies", None)
    if isinstance(ies, dict):
        hp_map = {inst.ie_key(): inst for inst in high_priority}
        fb_map = {inst.ie_key(): inst for inst in fallback_before_generic}
        new_ies: dict[str, Any] = dict(hp_map)
        for key, val in ies.items():
            if key in hp_map or key in fb_map:
                continue
            if key == "Generic":
                new_ies.update(fb_map)
            new_ies[key] = val
        for key, val in fb_map.items():
            new_ies.setdefault(key, val)
        ydl._ies = new_ies
    elif isinstance(ies, list):
        all_keys = {inst.ie_key() for inst in (*high_priority, *fallback_before_generic)}
        rebuilt = list(high_priority)
        inserted_fb = False
        for ie in ies:
            if ie.ie_key() in all_keys:
                continue
            if ie.ie_key() == "Generic" and not inserted_fb:
                rebuilt.extend(fallback_before_generic)
                inserted_fb = True
            rebuilt.append(ie)
        if not inserted_fb:
            rebuilt.extend(fallback_before_generic)
        ydl._ies = rebuilt
    if hasattr(ydl, "_ies_instances") and isinstance(ydl._ies_instances, dict):
        for inst in (*high_priority, *fallback_before_generic):
            ydl._ies_instances[inst.ie_key()] = inst
            inst.set_downloader(ydl)
    return [*high_priority, *fallback_before_generic]
