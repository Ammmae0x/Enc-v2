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
)

GOFILE_DOMAINS = ("gofile.io",)
FILESTER_DOMAINS = ("filester.si", "filester.me")
PIXELDRAIN_DOMAINS = ("pixeldrain.com", "pixeldrain.net")
COOMER_DOMAINS = ("coomer.st", "coomer.su", "coomer.party")
KEMONO_DOMAINS = ("kemono.cr", "kemono.su", "kemono.party")
MEDIAFIRE_DOMAINS = ("mediafire.com",)
CATBOX_DIRECT_DOMAINS = ("files.catbox.moe", "litter.catbox.moe")
CATBOX_DOMAINS = ("catbox.moe", "files.catbox.moe", "litter.catbox.moe")

# Audited public embed hosts (pure HTTP/HTML/JSON without hard JS walls or DRM).
SENDVID_DOMAINS = ("sendvid.com",)
TURBO_DOMAINS = ("turbo.cr",)
YOURUPLOAD_DOMAINS = ("yourupload.com",)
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
    "sxyprn.com",
    "thisvid.com",
    "camwhores.tv",
    "gotporn.com",
    "fuq.com",
    "porn.com",
    "pornhd.com",
    "porn00.org",
    "porn300.com",
    "porndig.com",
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
    "iceporn.com",
    "iceporn.club",
    "lovehomeporn.com",
    "mature.nl",
    "moviefap.com",
    "nudevista.com",
    "nuvid.tv",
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
    "sex.com",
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
    "trannytube.tv",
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
    "hentaihaven.red",
    "icegay.tv",
    "justthegays.com",
    "kaotic.com",
    "leakgallery.com",
    "littv.com",
    "machotube.tv",
    "megatube.xxx",
    "nuvid.org",
    "porngem.com",
    "pornhd.xxx",
    "pornlib.com",
    "pornrewind.com",
    "pornv.org",
    "proporn.com",
    "rule34.paheal.net",
    "sfmcompile.club",
    "shemale6.com",
    "shemalestube.com",
    "thothub.vip",
    "trannytube.net",
    "xrares.com",
    "xshemale.tv",
    "xxxfiles.com",
    "zbporn.tv",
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
    "javtiful.com",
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
    "365.rtvslo.si",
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
    "c.brightcove.com",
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
    "gaia.com",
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
    "medici.tv",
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
    "peertube-ktgou-u11537.vm.elestio.app",
    "peertube.arch-linux.cz",
    "peertube.art3mis.de",
    "peertube.astral0pitek.synology.me",
    "peertube.be",
    "peertube.beeldengeluid.nl",
    "peertube.casually.cat",
    "peertube.cirkau.art",
    "peertube.dngr.us",
    "peertube.doesstuff.social",
    "peertube.dsmouse.net",
    "peertube.eqver.se",
    "peertube.eus",
    "peertube.fenarinarsa.com",
    "peertube.galasmayren.com",
    "peertube.gegeweb.eu",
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
    "peertube.martiabernathey.com",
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
    "player.ojamajo.moe",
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
    "screen9.tv",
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
    "tube.ar.hn",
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
    "video.antopie.org",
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
    "videos.kuoushi.com",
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
)

# Tier 5: Native public filehosts, creator archives, and audited video-host embeds.
TIER5_FILEHOST_DOMAINS = (
    *GOFILE_DOMAINS,
    *FILESTER_DOMAINS,
    *BUNKR_DOMAINS,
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
    "iceporn.club": "iceporn.com",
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
    "nuvid.org": "nuvid.com",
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

# Live-verified hosts requiring canonical Referer + Origin to avoid trailer truncation or HTTP 403.
_REQUIRED_REFERER_POLICIES: tuple[tuple[str, str, str], ...] = (
    ("alphaporno.com", "tier2_tube", "https://www.alphaporno.com"),
    ("hellmoms.com", "tier2_tube", "https://hellmoms.com"),
    ("hellporno.net", "tier3_kvs", "https://hellporno.net"),
    ("porn00.tv", "tier2_tube", "https://porn00.tv"),
    ("charlierose.com", "tier4_social", "https://charlierose.com"),
    ("iframe.mediadelivery.net", "tier4_social", "https://iframe.mediadelivery.net"),
    ("weibo.com", "tier4_social", "https://weibo.com"),
    ("sovietscloset.com", "tier4_social", "https://sovietscloset.com"),
    ("video.igem.org", "tier4_social", "https://video.igem.org"),
    ("vidyard.com", "tier4_social", "https://embed.vidyard.com"),
    ("weibo.cn", "tier4_social", "https://m.weibo.cn"),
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
# Sustained benchmarks for dynamic-origin hosts:
# fullporn.to (rc=8: 2.02 -> 3.97 MB/s), tubedupe.com (rc=8: 1.80 -> 3.60 MB/s),
# josporn.net (rc=6: 5.98 -> 7.19 MB/s; rc=8 regressed TTFB).
_POLICY_MAP["josporn.net"] = "josporn"
_POLICY_MAP["tubedupe.com"] = "tubedupe"
_POLICY_MAP["fullporn.to"] = "fullporn"
_POLICY_MAP["xbabe.com"] = _XBABE_POLICY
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


def get_host_policy(raw_url: str) -> HostPolicy:
    """Return adaptive concurrency, stall watchdog, and header policy for `raw_url` in O(labels)."""
    parsed = urlsplit(str(raw_url or "").strip())
    host = _strip_host(parsed.hostname or "")
    if not host:
        return _UNKNOWN_DEFAULT_POLICY

    # Bunkr CDN mirrors throttle hard at >2 parallel ranged streams.
    if (
        host.startswith("dl.bunkr")
        or "cdn.cr" in host
        or host.endswith(_BUNKR_CDN_SUFFIXES)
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
