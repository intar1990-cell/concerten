"""Eigen lezers voor websites waar de gewone agendalezer niet mee overweg kan.

Elke lezer krijgt (C, zaal, vandaag, tot): C is het hoofdscript (concerten.py) met al zijn
hulpfuncties. Een lezer geeft een lijst concerten terug (zie maak()).

LEZERS:  domein -> (functie, heeft_browser_nodig)
AGENDA:  domein -> agenda-adres(sen) om mee te beginnen, als de homepage er niet naar linkt
"""
import html
import re
import urllib.parse
from datetime import date, timedelta


def schoon(t):
    """HTML -> gewone tekst op één regel."""
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", t or "", flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t))).strip()


def maak(C, zaal, titel, datum, url, uur=None, prijs=None, uitverkocht=False, muziek=True, einde=None):
    """Een concert in hetzelfde formaat als de rest van het script."""
    titel = schoon(titel)
    prijzen = [p for p in (prijs if isinstance(prijs, (list, tuple)) else [prijs]) if p is not None]
    return {
        "titel": titel, "datum": datum, "einde": einde, "uur": uur,
        "zaal": zaal["Name"], "stad": zaal["City"], "postcode": "",
        "prijs_min": min(prijzen) if prijzen else None, "prijs_max": max(prijzen) if prijzen else None,
        "uitverkocht": bool(uitverkocht), "url": url, "ticket_url": "",
        "artiesten": C.artiesten_uit_titel(titel),
        "festival": zaal["Type"] == "Festival", "bron": "website", "geschat": False,
        "muziek": muziek,
    }


def prijzen_in(C, t):
    p = [C.naar_getal(a or b) for a, b in C.PRIJS.findall(t)]
    p = [x for x in p if x is not None and 3 <= x < 1000]
    if not p and C.GRATIS.search(t):
        p = [0.0]
    return p


def maanden_vooruit(vandaag, aantal):
    d = date.fromisoformat(vandaag).replace(day=1)
    for _ in range(aantal):
        volgende = (d + timedelta(days=32)).replace(day=1)
        yield d, volgende - timedelta(days=1)
        d = volgende


# --------------------------------------------------------------------------
# Bozar: de kalender per maand, rubriek 'Concerts', met ?page=1, 2, ...
# --------------------------------------------------------------------------
def bozar(C, zaal, vandaag, tot):
    uit, gezien = [], set()
    for van, totm in maanden_vooruit(vandaag, 12):
        if str(van) > tot:
            break
        for pagina_nr in range(8):
            u = f"https://www.bozar.be/en/calendar?section=527&from={van}&to={totm}" + (f"&page={pagina_nr}" if pagina_nr else "")
            p = C.haal(u)
            kaarten = re.findall(r'<article class="node node--type-event.*?</article>', p or "", re.S)
            if not kaarten:
                break
            nieuw = 0
            for k in kaarten:
                href = re.search(r'href="([^"]+)"', k)
                titel = re.search(r'card-title">(.*?)</div>', k, re.S)
                datum_t = re.search(r'card-date">(.*?)</div>', k, re.S)
                if not (href and titel and datum_t):
                    continue
                url = urllib.parse.urljoin("https://www.bozar.be", href.group(1))
                dt = schoon(datum_t.group(1))
                d = C.zoek_datum(dt, vandaag)
                if not d or "→" in dt or not (vandaag <= d <= tot) or (url, d) in gezien:
                    continue
                gezien.add((url, d))
                nieuw += 1
                kaart_t = schoon(k)
                uit.append(maak(C, zaal, titel.group(1), d, url, uur=C.zoek_uur(dt),
                                uitverkocht='sold-out"' in k and 'sold-out hidden' not in k,
                                muziek=True))
            if not nieuw:
                break
    return uit


# --------------------------------------------------------------------------
# Hot Club Gent: programma per maand (programma.php?maand=1&jaar=2027)
# --------------------------------------------------------------------------
def hotclub(C, zaal, vandaag, tot):
    uit = []
    for van, _ in maanden_vooruit(vandaag, 4):
        u = f"https://www.hotclub.gent/programma.php?maand={van.month}&jaar={van.year}"
        p = C.haal(u) or ""
        for m in re.finditer(r'<div class="DnT" id="DT(\d+)"><div>(.*?)</div><div>(.*?)</div></div>', p, re.S):
            wanneer, titel = schoon(m.group(2)), schoon(m.group(3))
            d = C.zoek_datum(wanneer, vandaag)
            if not d or not (vandaag <= d <= tot) or titel.lower().startswith("bar lume"):
                continue  # Bar Lume is een andere zaal
            uur = re.search(r"(\d{1,2})u(\d{2})", wanneer)
            uit.append(maak(C, zaal, titel, d, u + "#DT" + m.group(1),
                            uur=f"{int(uur.group(1)):02d}:{uur.group(2)}" if uur else None))
    return uit


