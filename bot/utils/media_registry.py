"""Pure-stdlib media host registry, mirror normalization, host policies, and error classification.

Zero external or `yt_dlp` imports so parent modules, web intake, Telegram handlers, and the
isolated `python3 -I` worker (`ytdlp_worker.py`) can all share a single source of truth.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# Tier 1-5 public non-DRM host registries
# ---------------------------------------------------------------------------

BUNKR_DOMAINS = (
    "bunkr.cr",
    "bunkr.si",
    "bunkr.sk",
    "bunkr.black",
    "bunkr.cat",
    "bunkr.media",
    "bunkr.red",
    "bunkr.site",
    "bunkr.ws",
    "bunkrr.su",
    "bunkr.ph",
    "bunkr.pk",
    "bunkr.ps",
    "bunkr.fi",
    "bunkr.ac",
    "bunkr.ci",
    "bunkr.ax",
    "bunkr.ru",
    "bunkr.sx",
    # Live-verified Wave 3 official Bunkr mirrors (bunkr.info + SHA match)
    "bunkr.at",
    "bunkr.bi",
    "bunkr.by",
    "bunkr.cm",
    "bunkr.cx",
    "bunkr.lv",
    # Live-verified Wave 4 Bunkr mirrors & load-balancer redirector
    "bunkr.li",
    "bunkr.pw",
    "bunkr.tv",
    "bunkrrr.org",
    "bunkrr.fi",
    "bunkrr.xyz",
)
BALBUMS_DOMAINS = ("balbums.st",)

GOFILE_DOMAINS = ("gofile.io",)
FILESTER_DOMAINS = ("filester.si", "filester.me", "filester.gg", "filester.sh")
PIXELDRAIN_DOMAINS = ("pixeldrain.com", "pixeldrain.net", "pixeldrain.dev")
COOMER_DOMAINS = ("coomer.st", "coomer.su", "coomer.party")
KEMONO_DOMAINS = ("kemono.cr", "kemono.su", "kemono.party")
MEDIAFIRE_DOMAINS = ("mediafire.com",)
CATBOX_DIRECT_DOMAINS = ("files.catbox.moe", "litter.catbox.moe")
CATBOX_DOMAINS = ("catbox.moe", "files.catbox.moe", "litter.catbox.moe")

# Audited public embed hosts (pure HTTP/HTML/JSON without hard JS walls or DRM).
SENDVID_DOMAINS = ("sendvid.com",)
TURBO_DOMAINS = ("turbo.cr",)
YOURUPLOAD_DOMAINS: tuple[str, ...] = ()
CYBERFILE_DOMAINS = ("cyberfile.me",)
DROPBOX_DOMAINS = ("dropbox.com",)

# Known public Chibisafe/Lolisafe instances (generic adapter also matches via API/HTML).
CHIBISAFE_DOMAINS = (
    "safe.moe",
    "k.koyu.space",
    "chibisafe.app",
)

# Tier 1: Primary tube networks & regional/mobile mirrors (built-in yt-dlp + hardened profiles).
TIER1_TUBE_DOMAINS = (
    # Aylo / MindGeek
    "pornhub.com",
    "pornhub.net",
    "pornhub.org",
    "pornhubpremium.com",
    "redtube.com",
    "youporn.com",
    "tube8.com",
    "thumbzilla.com",
    # WGCZ
    "xvideos.com",
    "xvideos2.com",
    "xvideos3.com",
    "xvideos4.com",
    "xvideos5.com",
    "xvideos9.com",
    "xvideos.es",
    "xnxx.com",
    "xnxx2.com",
    "xnxx3.com",
    "xnxx.tv",
    # xHamster
    "xhamster.com",
    "xhamster2.com",
    "xhamster3.com",
    "xhamster4.com",
    "xhamster5.com",
    "xhamster8.com",
    "xhamster12.com",
    "xhamster13.com",
    "xhamster17.com",
    "xhamster18.com",
    "xhamster19.com",
    "xhamster.desi",
    "xhamster1.desi",
    "xhamster2.desi",
    "xhamster3.desi",
    "xhamster4.desi",
    "xhamster19.desi",
    "xhamster42.desi",
    "xhms.pro",
    "xhvid.com",
    # SpankBang & Eporner
    "spankbang.com",
    "spankbang.party",
    "eporner.com",
    # Live-verified Wave 2 expansion & mirrors
    "redtube.net",
    "xhamster18.desi",
    "xhamster20.desi",
    "xhamster43.desi",
    "xhamster44.desi",
    "xhamster7.desi",
    "xhamster8.desi",
    "xhchannel.com",
    "xhofficial.com",
    "xhopen.com",
    "xhspot.com",
    "xhtotal.com",
    "xhwebsite.com",
    "xhwide.com",
    "xv-ru.com",
    "xvideos-ar.com",
    # Live-verified Wave 3 expansion & official mirrors
    "xhadult.com",
    "xhamster11.desi",
    "xhamster12.desi",
    "xhamster14.desi",
    "xhamster15.desi",
    "xhamster16.desi",
    "xhamster17.desi",
    "xhreal.com",
    "xvideos.in",
    # Live-verified Wave 4 expansion & official mirrors
    "xhamster40.desi",
    "xhamster41.desi",
    "xhamster45.desi",
    "xhamster46.desi",
    "xhamster49.com",
    "xnxx.es",
    "xnxx.xxx",
    "xnxx20.com",
    "xnxx40.com",
    "xnxx45.com",
    "xnxx59.com",
    "xnxx74.com",
    "xvideos.tube",
    "xvideos47.com",
    "xvideos51.com",
    "xvideos53.com",
    "xvideos61.com",
    "xvideos67.com",
    "xvideos74.com",
    # Live-verified Wave 5 expansion & official mirrors
    "xhaccess.com",
    "xhamster.me",
    "xhamster.org",
    "xnxx.health",
    "xnxx100.com",
    "xnxx101.com",
    "xnxx103.com",
    "xnxx104.com",
    "xvideos91.com",
    "xvideos92.com",
)

# Tier 2: Extended public tube, amateur, high-bitrate & booru/anime ecosystems.
TIER2_TUBE_DOMAINS = (
    "hqporner.com",
    "motherless.com",
    "rule34video.com",
    "beeg.com",
    "drtuber.com",
    "nuvid.com",
    "sunporno.com",
    "porntrex.com",
    "pornone.com",
    "pornflip.com",
    "porntop.com",
    "sexu.com",
    "tnaflix.com",
    "empflix.com",
    "heavy-r.com",
    "thisvid.com",
    "camwhores.tv",
    "gotporn.com",
    "fuq.com",
    "porn.com",
    "pornhd.com",
    "porn00.org",
    "porn300.com",
    "pornhat.com",
    "porngo.com",
    "vporn.com",
    "xozilla.com",
    "xfreehd.com",
    "anysex.com",
    "tubegalore.com",
    "pornkai.com",
    "4tube.com",
    "fux.com",
    "pornerbros.com",
    "slutload.com",
    "hellporno.com",
    "xxxbunker.com",
    "fapello.com",
    "erome.com",
    "iwara.tv",
    "hanime.tv",
    "rule34.xxx",
    "gelbooru.com",
    "danbooru.donmai.us",
    "e621.net",
    "pmvhaven.com",
    "rexporn.pro",
    "fullporn.to",
    "youjizz.com",
    "xbabe.com",
    "noodlemagazine.com",
    # Live-verified Wave 1-4 expansion
    "3movs.com",
    "7mmtv.sx",
    "alotporn.com",
    "alphaporno.com",
    "bravoporn.com",
    "bravoteens.com",
    "cumlouder.com",
    "erome.tv",
    "gayboystube.com",
    "hdporn.video",
    "hdsex.org",
    "hellmoms.com",
    "hentaicity.com",
    "hentaiworld.tv",
    "homemoviestube.com",
    "lovehomeporn.com",
    "mature.nl",
    "moviefap.com",
    "nudevista.com",
    "peekvids.com",
    "playvids.com",
    "porn00.tv",
    "porn7.xxx",
    "pornhd.tube",
    "pornjam.com",
    "pornovoisines.com",
    "pornv.xxx",
    "pornwhite.com",
    "realbooru.com",
    "sextvx.com",
    "shameless.com",
    "superporn.com",
    "tabootube.xxx",
    "teenxy.com",
    "thothub.to",
    "thothub.is",
    "thothub.lol",
    "thothub.mx",
    "thothub.org",
    "thothub.ru",
    "tubev.sex",
    "vikiporn.com",
    "vporno.tv",
    "watchmygf.me",
    "watchporn.to",
    "x-x-x.video",
    "xhand.net",
    "xmegadrive.com",
    "xmegadrive.tv",
    "xxxymovies.com",
    "yespornplease.sexy",
    "zbporn.com",
    "zenporn.com",
    # Live-verified Wave 2 expansion
    "bdsmstreak.com",
    "beeg.tv",
    "daftsex.app",
    "derpibooru.org",
    "ebony8.com",
    "eroprofile.com",
    "fetishshrine.com",
    "freepornvideos.xxx",
    "fullxcinema.com",
    "gaytube.com",
    "hd-easyporn.com",
    "hdporn.net",
    "icegay.tv",
    "justthegays.com",
    "kaotic.com",
    "leakgallery.com",
    "littv.com",
    "machotube.tv",
    "megatube.xxx",
    "porngem.com",
    "pornhd.xxx",
    "pornrewind.com",
    "pornv.org",
    "rule34.paheal.net",
    "sfmcompile.club",
    "shemale6.com",
    "shemalestube.com",
    "thothub.vip",
    "xrares.com",
    "xshemale.tv",
    "xxxfiles.com",
    "zbporn.tv",
    # Live-verified Wave 3 expansion (tubes, hentai, boorus)
    "amateur8.com",
    "analvids.com",
    "freeporn8.com",
    "furbooru.org",
    "gay0day.com",
    "hentaisea.com",
    "hentaiworld.me",
    "jizzonme.org",
    "lesbian8.com",
    "manebooru.art",
    "manporn.xxx",
    "mygaytube.com",
    "naughtymachinima.com",
    "nudez.com",
    "porncake.com",
    "pornway.com",
    "pornwex.tv",
    "recordbate.com",
    "rule34.us",
    "rule34.world",
    "rule34.xyz",
    "rule34hentai.net",
    "sakugabooru.com",
    "tabooporn.tv",
    "tantabus.ai",
    "tokyomotion.net",
    "trendyporn.com",
    "xbooru.com",
    "xlecx.one",
    "xtits.com",
    "xxxshake.com",
    "xxxvogue.net",
    # Live-verified Wave 4 expansion
    "beeg.click",
    "beeg.today",
    "erome.boo",
    "manyvids.com",
    "pervclips.com",
    "shooshtime.com",
    # Live-verified Wave 5 expansion (tubes, KVS, hentai, niche & public cam)
    "91porny.com",
    "cam4.com",
    "daftsex.porn",
    "efukt.com",
    "fapguru.com",
    "gayporn.name",
    "hdpornvideo.xxx",
    "heavyfetish.com",
    "hentaicloud.com",
    "hornyfap.com",
    "hotscope.tv",
    "mylust.com",
    "onlygayvideo.com",
    "porndroids.com",
    "pornhd.cc",
    "pornoflix.com",
    "pornorama.com",
    "pornreels.tv",
    "porntry.com",
    "rule34.tube",
    "taboodude.com",
    "tabooporn.xxx",
    "thehun.net",
    "thothub.tube",
    "vnxvideos.com",
    "vrsmash.com",
    "xdporn.com",
    "xpee.com",
    "xporntv.com",
    "xvideos-fr.com",
    "xxxfollow.com",
    "youramateurporn.com",
)

PMVHAVEN_DOMAINS = ("pmvhaven.com",)

# Tier 3: TXXX / TubeCorporate network & KVS (kt_player) ecosystems.
TIER3_KVS_DOMAINS = (
    "txxx.com",
    "txxx.tube",
    "hclips.com",
    "upornia.com",
    "upornia.tube",
    "hotmovs.com",
    "hotmovs.tube",
    "voyeurhit.com",
    "voyeurhit.tube",
    "tubepornclassic.com",
    "vjav.com",
    "vjav.tube",
    "shemalez.com",
    "thegay.com",
    "inporn.com",
    "pornzog.com",
    "manysex.com",
    "uiporn.com",
    "pervertium.com",
    "squirting.world",
    "josporn.net",
    "camstreams.tv",
    "hdzog.com",
    "hdzog.tube",
    "tubedupe.com",
    "vxxx.com",
    # Live-verified Wave 1-4 expansion & mirrors
    "camwhores.biz",
    "camwhores.film",
    "camwhores.lol",
    "camwhores.shop",
    "camwhores.video",
    "camwhores.ws",
    "camwhoresbay.org",
    "hellporno.net",
    "theclassicporn.com",
    "xozilla.xxx",
    # Live-verified Wave 2 expansion & CamWhores mirrors
    "camwhores.art",
    "camwhores.bar",
    "camwhores.best",
    "camwhores.cc",
    "camwhores.click",
    "camwhores.cloud",
    "camwhores.cool",
    "camwhores.day",
    "camwhores.dev",
    "camwhores.digital",
    "camwhores.fans",
    "camwhores.fit",
    "camwhores.guru",
    "camwhores.help",
    "camwhores.in",
    "camwhores.info",
    "camwhores.io",
    "camwhores.love",
    "camwhores.one",
    "camwhores.online",
    "camwhores.pink",
    "camwhores.porn",
    "camwhores.red",
    "camwhores.rest",
    "camwhores.rocks",
    "camwhores.run",
    "camwhores.sex",
    "camwhores.social",
    "camwhores.store",
    "camwhores.stream",
    "camwhores.studio",
    "camwhores.tech",
    "camwhores.today",
    "camwhores.top",
    "camwhores.tube",
    "camwhores.vc",
    "camwhores.vip",
    "camwhores.website",
    "camwhores.wiki",
    "camwhores.work",
    "camwhores.wtf",
    "camwhores.zone",
    "camwhoresbay.net",
    "camwhoresbay.tv",
    "fapbase.com",
    "privatehomeclips.com",
    "strip2.co",
    # Live-verified Wave 3 expansion & CamWhores mirrors
    "camshows.tv",
    "camwhores.boo",
    "camwhores.center",
    "camwhores.city",
    "camwhores.codes",
    "camwhores.company",
    "camwhores.earth",
    "camwhores.expert",
    "camwhores.fail",
    "camwhores.global",
    "camwhores.gold",
    "camwhores.media",
    "camwhores.money",
    "camwhores.place",
    "camwhores.pub",
    "camwhores.review",
    "camwhores.rip",
    "camwhores.services",
    "camwhores.show",
    "camwhores.support",
    "camwhores.team",
    "camwhores.tips",
    "camwhores.tools",
    "camwhores.trade",
    "camwhores.watch",
    # Live-verified Wave 5 CamWhores byte-identical mirrors
    "camwhores.adult",
    "camwhores.bz",
    "camwhores.id",
    "camwhoresbay.porn",
    "camwhoresbay.sex",
)

# Tier 4: Short-form clip, GIF-to-video, mainstream, open-video & social video hosts.
TIER4_SOCIAL_DOMAINS = (
    "redgifs.com",
    "reddit.com",
    "v.redd.it",
    "redd.it",
    "x.com",
    "twitter.com",
    "imgur.com",
    "streamable.com",
    "vimeo.com",
    "dailymotion.com",
    "rumble.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "twitch.tv",
    "kick.com",
    "bilibili.com",
    "ok.ru",
    "vk.com",
    "vk.ru",
    "vkvideo.ru",
    "coub.com",
    "giphy.com",
    "tenor.com",
    # Live-verified Wave 1-4 expansion (mainstream, social, open-video, broadcast & clips)
    "1news.co.nz",
    "24tv.ua",
    "3cat.cat",
    "abc7news.com",
    "aeon.co",
    "aloula.sba.sa",
    "altcensored.com",
    "amc.com",
    "americastestkitchen.com",
    "antenna.gr",
    "aph.gov.au",
    "archive.org",
    "ardmediathek.de",
    "areena.yle.fi",
    "arhiiv.err.ee",
    "atresplayer.com",
    "balkans.aljazeera.net",
    "bbc.com",
    "bbc.co.uk",
    "beacon.tv",
    "bndestem.nl",
    "boosty.to",
    "boxcast.tv",
    "bpb.de",
    "breitbart.com",
    "bsky.app",
    "buffalobills.com",
    "bundesliga.com",
    "canalalpha.ch",
    "canalsurmas.es",
    "cbc.ca",
    "cda.pl",
    "cdnapisec.kaltura.com",
    "charlierose.com",
    "chilloutzone.net",
    "classics.nascar.com",
    "cnbc.com",
    "cnn.com",
    "commons.wikimedia.org",
    "content.jwplatform.com",
    "cookingchanneltv.com",
    "craftsy.com",
    "ctvnews.ca",
    "cultureunplugged.com",
    "curiositystream.com",
    "dailymail.co.uk",
    "dbtg.tv",
    "dctp.tv",
    "democracynow.org",
    "dumpert.nl",
    "dw.com",
    "dzen.ru",
    "egghead.io",
    "eltrecetv.com.ar",
    "ethnos.gr",
    "expressen.se",
    "facebook.com",
    "filmarchiv.at",
    "filmon.com",
    "formula1.com",
    "foxnews.com",
    "framatube.org",
    "francetvinfo.fr",
    "g1.globo.com",
    "gamejolt.com",
    "gaskrank.tv",
    "gem.cbc.ca",
    "germanupa.de",
    "gettr.com",
    "globoplay.globo.com",
    "harpodeon.com",
    "hessenschau.de",
    "hitrecord.org",
    "iflix.com",
    "iframe.mediadelivery.net",
    "iltalehti.fi",
    "ina.fr",
    "infoq.com",
    "instagram.com",
    "internazionale.it",
    "jupiter.err.ee",
    "la7play.it",
    "lbry.tv",
    "lego.com",
    "leitv.it",
    "linkedin.com",
    "livestreamfails.com",
    "loco.com",
    "loom.com",
    "magellantv.com",
    "masters.com",
    "matchi.tv",
    "mbn.co.kr",
    "mdstrm.com",
    "medal.tv",
    "media.ccc.de",
    "media.cms.nova.cz",
    "media.joj.sk",
    "megatv.com",
    "mgtv.com",
    "mojevideo.sk",
    "nowcanal.pt",
    "nrk.no",
    "odysee.com",
    "peertube.debian.social",
    "pinterest.com",
    "raiplay.it",
    "rtve.es",
    "rutube.ru",
    "shemaroome.com",
    "store.steampowered.com",
    "stream.new",
    "teachertube.com",
    "ted.com",
    "televizeseznam.cz",
    "tv.sohu.com",
    "videa.hu",
    "video.aktualne.cz",
    "video.arnes.si",
    "video.blender.org",
    "video.corriere.it",
    "video.fc2.com",
    "video.foxnews.com",
    "video.glomex.com",
    "video.golem.de",
    "video.lastampa.it",
    "video.rcs.it",
    "video.sky.it",
    "video.tv.adobe.com",
    "video.twentythree.net",
    "videolectures.net",
    "videopress.com",
    "vidlii.com",
    "vkplay.live",
    "weibo.com",
    "winsports.co",
    "wistia.com",
    "zdf.de",
    "zen.yandex.ru",
    # Live-verified Wave 2 expansion (social aliases, yt-dlp extractors & PeerTube)
    "17.live",
    "3sat.de",
    "7sur7.be",
    "abc.net.au",
    "abcnews.go.com",
    "aitv.hulo.site",
    "amica.it",
    "angeltales.angellive.ru",
    "ant1news.gr",
    "aperi.tube",
    "api.nexx.cloud",
    "archive.hitness.club",
    "autonomy.tube",
    "b23.tv",
    "bahry.com",
    "bfmtv.com",
    "bideoak.argia.eus",
    "bilibili.tv",
    "blurt.media",
    "bundestag.de",
    "canard.tube",
    "cctv.cntv.cn",
    "chzzk.naver.com",
    "classe.iro.umontreal.ca",
    "cuddly.tube",
    "dai.ly",
    "digitalcourage.video",
    "diler.tube",
    "diode.zone",
    "dr.dk",
    "ebay.com",
    "embed.cloudflarestream.com",
    "embed.cloudycdn.services",
    "embed.crooksandliars.com",
    "espertubo.eu",
    "exode.me",
    "exquisite.tube",
    "fair.tube",
    "fathom.video",
    "fb.com",
    "fedimovie.com",
    "fediverse.tv",
    "film.node9.org",
    "francetube.infojournal.fr",
    "friprogramvarusyndikatet.tv",
    "ge.globo.com",
    "gelderlander.nl",
    "globalplayer.com",
    "grypstube.uni-greifswald.de",
    "huya.com",
    "hyperreal.tube",
    "ici.radio-canada.ca",
    "iframe.dacast.com",
    "indymotion.fr",
    "instagr.am",
    "joeltube.com",
    "k-pop.22x22.ru",
    "kino.schuerz.at",
    "kolektiva.media",
    "koreus.tv",
    "kyiv.tube",
    "lasteekraan.err.ee",
    "live.zawiya.one",
    "logo.de",
    "lokalmedial.de",
    "lone.earth",
    "lostpod.space",
    "lrt.lt",
    "makertube.net",
    "media.apc.org",
    "media.fade-to-black.eu",
    "media.krashboyz.org",
    "mediathek.fs1.tv",
    "mixch.tv",
    "mlb.com",
    "mlssoccer.com",
    "music.163.com",
    "n1info.rs",
    "n1info.si",
    "nbcboston.com",
    "nbcnews.com",
    "nebula.tv",
    "news.cgtn.com",
    "nfhsnetwork.com",
    "nfl.com",
    "nico.ms",
    "nicovideo.jp",
    "nobelprize.org",
    "nova.rs",
    "nowness.com",
    "nrl.com",
    "ntv.ru",
    "nytimes.com",
    "nzherald.co.nz",
    "on.orf.at",
    "onefootball.com",
    "oplay.radiomercure.fr",
    "outsidetv.com",
    "p.eertu.be",
    "p.lu",
    "p2b.drjpdns.com",
    "pallenberg.video",
    "parliamentlive.tv",
    "partners.eqtube.org",
    "patreon.com",
    "pbs.org",
    "peer.madiator.cloud",
    "peertube.arch-linux.cz",
    "peertube.art3mis.de",
    "peertube.astral0pitek.synology.me",
    "peertube.be",
    "peertube.beeldengeluid.nl",
    "peertube.casually.cat",
    "peertube.dngr.us",
    "peertube.doesstuff.social",
    "peertube.dsmouse.net",
    "peertube.eqver.se",
    "peertube.eus",
    "peertube.fenarinarsa.com",
    "peertube.galasmayren.com",
    "peertube.great-service.de",
    "peertube.heise.de",
    "peertube.hlpnet.dk",
    "peertube.in.ua",
    "peertube.kinob.be",
    "peertube.laas.fr",
    "peertube.lagbag.com",
    "peertube.local.tilera.xyz",
    "peertube.lyceeconnecte.fr",
    "peertube.lyclpg.itereva.pf",
    "peertube.mgtow.pl",
    "peertube.netzbegruenung.de",
    "peertube.opencloud.lu",
    "peertube.openstreetmap.fr",
    "peertube.org",
    "peertube.parenti.net",
    "peertube.pcservice46.fr",
    "peertube.pueseso.club",
    "peertube.r2.enst.fr",
    "peertube.slat.org",
    "peertube.stream",
    "peertube.tv",
    "peertube.uno",
    "peertube.vlaki.cz",
    "peertube.watch",
    "peertube.we-keys.fr",
    "peertube.world",
    "peertube2.cpy.re",
    "peervideo.ru",
    "pgatour.com",
    "phijkchu.com",
    "philharmoniedeparis.fr",
    "phpc.tv",
    "picarto.tv",
    "pin.it",
    "play.kth.se",
    "player.cnevids.com",
    "player.maariv.co.il",
    "player.mux.com",
    "player.piksel.tech",
    "player.zype.com",
    "players.brightcove.net",
    "playout.3qsdn.com",
    "po0.online",
    "pony.tube",
    "pt.mezzo.moe",
    "pt.thishorsie.rocks",
    "rai.it",
    "raicultura.it",
    "rankett.net",
    "rctiplus.com",
    "redeglobo.globo.com",
    "rokfin.com",
    "rottentomatoes.com",
    "rts.ch",
    "rtvs.sk",
    "sat7plus.org",
    "screencast.com",
    "sen.com",
    "servustv.com",
    "share.tube",
    "sovietscloset.com",
    "spectra.video",
    "spiegel.de",
    "spook.tube",
    "srf.ch",
    "stream.cz",
    "stream.ilc.upd.edu.ph",
    "stream.udk-berlin.de",
    "streams.bitmovin.com",
    "studio.lrnz.it",
    "studyflix.de",
    "svtplay.se",
    "t.me",
    "taptap.cn",
    "taptap.io",
    "tarchivist.drjpdns.com",
    "tbh.co-shaoghal.net",
    "teamcoco.com",
    "teamtreehouse.com",
    "techlore.tv",
    "telemundoarizona.com",
    "theepochtimes.com",
    "thehighwire.com",
    "tilvids.com",
    "tmz.com",
    "toobnix.org",
    "toutiao.com",
    "trailers.ddigest.com",
    "trtcocuk.net.tr",
    "tube-cycle-2.apps.education.fr",
    "tube-cycle-3.apps.education.fr",
    "tube-enseignement-professionnel.apps.education.fr",
    "tube-langues-vivantes.apps.education.fr",
    "tube-numerique-educatif.apps.education.fr",
    "tube-sciences-technologies.apps.education.fr",
    "tube.4e6a.ru",
    "tube.aquilenet.fr",
    "tube.beit.hinrichs.cc",
    "tube.blueben.net",
    "tube.doortofreedom.org",
    "tube.fede.re",
    "tube.futuretic.fr",
    "tube.kh-berlin.de",
    "tube.kher.nl",
    "tube.kockatoo.org",
    "tube.linkse.media",
    "tube.loping.net",
    "tube.moment.at",
    "tube.numerique.gouv.fr",
    "tube.p2p.legal",
    "tube.p3x.de",
    "tube.rebellion.global",
    "tube.reseau-canope.fr",
    "tube.rsi.cnr.it",
    "tube.sasek.tv",
    "tube.shela.nu",
    "tube.sp-codes.de",
    "tube.taz.de",
    "tube.tchncs.de",
    "tube.thechangebook.org",
    "tube.tinfoil-hat.net",
    "tube.undernet.uy",
    "tube.virtuelle-ph.at",
    "tube.waag.org",
    "tubefree.org",
    "tv.cctv.com",
    "tv.jtbc.co.kr",
    "tv.nate.com",
    "tv.nrksuper.no",
    "tv.pirati.cz",
    "tv.santic-zombie.ru",
    "tvanouvelles.ca",
    "tvo.org",
    "tvopen.gr",
    "tvp.pl",
    "u2be.ovh",
    "ufasofilmebi.net",
    "ultimedia.com",
    "universal-music.de",
    "urbanists.video",
    "urplay.se",
    "urskola.se",
    "uvp.apa.at",
    "v.basspistol.org",
    "v.qq.com",
    "vbox7.com",
    "vhsky.cz",
    "vid.amat.us",
    "vid.freedif.org",
    "vid.ly",
    "vid.northbound.online",
    "video.anartist.org",
    "video.asgardius.company",
    "video.audiovisuel-participatif.org",
    "video.blast-info.fr",
    "video.canadiancivil.com",
    "video.davduf.net",
    "video.dragoncat.org",
    "video.dresden.network",
    "video.dronegeneration.xyz",
    "video.echelon.pl",
    "video.edu.nl",
    "video.europalestine.com",
    "video.expiredpopsicle.com",
    "video.fraxoweb.com",
    "video.gamerstavern.online",
    "video.hoou.de",
    "video.igem.org",
    "video.irem.univ-paris-diderot.fr",
    "video.kenh14.vn",
    "video.lemediatv.fr",
    "video.lern.link",
    "video.liberta.vip",
    "video.linux.it",
    "video.lqdn.fr",
    "video.lundi.am",
    "video.marcorennmaus.de",
    "video.medienzentrum-harburg.de",
    "video.megaphone.news",
    "video.mondoweiss.net",
    "video.nest.com",
    "video.nyc",
    "video.omniatv.com",
    "video.osgeo.org",
    "video.pavel-english.ru",
    "video.pcf.fr",
    "video.qlub.social",
    "video.rijnijssel.nl",
    "video.riquy.dev",
    "video.sadrarin.com",
    "video.tedomum.net",
    "video.telemillevaches.net",
    "video.triplea.fr",
    "video.ut0pia.org",
    "videoarchive.wawax.info",
    "videocampus.sachsen.de",
    "videos-libr.es",
    "videos.capitoledulibre.org",
    "videos.cemea.org",
    "videos.domainepublic.net",
    "videos.draculo.net",
    "videos.erg.be",
    "videos.globenet.org",
    "videos.irrelevant.me.uk",
    "videos.lescommuns.org",
    "videos.pair2jeux.tube",
    "videos.scanlines.xyz",
    "videos.shmalls.pw",
    "videos.trom.tf",
    "videos.yeswiki.net",
    "videotheque.uness.fr",
    "vidyard.com",
    "virtual-girls-are.definitely-for.me",
    "visir.is",
    "vod.newellijay.tv",
    "vod.sooplive.com",
    "vods.moonbunny.cafe",
    "volej.tv",
    "washingtonpost.com",
    "watch.makearmy.io",
    "watch.monerotalk.live",
    "watch.thechosen.tv",
    "wdrmaus.de",
    "weather.com",
    "webofstories.com",
    "weibo.cn",
    "weverse.io",
    "wiwi.video",
    "www3.nhk.or.jp",
    "xxivproduction.video",
    "yaktube.yakhub.com.tr",
    "yfanefa.com",
    "youreporter.it",
    "youtube-nocookie.com",
    "zapiks.com",
    "zappiens.br",
    "zdfheute.de",
    # Live-verified Wave 3 expansion (yt-dlp revival, PeerTube, open-video, social)
    "5-tv.ru",
    "aipi.video",
    "all.electric.kitchen",
    "alternatywa.fedihost.io",
    "alterscope.fr",
    "anarchy.tube",
    "andyrush.fedihost.io",
    "angelsoft.angellive.ru",
    "apertatube.net",
    "apollo.lanofthedead.xyz",
    "app.screencastify.com",
    "arc-a-7-cordes.fr",
    "archive.fosdem.org",
    "arkm.tv",
    "astrotube-ufe.obspm.fr",
    "astrotube.obspm.fr",
    "ballhaus.media",
    "bark.video",
    "battlepenguin.video",
    "beardedtek.net",
    "bee-tube.fr",
    "bellestudio.org",
    "benslightofday.com",
    "biblion.refchat.net",
    "bideoteka.eus",
    "bonn.video",
    "bravotv.com",
    "brioco.live",
    "c-tube.c-base.org",
    "c3kurze.tv",
    "canal.bizarro.cc",
    "canal.facil.services",
    "cec-ptube.mpu.edu.mo",
    "cellebrite.com",
    "cfnumerique.tv",
    "codec.au",
    "communitymedia.video",
    "content.haacksnetworking.org",
    "content.wissen-ist-relevant.com",
    "coverr.co",
    "crank.recoil.org",
    "creemoseducacioninclusiva.uma.es",
    "crystalstream.mk16.de",
    "cumraci.tv",
    "d.tube",
    "dagbladet.no",
    "dalliance.network",
    "dangly.parts",
    "di.se",
    "djtv.es",
    "dreamspace.video",
    "dreiecksnebel.alex-detsch.de",
    "dud-video.inf.tu-dresden.de",
    "dudelike.wtf",
    "edflix.nl",
    "elltube.gr",
    "eloquer.de",
    "emeryxp.fedihost.io",
    "etube.cnull.net",
    "eu.bbcollab.com",
    "euskirchen.video",
    "faf.watch",
    "fau.tv",
    "fedi.video",
    "film.k-prod.fr",
    "filmspace.lightcurvefilms.com",
    "fire.itwien.net",
    "flimmerstunde.moellus.net",
    "flipboard.video",
    "fontube.fr",
    "foss.video",
    "fotogramas.politicaconciencia.org",
    "franceinfo.fr",
    "garr.tv",
    "glan.no",
    "gnulinux.tube",
    "greatview.video",
    "gultsch.video",
    "hauntshadetube.nl",
    "hitchtube.fr",
    "hive-tube.f5.htw-berlin.de",
    "homoplaza.tv",
    "hosers.isurf.ca",
    "hpstube.fr",
    "hse.de",
    "ibbwstream.schule-bw.de",
    "ifunny.co",
    "igmetall-video.de",
    "imgur.io",
    "intratube-u25541.vm.elestio.app",
    "irrsinn.video",
    "jnuk-peertube-u52747.vm.elestio.app",
    "jnuk.media",
    "johnydeep.net",
    "joj.foundation",
    "kadras.live",
    "kika.de",
    "kino.kompot.si",
    "kinowolnosc.pl",
    "kodcast.com",
    "komitid.tv",
    "kotikoff.net",
    "kviz.leemoon.network",
    "learn.microsoft.com",
    "leffler.video",
    "librepoop.de",
    "libretube.ru",
    "literatube.com",
    "lounges.monster",
    "lucarne.balsamine.be",
    "m4sport.hu",
    "mavofilms.video",
    "media.caladona.org",
    "media.chch.it",
    "media.cooleysekula.net",
    "media.emacsconf.org",
    "media.freifunk.net",
    "media.fsfe.org",
    "media.gzevd.de",
    "media.inno3.eu",
    "media.interior.edu.uy",
    "media.nolog.cz",
    "media.notfunk.radio",
    "media.opendigital.info",
    "media.outline.rocks",
    "media.privacyinternational.org",
    "media.smz-ma.de",
    "media.undeadnetwork.de",
    "media.xiph.org",
    "media.zat.im",
    "medias.debrouillonet.org",
    "medias.pingbase.net",
    "mediasetinfinity.mediaset.it",
    "mediatn.cms.nova.cz",
    "merci-la-police.fr",
    "mirar.comun.red",
    "mirtube.ru",
    "mixkit.co",
    "monitor.grossermensch.eu",
    "mosk.tube",
    "mplayer.demouliere.eu",
    "ms.nf",
    "murduk.thundercleess.com",
    "mv.vannilla.org",
    "my.mail.ru",
    "myspace.com",
    "mytube.kn-cloud.de",
    "nbcolympics.com",
    "neat.tube",
    "neon.cybre.stream",
    "neshweb.tv",
    "nightshift.minnix.dev",
    "nyltube.nylarea.com",
    "odysee.tv",
    "oetube.service.tib.eu",
    "onair.sbs",
    "ondemandkorea.com",
    "onlyeddie.net",
    "open.movie",
    "openmedia.edunova.it",
    "opsis.kyanos.one",
    "oslo.kommunetv.no",
    "ourtube.africa",
    "p-js.efg-ober-ramstadt.de",
    "p.nintendojo.fr",
    "p2b3.n0tja.com",
    "pablo.tube",
    "pbssocal.org",
    "pbvideo.ru",
    "peer.acidfog.com",
    "peer.pvddhhnk.nl",
    "peer.raise-uav.com",
    "peer.tube",
    "peerate.fr",
    "peertube-demo.lern.link",
    "peertube-ecogather-u20874.vm.elestio.app",
    "peertube.0011.lt",
    "peertube.1312.media",
    "peertube.1984.cz",
    "peertube.30p87.de",
    "peertube.aegrel.ee",
    "peertube.alpaga-libre.fr",
    "peertube.amicale.net",
    "peertube.anasodon.com",
    "peertube.anduin.net",
    "peertube.apse-asso.fr",
    "peertube.arknet.media",
    "peertube.artica.center",
    "peertube.astrolabe.coop",
    "peertube.atilla.org",
    "peertube.atsuchan.page",
    "peertube.aukfood.net",
    "peertube.awit.at",
    "peertube.baptistentiel.nl",
    "peertube.baucum.me",
    "peertube.bbrks.me",
    "peertube.behostings.net",
    "peertube.bgeneric.net",
    "peertube.bildung-ekhn.de",
    "peertube.birner.cloud",
    "peertube.blablalinux.be",
    "peertube.blindskeleton.one",
    "peertube.boc47.org",
    "peertube.boger.dev",
    "peertube.ch",
    "peertube.chickenmunt.com",
    "peertube.chuggybumba.com",
    "peertube.cipherbliss.com",
    "peertube.cloud.nerdraum.de",
    "peertube.cloud.sans.pub",
    "peertube.cloud68.co",
    "peertube.cluster.wtf",
    "peertube.codeheap.dev",
    "peertube.communecter.org",
    "peertube.conangle.org",
    "peertube.cpy.re",
    "peertube.craftum.pl",
    "peertube.crazy-to-bike.de",
    "peertube.csparker.co.uk",
    "peertube.ctseuro.com",
    "peertube.cube4fun.net",
    "peertube.dair-institute.org",
    "peertube.dansu.org",
    "peertube.dc.pini.fr",
    "peertube.deadpilots.net",
    "peertube.demonix.fr",
    "peertube.designersethiques.org",
    "peertube.desmu.fr",
    "peertube.dk",
    "peertube.doronichi.com",
    "peertube.duckarmada.moe",
    "peertube.dynlinux.io",
    "peertube.eom.dev",
    "peertube.ethibox.fr",
    "peertube.eticadigital.eu",
    "peertube.eu.org",
    "peertube.european-pirates.eu",
    "peertube.euskarabildua.eus",
    "peertube.f-si.org",
    "peertube.ferox.cc",
    "peertube.fifthdread.com",
    "peertube.fourangrydachshunds.nohost.me",
    "peertube.funkfeuer.at",
    "peertube.futo.org",
    "peertube.gaialabs.ch",
    "peertube.gd-events.fr",
    "peertube.geekgalaxy.fr",
    "peertube.giftedmc.com",
    "peertube.giz.berlin",
    "peertube.graafschapcollege.nl",
    "peertube.gravitywell.xyz",
    "peertube.gsugambit.com",
    "peertube.guillaumeleguen.xyz",
    "peertube.guiofamily.fr",
    "peertube.gymnasium-ditzingen.de",
    "peertube.gyoo.ca",
    "peertube.hackerfoo.com",
    "peertube.hacktech.dev",
    "peertube.hameln.social",
    "peertube.headcrashing.eu",
    "peertube.heraut.eu",
    "peertube.hethapsishuis.nl",
    "peertube.inparadise.se",
    "peertube.interhop.org",
    "peertube.intrapology.com",
    "peertube.it-arts.net",
    "peertube.jackbot.fr",
    "peertube.jameszeng.work",
    "peertube.jarmvl.net",
    "peertube.jimmy-b.se",
    "peertube.jmsquared.net",
    "peertube.joas.fr",
    "peertube.jussak.net",
    "peertube.kaleidos.net",
    "peertube.katholisch.social",
    "peertube.keazilla.net",
    "peertube.keisanki.net",
    "peertube.klaewyss.fr",
    "peertube.klemtu.ca",
    "peertube.kleph.eu",
    "peertube.kuenet.ch",
    "peertube.kx.studio",
    "peertube.lab.how",
    "peertube.lagvoid.com",
    "peertube.lanterne-rouge.info",
    "peertube.laveinal.cat",
    "peertube.le-cem.com",
    "peertube.lhc.net.br",
    "peertube.libretic.fr",
    "peertube.lightnode.ru",
    "peertube.linuxrocks.online",
    "peertube.liodie.fr",
    "peertube.livespotting.com",
    "peertube.louisematic.site",
    "peertube.luanti.ru",
    "peertube.luga.at",
    "peertube.lykle.stellarhosted.com",
    "peertube.m2.nz",
    "peertube.magdowski.de",
    "peertube.makotoworkshop.org",
    "peertube.manalejandro.com",
    "peertube.marcelsite.com",
    "peertube.marienschule.de",
    "peertube.marud.fr",
    "peertube.meditationsteps.org",
    "peertube.metalbanana.net",
    "peertube.metalhorreur.fr",
    "peertube.miguelcr.me",
    "peertube.miniwue.de",
    "peertube.mit.edu",
    "peertube.mitikas.de",
    "peertube.mpu.edu.mo",
    "peertube.musicstudio.pro",
    "peertube.naln1.ca",
    "peertube.nashitut.ru",
    "peertube.netlogon.dk",
    "peertube.nextcloud.com",
    "peertube.nicolastissot.fr",
    "peertube.nighty.name",
    "peertube.nomagic.uk",
    "peertube.nordicanimism.com",
    "peertube.officebot.io",
    "peertube.on6zq.be",
    "peertube.ontomy.tv",
    "peertube.openrightsgroup.org",
    "peertube.pineappleman.ynh.fr",
    "peertube.pix-n-chill.fr",
    "peertube.plataformess.org",
    "peertube.pnpde.social",
    "peertube.pogmom.me",
    "peertube.protagio.org",
    "peertube.public.cat",
    "peertube.qontinuum.space",
    "peertube.quasarke.net",
    "peertube.r5c3.fr",
    "peertube.ra.no",
    "peertube.rainbowswingers.net",
    "peertube.rosariabooks.com",
    "peertube.rougevertbleu.tv",
    "peertube.rural-it.org",
    "peertube.sarg.dev",
    "peertube.scd31.com",
    "peertube.sct.pf",
    "peertube.sensin.eu",
    "peertube.servserv.net",
    "peertube.shi4home.com",
    "peertube.shir.one",
    "peertube.sieprawski.pl",
    "peertube.sinistraverso.org",
    "peertube.sironi.xyz",
    "peertube.sjml.de",
    "peertube.skorpil.cz",
    "peertube.snarkytechlab.com",
    "peertube.snyssen.be",
    "peertube.socinfo.fr",
    "peertube.solidev.net",
    "peertube.stattzeitung.org",
    "peertube.staudt.bayern",
    "peertube.sushi.ynh.fr",
    "peertube.swarm.solvingmaz.es",
    "peertube.swrs.net",
    "peertube.takeko.cyou",
    "peertube.tallulah.fi",
    "peertube.talnerds.de",
    "peertube.tech",
    "peertube.teftera.com",
    "peertube.terranout.mine.nu",
    "peertube.teutronic-services.de",
    "peertube.th3rdsergeevich.xyz",
    "peertube.tiennot.net",
    "peertube.tn",
    "peertube.touhoppai.moe",
    "peertube.treffler.cloud",
    "peertube.tspu.ru",
    "peertube.un-ihe.org",
    "peertube.underworld.fr",
    "peertube.v1.root42.de",
    "peertube.vapronva.pw",
    "peertube.viviers-fibre.net",
    "peertube.weindl.biz",
    "peertube.wheelsbot.dev",
    "peertube.wirenboard.com",
    "peertube.wivodaim.ch",
    "peertube.wumato.de",
    "peertube.wvs.schule",
    "peertube.xn--gribschi-o4a.ch",
    "peertube.xwiki.com",
    "peertube.zalasur.media",
    "peertube.zergy.net",
    "peertube.zmuuf.org",
    "peertube.zveronline.ru",
    "peertube2.assomption.bzh",
    "peertube3.cpy.re",
    "peertube33.ethibox.fr",
    "peertubevdb.de",
    "pfideo.pfriedma.org",
    "piraten.space",
    "play.cotv.org.br",
    "play.dfri.se",
    "play.funk.net",
    "play.kontrabanda.net",
    "play.rejas.se",
    "player.glomex.com",
    "ploux.freeboxos.fr",
    "plus.nasa.gov",
    "pod.u-pec.fr",
    "pod.unistra.fr",
    "pon.tv",
    "portal.digilab.nfa.cz",
    "praxis.tube",
    "prtb.komaniya.work",
    "prunedeprune.fr",
    "pt.crystalsky.dev",
    "pt.erb.pw",
    "pt.gogreenit.net",
    "pt.huegelstein.eu",
    "pt.ilyamikcoder.com",
    "pt.irnok.net",
    "pt.lnklnx.com",
    "pt.minhinprom.ru",
    "pt.oops.wtf",
    "pt.rikkalab.net",
    "pt.sarahgebauer.com",
    "pt.scrunkly.cat",
    "pt01.lehrerfortbildung-bw.de",
    "ptb.ndu.wtf",
    "publicvideo.nl",
    "puhutv.com",
    "punktube.net",
    "puppet.zone",
    "qtube.qlyoung.net",
    "raiders.com",
    "rainews.it",
    "raptube.antipub.org",
    "refuznik.video",
    "regarder.sans.pub",
    "ribbit.pitools.org",
    "sc07.tv",
    "screenrec.com",
    "see.ellipsenpark.de",
    "see.lab148.xyz",
    "seka.pona.la",
    "senate.gov",
    "sermons.luctorcrc.org",
    "sfba.video",
    "skeptikon.fr",
    "skilltech.tube",
    "skiptube.redskip.sbs",
    "smartcity.tube",
    "snipesearch.video",
    "sonyliv.com",
    "sovran.video",
    "sports.cntv.cn",
    "stream.22x22.ru",
    "stream.antv.abyaya.la",
    "stream.conesphere.cloud",
    "stream.edmonson.kyschools.us",
    "stream.homelab.gabb.fr",
    "stream.indieagora.com",
    "stream.litera.tools",
    "stream.messerli.ch",
    "stream.nuemedia.se",
    "stream.uxd.uni-bamberg.de",
    "stvr.sk",
    "subscribeto.me",
    "swannrack.tv",
    "syfy.com",
    "systemofchips.net",
    "taclive.takeachance.studio",
    "tempbeefgoofing.fedihost.io",
    "thenewoil.tv",
    "tiktube.com",
    "titannebula.com",
    "trentontube.trentonhoshiko.com",
    "tube-action-educative.apps.education.fr",
    "tube-education-physique-et-sportive.apps.education.fr",
    "tube-institutionnel.apps.education.fr",
    "tube-maternelle.apps.education.fr",
    "tube.absturz.net",
    "tube.alff.xyz",
    "tube.alphonso.fr",
    "tube.anjara.eu",
    "tube.arthack.nz",
    "tube.articfox.cc",
    "tube.asmu.ru",
    "tube.asulia.fr",
    "tube.attyc.de",
    "tube.azbyka.ru",
    "tube.balamb.fr",
    "tube.baraans-corner.de",
    "tube.benzo.online",
    "tube.bit-friends.de",
    "tube.bitsnbytes.dev",
    "tube.boneste.ch",
    "tube.bstly.de",
    "tube.buchstoa-tv.at",
    "tube.calculate.social",
    "tube.cchgeu.ru",
    "tube.chispa.fr",
    "tube.cms.garden",
    "tube.cnr.it",
    "tube.collver.biz",
    "tube.communia.org",
    "tube.contactsplus.live",
    "tube.cosmicflow.space",
    "tube.crapaud-fou.org",
    "tube.cyano.at",
    "tube.dahedo.de",
    "tube.dddug.in",
    "tube.destiny.boats",
    "tube.devwithzachary.com",
    "tube.dirt.social",
    "tube.distrilab.fr",
    "tube.drimplausible.com",
    "tube.dt-miet.ru",
    "tube.edufor.me",
    "tube.elemac.fr",
    "tube.extinctionrebellion.fr",
    "tube.f3a.net",
    "tube.fantastic-rolls.fr",
    "tube.fdn.fr",
    "tube.fediverse.at",
    "tube.felinn.org",
    "tube.foi.hr",
    "tube.friloux.me",
    "tube.froth.zone",
    "tube.fstpn.eu",
    "tube.fulda.social",
    "tube.funfacts.de",
    "tube.funil.de",
    "tube.g4rf.net",
    "tube.gaiac.io",
    "tube.gen-europe.org",
    "tube.ghk-academy.info",
    "tube.grap.coop",
    "tube.graz.social",
    "tube.grin.hu",
    "tube.gryf-kujawy.pl",
    "tube.hamakor.org.il",
    "tube.hamdorf.org",
    "tube.helpsolve.org",
    "tube.hoga.fr",
    "tube.homecomputing.fr",
    "tube.hunter.camera",
    "tube.hunterjozwiak.com",
    "tube.informatique.u-paris.fr",
    "tube.inlinestyle.it",
    "tube.interhacker.space",
    "tube.interior.edu.uy",
    "tube.jeena.net",
    "tube.kaiserflur.de",
    "tube.kdy.ch",
    "tube.kersnikova.org",
    "tube.kicou.info",
    "tube.kotocoop.org",
    "tube.kotur.org",
    "tube.koweb.fr",
    "tube.kx-home.su",
    "tube.lab.nrw",
    "tube.labus.life",
    "tube.leetdreams.ch",
    "tube.leshley.ca",
    "tube.libre.gal",
    "tube.liftedpixel.net",
    "tube.magaflix.fr",
    "tube.mathe.social",
    "tube.mc-thomas3.de",
    "tube.mcld.eu",
    "tube.me.jon-e.net",
    "tube.mgppu.ru",
    "tube.midwaytrades.com",
    "tube.move-it-online.net",
    "tube.nestor.coop",
    "tube.nopescope.ch",
    "tube.nox-rhea.org",
    "tube.nuages.cloud",
    "tube.octaplex.net",
    "tube.onlinekirche.net",
    "tube.opentech-auc.org",
    "tube.org.il",
    "tube.parinux.org",
    "tube.penzberg.me",
    "tube.picasoft.net",
    "tube.pilgerweg-21.de",
    "tube.pmj.rocks",
    "tube.polytech-reseau.org",
    "tube.pompat.us",
    "tube.portes-imaginaire.org",
    "tube.raccoon.quest",
    "tube.rdan.net",
    "tube.retronerd.at",
    "tube.rfc1149.net",
    "tube.rhythms-of-resistance.org",
    "tube.risedsky.ovh",
    "tube.rooty.fr",
    "tube.sador.me",
    "tube.safegrow.eu",
    "tube.schule.social",
    "tube.sebastix.social",
    "tube.sekretaerbaer.net",
    "tube.sinux.pl",
    "tube.solidairesfinancespubliques.org",
    "tube.swee.codes",
    "tube.switch.ch",
    "tube.systerserver.net",
    "tube.t-dose.org",
    "tube.taker.fr",
    "tube.teckids.org",
    "tube.the-morpheus.de",
    "tube.tilera.xyz",
    "tube.transgirl.fr",
    "tube.traydent.info",
    "tube.tylerdavis.xyz",
    "tube.ullihome.de",
    "tube.unif.app",
    "tube.utzer.de",
    "tube.verysocial.nl",
    "tube.vikezor.click",
    "tube.vrpnet.org",
    "tube.webcontact.de",
    "tube.whatsgoingdom.de",
    "tube.xn--baw-joa.social",
    "tube.xrtv.nl",
    "tube.yahweasel.com",
    "tube.yourdata.network",
    "tube.zendit.digital",
    "tubedu.org",
    "tubitv.com",
    "tubocatodico.bida.im",
    "tubulus.openlatin.org",
    "tututu.tube",
    "tuvideo.txs.es",
    "tv.404again.com",
    "tv.atmx.ca",
    "tv.cuates.net",
    "tv.dilstories.com",
    "tv.dyne.org",
    "tv.filmfreedom.net",
    "tv.hs3.pl",
    "tv.kiba.be",
    "tv.lumbung.space",
    "tv.maechler.cloud",
    "tv.manuelmaag.de",
    "tv.naturceredigion.cymru",
    "tv.nizika.tv",
    "tv.ruesche.de",
    "tv.solarpunk.land",
    "tv.terrapreta.org.br",
    "tv.undersco.re",
    "tv.ursal.nl",
    "tvc.ru",
    "tvculturaviva.org.br",
    "tvox.ru",
    "uk.flerf.to",
    "utube.ro",
    "v.kretschmann.social",
    "v.ocsf.in",
    "v.rakow.pl",
    "vamzdis.group.lt",
    "varis.tv",
    "veoh.com",
    "vhs.absturztau.be",
    "viaggi.corriere.it",
    "vid.beesbuzz.biz",
    "vid.cthos.dev",
    "vid.cult9.xyz",
    "vid.fbxl.net",
    "vid.hspoz.pl",
    "vid.meow.boutique",
    "vid.mkp.ca",
    "vid.pathsecho.quest",
    "vid.pretok.tv",
    "vid.prometheus.systems",
    "vid.shadowkat.net",
    "vid.suqu.be",
    "vid.y-y.li",
    "vid.zeroes.ca",
    "videakid.hu",
    "video-api.wsj.com",
    "video.1146.nohost.me",
    "video.2bpencil.online",
    "video.383.su",
    "video.admtz.fr",
    "video.ados.accoord.fr",
    "video.adullact.org",
    "video.airikr.me",
    "video.akk.moe",
    "video.aldeapucela.org",
    "video.alpinechain.xyz",
    "video.altertek.org",
    "video.amassaro.eu",
    "video.amiga-ng.org",
    "video.anaproy.nl",
    "video.angrynerdspodcast.nl",
    "video.app.nexedi.net",
    "video.apz.fi",
    "video.asonix.dog",
    "video.bashdays.ru",
    "video.benetou.fr",
    "video.bilecik.edu.tr",
    "video.bl.ag",
    "video.blinkyparts.com",
    "video.blois.fr",
    "video.blueline.mg",
    "video.botconf.eu",
    "video.canc.at",
    "video.cat-jump.xyz",
    "video.catgirl.biz",
    "video.cats-home.net",
    "video.causa-arcana.com",
    "video.chasmcity.net",
    "video.chbmeyer.de",
    "video.cnil.fr",
    "video.cnnumerique.fr",
    "video.cnr.it",
    "video.coales.co",
    "video.colibris-outilslibres.org",
    "video.collectifpinceoreilles.com",
    "video.consultatron.com",
    "video.coop",
    "video.copinmalin.top",
    "video.csc49.fr",
    "video.d20.social",
    "video.diachron.net",
    "video.digisprong.be",
    "video.dlearning.nl",
    "video.drcassone.com",
    "video.echirolles.fr",
    "video.eientei.org",
    "video.eleuthera.it",
    "video.elfhosted.com",
    "video.ellijaymakerspace.org",
    "video.emergeheart.info",
    "video.fabriquedelatransition.fr",
    "video.fassberg.app",
    "video.fedihost.co",
    "video.firehawk-systems.com",
    "video.folkdata.se",
    "video.fox-romka.ru",
    "video.franzgraf.de",
    "video.fredix.xyz",
    "video.fuss.bz.it",
    "video.gangneux.net",
    "video.gemeinde-pflanzen.net",
    "video.graine-pdl.org",
    "video.gresille.org",
    "video.gustavlindqvist.se",
    "video.hacklab.fi",
    "video.hammons.llc",
    "video.hardlimit.com",
    "video.heathenlab.net",
    "video.igloo.hosting",
    "video.index.ngo",
    "video.infiniteloop.tv",
    "video.internet-czas-dzialac.pl",
    "video.iphodase.fr",
    "video.ipng.ch",
    "video.ironsysadmin.com",
    "video.itsmy.social",
    "video.jacen.moe",
    "video.jadin.me",
    "video.joostrekveld.net",
    "video.k2pk.com",
    "video.kamloops.social",
    "video.katehildenbrand.com",
    "video.kopp-verlag.de",
    "video.kuba-orlik.name",
    "video.kultur-b-digital.de",
    "video.lanceurs-alerte.fr",
    "video.latavernedejohnjohn.fr",
    "video.latribunedelart.com",
    "video.laurahargreaves.com",
    "video.lavolte.net",
    "video.leiwand.space",
    "video.lernado-base.ru",
    "video.linc.systems",
    "video.linuxmatters.net",
    "video.linuxtrent.it",
    "video.livecchi.cloud",
    "video.lono.space",
    "video.lowtechlab.org",
    "video.lykledevries.nl",
    "video.macver.org",
    "video.manu.quebec",
    "video.martin-riedl.de",
    "video.mateuaguilo.com",
    "video.matomocamp.org",
    "video.mendoresist.org",
    "video.mikepj.dev",
    "video.mobile-adenum.fr",
    "video.monsieurbidouille.fr",
    "video.mpei.ru",
    "video.mttv.it",
    "video.mxtthxw.art",
    "video.na-prostem.si",
    "video.ndqsphub.org",
    "video.neliger.com",
    "video.nesven.eu",
    "video.ngi.eu",
    "video.niboe.info",
    "video.nintendolesite.com",
    "video.no707.space",
    "video.nomadische-erzaehlkunst.de",
    "video.off-investigation.fr",
    "video.offgridcom.net",
    "video.olos311.org",
    "video.onjase.quebec",
    "video.openriver.net",
    "video.opensourcesociety.net",
    "video.openstudio.su",
    "video.ourcommon.cloud",
    "video.outputarts.com",
    "video.pa3weg.nl",
    "video.passageenseine.fr",
    "video.patiosocial.es",
    "video.pcgaldo.com",
    "video.ploss-ra.fr",
    "video.podur.org",
    "video.pop.coop",
    "video.procolix.eu",
    "video.pronkiewicz.pl",
    "video.publicspaces.net",
    "video.r3s.nrw",
    "video.radiodar.ru",
    "video.raft-network.one",
    "video.rastapuls.com",
    "video.reimu.info",
    "video.resolutions.it",
    "video.retroedge.tech",
    "video.rhizome.org",
    "video.root66.net",
    "video.rs-einrich.de",
    "video.rubdos.be",
    "video.sadmin.io",
    "video.sbo.systems",
    "video.seasonsofjason.com",
    "video.selea.se",
    "video.sethgoldstein.me",
    "video.sharebright.net",
    "video.sidh.bzh",
    "video.silex.me",
    "video.simplex-software.ru",
    "video.snug.moe",
    "video.software-fuer-engagierte.de",
    "video.sorokin.music",
    "video.sotamedia.org",
    "video.starysacz.um.gov.pl",
    "video.stevesworld.co",
    "video.strathspey.org",
    "video.strona-czynna.pl",
    "video.stwst.at",
    "video.systems.cogsys.wiai.uni-bamberg.de",
    "video.taboulisme.com",
    "video.terrestris.nl",
    "video.thepolarbear.co.uk",
    "video.tierslieux.re",
    "video.tkz.es",
    "video.tmmd.club",
    "video.turbo-kermis.fr",
    "video.unige.it",
    "video.uweb.ch",
    "video.valme.io",
    "video.veen.world",
    "video.veloma.org",
    "video.versammeln-antirassismus.org",
    "video.vhs.social",
    "video.vide.li",
    "video.vyzu.net",
    "video.windfluechter.org",
    "video.writeas.org",
    "video.xorp.hu",
    "video.zonawarpa.it",
    "video.zonepl.net",
    "video2.jigmedatse.com",
    "videomachine.eu",
    "videos-passages.huma-num.fr",
    "videos.2mg.club",
    "videos.adhocmusic.com",
    "videos.alamaisondulibre.org",
    "videos.alexhyett.com",
    "videos.apprendre-delphi.fr",
    "videos.avency.de",
    "videos.coletivos.org",
    "videos.conferences-gesticulees.net",
    "videos.courat.fr",
    "videos.danksquad.org",
    "videos.devteams.at",
    "videos.elenarossini.com",
    "videos.enisa.europa.eu",
    "videos.evoludata.com",
    "videos.explain-it.org",
    "videos.fairetilt.co",
    "videos.fsci.in",
    "videos.gainorway.com",
    "videos.gamercast.net",
    "videos.gamolf.fr",
    "videos.geo-ict.nl",
    "videos.gianmarco.gg",
    "videos.hack2g2.fr",
    "videos.ijug.eu",
    "videos.ikacode.com",
    "videos.im.allmendenetz.de",
    "videos.iut-orsay.fr",
    "videos.jacksonchen666.com",
    "videos.john-livingston.fr",
    "videos.kaz.bzh",
    "videos.keyedlimepie.org",
    "videos.koumoul.com",
    "videos.lacontrevoie.fr",
    "videos.laliguepaysdelaloire.org",
    "videos.librescrum.org",
    "videos.luke.killarny.net",
    "videos.miliukhin.xyz",
    "videos.miolo.org",
    "videos.olfsoftware.fr",
    "videos.parleur.net",
    "videos.projets-libres.org",
    "videos.qwast-gis.com",
    "videos.rights.ninja",
    "videos.ritimo.org",
    "videos.sabbai.one",
    "videos.shendrick.net",
    "videos.solomon.tech",
    "videos.spacebar.ca",
    "videos.squat.net",
    "videos.stackgui.de",
    "videos.supertuxkart.net",
    "videos.tcit.fr",
    "videos.thegreenwizard.win",
    "videos.triceraprog.fr",
    "videos.triplebit.net",
    "videos.trucs-de-developpeur-web.fr",
    "videos.tusnio.me",
    "videos.ubuntu-paris.org",
    "videos.v4rg.io",
    "videoteca.ibict.br",
    "videoteca.kenobit.it",
    "videotvlive.nemethstarproductions.eu",
    "videowisent.maw.best",
    "vids.stary.pc.pl",
    "vids.tekdmn.me",
    "vidz.dou.bet",
    "viste.pt",
    "vod.communitybroadcasting.uk",
    "vod.jtbc.co.kr",
    "vods.198x.eu",
    "vstation.hsu.edu.hk",
    "vulgarisation-informatique.fr",
    "vv.rdgx.fr",
    "watch.2mr.social",
    "watch.cloudflarestream.com",
    "watch.easya.solutions",
    "watch.eeg.cl.cam.ac.uk",
    "watch.imthehumanoid.xyz",
    "watch.linuxrenaissance.com",
    "watch.nuked.social",
    "watch.ocaml.org",
    "watch.otherwise.one",
    "watch.softinio.com",
    "watch.tacticaltech.org",
    "watch.traubeminze.xyz",
    "webtv.univ-lille.fr",
    "webtv.vandoeuvre.net",
    "wtfayla.com",
    "yaba.bayliss.ai",
    "yappy.media",
    "yawawi.com",
    "yiny.org",
    "ysm.info",
    "yt.orokoro.ru",
    "yuitobe.wikiwiki.li",
    "zapiks.fr",
    "zensky-pj.com",
    "zentube.org",
    "zhihu.com",
    # Live-verified Wave 4 expansion (PeerTube, PBS, broadcast, sports, open archives, audio/podcast)
    "0ch.tv",
    "6abc.com",
    "810video.com",
    "acast.com",
    "ace-deec.inspe-bretagne.fr",
    "acfun.cn",
    "ai-stage1.ph-burgenland.at",
    "allav.me",
    "anchor.fm",
    "apathy.tv",
    "api.simplecast.com",
    "app.idagio.com",
    "ardaudiothek.de",
    "arnautube.castellvirtual.com",
    "arte.tv",
    "atlutd.com",
    "au.bbcollab.com",
    "audioboom.com",
    "audiodraft.com",
    "audius.co",
    "audycje.tokfm.pl",
    "austinfc.com",
    "av.giplt.nl",
    "av.tib.eu",
    "avone.me",
    "bandlab.com",
    "barrons.com",
    "bedheadbernie.net",
    "bewegte-bilder.berlin",
    "bideoak.zeorri.eus",
    "bigcitytv.de",
    "bobine.ciebicyclette.fr",
    "bog.watch",
    "bogmedia.org",
    "brown.hosted.panopto.com",
    "buehne-ptube.channel.org",
    "buscemi-nowka-peertube.fedihost.io",
    "businessinsider.com",
    "canti.kmeuh.fr",
    "caseyandbros.walker.id",
    "cbsnews.com",
    "cbssports.com",
    "cfmontreal.com",
    "chicagofirefc.com",
    "clip.place",
    "clips.regenpfeifer.net",
    "clyp.it",
    "coloradorapids.com",
    "columbuscrew.com",
    "cookscountry.com",
    "cooksillustrated.com",
    "criticalpast.com",
    "dalek.zone",
    "datagueule.framasoft.org",
    "dcunited.com",
    "den.wtf",
    "derby.fm",
    "deutschlandfunk.de",
    "dioxitube.com",
    "discovery.com",
    "disk.360.yandex.ru",
    "dissidencetv.video",
    "diynetwork.com",
    "dresden.ratstv.com",
    "duoplay.ee",
    "dvidshub.net",
    "dvojka.rozhlas.cz",
    "earthshiptv.nl",
    "egee.tv",
    "eggs.mu",
    "embed.videodelivery.net",
    "env-0499245.wc.reclaim.cloud",
    "epidemicsound.com",
    "evuo.online",
    "exo.tube",
    "extra.cz",
    "falkmx.ddns.net",
    "fast.wistia.net",
    "fccincinnati.com",
    "fcdallas.com",
    "fedtv.girolab.foo",
    "fettube.org",
    "fightforinfo.com",
    "film.fjerland.no",
    "fltr.media",
    "foodnetwork.com",
    "foodschmooze.org",
    "fox9.com",
    "francaisfacile.rfi.fr",
    "freedomtv.pro",
    "freetube.guomengyao.pw",
    "fstube.net",
    "furries.tube",
    "gabtoken.noho.st",
    "gade.o-k-i.net",
    "gallaghertube.com",
    "gegenstimme.tv",
    "goetterfunkentv.peertube-host.de",
    "gq.globo.com",
    "handcuffedgirls.me",
    "hearthis.at",
    "houstondynamofc.com",
    "html5-player.libsyn.com",
    "hypem.com",
    "iheart.com",
    "iheartpodcastnetwork.com",
    "intelligentia.tv",
    "intermiamicf.com",
    "itvplus.iiens.net",
    "jamendo.com",
    "jedynka.polskieradio.pl",
    "jiosaavn.com",
    "kaltura.com",
    "kinder.wdr.de",
    "kiwi.froggirl.club",
    "kulturbanause.video",
    "lafc.com",
    "lagalaxy.com",
    "lakupatukka.tunk.org",
    "lemonkitune.com",
    "lightchannel.tv",
    "live.oldskool.fi",
    "live.solari.com",
    "live.virtualabs.fr",
    "m.bbbdn.jp",
    "media.assassinate-you.net",
    "media.commonshub.social",
    "media.crcsuchitoto.com",
    "media.drgnz.club",
    "media.kimbook.cc",
    "media.neustadt-keller.de",
    "media.nsh.is",
    "media.repeat.is",
    "media.tildefriends.net",
    "media.vzst.nl",
    "mediathek.archivumapertum.org",
    "meshtube.net",
    "metro.cz",
    "micanal.encanarias.info",
    "minecraftvideos.net",
    "mix.video",
    "monster-siren.hypergryph.com",
    "monstercat.com",
    "motube.online",
    "mov.spc.org",
    "movie.nael-brun.com",
    "muenchen.tv",
    "muku.dk",
    "mypeer.tube",
    "mytube.pyramix.ca",
    "nadajemy.com",
    "svs.gsfc.nasa.gov",
    "nashvillesc.com",
    "nastub.cz",
    "ndr.de",
    "nekohacker.com",
    "new.godresource.com",
    "news.cctv.com",
    "newyorkredbulls.com",
    "novatube.net",
    "npr.org",
    "nrksuper.no",
    "nts.live",
    "nycfc.com",
    "ocfedtest.hosted.spacebear.ee",
    "oe1.orf.at",
    "oglobo.globo.com",
    "omny.fm",
    "omnycontent.com",
    "on-demand.wvia.org",
    "onenews.co.nz",
    "oneplace.com",
    "openbeelden.nl",
    "orlandocitysc.com",
    "outcast.am",
    "ovaltube.codinglab.ch",
    "oxygen.com",
    "p.efg-ober-ramstadt.de",
    "pbs.kixe.org",
    "peer.adalta.social",
    "peer.mrschneeball.xyz",
    "peer.tv",
    "peertube-ardlead-u29325.vm.elestio.app",
    "peertube-myvideos.de",
    "peertube-peertube.yovvpg.easypanel.host",
    "peertube.020.pl",
    "peertube.10mn.space",
    "peertube.2026.nook-luebeck.de",
    "peertube.21314.de",
    "peertube.9183672.xyz",
    "peertube.alexdebosnia.eu",
    "peertube.alexma.top",
    "peertube.anon-kenkai.com",
    "peertube.apo33.org",
    "peertube.archive.pocketnet.app",
    "peertube.arnhome.ovh",
    "peertube.bgzashtita.es",
    "peertube.bingo-ev.de",
    "peertube.boomjacky.art",
    "peertube.brian70.tw",
    "peertube.bubuit.net",
    "peertube.bunseed.org",
    "peertube.busana.lu",
    "peertube.carmin.tv",
    "peertube.cevn.io",
    "peertube.chrskly.net",
    "peertube.cif.su",
    "peertube.civl.cc",
    "peertube.cyber-tribal.com",
    "peertube.dixvaha.com",
    "peertube.evilmeow.com",
    "peertube.familleboisteau.fr",
    "peertube.fediversity.eu",
    "peertube.foxfam.club",
    "peertube.fr",
    "peertube.freenet.ru",
    "peertube.ghis94.ovh",
    "peertube.grambo.fr",
    "peertube.hayes.software",
    "peertube.helvetet.eu",
    "peertube.henrywithu.com",
    "peertube.home.x0r.fr",
    "peertube.immae.eu",
    "peertube.iridescent.nz",
    "peertube.iriseden.eu",
    "peertube.itsokayto.be",
    "peertube.jackz.me",
    "peertube.johntheserg.al",
    "peertube.kalua.im",
    "peertube.kat.directory",
    "peertube.kawateam.fr",
    "peertube.kevinperelman.com",
    "peertube.komunomo.fr",
    "peertube.lacambre.be",
    "peertube.latourbillonnante.fr",
    "peertube.lebenswert.social",
    "peertube.libertus.duckdns.org",
    "peertube.linagora.com",
    "peertube.ltnrkns.com",
    "peertube.macnemo.social",
    "peertube.magicstone.dev",
    "peertube.mauve.haus",
    "peertube.mdg-hamburg.de",
    "peertube.monicz.dev",
    "peertube.monlycee.net",
    "peertube.msal.ru",
    "peertube.my2007.net",
    "peertube.mygaia.org",
    "peertube.nadeko.net",
    "peertube.nightshvde.duckdns.org",
    "peertube.nudecri.unicamp.br",
    "peertube.offerman.com",
    "peertube.openculturas.org",
    "peertube.paahtimo.games",
    "peertube.paladyn.org",
    "peertube.palermo.nohost.me",
    "peertube.paul42.de",
    "peertube.piwalker.net",
    "peertube.pixnbits.de",
    "peertube.radres.xyz",
    "peertube.redgate.tv",
    "peertube.researchinstitute.at",
    "peertube.rezel.net",
    "peertube.ronin.org.ua",
    "peertube.s2s.video",
    "peertube.sbbz-luise.de",
    "peertube.sciphy.de",
    "peertube.se",
    "peertube.securelab.eu",
    "peertube.seitendan.com",
    "peertube.semperpax.com",
    "peertube.shadowfr69.eu",
    "peertube.simounet.net",
    "peertube.skbpunk.de",
    "peertube.smertrios.com",
    "peertube.socleo.org",
    "peertube.spv.sh",
    "peertube.swiecanski.eu",
    "peertube.tinksic.com",
    "peertube.turningheadsfilme.de",
    "peertube.vhack.eu",
    "peertube.videoformes.com",
    "peertube.vladexa.xyz",
    "peertube.weidensees.net",
    "peertube.weiling.de",
    "peertube.zell-mbc.com",
    "peertube.zerowasteplanet.com",
    "peertube322.pocketnet.app",
    "peertube331.pocketnet.app",
    "peertube900.pocketnet.app",
    "peripheria.video",
    "philadelphiaunion.com",
    "phoenixproject.group",
    "piapro.jp",
    "pinterest.ca",
    "piratentube.de",
    "pire.artisanlogiciel.net",
    "play-my.video",
    "play.dotlan.net",
    "play.mittdata.se",
    "player.fm",
    "player.megaphone.fm",
    "player.simplecast.com",
    "podcasts.apple.com",
    "podchaser.com",
    "polskieradio24.pl",
    "portal.knme.org",
    "posson.me",
    "prtb95.dhooge.fr",
    "pt.bsuir.by",
    "pt.netcraft.ch",
    "pt.opensourceisawesome.com",
    "pt.pube.tk",
    "pt.xut.pl",
    "pt8.dev.cyber4edu.org",
    "puptube.rodeo",
    "qingting.fm",
    "qtfm.cn",
    "radiofrance.fr",
    "radiokierowcow.pl",
    "radiotv.lazarzamora.abyaya.la",
    "raiplaysound.it",
    "rajith.network",
    "raveboy.messiah.cz",
    "reallibertymedia.xyz",
    "regardons.logaton.fr",
    "reverbnation.com",
    "revolutionsoccer.net",
    "rinse.fm",
    "ritatube.ritacollege.be",
    "rrgeorge.video",
    "rsl.com",
    "rss.art19.com",
    "rtd.rt.com",
    "rtr.ch",
    "rudo.video",
    "runeclaw.net",
    "runtube.re",
    "saavn.com",
    "sjearthquakes.com",
    "sooplive.com",
    "soundcloud.com",
    "soundersfc.com",
    "soundgasm.net",
    "spitzohrs.tv",
    "sportingkc.com",
    "spreaker.com",
    "sr-mediathek.de",
    "st.fdel.moe",
    "stl1988.peertube-host.de",
    "stream.biovisata.lt",
    "stream.elven.pw",
    "stream.gigaohm.bio",
    "stream.housatonic.live",
    "stream.rlp-media.de",
    "stream.vrse.be",
    "streamarchive.manicphase.me",
    "streamsource.video",
    "streetvoice.com",
    "supremecourt.gov",
    "sv.jvideos.top",
    "tankie.tube",
    "telebaern.tv",
    "televisie.planb.coop",
    "testube.distrilab.fr",
    "the-re-bind-io-podcast.simplecast.com",
    "thecool.tube",
    "theroyalwhee.video",
    "thevoid.video",
    "timbers.com",
    "torontofc.ca",
    "travelchannel.com",
    "tube-arts-lettres-sciences-humaines.apps.education.fr",
    "tube.aetherial.xyz",
    "tube.alado.space",
    "tube.app.srv5.at",
    "tube.bigpicture.watch",
    "tube.bishoptech.dedyn.io",
    "tube.bitwaves.de",
    "tube.blackneon.net",
    "tube.bsd.cafe",
    "tube.cara.news",
    "tube.chach.org",
    "tube.chaoszone.tv",
    "tube.chaun14.fr",
    "tube.diagonale.org",
    "tube.eggmoe.de",
    "tube.emy.world",
    "tube.engagetv.com",
    "tube.ericwaetke.de",
    "tube.erzbistum-hamburg.de",
    "tube.feministech.eu.org",
    "tube.fiveart.at",
    "tube.flokinet.is",
    "tube.foxarmy.org",
    "tube.freiheit247.de",
    "tube.fsx.one",
    "tube.gi-it.de",
    "tube.golemmedicine.tech",
    "tube.guilwen.fr",
    "tube.gummientenmann.de",
    "tube.hadan.social",
    "tube.hurjala.fi",
    "tube.illustietor.com",
    "tube.isambard.social",
    "tube.kai-stuht.com",
    "tube.kansanvalta.org",
    "tube.keithsachs.com",
    "tube.kenfm.de",
    "tube.kjernsmo.net",
    "tube.kla.tv",
    "tube.logidroflex.com",
    "tube.maddesjg.social",
    "tube.martins-almeida.com",
    "tube.matheor.com",
    "tube.mfraters.net",
    "tube.miltank.club",
    "tube.moep.tv",
    "tube.moncollege-valdoise.fr",
    "tube.nekoden.fr",
    "tube.nicfab.eu",
    "tube.nogafa.org",
    "tube.nx-pod.de",
    "tube.oisux.org",
    "tube.otter.sh",
    "tube.portitzer.de",
    "tube.public.apolut.net",
    "tube.pustule.org",
    "tube.ramforth.net",
    "tube.reszka.org",
    "tube.revertron.com",
    "tube.sector1.fr",
    "tube.sheepfreak.freeddns.org",
    "tube.solidcharity.net",
    "tube.spb.ru",
    "tube.spottedturtle.info",
    "tube.ssh.club",
    "tube.steffo.cloud",
    "tube.techniverse.net",
    "tube.theplattform.net",
    "tube.thierrytalbert.fr",
    "tube.timmofto.dev",
    "tube.todon.eu",
    "tube.trender.net.au",
    "tube.villejuif.fr",
    "tube.vocedemos.org",
    "tube.whytheyfight.com",
    "tube.zala-aero.com",
    "tube4.apolut.net",
    "tubular.tube",
    "tueb.telent.net",
    "tun.in",
    "tunein.com",
    "tutos-video.atd16.fr",
    "tv.adn.life",
    "tv.anarchy.bg",
    "tv.dromeadhere.media",
    "tv.gaya.vision",
    "tv.kobold-cave.eu",
    "tv.lalalatvchannel.com",
    "tv.navi.social",
    "tv.speleo.mooo.com",
    "tv.volktech.online",
    "tviplayer.iol.pt",
    "ucc.cloud.panopto.eu",
    "uncast.net",
    "unisa.au.panopto.com",
    "unknownportal.com",
    "ursulablicklevideoarchiv.com",
    "utopist.com",
    "utsa.hosted.panopto.com",
    "uvp-kleinezeitung.sf.apa.at",
    "uvp-rma.sf.apa.at",
    "v.idtech.space",
    "v.keven.fyi",
    "v.mbius.io",
    "v1.smartit.nu",
    "vid.mattedwards.org",
    "vid.mawuki.de",
    "vid.samtripoli.com",
    "vid.sofita.noho.st",
    "vid.theender.net",
    "vid.tstoll.me",
    "vid.ttwsyfree.org",
    "video.9wd.eu",
    "video.abraum.de",
    "video.adamwilbert.com",
    "video.adf.xyz",
    "video.administrieren.net",
    "video.alaskapublic.org",
    "video.aokami.codelib.re",
    "video.aptv.org",
    "video.aria.dog",
    "video.asturias.red",
    "video.atkin.engineer",
    "video.azpbs.org",
    "video.basinpbs.org",
    "video.benedetta.com.br",
    "video.chainagnostic.org",
    "video.chobycat.com",
    "video.chomps.you",
    "video.citizen4.eu",
    "video.clairemedeiros.com",
    "video.codefor.de",
    "video.comune.trento.it",
    "video.cptv.org",
    "video.crem.in",
    "video.davidsterry.com",
    "video.demorose.me",
    "video.dhamdomum.ynh.fr",
    "video.discountbucketwarehouse.com",
    "video.dnfi.no",
    "video.eerlijkdigitaalonderwijs.nl",
    "video.eksploracja.org.pl",
    "video.elbacho.de",
    "video.exon.name",
    "video.explorewilder.com",
    "video.fedi.bzh",
    "video.fedi.ovh",
    "video.feep.org",
    "video.fiskur.ru",
    "video.fj25.de",
    "video.floor9.com",
    "video.foofus.com",
    "video.genky.duckdns.org",
    "video.ggalenko.ru",
    "video.gofer.social",
    "video.gpb.org",
    "video.grayarea.org",
    "video.hikamers.net",
    "video.holosapiens.earth",
    "video.holtwick.de",
    "video.home.thomsen-jones.dk",
    "video.hspv.nrw.de",
    "video.huffingtonpost.it",
    "video.idahoptv.org",
    "video.ideastream.org",
    "video.immenhofkinder.social",
    "video.indianapublicmedia.org",
    "video.infinito.nexus",
    "video.janastu.org",
    "video.jeffmcbride.net",
    "video.kayzoka.net",
    "video.kbtc.org",
    "video.kcostv.org",
    "video.keet.org",
    "video.kenw.org",
    "video.kera.org",
    "video.klrn.org",
    "video.kmos.org",
    "video.kms.social",
    "video.kpbs.org",
    "video.kqed.org",
    "video.krwg.org",
    "video.ksps.org",
    "video.lacalligramme.fr",
    "video.lala.ovh",
    "video.landtag.ltsh.de",
    "video.lasentinella.gelocal.it",
    "video.lhed.fr",
    "video.lolihouse.top",
    "video.lpb.org",
    "video.lptv.org",
    "video.lunago.net",
    "video.lw1.at",
    "video.marcocappato.it",
    "video.mariorojo.es",
    "video.mentallyinterruptedplus.com.au",
    "video.metaccount.de",
    "video.miekeroth.org",
    "video.millironx.com",
    "video.mipla.ch",
    "video.motoreitaliacarlonegri.it",
    "video.mountainlake.org",
    "video.mpbonline.org",
    "video.mpt.tv",
    "video.mugoreve.fr",
    "video.mundodesconocido.com",
    "video.musilogue.com",
    "video.neondystopia.world",
    "video.nikau.io",
    "video.notizlab.de",
    "video.nstr.no",
    "video.oh14.de",
    "video.optv.org",
    "video.pba.org",
    "video.pbshawaii.org",
    "video.pioneer.org",
    "video.querdenken-711.de",
    "video.quibcoding.fr",
    "video.qutic.com",
    "video.relaypub.net",
    "video.repubblica.it",
    "video.revlibertaire.com",
    "video.rmpbs.org",
    "video.sabatino.cloud",
    "video.sanin.dev",
    "video.scetv.org",
    "video.sebastien-dupire.info",
    "video.shig.de",
    "video.simoneviaggiatore.com",
    "video.smokeyou.org",
    "video.sos-info-88.fr",
    "video.staging.blender.org",
    "video.stws.co.uk",
    "video.sudden.ninja",
    "video.sueneeuniverse.cz",
    "video.taskcards.eu",
    "video.technicalartservices.xyz",
    "video.teqqy.de",
    "video.thinktv.org",
    "video.thoshis.net",
    "video.trollmandsforeningen.dk",
    "video.tsundere.love",
    "video.uriopss-pdl.fr",
    "video.ustim.ru",
    "video.valleypbs.org",
    "video.vegaspbs.org",
    "video.violoncello.ch",
    "video.voiceover.bar",
    "video.wakkeren.nl",
    "video.wcmu.org",
    "video.wcny.org",
    "video.wcte.tv",
    "video.wedu.org",
    "video.westernreservepublicmedia.org",
    "video.wfsu.org",
    "video.wfwa.org",
    "video.wfyi.org",
    "video.wgbh.org",
    "video.wgcu.org",
    "video.wgvu.org",
    "video.whut.org",
    "video.whyy.org",
    "video.will.illinois.edu",
    "video.witf.org",
    "video.wkar.org",
    "video.wkno.org",
    "video.wkyupbs.org",
    "video.wlrn.org",
    "video.wlvt.org",
    "video.wmht.org",
    "video.wnin.org",
    "video.wnit.org",
    "video.wnpt.org",
    "video.wordpress.com",
    "video.worteks.com",
    "video.wosu.org",
    "video.woub.org",
    "video.wpsu.org",
    "video.wqpt.org",
    "video.wskg.org",
    "video.wtcitv.org",
    "video.wtjx.org",
    "video.wtvi.org",
    "video.wucftv.org",
    "video.wuft.org",
    "video.wxxi.org",
    "video.wyomingpbs.org",
    "video.zeitung.social",
    "videohaven.com",
    "videomedia.ntrx.top",
    "videomensoif.ynh.fr",
    "videos.abudu.garden",
    "videos.ardmoreleader.com",
    "videos.b4tech.org",
    "videos.cassidypunchmachine.com",
    "videos.coopix.eu",
    "videos.disiere.social",
    "videos.engs.am",
    "videos.fb3i.fr",
    "videos.figucarolina.org",
    "videos.foundmediaarchive.com",
    "videos.gnieh.org",
    "videos.homeserverhq.com",
    "videos.joelavalos.me",
    "videos.joinmastodon.org",
    "videos.lasuite.coop",
    "videos.leslionsfloorball.fr",
    "videos.libervia.org",
    "videos.livewyre.org",
    "videos.lukazeljko.xyz",
    "videos.maitregeek.eu",
    "videos.metschkoll.de",
    "videos.mgnosv.org",
    "videos.minifiddlers.org",
    "videos.myclassiccarblog.com",
    "videos.nerdout.online",
    "videos.netwaver.xyz",
    "videos.noeontheend.com",
    "videos.notnapoleon.net",
    "videos.nunesdennis.me",
    "videos.oeta.tv",
    "videos.opensource-experts.com",
    "videos.pcorp.us",
    "videos.phegan.live",
    "videos.poweron.dk",
    "videos.rampin.org",
    "videos.ranjithvenkatesh.com",
    "videos.realnephestate.xyz",
    "videos.renematter.se",
    "videos.shift-friends.community",
    "videos.side-ways.net",
    "videos.soyuzkerman.net",
    "videos.sutcliffe.xyz",
    "videos.tbqdrn.de",
    "videos.testimonia.org",
    "videos.thinkerview.com",
    "videos.toromedia.com",
    "videos.upr.fr",
    "videos.utsukta.org",
    "videos.wikilibriste.fr",
    "videos.yesil.club",
    "viditube.site",
    "vids.lesbianunix.dev",
    "vids.roshless.me",
    "vigilante.tv",
    "vn.jvideos.top",
    "vocaroo.com",
    "watch.cetconnect.org",
    "watch.easttennesseepbs.org",
    "watch.kpts.org",
    "watch.ktwu.org",
    "watch.montanapbs.org",
    "watch.opb.org",
    "watch.revolutionize.social",
    "watch.sdpb.org",
    "watch.weanimatethings.com",
    "watch.weta.org",
    "watch.wliw.org",
    "watch.wpbstv.org",
    "watch.wqed.org",
    "watch.wsiu.org",
    "wave.rozhlas.cz",
    "weare.dcnh.tv",
    "whitecapsfc.com",
    "whyp.it",
    "widemus.de",
    "wideo.fedika.pl",
    "wnmuvideo.nmu.edu",
    "woodland.video",
    "worldofvids.com",
    "wuma.vc",
    "www2.univ-sba.dz",
    "wyborcza.pl",
    "wysokieobcasy.pl",
    "ximalaya.com",
    "xn--6sclm5c.net",
    "xn--fsein-zqa5f.xn--nead-na-bhfinleog-hpb.ie",
    "youix.com",
    # Live-verified Wave 5 expansion (social mirrors, Fediverse Mastodon, live streaming)
    "adultswim.com",
    "aus.social",
    "c.im",
    "defcon.social",
    "kolektiva.social",
    "mastodon.cloud",
    "mastodon.de",
    "mastodon.social",
    "mastodon.top",
    "mastox.eu",
    "piaille.fr",
    "pinterest.at",
    "pinterest.ch",
    "pinterest.cl",
    "pinterest.co.in",
    "pinterest.co.uk",
    "pinterest.com.au",
    "pinterest.com.mx",
    "pinterest.de",
    "pinterest.dk",
    "pinterest.es",
    "pinterest.fr",
    "pinterest.ie",
    "pinterest.it",
    "pinterest.jp",
    "pinterest.nl",
    "pinterest.nz",
    "pinterest.ph",
    "pinterest.pt",
    "pinterest.ru",
    "sfba.social",
    "sooplive.co.kr",
    "techhub.social",
    "vimeopro.com",
    "watch.owncast.online",
)

# Tier 5: Native public filehosts, creator archives, and audited video-host embeds.
TIER5_FILEHOST_DOMAINS = (
    *GOFILE_DOMAINS,
    *FILESTER_DOMAINS,
    *BUNKR_DOMAINS,
    *BALBUMS_DOMAINS,
    *PIXELDRAIN_DOMAINS,
    *COOMER_DOMAINS,
    *KEMONO_DOMAINS,
    *MEDIAFIRE_DOMAINS,
    *SENDVID_DOMAINS,
    *TURBO_DOMAINS,
    *YOURUPLOAD_DOMAINS,
    *CYBERFILE_DOMAINS,
    *DROPBOX_DOMAINS,
    *CHIBISAFE_DOMAINS,
    # Live-verified Wave 2 expansion
    "drive.google.com",
)

BUNKR_DOMAINS_SET = frozenset(BUNKR_DOMAINS)
BALBUMS_DOMAINS_SET = frozenset(BALBUMS_DOMAINS)
GOFILE_DOMAINS_SET = frozenset(GOFILE_DOMAINS)
FILESTER_DOMAINS_SET = frozenset(FILESTER_DOMAINS)
PIXELDRAIN_DOMAINS_SET = frozenset(PIXELDRAIN_DOMAINS)
COOMER_DOMAINS_SET = frozenset(COOMER_DOMAINS)
KEMONO_DOMAINS_SET = frozenset(KEMONO_DOMAINS)
CATBOX_DIRECT_DOMAINS_SET = frozenset(CATBOX_DIRECT_DOMAINS)
PMVHAVEN_DOMAINS_SET = frozenset(PMVHAVEN_DOMAINS)
CHIBISAFE_DOMAINS_SET = frozenset(CHIBISAFE_DOMAINS)
_EROME_DOMAINS_SET = frozenset(("erome.com",))
_ARCHIVE_DOMAINS_SET = frozenset(("archive.org",))
_IMGUR_DOMAINS_SET = frozenset(("imgur.com",))
_MOTHERLESS_DOMAINS_SET = frozenset(("motherless.com",))
_THISVID_DOMAINS_SET = frozenset(("thisvid.com",))
_XNXX_DOMAINS_SET = frozenset(("xnxx.com", "xnxx2.com", "xnxx3.com", "xnxx.tv"))
_XBABE_DOMAINS_SET = frozenset(("xbabe.com",))
_FULLPORN_DOMAINS_SET = frozenset(("fullporn.to",))
_TUBEDUPE_DOMAINS_SET = frozenset(("tubedupe.com",))
_JOSPORN_DOMAINS_SET = frozenset(("josporn.net",))

TIER1_TUBE_DOMAINS_SET = frozenset(TIER1_TUBE_DOMAINS)
TIER2_TUBE_DOMAINS_SET = frozenset(TIER2_TUBE_DOMAINS)
TIER3_KVS_DOMAINS_SET = frozenset(TIER3_KVS_DOMAINS)
TIER4_SOCIAL_DOMAINS_SET = frozenset(TIER4_SOCIAL_DOMAINS)
TIER5_FILEHOST_DOMAINS_SET = frozenset(TIER5_FILEHOST_DOMAINS)

ALL_EXTRACTOR_DOMAINS = frozenset(
    {
        *TIER1_TUBE_DOMAINS_SET,
        *TIER2_TUBE_DOMAINS_SET,
        *TIER3_KVS_DOMAINS_SET,
        *TIER4_SOCIAL_DOMAINS_SET,
        *TIER5_FILEHOST_DOMAINS_SET,
    }
)

# Precomputed host -> tier lookup matching classify_host_tier() precedence in O(labels).
_HOST_TIER_MAP: dict[str, str] = {}
for _d in TIER2_TUBE_DOMAINS:
    _HOST_TIER_MAP[_d] = "tier2_tube"
for _d in TIER4_SOCIAL_DOMAINS:
    _HOST_TIER_MAP[_d] = "tier4_social"
for _d in TIER3_KVS_DOMAINS:
    _HOST_TIER_MAP[_d] = "tier3_kvs"
for _d in TIER1_TUBE_DOMAINS:
    _HOST_TIER_MAP[_d] = "tier1_tube"
for _d in TIER5_FILEHOST_DOMAINS:
    _HOST_TIER_MAP[_d] = "tier5_filehost"
for _d in CATBOX_DIRECT_DOMAINS:
    _HOST_TIER_MAP[_d] = "direct_filehost"

# Mirror-host canonicalization table for cross-mirror deduplication.
_MIRROR_MAP: dict[str, str] = {
    "pornhub.org": "pornhub.com",
    "pornhub.net": "pornhub.com",
    "xvideos2.com": "xvideos.com",
    "xvideos3.com": "xvideos.com",
    "xvideos4.com": "xvideos.com",
    "xvideos5.com": "xvideos.com",
    "xvideos9.com": "xvideos.com",
    "xvideos.es": "xvideos.com",
    "xnxx2.com": "xnxx.com",
    "xnxx3.com": "xnxx.com",
    "xnxx.tv": "xnxx.com",
    "xhamster2.com": "xhamster.com",
    "xhamster3.com": "xhamster.com",
    "xhamster4.com": "xhamster.com",
    "xhamster5.com": "xhamster.com",
    "xhamster8.com": "xhamster.com",
    "xhamster12.com": "xhamster.com",
    "xhamster13.com": "xhamster.com",
    "xhamster17.com": "xhamster.com",
    "xhamster18.com": "xhamster.com",
    "xhamster19.com": "xhamster.com",
    "xhamster.desi": "xhamster.com",
    "xhamster1.desi": "xhamster.com",
    "xhamster2.desi": "xhamster.com",
    "xhamster3.desi": "xhamster.com",
    "xhamster4.desi": "xhamster.com",
    "xhamster19.desi": "xhamster.com",
    "xhamster42.desi": "xhamster.com",
    "xhms.pro": "xhamster.com",
    "xhvid.com": "xhamster.com",
    "spankbang.party": "spankbang.com",
    "camwhores.biz": "camwhores.tv",
    "camwhores.film": "camwhores.tv",
    "camwhores.lol": "camwhores.tv",
    "camwhores.shop": "camwhores.tv",
    "camwhores.video": "camwhores.tv",
    "camwhores.ws": "camwhores.tv",
    "camwhoresbay.org": "camwhores.tv",
    "thothub.is": "thothub.to",
    "thothub.lol": "thothub.to",
    "thothub.mx": "thothub.to",
    "thothub.org": "thothub.to",
    "thothub.ru": "thothub.to",
    "xmegadrive.tv": "xmegadrive.com",
    "xozilla.xxx": "xozilla.com",
    "hellporno.net": "hellporno.com",
    "txxx.tube": "txxx.com",
    "hdzog.tube": "hdzog.com",
    "hotmovs.tube": "hotmovs.com",
    "upornia.tube": "upornia.com",
    "vjav.tube": "vjav.com",
    "voyeurhit.tube": "voyeurhit.com",
    "filester.me": "filester.si",
    "pixeldrain.net": "pixeldrain.com",
    "coomer.su": "coomer.st",
    "coomer.party": "coomer.st",
    "kemono.su": "kemono.cr",
    "kemono.party": "kemono.cr",
    "twitter.com": "x.com",
    "vk.ru": "vk.com",
    "vkvideo.ru": "vk.com",
    "lbry.tv": "odysee.com",
    "zen.yandex.ru": "dzen.ru",
    "bbc.co.uk": "bbc.com",
    "gem.cbc.ca": "cbc.ca",
    "video.foxnews.com": "foxnews.com",
    # Wave 2 live-verified mirror & official short-link aliases
    "b23.tv": "bilibili.com",
    "beeg.tv": "beeg.com",
    "camwhores.art": "camwhores.tv",
    "camwhores.bar": "camwhores.tv",
    "camwhores.best": "camwhores.tv",
    "camwhores.cc": "camwhores.tv",
    "camwhores.click": "camwhores.tv",
    "camwhores.cloud": "camwhores.tv",
    "camwhores.cool": "camwhores.tv",
    "camwhores.day": "camwhores.tv",
    "camwhores.dev": "camwhores.tv",
    "camwhores.digital": "camwhores.tv",
    "camwhores.fans": "camwhores.tv",
    "camwhores.fit": "camwhores.tv",
    "camwhores.guru": "camwhores.tv",
    "camwhores.help": "camwhores.tv",
    "camwhores.in": "camwhores.tv",
    "camwhores.info": "camwhores.tv",
    "camwhores.io": "camwhores.tv",
    "camwhores.love": "camwhores.tv",
    "camwhores.one": "camwhores.tv",
    "camwhores.online": "camwhores.tv",
    "camwhores.pink": "camwhores.tv",
    "camwhores.porn": "camwhores.tv",
    "camwhores.red": "camwhores.tv",
    "camwhores.rest": "camwhores.tv",
    "camwhores.rocks": "camwhores.tv",
    "camwhores.run": "camwhores.tv",
    "camwhores.sex": "camwhores.tv",
    "camwhores.social": "camwhores.tv",
    "camwhores.store": "camwhores.tv",
    "camwhores.stream": "camwhores.tv",
    "camwhores.studio": "camwhores.tv",
    "camwhores.tech": "camwhores.tv",
    "camwhores.today": "camwhores.tv",
    "camwhores.top": "camwhores.tv",
    "camwhores.tube": "camwhores.tv",
    "camwhores.vc": "camwhores.tv",
    "camwhores.vip": "camwhores.tv",
    "camwhores.website": "camwhores.tv",
    "camwhores.wiki": "camwhores.tv",
    "camwhores.work": "camwhores.tv",
    "camwhores.wtf": "camwhores.tv",
    "camwhores.zone": "camwhores.tv",
    "camwhoresbay.net": "camwhores.tv",
    "camwhoresbay.tv": "camwhores.tv",
    "dai.ly": "dailymotion.com",
    "fb.com": "facebook.com",
    "ge.globo.com": "globoplay.globo.com",
    "instagr.am": "instagram.com",
    "logo.de": "zdf.de",
    "nico.ms": "nicovideo.jp",
    "pin.it": "pinterest.com",
    "pornv.org": "pornv.xxx",
    "redd.it": "reddit.com",
    "redeglobo.globo.com": "globoplay.globo.com",
    "redtube.net": "redtube.com",
    "tv.nrksuper.no": "nrk.no",
    "v.redd.it": "reddit.com",
    "weibo.cn": "weibo.com",
    "xhamster18.desi": "xhamster.com",
    "xhamster20.desi": "xhamster.com",
    "xhamster43.desi": "xhamster.com",
    "xhamster44.desi": "xhamster.com",
    "xhamster7.desi": "xhamster.com",
    "xhamster8.desi": "xhamster.com",
    "xhchannel.com": "xhamster.com",
    "xhofficial.com": "xhamster.com",
    "xhopen.com": "xhamster.com",
    "xhspot.com": "xhamster.com",
    "xhtotal.com": "xhamster.com",
    "xhwebsite.com": "xhamster.com",
    "xhwide.com": "xhamster.com",
    "xv-ru.com": "xvideos.com",
    "xvideos-ar.com": "xvideos.com",
    "youtube-nocookie.com": "youtube.com",
    "zbporn.tv": "zbporn.com",
    "zdfheute.de": "zdf.de",
    # Wave 3 live-verified path-preserving mirror aliases
    "camwhores.boo": "camwhores.tv",
    "camwhores.center": "camwhores.tv",
    "camwhores.city": "camwhores.tv",
    "camwhores.codes": "camwhores.tv",
    "camwhores.company": "camwhores.tv",
    "camwhores.earth": "camwhores.tv",
    "camwhores.expert": "camwhores.tv",
    "camwhores.fail": "camwhores.tv",
    "camwhores.global": "camwhores.tv",
    "camwhores.gold": "camwhores.tv",
    "camwhores.media": "camwhores.tv",
    "camwhores.money": "camwhores.tv",
    "camwhores.place": "camwhores.tv",
    "camwhores.pub": "camwhores.tv",
    "camwhores.review": "camwhores.tv",
    "camwhores.rip": "camwhores.tv",
    "camwhores.services": "camwhores.tv",
    "camwhores.show": "camwhores.tv",
    "camwhores.support": "camwhores.tv",
    "camwhores.team": "camwhores.tv",
    "camwhores.tips": "camwhores.tv",
    "camwhores.tools": "camwhores.tv",
    "camwhores.trade": "camwhores.tv",
    "camwhores.watch": "camwhores.tv",
    "imgur.io": "imgur.com",
    "odysee.tv": "odysee.com",
    "xhadult.com": "xhamster.com",
    "xhamster11.desi": "xhamster.com",
    "xhamster12.desi": "xhamster.com",
    "xhamster14.desi": "xhamster.com",
    "xhamster15.desi": "xhamster.com",
    "xhamster16.desi": "xhamster.com",
    "xhamster17.desi": "xhamster.com",
    "xhreal.com": "xhamster.com",
    "xvideos.in": "xvideos.com",
    # Wave 4 live-verified path-preserving mirror & official aliases
    "nrksuper.no": "nrk.no",
    "saavn.com": "jiosaavn.com",
    "tun.in": "tunein.com",
    "xhamster40.desi": "xhamster.com",
    "xhamster41.desi": "xhamster.com",
    "xhamster45.desi": "xhamster.com",
    "xhamster46.desi": "xhamster.com",
    "xhamster49.com": "xhamster.com",
    "xnxx.es": "xnxx.com",
    "xnxx.xxx": "xnxx.com",
    "xnxx20.com": "xnxx.com",
    "xnxx40.com": "xnxx.com",
    "xnxx45.com": "xnxx.com",
    "xnxx59.com": "xnxx.com",
    "xnxx74.com": "xnxx.com",
    "xvideos.tube": "xvideos.com",
    "xvideos47.com": "xvideos.com",
    "xvideos51.com": "xvideos.com",
    "xvideos53.com": "xvideos.com",
    "xvideos61.com": "xvideos.com",
    "xvideos67.com": "xvideos.com",
    "xvideos74.com": "xvideos.com",
    # Wave 5 live-verified flat mirror & regional aliases
    "camwhores.adult": "camwhores.tv",
    "camwhores.bz": "camwhores.tv",
    "camwhores.id": "camwhores.tv",
    "camwhoresbay.porn": "camwhores.tv",
    "camwhoresbay.sex": "camwhores.tv",
    "filester.gg": "filester.si",
    "filester.sh": "filester.si",
    "pinterest.at": "pinterest.com",
    "pinterest.ch": "pinterest.com",
    "pinterest.cl": "pinterest.com",
    "pinterest.co.in": "pinterest.com",
    "pinterest.co.uk": "pinterest.com",
    "pinterest.com.au": "pinterest.com",
    "pinterest.com.mx": "pinterest.com",
    "pinterest.de": "pinterest.com",
    "pinterest.dk": "pinterest.com",
    "pinterest.es": "pinterest.com",
    "pinterest.fr": "pinterest.com",
    "pinterest.ie": "pinterest.com",
    "pinterest.it": "pinterest.com",
    "pinterest.jp": "pinterest.com",
    "pinterest.nl": "pinterest.com",
    "pinterest.nz": "pinterest.com",
    "pinterest.ph": "pinterest.com",
    "pinterest.pt": "pinterest.com",
    "pinterest.ru": "pinterest.com",
    "pixeldrain.dev": "pixeldrain.com",
    "sooplive.co.kr": "sooplive.com",
    "thothub.tube": "thothub.to",
    "vimeopro.com": "vimeo.com",
    "xhaccess.com": "xhamster.com",
    "xhamster.me": "xhamster.com",
    "xhamster.org": "xhamster.com",
    "xnxx.health": "xnxx.com",
    "xnxx100.com": "xnxx.com",
    "xnxx101.com": "xnxx.com",
    "xnxx103.com": "xnxx.com",
    "xnxx104.com": "xnxx.com",
    "xvideos91.com": "xvideos.com",
    "xvideos92.com": "xvideos.com",
    **dict.fromkeys(BUNKR_DOMAINS, "bunkr.cr"),
}

# Official subdomains of registered social apexes mapped to canonical dedup hosts
# without duplicating apex entries inside ALL_EXTRACTOR_DOMAINS.
_SOCIAL_SUBDOMAIN_CANONICAL_MAP: dict[str, str] = {
    "vm.tiktok.com": "tiktok.com",
    "vt.tiktok.com": "tiktok.com",
    "web.facebook.com": "facebook.com",
    "old.reddit.com": "reddit.com",
    "np.reddit.com": "reddit.com",
    "music.youtube.com": "youtube.com",
    "clips.twitch.tv": "twitch.tv",
    "player.vimeo.com": "vimeo.com",
    "sp.nicovideo.jp": "nicovideo.jp",
}

_MIRROR_BASE_HOSTS = (
    "pornhub.com",
    "pornhubpremium.com",
    "redtube.com",
    "youporn.com",
    "tube8.com",
    "xvideos.com",
    "xnxx.com",
    "xhamster.com",
    "spankbang.com",
    "eporner.com",
)
_MIRROR_BASE_HOSTS_SET = frozenset(_MIRROR_BASE_HOSTS)

_REGIONAL_SUBDOMAIN_RE = re.compile(
    r"^(?:www|m|mobile|ar|de|fr|es|it|pt|jp|rt|cn|pl|nl|cz|ru|tr|en|uk|br|mx)\.",
    re.IGNORECASE,
)

TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "si",
        "feature",
        "pp",
        "ref",
        "ref_src",
        "from",
        "share",
        "mkt_tok",
    }
)

DIRECT_VIDEO_EXTS = frozenset(
    {
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".m4v",
        ".avi",
        ".ts",
        ".m2ts",
        ".flv",
        ".wmv",
        ".mpg",
        ".mpeg",
        ".3gp",
        ".ogv",
    }
)
NON_VIDEO_EXTS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".bmp",
        ".svg",
        ".ico",
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".pdf",
        ".txt",
        ".json",
        ".xml",
        ".html",
        ".htm",
        ".css",
        ".js",
        ".mp3",
        ".m4a",
        ".aac",
        ".flac",
        ".wav",
        ".ogg",
    }
)
MANIFEST_EXTS = frozenset({".m3u8", ".mpd"})

# ---------------------------------------------------------------------------
# Collection detection regexes
# ---------------------------------------------------------------------------

_COLLECTION_PATH_RE = re.compile(
    r"(?:/playlist(?:/|$)|/playlists(?:/|$)|/channel/|/channels/|/c/|/user/|/users/"
    r"|/model/|/models/|/pornstar/|/pornstars/|/profile/|/profiles/|/creator/|/creators/"
    r"|/collection/|/collections/|/album/|/albums/|/gallery/|/galleries/"
    r"|/@[^/]+(?:/videos|/shorts|/streams|/playlists)?/?$|/videos/?$|/videos/upload/?$)",
    re.IGNORECASE,
)
_COLLECTION_QUERY_KEYS = frozenset({"list", "playlist", "playlist_id", "collection"})
_BUNKR_ALBUM_PATH_RE = re.compile(r"^/a/[A-Za-z0-9_-]+/?$")
_PIXELDRAIN_LIST_PATH_RE = re.compile(r"^/l/[A-Za-z0-9_-]+/?$")
_COOMER_KEMONO_USER_RE = re.compile(r"^/[A-Za-z0-9_-]+/user/[^/?#]+(?:/[^?#]*)?$")
_COOMER_KEMONO_POST_RE = re.compile(r"/post/[A-Za-z0-9_-]+", re.IGNORECASE)
_EROME_ALBUM_RE = re.compile(r"^/a/[A-Za-z0-9_-]+/?$")
_IMGUR_ALBUM_RE = re.compile(r"^/(?:a|gallery)/[A-Za-z0-9_-]+/?$")
_MOTHERLESS_COLLECTION_RE = re.compile(r"^/(?:g|gi|gv|m)/[^/?#]+/?$", re.IGNORECASE)
_THISVID_COLLECTION_RE = re.compile(r"^/members/\d+(?:/[^?#]*)?$", re.IGNORECASE)
_XNXX_SEARCH_RE = re.compile(r"^/search-video/", re.IGNORECASE)
_CHIBISAFE_ALBUM_RE = re.compile(r"^/a/[A-Za-z0-9_-]+/?$")
_PORNHUB_ALT_VIDEO_RE = re.compile(r"^/(?:embed|shorties)/([A-Za-z0-9]{4,40})/?$", re.IGNORECASE)
_YOUTU_BE_RE = re.compile(r"^/([A-Za-z0-9_-]{6,20})/?$")
_YOUTUBE_EMBED_RE = re.compile(r"^/embed/([A-Za-z0-9_-]{6,20})/?$", re.IGNORECASE)
_DAI_LY_RE = re.compile(r"^/([A-Za-z0-9]+)/?$")
_B23_BV_RE = re.compile(r"^/(BV[A-Za-z0-9]+)/?$", re.IGNORECASE)
_NICO_MS_RE = re.compile(r"^/((?:sm|nm|so)\d+)/?$", re.IGNORECASE)
_VIMEO_PLAYER_RE = re.compile(r"^/video/(\d+)/?$", re.IGNORECASE)
_PORNHUB_VK_RE = re.compile(r"^[A-Za-z0-9]{4,40}$")
_PMVHAVEN_VIDEO_RE = re.compile(
    r"^/(?:video/(?:[^/?#]*_)?|videos/)(?P<id>[0-9a-fA-F]{24})/?$",
    re.IGNORECASE,
)
_PMVHAVEN_COLLECTION_RE = re.compile(
    r"^/(?:playlists?|profiles?|users?)/[^/?#]+/?$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Host policy definitions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HostPolicy:
    """Data-driven transfer and header policy for a destination host."""

    tier: str
    range_connections: int = 4
    concurrent_fragments: int = 6
    referer: str | None = None
    origin: str | None = None
    throttle_backoff_s: float = 1.5
    stall_timeout_s: float = 50.0


_BUNKR_CDN_SUFFIXES = (".cdn.cr", ".scdn.st", ".bunkr.ru", ".bunkr.ac", ".bunkrr.su")
_BUNKR_DL_HOST_RE = re.compile(r"^dl\.bunkr\d*\.[a-z]{2,}$")

# Live-verified hosts requiring canonical Referer + Origin to avoid trailer truncation or HTTP 403.
_REQUIRED_REFERER_POLICIES: tuple[tuple[str, str, str], ...] = (
    ("alphaporno.com", "tier2_tube", "https://www.alphaporno.com"),
    ("hellmoms.com", "tier2_tube", "https://hellmoms.com"),
    ("hellporno.com", "tier3_kvs", "https://hellporno.com"),
    ("hellporno.net", "tier3_kvs", "https://hellporno.net"),
    ("porn00.tv", "tier2_tube", "https://porn00.tv"),
    ("charlierose.com", "tier4_social", "https://charlierose.com"),
    ("iframe.mediadelivery.net", "tier4_social", "https://iframe.mediadelivery.net"),
    ("weibo.com", "tier4_social", "https://weibo.com"),
    ("sovietscloset.com", "tier4_social", "https://sovietscloset.com"),
    ("video.igem.org", "tier4_social", "https://video.igem.org"),
    ("vidyard.com", "tier4_social", "https://embed.vidyard.com"),
    ("weibo.cn", "tier4_social", "https://m.weibo.cn"),
    # Wave 3 live-verified Referer/Origin-required traps
    ("cellebrite.com", "tier4_social", "https://play.vidyard.com"),
    ("pornwex.tv", "tier2_tube", "https://www.pornwex.tv"),
    # Wave 4 live-verified Referer/Origin-required hosts
    ("shooshtime.com", "tier2_tube", "https://shooshtime.com"),
    ("vocaroo.com", "tier4_social", "https://vocaroo.com"),
    # Wave 5 live-verified Referer/Origin-required hosts
    ("xdporn.com", "tier2_tube", "https://xdporn.com"),
    ("xporntv.com", "tier2_tube", "https://www.xporntv.com"),
)
_REQUIRED_REFERER_MAP: dict[str, tuple[str, str]] = {
    _d: (_t, _o) for _d, _t, _o in _REQUIRED_REFERER_POLICIES
}


def _strip_host(raw_host: str) -> str:
    return (raw_host or "").strip().lower().rstrip(".")


def _suffix_lookup(host: str, mapping: dict[str, object]):
    """Walk dot-separated suffixes of normalized `host` against `mapping` in O(labels)."""
    val = mapping.get(host)
    if val is not None:
        return val
    dot = host.find(".")
    while dot != -1:
        val = mapping.get(host[dot + 1 :])
        if val is not None:
            return val
        dot = host.find(".", dot + 1)
    return None


def _suffix_in_set(host: str, domains: frozenset[str] | set[str]) -> bool:
    if host in domains:
        return True
    dot = host.find(".")
    while dot != -1:
        if host[dot + 1 :] in domains:
            return True
        dot = host.find(".", dot + 1)
    return False


def host_matches(host: str, domains: tuple[str, ...] | frozenset[str] | set[str]) -> bool:
    """Return True iff `host` exactly matches or is a subdomain of an entry in `domains`."""
    h = _strip_host(host)
    if not h:
        return False
    if isinstance(domains, (frozenset, set)):
        return _suffix_in_set(h, domains)
    for d in domains:
        if h == d or h.endswith("." + d):
            return True
    return False


def strip_common_subdomains(host: str) -> str:
    h = _strip_host(host)
    for _ in range(2):
        m = _REGIONAL_SUBDOMAIN_RE.match(h)
        if not m:
            break
        rest = h[m.end() :]
        if "." in rest:
            h = rest
        else:
            break
    return h


def canonicalize_mirror_host(raw_host: str) -> str:
    """Map regional, mobile, and mirror hostnames to a single canonical dedup host in O(labels)."""
    h = _strip_host(raw_host)
    if not h:
        return ""
    for prefix in ("www.", "m.", "mobile."):
        if h.startswith(prefix) and len(h) > len(prefix) + 3:
            h = h[len(prefix) :]
            break
    social_target = _SOCIAL_SUBDOMAIN_CANONICAL_MAP.get(h)
    if social_target is not None:
        return social_target
    direct_mirror = _MIRROR_MAP.get(h)
    if direct_mirror is not None:
        return direct_mirror
    stripped = strip_common_subdomains(h)
    social_stripped = _SOCIAL_SUBDOMAIN_CANONICAL_MAP.get(stripped)
    if social_stripped is not None:
        return social_stripped
    mirror_stripped = _MIRROR_MAP.get(stripped)
    if mirror_stripped is not None:
        return mirror_stripped
    # O(labels) suffix walk covers subdomains of mirrors (e.g. cdn.bunkr.si) and base networks.
    dot = h.find(".")
    while dot != -1:
        suffix = h[dot + 1 :]
        s_social = _SOCIAL_SUBDOMAIN_CANONICAL_MAP.get(suffix)
        if s_social is not None:
            return s_social
        s_mirror = _MIRROR_MAP.get(suffix)
        if s_mirror is not None:
            return s_mirror
        if suffix in _MIRROR_BASE_HOSTS_SET:
            return _MIRROR_MAP.get(suffix, suffix)
        dot = h.find(".", dot + 1)
    if stripped in ALL_EXTRACTOR_DOMAINS:
        return stripped
    return h


def normalize_url_scheme(raw_url: str) -> str:
    """Lowercase only the HTTP(S) scheme prefix while preserving path/query casing."""
    text = str(raw_url or "").strip()
    if "://" not in text:
        return text
    scheme, rest = text.split("://", 1)
    low_scheme = scheme.lower()
    if low_scheme in ("http", "https"):
        return f"{low_scheme}://{rest}"
    return text


def normalize_media_url(raw_url: str) -> str:
    """Normalize HTTP(S) URL deterministically for comparison and queue metadata."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if not scheme or not host:
        return text
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if (port and port != default_port) else host_fmt
    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    query = urlencode(sorted(filtered_q), doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def canonicalize_dedup_url(raw_url: str) -> tuple[str, str, str]:
    """Return `(canonical_host, canonical_path, sorted_query)` with mirrors and embeds unified."""
    norm = normalize_media_url(raw_url)
    if not norm:
        return "", "", ""
    parsed = urlsplit(norm)
    host = canonicalize_mirror_host(parsed.hostname or "")
    path = parsed.path or "/"
    q_pairs = parse_qsl(parsed.query, keep_blank_values=False)

    if host in ("pornhub.com", "pornhubpremium.com"):
        m_alt = _PORNHUB_ALT_VIDEO_RE.match(path)
        if m_alt:
            vk = m_alt.group(1)
            return host, "/view_video.php", f"viewkey={vk}"
        if path.lower() == "/view_video.php":
            for k, v in q_pairs:
                if k.lower() == "viewkey" and _PORNHUB_VK_RE.match(v.strip()):
                    return host, "/view_video.php", f"viewkey={v.strip()}"

    if host == "youtu.be":
        m_yt = _YOUTU_BE_RE.match(path)
        if m_yt:
            return "youtube.com", "/watch", f"v={m_yt.group(1)}"

    if host == "youtube.com":
        m_ye = _YOUTUBE_EMBED_RE.match(path)
        if m_ye:
            return "youtube.com", "/watch", f"v={m_ye.group(1)}"

    raw_host_norm = _strip_host(parsed.hostname or "")
    if raw_host_norm in ("dai.ly", "www.dai.ly"):
        m_dl = _DAI_LY_RE.match(path)
        if m_dl:
            return "dailymotion.com", f"/video/{m_dl.group(1)}", ""

    if raw_host_norm in ("b23.tv", "www.b23.tv"):
        m_b23 = _B23_BV_RE.match(path)
        if m_b23:
            return "bilibili.com", f"/video/{m_b23.group(1)}", ""

    if raw_host_norm in ("nico.ms", "www.nico.ms"):
        m_nm = _NICO_MS_RE.match(path)
        if m_nm:
            return "nicovideo.jp", f"/watch/{m_nm.group(1)}", ""

    if host == "vimeo.com":
        m_vp = _VIMEO_PLAYER_RE.match(path)
        if m_vp:
            return "vimeo.com", f"/{m_vp.group(1)}", ""

    if host_matches(host, PMVHAVEN_DOMAINS_SET):
        m_pmv = _PMVHAVEN_VIDEO_RE.match(path)
        if m_pmv:
            return "pmvhaven.com", f"/videos/{m_pmv.group('id').lower()}", ""

    query = urlencode(sorted(q_pairs), doseq=True)
    return host, path, query


def dedup_url_key(raw_url: str) -> str:
    """Stable dedup key unifying http/https, www/m/regional subdomains, mirrors, and embeds."""
    host, path, query = canonicalize_dedup_url(raw_url)
    if not host:
        return ""
    canonical = f"{host}{path}?{query}" if query else f"{host}{path}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]
    return f"yturl:{digest}"


_EXTRACTOR_ALIAS_MAP = {
    "pornhub:profile": "pornhub",
    "pornhub_profile": "pornhub",
    "pornhubpagedvideolist": "pornhub",
    "pornhubplaylist": "pornhub",
    "pornhubuser": "pornhub",
    "pornhubuservideosupload": "pornhub",
    "xvideosquickies": "xvideos",
    "xhamsterembed": "xhamster",
    "xhamsteruser": "xhamster",
    "bunkralbum": "bunkr",
    "bunkr:album": "bunkr",
    "bunkr_album": "bunkr",
    "coomer:post": "coomer",
    "coomer_post": "coomer",
    "coomer:profile": "coomer",
    "coomer_profile": "coomer",
    "kemono:post": "kemono",
    "kemono_post": "kemono",
    "kemono:profile": "kemono",
    "kemono_profile": "kemono",
    "pixeldrain:list": "pixeldrain",
    "pixeldrain_list": "pixeldrain",
    "pmvhaven:profile": "pmvhaven",
    "pmvhaven_profile": "pmvhaven",
    "pmvhaven:playlist": "pmvhaven",
    "pmvhaven_playlist": "pmvhaven",
    "pmvhaven:collection": "pmvhaven",
    "pmvhavencollection": "pmvhaven",
}


def canonical_extractor_name(extractor: str) -> str:
    ext = re.sub(r"[^a-z0-9:._-]+", "_", str(extractor or "").strip().lower()).strip("_")
    base = ext.split(":", 1)[0]
    return _EXTRACTOR_ALIAS_MAP.get(ext, _EXTRACTOR_ALIAS_MAP.get(base, ext))


def looks_like_collection_url(raw_url: str) -> bool:
    """Stdlib heuristic detection for playlist/channel/profile/model/album listing URLs."""
    text = str(raw_url or "").strip()
    if not text:
        return False
    parsed = urlsplit(text)
    qkeys = {k.lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=False)}
    if qkeys & _COLLECTION_QUERY_KEYS:
        return True
    if is_manifest_url(text) or is_direct_video_url(text):
        return False
    path = parsed.path or ""
    host = strip_common_subdomains(parsed.hostname or "")

    if host_matches(host, PMVHAVEN_DOMAINS_SET):
        if _PMVHAVEN_VIDEO_RE.match(path):
            return False
        if _PMVHAVEN_COLLECTION_RE.match(path):
            return True

    # Expand Coomer/Kemono multi-attachment posts unless a specific ?att=<idx> is selected.
    if host_matches(host, COOMER_DOMAINS_SET) or host_matches(host, KEMONO_DOMAINS_SET):
        if _COOMER_KEMONO_POST_RE.search(path):
            has_att_selector = any(
                k.lower() == "att" and v.strip().isdigit()
                for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            )
            return not has_att_selector
        if _COOMER_KEMONO_USER_RE.match(path):
            return True

    if _COLLECTION_PATH_RE.search(path):
        return True

    if host_matches(host, BUNKR_DOMAINS_SET) and _BUNKR_ALBUM_PATH_RE.match(path):
        return True
    if host_matches(host, BALBUMS_DOMAINS_SET):
        return True
    if host_matches(host, PIXELDRAIN_DOMAINS_SET) and _PIXELDRAIN_LIST_PATH_RE.match(path):
        return True
    if host_matches(host, _EROME_DOMAINS_SET) and _EROME_ALBUM_RE.match(path):
        return True
    if host_matches(host, _IMGUR_DOMAINS_SET) and _IMGUR_ALBUM_RE.match(path):
        return True
    if host_matches(host, _MOTHERLESS_DOMAINS_SET) and _MOTHERLESS_COLLECTION_RE.match(path):
        return True
    if host_matches(host, _THISVID_DOMAINS_SET) and _THISVID_COLLECTION_RE.match(path):
        return True
    if host_matches(host, _XNXX_DOMAINS_SET) and _XNXX_SEARCH_RE.match(path):
        return True
    if host_matches(host, CHIBISAFE_DOMAINS_SET) and _CHIBISAFE_ALBUM_RE.match(path):
        return True

    return False


