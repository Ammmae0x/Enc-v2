"""Pure-stdlib media host registry, mirror normalization, host policies, and error classification.

Zero external or `yt_dlp` imports so parent modules, web intake, Telegram handlers, and the
isolated `python3 -I` worker (`ytdlp_worker.py`) can all share a single source of truth.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_PLAYLIST_ITEMS_LIMIT = 50_000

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
# Live-verified Wave 9 official redirecting mirrors of Tier 1 networks.
WAVE9_TIER1_MIRROR_DOMAINS: tuple[str, ...] = tuple(
    """
    8tube.pro adrianachechik.xxx alexarydell.xxx amateursau.com amateuryouporn.net
    amateuryouporn.org amateuryouporns.com apexfetish.com artsporn.com
    bestfreepornstarmovies.com bestmilfxxx.com biqle.com cangay.com caseycumz.xxx daft.sex
    daftsex.com extremetube.com fapdu.com fapdu.video fapdugay.com freematureporn.top
    freematuresexxx.com freematurexxxporn.com freemilfsexxx.com freemilfxxxporn.com
    freepornsexmature.com freepornsexmilf.com freepornxxxmature.com freepornxxxmilf.com
    freexxxsexmature.com freexxxsexmilf.com freeyouporno.com freeyoupornos.com
    freshporno.net frprn.com gaypornovidz.com gaypornovidz.mobi gayredtube.com
    gayyouporn.net hdpornhub.co hdpornhub.net hdpornhubz.com hdsextube.com homexvideo.com
    jacquieblu.xxx keezmovies.com kiaralord.xxx mariellekarlman.xxx mypornhub.com
    myyouporn.com ponhub.pro porhub.com porn-hab.com porn-hub.live porndb.video pornhits.com
    pornhub-deutsch.com pornhub.co pornhubdeutsch.info pornhubdeutsch.net pornhubgay.co
    pornhubgay.pro pornhubpremium.co pornhubpremium.net pornhubpremium.org pornhubs.video
    pornhubshemale.pro pornhubxxxhd.com pornhutdeutsch.com pornmovieshub.pro
    pornohutdeutsch.net pornxp.cc pornxp.com pornxp.me pornxp.net pornxp.org pornxp.pro
    pornxp.tube pornxp.tv pornxp.video pronhub.video red-tube.xxx redtube.co redtube.movie
    redtube.porn redtube.sex redtube.to redtubee.co redtubehd.tv redtuber.co redtubes.co
    redtubes.xxx spankwire.com taissiashanti.xxx thumbzilla.net thumbzilla.xxx tube8.com.co
    tube8.net vandalvyxen.xxx xh.partners xh.video xhaccess.tv xhamster1.tv xhamster19.tv
    xhamster2.tv xhamster3.tv xhopen.tv xhspot.tv xhtotal.tv xtapes.to youpornos.tv
    yourporno.co
    """.split()
)

# Live-verified Wave 10 official redirecting mirrors of Tier 1 networks.
WAVE10_TIER1_MIRROR_DOMAINS: tuple[str, ...] = ("youporngay.com",)

# Live-verified Wave 11 official redirecting mirrors of Tier 1 networks.
WAVE11_TIER1_MIRROR_DOMAINS: tuple[str, ...] = tuple(
    """
    biqle.org red-tube.net red-tube.org red-tube.pl redtube.cz redtubehd.net redtuber.pl
    redtubes.fr xhamster1.online youporngay.org
    """.split()
)

# Tier 1: Primary tube networks & regional/mobile mirrors (built-in yt-dlp + hardened profiles).
TIER1_TUBE_DOMAINS: tuple[str, ...] = (
    *"""
    pornhub.com pornhub.net pornhub.org pornhubpremium.com redtube.com youporn.com tube8.com
    thumbzilla.com xvideos.com xvideos2.com xvideos3.com xvideos4.com xvideos5.com
    xvideos9.com xvideos.es xnxx.com xnxx2.com xnxx3.com xnxx.tv xhamster.com xhamster2.com
    xhamster3.com xhamster4.com xhamster5.com xhamster8.com xhamster12.com xhamster13.com
    xhamster17.com xhamster18.com xhamster19.com xhamster.desi xhamster1.desi xhamster2.desi
    xhamster3.desi xhamster4.desi xhamster19.desi xhamster42.desi xhms.pro xhvid.com
    spankbang.com spankbang.party eporner.com redtube.net xhamster18.desi xhamster20.desi
    xhamster43.desi xhamster44.desi xhamster7.desi xhamster8.desi xhchannel.com
    xhofficial.com xhopen.com xhspot.com xhtotal.com xhwebsite.com xhwide.com xv-ru.com
    xvideos-ar.com xhadult.com xhamster11.desi xhamster12.desi xhamster14.desi
    xhamster15.desi xhamster16.desi xhamster17.desi xhreal.com xvideos.in xhamster40.desi
    xhamster41.desi xhamster45.desi xhamster46.desi xhamster49.com xnxx.es xnxx.xxx
    xnxx20.com xnxx40.com xnxx45.com xnxx59.com xnxx74.com xvideos.tube xvideos47.com
    xvideos51.com xvideos53.com xvideos61.com xvideos67.com xvideos74.com xhaccess.com
    xhamster.me xhamster.org xnxx.health xnxx100.com xnxx101.com xnxx103.com xnxx104.com
    xvideos91.com xvideos92.com pornhub.it pornhub.live pornhub.me pornhub.pro pornhub.tube
    pornhub.tv redtube.cc redtube.de redtube.es redtube.fr redtube.it redtube.me redtube.org
    redtube.pl redtube.pro redtube.tube redtube.tv redtube.vip tube8.cc tube8.it tube8.org
    tube8.tube xhamster.best xhstream.com xnxx105.com xnxx107.com xnxx108.com xnxx109.com
    xnxx111.com xnxx114.com xnxx115.com xnxx116.com youporn.tube
    """.split(),
    *WAVE9_TIER1_MIRROR_DOMAINS,
    *WAVE10_TIER1_MIRROR_DOMAINS,
    *WAVE11_TIER1_MIRROR_DOMAINS,
)

# Live-verified Wave 9 non-KVS adult tube domains and flat mirrors.
WAVE9_TIER2_DOMAINS: tuple[str, ...] = tuple(
    """
    101gaytwinks.com 18chinesehentai.live 18prontube.live 18tube.cc 18tube.me 18tube.org
    18tube.pro 18tube.tv 18tube.vip 1asiporno.top 1fetish.org 1glamour.com 1porn.org
    1sylviasaint.com 1tbporno.com 1xxxpics.com 21sextury.cc 24porno.video 3dhentai.org
    44sex.com 4kporno.xxx 6porn.cc 91porny.org absoluporn.com absolustreaming.com
    accessmatures.com actiongirlsxxx.com adultpornothumbs.info adultpornoxxx.info
    adultsexporno.info adulttimefilms.com adulttimegay.net adultvideoshd.com
    adultworktube.com ahentaitv.com aifapper.com aifapper.net aifapper.org aigayporntool.com
    aigeneratedpornvideo.com aiimagetovideoporn.com aishemaleporn.com aivrpornpro.com
    aixxxtube.com aliengays.com alledepornos.com allthingsamateur.com allxhentai.net
    allxporno.net allxxxsite.com alt-fickt-jung.com alterotic.com altyaziliporno.org
    amateuralluretube.com amateurbigsex.com amateurfapper.com amateurgalore.net
    amateurgirlfriends.net amateurgirlsvideos.net amateurhd.com amateurjav.com
    amateurmasturbations.com amateurmex.com amateurpussytube.com amateurs-next-door.com
    amateurscrush.com amateursex.win amateursexvidz.com amateursubs.com amateurvids.net
    amateurwivesvideos.com amateurxxx.one amature.cc amazingfilms.com amercanporno.info
    amoursextube.com analbigass.vip analcave.com analcreampie.net analfuckvidz.com
    analpornobaza.fans analporntubes.com analsexvideos.xxx analsexvids.com analvids.net
    angienoirfilms.com animatedpornoclip.info animehentaivideos.xxx animeporn.org
    animeporn.red animeporn.xxx animesex.me anonvault.video anothergaymovie.com
    antarvasnapornvideos.com aphera.co arabshentai.net arabysexy.com armenian-porn.cc
    armporno.cc arquivoporno.com.br arteya.xxx asianboobsvideos.com asianclips.com
    asiancutie.vip asiangay.vip asianpornfilms.com asianporntubes.com asianrawvideo.com
    asianshemaletube.net asiporno.click asiporno.com asiporno5.top ass-hole.vip
    ass-parade-sex.info assstretching.vip atube.sex atube.xxx autoerotic-asphyxiation.com
    av911.tv avantajados.com avideos.xxx avjav.bz axothots.com azersex.top azmen.com
    aznude.co azwakeboardassoc.com babelka.com babesbang.com baddietube.com badjav.com
    badmilfstube.com balkanjizz.com banned.porn barebackplus.com bbcpornonly.com
    bbcuckold.com bbwporn.sex bbwvideos.cc bdsexvideo.com bdsmculture.com bdsmkings.com
    bdsmporn.one bdsmporn.top bdsmporndeals.com bdsmsextapes.com bdsmstreak.net
    bdsmtubevids.com bdsmxxx.net bearporn.top bedroom-amateurgirls.com beegvideoshd.net
    bemefi.com benefitmonkey.com beriporno.ru beriporno.xyz bestmalevideos.com
    bestpornweb.site bestvideoporntube.com bestvrporn.net between-legs.com
    bezmaksasporno.com bffstube.com bfvideo.co bigassporn.me bigasstubes.com
    bigblackcockvidz.com bigcockstubehd.com biggaysingdublin.com biggestmaturetube.com
    biglesbiantits.org bigsexvideos.com bigtitsporntubes.com bigtitsraw.com
    bigtitsroundassmovies.com bigtittytube.com bingato.com bisexualpornhdtube.com
    bitolgayasor.com bjraw.com bjtube.info blackasspornclips.com blackfused.com blackgay.top
    blackgay.tube blackgaypersonals.net blackmaturevideos.com blackonblackcrimetube.com
    blackpaybacktube.com blackrawed.com bladowxxx.com blondesexvidz.com blowjobit.pro
    blowjobporn.top blowjobporntubes.com blowvr.com boafoda.porn bokepboz.co bokepboz.com
    bokepboz.mom bokepboz.net bokepboz.org bokepboz.tv bokepboz.vip bokephq.cc bokephq.co
    bokephq.com bokephq.live bokephq.net bokephq.org bokephq.tv bokepi.com bokepkamu.com
    bokepud.in bondagevideoz.com boobalicious.info boppingbabes.com brasilhentai.club
    bravopornos.com breedmaterial.com britishgrannyfuck.com brunettesexvidz.com
    brutaljav.com bubbaporn.com bubblebutt.tv bubbleclips.com bubbleclips.net
    bubbleclips.org bucetaflix.com bucetaflix.site bucetinhas.net bunnylust.com busgay.com
    bustylatina.net buttfuckingbunch.com buzzporn.video bwcporn.top bwlesbians.com
    caldamoglie.com callmehot.com canadagayrealestateagent.com cartoonporno.art
    cartoonporno.cc cartoonporno.net cartoonporno.sbs cartoonporno.xxx cartoonpornz.com
    cartoonprn.com cat3movie.club caucasian.xxx cavporn.com cenasporno.com chaosgay.com
    charlesnewmandesigner.com chechenporno.pro chilenateca.com chillfap.com
    chinasexgirls.com chinasexmovies.live chinesegay.vip chubbyboobstube.com
    cinemaporntv.com clickto.money clip2vip.co cliphotss.com clipxvk.com clubblue.xyz
    cmilf.com cnporno.com collegeporn.xxx collegerula.com colombiancastingcouch.com
    cordobagay.ar cordobagay.com.ar cosplaypornvideos.com cosplaythots.com crankers.com
    creamgangs.com creampiedasians.com crossdresserhub.com cuckoldinterracialporn.com
    cuckonly.com cumshotsexvidz.com cumsluts.vip curebdsm.com customfetishclips.com
    czechdeviant.com czechgays.com dachix.com daddies.top daddygaymovies.com daftxxxtube.com
    dailyhotshots.com dailyxporno.com deadlockhentai.com deepthroattube.org
    deluxepornstarmovies.com desi-xnxx.cc desi.kim desi.net desibf.net desichudai.org
    desifakesedit.work desifap.net desijerk.com desikamababa.com desimms.com.co desinx.com
    desiporn.com.co desipornvideo.net desipornvideos.xyz desisex.cloud desisex.top
    desisexclips.net desisexvdo.com desivideo.net desivideo.us desiwebporn.com desixxn.com
    desixxx.biz desixxxvideo.com desixxxvideos.cc desixxxzone.com detentiongirls.tube
    deutsche.video deutschpornokino.com devildommes.com dhdtube.com diaryofamilfpage.com
    dilfgayporn.com dirtyee.com dirtyrhino.com dirtyship.com dojki.tube domfap.net
    dominam.com domsexy.com donkparty.com donna-nuda.it donsfreeporn.com dontwatchporn.pro
    doodhwali.com dpfanatics.tube dpporntube.com ducksfeetlinks.com dvdgayporn.com
    dykedtube.com ebonyassclips.com ebonyuncut.com ebumku.com ebun.tv ecoporno.cc
    ecoporno.ru ecoporno.top efukt.net efukt.org einpornodeutsche.com eispop.com
    elitepornos.com emogay.com empflix.cc empireamateur.com enjoyx.com enjoyx.me
    enstagirls.com epornerhd.com eroasmr.com erodama.fyi erogarga.cc eromeporno.com
    erostreaming.com erothots1.com eroticaphd.com eroticasearch.net eroticax.org
    eroticbeauties.com eroticezine.com erotichentaihub.com eroticheseks.nl erotichna.com
    erotichna.live eroticmv.cc eroticmv.me erotictube.com.br eroticwifes.com
    erotik-von-nebenan.com erotika.nl erotikashow.hu erotique.nu erotischekontakte.org
    errrotica.com esvideosporno.com eveningerotica.com evilerotic.com evvivaporno.com
    experiencedmom.vip extbdsm.com facefuckingtube.com fagalicious.com fansex.cc
    fansporno.com fantasygf.com fantasygf.net fantasygf.org fapabelno.com fapabelno.org
    fapadise.com fapdungeon.com fapello.pics fapguru.name fapguru.one fapguru.pro
    faphaven.com faplane.com fapnut.com fapnut.net fappis.com fapreel.com fapreels.com
    faptape.com faptuary.com fapups.com fapwiz.com fapyou.com fastmobilporno.info
    favoritexxxvideos.com fcjav.com feetfootporn.com femdomxvideos.com femmenue.live
    fetish-maniac.club fetish4all.com fetishblue.com fetishfights.com fetishjob.net
    fetishpond.com fetishporntubes.com fetishsexpics.info fetishsexvidz.com fetishxxxtu.be
    fetishxxxtube.de fetishz.com fightjav.com filmep.com filmesporno.blog filmesporno.co
    filmesporno.tv filmikiporno.tv filmnudes.com filmx.info filmyxxx.pl first-time-sex.com
    firstvideobabes.com fjbtube.com flashyvideos.com fleshed.net flixjunkie.com
    folieporno.com foot-fetish.club footfetishforfree.com footfetishts.com footgoon.com
    footsiebabes.tube foroporno.com forzaporno.com francetubersex.com freddiesworld.co.uk
    freecumshothdtube.com freeczech.com freefemdomhdtube.com freeflashpornmovie.com
    freeflashpornmovies.com freeflashpornmovies.net freeflashpornvideo.com
    freeflashpornvideo.net freeflashpornvideos.net freegaypornvideos.org freehdvideos.xxx
    freemature.tube freeporn-tube.com freepornfox.com freepornmovies.biz freepornok.com
    freesexvideos.xxx freeuseporn.com freevideo.to freexxxvideo.ru freexxxvideo.win
    freexxxvideos.cc freshfreepornvideos.com frpornosexe.com ftmfetish.com ftmplus.com
    fucked1tube.pro fuckedtubexxxcn.com fucking-now.com full-hentai.net fullmovies.xxx
    fullporn.xxx fullpornvideos.xxx funnypornomovie.info fuqster.com furbooru.com
    fussfetisch.io futanari.vip futatube.com fyptt.com fyxporn.co fyxstream.cc
    galacticbabes.com galacticsluts.com gapingbutt.com garotaporno.com gay-bareback.biz
    gay0day.net gayadpros.com gayamericanporn.com gayasiananime.com gaybangtube.com
    gaybears.xyz gaybisexporn.com gaybullies.com gaycelebstube.com gaychannel.one gayclub.cc
    gaycocks.org gaycruisingporn.com gaydickclip.com gaydisruption.com gaydongtube.com
    gayeroticmedia.com gayexam.com gayfap.net gayfetishxxx.com gayflood.com
    gayfolksmovement.org gayforfans.eu gayforfans.men gayforfans.tv gayforfans.uk
    gayforfans.xxx gayfrenchkiss.fr gayfucktube.click gayfuckvideos.click gayhardtube.com
    gayhits.com gayhomepics.com gayhomestays.com gayinsitges.com gayisex.com
    gaylatinleche.com gaymalebdsm.net gaymentality.com gaymonstercocks.net gaymuscle.xyz
    gaynetwork.com gaynewengland.net gaynudes.fr gaypad.net gaypersonalss.org gayporn.de
    gayporn1hdxxx.pro gaypornarchive.com gaypornbuddies.com gayporncorner.com
    gaypornflicks.com gaypornforiphone.com gaypornhd.xxx gaypornhdin.com gayporno.blog
    gayporno.pics gayporno.tv gaypornonline.com gaypornstarstube.xxx gaypornvideo.org
    gayqx.com gayrhodeislandsingles.com gayrideger.com gaysandtwinks.com gaysass.com
    gaysize.fr gaysmovie.com gayssingles.org gaytherapies.com gaythrills.com gaytrades.com
    gaytube.fyi gaytube.net gaytube.tube gaytube.tv gaytube.xxx gaytubecock.com
    gaytubenude.com gayvideosnetwork.com gayvideosxxx.com gayvisiontube.com gaywarwick.com
    gayweddingguide.net gayweddingsdj.com gaywellington.org gayxo.co gayxps.com
    geile-deutsche-pornos.com geilefilmpjes.eu genshinimpact-hentai.com germanpornos.com
    germanpornos.de gfycatporn.com ghettogaggerstube.com giantess.video
    giantesspornvideos.com gifsporno.com gigasextube.com girdlemilfs.com girlesonly.com
    girlsofdesire.org girlspoopingtube.com girlswholie.tube glamcore.xxx
    gloryholeswallow.com gloryholeswallow.net glowingdesires.com gogay.net
    goindian2.com goloeporno.name goonity.com gorgeoushentai.com goroporn.com
    gotanynudes.com gothvamps.com gotrizzma.com gozarxxx.com gozaxxx.com grahamcluley.com
    grannychannel.com grannyfever.com grannymilfporn.com grannytubeclips.com grannyvsbbc.com
    grannywildporn.com gratis-sex.tv gratiskutjes.nl gratisneukenin.nl gratispornofilme.org
    gratiszeiger.com gratuit.xxx growbokep.co gsexytrans.com.br gtflix.cz gtflix.tv
    guiagaycolombia.com gujaratixxxvideos.com gulfsexx.com halloporno.com handjobdom.com
    handjobporn.top handjobsexmovies.com hardcore-fuck.info hardcoregaytubeporn.com
    hardcorehdtube.com hardcorepartyingmovies.com hardcoresexvidz.com hardporn.tube
    hardpornlinks.com hardrawsex.com hardwerk.com hcavideos.com hd-pornos.net hd-pornos.tv
    hdgayporntube.com hdindianxvideos.com hdporn.gg hdporn.hu hdporn.org hdporn.watch
    hdporn6.com hdporn92.com hdporn92.to hdporner.org hdpornos.net hdsvideo.com
    hdtnaflix.com hdtube.sex hdtubexxx.net hdvideosite.com heartvids.com heavyfetish.fans
    hentai-cosplay-xxx.com hentai-vip.com hentai.yoga hentai24h.tv hentai3d.vip
    hentaianimeporn.com hentaianimezone.com hentaibaza.com hentaicos.com hentaienglish.com
    hentaiera.com hentaiera.xxx hentaifox.com hentaifu.net hentaileague.com hentaimore.com
    hentaimuse.com hentaipassword.com hentaisenpai.net hentaisenpai.org hentaisub.tv
    hentaitoon.tv hentaivc.blog hentaivui.net hentaixxxmanga.net hentaiz.mobi hentaiz.tube
    hentay.co hentsex.com henvids.com herfirstlesbiansex.com hetesexvideos.nl heydouga.com
    heygayporn.com hijabporn.vip hindibfclips.com hindibfvideos.com hindisexxvideos.xyz
    hip.porn hiperotica.com historicbondage.com historicerotica.net hobybuchanon.com
    hoesporntube.com hohovideos.com hollandseporno.com homemadeanalporn.com
    homemadegaymovies.com homemadesexvidz.com hornyfap.net hornygaymovies.com
    hornymilfs.info horriblevideos.com horrorsex.net horrorvamps.com hot-cartoon.com
    hot-matures.com hot-matures.tv hotbabeserotica.com hotbabesinstockings.com
    hotbabessexy.com hotdesikahani.com hotdesivideos.com hotexboyfriend.com hotgayflicks.com
    hotgaysex.pics hotgayvideos.com hotgfvideos.com hotlesbain.net hotlush.com
    hotmilfmoms.info hotmilfs.sex hotmilfzone.com hotpornclips.com hotsouthindiansex.com
    hottrans.vip hottube.cc hotxxxpics.net ibradome.com igayporn.com igaytube.tv
    ilikegays.com illegallyblondes.com indianporn360.com indianpornxx.com
    indiansexmovies.club ingyenporno.eu instagrammerin.de instragrameuse.fr
    interactiveporn.porn irlsluts.com istudiosg.com janacovanude.com japanpornvideos.com
    javenglish.cc javhd.com javhd.net javhub.com javplayer.org javsiri.com javtube.org
    javuncensored.tv javuncensored.vip javvideos.com javx.cc jeena.net jerkdolls.com
    jeuxdesexeenligne.com jiuselu72.com jiuselu74.com jockpack.com jockporn.top justporn.cc
    justporn.vip justsext.com justswallows.live justthegays.cc justthegays.me
    justthegays.porn justthegays.sex justthegays.tube justthegays.xxx kantotflix.ph
    kantotflix.tv karlikporno.com katestube.net katorsex.me kavkazporn.org kayatan.cx
    kayatan.org kellyfind.co kellyfind.net kif.tube kingbokep.cc kingbokep.com kingbokep.pro
    kingbokep.tv kitanalure.xxx krossdressing.com kutombana.video kzpizda.cc ladyboy.kim
    lalamasa.cc lalamasa.com lalamasa.mobi lalamasa.net lalamasa.org lapippa.com
    latinahomemade.com latinx.me lbfmaddiction.com lechetube.net legalporn.porn
    legalporn.xxx legalporno.movie legalporno.porn legalporno.sex legalporno.tv
    legalporno.video lesbenpornos.tv lesbian-tube.tv lesbianlustvideos.com lesbianraw.com
    lesbianvideotubes.com leslez.com lezcuties.tube lezkey.com libertines.me lootedpinay.com
    loufeng1.com loveporn.xxx lucasentertainment.com luckyhumpers.com lustreels.net
    lustreels.tube lustylist.com lxtube.com m-porn.xxx maalmasti.com made.porn malay.sex
    maleserve.tv manebooru.com manebooru.net manebooru.org mangahentai.blog manurefetish.com
    marilynchambersxxx.com mature.porn mature.sex mature.xxx maturemomspornxxx.com
    maturepop.pro matureporntube.tv maturepornvideos1xxx.pro maturepornxxxsexvideo.com
    maturesvr.com maturevideosexpornxxx.com maturexxxsexvideos.com mclassbrasil.com.br
    megamilftube.com mein.sex mencelebrities.com mhentai.vip miasfeet.com middleeastporn.vip
    milf.kim milfaffection.com milfclit.com milfcoaching.com milfdedicated.com milfdp.com
    milfnut.com milfnut.vip milfonly.com milfsex.tv mixedwrestling.com mixedwrestling.video
    mommahorny.com momporn.net mompov.porn moms.xxx momzr.com monporno.fr mostlyboobs.com
    multporn.com multporn.net myebonygf.com mylesbogf.com myporn.tube myxxx.tube myxxx.vip
    myxxxstars.com mzansitok.com nacktefrauen360.de naijauncut.com naijaxx.com
    nakedmilfs.net nakedmusclegirls.com nakedonthestreets.com napiszex.com nastycarsex.com
    nederporn.tv neporn.cc neswangy.to newporn.pro nextporn.com no-limits.biz nobita.me
    nohandsbj.vip nomonkey.biz noodlemagazine.net nude-milf.info nudeceleb.video
    nudeshare.cc nudeshare.com nudewomenpics.net nunuporn.com nworship.com ohgirlfriend.com
    oldcocksarea.com olderfinger.com oldermommy.com olderwanker.com oldnanny.com omasex.tv
    omegleporn.me onlydudes.tv onlygay.tv onlyhindisex.com onlypmv.com oolveris.com
    oppaibby.video otakufans.co overpornwatch.com pampaporno.com pantyhose4u.net
    pantyhosepinups.com paulstamatiou.com pawg.porn pawg.xxx pawgvideo.com picanteca.com
    pinayhunter.org pinaykantot.cc pinaykantot.com pinaysource.tv pinklov.com pinuderest.com
    pissvids.com planetsluts.com podjav.com podjav.tv pomporn.com porcore.com
    porn-coupons.net porn-hd.xxx porn-video-clips.net porn15s.com porn3dx.com porn4days.biz
    porn4days.cc porn4days.com porn4days.net porn4days.org porn4days.pw porn4days.red
    porn6.vip porn67.com pornaar.com pornafilm.net pornbeurette.com pornbl.com pornbolt.com
    pornborne.com pornbts.com pornbub62.com pornbus.com pornbusy.com porncastle.com
    pornclips.top porncorporation.com porncoupons.org pornd.cc pornd.pro porndaily.video
    porndr.tv pornenix.net porner.xxx pornfidelity.co pornfidelity.com pornfidelity.org
    porngifs.tv porngosh.com porngutter.com pornhd8k.co pornhd8k.com.co pornhomemade.com
    pornhubxxl.com pornid.pro pornmaturetube.tv pornmonde.com pornmovies2.net pornmz.com
    pornmz.net porno-public.cc porno-report.com porno-rus.com porno.lease porno.vegas
    porno365.cv porno365.sexy porno666.link pornoafricano.net pornoanal.top pornoara.cc
    pornobrasil.xxx pornobrasileiro.tv pornocast.vip pornoculonas.net pornocurto.com
    pornodor.vip pornoente.com pornoente.tv pornofaresi.com pornografiya.net
    pornografiya.top pornogratis.fun pornogratis.vip pornohub.hu pornojet.pl pornok.hu
    pornokura.ro pornoland.cc pornole.tv pornolegendado.net pornolegendado.org
    pornolegendado.vip pornolena.net pornomadina.org pornomax.hu pornomonster.com
    pornooblako.com pornooblako.space pornopark.de pornopicanton.com pornoplus.nl
    pornorak.cc pornorak.com pornorama.porn pornorama.xxx pornososki.com pornotrans.net
    pornotrans.xxx pornotribune.com pornotube.sk pornotumblr.com pornotut.cc pornouz.pro
    pornouzz.com pornovzad.xyz pornoweb.hu pornox.hu pornoxota.blog pornoxxx.gr pornoz.cz
    pornplays.com pornsearchtube.com pornshui.com porntester.com porntok.io pornvideohub.sex
    pornvideos.is pornworld.to pornxp.co pornxp.ph pornxp.vip pornxvideosbr.com pornxxxhd.cc
    pornxxxvideos.cc pornxxxvideos.net povjp.net pregnant-porn-videos.com prendiporno.tv
    privatesextube.vip prop8isgay.com prostoporno.fun prostoporno.net prostoporno.red
    prostoporno.tube ps-videos.com ps-videos.net ps-videos.org ps-videos.vip pubjav.com
    puffynetwork.com punci.tv puremature.tv quadrinhoseroticos.com.br queercrush.com
    quinn69.com r18hub.cc r18hub.com rahaporn.com rainbowswingers.net rapbeh.cc rawdicks.com
    realamateurporntube.com recordbate.cc reelsmunkey.com roidedgoon.com rossoporn.com
    roughfacials.com rubias19.com rubias19.tv rubsticks.com rule34.com.co rule34vault.com
    rule34vault.xxx rule34video.co rule34video.io ruporn.xxx russkoe-porno.xxx russkoe.xxx
    savitabhabhivideos.com seexux.com seksvideo.org semyana.club semyanaes.top
    senepornobabi.com sex-4-you-wifes.com sex-hd.xxx sex-pornoclub.com sex-simulator.net
    sexbaba.co sexfilme.xxx sexfilmekostenlos.top sexfilmsnl.nl sexgifs.tv sexgirlpron.live
    sexic.net sexividio.fun sexjk.com sexmaturetube.tv sexpebune.net sexvid.me
    sexy-streaming.com sexyandfunny.com sexychinaporngirls.click sexyhub.org sexymeet.tv
    sexyvideo.com.co sexyxxxmovies.pro sezozz.com sfmcompile.com sharedcreamed.com
    sharedpussy.com shemalegape.com shemalekeiraverga.com shemales.porn shemalesfucked.com
    shesbed.com shodka.net shofsex.com silkengirl.net silverdaddies.porn slutchallenge.com
    smutindia.com smutindia.net socialmediagirls.com software-fuer-engagierte.de soloq.xxx
    some.porn sosalkino.pw sosveta.com spacexxx.com spankingtube.com spankwire1.com
    spicy-box.com spicy-box.net spicygay.com sporno.cc sporno.net spornof.pro starjerk.com
    streetvideos.com studfist.fans suckmevr.com superhentai.blog superporn.me svideos.xxx
    swallowbay.com sweetlicious.net szex.me szex.tube szexfilmek.com tamilsexvdo.com
    taxi69.com tbjav.com tenshigao.com terrorhouse.com tgirls.com the-joi-database.com
    thehun.com thepornator.com thetittyfuck.com thickasshole.com thirsthub.cc
    thisxvideos.com thotchicks.com thotchicks.video thothd.com.co thotsking.com
    throatpie.vip tiashorts.com tikporno.blog tikporno.net tikporno.tv tiksexo.com
    tikxvideo.com tikxvideo.net tikxvideos.com tikxvideos.net tinyavideo.com titanmen.info
    titsintops.com tokfap.com topgayxxx.com trahkino.com trahkino.net trailertrashtv.com
    transevil.com transfixed.tube transxxxtu.be trendyfap.com trixxx.hu tryboobs.com
    tube-porno-mature.com tubeofmatureporn.com tubepornlist.net tubesex.cc tubev.pro
    tubevs.pro tubezzz.net tukif.com tukif.porn tushanal.com twinkporntubehd.com
    twunkporn.top tynkl.net ukporn.xxx ulmf.org ultrahorny.com uncensored-hentai.top
    updatedpornsites.com uplust.com uplust.net uplust.org urdesi.com uzbekcha.cc
    uzbporno.com uzporn.pro valoranthentai.net vazounudes.com velocityxfilms.com
    vid2porn.com videoamateur.cc videobabes.club videohive.net videomatureporntube.com
    videomonstr.com videopornogay.xxx videospornocolombiano.com videospornotrans.com
    vidtube.tv vidway.com villagesexvideos3.com vintagecuties.com viralchut.com vireopub.org
    virgingaysecrets.com vkusnyaha.com vkuvk.com vkuvk.net voglioporno.cc voyeurmonkey.org
    voyeurmonkeyamateurs.com voyeurmonkeyvideos.com vrbgay.com vrbtrans.com vrlatina.com
    vrpornlist.com vsexi.net w1mp.com wankitnow.com watchersweb.com watchporn.co
    weliketosuck.com wetvibe.com whornyfilms.com wifetube.xxx wild-gay-college-parties.com
    willie.nl wmaf.me wrecked.tube xerotica.com xgluz.com xhentaitube.com xisiso.com
    xlecx.com xmegadrive.me xmissy.com xmoviesforyou.top xn--3dsq7teoyo9d.com
    xn--94qy09a6nz5ui.com xn--porn-tqa.net xnxxfr.com xnxxhindi.com xnxxxvideosxxx.com
    xorgasmo.com xorgasmo.net xpaja.net xporno.pl xtok.cc xtorjack.cc xtorjack.me xv-ru.net
    xvideo.gratis xvideos-xxx.net xvideos.do xvideos10.blog xvideos2.cc xvideosamadores.com
    xvideosbr.blog xvideoshd.tv xvideosonly.net xvideosonly.vip xvideosprive.net
    xvids247.com xvix.eu xxx-galaxy.com xxx-gay.club xxx-scifi.com xxxalien.com
    xxxalienbabes.com xxxaliengirls.com xxxcinema.tube xxxculonas.net xxxdarkworld.com
    xxxdata.net xxxfashionmodels.com xxxfetishbabes.com xxxfetishstars.com xxxgalactic.com
    xxxgothgirls.com xxxmaturesexporntube.com xxxmoviesonline.com xxxnu.com xxxpawn.xxx
    xxxperuana.com xxxporner.com xxxpornstar.org xxxpornvideox.com xxxratedonline.com
    xxxsatanic.com xxxspacebabes.com xxxspacechicks.com xxxspacegirls.net xxxsylviasaint.com
    xxxterror.com xxxvamp.com xxxvampire.com xxxvdo.org xxxvdo.vip xxxvideo.boo
    xxxvideos.asia xxxvideos.blog xxxvideos.porn xxxwwwcom.com xyi.mobi y3dfhentai.vip
    yesporn.cc youperv.com yummyporntube.com zenra.co zoompussy.com
    """.split()
)

# Tier 2: Extended public tube, amateur, high-bitrate & booru/anime ecosystems.
TIER2_TUBE_DOMAINS: tuple[str, ...] = (
    *"""
    hqporner.com motherless.com rule34video.com beeg.com drtuber.com nuvid.com sunporno.com
    porntrex.com pornone.com pornflip.com porntop.com sexu.com tnaflix.com empflix.com
    heavy-r.com thisvid.com camwhores.tv gotporn.com fuq.com porn.com pornhd.com porn00.org
    porn300.com pornhat.com porngo.com vporn.com xozilla.com xfreehd.com anysex.com
    tubegalore.com pornkai.com 4tube.com fux.com pornerbros.com slutload.com hellporno.com
    xxxbunker.com fapello.com erome.com iwara.tv hanime.tv rule34.xxx gelbooru.com
    danbooru.donmai.us e621.net pmvhaven.com rexporn.pro fullporn.to youjizz.com xbabe.com
    noodlemagazine.com 3movs.com 7mmtv.sx alotporn.com alphaporno.com bravoporn.com
    bravoteens.com cumlouder.com erome.tv gayboystube.com hdporn.video hdsex.org
    hellmoms.com hentaicity.com hentaiworld.tv homemoviestube.com lovehomeporn.com mature.nl
    moviefap.com nudevista.com peekvids.com playvids.com porn00.tv porn7.xxx pornhd.tube
    pornjam.com pornovoisines.com pornv.xxx pornwhite.com realbooru.com sextvx.com
    shameless.com superporn.com tabootube.xxx teenxy.com thothub.to thothub.is thothub.lol
    thothub.mx thothub.org thothub.ru tubev.sex vikiporn.com vporno.tv watchmygf.me
    watchporn.to x-x-x.video xhand.net xmegadrive.com xmegadrive.tv xxxymovies.com
    yespornplease.sexy zbporn.com zenporn.com bdsmstreak.com beeg.tv daftsex.app
    derpibooru.org ebony8.com eroprofile.com fetishshrine.com freepornvideos.xxx
    fullxcinema.com gaytube.com hd-easyporn.com hdporn.net icegay.tv justthegays.com
    kaotic.com leakgallery.com littv.com machotube.tv megatube.xxx porngem.com pornhd.xxx
    pornrewind.com pornv.org rule34.paheal.net sfmcompile.club shemale6.com shemalestube.com
    thothub.vip xrares.com xshemale.tv xxxfiles.com zbporn.tv amateur8.com analvids.com
    freeporn8.com furbooru.org gay0day.com hentaisea.com hentaiworld.me jizzonme.org
    lesbian8.com manebooru.art manporn.xxx mygaytube.com naughtymachinima.com nudez.com
    porncake.com pornway.com pornwex.tv recordbate.com rule34.us rule34.world rule34.xyz
    rule34hentai.net sakugabooru.com tabooporn.tv tantabus.ai tokyomotion.net trendyporn.com
    xbooru.com xlecx.one xtits.com xxxshake.com xxxvogue.net beeg.click beeg.today erome.boo
    manyvids.com pervclips.com shooshtime.com 91porny.com cam4.com daftsex.porn efukt.com
    fapguru.com gayporn.name hdpornvideo.xxx heavyfetish.com hentaicloud.com hornyfap.com
    hotscope.tv mylust.com onlygayvideo.com porndroids.com pornhd.cc pornoflix.com
    pornorama.com pornreels.tv porntry.com rule34.tube taboodude.com tabooporn.xxx
    thehun.net thothub.tube vnxvideos.com vrsmash.com xdporn.com xpee.com xporntv.com
    xvideos-fr.com xxxfollow.com youramateurporn.com 12milf.com 3dhentai.tube 8kmilfs.com
    8kteens.com abchoes.com aflamaljins.com ah-me.com aliensfuckedme.com allmatureporn.tv
    amateurest.com amateurporn.me amateurtvx.com analacrobats.com analbitching.com
    analporn.com animationsxxx.com animesex.club anygay.com anyshemale.com arabxn.com
    arporntube.com asianporn.tube asianxxx.tv assfocused.com babes34.me babestare.com
    baddies.xxx ballsandboobs.com bigassporn.tv bigassporni.com bigcocker.com bjchicks.com
    blacksexvideos.xxx blowjobit.com blowjobs.pro bravoerotica.net buzz.porn cartoonporn.pro
    cartoonporn.tv celebsnudeworld.com celebsroulette.com chinesexxxporns.com
    chinesexxxtube.com clicporn.com cougarpornic.com cremz.com cuckold69.com
    cuckoldsporn.com daftsextube.com damplips.com danude.com deinesexfilme.com desiporn.one
    dirtydirtyangels.com draftsex.porn drpornofilme.com dyketube.com edgequeens.com
    epicgfs.com erogarga.com eropornx.com erosberry.com eroticbeauties.net faapy.com
    fapbraze.com fapdig.com feet9.com femdomhd.net femefun.com filmepornonline.org
    filmy69.pl finishhim.com fleshed.com fpo.xxx freeblackporn.net freehdinterracialporn.in
    freexcafe.com friskysluts.com fuqqt.com fyxxr.to gay3x.com gayjuice.com gaymenring.com
    gaypornhd.com gayporno.fm gayporntube.com gayxo.com gayxxxporns.com gogonu.com
    halloporno.net handjobhub.com hardsexvids.com hcbdsm.com hdporner.me hdpornos.xxx
    hdporntube.xxx hdpornvideo.net hdpussy.xxx hdtube.porn hello.porn hentai-moon.com
    hentai0day.com hentaianime.tv hentaied.com hentaimovie.tv hentaiplay.net hentaiprno.com
    hentaisex.tv heureporno.com highheelsporno.com himmangood.com hokagay.com homo.xxx
    hoodamateurs.com hotamateurporn.com hothdsex.xxx hotporn.tube hotshag.com hqporn.xxx
    ikisoda.com interracialporn.xxx inxxx.com japonporn.top javsiri.cc javx.org just.xxx
    katestube.com kellyfind.com kisshentaiz.com koloporno.com koreanpornmovie.com
    kusowanka.com kutjeporno.com legitclips.com lesbianporn8.net lesbians-porno.com
    letsporn.com milffabrik.com milfporn.tube milfporn8.net milftvx.com milfzr.com
    mixputaria.com modporn.com mypornhere.com naughtyhentai.com nu-bay.com ohsesso.com
    ohsexfilm.com ok.porn ok.xxx okxxx1.com onlyrule34.com oppai.stream outdoorporn.one
    perfectgirls.xxx perfektdamen.co perkybabes.com pinayflix.me pokingblondes.com
    poldertube.nl porn-center.com porn-star.com porn102.com pornb.com pornbeaver.com
    pornblade.com porncharlie.com porndd.com porndrake.com pornekip.com pornenix.com
    porngap.com pornhd.sex pornid.tv pornid.xxx pornkickme.com pornmehd.com pornmike.com
    pornobebe.com pornobrand.com pornodoido.com pornoente.net pornofisch.com pornogemist.nl
    pornohammer.com pornoits.com pornojon.com pornoklinge.com pornoritze.com pornos4.com
    pornos5.top pornosusi.com pornozebra.com pornpapa.com pornsack.com pornsexload.com
    porntommy.com pornvider.com pornwereld.com pornxxx.tv pornzone.com povgay.com
    projectvoyeur.com publicsexhub.com punishbang.com rat.xxx redpornotube.com relax-sex.com
    relaxporn.net ruleporn.com seemyporn.com sensualgirls.org serviporno.com
    sex-filmleri.com sexente.com sexetag.com sexfilme.net sexfilmetube.net sexsaoy.com
    sextube.nl sextube.video sexvid.pro sexvid.ws sexvid.xxx sexvideo5.com sexvideo9.com
    sexvideos-hd.com sexvids.net sexvr.com shegg.com shemale-porno.com shesfreaky.com
    silkengirl.com slackholes.com sleazyneasy.com swapsmut.com taboovideos.tv tatbabes.com
    teenporn.tube teentvx.com tgirls.xxx thetranny.com theyarehuge.com titanicporn.com
    titstvx.com transdoe.com transfap.com transflix.net tubepornlist.com tubewolf.com
    twistedporn.com upyourdooper.com usersporn.com videoxxx.tv vintageporn.tube
    voglioporno.com vrpornseek.com watch-hentai.com watch-my-gf.com watchanime.video
    wetsins.com wildfanny.com x-fetish.tube x-video.tube xcum.com xgroovy.com xlilith.com
    xmoviesforyou.com xtoks.com xvidioxx.com xxx-porn.net xxxasianporni.com xxxfucker.com
    xxxhomeporntube.com xxxjepanporn.com xxxporn300.com xxxpornvideostube.org
    xxxshemaleporn.com xxxtubeporni.com xxxvidso.com yesporn.vip yougoggle.com
    youhd-porn.com youramateurtube.com yourlesbians.com zeenite.com zzcartoon.com zzgays.com
    0porn.org 18teenporno.tv 18tubehd.com 19teensex.tv 1porn.tv 2busty.net 2jav.com
    3dxxxtoonporn.com 3movs.xxx 3pornstarmovies.com 4gay.com 4kpornvideos.tv 4porn4.com
    6indianxxx.mobi adult-movies.cc adultpublicporn.com adultzonexxx.info african-porn.info
    africanporn.tv alfaporno.ru allclassic.porn allpornomovies.net allsex.xxx alpenporno.com
    amaporn.com amateur-pornos.me amateur.red amateuretsexe.com amateurfrancais.fr
    amateurporn.ooo amorporno.net anal-pornos.com analbabes.porn analegg.com analfuck.top
    analpornovideos.net analpornvideos.xxx analpornxl.com analxxx.one angeltransex.com
    anontube.com antarvasnabf.com anyhdmovie.com anyporn.com apornvideo.com arabx.tv
    arabxmovies.net ashemaletv.com asianpornpussy.xxx asianssex.com asianstreetmeat.com
    asianviralhub.com asianxxx.one ateenporn.net ateentube.tv azerporn.com aznude.com
    aznude.net babeporn.org babevideos.org babextube.com baddielatina.com balancetonporn.com
    ballzdeep.xxx bang-movies.com bangyoulater.net bannedporntube.com bbwporn.love
    bbwtube.porn bbwvideos.net bdsmvilla.com beeporntube.net best18porn.com best3dporn.org
    bestsexpornx.com bestsexpositions.com bestsexpositions.net bestsexpositions.org
    bestsexxxporn.com bigassmonster.com bigassnude.com bigassporn.love bigbootytube.xxx
    bigindiansex.mobi bigtitslust.com bigtitsporn.xxx bigtitstokyo.com bigtitstube.xxx
    bigtitsxl.com blackporn.ooo blackxxx.org blendporn.com blowjobfreeporn.com
    blowjobvideos.xxx boafoda.com bokepvidz.com bokepxsex.com bolly-tube.com bonporn.com
    boobsradar.com boom.porn boxjav.net boy18tube.com boymoviedome.com boysontube.com
    boyvideotube.com brattymilf.tube bravotube.net britishbukkake.com britishteenporn.info
    broporno.org bustygranny.org camboystube.net camporn.tube cartoonpornvids.com
    cartoontube.xxx ceskeporno.cz check.porn checkporno.com checkporno.me checkporno.org
    classicpornscenes.com clipsexhot.org cockmeter.com cockyboys.com collegegaymovies.com
    cosplayfreeporn.com creampiepornstars.com crocotube.com csakporno.hu cuckoldplace.xxx
    cuckoldplacetube.com cuckoldsporn.porn culonasxxx.cc cumcoming.com cumeatingcuckolds.com
    cumgloryhole.se cumshotfreeporn.com cuteboytube.com daleporno.com desibhabhiporn.com
    desichudaixxx.com desimyhub.net desipapa.xxx desiporn.site desisex.xxx desisexy.org
    desitelugusex.com deutsche-pornos-kostenlos.xxx deutschepornos-tube.org
    deutschepornos.tv deutschesporno.net dickefrauen.info doeda.video donpornovideos.com
    doodhwali.xxx drporntube.com dump.xxx dvdgayonline.com easyxporn.com
    einfachmilfpornos.com elitesporno.com enjoyvids.com epawg.com eroticmedia.com
    eroticporn.net erotictube.xxx eurotwinkmovies.com evexxx.com exeporno.club fapaine.com
    fapality.com faphdporn.com faponhd.com fapsrc.com faptrex.com farawaybeauties.com
    femdomvc.com fetishburg.com fetished.com filmeporno.org filmepornohd.xxx
    filmesporno.com.br filmesporno.xxx filmespornos.net filmexxx.info filmexxx.tube
    filmpornohd.xxx filmsexeporno.com filthflix.com findgaytube.com findhername.net
    folieporno.fr footfetishdaily.com footfetishvid.com footjobaddict.com footstockings.com
    freeporn.info freeporno.asia freesex-clips.com freesexarab.com freesexdoor.com
    freeteen.sex freexxporn.net frenchporn.fr fuckedtube.xxx fuckteen.xxx
    fuckyeahcurvygirls.com fulladultmovies.com fulldesisex.com fullhdxxx.com fullsexmovs.com
    fulltube.xxx fuqvids.com futanariasex.com fuxxx.co fyptt.to gay4porn.com gayarabclub.com
    gayasiannetwork.com gayblowjob.tv gayboyshd.com gayck.com gaydudesfucking.com gayel.com
    gayfuck.tv gayfuckporn.com gayguysfilm.com gaymaleporno.com gaymanflicks.com
    gaymobile.fr gayperv.com gayteam.net gaythebest.com gayvideos.xxx geileneuksex.nl
    geiltubexxx.com gfsvideos.com gizmoxxx.com go-gaytube.com gogaytube.tv goindiansex.com
    gold-gay.com goldgay.tv good-gay.com good-gay.tv goodpornvids.com gotcock.com
    grannydump.com grannymommy.com grannynude.tv grannypussy.com grannysex.tube
    gratis-sex-videos.net grigtube.com gulfsexxx.com hammerporno.xxx handjobcasting.com
    hardcoreporn.tv hardcoreville.com havefunporn.com hd-porno.tv hdbigtitstube.com
    hdefporn.com hdhindisex.com hdsex.xxx hdsex2.com hdteen.porn hdteentube.xxx
    hdtelugusex.com hdxxxporn.net heissepornos.net hentaihorizon.com hentaiprn.com
    hentaipulse.com hentaivideo.tube heroine-xxx.com hijabporn.xyz hindiporn.tv
    hindisexfilms.com hisex.pro homemadeporno.net homepornmovies.net hornygayvideos.com
    hot-matures.net hotcreampieporn.com hothindisex.com hotpornvideos.tv house.porn
    hugeboobs.tv hugetits.me icegaytube.tv igayvideos.tv indianhdporn.net indianpornfast.com
    indiansexmovies.com indiansexsagar.com indiansexy2.com indiantube.porn indiantvporn.com
    indianxxxmovies.com indianxxxporn.net iporno.xxx itpornit.com iyottube.ph japvid.xxx
    javenspanish.com javgiga.com javhdr.com javrom.com javstudio.net javsubbed.net
    javvideos.xyz javzeed.com jerk-porn.com jizz.us jizzberry.com jizzboom.com joinporno.net
    jpmilfs.com kainpopoy.com keekass.com kenxxx.com kostenlosexxx.com latinacore.com
    latinapatrol.com latinaporn.one lebianporn.net lebiansex.net lechetube.com lentaporno.me
    linkclipsex.com lolsex.eu lovehairypussy.com lporn.org machogaytube.com
    mainfuckmovies.com malina.xxx mansurfer.com masturbese.com matureclub.com maturenude.tv
    maturepornvideos.xxx maturepornxxxtube.me matures.tube maturesexporntube.com
    maturetubehere.com me-gay.com meinsex.video midiasexl.com milf-porn.xxx milf-pornos.biz
    milf4tube.com milfmoms.tv milfready.com milfs-xxx.com milfspornsite.com milfxxxhq.com
    milkyvideo.com mlookalporno.com mobporno.org momporn.video mompornonly.com momsex.tv
    momstube.me momxxx.org mondetube.com monstercock.info monstercockland.com
    morehardporn.com moviesneek.com moviessexscenes.com mporn.pro mrpornogratis.it
    musasporno.com musclegayclips.com muy-porno.com my18pussy.com myhentaimovie.com
    myhomesex.com mymusclevideo.com myred.tube mzansipornvideos.com neporn.com
    neuedeutschepornos.com newhdxxx.com niceteengay.com nineteenporn.com nineteentube.com
    nudeyoga.net ofporno.ru oldmaturegranny.com omegleporn.to only-brunettes.com
    onlyarabporn.com onlydesiporn.com onlygaymen.com onlyteens.porn opornolar.org
    oriental-tube.com otomatikporno.org overwatchporn.xxx pantiesporntubez.com
    pantyfreeporn.com passionepiedi.com patrolxxx.com perfectgirls.net pervertslut.com
    phimheosex.cc phimsexhanquoc.me phimsexhay.pro phimsexvip.vip platinporno.com
    play8porn.com playhdporn.com poppen-porno.net porkytube.com porn-bokep.com
    porn-freewatch.com porn-uk.com porn300.net porn3g.info porncnn.com porncrop.org
    porncz.com pornd.info porndiff.com pornditt.com porndr.com porndream.net porneff.com
    pornes.xxx pornf.org pornforindians.net pornfriday.com porngun.net pornharbour.net
    pornhd.porn pornhere.net pornhills.com pornhindisex.com pornicom.com pornid.name
    porniox.com pornissimo.org pornjk.com pornjke.com pornki.com pornlab.cc pornluxme.com
    pornmedium.com pornmega.com pornmovies2.me porno-allemand.com porno-fest.ru
    porno-jeans.com porno-kran.ru porno-videot.com pornoadventure.com pornoafricain.com
    pornoamadorxxx.com pornoanne.com pornobengel.com pornoblue.org pornobomba.co
    pornoboss.net pornobriz.com pornocuckold.com pornoculonas.cc pornoeggs.com pornofiel.com
    pornofilmehd.com pornogen.ru pornognomik.info pornogramxxx.com pornogratisdiario.com
    pornogratuites.com pornoitaliano.com pornok.pro pornokaef.tv pornokrol.com
    pornolampa.net pornolandia.xxx pornolena.cc pornolove.ru pornomamki.ru pornomanoir.com
    pornomiks.ru pornomobi.xyz pornoperso.com pornopisa.com pornopizza.it pornoreino.com
    pornoschweinchen.com pornosex.vip pornosexoamador.com pornoshok.ru pornotop.cc
    pornototale.com pornowatch.net pornozing.net pornrain.com pornsv.com porntb.com
    porntubered.com pornu.net pornvcd.com pornvee.com pornvibe.org pornvideomonster.com
    pornvideos.tv pornvideosbest.com pornwize.com pornworms.com pornxp.eu pornxpert.com
    pornxxxweb.com porny.info poshgay.com povjp.com pporn.org pretty.porn prostoporno.art
    psplesbians.com publicfreeporn.com pussyboy.net pvideo.cz qporn.info
    radicaljizzlamtube.com realsexpass.com redporn.cc redwap.sex reference-sexe.com
    ridtube.video roadsexe.com rosextube.com rule34gen.com rupornosex.com rusfap.net
    rusoska.com ruvideos.net segavideo.it semyana.video severeporn.com sex2arab.com sex3x.tv
    sexarbada.com sexbabesvr.com sexbombo.com sexelarab.com sexgayvids.com sexhd.xxx
    sexlesbian.net sexlilarab.com sexmixxx.com sexmoihay.pro sexmoviesbox.com sexnet1.com
    sexng.com sexo9.com sexocasero.tv sexpebune.com sexpester.com sexphimx.pro sexplex.com
    sexporn.pro sexpornosng.com sexprime.xxx sextopone.org sextrungquoc.pro sextubespot.com
    sexu.site sexwithbhabhi.com sexwithgrandma.com sexy-matures.me sexy-milf.net
    sexy-naked.net sexy-parade.com sexybluefilm.com sexygirlsporn.net sexyhive.com
    sexypixel.com sexyxxxporn.net sexzindian.com sheflix.com shemale.movie shemalegape.net
    shemaleporntube.net shemaleporntube.xxx shemalesin.com shemaletv.net simplyanal.com
    simpsons-porn.com sissyflix.com skyrim-porn.com softcoretube.net solopornoitaliani.xxx
    sortporn.com spankjizz.com sporn.info spycock.com suptube.com surfgayvideo.com
    swingerpornfun.com tamilporn.tv teenporn.info teenpornhottie.com teenporno.xxx
    teenporntube.xxx teenpornvideo.me teenpornvideo.sex teenpornvideo.xxx teensexporno.org
    teenslikecocks.com teluguporn.cc teluguporn.tv thematureporn.net theporntube.net
    thicktube.com throatlust.com titshub.com topratedmilfs.com topstransbrasil.com.br
    tpornstars.com trahkino.me trannyvideosxxx.com transfap.org trashyneverclassy.com
    trendpornvids.com tsplayground.com tubehan.com tubewankers.com twinkmovies.xxx
    twinkporn.one ujizz.xxx uporno.xxx userporn.com veporn.com veryfreeporn.com
    verygayboys.com videojav.com videoporn.tube videoputaria.com videospornogratisx.net
    videoxxx.sex vintagepornvideos.cc vipporns.com vrsumo.com vrxtube.com watch-porn.net
    watch.porn watcherotic.com weloveporn.net wetandpuffy.com wild-pornstars.com
    wildindiantube.info worldsex.com xcafe.com xemsexhd.pro xgaytube.com xhorno.com
    xl-gaytube.com xlgaytube.tv xlx.xxx xmissy.nl xsafadas.net xtits.xxx xvxxtube.com
    xxhdvideos.com xxxbfvideo.net xxxcasero.tv xxxculonas.com xxxflare.com xxxhdporn.org
    xxxi.porn xxxmaturepornsextube.com xxxmatures.me xxxmilfs.net xxxner.com xxxpenguin.com
    xxxporn.tube xxxporner.net xxxpornfull.com xxxrolik.net xxxshort.tv xxxziz.com
    yeswegays.com yougfsporn.com yourpornflare.com yporn.info yporn.org yufap.com
    zapzapdosexo.com zavatrash.xxx zblackporn.com zedporn.com zenra.net zhaoporn.com
    zoig.com zporn.info zteenporn.com erothots.co erothots.is
    """.split(),
    *WAVE9_TIER2_DOMAINS,
    # Live-verified Wave 10 non-KVS global/Arabic adult tube domains and flat mirrors.
    *"""
    13porno.com 2005porn.com 21porner.com 44porno.com allpornhere.com alpenrammler.com
    alyporn.com amateurgirlfriendporn.net analpetiteass.com arabxn.watch asex.nl
    azeraseks.online bbwgfporn.com bbwlesbianporn.com blackpornmovies.org bodyxcapes.com
    britishporn.site bukkakefreeporn.com chubbyfreeporn.com clitlickinglesbianporn.com
    colonized.net cuckold.red cumshotporntubez.com deporno.net desipapa.cam dollface.video
    ebonypornmovies.org erotikaweb.hu erotikaweb.net fairytailporn.com fak.xxx fapfans.net
    filmeporno.tv filmepornox.org filmesporno.net.br filmexxl.org filmexxx.mobi fkbae.com
    fkbae.to footfetish.kim footjobporntubez.com freeporn.us freesexonvideo.com fucked.tv
    gayfuror.com gayguyporn.org gaymobilepornvideos.com gayplace.com gayporncartoon.com
    gaypornformobile.com gayporntwink.org gaysource.com gayxxxtube.de girlfriendpornhd.com
    grandmaporn.net gratispornosites.nl greekpornovideos.com groupfreeporn.com gtsporn.com
    gymporn.top hdpornh.com hentai.movie hentaivideos.net hornyraw.com hornywombat.pro
    hotwife.red house-porn.com igayporn.tv ingyenporno.tv japanies.red javporn24.com
    jerkporn.top kanaalxxx.nl kosexy.com lesb8.com milfxporn.net mixxxtv.com mobilepartyporn.com
    moozporn.com nepalisex.one nochesporno.com nylonporntubez.com oiporno.mobi oneporn.mobi
    onlynuas.com onporno.net pisulis.life pornafilm.de pornmixer.org pornocalcinha.com
    pornodom.top pornofilmek.tv pornopeak.net pornorusi.org pornwitch.com povbj.com
    premiumhd.net pussypornhd.com qttube.com racktube.com rimporn.top rummp.com sexalarab.me
    sexarab.art sexarab.me sexarab.vip sexfilmy9.pl sexpunt.nl sexxxvampires.com sexybunny.cc
    sluts.kim streetmeatasia.com szexbook.hu szexvideok.me transexporno.com transxxxtube.com
    transxxxtube.de uflashporn.com videosdesexo.com.br wifewantstoplay.com xaoxoi.com xvds.mobi
    xxdesire.com xxxarab.org xxxx.click xyzmilfs.com yyporn.net
    """.split(),
    # Live-verified Wave 11 non-KVS adult tube domains and flat mirrors.
    *"""
    adultmovz.com african-porn.net amazingtrannies.com arabporn.online arbiter131.com
    asiantitsporno.com barebacktube4u.com bengalifreeporn.com benidormhotmale.com
    blowjobanime.com blowjobclips.com bollywoodvideosex.com britishporn.net bustyporn32g.com
    captionsporn.com chat-gay.org chinasexvideos.net chubbyelders.com cmnm.homosexuals.ws
    cuckclean.com cuckold.net cumshotsluts.com cumtapes.com deepinass.com deutschporno.net
    disonesta.com dojki.tv e621.xyz ebonytgirlmodels.com faphdporn.cc fapnfuck.com fapwise.com
    fatxxxtube.com fetish-stars.com filmexxx.com freeshemalepornclips.com
    freetrannymobileporn.com freetsvideos.com fuckamouth.com fullxxxvideo.net fuq.one
    gaymedics.com gaynudes.co gayporn.fm gayvrporno.com german-porno-kostenlos.com hdgays.net
    hdpornwow.com hentailand.tv hentaisexvideos.com hentaverse.com hindiporn.net
    homemadetapes.com hotnewbabes.com hotpussy.win hugetitswomen.com hunk.ws intimatefilm.com
    javhd.cc javhd.live javhd.pro javhd.video javhdz.tv javmail.net javporn.pro jokes.xxx
    kissuz.top kompozme.top ladyboygirlfriend.com like-em-straight.com lospornos.com
    magyarporno.tv mamochki.net massageporn.top mazaliporno.com meishiav.com milfporno.nl
    mobilepornmp4.com moregayvideo.com musclemen.top naprivat.net nepaliporn.video omgjav.com
    pinayporn.xxx pinaysex.net pinayum.com.ph playav.tv porncliphub.com porngayclips.com
    pornjitt.net porno.szex.hu pornocarioca.xxx pornoizle.co pornokaef.net pornokaz.com
    pornomilfy.com pornostart.hu pornova.org pornozot.com pornsexies.com porntrex.porn
    pornua.net pornuz.ru pporn.pro rawcouples.com rubberhotties.com rusex.online
    russkoeporno.net sexclipz.com sexon.info sextop1.us shemalepornclips.com shemales.com
    silvergay.com sky.porn spicier.com studporn.top swagxxx.com sweetblowjob.com
    theartofhandjobs.com thepornbuttler.com tranny6.com tsmovies.com tubepornhot.com
    twinkmpegs.com twinksmania.com twinkstube4u.com twodicksinhisass.com ultrahdporn.tv
    vanillababes.com velvetmature.com vkusnoporno.com webtubegay.com wetlesbians.com
    wifesharetube.com world-gay.com wowhdporn.com xdporner.com xmatures.com xmilf.cc xv-sex.com
    xvideobr.com xxxclipstube.com xxxdump.nl xxxfree.pro xxxgif.net xxxhindivideo.mobi xxxme.net
    xxxpornhd.cc xxxscifi.com yunofap.com
    """.split(),
)

PMVHAVEN_DOMAINS = ("pmvhaven.com",)

# Tier 3: TXXX / TubeCorporate network & KVS (kt_player) ecosystems.
# Live-verified Wave 9 KVS (kt_player) adult tube domains and flat mirrors.
WAVE9_TIER3_DOMAINS: tuple[str, ...] = tuple(
    """
    18pussy.porn 18tube.sex adulttube.xxx aicartoonporn.pro allhentaigals.com
    amateurguysfuck.com amateursxxx.porn analporn.me analporn.tv analvideogif.com
    animefreehentai.com animeporn.me animexvideos.com.es arabsex.xxx arabsexvideo.net
    arabxn.sex araby69.com area51.porn asianss.com assvideogif.com auntyxxxvideos.com
    beachvoyeurclips.com beauties.xxx bemyhole.com bestgayporn.com.es
    besthentaivideoworld.com bestpornflix.com bigboobs.xxx bigbootyporn.tv
    blackbrazilianshemales.com blackcholly.com blackporn24.com blackshemalesonly.com
    boobvideogif.com brutalporn.tv buddyporn.com bulkyoutube.com celebritytube.com
    celebvideos.net cherrygasp.com chinatube.com.es chinaxvideos.com.es chinesebdsm.com.es
    clickamateur.com clipspornofrais.com clipsxxx.wtf coprofap.com darwintube.com
    datamovs.com desibee.org dickflixxx.com ebalkino.org ebasos.club ebasos.com ebasos.net
    ebonysexmovies.com ebuchka.cc eroticen.com eroticen.net eroticen.pro
    erotikkoleksiyon.com excluzilla.com extreme.adult fapdump.com fapfappy.tv fapforher.com
    fapmansion.com faponhd.net fayneporno.com femdomtube.de femdomvideos.co femdomxtube.com
    fetishxxx.tube filmadult.org filmyfantasy.com filmyporno.tv fnxtube.com
    footfetishgifs.com footjobtube.com.es free18porn.tv freehqpornmovies.com freepornhot.com
    freepornvideos.com.es freesexvideosonline.info freshporno.org fuckpornwatch.com
    gayasian.net gayditt.com gayhardfuck.com gayhaus.com gayhub.com gayhub.porn gayjack.com
    gayjavu.com gaymoka.com gayoh.com gaypornvideo.xxx gaypornvideos.club gayqueer.com
    gayrection.com gaysex.com.es gaysexhd.net gayvd.com gayvideos.com.es gayvids.tv
    gayxx.net geilegratisporno.com gettubetv.com giantess.porn gifmilf.com gig.sex
    girlsfapping.com goodporno.net gotanynudes.tv hclips.net hentai4k.com hentaieye.com
    hentaigem.com hentaipic.com hentaisx.com hentaixxx.com.es herehottube.com heroero.com
    homemade.adult homepornfun.com hornyfans.to hornyfap.tv hornysharks.com
    indiansexvideo.xxx interracialporn.tv japaneseporn.xxx japangaysex.com japanporn.tv
    javgifz.com klaymour.xxx lesbi.xxx lustlounge.live mastibaba.com mastibaba.site
    milkgay.com mulherespeladasvip.com mydesixxx5.com myporntape.com nachovideo.com
    needgayporn.com nevyda.com nudebabes.tube nudecelebgifs.com nudeleted.com nudes7.com
    okayporno.one onlyhentaistuff.com painfulvideo.co playporn.xxx pornclipshd.com
    porndr.asia porno-bomba.net porno-zhena.today porno1.hu porno1.pro porno1.sex
    porno1.video porno24.to pornobomba.club pornobomba.me pornobomba.net pornodevki.com
    pornokino.tv pornovidea.sk pornozinho.xxx pornvideos.xxx prndot.com puffynipples.video
    pussiesgif.com qep.me realxgirls.com reviewshemales.com ru2videos.com rudeguyz.com
    ruhub.me rusporno-tv.com rusporno.one rusporno.rest russianporno.tv russkoeporno24.casa
    russkoeporno24.cc se.video sexlist.tv sexsq.com sexy-egirls.com sexy-egirls.tv
    shareanynudes.com sheeshfans.com shemaleheaven.xxx stickamvids.net strip2.in strip2.me
    tableterotica.com tgtsporn.com thecuckoldporn.com theshocker.xxx thethothub.com
    thethothub.top thots.cc thots.tv toptubeporn.com trahkino.cc trahkino.tube trahkino.tv
    transporn.top transtube.tv transvids.tv tsthots.com turkporno.com txxx.tv txxx.video
    uiporn.net ultrathots.com urduchudai.com videocelebs.com videocelebs.net videocelebs.org
    videomanysex.com videoporno.cc videopornoitaliani.com videotxxx.com videoupornia.com
    viewmature.com viralthots.tv viralxxxporn.com viralxxxporn.net viralxxxporn.tv wa9k.com
    wankoz.com wickedsick.tv x-tg.tube x-x-x.tube x1080hd.com xbondage.porn xfemboy.com
    xhand.com xhomealone.com xnxarb.com xporn.tube xstream.cc xtvporn.com xxthots.com
    xxxfetish.tube xxxsextube.tv xxxx4k.com xxxx8k.com yespornplease.xxx yourlust.com
    yourporndump.com youxxxtube.net zagruz.tv
    """.split()
)

TIER3_KVS_DOMAINS: tuple[str, ...] = (
    *"""
    txxx.com txxx.tube hclips.com upornia.com upornia.tube hotmovs.com hotmovs.tube
    voyeurhit.com voyeurhit.tube tubepornclassic.com vjav.com vjav.tube shemalez.com
    thegay.com inporn.com pornzog.com manysex.com uiporn.com pervertium.com squirting.world
    josporn.net camstreams.tv hdzog.com hdzog.tube tubedupe.com vxxx.com camwhores.biz
    camwhores.film camwhores.lol camwhores.shop camwhores.video camwhores.ws
    camwhoresbay.org hellporno.net theclassicporn.com xozilla.xxx camwhores.art
    camwhores.bar camwhores.best camwhores.cc camwhores.click camwhores.cloud camwhores.cool
    camwhores.day camwhores.dev camwhores.digital camwhores.fans camwhores.fit
    camwhores.guru camwhores.help camwhores.in camwhores.info camwhores.io camwhores.love
    camwhores.one camwhores.online camwhores.pink camwhores.porn camwhores.red
    camwhores.rest camwhores.rocks camwhores.run camwhores.sex camwhores.social
    camwhores.store camwhores.stream camwhores.studio camwhores.tech camwhores.today
    camwhores.top camwhores.tube camwhores.vc camwhores.vip camwhores.website camwhores.wiki
    camwhores.work camwhores.wtf camwhores.zone camwhoresbay.net camwhoresbay.tv fapbase.com
    privatehomeclips.com strip2.co camshows.tv camwhores.boo camwhores.center camwhores.city
    camwhores.codes camwhores.company camwhores.earth camwhores.expert camwhores.fail
    camwhores.global camwhores.gold camwhores.media camwhores.money camwhores.place
    camwhores.pub camwhores.review camwhores.rip camwhores.services camwhores.show
    camwhores.support camwhores.team camwhores.tips camwhores.tools camwhores.trade
    camwhores.watch camwhores.adult camwhores.bz camwhores.id camwhoresbay.porn
    camwhoresbay.sex xxbrits.com xxbrits.tv
    """.split(),
    *WAVE9_TIER3_DOMAINS,
    # Live-verified Wave 10 KVS (kt_player) adult tube domains.
    *"""
    animehentaixhub.com animeporn.best asiansgif.com camstank.com doublegif.com gayxhub.com
    gayxxxworld.com javcalientexhub.com javmix.com jopaonline.mobi latinagif.com mengem.com
    nenyda.com nezyda.com nuderole.com trannygem.com youxxxtube.de
    """.split(),
    # Live-verified Wave 11 KVS (kt_player) adult tube domains.
    *"""
    4kpornsite.com ahpornogratuit.com amateurxxx.cc analsexvideos.cc arabporn.fun
    asianmuffin.com blackporn.fun coozeporn.com darkway.com desipornvideos.cc
    freeporn.cab freeporn.cafe freeporn.ooo freesexvideos.tv gayporntube.cc gaypornvideos.tv
    gifinterracial.com hdporn.love hqporners.xyz japan-whores.com justporn.com
    latinasexmovies.com libraryerotica.com malayporn.co moannest.com mybeegporn.com
    nastyasiansluts.com nebyda.com nlsexfilmpjes.com nsfw.la nsfw.menu onlinestars.net
    pawgsonly.com porm.cc porndox.com porndudecasting.com pornfans.org pornmovies.name
    pornmoviessite.com porno7.xxx pornodeutsch.me pornolla.com pornomira.net pornopika.info
    pornvideosfans.com pornxxx.fun porrn.tv sex-movies.xyz sexmovies.tube sexvideos.ink
    sexxxx.love sexyporn.ooo sexyxxx.ooo trannyplex.com trueporner.com wankyjob.com
    xgirls.agency xxx.tax xxxpub.org xxxx.cafe xxxx.show youxxxtube.dk youxxxtube.es
    youxxxtube.it youxxxtube.nl youxxxtube.pl youxxxtube.se
    """.split(),
)

# Tier 4: Short-form clip, GIF-to-video, mainstream, open-video & social video hosts.
TIER4_SOCIAL_DOMAINS: tuple[str, ...] = tuple(
    """
    redgifs.com reddit.com v.redd.it redd.it x.com twitter.com imgur.com streamable.com
    vimeo.com dailymotion.com rumble.com youtube.com youtu.be tiktok.com twitch.tv kick.com
    bilibili.com ok.ru vk.com vk.ru vkvideo.ru coub.com giphy.com tenor.com 1news.co.nz
    24tv.ua 3cat.cat abc7news.com aeon.co aloula.sba.sa altcensored.com amc.com
    americastestkitchen.com antenna.gr aph.gov.au archive.org ardmediathek.de areena.yle.fi
    arhiiv.err.ee atresplayer.com balkans.aljazeera.net bbc.com bbc.co.uk beacon.tv
    bndestem.nl boosty.to boxcast.tv bpb.de breitbart.com bsky.app buffalobills.com
    bundesliga.com canalalpha.ch canalsurmas.es cbc.ca cda.pl cdnapisec.kaltura.com
    charlierose.com chilloutzone.net classics.nascar.com cnbc.com cnn.com
    commons.wikimedia.org content.jwplatform.com cookingchanneltv.com craftsy.com ctvnews.ca
    cultureunplugged.com curiositystream.com dailymail.co.uk dbtg.tv dctp.tv
    democracynow.org dumpert.nl dw.com dzen.ru egghead.io eltrecetv.com.ar ethnos.gr
    expressen.se facebook.com filmarchiv.at filmon.com formula1.com foxnews.com
    framatube.org francetvinfo.fr g1.globo.com gamejolt.com gaskrank.tv gem.cbc.ca
    germanupa.de gettr.com globoplay.globo.com harpodeon.com hessenschau.de hitrecord.org
    iflix.com iframe.mediadelivery.net iltalehti.fi ina.fr infoq.com instagram.com
    internazionale.it jupiter.err.ee la7play.it lbry.tv lego.com leitv.it linkedin.com
    livestreamfails.com loco.com loom.com magellantv.com masters.com matchi.tv mbn.co.kr
    mdstrm.com medal.tv media.ccc.de media.cms.nova.cz media.joj.sk megatv.com mgtv.com
    mojevideo.sk nowcanal.pt nrk.no odysee.com peertube.debian.social pinterest.com
    raiplay.it rtve.es rutube.ru shemaroome.com store.steampowered.com stream.new
    teachertube.com ted.com televizeseznam.cz tv.sohu.com videa.hu video.aktualne.cz
    video.arnes.si video.blender.org video.corriere.it video.fc2.com video.foxnews.com
    video.glomex.com video.golem.de video.lastampa.it video.rcs.it video.sky.it
    video.tv.adobe.com video.twentythree.net videolectures.net videopress.com vidlii.com
    vkplay.live weibo.com winsports.co wistia.com zdf.de zen.yandex.ru 17.live 3sat.de
    7sur7.be abc.net.au abcnews.go.com aitv.hulo.site amica.it angeltales.angellive.ru
    ant1news.gr aperi.tube api.nexx.cloud archive.hitness.club autonomy.tube b23.tv
    bahry.com bfmtv.com bideoak.argia.eus bilibili.tv blurt.media bundestag.de canard.tube
    cctv.cntv.cn chzzk.naver.com classe.iro.umontreal.ca cuddly.tube dai.ly
    digitalcourage.video diler.tube diode.zone dr.dk ebay.com embed.cloudflarestream.com
    embed.cloudycdn.services embed.crooksandliars.com espertubo.eu exode.me exquisite.tube
    fair.tube fathom.video fb.com fedimovie.com fediverse.tv film.node9.org
    francetube.infojournal.fr friprogramvarusyndikatet.tv ge.globo.com gelderlander.nl
    globalplayer.com grypstube.uni-greifswald.de huya.com hyperreal.tube ici.radio-canada.ca
    iframe.dacast.com indymotion.fr instagr.am joeltube.com k-pop.22x22.ru kino.schuerz.at
    kolektiva.media koreus.tv kyiv.tube lasteekraan.err.ee live.zawiya.one logo.de
    lokalmedial.de lone.earth lostpod.space lrt.lt makertube.net media.apc.org
    media.fade-to-black.eu media.krashboyz.org mediathek.fs1.tv mixch.tv mlb.com
    mlssoccer.com music.163.com n1info.rs n1info.si nbcboston.com nbcnews.com nebula.tv
    news.cgtn.com nfhsnetwork.com nfl.com nico.ms nicovideo.jp nobelprize.org nova.rs
    nowness.com nrl.com ntv.ru nytimes.com nzherald.co.nz on.orf.at onefootball.com
    oplay.radiomercure.fr outsidetv.com p.eertu.be p.lu p2b.drjpdns.com pallenberg.video
    parliamentlive.tv partners.eqtube.org patreon.com pbs.org peer.madiator.cloud
    peertube.arch-linux.cz peertube.art3mis.de peertube.astral0pitek.synology.me peertube.be
    peertube.beeldengeluid.nl peertube.casually.cat peertube.dngr.us
    peertube.doesstuff.social peertube.dsmouse.net peertube.eqver.se peertube.eus
    peertube.fenarinarsa.com peertube.galasmayren.com peertube.great-service.de
    peertube.heise.de peertube.hlpnet.dk peertube.in.ua peertube.kinob.be peertube.laas.fr
    peertube.lagbag.com peertube.local.tilera.xyz peertube.lyceeconnecte.fr
    peertube.lyclpg.itereva.pf peertube.mgtow.pl peertube.netzbegruenung.de
    peertube.opencloud.lu peertube.openstreetmap.fr peertube.org peertube.parenti.net
    peertube.pcservice46.fr peertube.pueseso.club peertube.r2.enst.fr peertube.slat.org
    peertube.stream peertube.tv peertube.uno peertube.vlaki.cz peertube.watch
    peertube.we-keys.fr peertube.world peertube2.cpy.re peervideo.ru pgatour.com
    phijkchu.com philharmoniedeparis.fr phpc.tv picarto.tv pin.it play.kth.se
    player.cnevids.com player.maariv.co.il player.mux.com player.piksel.tech player.zype.com
    players.brightcove.net playout.3qsdn.com po0.online pony.tube pt.mezzo.moe
    pt.thishorsie.rocks rai.it raicultura.it rankett.net rctiplus.com redeglobo.globo.com
    rokfin.com rottentomatoes.com rts.ch rtvs.sk sat7plus.org screencast.com sen.com
    servustv.com share.tube sovietscloset.com spectra.video spiegel.de spook.tube srf.ch
    stream.cz stream.ilc.upd.edu.ph stream.udk-berlin.de streams.bitmovin.com studio.lrnz.it
    studyflix.de svtplay.se t.me taptap.cn taptap.io tarchivist.drjpdns.com
    tbh.co-shaoghal.net teamcoco.com teamtreehouse.com techlore.tv telemundoarizona.com
    theepochtimes.com thehighwire.com tilvids.com tmz.com toobnix.org toutiao.com
    trailers.ddigest.com trtcocuk.net.tr tube-cycle-2.apps.education.fr
    tube-cycle-3.apps.education.fr tube-enseignement-professionnel.apps.education.fr
    tube-langues-vivantes.apps.education.fr tube-numerique-educatif.apps.education.fr
    tube-sciences-technologies.apps.education.fr tube.4e6a.ru tube.aquilenet.fr
    tube.beit.hinrichs.cc tube.blueben.net tube.doortofreedom.org tube.fede.re
    tube.futuretic.fr tube.kh-berlin.de tube.kher.nl tube.kockatoo.org tube.linkse.media
    tube.loping.net tube.moment.at tube.numerique.gouv.fr tube.p2p.legal tube.p3x.de
    tube.rebellion.global tube.reseau-canope.fr tube.rsi.cnr.it tube.sasek.tv tube.shela.nu
    tube.sp-codes.de tube.taz.de tube.tchncs.de tube.thechangebook.org tube.tinfoil-hat.net
    tube.undernet.uy tube.virtuelle-ph.at tube.waag.org tubefree.org tv.cctv.com
    tv.jtbc.co.kr tv.nate.com tv.nrksuper.no tv.pirati.cz tv.santic-zombie.ru
    tvanouvelles.ca tvo.org tvopen.gr tvp.pl u2be.ovh ufasofilmebi.net ultimedia.com
    universal-music.de urbanists.video urplay.se urskola.se uvp.apa.at v.basspistol.org
    v.qq.com vbox7.com vhsky.cz vid.amat.us vid.freedif.org vid.ly vid.northbound.online
    video.anartist.org video.asgardius.company video.audiovisuel-participatif.org
    video.blast-info.fr video.canadiancivil.com video.davduf.net video.dragoncat.org
    video.dresden.network video.dronegeneration.xyz video.echelon.pl video.edu.nl
    video.europalestine.com video.expiredpopsicle.com video.fraxoweb.com
    video.gamerstavern.online video.hoou.de video.igem.org video.irem.univ-paris-diderot.fr
    video.kenh14.vn video.lemediatv.fr video.lern.link video.liberta.vip video.linux.it
    video.lqdn.fr video.lundi.am video.marcorennmaus.de video.medienzentrum-harburg.de
    video.megaphone.news video.mondoweiss.net video.nest.com video.nyc video.omniatv.com
    video.osgeo.org video.pavel-english.ru video.pcf.fr video.qlub.social
    video.rijnijssel.nl video.riquy.dev video.sadrarin.com video.tedomum.net
    video.telemillevaches.net video.triplea.fr video.ut0pia.org videoarchive.wawax.info
    videocampus.sachsen.de videos-libr.es videos.capitoledulibre.org videos.cemea.org
    videos.domainepublic.net videos.draculo.net videos.erg.be videos.globenet.org
    videos.irrelevant.me.uk videos.lescommuns.org videos.pair2jeux.tube videos.scanlines.xyz
    videos.shmalls.pw videos.trom.tf videos.yeswiki.net videotheque.uness.fr vidyard.com
    virtual-girls-are.definitely-for.me visir.is vod.newellijay.tv vod.sooplive.com
    vods.moonbunny.cafe volej.tv washingtonpost.com watch.makearmy.io watch.monerotalk.live
    watch.thechosen.tv wdrmaus.de weather.com webofstories.com weibo.cn weverse.io
    wiwi.video www3.nhk.or.jp xxivproduction.video yaktube.yakhub.com.tr yfanefa.com
    youreporter.it youtube-nocookie.com zapiks.com zappiens.br zdfheute.de 5-tv.ru
    aipi.video all.electric.kitchen alternatywa.fedihost.io alterscope.fr anarchy.tube
    andyrush.fedihost.io angelsoft.angellive.ru apertatube.net apollo.lanofthedead.xyz
    app.screencastify.com arc-a-7-cordes.fr archive.fosdem.org arkm.tv
    astrotube-ufe.obspm.fr astrotube.obspm.fr ballhaus.media bark.video battlepenguin.video
    beardedtek.net bee-tube.fr bellestudio.org benslightofday.com biblion.refchat.net
    bideoteka.eus bonn.video bravotv.com brioco.live c-tube.c-base.org c3kurze.tv
    canal.bizarro.cc canal.facil.services cec-ptube.mpu.edu.mo cellebrite.com cfnumerique.tv
    codec.au communitymedia.video content.haacksnetworking.org
    content.wissen-ist-relevant.com coverr.co crank.recoil.org
    creemoseducacioninclusiva.uma.es crystalstream.mk16.de cumraci.tv d.tube dagbladet.no
    dalliance.network dangly.parts di.se djtv.es dreamspace.video
    dreiecksnebel.alex-detsch.de dud-video.inf.tu-dresden.de dudelike.wtf edflix.nl
    elltube.gr eloquer.de emeryxp.fedihost.io etube.cnull.net eu.bbcollab.com
    euskirchen.video faf.watch fau.tv fedi.video film.k-prod.fr
    filmspace.lightcurvefilms.com fire.itwien.net flimmerstunde.moellus.net flipboard.video
    fontube.fr foss.video fotogramas.politicaconciencia.org franceinfo.fr garr.tv glan.no
    gnulinux.tube greatview.video gultsch.video hauntshadetube.nl hitchtube.fr
    hive-tube.f5.htw-berlin.de homoplaza.tv hosers.isurf.ca hpstube.fr hse.de
    ibbwstream.schule-bw.de ifunny.co igmetall-video.de imgur.io
    intratube-u25541.vm.elestio.app irrsinn.video jnuk-peertube-u52747.vm.elestio.app
    jnuk.media johnydeep.net joj.foundation kadras.live kika.de kino.kompot.si
    kinowolnosc.pl kodcast.com komitid.tv kotikoff.net kviz.leemoon.network
    learn.microsoft.com leffler.video librepoop.de libretube.ru literatube.com
    lounges.monster lucarne.balsamine.be m4sport.hu mavofilms.video media.caladona.org
    media.chch.it media.cooleysekula.net media.emacsconf.org media.freifunk.net
    media.fsfe.org media.gzevd.de media.inno3.eu media.interior.edu.uy media.nolog.cz
    media.notfunk.radio media.opendigital.info media.outline.rocks
    media.privacyinternational.org media.smz-ma.de media.undeadnetwork.de media.xiph.org
    media.zat.im medias.debrouillonet.org medias.pingbase.net mediasetinfinity.mediaset.it
    mediatn.cms.nova.cz merci-la-police.fr mirar.comun.red mirtube.ru mixkit.co
    monitor.grossermensch.eu mosk.tube mplayer.demouliere.eu ms.nf murduk.thundercleess.com
    mv.vannilla.org my.mail.ru myspace.com mytube.kn-cloud.de nbcolympics.com neat.tube
    neon.cybre.stream neshweb.tv nightshift.minnix.dev nyltube.nylarea.com odysee.tv
    oetube.service.tib.eu onair.sbs ondemandkorea.com onlyeddie.net open.movie
    openmedia.edunova.it opsis.kyanos.one oslo.kommunetv.no ourtube.africa
    p-js.efg-ober-ramstadt.de p.nintendojo.fr p2b3.n0tja.com pablo.tube pbssocal.org
    pbvideo.ru peer.acidfog.com peer.pvddhhnk.nl peer.raise-uav.com peer.tube peerate.fr
    peertube-demo.lern.link peertube-ecogather-u20874.vm.elestio.app peertube.0011.lt
    peertube.1312.media peertube.1984.cz peertube.30p87.de peertube.aegrel.ee
    peertube.alpaga-libre.fr peertube.amicale.net peertube.anasodon.com peertube.anduin.net
    peertube.apse-asso.fr peertube.arknet.media peertube.artica.center
    peertube.astrolabe.coop peertube.atilla.org peertube.atsuchan.page peertube.aukfood.net
    peertube.awit.at peertube.baptistentiel.nl peertube.baucum.me peertube.bbrks.me
    peertube.behostings.net peertube.bgeneric.net peertube.bildung-ekhn.de
    peertube.birner.cloud peertube.blablalinux.be peertube.blindskeleton.one
    peertube.boc47.org peertube.boger.dev peertube.ch peertube.chickenmunt.com
    peertube.chuggybumba.com peertube.cipherbliss.com peertube.cloud.nerdraum.de
    peertube.cloud.sans.pub peertube.cloud68.co peertube.cluster.wtf peertube.codeheap.dev
    peertube.communecter.org peertube.conangle.org peertube.cpy.re peertube.craftum.pl
    peertube.crazy-to-bike.de peertube.csparker.co.uk peertube.ctseuro.com
    peertube.cube4fun.net peertube.dair-institute.org peertube.dansu.org peertube.dc.pini.fr
    peertube.deadpilots.net peertube.demonix.fr peertube.designersethiques.org
    peertube.desmu.fr peertube.dk peertube.doronichi.com peertube.duckarmada.moe
    peertube.dynlinux.io peertube.eom.dev peertube.ethibox.fr peertube.eticadigital.eu
    peertube.eu.org peertube.european-pirates.eu peertube.euskarabildua.eus
    peertube.f-si.org peertube.ferox.cc peertube.fifthdread.com
    peertube.fourangrydachshunds.nohost.me peertube.funkfeuer.at peertube.futo.org
    peertube.gaialabs.ch peertube.gd-events.fr peertube.geekgalaxy.fr peertube.giftedmc.com
    peertube.giz.berlin peertube.graafschapcollege.nl peertube.gravitywell.xyz
    peertube.gsugambit.com peertube.guillaumeleguen.xyz peertube.guiofamily.fr
    peertube.gymnasium-ditzingen.de peertube.gyoo.ca peertube.hackerfoo.com
    peertube.hacktech.dev peertube.hameln.social peertube.headcrashing.eu peertube.heraut.eu
    peertube.hethapsishuis.nl peertube.inparadise.se peertube.interhop.org
    peertube.intrapology.com peertube.it-arts.net peertube.jackbot.fr
    peertube.jameszeng.work peertube.jarmvl.net peertube.jimmy-b.se peertube.jmsquared.net
    peertube.joas.fr peertube.jussak.net peertube.kaleidos.net peertube.katholisch.social
    peertube.keazilla.net peertube.keisanki.net peertube.klaewyss.fr peertube.klemtu.ca
    peertube.kleph.eu peertube.kuenet.ch peertube.kx.studio peertube.lab.how
    peertube.lagvoid.com peertube.lanterne-rouge.info peertube.laveinal.cat
    peertube.le-cem.com peertube.lhc.net.br peertube.libretic.fr peertube.lightnode.ru
    peertube.linuxrocks.online peertube.liodie.fr peertube.livespotting.com
    peertube.louisematic.site peertube.luanti.ru peertube.luga.at
    peertube.lykle.stellarhosted.com peertube.m2.nz peertube.magdowski.de
    peertube.makotoworkshop.org peertube.manalejandro.com peertube.marcelsite.com
    peertube.marienschule.de peertube.marud.fr peertube.meditationsteps.org
    peertube.metalbanana.net peertube.metalhorreur.fr peertube.miguelcr.me
    peertube.miniwue.de peertube.mit.edu peertube.mitikas.de peertube.mpu.edu.mo
    peertube.musicstudio.pro peertube.naln1.ca peertube.nashitut.ru peertube.netlogon.dk
    peertube.nextcloud.com peertube.nicolastissot.fr peertube.nighty.name
    peertube.nomagic.uk peertube.nordicanimism.com peertube.officebot.io peertube.on6zq.be
    peertube.ontomy.tv peertube.openrightsgroup.org peertube.pineappleman.ynh.fr
    peertube.pix-n-chill.fr peertube.plataformess.org peertube.pnpde.social
    peertube.pogmom.me peertube.protagio.org peertube.public.cat peertube.qontinuum.space
    peertube.quasarke.net peertube.r5c3.fr peertube.ra.no peertube.rainbowswingers.net
    peertube.rosariabooks.com peertube.rougevertbleu.tv peertube.rural-it.org
    peertube.sarg.dev peertube.scd31.com peertube.sct.pf peertube.sensin.eu
    peertube.servserv.net peertube.shi4home.com peertube.shir.one peertube.sieprawski.pl
    peertube.sinistraverso.org peertube.sironi.xyz peertube.sjml.de peertube.skorpil.cz
    peertube.snarkytechlab.com peertube.snyssen.be peertube.socinfo.fr peertube.solidev.net
    peertube.stattzeitung.org peertube.staudt.bayern peertube.sushi.ynh.fr
    peertube.swarm.solvingmaz.es peertube.swrs.net peertube.takeko.cyou peertube.tallulah.fi
    peertube.talnerds.de peertube.tech peertube.teftera.com peertube.terranout.mine.nu
    peertube.teutronic-services.de peertube.th3rdsergeevich.xyz peertube.tiennot.net
    peertube.tn peertube.touhoppai.moe peertube.treffler.cloud peertube.tspu.ru
    peertube.un-ihe.org peertube.underworld.fr peertube.v1.root42.de peertube.vapronva.pw
    peertube.viviers-fibre.net peertube.weindl.biz peertube.wheelsbot.dev
    peertube.wirenboard.com peertube.wivodaim.ch peertube.wumato.de peertube.wvs.schule
    peertube.xn--gribschi-o4a.ch peertube.xwiki.com peertube.zalasur.media
    peertube.zergy.net peertube.zmuuf.org peertube.zveronline.ru peertube2.assomption.bzh
    peertube3.cpy.re peertube33.ethibox.fr peertubevdb.de pfideo.pfriedma.org piraten.space
    play.cotv.org.br play.dfri.se play.funk.net play.kontrabanda.net play.rejas.se
    player.glomex.com ploux.freeboxos.fr plus.nasa.gov pod.u-pec.fr pod.unistra.fr pon.tv
    portal.digilab.nfa.cz praxis.tube prtb.komaniya.work prunedeprune.fr pt.crystalsky.dev
    pt.erb.pw pt.gogreenit.net pt.huegelstein.eu pt.ilyamikcoder.com pt.irnok.net
    pt.lnklnx.com pt.minhinprom.ru pt.oops.wtf pt.rikkalab.net pt.sarahgebauer.com
    pt.scrunkly.cat pt01.lehrerfortbildung-bw.de ptb.ndu.wtf publicvideo.nl puhutv.com
    punktube.net puppet.zone qtube.qlyoung.net raiders.com rainews.it raptube.antipub.org
    refuznik.video regarder.sans.pub ribbit.pitools.org sc07.tv screenrec.com
    see.ellipsenpark.de see.lab148.xyz seka.pona.la senate.gov sermons.luctorcrc.org
    sfba.video skeptikon.fr skilltech.tube skiptube.redskip.sbs smartcity.tube
    snipesearch.video sonyliv.com sovran.video sports.cntv.cn stream.22x22.ru
    stream.antv.abyaya.la stream.conesphere.cloud stream.edmonson.kyschools.us
    stream.homelab.gabb.fr stream.indieagora.com stream.litera.tools stream.messerli.ch
    stream.nuemedia.se stream.uxd.uni-bamberg.de stvr.sk subscribeto.me swannrack.tv
    syfy.com systemofchips.net taclive.takeachance.studio tempbeefgoofing.fedihost.io
    thenewoil.tv tiktube.com titannebula.com trentontube.trentonhoshiko.com
    tube-action-educative.apps.education.fr
    tube-education-physique-et-sportive.apps.education.fr
    tube-institutionnel.apps.education.fr tube-maternelle.apps.education.fr tube.absturz.net
    tube.alff.xyz tube.alphonso.fr tube.anjara.eu tube.arthack.nz tube.articfox.cc
    tube.asmu.ru tube.asulia.fr tube.attyc.de tube.azbyka.ru tube.balamb.fr
    tube.baraans-corner.de tube.benzo.online tube.bit-friends.de tube.bitsnbytes.dev
    tube.boneste.ch tube.bstly.de tube.buchstoa-tv.at tube.calculate.social tube.cchgeu.ru
    tube.chispa.fr tube.cms.garden tube.cnr.it tube.collver.biz tube.communia.org
    tube.contactsplus.live tube.cosmicflow.space tube.crapaud-fou.org tube.cyano.at
    tube.dahedo.de tube.dddug.in tube.destiny.boats tube.devwithzachary.com tube.dirt.social
    tube.distrilab.fr tube.drimplausible.com tube.dt-miet.ru tube.edufor.me tube.elemac.fr
    tube.extinctionrebellion.fr tube.f3a.net tube.fantastic-rolls.fr tube.fdn.fr
    tube.fediverse.at tube.felinn.org tube.foi.hr tube.friloux.me tube.froth.zone
    tube.fstpn.eu tube.fulda.social tube.funfacts.de tube.funil.de tube.g4rf.net
    tube.gaiac.io tube.gen-europe.org tube.ghk-academy.info tube.grap.coop tube.graz.social
    tube.grin.hu tube.gryf-kujawy.pl tube.hamakor.org.il tube.hamdorf.org tube.helpsolve.org
    tube.hoga.fr tube.homecomputing.fr tube.hunter.camera tube.hunterjozwiak.com
    tube.informatique.u-paris.fr tube.inlinestyle.it tube.interhacker.space
    tube.interior.edu.uy tube.jeena.net tube.kaiserflur.de tube.kdy.ch tube.kersnikova.org
    tube.kicou.info tube.kotocoop.org tube.kotur.org tube.koweb.fr tube.kx-home.su
    tube.lab.nrw tube.labus.life tube.leetdreams.ch tube.leshley.ca tube.libre.gal
    tube.liftedpixel.net tube.magaflix.fr tube.mathe.social tube.mc-thomas3.de tube.mcld.eu
    tube.me.jon-e.net tube.mgppu.ru tube.midwaytrades.com tube.move-it-online.net
    tube.nestor.coop tube.nopescope.ch tube.nox-rhea.org tube.nuages.cloud tube.octaplex.net
    tube.onlinekirche.net tube.opentech-auc.org tube.org.il tube.parinux.org
    tube.penzberg.me tube.picasoft.net tube.pilgerweg-21.de tube.pmj.rocks
    tube.polytech-reseau.org tube.pompat.us tube.portes-imaginaire.org tube.raccoon.quest
    tube.rdan.net tube.retronerd.at tube.rfc1149.net tube.rhythms-of-resistance.org
    tube.risedsky.ovh tube.rooty.fr tube.sador.me tube.safegrow.eu tube.schule.social
    tube.sebastix.social tube.sekretaerbaer.net tube.sinux.pl
    tube.solidairesfinancespubliques.org tube.swee.codes tube.switch.ch
    tube.systerserver.net tube.t-dose.org tube.taker.fr tube.teckids.org
    tube.the-morpheus.de tube.tilera.xyz tube.transgirl.fr tube.traydent.info
    tube.tylerdavis.xyz tube.ullihome.de tube.unif.app tube.utzer.de tube.verysocial.nl
    tube.vikezor.click tube.vrpnet.org tube.webcontact.de tube.whatsgoingdom.de
    tube.xn--baw-joa.social tube.xrtv.nl tube.yahweasel.com tube.yourdata.network
    tube.zendit.digital tubedu.org tubitv.com tubocatodico.bida.im tubulus.openlatin.org
    tututu.tube tuvideo.txs.es tv.404again.com tv.atmx.ca tv.cuates.net tv.dilstories.com
    tv.dyne.org tv.filmfreedom.net tv.hs3.pl tv.kiba.be tv.lumbung.space tv.maechler.cloud
    tv.manuelmaag.de tv.naturceredigion.cymru tv.nizika.tv tv.ruesche.de tv.solarpunk.land
    tv.terrapreta.org.br tv.undersco.re tv.ursal.nl tvc.ru tvculturaviva.org.br tvox.ru
    uk.flerf.to utube.ro v.kretschmann.social v.ocsf.in v.rakow.pl vamzdis.group.lt varis.tv
    veoh.com vhs.absturztau.be viaggi.corriere.it vid.beesbuzz.biz vid.cthos.dev
    vid.cult9.xyz vid.fbxl.net vid.hspoz.pl vid.meow.boutique vid.mkp.ca vid.pathsecho.quest
    vid.pretok.tv vid.prometheus.systems vid.shadowkat.net vid.suqu.be vid.y-y.li
    vid.zeroes.ca videakid.hu video-api.wsj.com video.1146.nohost.me video.2bpencil.online
    video.383.su video.admtz.fr video.ados.accoord.fr video.adullact.org video.airikr.me
    video.akk.moe video.aldeapucela.org video.alpinechain.xyz video.altertek.org
    video.amassaro.eu video.amiga-ng.org video.anaproy.nl video.angrynerdspodcast.nl
    video.app.nexedi.net video.apz.fi video.asonix.dog video.bashdays.ru video.benetou.fr
    video.bilecik.edu.tr video.bl.ag video.blinkyparts.com video.blois.fr video.blueline.mg
    video.botconf.eu video.canc.at video.cat-jump.xyz video.catgirl.biz video.cats-home.net
    video.causa-arcana.com video.chasmcity.net video.chbmeyer.de video.cnil.fr
    video.cnnumerique.fr video.cnr.it video.coales.co video.colibris-outilslibres.org
    video.collectifpinceoreilles.com video.consultatron.com video.coop video.copinmalin.top
    video.csc49.fr video.d20.social video.diachron.net video.digisprong.be
    video.dlearning.nl video.drcassone.com video.echirolles.fr video.eientei.org
    video.eleuthera.it video.elfhosted.com video.ellijaymakerspace.org
    video.emergeheart.info video.fabriquedelatransition.fr video.fassberg.app
    video.fedihost.co video.firehawk-systems.com video.folkdata.se video.fox-romka.ru
    video.franzgraf.de video.fredix.xyz video.fuss.bz.it video.gangneux.net
    video.gemeinde-pflanzen.net video.graine-pdl.org video.gresille.org
    video.gustavlindqvist.se video.hacklab.fi video.hammons.llc video.hardlimit.com
    video.heathenlab.net video.igloo.hosting video.index.ngo video.infiniteloop.tv
    video.internet-czas-dzialac.pl video.iphodase.fr video.ipng.ch video.ironsysadmin.com
    video.itsmy.social video.jacen.moe video.jadin.me video.joostrekveld.net video.k2pk.com
    video.kamloops.social video.katehildenbrand.com video.kopp-verlag.de
    video.kuba-orlik.name video.kultur-b-digital.de video.lanceurs-alerte.fr
    video.latavernedejohnjohn.fr video.latribunedelart.com video.laurahargreaves.com
    video.lavolte.net video.leiwand.space video.lernado-base.ru video.linc.systems
    video.linuxmatters.net video.linuxtrent.it video.livecchi.cloud video.lono.space
    video.lowtechlab.org video.lykledevries.nl video.macver.org video.manu.quebec
    video.martin-riedl.de video.mateuaguilo.com video.matomocamp.org video.mendoresist.org
    video.mikepj.dev video.mobile-adenum.fr video.monsieurbidouille.fr video.mpei.ru
    video.mttv.it video.mxtthxw.art video.na-prostem.si video.ndqsphub.org video.neliger.com
    video.nesven.eu video.ngi.eu video.niboe.info video.nintendolesite.com video.no707.space
    video.nomadische-erzaehlkunst.de video.off-investigation.fr video.offgridcom.net
    video.olos311.org video.onjase.quebec video.openriver.net video.opensourcesociety.net
    video.openstudio.su video.ourcommon.cloud video.outputarts.com video.pa3weg.nl
    video.passageenseine.fr video.patiosocial.es video.pcgaldo.com video.ploss-ra.fr
    video.podur.org video.pop.coop video.procolix.eu video.pronkiewicz.pl
    video.publicspaces.net video.r3s.nrw video.radiodar.ru video.raft-network.one
    video.rastapuls.com video.reimu.info video.resolutions.it video.retroedge.tech
    video.rhizome.org video.root66.net video.rs-einrich.de video.rubdos.be video.sadmin.io
    video.sbo.systems video.seasonsofjason.com video.selea.se video.sethgoldstein.me
    video.sharebright.net video.sidh.bzh video.silex.me video.simplex-software.ru
    video.snug.moe video.software-fuer-engagierte.de video.sorokin.music video.sotamedia.org
    video.starysacz.um.gov.pl video.stevesworld.co video.strathspey.org
    video.strona-czynna.pl video.stwst.at video.systems.cogsys.wiai.uni-bamberg.de
    video.taboulisme.com video.terrestris.nl video.thepolarbear.co.uk video.tierslieux.re
    video.tkz.es video.tmmd.club video.turbo-kermis.fr video.unige.it video.uweb.ch
    video.valme.io video.veen.world video.veloma.org video.versammeln-antirassismus.org
    video.vhs.social video.vide.li video.vyzu.net video.windfluechter.org video.writeas.org
    video.xorp.hu video.zonawarpa.it video.zonepl.net video2.jigmedatse.com videomachine.eu
    videos-passages.huma-num.fr videos.2mg.club videos.adhocmusic.com
    videos.alamaisondulibre.org videos.alexhyett.com videos.apprendre-delphi.fr
    videos.avency.de videos.coletivos.org videos.conferences-gesticulees.net
    videos.courat.fr videos.danksquad.org videos.devteams.at videos.elenarossini.com
    videos.enisa.europa.eu videos.evoludata.com videos.explain-it.org videos.fairetilt.co
    videos.fsci.in videos.gainorway.com videos.gamercast.net videos.gamolf.fr
    videos.geo-ict.nl videos.gianmarco.gg videos.hack2g2.fr videos.ijug.eu
    videos.ikacode.com videos.im.allmendenetz.de videos.iut-orsay.fr
    videos.jacksonchen666.com videos.john-livingston.fr videos.kaz.bzh
    videos.keyedlimepie.org videos.koumoul.com videos.lacontrevoie.fr
    videos.laliguepaysdelaloire.org videos.librescrum.org videos.luke.killarny.net
    videos.miliukhin.xyz videos.miolo.org videos.olfsoftware.fr videos.parleur.net
    videos.projets-libres.org videos.qwast-gis.com videos.rights.ninja videos.ritimo.org
    videos.sabbai.one videos.shendrick.net videos.solomon.tech videos.spacebar.ca
    videos.squat.net videos.stackgui.de videos.supertuxkart.net videos.tcit.fr
    videos.thegreenwizard.win videos.triceraprog.fr videos.triplebit.net
    videos.trucs-de-developpeur-web.fr videos.tusnio.me videos.ubuntu-paris.org
    videos.v4rg.io videoteca.ibict.br videoteca.kenobit.it
    videotvlive.nemethstarproductions.eu videowisent.maw.best vids.stary.pc.pl
    vids.tekdmn.me vidz.dou.bet viste.pt vod.communitybroadcasting.uk vod.jtbc.co.kr
    vods.198x.eu vstation.hsu.edu.hk vulgarisation-informatique.fr vv.rdgx.fr
    watch.2mr.social watch.cloudflarestream.com watch.easya.solutions watch.eeg.cl.cam.ac.uk
    watch.imthehumanoid.xyz watch.linuxrenaissance.com watch.nuked.social watch.ocaml.org
    watch.otherwise.one watch.softinio.com watch.tacticaltech.org watch.traubeminze.xyz
    webtv.univ-lille.fr webtv.vandoeuvre.net wtfayla.com yaba.bayliss.ai yappy.media
    yawawi.com yiny.org ysm.info yt.orokoro.ru yuitobe.wikiwiki.li zapiks.fr zensky-pj.com
    zentube.org zhihu.com 0ch.tv 6abc.com 810video.com acast.com ace-deec.inspe-bretagne.fr
    acfun.cn ai-stage1.ph-burgenland.at allav.me anchor.fm apathy.tv api.simplecast.com
    app.idagio.com ardaudiothek.de arnautube.castellvirtual.com arte.tv atlutd.com
    au.bbcollab.com audioboom.com audiodraft.com audius.co audycje.tokfm.pl austinfc.com
    av.giplt.nl av.tib.eu avone.me bandlab.com barrons.com bedheadbernie.net
    bewegte-bilder.berlin bideoak.zeorri.eus bigcitytv.de bobine.ciebicyclette.fr bog.watch
    bogmedia.org brown.hosted.panopto.com buehne-ptube.channel.org
    buscemi-nowka-peertube.fedihost.io businessinsider.com canti.kmeuh.fr
    caseyandbros.walker.id cbsnews.com cbssports.com cfmontreal.com chicagofirefc.com
    clip.place clips.regenpfeifer.net clyp.it coloradorapids.com columbuscrew.com
    cookscountry.com cooksillustrated.com criticalpast.com dalek.zone
    datagueule.framasoft.org dcunited.com den.wtf derby.fm deutschlandfunk.de dioxitube.com
    discovery.com disk.360.yandex.ru dissidencetv.video diynetwork.com dresden.ratstv.com
    duoplay.ee dvidshub.net dvojka.rozhlas.cz earthshiptv.nl egee.tv eggs.mu
    embed.videodelivery.net env-0499245.wc.reclaim.cloud epidemicsound.com evuo.online
    exo.tube extra.cz falkmx.ddns.net fast.wistia.net fccincinnati.com fcdallas.com
    fedtv.girolab.foo fettube.org fightforinfo.com film.fjerland.no fltr.media
    foodnetwork.com foodschmooze.org fox9.com francaisfacile.rfi.fr freedomtv.pro
    freetube.guomengyao.pw fstube.net furries.tube gabtoken.noho.st gade.o-k-i.net
    gallaghertube.com gegenstimme.tv goetterfunkentv.peertube-host.de gq.globo.com
    handcuffedgirls.me hearthis.at houstondynamofc.com html5-player.libsyn.com hypem.com
    iheart.com iheartpodcastnetwork.com intelligentia.tv intermiamicf.com itvplus.iiens.net
    jamendo.com jedynka.polskieradio.pl jiosaavn.com kaltura.com kinder.wdr.de
    kiwi.froggirl.club kulturbanause.video lafc.com lagalaxy.com lakupatukka.tunk.org
    lemonkitune.com lightchannel.tv live.oldskool.fi live.solari.com live.virtualabs.fr
    m.bbbdn.jp media.assassinate-you.net media.commonshub.social media.crcsuchitoto.com
    media.drgnz.club media.kimbook.cc media.neustadt-keller.de media.nsh.is media.repeat.is
    media.tildefriends.net media.vzst.nl mediathek.archivumapertum.org meshtube.net metro.cz
    micanal.encanarias.info minecraftvideos.net mix.video monster-siren.hypergryph.com
    monstercat.com motube.online mov.spc.org movie.nael-brun.com muenchen.tv muku.dk
    mypeer.tube mytube.pyramix.ca nadajemy.com svs.gsfc.nasa.gov nashvillesc.com nastub.cz
    ndr.de nekohacker.com new.godresource.com news.cctv.com newyorkredbulls.com novatube.net
    npr.org nrksuper.no nts.live nycfc.com ocfedtest.hosted.spacebear.ee oe1.orf.at
    oglobo.globo.com omny.fm omnycontent.com on-demand.wvia.org onenews.co.nz oneplace.com
    openbeelden.nl orlandocitysc.com outcast.am ovaltube.codinglab.ch oxygen.com
    p.efg-ober-ramstadt.de pbs.kixe.org peer.adalta.social peer.mrschneeball.xyz peer.tv
    peertube-ardlead-u29325.vm.elestio.app peertube-myvideos.de
    peertube-peertube.yovvpg.easypanel.host peertube.020.pl peertube.10mn.space
    peertube.2026.nook-luebeck.de peertube.21314.de peertube.9183672.xyz
    peertube.alexdebosnia.eu peertube.alexma.top peertube.anon-kenkai.com peertube.apo33.org
    peertube.archive.pocketnet.app peertube.arnhome.ovh peertube.bgzashtita.es
    peertube.bingo-ev.de peertube.boomjacky.art peertube.brian70.tw peertube.bubuit.net
    peertube.bunseed.org peertube.busana.lu peertube.carmin.tv peertube.cevn.io
    peertube.chrskly.net peertube.cif.su peertube.civl.cc peertube.cyber-tribal.com
    peertube.dixvaha.com peertube.evilmeow.com peertube.familleboisteau.fr
    peertube.fediversity.eu peertube.foxfam.club peertube.fr peertube.freenet.ru
    peertube.ghis94.ovh peertube.grambo.fr peertube.hayes.software peertube.helvetet.eu
    peertube.henrywithu.com peertube.home.x0r.fr peertube.immae.eu peertube.iridescent.nz
    peertube.iriseden.eu peertube.itsokayto.be peertube.jackz.me peertube.johntheserg.al
    peertube.kalua.im peertube.kat.directory peertube.kawateam.fr peertube.kevinperelman.com
    peertube.komunomo.fr peertube.lacambre.be peertube.latourbillonnante.fr
    peertube.lebenswert.social peertube.libertus.duckdns.org peertube.linagora.com
    peertube.ltnrkns.com peertube.macnemo.social peertube.magicstone.dev peertube.mauve.haus
    peertube.mdg-hamburg.de peertube.monicz.dev peertube.monlycee.net peertube.msal.ru
    peertube.my2007.net peertube.mygaia.org peertube.nadeko.net
    peertube.nightshvde.duckdns.org peertube.nudecri.unicamp.br peertube.offerman.com
    peertube.openculturas.org peertube.paahtimo.games peertube.paladyn.org
    peertube.palermo.nohost.me peertube.paul42.de peertube.piwalker.net peertube.pixnbits.de
    peertube.radres.xyz peertube.redgate.tv peertube.researchinstitute.at peertube.rezel.net
    peertube.ronin.org.ua peertube.s2s.video peertube.sbbz-luise.de peertube.sciphy.de
    peertube.se peertube.securelab.eu peertube.seitendan.com peertube.semperpax.com
    peertube.shadowfr69.eu peertube.simounet.net peertube.skbpunk.de peertube.smertrios.com
    peertube.socleo.org peertube.spv.sh peertube.swiecanski.eu peertube.tinksic.com
    peertube.turningheadsfilme.de peertube.vhack.eu peertube.videoformes.com
    peertube.vladexa.xyz peertube.weidensees.net peertube.weiling.de peertube.zell-mbc.com
    peertube.zerowasteplanet.com peertube322.pocketnet.app peertube331.pocketnet.app
    peertube900.pocketnet.app peripheria.video philadelphiaunion.com phoenixproject.group
    piapro.jp pinterest.ca piratentube.de pire.artisanlogiciel.net play-my.video
    play.dotlan.net play.mittdata.se player.fm player.megaphone.fm player.simplecast.com
    podcasts.apple.com podchaser.com polskieradio24.pl portal.knme.org posson.me
    prtb95.dhooge.fr pt.bsuir.by pt.netcraft.ch pt.opensourceisawesome.com pt.pube.tk
    pt.xut.pl pt8.dev.cyber4edu.org puptube.rodeo qingting.fm qtfm.cn radiofrance.fr
    radiokierowcow.pl radiotv.lazarzamora.abyaya.la raiplaysound.it rajith.network
    raveboy.messiah.cz reallibertymedia.xyz regardons.logaton.fr reverbnation.com
    revolutionsoccer.net rinse.fm ritatube.ritacollege.be rrgeorge.video rsl.com
    rss.art19.com rtd.rt.com rtr.ch rudo.video runeclaw.net runtube.re saavn.com
    sjearthquakes.com sooplive.com soundcloud.com soundersfc.com soundgasm.net spitzohrs.tv
    sportingkc.com spreaker.com sr-mediathek.de st.fdel.moe stl1988.peertube-host.de
    stream.biovisata.lt stream.elven.pw stream.gigaohm.bio stream.housatonic.live
    stream.rlp-media.de stream.vrse.be streamarchive.manicphase.me streamsource.video
    streetvoice.com supremecourt.gov sv.jvideos.top tankie.tube telebaern.tv
    televisie.planb.coop testube.distrilab.fr the-re-bind-io-podcast.simplecast.com
    thecool.tube theroyalwhee.video thevoid.video timbers.com torontofc.ca travelchannel.com
    tube-arts-lettres-sciences-humaines.apps.education.fr tube.aetherial.xyz
    tube.alado.space tube.app.srv5.at tube.bigpicture.watch tube.bishoptech.dedyn.io
    tube.bitwaves.de tube.blackneon.net tube.bsd.cafe tube.cara.news tube.chach.org
    tube.chaoszone.tv tube.chaun14.fr tube.diagonale.org tube.eggmoe.de tube.emy.world
    tube.engagetv.com tube.ericwaetke.de tube.erzbistum-hamburg.de tube.feministech.eu.org
    tube.fiveart.at tube.flokinet.is tube.foxarmy.org tube.freiheit247.de tube.fsx.one
    tube.gi-it.de tube.golemmedicine.tech tube.guilwen.fr tube.gummientenmann.de
    tube.hadan.social tube.hurjala.fi tube.illustietor.com tube.isambard.social
    tube.kai-stuht.com tube.kansanvalta.org tube.keithsachs.com tube.kenfm.de
    tube.kjernsmo.net tube.kla.tv tube.logidroflex.com tube.maddesjg.social
    tube.martins-almeida.com tube.matheor.com tube.mfraters.net tube.miltank.club
    tube.moep.tv tube.moncollege-valdoise.fr tube.nekoden.fr tube.nicfab.eu tube.nogafa.org
    tube.nx-pod.de tube.oisux.org tube.otter.sh tube.portitzer.de tube.public.apolut.net
    tube.pustule.org tube.ramforth.net tube.reszka.org tube.revertron.com tube.sector1.fr
    tube.sheepfreak.freeddns.org tube.solidcharity.net tube.spb.ru tube.spottedturtle.info
    tube.ssh.club tube.steffo.cloud tube.techniverse.net tube.theplattform.net
    tube.thierrytalbert.fr tube.timmofto.dev tube.todon.eu tube.trender.net.au
    tube.villejuif.fr tube.vocedemos.org tube.whytheyfight.com tube.zala-aero.com
    tube4.apolut.net tubular.tube tueb.telent.net tun.in tunein.com tutos-video.atd16.fr
    tv.adn.life tv.anarchy.bg tv.dromeadhere.media tv.gaya.vision tv.kobold-cave.eu
    tv.lalalatvchannel.com tv.navi.social tv.speleo.mooo.com tv.volktech.online
    tviplayer.iol.pt ucc.cloud.panopto.eu uncast.net unisa.au.panopto.com unknownportal.com
    ursulablicklevideoarchiv.com utopist.com utsa.hosted.panopto.com
    uvp-kleinezeitung.sf.apa.at uvp-rma.sf.apa.at v.idtech.space v.keven.fyi v.mbius.io
    v1.smartit.nu vid.mattedwards.org vid.mawuki.de vid.samtripoli.com vid.sofita.noho.st
    vid.theender.net vid.tstoll.me vid.ttwsyfree.org video.9wd.eu video.abraum.de
    video.adamwilbert.com video.adf.xyz video.administrieren.net video.alaskapublic.org
    video.aokami.codelib.re video.aptv.org video.aria.dog video.asturias.red
    video.atkin.engineer video.azpbs.org video.basinpbs.org video.benedetta.com.br
    video.chainagnostic.org video.chobycat.com video.chomps.you video.citizen4.eu
    video.clairemedeiros.com video.codefor.de video.comune.trento.it video.cptv.org
    video.crem.in video.davidsterry.com video.demorose.me video.dhamdomum.ynh.fr
    video.discountbucketwarehouse.com video.dnfi.no video.eerlijkdigitaalonderwijs.nl
    video.eksploracja.org.pl video.elbacho.de video.exon.name video.explorewilder.com
    video.fedi.bzh video.fedi.ovh video.feep.org video.fiskur.ru video.fj25.de
    video.floor9.com video.foofus.com video.genky.duckdns.org video.ggalenko.ru
    video.gofer.social video.gpb.org video.grayarea.org video.hikamers.net
    video.holosapiens.earth video.holtwick.de video.home.thomsen-jones.dk video.hspv.nrw.de
    video.huffingtonpost.it video.idahoptv.org video.ideastream.org
    video.immenhofkinder.social video.indianapublicmedia.org video.infinito.nexus
    video.janastu.org video.jeffmcbride.net video.kayzoka.net video.kbtc.org
    video.kcostv.org video.keet.org video.kenw.org video.kera.org video.klrn.org
    video.kmos.org video.kms.social video.kpbs.org video.kqed.org video.krwg.org
    video.ksps.org video.lacalligramme.fr video.lala.ovh video.landtag.ltsh.de
    video.lasentinella.gelocal.it video.lhed.fr video.lolihouse.top video.lpb.org
    video.lptv.org video.lunago.net video.lw1.at video.marcocappato.it video.mariorojo.es
    video.mentallyinterruptedplus.com.au video.metaccount.de video.miekeroth.org
    video.millironx.com video.mipla.ch video.motoreitaliacarlonegri.it
    video.mountainlake.org video.mpbonline.org video.mpt.tv video.mugoreve.fr
    video.mundodesconocido.com video.musilogue.com video.neondystopia.world video.nikau.io
    video.notizlab.de video.nstr.no video.oh14.de video.optv.org video.pba.org
    video.pbshawaii.org video.pioneer.org video.querdenken-711.de video.quibcoding.fr
    video.qutic.com video.relaypub.net video.repubblica.it video.revlibertaire.com
    video.rmpbs.org video.sabatino.cloud video.sanin.dev video.scetv.org
    video.sebastien-dupire.info video.shig.de video.simoneviaggiatore.com video.smokeyou.org
    video.sos-info-88.fr video.staging.blender.org video.stws.co.uk video.sudden.ninja
    video.sueneeuniverse.cz video.taskcards.eu video.technicalartservices.xyz video.teqqy.de
    video.thinktv.org video.thoshis.net video.trollmandsforeningen.dk video.tsundere.love
    video.uriopss-pdl.fr video.ustim.ru video.valleypbs.org video.vegaspbs.org
    video.violoncello.ch video.voiceover.bar video.wakkeren.nl video.wcmu.org video.wcny.org
    video.wcte.tv video.wedu.org video.westernreservepublicmedia.org video.wfsu.org
    video.wfwa.org video.wfyi.org video.wgbh.org video.wgcu.org video.wgvu.org
    video.whut.org video.whyy.org video.will.illinois.edu video.witf.org video.wkar.org
    video.wkno.org video.wkyupbs.org video.wlrn.org video.wlvt.org video.wmht.org
    video.wnin.org video.wnit.org video.wnpt.org video.wordpress.com video.worteks.com
    video.wosu.org video.woub.org video.wpsu.org video.wqpt.org video.wskg.org
    video.wtcitv.org video.wtjx.org video.wtvi.org video.wucftv.org video.wuft.org
    video.wxxi.org video.wyomingpbs.org video.zeitung.social videohaven.com
    videomedia.ntrx.top videomensoif.ynh.fr videos.abudu.garden videos.ardmoreleader.com
    videos.b4tech.org videos.cassidypunchmachine.com videos.coopix.eu videos.disiere.social
    videos.engs.am videos.fb3i.fr videos.figucarolina.org videos.foundmediaarchive.com
    videos.gnieh.org videos.homeserverhq.com videos.joelavalos.me videos.joinmastodon.org
    videos.lasuite.coop videos.leslionsfloorball.fr videos.libervia.org videos.livewyre.org
    videos.lukazeljko.xyz videos.maitregeek.eu videos.metschkoll.de videos.mgnosv.org
    videos.minifiddlers.org videos.myclassiccarblog.com videos.nerdout.online
    videos.netwaver.xyz videos.noeontheend.com videos.notnapoleon.net videos.nunesdennis.me
    videos.oeta.tv videos.opensource-experts.com videos.pcorp.us videos.phegan.live
    videos.poweron.dk videos.rampin.org videos.ranjithvenkatesh.com
    videos.realnephestate.xyz videos.renematter.se videos.shift-friends.community
    videos.side-ways.net videos.soyuzkerman.net videos.sutcliffe.xyz videos.tbqdrn.de
    videos.testimonia.org videos.thinkerview.com videos.toromedia.com videos.upr.fr
    videos.utsukta.org videos.wikilibriste.fr videos.yesil.club viditube.site
    vids.lesbianunix.dev vids.roshless.me vigilante.tv vn.jvideos.top vocaroo.com
    watch.cetconnect.org watch.easttennesseepbs.org watch.kpts.org watch.ktwu.org
    watch.montanapbs.org watch.opb.org watch.revolutionize.social watch.sdpb.org
    watch.weanimatethings.com watch.weta.org watch.wliw.org watch.wpbstv.org watch.wqed.org
    watch.wsiu.org wave.rozhlas.cz weare.dcnh.tv whitecapsfc.com whyp.it widemus.de
    wideo.fedika.pl wnmuvideo.nmu.edu woodland.video worldofvids.com wuma.vc
    www2.univ-sba.dz wyborcza.pl wysokieobcasy.pl ximalaya.com xn--6sclm5c.net
    xn--fsein-zqa5f.xn--nead-na-bhfinleog-hpb.ie youix.com adultswim.com aus.social c.im
    defcon.social kolektiva.social mastodon.cloud mastodon.de mastodon.social mastodon.top
    mastox.eu piaille.fr pinterest.at pinterest.ch pinterest.cl pinterest.co.in
    pinterest.co.uk pinterest.com.au pinterest.com.mx pinterest.de pinterest.dk pinterest.es
    pinterest.fr pinterest.ie pinterest.it pinterest.jp pinterest.nl pinterest.nz
    pinterest.ph pinterest.pt pinterest.ru sfba.social sooplive.co.kr techhub.social
    vimeopro.com watch.owncast.online
    aljazeera.com asharq.com bnt.bg br.de camara.leg.br ccma.cat cgtn.com cultura.uol.com.br
    ebc.com.br emaratalyoum.com ertflix.gr euronews.com euronews.info euronews.net euronews.org
    fuyin.tv mdr.de moviepilot.de retroflix.org ruv.is skynewsarabia.com trtworld.com
    tv2lorry.dk tvcultura.com.br wdr.de
    1.ard.de 1011now.com 1045radiolatina.com 12onyourside.com 13abc.com 14news.com 1fl.li
    20minutes.fr 20minutes.tv 24pharte.ro 25newsnow.com 2news.com 2stv.net 360.ru 360tv.ru
    3catinfo.cat 3xl.cat 5mbs.com 8tv.info 91fm.co.il 986charivari.de 9jumpin.com.au 9now.com.au
    a9.com.tr aajtak.in aajtak.intoday.in abc.pr abc11.com abc57.com abc7ny.com
    abcactionnews.com abcnews.com abcnews.com.np acadiananewsfirst.com acikders.ulakbim.gov.tr
    acmilan.com acn.cat actualidad-rt.com actualidad.rt.com adhadhu.com adjaratv.ge adr.tv
    agpgabon.ga ahlulbayt.co.uk ajaratv.ge albany.edu alfatv.ba alphatv.gr altaicholmon.ru
    altenburg.tv amcchannels.es animaxtv.co.kr annecyfestival.com antena3internacional.com
    antena7.com.do antofagasta.tv ap.org ard-hauptstadtstudio.de ard.de as.com
    asharqbusiness.com asiaplus.news aspenfilm.org aspor.com.tr atafootball.com
    atreseries.atresmedia.com atresmediainternacional.com atv.az atv.pe au.news.yahoo.com
    auburnpub.com azfamily.com azharitv.net azmedien.ch babel.ua badenerzeitung.at
    bailriggfm.co.uk baku.tv balkantrip.tv baltimorewitness.org baltnews.com banbye.com
    bangla.aajtak.in barbadosbydrone.com bayern1.de bayern2.de bbcarabic.com beatdigital.mx
    beatricedailysun.com becon.tv bestfm.com.my betheltv.tv bfmbusiness.com bharat24live.com
    biografilm.it bismarcktribune.com bithabitat.barcelona biznes.interia.pl blackhillsfox.com
    bloomberght.com bloombergradio.com bnr.bg boston.cbslocal.com br-schlager.de br-tvr.ru
    bremeneins.de bremenvier.de bremenzwei.de brindisireport.it bt.dk btn.co.kr buffalonews.com
    bundesheer.at burda.cz burdamediaextra.cz bursatv.com.tr bw-future.tv c9n.com.py
    cacciaepesca.tv cadena.com.br canal-i.com canal10.com.ni canal11.uy canal12.com.sv
    canal27.org canal32.fr canal5.cl canalhollywood.es canalmarkket.com.br canaln.pe
    canalplusgroup.com cardoterror.cat cbcmusic.ca cbs.co.kr cbs.com cbs58.com cbsdfw.com
    cbsmiami.com cbsnewyork.com cchv.cl cctv10.cntv.cn cctv12.cntv.cn cctv14.cntv.cn
    cctv4asia.cntv.cn cen.acs.org channel4.ru chapintv.com chmedia.ch cineuropa.gal cinoche.com
    citizen.com cjoy.com ckaj.org cklbradio.com cleveland19.com click2houston.com
    clickondetroit.com clickorlando.com cmusic.stingray.com cnbctv18.com cnnbrasil.com.br
    columbustelegram.com commonwealthtimes.org cope.es copenhagencontemporary.org
    country.stingray.com countrytv.co.nz crowdbunker.com cruise1323.com.au ctv.by cultura.udp.cl
    culturadigital.udp.cl cwphilly.cbslocal.com cwpittsburgh.cbslocal.com
    cwsanfrancisco.cbslocal.com d.repubblica.it dailyprogress.com dalmartv.com davuniversity.org
    deepto.tv dehir.hu democratherald.com denver.cbslocal.com deutschlandkurier.de
    dfw.cbslocal.com diariodeavisos.com diariodeavisos.elespanol.com diariodejerez.es
    die-neue-welle.de digital.rozhlas.cz digitalspy.com discoradio.it dn.se dokusat.de
    dokweb.net donau3fm.de dordognelibre.fr dothaneagle.com doverie-tv.ru drtalks.com dt.no
    dtvamerica.com ducktv.tv dunyatv.az eba.gov.tr ebonylifetv.com ecartelera.com
    ecartelera.com.mx edge-sport.de einslive.de eldoce.tv elektro.at elhorizonte.mx
    elsecinema.com elsharq.tv elzenit.com enachannel.gr epirustv1.eu epunyanagari.com
    esports1.de ethnicchannels.com etv.err.ee etv2.err.ee eub.no euronews.es euronews.jp
    euronewsagency.uk europa2.sk europaplustv.com eveo.fi evropa2.cz fanta-tv.com
    fantasysportsnetwork.com fashiontv.com fem3.hu festival-automne.com festival-deauville.com
    festivalcinema.ca festivalmeudon.org ffeq.ca ffh.de fibwi.live ficcifestival.com fifdh.org
    film-makerscoop.com filstalwelle.de finfly.news firstalert4.com fix-foxi.com
    flavournetwork.ca flowerstv.in fnx.org folkebladet.no fondationnext.com formulatv.com
    fotogramas.es fox26houston.com fox29.com fox32chicago.com fox34.com fox35orlando.com
    fox4news.com fox50.com fox5vegas.com fox8live.com foxbusiness.com foxcarolina.com
    foxsyracuse.com fpn.bg.ac.rs fredericksburg.com freefm.org.nz freezfm.nl fresh927.com.au
    fronteradigital.com.ve fsfe.org ftv.com fuentesinformadas.com funradio.be fuse.tv g1.com.br
    g4food.ro g4media.ro gabontelevisions.ga gazetaby.com gazetefutbol.de
    gazettetimes.com gaztea.eus gbnews.com genctv.tv gigantes.uy gjengangeren.no globalnews.ca
    globalpost.com globaltimes.cn globegazette.com globointernacional.globo.com
    globopop.globo.com glyptoteket.dk godanriver.com gold1323.com.au golica.si
    goodmorningamerica.com gracenation.ng gray.tv graymedia.com grist.org grupa-asta.pl gzt.com
    ha-halden.no haberturk.com habitattv.com.tr halabtodaytv.net harmonyfm.de
    hc2broadcasting.com helenair.com herald-review.com heraldcourier.com hhgt.at hidabroot.org
    hillsong.com hiqff.de historicfilms.com hitfm.ru hitradio-ohr.de hits.stingray.com hln.be
    hoiabc.com hometownstations.com hornbilltv.com hse24.de hsn.com huelva24.com ib3.org
    ibctv.us iconcerts.stingray.com ideal.es idjtv.com iffm.com.au ifi.ie igfm.sn
    ihlashaberajansi.com.tr ikobengkulu.com ikon.it ilgiornale.it iltirreno.it iltv.tv
    imaginefilmfestival.nl imn.iq inchieste.repubblica.it indiatodayhindi.com indiatodayne.in
    inews.co.uk informpskov.ru islamchannel.tv israelfilmfestival.com italpress.com itfs.de
    iz.ru izauratv.hu jedensvet.cz jetfm.fr journalnow.com journalstar.com jurnalfm.md
    jurnaltv.md jxpress.net kacs.org kait8.com kalb.com kamemetv.co.ke kanald.com.tr kanald.ro
    kanald2.ro kanalt.com kast1370.com kata1340.com kathimerini.gr kazpravda.kz kbnj.org
    kbnl.org kbtx.com kcrefm.com kcrg.com kearneyhub.com kedoam.com kelaam.com keyc.com
    kidsnetwork.tv kinedok.net kinowelt.tv kiraka.de kissfm.ro kisskissitalia.it kisstv.ro
    klcs.org kltv.com knesset.tv knoe.com knog.org kolotv.com komu.com kotatv.com kpbs.org
    kplctv.com kq2.com kqed.org krdo.com krgv.com kscetv.com ksla.com kswt.com ktvn.com
    kultura.by kunsten.dk kuriakos-tv.com kvf.fo kvia.com kwch.com kxii.com ky3.com kyma.com
    lavozdemaipu.cl leotv.cz lepoint.cd leprogres.fr lesarcs-filmfest.com lesnumeriques.com
    lifechristian.tv liherald.com lilotv.de linktv.org listapad.org live.daserste.de
    live5news.com liverpoolfc.com livetv24.tv lnt.ma localeyes.dk longisland.news12.com
    lopinion.ma lorini.net loud.stingray.com ltn.com.tw lux.fm m1tv.ru madison.com mako.co.il
    makusi.eus malayalam.indiatoday.in marcellusnews.com maremetraggio.com
    martinsvillebulletin.com matv.ca max-cbc-radio-canada.ca maxtv.ch mbc.mw mcdowellnews.com
    mdrjump.de media.rtvc.gov.co mega.atresmedia.com melody.tv meltemtv.com.tr
    meteo.sky.it mgronline.com micgenero.com missoulian.com montagnetv.com
    mooresvilletribune.com moziplusztv.hu mskagency.ru mta.tv muestracinemujereszgz.org
    multicultura.com.br museumtv.art music.stingray.com muz1.tv muzzone.tv mwenetworks.pl mx.dk
    my20houston.com my29tv.com myfox23.com myfoxchicago.com myfoxdfw.com myfoxlubbock.com
    myfoxorlando.com myfoxphilly.com mylubbocktv.com mymichianatv.com mynetworktv.com
    mysuncoast.com n24doku.de nab.no napavalleyregister.com nbcconnecticut.com
    nbclosangeles.com nbcmiami.com nbcnewyork.com nbcphiladelphia.com nbcsandiego.com
    nbcwashington.com ncn21.com ndr1niedersachsen.de ndr2.de ndrfernsehen.de ndrinfo.de
    ndrkultur.de neox.atresmedia.com nepatoguskinas.lt nerdstar.de net.hr netny.net netny.tv
    netzpolitik.org newjersey.news12.com news12.com news4jax.com newsadvance.com
    newschannel10.com newschannel5.com newschannel6now.com newsjournal.com.ng newstvindia.in
    newyddion.s4c.cymru nexpanama.com niederbayerntv.de nnc.mx noblad.no nonpareilonline.com
    nos.nl notigram.com nou.edu.ng nova.te.ua novela.tv noviglas.eu npokennis.nl nrtv.ch ntd.com
    ntv.co.ug ntv.pe ntvkenya.co.ke nychorrorfest.com odisseia.pt oesterreichprogramm.at
    off-courts.com okmq.de okto.tv ondacero.es ondemand.laprovinciaunicatv.it one.ard.de
    onetvasia.com onlinepc.ch opiniatimisoarei.ro orain.eus oriobranco.net oromartv.com
    oteuamc.tv otv.de oudaily.com oyetv.com.pa ozodi.org p3.no palmaresadisq.stingray.com
    pantagraph.com pctipp.ch peoplesdaily.pdnews.cn philadelphia.cbslocal.com
    pittsburgh.cbslocal.com plagefm.fr planeta.es planetradio.de play.mrt.com.mk playmelilla.es
    ploustv.com polar.cz polonia1.tv portalunico.com portutv.com power88lv.com pragnews.com
    pratidintime.com premiersplans.org pressofatlanticcity.com prime1tv.com primocanale.it
    protv.md pxsports.com qazaqstan.tv qazsporttv.kz qconline.com qonaevtv.kz qtv.qa querfunk.de
    quince.ucr.ac.cr r-a.no raajje.mv rablad.no radio-bamberg.de radio-fmr.net radio-oberland.de
    radio10.nl radioaleluya.org radiocorax.de radioeins.com radiofm1.ch radiogrischa.ch
    radioholiday.it radiokbnr.org radiomargeride.com radiomayak.ru radiopaloma.de radioplay.se
    radiorus.ru radiosvoboda.org radioton.de radiovesti.ru radiovision.net rajtv.tv rajtvnet.in
    ravallirepublic.com rbe.it rbstv.com.br rds.it reason.com reds.com refresher.sk reggiotv.it
    rete8.it retro.stingray.com rferl.org rge.co.il richmond.com rigfm.fr rittv.com.br
    rivercountry.newschannelnebraska.com rmcsport.tv roanoke.com rockfordnewsfirst.com
    romanian.cri.cn rossaprimavera.ru rozhlas.sk rri.co.id rtl.it rtpa.es rts.com.ec rtvslo.si
    russia2.tv sacramento.cbslocal.com safaritvchannel.com saharamedias.net salto.nl
    samoaobserver.ws sanfrancisco.cbslocal.com satsaid.com.ar saudigazette.com.sa sdgs.un.org
    setantasports.com sextavision.cl sfstandard.com shalomsuriname.com shayantv.ru
    silverscreenclassics.com sita.sk skyuno.it smaalenene.no smc.ae smotrim.ru snt.com.py
    so.arte solabladet.no sovsekretno.tv spektr.press sport.trueid.net sport1.de sport1.lt
    sportdigital.de sportsgridradio.com spreitenbach.ch sputnik.by stampmedia.be standard.co.uk
    star.gr starexponent.com start.sportdigital.de stdaily.com steamcommunity.com stingray.com
    stirileprotv.ro storyful.com strongtowerradio.org studio100.com subela.cl
    sumandocomunicacion.es supertoons.bg supertv2.hu sutelemundo20.com swr3.de tampabay28.com
    tanea.gr taraf.tv tctelevision.com tebeo.bzh tebesud.bzh tele5.pl telebaern.ch telebasel.ch
    telegold.de telemantova.it telemillevaches.net telemundo31.com telemundo49.com
    telemundo51.com telemundoamarillo.com telemundoatlanta.com telemundocentraltexas.com
    telemundolasvegas.com telemundonewmexico.com telemundonuevomexico.com telemundopr.com
    telemundosanantonio.com telenord.it telenorte.cl telenuovo.it telepacifico.com
    telesardegna.it telesud.com teleticaradio.com teletutto.it teleunica.tv televigo.com
    televizija5.ba telewizja.silvertv.pl telewizjanaziemna.pl telexitos.com telly.cz tg24.sky.it
    the-decoder.com the-decoder.de theaibs.tv thecw25.com thenationaldesk.com thesportstak.com
    thestart.com.au thetandd.com thevermontstandard.com tjournal.ru tl7.fr tn.com.ar
    tnawrestling.com tnt-online.ru tnt4.ru toiduman.kz toyokeizai.net trcgiornale.it
    trentinotv.it trib.com trondheim24.no trtbelgesel.com tuamc.tv tulip-tv.co.jp tulsaworld.com
    tv-mittelrhein.de tv.a11.cz tv.haberturk.com tv.idnes.cz tv.partizani.al tv1.nachrichten.at
    tv2.hu tv2bornholm.dk tv2play.hu tv31.net tv8.md tv9.co.id tvalfa.ba tvarapuan.com.br
    tvbrno1.cz tvc.com.ec tvci.com.br tvcine.pt tvdugaplus.com tve.uepg.br tveins.at tvinet.cl
    tvk.gov.kh tvmar.tv tvmelilla.es tvo.me tvone.tv tvouronegro.com.br tvpetrovec.com tvrain.tv
    tvrmoldova.md tvtours.fr tvtoya.pl tvufg.org.br tvunisantos.com.br twitchy.com u24.gov.ua
    uab.media uctv.tv uha.com.tr ulizaportal.jp unidadeditorial.es unifetv.com
    unpoingcestcourt.com unserradio.de upn.com uppermichiganssource.com urbanbeatz.tv uson.mx
    valdeloire.tv valleynewslive.com valleynewstoday.com varingen.no veo7.com
    verdensbedstenyheder.dk vert.eco veseljak.svet24.si vesti42.ru viaplay.no viaplaytv.fi
    vibe.stingray.com vidartv.es video.noviny.sk videolina.it vietnammedia.vnanet.vn vilaweb.cat
    visoon.de vitap.ac.in vivelacinq.fr vizionplus.tv vnatv.com voaafrica.com voachinese.com
    voakorea.com vodkhmer.news volksmusik.tv voxtv.cz vsd.fr vtv.com.hn waarmedia.com wabi.tv
    waff.com wagmtv.com walb.com walla.co.il warnertv.pl watchfox29.com water-planet.tv
    wbay.com wbbjtv.com wbko.com wbna21.com wbng.com wbrc.com wbtv.com wcax.com wcjb.com
    wcov.com wctv.tv wdam.com wdbj7.com wdr3.de wdr4.de wdr5.de wdtv.com weau.com wect.com
    wedotv.com welt.de westernmassnews.com wetter.com wevv.com wfie.com wflx.com wfsb.com
    wgem.com whowatch.tv whsv.com wibw.com wildertv.uk wildfm.nl wilx.com wink.ru
    winonadailynews.com wiscnews.com wistv.com witn.com wjhg.com wkyt.com wlbt.com wlfi.com
    wlox.com wltz.com wmbfnews.com wmtv15news.com wndu.com wnem.com wowt.com wpganews.com
    wpsdlocal6.com wptv.com wral.com wrdw.com wsaw.com wsaz.com wsfa.com wsls.com wsmv.com
    wt1.at wtva.com wtvm.com wtvy.com wvlt.tv wvva.com wwnytv.com wwnytv.net wxtx.com xmo.tv
    yeniasir.com.tr yenisafak.com yiddish24.com yirmidort.tv yorknewstimes.com zaroktv.com.tr
    zdfkultur.de zenebutik.tv zhizn.ru ziggosport.nl zitata.tv zixun.hunantv.com zona.com.br
    """.split()
)

# Wave 8a live-verified public federated PeerTube instances (strict TLS, non-NSFW, magic-byte verified).
WAVE8A_PEERTUBE_DOMAINS = (
    "bolha.tube",
    "flooftube.net",
    "gas.tube.sh",
    "kamtube.ru",
    "media.mzhd.de",
    "media.no42.org",
    "meyon.com.ye",
    "mytube.cooltux.net",
    "mytube.madzel.de",
    "peertube.dryusdan.fr",
    "peertube.gidikroon.eu",
    "peertube.iterikviscelanova.com",
    "peertube.party",
    "peertube.quent1.fr",
    "peertube.rlp.schule",
    "peertube.turlup.in",
    "peertube.wtf",
    "poast.tv",
    "ptube.moyo.bzh",
    "secure.icn.press",
    "social.fedimovie.com",
    "swebbtv.se",
    "test.garr.tv",
    "tube-eval.kotocoop.org",
    "tube.cybertopia.xyz",
    "tube.fediverse.games",
    "tube.foad.me.uk",
    "tube.hinox.de",
    "tube.int5.net",
    "tube.shanti.cafe",
    "unknownportal.net",
    "veedeo.org",
    "video.argentwolf.org",
    "video.bytessea.com",
    "video.caruso.one",
    "video.fdlibre.eu",
    "video.infosec.exchange",
    "video.kikowiwu.com",
    "video.mysticalvoid.site",
    "video.nglink.org",
    "video.okeso.eu",
    "video.ploud.fr",
    "video.typesafe.org",
    "video.vibep1073r.com",
    "videos.codingotaku.com",
    "videos.lukesmith.xyz",
    "videos.midiatatica.net",
    "videos.novoa.nagoya",
    "videos.ookami.space",
    "videos.webcoaches.net",
    "videos.wirtube.de",
    "vidli.eu",
    "voluntarytube.com",
    "watch.leonardaisfunny.com",
    "westergaard.video",
    "wirtube.de",
    "youtivan.gallaisivan.com",
)

# Wave 8a live-verified public Owncast HLS livestream instances.
WAVE8A_OWNCAST_DOMAINS = (
    "live.northwestw.in",
    "live.retrostrange.com",
    "radio.worldofdjschannel.com.br",
    "shrimpcam.app",
    "theupperleft.thesprawl.online",
    "tv.fusil.uk",
    "tv.kenobisboch.it",
    "tv.theindiebeat.fm",
)

# Wave 8a live-verified public MediaCMS video portals (HTTP 206 MP4 ftyp verified).
WAVE8A_MEDIACMS_DOMAINS = (
    "demo.mediacms.io",
    "media.huettinger.de",
    "media.uvt.tn",
    "mediacms.preyer.net",
    "mediathek-sh.de",
    "video.ktu.lt",
)

# Wave 8a live-verified clip hosts, mirrors, and public open-media archives.
WAVE8A_CLIP_AND_OPEN_VIDEO_DOMAINS = (
    "brighteon.com",
    "dubz.co",
    "dubz.link",
    "dubz.live",
    "images.nasa.gov",
    "peertube.devol.it",
    "upload.wikimedia.org",
    "videos.cern.ch",
)

# Wave 10 live-verified public federated PeerTube instances (non-NSFW, magic-byte verified).
WAVE10_PEERTUBE_DOMAINS: tuple[str, ...] = ("peertube.semweb.pro",)

# Wave 10 live-verified legal public TV, community radio, open-source & indie Owncast HLS instances.
WAVE10_OWNCAST_DOMAINS: tuple[str, ...] = tuple(
    """
    admin.mcoctv.us arena.bawnet.io leighton.prcht.host live.anna.nyc live.beat-zentrale.de
    live.bollenstreekomroep.nl live.gmpclive.com live.iolambc.com live.junglekitten.nl
    live.omroepnet.nl live.rokjok.fm live.smittystream.com live.thegummiway.com
    liverobradio204.com online.geyetv.com otcs.minuspoint.com owncast.leshkov.su
    owncast.zalasur.media owncast3.zuidwest.cloud rtv.opensalerno.it sheridanmedia.tv
    stream.cosigo.io stream.flash-radio.de stream.ijmond360.it stream.kdlc.click
    stream.schwwaaa.net stream.unusualart.net streamlive.ntrx.top telebulbo.sinistraverso.org
    tv.channel62online.com tv.kittiwake-radio.eu tv.nilustv.com tv.sleutelstad.nl
    tvrestaurandovidas.ovalcast.com video.lpam.be video.noderunnersradio.com watch.chiptune.fm
    watch.stevensonmediagroup.ca watch.vapor.fm
    """.split()
)

# Wave 11 live-verified public federated PeerTube instances (non-NSFW, magic-byte verified).
WAVE11_PEERTUBE_DOMAINS: tuple[str, ...] = tuple(
    """
    live.tvabierta.net loquendotv.net my-sunshine.video peertube.boooks.lol play.kryta.app
    stream.jurnalfm.md tube.diadom.net v0.trm.md video.gyt.is video.typica.us
    videos.tfcconnection.org
    """.split()
)

# Wave 11 live-verified legal public TV, community radio, open-source & indie Owncast HLS instances.
WAVE11_OWNCAST_DOMAINS: tuple[str, ...] = tuple(
    """
    2underground.com beeld.hethapsishuis.nl cassperialtv.cyrustechnologies.ca
    cast.maverick-hq.org cast.piwalker.net cast.samsai.eu direct.artemare.fr
    directo.calvobarbablanca.es easybroadcast.de live.4o1x5.dev live.88x31.app live.angoule.me
    live.away.video live.azeemhussein.com live.dl5ven.de live.dlsloop.tv live.enoent.one
    live.etrusci.org live.expiredpopsicle.com live.fdavdayton.org live.fogpointradio.com
    live.gngr.fail live.gongo.tv live.gosnalban.com live.heikmike.com live.hurjala.fi
    live.kitsunech.jp.net live.liftedpixel.net live.literalgrill.com live.mosskoi.com
    live.neris.zip live.northsidemobile.org live.nudlan.is live.nudoragon.com live.otternet.se
    live.phoenixcrew2025.org live.sekyvp.com live.simontv.org live.sockpuppet.band
    live.srxnet.xyz live.substreemz.com live.thaspotonthago.com live.theaardvark.co.uk
    live.theindiebeat.fm live.themakerdad.com live.thistleandmoss.org live.timothycreates.com
    live.uaena.info live.yeicee.com live2.beat-zentrale.de livestream.elbethelpbc.com
    lordg6.onjase.quebec metalpoet.stream noiseblock.live owncast.afterswim.org
    owncast.blindskeleton.one owncast.cdrom.tokyo owncast.flaemingradio.de owncast.june.ie
    owncast.mlemrecords.com owncast.n8fq.org owncast.nullrequest.com owncast.satumaja.fi
    owncast.scrubbles.tech owncast.scwtvlive.com owncast.swe-cloud.de parachutelive.tv
    radio67tv.tvabierta.net shaknunic.live.retrospection.jp.net silo.ffmuc.net
    stream.anovelconcept.net stream.box464.com stream.bykow.cc stream.djdarren.site
    stream.fl86.org stream.getcloud.info stream.klay.moe stream.kylebronsdon.art
    stream.labr.online stream.mxtthxw.art stream.nabulator.com stream.nek0.eu
    stream.radiohoogeveen.nl stream.repeatro.de stream.steele.blue stream.synduckate.yachts
    tavlive.com tele.kenobit.it tv.aethernaut.eu tv.andinastereoonline.com
    tv.justgospelrtv.co.za tv.schenklradio.de tv.sprnva.com video.myocci.net
    video.radio-dragon-flame.com watch.almahexbla.de webtv.espaces.media wherepixels.com
    """.split()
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
    # Live-verified Wave 8a expansion (PeerTube, Owncast, MediaCMS, clip/archive/open video hosts)
    *WAVE8A_PEERTUBE_DOMAINS,
    *WAVE8A_OWNCAST_DOMAINS,
    *WAVE8A_MEDIACMS_DOMAINS,
    *WAVE8A_CLIP_AND_OPEN_VIDEO_DOMAINS,
    # Live-verified Wave 10 expansion (PeerTube, Owncast)
    *WAVE10_PEERTUBE_DOMAINS,
    *WAVE10_OWNCAST_DOMAINS,
    # Live-verified Wave 11 expansion (PeerTube, Owncast)
    *WAVE11_PEERTUBE_DOMAINS,
    *WAVE11_OWNCAST_DOMAINS,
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
    # Wave 6 live-verified flat official mirror aliases
    "okxxx1.com": "ok.xxx",
    "perfektdamen.co": "perfectgirls.xxx",
    "pornhub.it": "pornhub.com",
    "pornhub.live": "pornhub.com",
    "pornhub.me": "pornhub.com",
    "pornhub.pro": "pornhub.com",
    "pornhub.tube": "pornhub.com",
    "pornhub.tv": "pornhub.com",
    "pornid.tv": "pornid.xxx",
    "redtube.cc": "redtube.com",
    "redtube.de": "redtube.com",
    "redtube.es": "redtube.com",
    "redtube.fr": "redtube.com",
    "redtube.it": "redtube.com",
    "redtube.me": "redtube.com",
    "redtube.org": "redtube.com",
    "redtube.pl": "redtube.com",
    "redtube.pro": "redtube.com",
    "redtube.tube": "redtube.com",
    "redtube.tv": "redtube.com",
    "redtube.vip": "redtube.com",
    "sexvid.pro": "sexvid.xxx",
    "tube8.cc": "tube8.com",
    "tube8.it": "tube8.com",
    "tube8.org": "tube8.com",
    "tube8.tube": "tube8.com",
    "xhamster.best": "xhamster.com",
    "xhstream.com": "xhamster.com",
    "xnxx105.com": "xnxx.com",
    "xnxx107.com": "xnxx.com",
    "xnxx108.com": "xnxx.com",
    "xnxx109.com": "xnxx.com",
    "xnxx111.com": "xnxx.com",
    "xnxx114.com": "xnxx.com",
    "xnxx115.com": "xnxx.com",
    "xnxx116.com": "xnxx.com",
    "youporn.tube": "youporn.com",
    # Wave 7 live-verified flat official mirror aliases
    "aznude.net": "aznude.com",
    "bestsexpositions.net": "bestsexpositions.com",
    "bestsexpositions.org": "bestsexpositions.com",
    "checkporno.me": "checkporno.com",
    "checkporno.org": "checkporno.com",
    "perfectgirls.net": "perfectgirls.xxx",
    "porn300.net": "porn300.com",
    "transfap.org": "transfap.com",
    # Wave 8a live-verified flat official mirror aliases
    "dubz.link": "dubz.co",
    "dubz.live": "dubz.co",
    "erothots.is": "erothots.co",
    "peertube.devol.it": "peertube.uno",
    "videos.wirtube.de": "wirtube.de",
    "xxbrits.tv": "xxbrits.com",
    # Wave 9 live-verified flat official mirror aliases (0 chains)
    **dict(_p.split("=", 1) for _p in """
    18tube.cc=18tube.tv 18tube.me=18tube.tv 18tube.org=18tube.tv 18tube.pro=18tube.tv
    18tube.vip=18tube.tv 8tube.pro=tube8.com accessmatures.com=inxxx.com
    adrianachechik.xxx=eporner.com aifapper.net=aifapper.com aifapper.org=aifapper.com
    alexarydell.xxx=eporner.com allthingsamateur.com=realsexpass.com
    allxxxsite.com=inxxx.com amateurs-next-door.com=realsexpass.com
    amateursau.com=eporner.com amateursexvidz.com=xxxymovies.com
    amateuryouporn.net=youporn.com amateuryouporn.org=youporn.com
    amateuryouporns.com=youporn.com analfuckvidz.com=xxxymovies.com
    analporntubes.com=xxxymovies.com analvids.net=analvids.com
    angienoirfilms.com=manyvids.com animefreehentai.com=hentai4k.com
    animeporn.org=animeporn.red animesex.me=animesex.club animexvideos.com.es=hentai4k.com
    anonvault.video=anontube.com anothergaymovie.com=userporn.com
    antarvasnapornvideos.com=antarvasnabf.com apexfetish.com=xvideos.com
    arquivoporno.com.br=filmesporno.com.br arteya.xxx=theyarehuge.com
    artsporn.com=redtube.com asianporntubes.com=xxxymovies.com asiporno.click=asiporno5.top
    avideos.xxx=pornid.xxx aznude.co=aznude.com barebackplus.com=jockpack.com
    bdsmtubevids.com=userporn.com bdsmxxx.net=naughtymachinima.com
    beriporno.ru=beriporno.xyz bestfreepornstarmovies.com=pornhub.com
    bestgayporn.com.es=buddyporn.com besthentaivideoworld.com=viralxxxporn.com
    bestmilfxxx.com=xnxx.com bestpornweb.site=inxxx.com bezmaksasporno.com=porno-videot.com
    bigassporn.me=animesex.club bigblackcockvidz.com=xxxymovies.com
    bigtitsporntubes.com=xxxymovies.com bigtitsroundassmovies.com=analvids.com
    bigtittytube.com=monstercockland.com bingato.com=hornyfap.net biqle.com=redtube.com
    blackbrazilianshemales.com=bemyhole.com bladowxxx.com=porn15s.com
    blondesexvidz.com=xxxymovies.com blowjobporntubes.com=xxxymovies.com
    bokepboz.co=bokepboz.mom bokepboz.com=bokepboz.mom bokepboz.net=bokepboz.mom
    bokepboz.org=bokepboz.mom bokepboz.tv=bokepboz.mom bokepboz.vip=bokepboz.mom
    bokephq.cc=bokephq.live bokephq.co=bokephq.live bokephq.com=bokephq.live
    bokephq.net=bokephq.live bokephq.org=bokephq.live bokephq.tv=bokephq.live
    brunettesexvidz.com=xxxymovies.com bubbaporn.com=superporn.com
    bubbleclips.net=bubbleclips.com bubbleclips.org=bubbleclips.com
    bulkyoutube.com=ebasos.club buzzporn.video=buzz.porn bwlesbians.com=thicktube.com
    cangay.com=pornhub.com cartoonporno.sbs=cartoonporno.cc cartoonpornz.com=animeporn.xxx
    caseycumz.xxx=eporner.com celebvideos.net=videocelebs.net
    cenasporno.com=filmesporno.com.br chinatube.com.es=xtvporn.com
    chinaxvideos.com.es=xtvporn.com chinesebdsm.com.es=xtvporn.com
    clickamateur.com=playporn.xxx cumshotsexvidz.com=xxxymovies.com
    customfetishclips.com=manyvids.com czechdeviant.com=porncz.com daft.sex=redtube.com
    daftsex.com=redtube.com deluxepornstarmovies.com=3pornstarmovies.com
    desifap.net=desichudai.org desivideo.us=desivideo.net desixxx.biz=gizmoxxx.com
    dpporntube.com=xxxymovies.com ebasos.com=ebasos.club ebasos.net=ebasos.club
    ecoporno.ru=ecoporno.cc efukt.net=efukt.com efukt.org=efukt.com enjoyx.me=enjoyx.com
    eroticbeauties.com=eroticbeauties.net eroticen.com=eroticen.pro
    eroticen.net=eroticen.pro erotichna.live=erotichna.com extremetube.com=youporn.com
    fantasygf.net=fantasygf.com fantasygf.org=fantasygf.com fapdu.com=pornhub.com
    fapdu.video=pornhub.com fapdugay.com=pornhub.com fapnut.com=fapnut.net
    fapreels.com=fapreel.com fetishporntubes.com=xxxymovies.com
    fetishsexvidz.com=xxxymovies.com filmesporno.co=filmesporno.com.br
    filmesporno.tv=filmesporno.com.br filmikiporno.tv=porn300.com fleshed.net=fleshed.com
    footfetishforfree.com=footfetishdaily.com footjobtube.com.es=xtvporn.com
    freeflashpornmovie.com=analvids.com freeflashpornmovies.com=analvids.com
    freeflashpornmovies.net=analvids.com freeflashpornvideo.com=analvids.com
    freeflashpornvideo.net=analvids.com freeflashpornvideos.net=analvids.com
    freematureporn.top=xnxx.com freematuresexxx.com=xnxx.com freematurexxxporn.com=xnxx.com
    freemilfsexxx.com=xnxx.com freemilfxxxporn.com=xnxx.com freepornmovies.biz=gizmoxxx.com
    freepornok.com=xxxymovies.com freepornsexmature.com=xnxx.com
    freepornsexmilf.com=xnxx.com freepornvideos.com.es=xtvporn.com
    freepornxxxmature.com=xnxx.com freepornxxxmilf.com=xnxx.com
    freesexvideosonline.info=gig.sex freexxxsexmature.com=xnxx.com
    freexxxsexmilf.com=xnxx.com freexxxvideo.ru=freexxxvideo.win
    freeyouporno.com=youporn.com freeyoupornos.com=pornhub.com freshporno.net=youporn.com
    frprn.com=youporn.com ftmfetish.com=ftmplus.com fucked1tube.pro=fuckedtube.xxx
    fuckedtubexxxcn.com=fuckedtube.xxx fullporn.xxx=fullporn.to furbooru.com=furbooru.org
    fyptt.com=fyptt.to fyxstream.cc=fyxxr.to garotaporno.com=superporn.com
    gay0day.net=gay0day.com gayadpros.com=gayxo.com gayamericanporn.com=gayxo.com
    gayasiananime.com=gayasiannetwork.com gayeroticmedia.com=eroticmedia.com
    gayforfans.eu=justthegays.com gayforfans.men=justthegays.com
    gayforfans.tv=justthegays.com gayforfans.uk=justthegays.com
    gayforfans.xxx=justthegays.com gayhomestays.com=gayxo.com
    gayporn1hdxxx.pro=gaypornhd.xxx gaypornhdin.com=gaypornhd.xxx gaypornovidz.com=tube8.com
    gaypornovidz.mobi=tube8.com gayredtube.com=redtube.com gaysex.com.es=buddyporn.com
    gaysexhd.net=gayxx.net gaytube.net=gaytube.com gaytube.tube=gaytube.com
    gaytube.tv=gaytube.com gaytube.xxx=gaytube.com gayvideos.com.es=buddyporn.com
    gayvideosnetwork.com=gayxo.com gayxo.co=gayxo.com gayyouporn.net=youporn.com
    germanpornos.de=germanpornos.com gigasextube.com=xxxymovies.com
    gloryholeswallow.net=gloryholeswallow.com grannychannel.com=mature.nl
    grannyvsbbc.com=porngutter.com gratispornofilme.org=xxxi.porn gtflix.cz=analvids.com
    gtflix.tv=analvids.com gulfsexx.com=gulfsexxx.com halloporno.com=halloporno.net
    hardcorepartyingmovies.com=analvids.com hardcoresexvidz.com=xxxymovies.com
    hclips.net=hclips.com hd-pornos.net=hdpornos.xxx hd-pornos.tv=hdpornos.xxx
    hdpornhub.co=pornhub.com hdpornhub.net=pornhub.com hdpornhubz.com=pornhub.com
    hdpornos.net=hdpornos.xxx hdsextube.com=redtube.com hdsvideo.com=hdsex.org
    hdtube.sex=seksvideo.org hdtubexxx.net=inxxx.com hentai24h.tv=sunporno.com
    hentaiera.xxx=hentaiera.com hentaieye.com=hentai4k.com hentaimuse.com=hentaitoon.tv
    hentaipassword.com=theyarehuge.com hentaipic.com=hentai4k.com
    hentaisenpai.net=hentaisenpai.org hentaisub.tv=vnxvideos.com hentaivc.blog=vnxvideos.com
    hentaivui.net=vnxvideos.com hentaixxx.com.es=hentai4k.com hentaiz.tube=vnxvideos.com
    hoesporntube.com=xxxymovies.com homemadesexvidz.com=xxxymovies.com
    homexvideo.com=youporn.com hotpornclips.com=hardrawsex.com
    hotsouthindiansex.com=desichudai.org jacquieblu.xxx=eporner.com
    japanpornvideos.com=javhd.com javhd.net=javhd.com javsiri.com=javsiri.cc
    javvideos.com=javhd.com justthegays.cc=justthegays.com justthegays.me=justthegays.com
    justthegays.porn=justthegays.com justthegays.sex=justthegays.com
    justthegays.tube=justthegays.com justthegays.xxx=justthegays.com
    kayatan.org=pinayhunter.org keezmovies.com=youporn.com kellyfind.co=kellyfind.com
    kellyfind.net=kellyfind.com kiaralord.xxx=eporner.com kingbokep.com=kingbokep.tv
    kingbokep.pro=kingbokep.tv kitanalure.xxx=ps-videos.org klaymour.xxx=bemyhole.com
    lalamasa.cc=lalamasa.mobi lalamasa.com=lalamasa.mobi lalamasa.net=lalamasa.mobi
    lechetube.net=lechetube.com legalporn.porn=analvids.com legalporn.xxx=analvids.com
    legalporno.movie=analvids.com legalporno.porn=analvids.com legalporno.sex=analvids.com
    legalporno.tv=analvids.com legalporno.video=analvids.com lesbianvideotubes.com=xxxi.porn
    loveporn.xxx=pornofaresi.com lustreels.net=lustreels.tube manebooru.com=manebooru.art
    manebooru.net=manebooru.art manebooru.org=manebooru.art mariellekarlman.xxx=eporner.com
    mastibaba.com=mastibaba.site mature.porn=mature.nl mature.sex=mature.nl
    mature.xxx=mature.nl maturepornvideos1xxx.pro=maturepornvideos.xxx mein.sex=beeg.com
    milfdp.com=mostlyboobs.com mypornhub.com=pornhub.com myyouporn.com=youporn.com
    nastycarsex.com=theyarehuge.com noodlemagazine.net=noodlemagazine.com
    nudes7.com=shareanynudes.com nudewomenpics.net=theyarehuge.com
    oppaibby.video=manyvids.com pampaporno.com=superporn.com pinaykantot.com=pinaykantot.cc
    podjav.com=podjav.tv ponhub.pro=pornhub.com porhub.com=pornhub.com
    porn-hab.com=tube8.com porn-hub.live=pornhub.com porn4days.biz=porn4days.pw
    porn4days.cc=porn4days.pw porn4days.com=porn4days.pw porn4days.net=porn4days.pw
    porn4days.org=porn4days.pw porn4days.red=porn4days.pw pornd.pro=pornd.cc
    porndb.video=pornhub.com porndr.tv=porndr.com pornenix.net=pornenix.com
    pornfidelity.co=pornfidelity.com pornfidelity.org=pornfidelity.com
    pornhd8k.co=pornhd8k.com.co pornhits.com=pornhub.com pornhub-deutsch.com=pornhub.com
    pornhub.co=pornhub.com pornhubdeutsch.info=pornhub.com pornhubdeutsch.net=pornhub.com
    pornhubgay.co=pornhub.com pornhubgay.pro=tube8.com pornhubpremium.co=pornhubpremium.com
    pornhubpremium.net=pornhubpremium.com pornhubpremium.org=pornhubpremium.com
    pornhubs.video=pornhub.com pornhubshemale.pro=redtube.com pornhubxxxhd.com=pornhub.com
    pornhutdeutsch.com=pornhub.com pornid.pro=pornid.name pornmovieshub.pro=pornhub.com
    porno1.sex=porno1.pro porno1.video=porno1.pro pornoente.com=pornoente.net
    pornoente.tv=pornoente.net pornografiya.net=pornografiya.top pornogratis.fun=xxxi.porn
    pornohutdeutsch.net=pornhub.com pornolena.net=pornolena.cc
    pornooblako.com=pornooblako.space pornorak.com=pornorak.cc pornorama.porn=pornorama.com
    pornorama.xxx=pornorama.com pornotribune.com=ah-me.com pornxp.cc=youporn.com
    pornxp.com=youporn.com pornxp.me=youporn.com pornxp.net=youporn.com
    pornxp.org=youporn.com pornxp.pro=youporn.com pornxp.tube=tube8.com
    pornxp.tv=youporn.com pornxp.video=youporn.com povjp.net=javhd.com
    prendiporno.tv=superporn.com pronhub.video=pornhub.com prostoporno.fun=prostoporno.art
    prostoporno.net=prostoporno.art prostoporno.red=prostoporno.art
    prostoporno.tube=prostoporno.art ps-videos.com=ps-videos.org ps-videos.net=ps-videos.org
    ps-videos.vip=ps-videos.org recordbate.cc=recordbate.com red-tube.xxx=redtube.com
    redtube.co=redtube.com redtube.movie=redtube.com redtube.porn=redtube.com
    redtube.sex=redtube.com redtube.to=redtube.com redtubee.co=redtube.com
    redtubehd.tv=redtube.com redtuber.co=redtube.com redtubes.co=redtube.com
    redtubes.xxx=redtube.com reviewshemales.com=trahkino.cc rubias19.tv=rubias19.com
    rusporno.one=rusporno.rest russkoeporno24.cc=russkoeporno24.casa
    sexfilmsnl.nl=sextube.nl sexjk.com=aflamaljins.com sexpebune.net=sexpebune.com
    sexvid.me=sexvid.ws sfmcompile.com=sfmcompile.club shemalegape.com=shemalegape.net
    shemaleheaven.xxx=bemyhole.com spankwire.com=youporn.com sporno.cc=spornof.pro
    sporno.net=spornof.pro strip2.in=strip2.co strip2.me=strip2.co svideos.xxx=sexvid.xxx
    taissiashanti.xxx=eporner.com tgirls.com=tgirls.xxx thehun.com=thehun.net
    thotchicks.video=thotchicks.com thumbzilla.net=thumbzilla.com
    thumbzilla.xxx=thumbzilla.com trahkino.com=trahkino.me trahkino.net=trahkino.me
    trahkino.tube=trahkino.cc trahkino.tv=trahkino.cc tryboobs.com=theyarehuge.com
    tube8.com.co=tube8.com tube8.net=redtube.com tubepornlist.net=tubepornlist.com
    tubev.pro=tubev.sex tubevs.pro=tubev.sex tukif.com=tukif.porn txxx.tv=txxx.com
    uiporn.net=uiporn.com uplust.net=uplust.com uplust.org=uplust.com
    vandalvyxen.xxx=eporner.com videocelebs.com=videocelebs.net
    videocelebs.org=videocelebs.net videomanysex.com=manysex.com videoporno.cc=gig.sex
    videotxxx.com=txxx.com videoupornia.com=upornia.com viralxxxporn.net=viralxxxporn.com
    viralxxxporn.tv=viralxxxporn.com vkuvk.com=vkuvk.net xh.partners=xhamster.com
    xh.video=xhamster.com xhaccess.tv=xhamster.com xhamster1.tv=xhamster.com
    xhamster19.tv=xhamster.com xhamster2.tv=xhamster.com xhamster3.tv=xhamster.com
    xhopen.tv=xhamster.com xhspot.tv=xhamster.com xhtotal.tv=xhamster.com
    xlecx.com=xlecx.one xmegadrive.me=xmegadrive.com xmissy.com=xmissy.nl
    xorgasmo.net=xorgasmo.com xtapes.to=pornhub.com xtorjack.cc=xtorjack.me
    xvideoshd.tv=pornhd.sex xxx-gay.club=xxxi.porn xxxperuana.com=inxxx.com
    xyi.mobi=rusoska.com youpornos.tv=youporn.com yourporno.co=youporn.com
    arabxn.watch=shofsex.com ccma.cat=3cat.cat erotikaweb.net=erotikaweb.hu
    euronews.info=euronews.com euronews.net=euronews.com euronews.org=euronews.com
    fkbae.com=fkbae.to gayfuror.com=superporn.com house-porn.com=house.porn
    sexalarab.me=sexarab.art sexarab.me=sexarab.art sexfilmy9.pl=sexvideo9.com
    transxxxtube.com=transxxxtu.be tvcultura.com.br=cultura.uol.com.br
    youporngay.com=youporn.com
    1.ard.de=ardmediathek.de 20minutes.tv=20minutes.fr 360tv.ru=360.ru 3catinfo.cat=3cat.cat
    3xl.cat=3cat.cat 9jumpin.com.au=9now.com.au aajtak.intoday.in=aajtak.in
    abcactionnews.com=tampabay28.com actualidad.rt.com=actualidad-rt.com adjaratv.ge=ajaratv.ge
    ard-hauptstadtstudio.de=ard.de azmedien.ch=chmedia.ch bayern1.de=br.de bayern2.de=br.de
    bbcarabic.com=bbc.com bfmbusiness.com=bfmtv.com biqle.org=redtube.com
    blackhillsfox.com=kotatv.com boston.cbslocal.com=cbsnews.com br-schlager.de=br.de
    burda.cz=burdamediaextra.cz canalhollywood.es=amcchannels.es cbcmusic.ca=cbc.ca
    cbsdfw.com=cbsnews.com cbsmiami.com=cbsnews.com cbsnewyork.com=cbsnews.com
    cctv10.cntv.cn=tv.cctv.com cctv12.cntv.cn=tv.cctv.com cctv14.cntv.cn=tv.cctv.com
    cctv4asia.cntv.cn=tv.cctv.com cjoy.com=globalnews.ca cmusic.stingray.com=stingray.com
    cooksillustrated.com=americastestkitchen.com country.stingray.com=stingray.com
    cruise1323.com.au=gold1323.com.au cwphilly.cbslocal.com=cbsnews.com
    cwpittsburgh.cbslocal.com=cbsnews.com cwsanfrancisco.cbslocal.com=cbsnews.com
    denver.cbslocal.com=cbsnews.com dfw.cbslocal.com=cbsnews.com
    diariodeavisos.com=diariodeavisos.elespanol.com dtvamerica.com=hc2broadcasting.com
    e621.xyz=e621.net edge-sport.de=start.sportdigital.de einslive.de=wdr.de
    esports1.de=sport1.de etv.err.ee=jupiter.err.ee etv2.err.ee=jupiter.err.ee
    euronews.es=euronews.com euronews.jp=euronews.com
    fantasysportsnetwork.com=sportsgridradio.com fem3.hu=tv2play.hu fox50.com=wral.com
    ftv.com=fashiontv.com g1.com.br=g1.globo.com gayboystube.com=gayporntube.com
    globointernacional.globo.com=globoplay.globo.com golica.si=veseljak.svet24.si
    gray.tv=graymedia.com hits.stingray.com=stingray.com hoiabc.com=25newsnow.com
    hornyfap.com=hornyfap.tv hse24.de=hse.de iconcerts.stingray.com=stingray.com
    izauratv.hu=tv2play.hu javhd.pro=javhdz.tv javhd.video=javhd.com kiraka.de=wdrmaus.de
    kisstv.ro=kissfm.ro kscetv.com=lifechristian.tv kswt.com=kyma.com ktvn.com=2news.com
    linktv.org=pbssocal.org live.daserste.de=ardmediathek.de loud.stingray.com=stingray.com
    mdrjump.de=mdr.de meteo.sky.it=tg24.sky.it moziplusztv.hu=tv2play.hu
    multicultura.com.br=cultura.uol.com.br music.stingray.com=stingray.com muz1.tv=m1tv.ru
    mx.dk=bt.dk my20houston.com=fox26houston.com my29tv.com=fox29.com myfox23.com=wdam.com
    myfoxchicago.com=fox32chicago.com myfoxdfw.com=fox4news.com myfoxlubbock.com=fox34.com
    myfoxorlando.com=fox35orlando.com myfoxphilly.com=fox29.com mylubbocktv.com=fox34.com
    mymichianatv.com=abc57.com n24doku.de=welt.de ncn21.com=rivercountry.newschannelnebraska.com
    ndr1niedersachsen.de=ndr.de ndr2.de=ndr.de ndrfernsehen.de=ndr.de ndrinfo.de=ndr.de
    ndrkultur.de=ndr.de netny.net=netny.tv news12.com=longisland.news12.com
    odisseia.pt=oteuamc.tv one.ard.de=ardmediathek.de onlinepc.ch=pctipp.ch p3.no=nrk.no
    palmaresadisq.stingray.com=stingray.com philadelphia.cbslocal.com=cbsnews.com
    pittsburgh.cbslocal.com=cbsnews.com playmelilla.es=tvmelilla.es pornozot.com=superporn.com
    radiomayak.ru=smotrim.ru radiorus.ru=smotrim.ru radiovesti.ru=smotrim.ru
    rajtv.tv=rajtvnet.in rbstv.com.br=globoplay.globo.com red-tube.net=redtube.com
    red-tube.org=redtube.com red-tube.pl=redtube.com reds.com=mlb.com redtube.cz=redtube.com
    redtubehd.net=redtube.com redtuber.pl=redtube.com redtubes.fr=redtube.com
    retro.stingray.com=stingray.com rozhlas.sk=stvr.sk russia2.tv=smotrim.ru
    sacramento.cbslocal.com=cbsnews.com sanfrancisco.cbslocal.com=cbsnews.com
    skyuno.it=tg24.sky.it so.arte=arte.tv sportdigital.de=start.sportdigital.de
    supertv2.hu=tv2play.hu tebesud.bzh=tebeo.bzh telebaern.ch=telebaern.tv
    telemundonewmexico.com=telemundonuevomexico.com teleunica.tv=ondemand.laprovinciaunicatv.it
    telewizjanaziemna.pl=tvp.pl thecw25.com=abc57.com tuamc.tv=amcchannels.es tv2.hu=tv2play.hu
    tvalfa.ba=alfatv.ba tveins.at=tv1.nachrichten.at tvtours.fr=valdeloire.tv upn.com=cbs.com
    vibe.stingray.com=stingray.com watchfox29.com=kplctv.com wcov.com=wsfa.com wdr3.de=wdr.de
    wdr4.de=wdr.de wdr5.de=wdr.de wevv.com=14news.com wfie.com=14news.com wltz.com=wtvm.com
    wwnytv.net=wwnytv.com wxtx.com=wtvm.com xhamster1.online=xhamster.com
    youporngay.org=youporn.com zdfkultur.de=zdf.de zenebutik.tv=tv2play.hu
    zixun.hunantv.com=mgtv.com
    """.split()),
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


class HostPolicy:
    """Data-driven transfer and header policy for a destination host (frozen, zero dataclasses overhead)."""

    __slots__ = (
        "tier",
        "range_connections",
        "concurrent_fragments",
        "referer",
        "origin",
        "throttle_backoff_s",
        "stall_timeout_s",
    )

    def __init__(
        self,
        tier: str,
        range_connections: int = 4,
        concurrent_fragments: int = 6,
        referer: str | None = None,
        origin: str | None = None,
        throttle_backoff_s: float = 1.5,
        stall_timeout_s: float = 50.0,
    ) -> None:
        object.__setattr__(self, "tier", tier)
        object.__setattr__(self, "range_connections", range_connections)
        object.__setattr__(self, "concurrent_fragments", concurrent_fragments)
        object.__setattr__(self, "referer", referer)
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "throttle_backoff_s", throttle_backoff_s)
        object.__setattr__(self, "stall_timeout_s", stall_timeout_s)

    def _as_tuple(self) -> tuple[str, int, int, str | None, str | None, float, float]:
        return (
            self.tier,
            self.range_connections,
            self.concurrent_fragments,
            self.referer,
            self.origin,
            self.throttle_backoff_s,
            self.stall_timeout_s,
        )

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"cannot assign to field {name!r}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"cannot delete field {name!r}")

    def __eq__(self, other: object) -> bool:
        if other is self:
            return True
        if isinstance(other, HostPolicy):
            return self._as_tuple() == other._as_tuple()
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._as_tuple())

    def __repr__(self) -> str:
        return (
            f"HostPolicy(tier={self.tier!r}, range_connections={self.range_connections!r}, "
            f"concurrent_fragments={self.concurrent_fragments!r}, referer={self.referer!r}, "
            f"origin={self.origin!r}, throttle_backoff_s={self.throttle_backoff_s!r}, "
            f"stall_timeout_s={self.stall_timeout_s!r})"
        )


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
    # Wave 6 live-verified Referer/Origin-required hosts
    ("12milf.com", "tier2_tube", "https://www.12milf.com"),
    ("arabxn.com", "tier2_tube", "https://www.arabxn.com"),
    ("dirtydirtyangels.com", "tier2_tube", "https://www.dirtydirtyangels.com"),
    ("erogarga.com", "tier2_tube", "https://www.erogarga.com"),
    ("filmepornonline.org", "tier2_tube", "https://filmepornonline.org"),
    ("hentaied.com", "tier2_tube", "https://hentaied.com"),
    ("mixputaria.com", "tier2_tube", "https://www.mixputaria.com"),
    ("porndd.com", "tier2_tube", "https://porndd.com"),
    ("pornobrand.com", "tier2_tube", "https://pornobrand.com"),
    ("pornogemist.nl", "tier2_tube", "https://www.pornogemist.nl"),
    ("sexetag.com", "tier2_tube", "https://www.sexetag.com"),
    ("sexsaoy.com", "tier2_tube", "https://sexsaoy.com"),
    ("tubewolf.com", "tier2_tube", "https://www.tubewolf.com"),
    ("vrpornseek.com", "tier2_tube", "https://www.vrpornseek.com"),
    ("xcum.com", "tier2_tube", "https://xcum.com"),
    ("xtoks.com", "tier2_tube", "https://www.xtoks.com"),
    # Wave 7 live-verified Referer/Origin-required hosts
    ("18tubehd.com", "tier2_tube", "https://www.18tubehd.com"),
    ("allsex.xxx", "tier2_tube", "https://allsex.xxx"),
    ("amaporn.com", "tier2_tube", "https://www.amaporn.com"),
    ("amateur-pornos.me", "tier2_tube", "https://www.amateur-pornos.me"),
    ("asianstreetmeat.com", "tier2_tube", "https://asianstreetmeat.com"),
    ("best18porn.com", "tier2_tube", "https://www.best18porn.com"),
    ("boyvideotube.com", "tier2_tube", "https://boyvideotube.com"),
    ("bustygranny.org", "tier2_tube", "https://www.bustygranny.org"),
    ("crocotube.com", "tier2_tube", "https://crocotube.com"),
    ("cuckoldsporn.porn", "tier2_tube", "https://www.cuckoldsporn.porn"),
    ("cumcoming.com", "tier2_tube", "https://www.cumcoming.com"),
    ("daleporno.com", "tier2_tube", "https://daleporno.com"),
    ("desipapa.xxx", "tier2_tube", "https://www.desipapa.xxx"),
    ("doodhwali.xxx", "tier2_tube", "https://www.doodhwali.xxx"),
    ("fetishburg.com", "tier2_tube", "https://www.fetishburg.com"),
    ("gayboyshd.com", "tier2_tube", "https://www.gayboyshd.com"),
    ("grannydump.com", "tier2_tube", "https://grannydump.com"),
    ("grannymommy.com", "tier2_tube", "https://www.grannymommy.com"),
    ("grannysex.tube", "tier2_tube", "https://www.grannysex.tube"),
    ("gulfsexxx.com", "tier2_tube", "https://www.gulfsexxx.com"),
    ("hotcreampieporn.com", "tier2_tube", "https://www.hotcreampieporn.com"),
    ("indiansexsagar.com", "tier2_tube", "https://www.indiansexsagar.com"),
    ("indianxxxmovies.com", "tier2_tube", "https://www.indianxxxmovies.com"),
    ("javenspanish.com", "tier2_tube", "https://javenspanish.com"),
    ("lechetube.com", "tier2_tube", "https://lechetube.com"),
    ("matures.tube", "tier2_tube", "https://www.matures.tube"),
    ("porncnn.com", "tier2_tube", "https://playernc.com"),
    ("pornmedium.com", "tier2_tube", "https://pornmedium.com"),
    ("porno-allemand.com", "tier2_tube", "https://www.porno-allemand.com"),
    ("pornoperso.com", "tier2_tube", "https://pornoperso.com"),
    ("porntb.com", "tier2_tube", "https://www.porntb.com"),
    ("sexplex.com", "tier2_tube", "https://sexplex.com"),
    ("teenpornvideo.sex", "tier2_tube", "https://www.teenpornvideo.sex"),
    ("teenpornvideo.xxx", "tier2_tube", "https://www.teenpornvideo.xxx"),
    ("uporno.xxx", "tier2_tube", "https://www.uporno.xxx"),
    ("watcherotic.com", "tier2_tube", "https://watcherotic.com"),
    ("xhorno.com", "tier2_tube", "https://xhorno.com"),
    ("xxxculonas.com", "tier2_tube", "https://xxxculonas.com"),
    ("zedporn.com", "tier2_tube", "https://zedporn.com"),
    # Wave 9 live-verified Referer/Origin-required hosts (empirical With-vs-Without probe)
    ("blackgay.top", "tier2_tube", "https://blackgay.top"),
    ("daddies.top", "tier2_tube", "https://daddies.top"),
    ("milfclit.com", "tier2_tube", "https://milfclit.com"),
    ("milkgay.com", "tier3_kvs", "https://milkgay.com"),
    ("olderfinger.com", "tier2_tube", "https://www.olderfinger.com"),
    ("oldermommy.com", "tier2_tube", "https://oldermommy.com"),
    ("olderwanker.com", "tier2_tube", "https://www.olderwanker.com"),
    ("porn6.vip", "tier2_tube", "https://hot.porn6.vip"),
    ("pornaar.com", "tier2_tube", "https://pornaar.com"),
    ("pornclips.top", "tier2_tube", "https://pornclips.top"),
    ("porngosh.com", "tier2_tube", "https://porngosh.com"),
    ("porno-rus.com", "tier2_tube", "https://sex.porno-rus.com"),
    ("pornooblako.space", "tier2_tube", "https://vip.pornooblako.space"),
    ("pussiesgif.com", "tier3_kvs", "https://pussiesgif.com"),
    ("xmoviesforyou.top", "tier2_tube", "https://xmoviesforyou.top"),
    # Wave 10 live-verified Referer/Origin-required hosts (empirical With-vs-Without probe; all sustained rc=4)
    ("asiansgif.com", "tier3_kvs", "https://asiansgif.com"),
    ("doublegif.com", "tier3_kvs", "https://doublegif.com"),
    ("hentai.movie", "tier2_tube", "https://hentai.movie"),
    ("javcalientexhub.com", "tier3_kvs", "https://javcalientexhub.com"),
    ("latinagif.com", "tier3_kvs", "https://latinagif.com"),
    ("nenyda.com", "tier3_kvs", "https://nenyda.com"),
    ("nezyda.com", "tier3_kvs", "https://nezyda.com"),
    ("pornwitch.com", "tier2_tube", "https://pornwitch.com"),
    ("streetmeatasia.com", "tier2_tube", "https://streetmeatasia.com"),
    ("youxxxtube.de", "tier3_kvs", "https://youxxxtube.de"),
    # Wave 11 live-verified Referer/Origin-required hosts (explicit HTTP 403 w/o Referer; sustained rc=4)
    ("arabporn.fun", "tier3_kvs", "https://arabporn.fun"),
    ("asiantitsporno.com", "tier2_tube", "https://asiantitsporno.com"),
    ("europaplustv.com", "tier4_social", "https://europaplustv.com"),
    ("gifinterracial.com", "tier3_kvs", "https://gifinterracial.com"),
    ("graymedia.com", "tier4_social", "https://graymedia.com"),
    ("javhdz.tv", "tier2_tube", "https://javhdz.tv"),
    ("lavozdemaipu.cl", "tier4_social", "https://lavozdemaipu.cl"),
    ("omgjav.com", "tier2_tube", "https://omgjav.com"),
    ("pinayporn.xxx", "tier2_tube", "https://pinayporn.xxx"),
    ("sovsekretno.tv", "tier4_social", "https://sovsekretno.tv"),
    ("yiddish24.com", "tier4_social", "https://yiddish24.com"),
    ("youxxxtube.dk", "tier3_kvs", "https://youxxxtube.dk"),
    ("youxxxtube.es", "tier3_kvs", "https://youxxxtube.es"),
    ("youxxxtube.it", "tier3_kvs", "https://youxxxtube.it"),
    ("youxxxtube.nl", "tier3_kvs", "https://youxxxtube.nl"),
    ("youxxxtube.pl", "tier3_kvs", "https://youxxxtube.pl"),
    ("youxxxtube.se", "tier3_kvs", "https://youxxxtube.se"),
    ("zhizn.ru", "tier4_social", "https://zhizn.ru"),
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
    import hashlib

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
_TIER5_HLS_POLICY = HostPolicy(
    tier="tier5_filehost",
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
# Wave 8a & Wave 10 live-verified public Owncast and Brighteon HLS hosts capped safely at rc=2, cf=4.
for _t5_hls_dom in (*WAVE8A_OWNCAST_DOMAINS, *WAVE10_OWNCAST_DOMAINS, *WAVE11_OWNCAST_DOMAINS, "brighteon.com"):
    _POLICY_MAP[_t5_hls_dom] = _TIER5_HLS_POLICY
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
# Wave 6 live-verified no-Referer override (HTTP 403 with Referer, 206 without).
_POLICY_MAP["pornwereld.com"] = HostPolicy(tier="tier2_tube", range_connections=4, concurrent_fragments=6)
# Wave 6 live-verified HLS Referer-required hosts capped safely at rc=2, cf=4.
_POLICY_MAP["filmepornonline.org"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    referer="https://filmepornonline.org/",
    origin="https://filmepornonline.org",
    throttle_backoff_s=2.0,
)
_POLICY_MAP["pornobrand.com"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    referer="https://pornobrand.com/",
    origin="https://pornobrand.com",
    throttle_backoff_s=2.0,
)
# Wave 7 live-verified no-Referer overrides (HTTP 403 with Referer, 206 without).
_POLICY_MAP["pornditt.com"] = HostPolicy(tier="tier2_tube", range_connections=4, concurrent_fragments=6)
_POLICY_MAP["pvideo.cz"] = HostPolicy(tier="tier2_tube", range_connections=4, concurrent_fragments=6)
_POLICY_MAP["watch.porn"] = HostPolicy(tier="tier2_tube", range_connections=4, concurrent_fragments=6)
# Wave 7 live-verified HLS Referer-required hosts capped safely at rc=2, cf=4.
_POLICY_MAP["javenspanish.com"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    referer="https://javenspanish.com/",
    origin="https://javenspanish.com",
    throttle_backoff_s=2.0,
)
# Wave 7 live-verified rc=4 throttled hosts capped safely at rc=2, cf=4.
_POLICY_MAP["teenpornhottie.com"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    throttle_backoff_s=2.0,
)
# Wave 9 live-verified HLS Referer-required hosts capped safely at rc=2, cf=4.
_POLICY_MAP["xmoviesforyou.top"] = HostPolicy(
    tier="tier2_tube",
    range_connections=2,
    concurrent_fragments=4,
    referer="https://xmoviesforyou.top/",
    origin="https://xmoviesforyou.top",
    throttle_backoff_s=2.0,
)
# Wave 10 live-verified no-Referer HLS overrides (HTTP 200 without Referer vs 403 with; sustained rc=4).
_TIER2_NO_REF_POLICY = HostPolicy(tier="tier2_tube", range_connections=4, concurrent_fragments=4)
_POLICY_MAP["kosexy.com"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["milfxporn.net"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["sexybunny.cc"] = _TIER2_NO_REF_POLICY
# Wave 11 live-verified no-Referer overrides (HTTP 200/206 without Referer vs 403 with; sustained rc=4).
_POLICY_MAP["chinasexvideos.net"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["fuq.one"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["hotpussy.win"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["massageporn.top"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["pinaysex.net"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["xmilf.cc"] = _TIER2_NO_REF_POLICY
_POLICY_MAP["xv-sex.com"] = _TIER2_NO_REF_POLICY
_TIER4_NO_REF_POLICY = HostPolicy(tier="tier4_social", range_connections=4, concurrent_fragments=4)
_POLICY_MAP["acmilan.com"] = _TIER4_NO_REF_POLICY
_POLICY_MAP["gzt.com"] = _TIER4_NO_REF_POLICY
_POLICY_MAP["iltirreno.it"] = _TIER4_NO_REF_POLICY
_POLICY_MAP["yenisafak.com"] = _TIER4_NO_REF_POLICY
# Wave 11 empirical rc=2 overrides (HTTP 429 burst throttle on radiovision.net; partial HLS on sextavision.cl/sportsgridradio.com).
_TIER4_RC2_POLICY = HostPolicy(tier="tier4_social", range_connections=2, concurrent_fragments=4, throttle_backoff_s=2.0)
_POLICY_MAP["radiovision.net"] = _TIER4_RC2_POLICY
_POLICY_MAP["sextavision.cl"] = _TIER4_RC2_POLICY
_POLICY_MAP["sportsgridradio.com"] = _TIER4_RC2_POLICY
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

# Single-pass lookup table unifying _POLICY_MAP and _HOST_TIER_MAP (exact precedence preserved).
_POLICY_OR_TIER_MAP: dict[str, HostPolicy | str] = dict(_HOST_TIER_MAP)
for _h in _HOST_TIER_MAP:
    _dot = _h.find(".")
    while _dot != -1:
        _pol = _POLICY_MAP.get(_h[_dot + 1 :])
        if _pol is not None:
            _POLICY_OR_TIER_MAP[_h] = _pol
            break
        _dot = _h.find(".", _dot + 1)
_POLICY_OR_TIER_MAP.update(_POLICY_MAP)


def _fast_parse_origin_host(raw_url: str) -> tuple[str, str, str]:
    """Fast-path `(scheme, netloc, host)` extraction for simple HTTP(S) URLs, falling back to `urlsplit`."""
    s = raw_url if isinstance(raw_url, str) else str(raw_url or "")
    if not s:
        return "", "", ""
    if s[0].isspace() or s[-1].isspace():
        s = s.strip()
        if not s:
            return "", "", ""
    if s.startswith("https://"):
        scheme = "https"
        rest = s[8:]
    elif s.startswith("http://"):
        scheme = "http"
        rest = s[7:]
    else:
        parsed = urlsplit(s)
        return (parsed.scheme or "https").lower(), parsed.netloc, _strip_host(parsed.hostname or "")
    end = rest.find("/")
    if end == -1:
        end = len(rest)
    qpos = rest.find("?", 0, end)
    if qpos != -1:
        end = qpos
    hpos = rest.find("#", 0, end)
    if hpos != -1:
        end = hpos
    netloc = rest[:end]
    if netloc and "@" not in netloc and "[" not in netloc and "\\" not in netloc:
        colon = netloc.find(":")
        host_raw = netloc[:colon] if colon != -1 else netloc
        host = host_raw.lower()
        if host.endswith("."):
            host = host.rstrip(".")
        return scheme, netloc, host
    parsed = urlsplit(s)
    return (parsed.scheme or "https").lower(), parsed.netloc, _strip_host(parsed.hostname or "")


def get_host_policy(raw_url: str) -> HostPolicy:
    """Return adaptive concurrency, stall watchdog, and header policy for `raw_url` in O(labels)."""
    scheme, netloc, host = _fast_parse_origin_host(raw_url)
    if not host:
        return _UNKNOWN_DEFAULT_POLICY

    # Bunkr CDN mirrors throttle hard at >2 parallel ranged streams.
    if (
        "bunkr" in host
        and (host.endswith(_BUNKR_CDN_SUFFIXES) or (host.startswith("dl.bunkr") and _BUNKR_DL_HOST_RE.match(host) is not None))
        or host == "cdn.cr"
        or host.endswith(".cdn.cr")
        or host.endswith(".scdn.st")
    ):
        return _BUNKR_POLICY

    entry = _POLICY_OR_TIER_MAP.get(host)
    if entry is None:
        dot = host.find(".")
        while dot != -1:
            entry = _POLICY_OR_TIER_MAP.get(host[dot + 1 :])
            if entry is not None:
                break
            dot = host.find(".", dot + 1)
    if entry is None:
        return _UNKNOWN_DEFAULT_POLICY
    if isinstance(entry, HostPolicy):
        return entry
    if entry == "tier1_tube":
        return _TIER1_DEFAULT_POLICY
    if entry == "tier4_social":
        return _TIER4_DEFAULT_POLICY
    if entry == "tier5_filehost":
        return _TIER5_DEFAULT_POLICY
    if entry == "filester":
        origin = f"https://{host}" if host in FILESTER_DOMAINS_SET else "https://filester.si"
        return HostPolicy(
            tier="tier5_filester",
            range_connections=4,
            concurrent_fragments=4,
            referer=f"{origin}/",
            origin=origin,
        )
    base_origin = f"{scheme}://{netloc}" if netloc else None
    if entry == "tier2_tube":
        return HostPolicy(
            tier="tier2_tube",
            range_connections=4,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else None,
        )
    if entry == "tier3_kvs":
        return HostPolicy(
            tier="tier3_kvs",
            range_connections=4,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else None,
            origin=base_origin,
        )
    if entry == "fullporn":
        origin = base_origin or "https://www.fullporn.to"
        return HostPolicy(tier="tier2_tube", range_connections=8, concurrent_fragments=6, referer=f"{origin}/", origin=origin)
    if entry == "tubedupe":
        origin = base_origin or "https://tubedupe.com"
        return HostPolicy(tier="tier3_kvs", range_connections=8, concurrent_fragments=6, referer=f"{origin}/", origin=origin)
    if entry == "josporn":
        origin = base_origin or "https://josporn.net"
        return HostPolicy(tier="tier3_kvs", range_connections=6, concurrent_fragments=6, referer=f"{origin}/", origin=origin)
    return HostPolicy(tier=entry, range_connections=4, concurrent_fragments=6)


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
        tok in stripped
        for tok in (
            b'"error"',
            b'"status":"error',
            b'"status": "error',
            b'"status":"fail',
            b'"status": "fail',
            b'"status":40',
            b'"status": 40',
            b'"status":50',
            b'"status": 50',
            b'"code":"error',
            b'"code": "error',
            b'"detail":',
            b'"message"',
        )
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

_YTDLP_PREFIX_RE = re.compile(
    r"^\s*(?:error:\s*)?\[([a-z0-9:._-]{1,48})\]\s+"
    r"(?:(?!(?:http|https|error|warning|unauthorized|forbidden|expired|timeout|captcha|"
    r"cloudflare|ssl|tls|drm|paywall|dns|session_expired)\s*:)[^\s:]{1,120}:\s+)?",
    re.IGNORECASE,
)
_HTTP_401_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s*(?:error\s*)?|status\s*[:=]?\s*|code\s*[:=]?\s*|error\s*[:=]?\s*)401\b(?!\s*/\s*\d+\s*bytes?)",
    re.IGNORECASE,
)
_HTTP_403_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s*(?:error\s*)?|status\s*[:=]?\s*|code\s*[:=]?\s*|error\s*[:=]?\s*)403\b(?!\s*/\s*\d+\s*bytes?)",
    re.IGNORECASE,
)
_HTTP_404_410_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s*(?:error\s*)?|status\s*[:=]?\s*)(404|410)\b(?!\s*/\s*(?:\d+\s*bytes?|410\b))",
    re.IGNORECASE,
)
_HEDGED_LOGIN_HINT_RE = re.compile(
    r"\b(?:may|might|could)\s+(?:be\s+\w+\s+(?:or\s+)?)?require\s+(?:an?\s+)?(?:login|log\s*in|account|cookie|cookies|sign[- ]?in)\b",
    re.IGNORECASE,
)
_BOT_CHECK_RE = re.compile(
    r"(?:confirm\s+you(?:'|\u2019|re|\s+are)\s+not\s+a\s+bot"
    r"|not\s+a\s+bot\b"
    r"|verify\s+you\s+are\s+human"
    r"|human\s+verification"
    r"|anti[- ]bot\s+(?:check|challenge|wall))",
    re.IGNORECASE,
)
_SESSION_EXPIRED_RE = re.compile(
    r"\b(?:your\s+)?(?:auth(?:orized|entication)?\s+|access\s+|session\s+|bearer\s+|oauth\s+|"
    r"csrf\s+|xsrf\s+|login\s+|cookie(?:s)?\s+)?(?:session|token|cookie(?:s)?|login|auth(?:orization)?)"
    r"\s+(?:has\s+|have\s+|is\s+)?expired\b"
    r"|\bexpired\s+(?:auth(?:orization|entication)?|access|session|bearer|oauth|csrf|xsrf|login)\s+token\b"
    r"|\bsession_expired\b"
    r"|\bplease\s+(?:log\s*in|sign\s*in)\s+again\b"
    r"|\bre-authenticate\b",
    re.IGNORECASE,
)
# Distinguish bare "token expired" (ambiguous between auth session vs CDN signed URL)
# from explicit signed-URL expiry markers and explicit auth/session expiry markers.
_AUTH_SESSION_EXPIRED_RE = re.compile(
    r"\b(?:your\s+)?(?:auth(?:orized|entication)?\s+|access\s+|session\s+|bearer\s+|oauth\s+|"
    r"csrf\s+|xsrf\s+|login\s+)?(?:session|cookie(?:s)?|login|auth(?:orization)?)"
    r"\s+(?:has\s+|have\s+|is\s+)?expired\b"
    r"|\b(?:auth(?:orization|entication)?|access|session|bearer|oauth|csrf|xsrf|login)\s+token"
    r"\s+(?:has\s+|is\s+)?expired\b"
    r"|\bexpired\s+(?:auth(?:orization|entication)?|access|session|bearer|oauth|csrf|xsrf|login)\s+token\b"
    r"|\bsession_expired\b"
    r"|\bplease\s+(?:log\s*in|sign\s*in)\s+again\b"
    r"|\bre-authenticate\b",
    re.IGNORECASE,
)
_EXPIRED_SIGNED_QUALIFIERS = (
    "signature expired",
    "expired signature",
    "signature has expired",
    "url expired",
    "url has expired",
    "link expired",
    "link has expired",
    "request has expired",
    "presigned url expired",
    "x-amz-expires",
)
_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-mitigated",
    "cloudflare",
    "js challenge",
    "javascript challenge",
    "turnstile",
    "captcha",
    "ddos-guard",
    "ddg-challenge",
    "verify you are human",
    "cdn-challenge",
    "bunnyshield",
    "shield-challenge",
    "establishing a secure connection",
)
_PAYWALL_MARKERS = (
    "requires a subscription",
    "subscription required",
    "available to subscribers",
    "subscriber-only",
    "subscribers only",
)
_AGE_MARKERS = (
    "age-restricted",
    "confirm your age",
    "age verification required",
    "age-verification restriction",
)
_AMBIGUOUS_MISSING_OR_EXPIRED_RE = re.compile(
    r"\b(?:not\s+found|expired|removed|deleted|gone|does\s+not\s+exist)\b",
    re.IGNORECASE,
)
_EXPLICIT_LOGIN_MARKERS = (
    "sign in to view",
    "sign in to watch",
    "sign in with cookies",
    "sign in required",
    "please sign in",
    "sign in",
    "login required",
    "please log in",
    "log in to view",
    "log in to watch",
    "log in required",
    "login",
    "log in",
    "only available for registered users",
    "registered users only",
    "cookie required",
    "cookies required",
    "cookies are needed",
    "cookie, login, or password required",
    "private video",
    "content is private",
    "password-protected",
    "password required",
    "account required",
    "members only",
    "members-only",
)


def extract_ytdlp_extractor_id(text: str) -> str:
    """Return a sanitized low-cardinality yt-dlp extractor identifier from `[extractor] id:` text."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    match = _YTDLP_PREFIX_RE.match(raw)
    if not match:
        return ""
    ident = match.group(1).strip().lower()
    if not ident or "://" in ident or len(ident) > 48:
        return ""
    return ident