# --------------------------------------------------------------------------
# Open Music Jazz Club (Jimdo): een kop met de datum, daarna de titel als link naar de tickets
# --------------------------------------------------------------------------
def openmusic(C, zaal, vandaag, tot):
    u = "https://www.openmusicjazzclub.be/concerts-programmés/"
    p = C.haal(u) or ""
    uit = []
    delen = re.split(r'<h2[^>]*>\s*(\d{1,2}/\d{1,2}/\d{4})\s*</h2>', p)
    for i in range(1, len(delen) - 1, 2):
        d = C.zoek_datum(delen[i], vandaag)
        stuk = delen[i + 1][:6000]
        titels = [(h, schoon(t)) for h, t in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', stuk, re.S) if schoon(t)]
        if not d or not titels or not (vandaag <= d <= tot):
            continue
        href, titel = titels[0]
        uit.append(maak(C, zaal, titel, d, href if href.startswith("http") else u, uur="20:30"))
    return uit


# --------------------------------------------------------------------------
# Jazz Station: de lijst via WordPress (wp-json/wp/v2/event), de datum van de pagina van elk concert
# --------------------------------------------------------------------------
def jazzstation(C, zaal, vandaag, tot):
    import json
    uit, links = [], []
    for pagina_nr in (1, 2):
        t = C.haal(f"https://club.jazzstation.be/wp-json/wp/v2/event?per_page=100&page={pagina_nr}&orderby=date&order=desc")
        try:
            lijst = json.loads(t or "[]")
        except ValueError:
            break
        if not isinstance(lijst, list) or not lijst:
            break
        links += [(e.get("link"), (e.get("title") or {}).get("rendered", "")) for e in lijst
                  if e.get("link") and (e.get("modified") or "") >= str(date.fromisoformat(vandaag) - timedelta(days=240))]
    gezien = set()
    for url, titel in links[:220]:
        if re.search(r"jazzstation\.be/(nl|en)/", url) or schoon(titel) in gezien:
            continue  # vertalingen van hetzelfde concert
        gezien.add(schoon(titel))
        p = C.haal(url) or ""
        m = re.search(r'class="event-date">(.*?)</div>\s*</div>', p, re.S)
        if not m:
            continue
        stuk = schoon(m.group(1))  # 'sam 19 Déc 26 18:00 - 22:00'
        d = C.zoek_datum(re.sub(r"\b(\d{1,2}) (\w+)\.? (\d{2})\b", r"\1 \2 20\3", stuk), vandaag)
        if d and vandaag <= d <= tot:
            uit.append(maak(C, zaal, titel, d, url, uur=C.zoek_uur(stuk)))
    return uit


# --------------------------------------------------------------------------
# Beursschouwburg: de lijst 'music', daarna de datum(s) van elke pagina (zonder de voorbije)
# --------------------------------------------------------------------------
def beursschouwburg(C, zaal, vandaag, tot):
    basis = "https://www.beursschouwburg.be/en/"
    links = []
    for n in (0, 1):
        p = C.haal(f"{basis}?page={n}&q=&discipline=music") or ""
        links += [u for u, _ in C.links(p, basis) if "/events/" in u and u not in links]
    uit, gezien = [], set()
    for u in links[:60]:
        p = C.haal(u) or ""
        titel = re.search(r'<meta property="og:title" content="([^"]+)"', p) or re.search(r"<h1[^>]*>(.*?)</h1>", p, re.S)
        if not titel:
            continue
        titel = re.sub(r"\s*[|–-]\s*Beursschouwburg\s*$", "", schoon(titel.group(1)))
        for klasse, wanneer in re.findall(r'<span class="([^"]*)">\s*<div[^>]*>\s*<span class="date[^"]*">\s*([^<]+?)\s*</span>', p):
            d = C.zoek_datum(schoon(wanneer), vandaag)
            if "passed" in klasse or not d or not (vandaag <= d <= tot) or (u, d) in gezien:
                continue
            gezien.add((u, d))
            uit.append(maak(C, zaal, titel, d, u))
    return uit


LEZERS = {
    "beursschouwburg.be": (beursschouwburg, False),
    "club.jazzstation.be": (jazzstation, False),
    "jazzstation.be": (jazzstation, False),
    "bozar.be": (bozar, False),
    "hotclub.gent": (hotclub, False),
    "hotclubdegand.be": (hotclub, False),
    "openmusicjazzclub.be": (openmusic, False),
}

AGENDA = {
    "kinkystar.com": ["https://www.kinkystar.com/nl"],
    "themusicvillage.com": ["https://www.themusicvillage.com/nl/programma/aankomende-concerten"],
    "surmars.be": ["https://surmars.be/programme"],
    "hetentrepot.be": ["https://hetentrepot.be/agenda/"],
}


def lezer_voor(C, website):
    d = C._domein(website)
    return LEZERS.get(d)