def is_direct_video_url(raw_url: str) -> bool:
    """Return True if the URL path ends in a recognized direct video file extension."""
    path = (urlsplit(str(raw_url or "").strip()).path or "").lower()
    if "." not in path:
        return False
    ext = "." + path.rsplit(".", 1)[-1]
    return ext in DIRECT_VIDEO_EXTS


def is_manifest_url(raw_url: str) -> bool:
    """Return True if the URL path ends in an HLS (.m3u8) or DASH (.mpd) manifest extension."""
    path = (urlsplit(str(raw_url or "").strip()).path or "").lower()
    if "." not in path:
        return False
    ext = "." + path.rsplit(".", 1)[-1]
    return ext in MANIFEST_EXTS


def is_known_extractor_url(raw_url: str) -> bool:
    """Return True when the URL belongs to any Tier 1-5 registry host (excluding direct Catbox blobs)."""
    parsed = urlsplit(str(raw_url or "").strip())
    host = _strip_host(parsed.hostname or "")
    if not host:
        return False
    if host_matches(host, CATBOX_DIRECT_DOMAINS_SET) and is_direct_video_url(raw_url):
        return False
    return host_matches(host, ALL_EXTRACTOR_DOMAINS) or looks_like_collection_url(raw_url)


def classify_host_tier(raw_url: str) -> str:
    host = _strip_host(urlsplit(str(raw_url or "").strip()).hostname or "")
    if not host:
        return "unknown"
    tier = _suffix_lookup(host, _HOST_TIER_MAP)
    return tier if isinstance(tier, str) else "unknown"