def _strip_ytdlp_prefix_and_urls(text: str) -> str:
    """Strip yt-dlp `[extractor] <video_id>:` prefix and URLs so titles/IDs cannot trigger auth rules."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = _YTDLP_PREFIX_RE.sub("", cleaned, count=1)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    return cleaned.lower()


def _result(category: str, summary: str, evidence_code: str) -> dict[str, str]:
    return {"category": category, "summary": summary, "evidence_code": evidence_code}


_RESOLVE_EVIDENCE_HINT_MAP: dict[str, tuple[str, str]] = {
    "age_verification_redirect": (
        "age_verification_required",
        "Age-verification restriction — use the source's permitted download or export.",
    ),
    "geo_blocked_redirect": (
        "geo_blocked",
        "Geo-blocked — this video is unavailable from the server's region.",
    ),
    "login_redirect": (
        "cookie_required",
        "Cookie, login, or password required — only public non-paywalled videos are supported.",
    ),
    "bot_challenge_redirect": (
        "js_wall",
        "Protected by a JavaScript/anti-bot challenge (public non-JS links only).",
    ),
    "json_layout_changed": (
        "extractor_no_formats",
        "No playable video formats were found on this page (metadata/JSON layout changed).",
    ),
    "extractor_no_formats": (
        "extractor_no_formats",
        "No playable video formats were found on this page (removed media or site layout change).",
    ),
    "source_removed_notice": (
        "failed",
        "Source displayed a video removal or unavailable notice (HTTP status unconfirmed) — review safely.",
    ),
    "redirect_same_site_home": ("failed", "Source redirected to its homepage, not the requested video."),
    "redirect_missing_video_id": ("failed", "Source redirected to a video route without the requested identifier."),
    "redirect_wrong_video_identity": ("failed", "Source redirected to a different video identifier."),
    "redirect_foreign_origin": ("failed", "Source redirected outside its expected origin; review safely."),
    "redirect_unqualified_target": ("failed", "Source redirect target was missing or unqualified; review safely."),
    "redirect_noncanonical_route": ("failed", "Source redirected to an unrecognized same-site route; review safely."),
    "metadata_identity_mismatch": ("failed", "Source metadata does not identify the requested video; review safely."),
    "redirect_missing_target": (
        "failed",
        "Source redirected away from the video page without playable metadata (HTTP status unconfirmed) — review safely.",
    ),
    "metadata_missing": (
        "failed",
        "Expected video metadata was missing from the source page (HTTP status unconfirmed) — review safely.",
    ),
}


def classify_media_error(
    message: str = "",
    detail: str = "",
    code: str = "",
    *,
    http_status: int | None = None,
    evidence_hint: str = "",
) -> dict[str, str]:
    """Map raw extractor/HTTP errors to clean actionable categories for Dashboard & Telegram.

    Only confirmed HTTP 404/410 status (or explicit S3 NoSuchKey) may produce `expired_or_404`.
    Ambiguous wording or missing status remains recoverable (`failed` / `UNCLASSIFIED`) or routes
    to its specific non-terminal category (`signed_url_expired`, `session_expired`,
    `extractor_no_formats`, `js_wall`, etc.).
    """
    msg_clean = _strip_ytdlp_prefix_and_urls(message)
    det_clean = _strip_ytdlp_prefix_and_urls(detail)
    code_clean = str(code or "").strip().lower()
    hint_clean = str(evidence_hint or "").strip().lower()
    low = f"{code_clean} {msg_clean} {det_clean}".strip()
    status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None

    if code_clean == "auth" or "ssrf" in low or "destination blocked" in low or "private, loopback" in low:
        return _result(
            "ssrf_blocked",
            "Blocked by SSRF safety guard (private or invalid destination).",
            "ssrf_blocked",
        )
    if (
        code_clean == "disk"
        or "disk space" in low
        or "disk headroom" in low
        or "no space left" in low
        or "disk quota" in low
        or "filesystem quota" in low
        or "storage quota" in low
        or "edquot" in low
    ):
        return _result(
            "disk_space",
            "Insufficient disk space available for this download.",
            "disk_space",
        )
    if code_clean == "live" or "live stream" in low:
        return _result(
            "live_stream",
            "Live streams are not supported.",
            "live_stream",
        )
    if code_clean == "height" or "intake limits" in low or "height cap" in low:
        return _result(
            "height_cap",
            "Video resolution exceeds the requested quality cap.",
            "height_cap",
        )
    if any(
        k in low
        for k in (
            "invalid url",
            "malformed url",
            "missing scheme",
            "url has no host",
            "not a valid url",
        )
    ):
        return _result(
            "malformed_url",
            "Malformed or invalid URL — check the link syntax.",
            "malformed_url",
        )
    if any(
        k in low
        for k in (
            "download truncated",
            "http download truncated",
            "incomplete read",
            "moov atom not found",
            "invalid data found when processing input",
            "corrupt media",
            "corrupt file",
        )
    ):
        return _result(
            "corrupt_media",
            "Downloaded media was truncated or corrupt.",
            "corrupt_media",
        )
    if any(
        k in low
        for k in (
            "drm protected",
            "drm-protected",
            "widevine",
            "playready",
            "fairplay",
            "this video is drm",
            "content is drm",
        )
    ) or re.search(r"\bdrm\b", low):
        return _result(
            "drm_protected",
            "DRM-protected media cannot be downloaded or bypassed.",
            "drm_protected",
        )
    if any(
        k in low
        for k in (
            "failed to load cookies",
            "invalid cookies file",
            "cookies file unreadable",
            "cookies database",
            "cookie file error",
            "netscape http cookie file",
            "could not find chrome cookies",
            "could not copy chrome cookie",
        )
    ):
        return _result(
            "cookie_config_error",
            "Local cookie configuration is unreadable or invalid (not a website login prompt).",
            "cookie_config_error",
        )
    if status is None and hint_clean in _RESOLVE_EVIDENCE_HINT_MAP:
        hint_cat, hint_summary = _RESOLVE_EVIDENCE_HINT_MAP[hint_clean]
        return _result(hint_cat, hint_summary, hint_clean)
    geo = re.search(
        r"\b(?:geo[- ]?(?:blocked|restricted|restriction)|"
        r"(?:unavailable|not available|blocked) in (?:your|this) (?:country|region)|"
        r"country block(?:ed|ing)?)\b",
        low,
    )
    if geo:
        return _result(
            "geo_blocked",
            "Geo-blocked — this video is unavailable from the server's region.",
            "geo_blocked",
        )
    if any(
        k in low
        for k in (
            "certificate verify",
            "sslerror",
            "tls handshake",
            "x509",
            "certificate has expired",
            "certificate expired",
            "cert expired",
            "self signed certificate",
        )
    ):
        return _result(
            "tls_error",
            "TLS/SSL certificate verification failed for this host.",
            "tls_error",
        )

    # 1. Explicit structured HTTP status takes priority over generic substring heuristics.
    if status in (429, 503):
        return _result(
            "rate_limited",
            "Rate-limited or quota exceeded by host — retry shortly.",
            f"http_{status}",
        )
    if status == 404:
        return _result(
            "expired_or_404",
            "Source returned HTTP 404 (not found).",
            "http_404",
        )
    if status == 410:
        return _result(
            "expired_or_404",
            "Source returned HTTP 410 (gone).",
            "http_410",
        )
    if status == 401:
        if _AUTH_SESSION_EXPIRED_RE.search(low) or _SESSION_EXPIRED_RE.search(low):
            return _result(
                "session_expired",
                "Session expired (HTTP 401) — renew the authorized session or provide a public link.",
                "http_401_session_expired",
            )
        return _result(
            "auth_required",
            "Authentication required (HTTP 401) — valid credentials or a public link are required.",
            "http_401",
        )
    if status == 403:
        if hint_clean == "http_403_challenge" or any(k in low for k in _CHALLENGE_MARKERS) or _BOT_CHECK_RE.search(low):
            return _result(
                "js_wall",
                "Protected by a JavaScript/anti-bot challenge (public non-JS links only).",
                "http_403_challenge",
            )
        if re.search(r"(?<!non-)\bpaywall(?:ed)?\b", low) or any(k in low for k in _PAYWALL_MARKERS):
            return _result(
                "paywall",
                "Paywall restriction — use the source's permitted download or export.",
                "http_403_paywall",
            )
        if any(k in low for k in _AGE_MARKERS):
            return _result(
                "age_verification_required",
                "Age-verification restriction — use the source's permitted download or export.",
                "http_403_age_verification",
            )
        if hint_clean == "http_403_session_expired" or _AUTH_SESSION_EXPIRED_RE.search(low):
            return _result(
                "session_expired",
                "Session or auth token expired (HTTP 403) — renew the authorized session or provide a public link.",
                "http_403_session_expired",
            )
        if hint_clean == "http_403_nosuchkey" or "nosuchkey" in low:
            return _result(
                "expired_or_404",
                "Object key missing (HTTP 403 NoSuchKey) — verify the source link.",
                "http_403_nosuchkey",
            )
        if hint_clean == "http_403_signed_url_expired" or any(k in low for k in _EXPIRED_SIGNED_QUALIFIERS):
            return _result(
                "signed_url_expired",
                "Signed media URL expired (HTTP 403) — refresh the link or re-extract.",
                "http_403_signed_url_expired",
            )
        return _result(
            "forbidden",
            "Access forbidden (HTTP 403) — blocked by host anti-bot or datacenter IP policy.",
            "http_403",
        )
    if status is not None and 500 <= status <= 599:
        return _result(
            "upstream_5xx",
            f"Upstream server error (HTTP {status}) — retry shortly.",
            f"http_{status}",
        )

    # 2. Textual rules when no structured HTTP status was captured (never guess http_status).
    if any(
        k in low
        for k in (
            "too many requests",
            "rate limit",
            "rate-limited",
            "quota exceeded",
            "bandwidth limit",
            "service unavailable",
        )
    ) or re.search(
        r"\b(?:http(?:/\d(?:\.\d)?)?\s*(?:error\s*)?|status\s*[:=]?\s*|error\s*)(?:429|503)\b",
        low,
    ):
        return _result(
            "rate_limited",
            "Rate-limited or quota exceeded by host — retry shortly.",
            "rate_limit_text",
        )
    if any(k in low for k in _CHALLENGE_MARKERS) or _BOT_CHECK_RE.search(low):
        return _result(
            "js_wall",
            "Protected by a JavaScript/anti-bot challenge (public non-JS links only).",
            "bot_challenge_text",
        )
    # Distinguish access restrictions from ordinary account authentication.
    # The legacy canonical cookie message contains "non-paywalled" and is not
    # itself evidence of a paywall.
    if re.search(r"(?<!non-)\bpaywall(?:ed)?\b", low) or any(k in low for k in _PAYWALL_MARKERS):
        return _result(
            "paywall",
            "Paywall restriction — use the source's permitted download or export.",
            "paywall_text",
        )
    if any(k in low for k in _AGE_MARKERS):
        return _result(
            "age_verification_required",
            "Age-verification restriction — use the source's permitted download or export.",
            "age_verification_text",
        )
    if _AUTH_SESSION_EXPIRED_RE.search(low):
        return _result(
            "session_expired",
            "Session or auth token expired — renew the authorized session or provide a public link.",
            "session_expired_text",
        )
    # Require explicit HTTP status context (never bare "404"/"410" or generic words like "not found"/"expired").
    http_gone_match = _HTTP_404_410_RE.search(low)
    if http_gone_match:
        matched_code = http_gone_match.group(1)
        return _result(
            "expired_or_404",
            f"Source reported HTTP {matched_code} ({'not found' if matched_code == '404' else 'gone'}).",
            f"http_{matched_code}_text",
        )
    if code_clean == "unsupported" or "unsupported url" in low or "player unsupported" in low:
        return _result(
            "unsupported",
            "Unsupported URL or no playable extractor matched.",
            "unsupported_extractor",
        )
    if any(
        k in low
        for k in (
            "no video formats found",
            "no formats found",
            "no metadata found",
            "metadata not found",
            "requested format not found",
            "requested format is not available",
            "format not found",
            "unable to extract flashvars",
            "unable to extract video",
            "unable to extract metadata",
            "failed to parse json",
            "jsondecodeerror",
        )
    ):
        return _result(
            "extractor_no_formats",
            "No playable video formats were found on this page (removed media or site layout change).",
            "extractor_no_formats",
        )
    has_hedged_hint = bool(_HEDGED_LOGIN_HINT_RE.search(low))
    if not has_hedged_hint and (
        any(k in low for k in _EXPLICIT_LOGIN_MARKERS)
        or (
            "use --cookies" in low
            and "report this issue" not in low
            and "unable to extract" not in low
        )
    ):
        return _result(
            "cookie_required",
            "Cookie, login, or password required — only public non-paywalled videos are supported.",
            "login_explicit",
        )
    if _HTTP_401_RE.search(low) or "unauthorized" in low:
        return _result(
            "auth_required",
            "Authentication required (HTTP 401) — valid credentials or a public link are required.",
            "http_401_text",
        )
    if _HTTP_403_RE.search(low) or "forbidden" in low:
        if "nosuchkey" in low:
            return _result(
                "expired_or_404",
                "Object key missing (HTTP 403 NoSuchKey) — verify the source link.",
                "http_403_nosuchkey_text",
            )
        if any(k in low for k in _EXPIRED_SIGNED_QUALIFIERS):
            return _result(
                "signed_url_expired",
                "Signed media URL expired (HTTP 403) — refresh the link or re-extract.",
                "http_403_signed_url_expired_text",
            )
        return _result(
            "forbidden",
            "Access forbidden (HTTP 403) — blocked by host anti-bot or datacenter IP policy.",
            "http_403_text",
        )
    if "certificate" in low or "sslerror" in low or re.search(r"\b(?:tls|ssl)\b", low):
        return _result(
            "tls_error",
            "TLS/SSL certificate verification failed for this host.",
            "tls_error",
        )
    if (
        any(
            k in low
            for k in (
                "not a video",
                "does not contain a video",
                "html/challenge page",
                "html page",
                "text/html",
                "json/text error",
                "challenge page",
                "no video files found",
                "no playable",
                "non-video",
                "preview/trailer",
                "teaser-only",
            )
        )
        or re.search(r"\bhtml\b", low)
    ):
        return _result(
            "non_video",
            "URL did not return a playable public video file.",
            "non_video_payload",
        )
    if any(k in low for k in ("stalled", "timed out", "timeout")):
        return _result(
            "timeout",
            "Download timed out or connection stalled.",
            "timeout_text",
        )
    if any(k in low for k in _EXPIRED_SIGNED_QUALIFIERS):
        return _result(
            "signed_url_expired",
            "Signed media URL expired — refresh the link or re-extract.",
            "signed_url_expired_text",
        )
    if (
        "filenotfounderror" not in low
        and "hostname not found" not in low
        and "name or service not known" not in low
        and _AMBIGUOUS_MISSING_OR_EXPIRED_RE.search(low)
    ):
        return _result(
            "failed",
            "Unclassified download failure (HTTP status unconfirmed) — review or retry safely.",
            "ambiguous_missing_or_expired_text",
        )
    clean_fallback = " ".join(str(message or detail or "Media fetch failed").split())[:220]
    return _result("failed", clean_fallback, "unclassified")
