"""German towns for the lists of places of Workday employers (28 December 2026).

Some employers list single places in their Workday filter and no country, and some of them
bare towns ("Penzberg", "Grenzach", "Buechen - TUC"). The place lists of filters.py hold the
larger towns; these are the others that had a tech ad in the open job index on 28 December
2026 and stood in no ad of another country, and the German sites of the employers read here.
Towns that are also places elsewhere (Nassau, Baden, Rheinfelden) and plain words are left out.
Read only by scrapers._wd_in_germany: no filter judges an ad by this list.
"""

import re

_NAMES = """
    abstatt, adlershof, aeussere_neustadt, affalterbach, aichach, albstadt, allendorf, alpirsbach, altbach,
    altenstadt, altenstadt_an_der_waldnaab, altoetting, alzenau, amerang, amtzell, annaberg-buchholz, apolda,
    aresing, arnstadt, arnstorf, asbach-baeumenheim, aschau_am_inn, aurich, babenhausen, bad_aibling,
    bad_arolsen, bad_berka, bad_brueckenau, bad_camberg, bad_duerkheim, bad_ems, bad_endorf, bad_gandersheim,
    bad_hoenningen, bad_iburg, bad_langensalza, bad_liebenwerda, bad_mergentheim, bad_neustadt_an_der_saale,
    bad_oldesloe, bad_orb, bad_reichenhall, bad_saulgau, bad_schwartau, bad_sobernheim, bad_waldsee,
    bad_wimpfen, bad_windsheim, bad_woerishofen, bad_zwischenahn, bahlingen_a.k., baiersdorf, balingen,
    bargteheide, barleben, barsinghausen, baumholder, bellheim, berchtesgaden, bergkirchen, besigheim, betzdorf,
    bexbach, biblis, biesenthal, bietigheim-bissingen, bissingen, bitburg, bitterfeld-wolfen,
    blankenfelde-mahlow, boehnhusen, boennigheim, boxberg, brake, bramsche, bredstedt, brehna, breidenbach,
    breisach_am_rhein, breklum, bretten, bretzfeld, bruckberg, bruckmuehl, bubenreuth,
    buchholz_in_der_nordheide, buchloe, buechen, bueckeburg, buedelsdorf, buetzow, burbach, burgheim,
    burgkirchen_an_der_alz, burgkunstadt, butzbach, daaden, dahlewitz, dahn, daun, denkingen, denklingen,
    denzlingen, dernbach, diepholz, dietmannsried, dietzenbach, dillenburg, dillingen, dillingen_an_der_donau,
    dinkelscherben, drakenburg, duderstadt, duengenheim, dummerstorf, durlangen, ebensfeld, eberbach,
    eberhardzell, ebersbach_an_der_fils, ebersberg, edemissen, edenkoben, edewecht, egelsbach, eggenfelden,
    eggenstein-leopoldshafen, eggolsheim, ehningen, eichenzell, eichstaett, eichstetten, eilbek, eimeldingen,
    einbeck, eisleben_lutherstadt, eislingen, ellerau, elsdorf, elsterwerda, elstra, eltville, elzach, emmerich,
    emsbueren, emskirchen, engelsberg, eppelheim, erbach, erkenbrechtsweiler, erkheim, erlenbach_am_main,
    essenbach, essingen, estorf, eurasburg, eutin, feucht, feuchtwangen, finkenwerder, flammersfeld, flintbek,
    foehren, forchheim, freilassing, freital, freudenberg, fridingen_an_der_donau, fridolfing, friedewald,
    friedrichsdorf, friedrichshain, friedrichstadt, fuessen, gaimersheim, ganderkesee, gardelegen, garrel,
    gauting, geesthacht, geisenfeld, geisingen, geislingen_an_der_steige, gemmingen, georgsmarienhuette,
    germersheim, gernsbach, gerolstein, gersthofen, giebelstadt, giengen_an_der_brenz, gifhorn, glauchau,
    glinde, gmund_am_tegernsee, gochsheim, gomaringen, gosheim, goslar, grafenau, grafenhausen, grafenwoehr,
    greding, greiz, grenzach, grenzach-wyhlen, griesheim, grimmen, groebenzell, gross_oesingen, gross_rheide,
    gross-gerau, grossbeeren, grosspostwitz, grossroehrsdorf, grosswallstadt, gruenkraut, gruenstadt, guben,
    gueglingen, guenzburg, gundelfingen, gundremmingen, gunzenhausen, gutach_im_breisgau, guxhagen, hagenbach,
    haiger, haigerloch, halblech, hallstadt, halsbruecke, hameln, hammelburg, hansestadt_salzwedel, harburg,
    hardegsen, hardt, harrislee, hasbergen, hasselfelde, hassfurt, hawangen, hechingen, heilbad_heiligenstadt,
    heimenkirch, hengersberg, hennigsdorf, herborn, herbrechtingen, herdorf, hermsdorf, heroldsberg, herrenberg,
    herrieden, hersbruck, herxheim, herzberg, herzlake, hessisch_oldendorf, hettingen, heubach, hillesheim,
    hilter, hirschberg_an_der_bergstrasse, hochheim_am_main, hockenheim, hoechberg, hoepfingen, holzgerlingen,
    holzkirchen, holzminden, homburg, hornberg, horneburg, hoyerswerda, hude, hungen, ilsfeld, immenhausen,
    immenstaad, immenstaad_am_bodensee, immenstadt_im_allgaeu, ingelfingen, iphofen, itzehoe, jesewitz,
    jesteburg, jungingen, kaltenkirchen, kamenz, kandel, karlsdorf-neuthard, karsdorf, kasendorf, kaufering,
    kehl, kelberg, kemnath, ketsch, kirchardt, kirchdorf, kirchentellinsfurt, kirchseeon, kitzingen, kleefeld,
    klein_berssen, klein-winternheim, kleinostheim, klosterlechfeld, koengen, koesching, korbach, korntal,
    kraichtal, kreuzwertheim, kriftel, krumbach, kuchen, kuernach, kulmbach, kusterdingen, laatzen, langen,
    langenhagen, langenlonsheim, langenselbold, langula, lauchheim, lauenau, lauingen, leer, lehrte,
    leinefelde-worbis, leinfelden-echterdingen, leipheim, lichtenberg, lichtenfels, linkenheim-hochstetten,
    loebau, loeffingen, loeningen, lohr_a.main, lohr_am_main, lollar, lorsch, lossburg, lotte, lubnjow,
    ludwigsfelde, ludwigslust, luetjensee, magstadt, mainburg, malsch, markdorf, markgroeningen, markkleeberg,
    markt_einersheim, markt_schwaben, marktheidenfeld, marktl, marktoberdorf, marktredwitz, marktschorgast,
    maroldsweisach, meckenbeuren, meerane, meiningen, meisenheim, melsdorf, mendig, mengen, meppen, merklingen,
    mertingen, merzig, mettlach, michelbach_an_der_bilz, michelstadt, miesbach, miltenberg, mindelheim,
    mistelgau, mittelbiberach, mittweida, moeglingen, moehrendorf, moensheim, moerlenbach, molfsee, mommenheim,
    montabaur, moosach, moosburg, moringen, moritzburg, mosbach, muehldorf, muehlheim_an_der_donau,
    muenchenbernsdorf, muenchsmuenster, muggensturm, mulfingen, nauen, naunhof, neckarbischofsheim,
    neckartenzlingen, neuburg_an_der_donau, neuenburg_am_rhein, neuenstadt_am_kocher, neuenstein, neuffen,
    neukirch, neunburg_vorm_wald, neunkirchen, neustadt_an_der_waldnaab, neustrelitz, neutraubling, nidda,
    nieder-olm, niederahr, niederaula, niederlauer, niedernhall, niederrad, niederzissen, nienburg, northeim,
    oberaudorf, oberding, obernburg_am_main, oberrot, oberschneiding, oberstdorf, obertshausen, ochsenfurt,
    ochsenhausen, oederan, oehringen, oelsnitz, oestringen, oftersheim, ohlstadt, olbernhau, oppenau,
    oppenweiler, ostrhauderfehn, ottendorf-okrilla, ottobeuren, ottweiler, pappenheim, parkstein, peiting,
    penzberg, pfaffenhofen_an_der_ilm, pfalzgrafenweiler, pfarrkirchen, pfreimd, pfronten, pfullendorf,
    pfungstadt, philippsthal, pilsting, pirk, plattling, pliezhausen, plochingen, poessneck,
    posseck_bei_oelsnitz, preetz, prenzlau, prien_am_chiemsee, pritzwalk, pruem, puergen, puettlingen,
    quakenbrueck, quedlinburg, quickborn, quierschied, radeberg, ramstein, rangendingen, ransbach-baumbach,
    rastede, rathenow, raubling, regen, regenstauf, rehau, reinbek, reinfeld, reinheim, rellingen, renchen,
    rendsburg, rengsdorf, rheinboellen, rheinbreitbach, rheinstetten, riedenburg, riederich, riedlingen, riesa,
    rimpar, ritterhude, rodgau, roding, roellbach, roetgen, roetha, roethenbach_an_der_pegnitz,
    rosbach_vor_der_hoehe, rotenburg, roth, rothenburg_ob_der_tauber, rottenburg, rottendorf,
    ruedesheim_am_rhein, ruhpolding, ruhstorf, rutesheim, saalfeld, saarwellingen, salzbergen, sankt_ingbert,
    sankt_leon-rot, sankt_peter-ording, sankt_wendel, sarstedt, sasbach, satteldorf, schacht-audorf, schenefeld,
    schifferstadt, schiltach, schkopau, schliersee, schmoelln, schnelldorf, schoemberg, schoenaich, schoenbach,
    schoenberg, schoeneck, schoenefeld, schoenkirchen, schopfheim, schortens, schrobenhausen, schwaig,
    schwaigern, schwaikheim, schwalbach_am_taunus, schwanau, schwarzenberg, schwarzheide, schwieberdingen,
    seeon-seebruck, seevetal, selb, selbitz, sembach, senden, sendenhorst, senftenberg, sennfeld, sexau,
    siegelsbach, sierksdorf, sigmaringen, simmern, sinsheim, soemmerda, sohland, sondershausen, sonnefeld,
    sontra, spaichingen, spandau, spelle, sprendlingen, springe, st._georgen_im_schwarzwald, st._leon-rot,
    stadtallendorf, stadthagen, stadtlohn, stadtroda, stammham, steinau_an_der_strasse, stephanskirchen,
    sternenfels, steyerberg, stockelsdorf, stockstadt_am_main, stollberg, stuhr, stutensee, sulingen,
    sulzbach-rosenberg, syke, tacherting, tauberbischofsheim, taucha, tegernsee, teningen, teunz, thalfang,
    thiendorf, thurnau, tiergarten, timmendorfer_strand, titisee-neustadt, traunreut, traunstein, treuchtlingen,
    trochtelfingen, tuerkenfeld, tussenhausen, ueberherrn, uelzen, uetersen, uhingen, untereisesheim,
    unterensingen, unterluess, unterneukirchen, ursensollen, vaihingen_an_der_enz, varel, vellmar, viechtach,
    vioel, visbek, volkach, vorbach, vreden, wackersdorf, wadern, waghaeusel, waldbronn, waldeck, waldershof,
    waldfischbach-burgalben, waldkirch, waldkraiburg, waldshut-tiengen, wallau, wallduern, wallenhorst,
    wallhausen, walluf, waltenhofen, wardenburg, wasserburg_am_inn, wasserliesch, wedding, wedel, weiherhammer,
    weil_am_rhein, weil_der_stadt, weilburg, weinboehla, weingarten, weiskirchen, weissbach, weissenfels,
    weiterstadt, wendelstein, wendlingen_am_neckar, werdau, werder, wernau, wertheim, werther, wesenberg,
    westerburg, westerstede, wetter, wiedemar, wiesenfelden, wiesentheid, wiesloch, wietmarschen, wiggensbach,
    wilhelmsdorf, wilmersdorf, wilsdruff, windhagen, winnenden, winsen, wissen, wittenburg, wittlich, wittmund,
    witzenhausen, woerrstadt, woerth_am_rhein, wolfertschwenden, wolfstein, wolkenstein, wolnzach, wunstorf,
    wurzen, wustermark, zeitz, zella-mehlis, zeulenroda, zeulenroda-triebes, zeuthen, zeven, zittau, zschopau,
    zuzenhausen, zweibruecken, zwoenitz
"""

_FOLD = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def fold(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").lower().translate(_FOLD)).strip()


TOWNS = frozenset(n.strip().replace("_", " ") for n in _NAMES.split(",") if n.strip())


def town_in_germany(place: str) -> bool:
    """Is this value of an employer's list one of the towns, alone or before an address
    ("Elsdorf : Siemensstraße 9", "Buechen - GLT 2")?"""
    return fold(re.split(r"\s*[:,(/]|\s+[-–]\s+", (place or "").strip(), maxsplit=1)[0]) in TOWNS