_BUNKR_POLICY = HostPolicy(
    tier="tier5_bunkr",
    range_connections=2,
    concurrent_fragments=3,
    referer="https://bunkr.cr/",
    origin="https://bunkr.cr",
    throttle_backoff_s=2.0,
    stall_timeout_s=50.0,
)
_GOFILE_POLICY = HostPolicy(
    tier="tier5_gofile",
    range_connections=4,
    concurrent_fragments=4,
    referer="https://gofile.io/",
    origin="https://gofile.io",
)
_PIXELDRAIN_POLICY = HostPolicy(
    tier="tier5_pixeldrain",
    range_connections=4,
    concurrent_fragments=4,
    referer="https://pixeldrain.com/",
    origin="https://pixeldrain.com",
)
_COOMER_POLICY = HostPolicy(
    tier="tier5_coomer",
    range_connections=4,
    concurrent_fragments=4,
    referer="https://coomer.st/",
    origin="https://coomer.st",
)
_KEMONO_POLICY = HostPolicy(
    tier="tier5_kemono",
    range_connections=4,
    concurrent_fragments=4,
    referer="https://kemono.cr/",
    origin="https://kemono.cr",
)
_CATBOX_POLICY = HostPolicy(tier="direct_catbox", range_connections=4, concurrent_fragments=4)
_PMVHAVEN_POLICY = HostPolicy(
    tier="tier2_pmvhaven",
    range_connections=4,
    concurrent_fragments=6,
    referer="https://pmvhaven.com/",
    origin="https://pmvhaven.com",
    stall_timeout_s=50.0,
)
# Erome video CDNs return 403 when Referer is missing or apex https://erome.com/.
# Sustained live benchmarks show flat ~0.58 MB/s cap across rc=1..8; rc=1 cuts TTFB & RSS.
_EROME_POLICY = HostPolicy(
    tier="tier2_tube",
    range_connections=1,
    concurrent_fragments=4,
    referer="https://www.erome.com/",
    origin="https://www.erome.com",
)
# Live benchmark: single stream (11.18 MB/s) beats rc=4 (7.78 MB/s) and rc=6 (3.96 MB/s).
_ARCHIVE_POLICY = HostPolicy(
    tier="direct_archive",
    range_connections=1,
    concurrent_fragments=2,
    referer="https://archive.org/",
    origin="https://archive.org",
)
# XBabe serves a short ~3 MB trailer instead of the full video when Referer is omitted.
# Sustained 12s benchmark: rc=8 lifts 1.90 -> 3.59 MB/s (1.89x), 0 429s, +2.6 MiB RSS.
_XBABE_POLICY = HostPolicy(
    tier="tier2_tube",
    range_connections=8,
    concurrent_fragments=6,
    referer="https://xbabe.com/",
    origin="https://xbabe.com",
)
_TIER1_DEFAULT_POLICY = HostPolicy(tier="tier1_tube", range_connections=4, concurrent_fragments=6)
_TIER4_DEFAULT_POLICY = HostPolicy(tier="tier4_social", range_connections=4, concurrent_fragments=6)
_TIER5_DEFAULT_POLICY = HostPolicy(tier="tier5_filehost", range_connections=4, concurrent_fragments=6)
_UNKNOWN_DEFAULT_POLICY = HostPolicy(tier="unknown", range_connections=4, concurrent_fragments=6)
# Safe HLS concurrency singletons for live/VOD streaming & public cam CDNs (Track D: rc<=2, cf<=4).
_LIVE_VOD_HLS_POLICY = HostPolicy(
    tier="tier4_social",
    range_connections=2,
    concurrent_fragments=4,
    throttle_backoff_s=2.0,
)
_ADULT_CAM_HLS_POLICY = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    throttle_backoff_s=2.0,
)

# Unified O(labels) policy dispatch table (exact precedence order preserved).
_POLICY_MAP: dict[str, HostPolicy | str] = {}
# Live-verified hosts that serve short trailers or HTTP 403 when Referer/Origin is omitted:
# alphaporno.com (3.8 MB vs 21.2 MB), hellmoms.com (2.9 MB vs 110.6 MB),
# hellporno.net (3.4 MB vs 59.1 MB), porn00.tv / charlierose.com / weibo.com / weibo.cn /
# sovietscloset.com / video.igem.org / vidyard.com (HTTP 403),
# iframe.mediadelivery.net (BunnyCDN stream embed requires Referer).
for _req_domain, _req_tier, _req_origin in _REQUIRED_REFERER_POLICIES:
    _POLICY_MAP[_req_domain] = HostPolicy(
        tier=_req_tier,
        range_connections=4,
        concurrent_fragments=6,
        referer=f"{_req_origin}/",
        origin=_req_origin,
    )
# Wave 5 HLS Referer-required host capped safely at rc=2, cf=4.
_POLICY_MAP["xdporn.com"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    referer="https://xdporn.com/",
    origin="https://xdporn.com",
    throttle_backoff_s=2.0,
)
# Wave 5 Track D live-verified general & adult cam HLS platforms (shared immutable singletons).
for _live_dom in (
    "twitch.tv",
    "kick.com",
    "chzzk.naver.com",
    "picarto.tv",
    "sooplive.com",
    "sooplive.co.kr",
    "watch.owncast.online",
    "vkplay.live",
):
    _POLICY_MAP[_live_dom] = _LIVE_VOD_HLS_POLICY
_POLICY_MAP["cam4.com"] = _ADULT_CAM_HLS_POLICY
# Sustained benchmarks for dynamic-origin hosts:
# fullporn.to (rc=8: 2.02 -> 3.97 MB/s), tubedupe.com (rc=8: 1.80 -> 3.60 MB/s),
# josporn.net (rc=6: 5.98 -> 7.19 MB/s; rc=8 regressed TTFB).
_POLICY_MAP["josporn.net"] = "josporn"
_POLICY_MAP["tubedupe.com"] = "tubedupe"
_POLICY_MAP["fullporn.to"] = "fullporn"
# Forensic audit: rc=4 hit HTTP 503 [503, 206, 503, 206] twice; rc=2 passed [206, 206].
_POLICY_MAP["yespornplease.sexy"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    throttle_backoff_s=2.0,
)
# Wave 3 forensic audit: rc=4 hit HTTP 429 [206, 429, 429, 429]; rc=2 passed [206, 206].
_POLICY_MAP["recordbate.com"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    throttle_backoff_s=2.0,
)
_POLICY_MAP["xbabe.com"] = _XBABE_POLICY
# Track 3 forensic heal: zenporn.com CDNs return HTTP 403 when Referer is sent (206 without).
_POLICY_MAP["zenporn.com"] = HostPolicy(tier="tier2_tube", range_connections=4, concurrent_fragments=6)
_POLICY_MAP["archive.org"] = _ARCHIVE_POLICY
_POLICY_MAP["erome.com"] = _EROME_POLICY
for _d in PMVHAVEN_DOMAINS:
    _POLICY_MAP[_d] = _PMVHAVEN_POLICY
for _d in CATBOX_DIRECT_DOMAINS:
    _POLICY_MAP[_d] = _CATBOX_POLICY
for _d in KEMONO_DOMAINS:
    _POLICY_MAP[_d] = _KEMONO_POLICY
for _d in COOMER_DOMAINS:
    _POLICY_MAP[_d] = _COOMER_POLICY
for _d in PIXELDRAIN_DOMAINS:
    _POLICY_MAP[_d] = _PIXELDRAIN_POLICY
for _d in FILESTER_DOMAINS:
    _POLICY_MAP[_d] = "filester"
for _d in GOFILE_DOMAINS:
    _POLICY_MAP[_d] = _GOFILE_POLICY
for _d in BUNKR_DOMAINS:
    _POLICY_MAP[_d] = _BUNKR_POLICY
_BALBUMS_POLICY = HostPolicy(
    tier="tier5_bunkr",
    range_connections=2,
    concurrent_fragments=3,
    referer="https://balbums.st/",
    origin="https://balbums.st",
    throttle_backoff_s=2.0,
    stall_timeout_s=50.0,
)
for _d in BALBUMS_DOMAINS:
    _POLICY_MAP[_d] = _BALBUMS_POLICY


def get_host_policy(raw_url: str) -> HostPolicy:
    """Return adaptive concurrency, stall watchdog, and header policy for `raw_url` in O(labels)."""
    parsed = urlsplit(str(raw_url or "").strip())
    host = _strip_host(parsed.hostname or "")
    if not host:
        return _UNKNOWN_DEFAULT_POLICY

    # Bunkr CDN mirrors throttle hard at >2 parallel ranged streams.
    if (
        host == "cdn.cr"
        or host.endswith(_BUNKR_CDN_SUFFIXES)
        or _BUNKR_DL_HOST_RE.match(host) is not None
    ):
        return _BUNKR_POLICY

    entry = _suffix_lookup(host, _POLICY_MAP)
    if isinstance(entry, HostPolicy):
        return entry
    if entry == "filester":
        origin = f"https://{host}" if host in FILESTER_DOMAINS_SET else "https://filester.si"
        return HostPolicy(
            tier="tier5_filester",
            range_connections=4,
            concurrent_fragments=4,
            referer=f"{origin}/",
            origin=origin,
        )

    scheme = (parsed.scheme or "https").lower()
    base_origin = f"{scheme}://{parsed.netloc}" if parsed.netloc else None
    if entry == "fullporn":
        origin = base_origin or "https://www.fullporn.to"
        return HostPolicy(tier="tier2_tube", range_connections=8, concurrent_fragments=6, referer=f"{origin}/", origin=origin)
    if entry == "tubedupe":
        origin = base_origin or "https://tubedupe.com"
        return HostPolicy(tier="tier3_kvs", range_connections=8, concurrent_fragments=6, referer=f"{origin}/", origin=origin)
    if entry == "josporn":
        origin = base_origin or "https://josporn.net"
        return HostPolicy(tier="tier3_kvs", range_connections=6, concurrent_fragments=6, referer=f"{origin}/", origin=origin)

    tier = _suffix_lookup(host, _HOST_TIER_MAP)
    if tier == "tier3_kvs":
        return HostPolicy(
            tier="tier3_kvs",
            range_connections=4,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else None,
            origin=base_origin,
        )
    if tier == "tier1_tube":
        return _TIER1_DEFAULT_POLICY
    if tier == "tier4_social":
        return _TIER4_DEFAULT_POLICY
    if tier == "tier2_tube":
        return HostPolicy(
            tier="tier2_tube",
            range_connections=4,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else None,
        )
    if tier == "tier5_filehost":
        return _TIER5_DEFAULT_POLICY
    return _UNKNOWN_DEFAULT_POLICY if not isinstance(tier, str) else HostPolicy(tier=tier, range_connections=4, concurrent_fragments=6)


# ---------------------------------------------------------------------------
# Magic-byte media / HTML challenge sniffers
# ---------------------------------------------------------------------------

_HTML_SIGNATURES = (
    b"<!doctype html",
    b"<html",
    b"<head",
    b"<?xml",
    b"<script",
    b"just a moment",
    b"cf-browser-verification",
    b"attention required",
    b"enable javascript",
)


def looks_like_html_or_error_page(head: bytes) -> bool:
    """Return True if leading response bytes look like HTML, XML, or a JSON error envelope."""
    if not head:
        return False
    stripped = head.lstrip()[:512].lower()
    if any(stripped.startswith(sig) for sig in _HTML_SIGNATURES):
        return True
    if b"<!doctype html" in stripped or b"<html" in stripped[:128]:
        return True
    if stripped.startswith(b"{") and any(
        tok in stripped for tok in (b'"error"', b'"status":"error', b'"status": "error', b'"message"')
    ):
        return True
    return False


def looks_like_media_magic(head: bytes) -> bool:
    """Return True if leading bytes match common public video container signatures."""
    if len(head) < 12:
        return False
    if head[4:8] == b"ftyp":
        return True  # MP4 / M4V / MOV / 3GP
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return True  # Matroska / WebM (EBML)
    if head[:3] == b"FLV" and head[3] == 0x01:
        return True  # FLV
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return True  # AVI
    if head[:4] == b"OggS":
        return True  # Ogg/Ogv
    if head[:4] == b"\x00\x00\x01\xba":
        return True  # MPEG-PS
    if head[:8] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11":
        return True  # ASF / WMV
    # MPEG-TS sync byte 0x47 at 0 and 188 (or 192 for M2TS)
    if head[0] == 0x47 and len(head) >= 377 and head[188] == 0x47 and head[376] == 0x47:
        return True
    if len(head) >= 197 and head[4] == 0x47 and head[196] == 0x47:
        return True
    return False


def looks_like_image_magic(head: bytes) -> bool:
    """Return True if leading bytes match common image formats (JPEG, PNG, GIF, WebP, BMP, SVG)."""
    if not head:
        return False
    if head[:3] == b"\xff\xd8\xff":
        return True  # JPEG
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return True  # PNG
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return True  # GIF
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True  # WebP
    if head[:2] == b"BM":
        return True  # BMP
    stripped = head.lstrip()[:512].lower()
    return stripped.startswith(b"<svg") or (stripped.startswith(b"<?xml") and b"<svg" in stripped)


# ---------------------------------------------------------------------------
# Actionable error classification
# ---------------------------------------------------------------------------


def classify_media_error(message: str = "", detail: str = "", code: str = "", *, http_status: int | None = None) -> dict[str, str]:
    """Map raw extractor/HTTP errors to clean actionable categories for Dashboard & Telegram."""
    low = f"{code} {message} {detail}".lower()

    if code == "auth" or "ssrf" in low or "destination blocked" in low or "private, loopback" in low:
        return {
            "category": "ssrf_blocked",
            "summary": "Blocked by SSRF safety guard (private or invalid destination).",
        }
    if code == "disk" or "disk space" in low or "disk headroom" in low or "no space left" in low:
        return {
            "category": "disk_space",
            "summary": "Insufficient disk space available for this download.",
        }
    if code == "live" or "live stream" in low:
        return {
            "category": "live_stream",
            "summary": "Live streams are not supported.",
        }
    if code == "height" or "intake limits" in low or "height cap" in low:
        return {
            "category": "height_cap",
            "summary": "Video resolution exceeds the requested quality cap.",
        }
    geo = re.search(r"\b(?:geo[- ]?(?:blocked|restricted|restriction)|"
                    r"(?:unavailable|not available|blocked) in (?:your|this) (?:country|region)|"
                    r"country block(?:ed|ing)?)\b", low)
    if geo:
        return {
            "category": "geo_blocked",
            "summary": "Geo-blocked — this video is unavailable from the server's region.",
        }
    if any(k in low for k in ("just a moment", "cf-mitigated", "cloudflare", "js challenge", "turnstile", "captcha", "ddos-guard", "cdn-challenge", "bunnyshield", "shield-challenge", "establishing a secure connection")):
        return {
            "category": "js_wall",
            "summary": "Protected by a JavaScript/anti-bot challenge (public non-JS links only).",
        }
    if any(k in low for k in ("sign in", "login", "log in", "cookies", "cookie required", "private video", "password-protected", "account required", "members only", "age-restricted", "confirm your age")):
        return {
            "category": "cookie_required",
            "summary": "Cookie, login, or password required — only public non-paywalled videos are supported.",
        }
    status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
    if status in (429, 503) or (status is None and (
        re.search(r"\b(?:429|503)\b", low) or any(k in low for k in (
            "too many requests", "rate limit", "quota", "bandwidth limit", "service unavailable",
        ))
    )):
        return {
            "category": "rate_limited",
            "summary": "Rate-limited or quota exceeded by host — retry shortly.",
        }
    if status in (404, 410) or (status is None and (
        re.search(r"\b(?:404|410)\b", low) or any(k in low for k in (
            "not found", "expired", "removed", "deleted", "gone", "does not exist",
        ))
    )):
        return {
            "category": "expired_or_404",
            "summary": "Link expired, deleted, or not found (404/410).",
        }
    if status == 403 or (status is None and (re.search(r"\b403\b", low) or "forbidden" in low)):
        return {
            "category": "forbidden",
            "summary": "Access forbidden (HTTP 403) — blocked by host anti-bot or datacenter IP policy.",
        }
    if "no video formats found" in low or "no formats found" in low:
        return {
            "category": "extractor_no_formats",
            "summary": "No playable video formats were found on this page (removed media or site layout change).",
        }
    if any(k in low for k in ("not a video", "does not contain a video", "html", "challenge page", "no video files found", "no playable", "non-video")):
        return {
            "category": "non_video",
            "summary": "URL did not return a playable public video file.",
        }
    if any(k in low for k in ("stalled", "timed out", "timeout")):
        return {
            "category": "timeout",
            "summary": "Download timed out or connection stalled.",
        }
    if code == "unsupported" or "unsupported url" in low:
        return {
            "category": "unsupported",
            "summary": "Unsupported URL or no playable extractor matched.",
        }
    clean_fallback = " ".join(str(message or detail or "Media fetch failed").split())[:220]
    return {"category": "failed", "summary": clean_fallback}
