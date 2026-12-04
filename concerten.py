#!/usr/bin/env python3
"""
concerten.py - haalt concerten en festivals in België op en schrijft data.js
voor index.html. Draait elke nacht op GitHub (zie .github/workflows/concerten.yml),
maar werkt ook op je eigen pc:   python concerten.py   en dan index.html openen.

Bronnen:
  1. De websites in zalen.csv (zalen + festivals): schema.org-gegevens, iCal,
     WordPress-agenda's en een slimme agendalezer. Sites die hun agenda met
     JavaScript laden, worden opnieuw geprobeerd in Chromium (Playwright).
  2. Ticketmaster - als TICKETMASTER_API_KEY (of sleutels.json) ingesteld is.
Bekendheid, foto's en populairste nummer: Deezer. Genres: MusicBrainz.
Plaats: postcodes.js (Belgische postcodes met coördinaten).
"""
import csv
import difflib
import hashlib
import html
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from http.cookiejar import CookieJar

# Optioneel: laat Python dezelfde certificaten gebruiken als Windows.
# Lost "SSLCertVerificationError" op bij sommige sites.  (pip install truststore)
try:
    import truststore
    truststore.inject_into_ssl()
    TRUSTSTORE = True
except Exception:
    TRUSTSTORE = False
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

MAP = os.path.dirname(os.path.abspath(__file__))
CACHE_MAP = os.path.join(MAP, "cache")
UA = "Mozilla/5.0 (compatible; BelgischeConcertTracker/1.0; +https://github.com/intar1990-cell/concerten)"
MB_UA = "BelgischeConcertTracker/1.0 ( https://github.com/intar1990-cell/concerten )"

DAGEN_VOORUIT = 365        # hoe ver in de toekomst
MAX_DETAILPAGINAS = 300    # per website: concertpagina's openen voor gegevens/prijs
MAX_AGENDAPAGINAS = 30     # per agenda: pagina 2, 3, ... volgen (bv. AB heeft er 22)
MAX_TITELPAGINAS = 150     # per website: concertpagina's openen om een ontbrekende titel te lezen
WACHTTIJD = 0.7            # seconden tussen twee opvragingen naar dezelfde site
CACHE_UREN = 20            # pagina's niet opnieuw ophalen binnen deze tijd
PARALLEL = 8               # zoveel sites tegelijk

AGENDA_WOORDEN = ("agenda", "concert", "programma", "programme", "program",
                  "events", "event", "evenementen", "kalender", "calendar",
                  "line-up", "lineup", "shows", "concerts", "kalendarium",
                  "spectacles", "affiche", "tickets", "billetterie")
GEEN_PAGINA = re.compile(r"\.(jpe?g|png|gif|webp|svg|pdf|zip|mp3|mp4|ics|css|js|xml)(\?|$)", re.I)

# --------------------------------------------------------------------------
# Ophalen met cache, robots.txt en wachttijd per site
# --------------------------------------------------------------------------
_domein_slot = {}
_domein_laatst = {}
_robots = {}
_glob_slot = threading.Lock()
FOUT = {}  # url -> reden waarom ophalen mislukte
EINDADRES = {}  # url -> adres waar de site ons naartoe stuurde (bv. handelsbeurs.be -> haconcerts.be)
# Onthoudt cookies, zoals een browser. Sommige sites sturen je eerst door om
# een cookie te zetten; zonder cookies draait het script dan in een kringetje.
_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


def _cache_pad(url):
    return os.path.join(CACHE_MAP, hashlib.sha1(url.encode()).hexdigest() + ".txt")


def haal(url, headers=None, cache=True, respecteer_robots=True, timeout=20):
    """Geeft de tekst van een url, of None bij een fout."""
    if cache:
        pad = _cache_pad(url)
        if os.path.exists(pad) and time.time() - os.path.getmtime(pad) < CACHE_UREN * 3600:
            if os.path.exists(pad + ".url"):
                with open(pad + ".url", encoding="utf-8") as f:
                    EINDADRES[url] = f.read().strip()
            with open(pad, encoding="utf-8", errors="replace") as f:
                return f.read()
    p = urllib.parse.urlsplit(url)
    domein = p.netloc.lower()
    if respecteer_robots and not mag_ophalen(url):
        FOUT[url] = "robots.txt van de site verbiedt automatisch ophalen"
        return None
    with _glob_slot:
        slot = _domein_slot.setdefault(domein, threading.Lock())
    with slot:
        wacht = WACHTTIJD - (time.time() - _domein_laatst.get(domein, 0))
        if wacht > 0:
            time.sleep(wacht)
        cert_fout = False
        h = {"User-Agent": UA, "Accept-Language": "nl-BE,nl;q=0.9,fr;q=0.8,en;q=0.7",
             "Accept": "text/html,application/xhtml+xml,application/json,text/calendar;q=0.9,*/*;q=0.8"}
        if headers:
            h.update(headers)
        try:
            # adressen met é, ü, spaties ... netjes coderen (anders weigert urllib ze)
            req = urllib.request.Request(urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~"), headers=h)
            with _OPENER.open(req, timeout=timeout) as r:
                ruw = r.read(4_000_000)
                charset = r.headers.get_content_charset() or "utf-8"
                eind = r.geturl()
                if eind and eind.rstrip("/") != url.rstrip("/"):
                    EINDADRES[url] = eind
            tekst = ruw.decode(charset, errors="replace")
        except urllib.error.HTTPError as e:
            tekst = None
            if e.code in (301, 302, 303, 307, 308):
                FOUT[url] = f"de site blijft doorsturen (code {e.code}), waarschijnlijk naar een cookie- of wachtrijpagina"
            else:
                FOUT[url] = f"de site weigert met foutcode {e.code}" + (" (weigert waarschijnlijk scripts)" if e.code in (401, 403, 429) else "")
        except Exception as e:
            tekst = None
            reden = type(getattr(e, "reason", e)).__name__
            if "SSLCertVerification" in reden:
                cert_fout = True
                FOUT[url] = "certificaatprobleem" + ("" if TRUSTSTORE else " (typ eenmalig: pip install truststore)")
            else:
                FOUT[url] = "te traag" if isinstance(e, TimeoutError) else f"geen verbinding ({reden})"
        finally:
            _domein_laatst[domein] = time.time()
    if tekst is None and cert_fout and url.startswith("https://"):
        # Fout in het beveiligingscertificaat van de site zelf: probeer het gewone http-adres.
        tekst = haal("http://" + url[8:], headers=headers, cache=False,
                     respecteer_robots=respecteer_robots, timeout=timeout)
        if tekst is not None:
            FOUT.pop(url, None)
    if tekst is not None and cache:
        os.makedirs(CACHE_MAP, exist_ok=True)
        with open(_cache_pad(url), "w", encoding="utf-8") as f:
            f.write(tekst)
        if url in EINDADRES:
            with open(_cache_pad(url) + ".url", "w", encoding="utf-8") as f:
                f.write(EINDADRES[url])
    return tekst


def haal_json(url, headers=None, cache=True):
    t = haal(url, headers=headers, cache=cache, respecteer_robots=False)
    if not t:
        return None
    try:
        return json.loads(t)
    except ValueError:
        return None


def mag_ophalen(url):
    p = urllib.parse.urlsplit(url)
    basis = f"{p.scheme}://{p.netloc}"
    with _glob_slot:
        rp = _robots.get(basis)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        tekst = haal(basis + "/robots.txt", respecteer_robots=False)
        rp.parse((tekst or "").splitlines())
        with _glob_slot:
            _robots[basis] = rp
    try:
        return rp.can_fetch(UA, url)
    except Exception:
        return True


# --------------------------------------------------------------------------
# schema.org-gegevens (JSON-LD) uit een pagina lezen
# --------------------------------------------------------------------------
LD_RE = re.compile(r"<script[^>]+type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
LINK_RE = re.compile(r"<a\s[^>]*?href\s*=\s*[\"']([^\"'#]+)(?:#[^\"']*)?[\"'][^>]*>(.*?)</a>", re.S | re.I)
TAG_RE = re.compile(r"<[^>]+>")


def _laad_json_los(ruw):
    ruw = ruw.strip()
    ruw = re.sub(r"^\s*<!\[CDATA\[|\]\]>\s*$", "", ruw)
    for poging in (ruw, re.sub(r",\s*([}\]])", r"\1", ruw), html.unescape(ruw)):
        try:
            return json.loads(poging)
        except ValueError:
            continue
    return None


def _loop(x):
    if isinstance(x, list):
        for i in x:
            yield from _loop(i)
    elif isinstance(x, dict):
        if "@type" in x:
            yield x
        for k, v in x.items():
            if isinstance(v, (list, dict)):
                yield from _loop(v)


def json_ld(pagina):
    for m in LD_RE.finditer(pagina):
        data = _laad_json_los(m.group(1))
        if data is not None:
            yield from _loop(data)


def _types(d):
    t = d.get("@type", "")
    return [t] if isinstance(t, str) else [str(i) for i in t] if isinstance(t, list) else []


def is_evenement(d):
    return any(t.endswith("Event") or t == "Festival" for t in _types(d)) and d.get("startDate")


def tekst(x):
    """Haalt een leesbare tekst uit een string, dict ({'nl': ...}) of lijst."""
    if x is None:
        return ""
    if isinstance(x, str):
        return html.unescape(TAG_RE.sub("", x)).strip()
    if isinstance(x, dict):
        for k in ("nl", "name", "fr", "en", "de", "@value"):
            if k in x:
                return tekst(x[k])
        for v in x.values():
            if isinstance(v, str):
                return tekst(v)
        return ""
    if isinstance(x, list) and x:
        return tekst(x[0])
    return str(x).strip()


def naar_getal(x):
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace("€", "").replace("EUR", "").strip()
    m = re.search(r"\d+(?:[.,]\d+)?", s.replace(" ", ""))
    if not m:
        return None
    try:
        return float(m.group().replace(",", "."))
    except ValueError:
        return None


def lees_datum(s):
    """'2026-12-04T20:00:00+01:00' -> ('2026-12-04', '20:00')"""
    if not s:
        return None, None
    s = str(s).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?)?", s)
    if m:
        j, mo, d, u, mi, zone = m.groups()
        if u is None:
            return f"{j}-{mo}-{d}", None
        dt = datetime(int(j), int(mo), int(d), int(u), int(mi))
        if zone:
            # bv. 23:00Z = middernacht in Belgie: omzetten naar de lokale tijd van deze computer
            from datetime import timezone
            if zone == "Z":
                tz = timezone.utc
            else:
                teken = 1 if zone[0] == "+" else -1
                hh, mm = int(zone[1:3]), int(zone[-2:])
                tz = timezone(teken * timedelta(hours=hh, minutes=mm))
            dt = dt.replace(tzinfo=tz).astimezone().replace(tzinfo=None)
        uur = dt.strftime("%H:%M")
        return dt.strftime("%Y-%m-%d"), (None if uur == "00:00" else uur)
    m = re.match(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", s)
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}", None
    return None, None


def _lijst(x):
    return x if isinstance(x, list) else [] if x is None else [x]


def lees_plaats(loc):
    """-> (naam zaal, stad, postcode)"""
    naam = stad = post = ""
    for l in _lijst(loc):
        if isinstance(l, str):
            naam = naam or tekst(l)
            continue
        if not isinstance(l, dict):
            continue
        naam = naam or tekst(l.get("name"))
        adres = l.get("address")
        if isinstance(adres, dict) and any(k in adres for k in ("nl", "fr", "en")):
            adres = adres.get("nl") or adres.get("fr") or adres.get("en")
        if isinstance(adres, dict):
            stad = stad or tekst(adres.get("addressLocality"))
            post = post or tekst(adres.get("postalCode"))
        elif isinstance(adres, str):
            m = re.search(r"\b([1-9]\d{3})\s+([A-Za-zÀ-ſ' -]+)", adres)
            if m:
                post, stad = post or m.group(1), stad or m.group(2).strip()
    return naam, stad, post


def lees_prijzen(offers):
    """-> (min, max, uitverkocht, ticket-url)"""
    prijzen, uitverkocht, url = [], False, ""
    for o in _lijst(offers):
        if not isinstance(o, dict):
            continue
        for k in ("price", "lowPrice", "highPrice"):
            v = naar_getal(o.get(k))
            if v is not None:
                prijzen.append(v)
        for spec in _lijst(o.get("priceSpecification")):
            if isinstance(spec, dict):
                v = naar_getal(spec.get("price"))
                if v is not None:
                    prijzen.append(v)
        beschikbaar = str(o.get("availability", ""))
        if re.search(r"SoldOut|OutOfStock", beschikbaar, re.I):
            uitverkocht = True
        url = url or tekst(o.get("url"))
    if not prijzen:
        return None, None, uitverkocht, url
    return min(prijzen), max(prijzen), uitverkocht, url


def lees_artiesten(d):
    namen = []
    for sleutel in ("performer", "performers"):
        for p in _lijst(d.get(sleutel)):
            n = tekst(p.get("name")) if isinstance(p, dict) else tekst(p)
            if n and n not in namen:
                namen.append(n)
    return namen


ALGEMEEN = re.compile(r"\b(night|nacht|avond|soir[ée]e|presents?|invites?|live|concert|festival|release|party|jam|session|showcase|kerst|christmas|tribute|uitverkocht|sold out)\b", re.I)


def artiesten_uit_titel(titel):
    """'Band A + Band B' -> ['Band A', 'Band B']. Een titel zonder + blijft een geheel."""
    t = re.sub(r"\s*[\(\[].*?[\)\]]\s*", " ", titel or "").strip()
    stukken = re.split(r"\s+[-–|:]\s+", t)
    t = stukken[0]  # 'Band - Tour 2026' -> 'Band'
    if len(stukken) > 1 and ALGEMEEN.search(t) and not ALGEMEEN.search(stukken[1]):
        t = stukken[1]  # 'Blues Night - The Mudcats' -> 'The Mudcats'
    delen = [x.strip() for x in re.split(r"\s+\+\s+|\s+w/\s+|\s*\+\s*support:?\s*", t) if x.strip()]
    return [d for d in delen if 1 < len(d) <= 60][:12]


def maak_evenement(d, pagina_url, bron, zaal=None):
    datum, uur = lees_datum(d.get("startDate"))
    eind, _ = lees_datum(d.get("endDate"))
    if not datum:
        return None
    status = str(d.get("eventStatus", ""))
    if re.search(r"Cancelled|Postponed", status, re.I):
        return None
    titel = tekst(d.get("name"))
    if not titel:
        return None
    vnaam, stad, post = lees_plaats(d.get("location"))
    pmin, pmax, uitverkocht, ticket_url = lees_prijzen(d.get("offers"))
    if d.get("isAccessibleForFree") in (True, "true", "True") and pmin is None:
        pmin = pmax = 0.0
    url = tekst(d.get("url")) or pagina_url
    url = urllib.parse.urljoin(pagina_url, url)
    artiesten = lees_artiesten(d) or artiesten_uit_titel(titel)
    festival = "Festival" in _types(d) or bool(re.search(r"festival|fest\b", titel, re.I))
    if zaal:
        if vnaam and not stad and not post and norm(zaal["Name"])[:6] not in norm(vnaam):
            vnaam = f"{zaal['Name']} - {vnaam}"  # zaalnaam zonder adres: een zaal van dit huis
        vnaam = vnaam or zaal["Name"]
        stad = stad or zaal["City"]
        festival = festival or zaal["Type"] == "Festival"
    return {
        "titel": titel, "datum": datum, "einde": eind if eind and eind > datum else None,
        "uur": uur, "zaal": vnaam, "stad": stad, "postcode": post,
        "prijs_min": pmin, "prijs_max": pmax, "uitverkocht": uitverkocht,
        "url": url, "ticket_url": ticket_url, "artiesten": artiesten,
        "festival": festival, "bron": bron,
        "muziek": bool({"MusicEvent", "Festival"} & set(_types(d))),
    }


def tekst_zegt_uitverkocht(pagina):
    zichtbaar = TAG_RE.sub(" ", re.sub(r"<script.*?</script>|<style.*?</style>", " ", pagina, flags=re.S | re.I))
    return bool(re.search(r"\b(uitverkocht|sold[ -]?out|complet)\b", zichtbaar, re.I))


# --------------------------------------------------------------------------
# Microdata (itemprop="startDate" ...): een oudere manier om hetzelfde te zeggen
# --------------------------------------------------------------------------
from html.parser import HTMLParser

LEGE_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def _zet(d, k, v):
    """Een eigenschap die meermaals voorkomt (bv. meerdere artiesten) wordt een lijst."""
    if k not in d:
        d[k] = v
    elif isinstance(d[k], list):
        d[k].append(v)
    else:
        d[k] = [d[k], v]


class _Microdata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stapel = []   # per open tag: (tag, scope of None, [prop, ouder, tekst] of None)
        self.scopes = []   # open itemscopes
        self.klaar = []    # afgewerkte scopes op het hoogste niveau

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        prop = a.get("itemprop")
        ouder = self.scopes[-1] if self.scopes else None
        scope, vang = None, None
        if "itemscope" in a:
            scope = {"@type": (a.get("itemtype") or "").rstrip("/").split("/")[-1]}
            if prop and ouder is not None:
                _zet(ouder, prop, scope)
            self.scopes.append(scope)
        elif prop and ouder is not None:
            waarde = a.get("content") or a.get("datetime") or (a.get("href") if tag in ("a", "link") else None)
            if waarde is not None:
                _zet(ouder, prop, waarde)
            else:
                vang = [prop, ouder, ""]
        if tag in LEGE_TAGS:
            if scope is not None:
                self._sluit(scope)
            return
        self.stapel.append((tag, scope, vang))

    def handle_data(self, data):
        for _, _, vang in self.stapel:
            if vang:
                vang[2] += data

    def handle_endtag(self, tag):
        for i in range(len(self.stapel) - 1, -1, -1):
            if self.stapel[i][0] == tag:
                for _, scope, vang in reversed(self.stapel[i:]):
                    if vang and vang[2].strip():
                        _zet(vang[1], vang[0], " ".join(vang[2].split()))
                    if scope is not None:
                        self._sluit(scope)
                del self.stapel[i:]
                return

    def _sluit(self, scope):
        if scope in self.scopes:
            self.scopes.remove(scope)
            if not self.scopes:
                self.klaar.append(scope)


def microdata(pagina):
    p = _Microdata()
    try:
        p.feed(pagina)
        p.close()
    except Exception:
        pass
    yield from _loop(p.klaar + p.scopes)


# --------------------------------------------------------------------------
# iCal-agenda's (.ics) en de WordPress-agenda "The Events Calendar"
# --------------------------------------------------------------------------
ICS_LINK = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
GRATIS = re.compile(r"\b(gratis|gratuit|free entry|vrije toegang|entr[ée]e libre)\b", re.I)


def ics_links(pagina, basis):
    for m in ICS_LINK.finditer(pagina):
        u = html.unescape(m.group(1)).strip()
        if re.search(r"\.ics(\?|$)|[?&](ical|ics)=|/ical/?(\?|$)|^webcal:", u, re.I):
            u = re.sub(r"^webcal:", "https:", u, flags=re.I)
            yield urllib.parse.urljoin(basis, u)


def _ics_datum(regel):
    """'DTSTART;TZID=Europe/Brussels:20261204T200000' -> ('2026-12-04', '20:00')"""
    waarde = regel.partition(":")[2].strip()
    m = re.match(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})\d{2}(Z)?)?", waarde)
    if not m:
        return None, None
    j, mo, d, u, mi, z = m.groups()
    if u is None:
        return f"{j}-{mo}-{d}", None
    dt = datetime(int(j), int(mo), int(d), int(u), int(mi))
    if z:  # UTC -> lokale tijd van deze computer (Belgie)
        from datetime import timezone
        dt = dt.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    uur = dt.strftime("%H:%M")
    return dt.strftime("%Y-%m-%d"), (None if uur == "00:00" else uur)


def _prijzen_uit_tekst(t):
    vondst = re.findall(r"(?:€|EUR)\s*\d+(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*(?:€|EUR)", t or "")
    p = [naar_getal(x) for x in vondst]
    p = [x for x in p if x is not None]
    if not p and GRATIS.search(t or ""):
        p = [0.0]
    return (min(p), max(p)) if p else (None, None)


def lees_ics(tekst_ics, zaal, bron_url):
    regels = []
    for r in tekst_ics.replace("\r\n", "\n").split("\n"):
        if r[:1] in (" ", "\t") and regels:
            regels[-1] += r[1:]
        else:
            regels.append(r)
    ruw, ev = [], None
    for r in regels:
        if r.startswith("BEGIN:VEVENT"):
            ev = {}
        elif r.startswith("END:VEVENT") and ev is not None:
            if ev.get("datum") and ev.get("titel"):
                ruw.append(ev)
            ev = None
        elif ev is not None and ":" in r:
            naam = r.split(":", 1)[0].split(";", 1)[0].upper()
            waarde = r.split(":", 1)[1].replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";").strip()
            if naam == "DTSTART":
                ev["datum"], ev["uur"] = _ics_datum(r)
            elif naam == "DTEND":
                ev["einde"] = _ics_datum(r)[0]
            elif naam == "SUMMARY":
                ev["titel"] = html.unescape(waarde)
            elif naam == "URL":
                ev["url"] = waarde
            elif naam == "DESCRIPTION":
                ev["omschrijving"] = waarde
    uit = []
    for e in ruw:
        oms, titel = e.get("omschrijving", ""), e["titel"]
        pmin, pmax = _prijzen_uit_tekst(oms)
        eind = e.get("einde")
        # een concert tot na middernacht is geen meerdaags evenement
        if eind and (eind <= e["datum"] or eind == str(date.fromisoformat(e["datum"]) + timedelta(days=1))):
            eind = None
        uit.append({
            "titel": titel, "datum": e["datum"], "einde": eind, "uur": e.get("uur"),
            "zaal": zaal["Name"], "stad": zaal["City"], "postcode": "",
            "prijs_min": pmin, "prijs_max": pmax,
            "uitverkocht": bool(re.search(r"\b(uitverkocht|sold[ -]?out|complet)\b", titel + " " + oms, re.I)),
            "url": e.get("url") or bron_url, "ticket_url": "", "artiesten": artiesten_uit_titel(titel),
            "festival": zaal["Type"] == "Festival" or bool(re.search(r"festival", titel, re.I)), "bron": "website",
        })
    return uit


def wordpress_agenda(website, zaal, vandaag, tot):
    """Veel kleine zalen gebruiken WordPress met de plugin 'The Events Calendar'.
    Die heeft een openbare lijst op /wp-json/tribe/events/v1/events"""
    url = website.rstrip("/") + "/wp-json/tribe/events/v1/events?" + urllib.parse.urlencode(
        {"per_page": 50, "start_date": vandaag, "end_date": tot})
    uit = []
    for _ in range(20):  # max 20 pagina's van 50
        t = haal(url)
        try:
            data = json.loads(t) if t else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            break
        for e in data.get("events", []):
            datum, uur = lees_datum(e.get("start_date"))
            eind, _ = lees_datum(e.get("end_date"))
            if not datum:
                continue
            waarden = [naar_getal(v) for v in (e.get("cost_details") or {}).get("values", [])]
            waarden = [v for v in waarden if v is not None]
            kost = tekst(e.get("cost"))
            if not waarden:
                pmin, pmax = _prijzen_uit_tekst(kost)
            else:
                pmin, pmax = min(waarden), max(waarden)
            venue = e.get("venue") if isinstance(e.get("venue"), dict) else {}
            titel = tekst(e.get("title"))
            cats = " ".join(tekst(c.get("name")) for c in e.get("categories", []) if isinstance(c, dict))
            uit.append({
                "titel": titel, "datum": datum, "einde": eind if eind and eind > datum else None, "uur": uur,
                "zaal": tekst(venue.get("venue")) or zaal["Name"], "stad": tekst(venue.get("city")) or zaal["City"],
                "postcode": tekst(venue.get("zip")), "prijs_min": pmin, "prijs_max": pmax,
                "uitverkocht": bool(re.search(r"uitverkocht|sold ?out|complet", titel + " " + kost + " " + cats, re.I)),
                "url": tekst(e.get("url")) or website, "ticket_url": tekst(e.get("website")),
                "artiesten": artiesten_uit_titel(titel),
                "festival": zaal["Type"] == "Festival" or "festival" in (titel + cats).lower(), "bron": "website",
            })
        url = data.get("next_rest_url")
        if not url:
            break
    return uit


def lijkt_javascript_site(pagina):
    zichtbaar = TAG_RE.sub(" ", re.sub(r"<script.*?</script>|<style.*?</style>", " ", pagina, flags=re.S | re.I))
    weinig_tekst = len(" ".join(zichtbaar.split())) < 600
    kader = re.search(r"id=[\"'](root|app|__next|__nuxt)[\"']|__NEXT_DATA__|window\.__NUXT__|ng-version=", pagina)
    return bool(kader) or weinig_tekst


# --------------------------------------------------------------------------
# Slimme agendalezer: voor sites zonder gestructureerde gegevens.
# Zoekt op een agendapagina naar "kaartjes": een stuk pagina met een link
# naar een concertpagina, een datum en een titel.
# --------------------------------------------------------------------------
MAANDEN = {
    "januari": 1, "january": 1, "janvier": 1, "janv": 1, "jan": 1,
    "februari": 2, "february": 2, "fevrier": 2, "février": 2, "févr": 2, "fevr": 2, "febr": 2, "feb": 2, "fév": 2, "fev": 2,
    "maart": 3, "march": 3, "mars": 3, "mrt": 3, "mar": 3,
    "april": 4, "avril": 4, "avr": 4, "apr": 4,
    "mei": 5, "may": 5, "mai": 5,
    "juni": 6, "june": 6, "juin": 6, "jun": 6,
    "juli": 7, "july": 7, "juillet": 7, "juil": 7, "jul": 7,
    "augustus": 8, "august": 8, "août": 8, "aout": 8, "aug": 8,
    "september": 9, "septembre": 9, "sept": 9, "sep": 9,
    "oktober": 10, "october": 10, "octobre": 10, "okt": 10, "oct": 10,
    "november": 11, "novembre": 11, "nov": 11,
    "december": 12, "décembre": 12, "decembre": 12, "déc": 12, "dec": 12,
}
_MND = "|".join(sorted(map(re.escape, MAANDEN), key=len, reverse=True))
DATUM_DAG_MAAND = re.compile(rf"(?<![\d])(\d{{1,2}})(?:e|er|ste|de|st|nd|rd|th)?\s*[./,-]?\s*({_MND})\.?(?![a-zà-ÿ])(?:\s*[',]?\s*(\d{{4}}|\d{{2}}(?!\d|[:hu.]\d)))?", re.I)
DATUM_MAAND_DAG = re.compile(rf"(?<![a-zà-ÿ])({_MND})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:,?\s*(\d{{4}}))?", re.I)
DATUM_CIJFERS = re.compile(r"(?<![\d€$.,])(\d{1,2})[./-](\d{1,2})(?:[./-](\d{4}|\d{2}))?(?![\d.,]?\d)")
DATUM_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
UUR = re.compile(r"(?<![\d.,€/])([01]?\d|2[0-3])\s*(?:[:h]|u(?:ur)?)\s*([0-5]\d)?(?![\d])\s*(am|pm|a\.m\.|p\.m\.)?", re.I)
START_WOORD = re.compile(r"(concert|aanvang|start|show|begin|début|debut|live)\W{0,4}$", re.I)


def zoek_uur(t):
    """Het uur van het concert; liever na 'concert/aanvang/start' dan het uur van de deuren."""
    beste = None
    for m in UUR.finditer(t):
        heel = m.group(0)
        if not (m.group(2) or re.search(r"\d\s*(u|h)", heel, re.I)):
            continue
        uur, minuut = int(m.group(1)), m.group(2) or "00"
        ampm = (m.group(3) or "").lower().replace(".", "")
        if ampm == "pm" and uur < 12:
            uur += 12
        waarde = f"{uur:02d}:{minuut}"
        if START_WOORD.search(t[max(0, m.start() - 20):m.start()]):
            return waarde
        if beste is None:
            beste = waarde
    return beste


def zonder_datum(titel):
    """'05.01.27 Jazz Kwartet' -> 'Jazz Kwartet'"""
    t = titel
    for r in (DATUM_ISO, DATUM_DAG_MAAND, DATUM_MAAND_DAG, DATUM_CIJFERS):
        t = r.sub(" ", t)
    had_datum = t != titel
    t = re.sub(r"^[^\w(\[]+|[^\w)\]!?]+$", "", " ".join(t.split()))
    if had_datum:
        t = re.sub(r"^(ma|di|wo|do|vr|za|zo|lun|mar|mer|jeu|ven|sam|dim|mon|tue|wed|thu|fri|sat|sun)\b\.?\s+", "", t, flags=re.I)
    return t if len(t) > 1 else ""
PRIJS = re.compile(r"€\s*(\d+(?:[.,]\d{1,2})?)|(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur\b|euro)", re.I)
UITVERKOCHT = re.compile(r"\b(uitverkocht|sold[ -]?out|complet|volzet)\b", re.I)
GENERIEKE_LINK = re.compile(r"^(meer info|more info|\+ ?info|info|lees meer|read more|tickets?|koop tickets|buy tickets|"
                            r"details|plus d'infos?|en savoir plus|réserve[rz]?|reserveer|bekijk|découvrir|voir|book now|"
                            r"buy|koop|ticket kopen|acheter|billets?|meer|more|→|›|»)$", re.I)
GEEN_AGENDA_PAD = re.compile(r"/(nieuws|news|blog|actualites?|actu|pers|press|vacatures?|jobs?|over|about|contact|"
                             r"verhuur|location|shop|winkel|faq|privacy|cookies?|tag|categor(y|ie)|search|zoek|"
                             r"articles?|artikels?|veelgestelde-vragen|tarieven|tarifs|cart|checkout|winkelmand|panier|"
                             r"info|infos|praktisch|praktische-info|practical|camping|mobiliteit|mobility|verkeer|"
                             r"partners?|sponsors?|vrijwilligers?|volunteers?|bénévoles|account|login|newsletter|"
                             r"nieuwsbrief|archive[s]?|archief|archives-de-lagenda|contact[-\w]*|openingsuren|horaires|opening-hours)(/|$)|www\.|https?:", re.I)
MUZIEK = re.compile(r"concert|muziek|music|musique|live|jazz|rock|pop|band|festival|klassiek|classique|folk|hip[ -]?hop|"
                    r"rap|metal|punk|electro|chanson|blues|soul|funk|reggae|dj|tour|album|release|orkest|orchestr|choir|koor|"
                    r"singer|zanger|chant|piano|gitaar|guitar|indie|songwriter|world", re.I)
NIET_MUZIEK = re.compile(r"\b(theater|théâtre|theatre|dans|danse|dance performance|expo|exposition|tentoonstelling|"
                         r"exhibition|film|cinéma|cinema|workshop|lezing|conférence|conference|stand-up|humour|"
                         r"comedy|kinderen|kindervoorstelling|jeune public|familievoorstelling|debat|débat|expos|marchés?|"
                         r"kerstmarkt|rommelmarkt|markt|brunch|fringue)\b", re.I)
# Voor alle bronnen (ook schema.org en festivals): woorden in de titel die zeker geen concert zijn
STERK_NIET_MUZIEK = re.compile(r"\b(expo|expos|exposition|tentoonstelling|groepsexpo|\w*workshops?|ateliers?|naaiatelier|"
                               r"yoga|pilates|stretch|line ?dance|masterclass|rondleiding|visite guidée|cursus|"
                               r"avondcursus|studeren|lezing|lezingen|conférences?|comedy|improcomedy|stand-up|"
                               r"uitverkoop|brochure|dance battles?|collège belgique|rommelmarkt|kerstmarkt|brunch|"
                               r"\w*zoektocht|stiltekamer|wandeling|stadswandeling|co[- ]?working|shut up (&|and )?write)\b", re.I)
ZEKER_MUZIEK = re.compile(r"concert|muziek|music|musique|jazz|\bband\b|orkest|orchestr|quartet|kwartet|quatuor|"
                          r"\btrio\b|\bkoor\b|choir|chorale", re.I)
MUZIEK_KAART = re.compile(r"\b(concerts?|concerten|muziek|music|musique|optreden|dj|dj-set|band|live)\b", re.I)
GEANNULEERD = re.compile(r"\b(cancelled|canceled|geannuleerd|afgelast|annulé|annulée|annulation)\b", re.I)


def weg_te_laten(ev):
    """Geannuleerd, of zeker geen concert (expo, workshop, yoga, ...)."""
    t = ev.get("titel") or ""
    if GEANNULEERD.search(t):
        return True
    return bool(STERK_NIET_MUZIEK.search(t) and not ZEKER_MUZIEK.search(t))


class _Knoop:
    __slots__ = ("tag", "attrs", "kinderen", "ouder", "_tekst", "_links")

    def __init__(self, tag, attrs, ouder):
        self.tag, self.attrs, self.ouder = tag, attrs, ouder
        self.kinderen, self._tekst, self._links = [], None, None

    def tekst(self):
        if self._tekst is None:
            delen = []
            for k in self.kinderen:
                delen.append(k if isinstance(k, str) else k.tekst())
            self._tekst = " ".join(" ".join(delen).split())
        return self._tekst

    def knopen(self):
        for k in self.kinderen:
            if isinstance(k, _Knoop):
                yield k
                yield from k.knopen()


class _Boom(HTMLParser):
    OVERSLAAN = {"script", "style", "noscript", "svg", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.wortel = _Knoop("root", {}, None)
        self.huidig = self.wortel
        self.overslaan = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.OVERSLAAN:
            self.overslaan += 1
            return
        if self.overslaan:
            return
        k = _Knoop(tag, dict(attrs), self.huidig)
        self.huidig.kinderen.append(k)
        if tag not in LEGE_TAGS:
            self.huidig = k

    def handle_endtag(self, tag):
        if tag in self.OVERSLAAN:
            self.overslaan = max(0, self.overslaan - 1)
            return
        if self.overslaan:
            return
        k = self.huidig
        while k is not None and k.tag != tag:
            k = k.ouder
        if k is not None and k.ouder is not None:
            self.huidig = k.ouder

    def handle_data(self, data):
        if not self.overslaan and data.strip():
            self.huidig.kinderen.append(data)


def maak_boom(pagina):
    b = _Boom()
    try:
        b.feed(pagina)
        b.close()
    except Exception:
        pass
    return b.wortel


def _jaar_kiezen(dag, maand, jaar, vandaag):
    """Zonder jaartal: het eerstvolgende moment dat die dag valt."""
    try:
        if jaar:
            j = int(jaar)
            j = j + 2000 if j < 100 else j
            return date(j, maand, dag)
        v = date.fromisoformat(vandaag)
        d = date(v.year, maand, dag)
        return d if d >= v - timedelta(days=1) else date(v.year + 1, maand, dag)
    except ValueError:
        return None


def zoek_datum(tekst_, vandaag):
    """Eerste datum in een tekst -> 'YYYY-MM-DD' (of None)."""
    kandidaten = []
    for m in DATUM_ISO.finditer(tekst_):
        try:
            kandidaten.append((m.start(), date(int(m.group(1)), int(m.group(2)), int(m.group(3)))))
        except ValueError:
            pass
    for m in DATUM_DAG_MAAND.finditer(tekst_):
        d = _jaar_kiezen(int(m.group(1)), MAANDEN[m.group(2).lower().rstrip(".")], m.group(3), vandaag)
        if d:
            kandidaten.append((m.start(), d))
    for m in DATUM_MAAND_DAG.finditer(tekst_):
        d = _jaar_kiezen(int(m.group(2)), MAANDEN[m.group(1).lower().rstrip(".")], m.group(3), vandaag)
        if d:
            kandidaten.append((m.start(), d))
    for m in DATUM_CIJFERS.finditer(tekst_):
        dag, maand = int(m.group(1)), int(m.group(2))
        if 1 <= dag <= 31 and 1 <= maand <= 12:
            d = _jaar_kiezen(dag, maand, m.group(3), vandaag)
            if d:
                kandidaten.append((m.start(), d))
    if not kandidaten:
        return None
    return str(min(kandidaten, key=lambda x: x[0])[1])


# --------------------------------------------------------------------------
# Festivals: de data van de volgende editie (bv. "19-21 juni 2027") van de site lezen
# --------------------------------------------------------------------------
_TOT = r"\s*(?:-|–|—|/|t/m|t\.e\.m\.?|tem|tot|au|to|till|until|>|→)\s*"
_EN = r"\s*(?:-|–|—|/|t/m|t\.e\.m\.?|tem|tot|au|to|till|until|>|→|&|\+|,|en|et|and)?\s*"
_WEEKDAG = r"(?:(?:ma|di|wo|do|vr|za|zo|lu|me|je|ve|sa|di|mon|tue|wed|thu|fri|sat|sun)[a-zé]*\.?,?\s+)?"
FEST_PATRONEN = [
    # 9 juli - 11 juli 2027  /  vrijdag 9 juli t/m zondag 11 juli 2027  /  30 juli - 8 augustus 2027
    ("dmdm", re.compile(rf"(\d{{1,2}})(?:e|er|ste|de|st|nd|rd|th)?\s+({_MND})\.?(?:\s*(\d{{4}}))?{_EN}{_WEEKDAG}(\d{{1,2}})(?:e|er|ste|de|st|nd|rd|th)?\s+({_MND})\.?(?:\s*(\d{{4}}))?", re.I)),
    # 19-21 juni 2027  /  du 19 au 21 juin  /  18, 19 & 20 juni 2027
    ("ddm", re.compile(rf"(?<![\d./])(\d{{1,2}})(?:e|er|ste|de)?((?:\s*(?:-|–|—|,|&|\+|/|>|→|•|·|\.|t/m|t\.e\.m\.?|tem|tot|au|to|en|et|and)\s*{_WEEKDAG}\d{{1,2}}(?:e|er|ste|de|st|nd|rd|th)?)+)\s+({_MND})\.?(?![a-zà-ÿ])(?:\s*(\d{{4}}))?", re.I)),
    # June 19-21, 2027
    ("mdd", re.compile(rf"({_MND})\.?\s+(\d{{1,2}}){_TOT}(\d{{1,2}}),?\s+(\d{{4}})", re.I)),
    # August 5.6.7.8 2027  /  juli 2, 3 & 4, 2027
    ("mdl", re.compile(rf"({_MND})\.?\s+(\d{{1,2}})((?:\s*(?:[.,&/+-]|en|et|and)\s*\d{{1,2}})+)\s*,?\s+(20\d\d)", re.I)),
    # 19.06 - 21.06.2027  /  19/06/2027 - 21/06/2027
    ("num", re.compile(r"(?<![\d.])(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?" + _TOT + r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})(?![\d])")),
    # 18 > 21.06.2027
    ("dnum", re.compile(r"(?<![\d.])(\d{1,2})\s*(?:-|–|—|>|→|t/m|au|to)\s*(\d{1,2})[./](\d{1,2})[./](\d{2,4})(?![\d])")),
    # Werchter Parklife 2027 - zaterdag 19 juni (jaartal vlak ervoor)
    ("jdm", re.compile(rf"(20\d\d)[^\d]{{1,40}}?(?<![\d])(\d{{1,2}})(?:e|er|ste|de|st|nd|rd|th)?\s+({_MND})\.?(?![a-zà-ÿ])(?!\s+20\d\d)", re.I)),
    # zaterdag 19 juni 2027 (één dag, alleen met jaartal)
    ("dmj", re.compile(rf"(?<![\d])(\d{{1,2}})(?:e|er|ste|de|st|nd|rd|th)?\s+({_MND})\.?\s+(20\d\d)", re.I)),
    # 19.06.2027 (één dag)
    ("numj", re.compile(r"(?<![\d./])(\d{1,2})[./](\d{1,2})[./](20\d\d)(?![\d])")),
]
_GEEN_FESTIVALDATUM = re.compile(r"(ticketverkoop|combo|combi|tickets? (?:on sale|go on sale|en vente)|verkoop|vente|sale|presale|prévente|voorverkoop|inschrijv|deadline|"
                                 r"registr|aanmeld|candidat|call|submit|until|jusqu|t\.e\.m|vrijwillig|bénévol|volunteer|"
                                 r"nieuwsbrief|newsletter|published|gepubliceerd|publié|update|copyright|©)", re.I)


def _maak_dag(dag, maand, jaar, vandaag):
    try:
        maand = maand if isinstance(maand, int) else MAANDEN[maand.lower().rstrip(".")]
        return _jaar_kiezen(int(dag), int(maand), jaar, vandaag)
    except (KeyError, ValueError, TypeError):
        return None


_WEEKDAG = {}
for _i, _w in enumerate(["maandag ma mon monday lundi lun montag", "dinsdag di tue tues tuesday mardi mar dienstag",
                         "woensdag wo wed wednesday mercredi mer mittwoch", "donderdag do thu thur thurs thursday jeudi jeu donnerstag",
                         "vrijdag vr fri friday vendredi ven freitag", "zaterdag za sat saturday samedi sam samstag",
                         "zondag zo sun sunday dimanche dim sonntag"]):
    for _x in _w.split():
        _WEEKDAG[_x] = _i


def festival_dagen(teksten, vandaag):
    """De dagen van de volgende editie: (eerste, laatste) als 'YYYY-MM-DD', of None.
    teksten: lijst van (tekst, gewicht) — de titel van de pagina weegt meer dan de rest."""
    v = date.fromisoformat(vandaag)
    kandidaten, stukken = {}, []
    for tekst_, gewicht in teksten:
        for soort, patroon in FEST_PATRONEN:
            for m in patroon.finditer(tekst_):
                g = m.groups()
                if soort == "dmdm":
                    jaar = g[5] or g[2]
                    a, b = _maak_dag(g[0], g[1], g[2] or jaar, vandaag), _maak_dag(g[3], g[4], jaar, vandaag)
                elif soort == "ddm":
                    laatste = re.findall(r"\d{1,2}", g[1])[-1]
                    a, b = _maak_dag(g[0], g[2], g[3], vandaag), _maak_dag(laatste, g[2], g[3], vandaag)
                elif soort == "mdl":
                    laatste = re.findall(r"\d{1,2}", g[2])[-1]
                    a, b = _maak_dag(g[1], g[0], g[3], vandaag), _maak_dag(laatste, g[0], g[3], vandaag)
                elif soort == "mdd":
                    a, b = _maak_dag(g[1], g[0], g[3], vandaag), _maak_dag(g[2], g[0], g[3], vandaag)
                elif soort == "num":
                    jaar = g[5]
                    a, b = _maak_dag(g[0], int(g[1]), g[2] or jaar, vandaag), _maak_dag(g[3], int(g[4]), jaar, vandaag)
                elif soort == "dnum":
                    a, b = _maak_dag(g[0], int(g[2]), g[3], vandaag), _maak_dag(g[1], int(g[2]), g[3], vandaag)
                elif soort == "jdm":
                    a = b = _maak_dag(g[1], g[2], g[0], vandaag)
                elif soort == "dmj":
                    a = b = _maak_dag(g[0], g[1], g[2], vandaag)
                else:
                    a = b = _maak_dag(g[0], int(g[1]), g[2], vandaag)
                if not a or not b:
                    continue
                jaar_in_match = re.search(r"20\d\d|\b\d{1,2}[./]\d{1,2}[./]\d{2}\b", m.group(0))
                jaar_ervoor = re.findall(r"20\d\d", tekst_[max(0, m.start() - 40):m.start()])
                if not jaar_in_match and jaar_ervoor and soort != "jdm":
                    j = int(jaar_ervoor[-1])
                    try:
                        a, b = a.replace(year=j), b.replace(year=j + (1 if b.month < a.month else 0))
                    except ValueError:
                        continue
                if b < a and soort in ("dmdm", "num") and not (g[2] if soort == "num" else g[2]):
                    a = a.replace(year=a.year - 1)  # 30 dec - 2 jan
                if not (0 <= (b - a).days <= 21) or b < v or a > v + timedelta(days=430):
                    continue
                wd = re.search(r"([a-zé]+)\.?\s*$", tekst_[max(0, m.start() - 12):m.start()], re.I)
                wd = _WEEKDAG.get(wd.group(1).lower()) if wd else None
                if wd is not None and wd != a.weekday():
                    continue  # 'vr 17 jul' terwijl 17 juli dat jaar geen vrijdag is: een oude kalender
                ervoor = re.split(r"[.!?|\n•·]\s", tekst_[max(0, m.start() - 45):m.start()])[-1]
                if _GEEN_FESTIVALDATUM.search(ervoor):
                    continue
                score = gewicht * (2 if a != b else 1) * (1.5 if soort in ("dmdm", "ddm", "mdd", "mdl", "num", "dnum") else 1)
                stukken.append([a, b, m.start(), m.end(), score, gewicht])
        # '30-31 juillet & 1 août' -> twee stukken die aansluiten: samenvoegen
        stukken.sort(key=lambda x: (x[2], -x[3]))
        samen = []
        for st in stukken:
            vorige = samen[-1] if samen else None
            if vorige and 0 <= st[2] - vorige[3] < 15 and st[0] == vorige[1] + timedelta(days=1) and (st[1] - vorige[0]).days <= 21:
                vorige[1], vorige[3], vorige[4] = st[1], st[3], vorige[4] + st[4]
            elif vorige and st[2] < vorige[3]:
                # overlapt met het vorige stuk (bv. '4 juli 2027' binnen '1-2-3-4 juli 2027'): hou de langste periode
                if (st[1] - st[0]) > (vorige[1] - vorige[0]):
                    samen[-1] = st
                continue
            else:
                samen.append(st)
        for a, b, start, _, score, gewicht in samen:
            oud = kandidaten.get((a, b), (0, 10 ** 9, 0))
            kandidaten[(a, b)] = (oud[0] + score, min(oud[1], start), max(oud[2], gewicht))
        stukken.clear()
    # Eén losse dag die maar één keer in de gewone tekst staat: te onzeker
    kandidaten = {k: v for k, v in kandidaten.items() if k[0] != k[1] or v[0] >= 2 or v[2] >= 3}
    if not kandidaten:
        return None
    # een periode (meerdere dagen) gaat voor op losse dagen: dat zijn vaak gewone concerten op dezelfde site
    (a, b), (score, _, _) = max(kandidaten.items(), key=lambda x: (x[0][0] != x[0][1], x[1][0], -x[1][1]))
    los = max(((k, v) for k, v in kandidaten.items() if k[0] == k[1]), key=lambda x: x[1][0], default=None)
    if a != b and los and los[1][0] >= 2 * score:
        a, b = los[0]  # één dag die veel vaker genoemd wordt dan de periode (bv. 'zaterdag 15 mei' vs een combi-ticket)
    return str(a), str(b)


def festival_teksten(paginas):
    """Titel, beschrijving en zichtbare tekst van de pagina's, met gewichten."""
    uit = []
    for p in paginas:
        if not p:
            continue
        for m in re.finditer(r"<title[^>]*>(.*?)</title>|<meta[^>]+(?:name|property)=[\"'](?:description|og:title|og:description)[\"'][^>]*content=[\"']([^\"']*)", p, re.S | re.I):
            uit.append((html.unescape(m.group(1) or m.group(2) or ""), 4))
        for m in re.finditer(r"<h1[^>]*>(.*?)</h1>", p, re.S | re.I):
            uit.append((re.sub(r"\s+", " ", tekst(TAG_RE.sub(" ", m.group(1)))), 3))
        zichtbaar = re.sub(r"<script.*?</script>|<style.*?</style>|<noscript.*?</noscript>", " ", p, flags=re.S | re.I)
        # tags worden spaties: '<b>27</b><b>30 JUL</b>' mag geen '2730 JUL' worden
        uit.append((re.sub(r"\s+", " ", tekst(TAG_RE.sub(" ", zichtbaar)))[:60000], 1))
    return uit


FESTIVAL_DATA = {}  # festivalnaam -> (eerste dag, laatste dag)
FESTIVAL_MEER = set()  # festivals waarvan de site zegt dat er nog namen bijkomen
MEER_NAMEN = re.compile(r"(more (names|artists|acts) (to come|soon|will be)|more to come|first (names|acts|wave)|"
                        r"meer namen|nog meer namen|eerste namen|nieuwe namen volgen|wordt later bekend|"
                        r"d.autres noms|premiers noms|à suivre|bientôt d.autres|programmation (complète )?bientôt|"
                        r"line-?up (coming soon|to be announced|soon)|tba\b|to be announced)", re.I)


FESTIVAL_NAMEN = {}  # festivalnaam -> namen van de line-up-pagina (zonder dag)
_LINEUP_LINK = re.compile(r"(line-?up|artists?|artistes?|artiesten|(?<![a-z])bands?(?![a-z])|(?<![a-z])acts?(?![a-z])|programma|programmation|affiche)", re.I)
_ACT_PAD = re.compile(r"^(bands?|artists?|artistes?|artiesten|acts?|line-?up|lineup|artiste|groupes?)$", re.I)
_PODIUM = re.compile(r"^(main ?stage|stage|podium|scène|scene|tent|club|marquee|the (barn|slope|lake|hall)|"
                     r"(\w+ )?(stage|podium|tent|scène))$", re.I)
_DAGWOORD = (r"maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag|lundi|mardi|mercredi|jeudi|vendredi|samedi|"
            r"dimanche|monday|tuesday|wednesday|thursday|friday|saturday|sunday|montag|dienstag|mittwoch|donnerstag|"
            r"freitag|samstag|sonntag|ma|di|wo|do|vr|za|zo|lun|mar|mer|jeu|ven|sam|dim|mon|tue|wed|thu|fri|sat|sun")
_DAG_SLUG = re.compile(rf"^((dag|day|jour|tag)-?\d|{_DAGWOORD})(-\d+)?$", re.I)
_GEEN_NAAM = re.compile(r"^(line-?up|a[- ]?z|alfabetisch|alphab\w*|overzicht|overview|tickets?|info|nl|fr|en|de|meer|more|plus|"
                        r"lees meer|read more|lire la suite|bekijk|voir|programma|programme|poster|timetable|tijdschema|"
                        r"lijst|list|liste|first time|by country|per land|par pays|bands|artists|artistes|artiesten|"
                        r"nieuw|new|nouveau|all|alle|tous|toutes|jour précédent|jour suivant|vorige dag|volgende dag|"
                        r"previous day|next day|filter|filters|zoek|search|rechercher|just announced|new!?|nieuw!?|sold out|uitverkocht|complet|" + _DAGWOORD + r")\.?$", re.I)


def _naam_uit_slug(slug):
    slug = re.sub(r"[-_]+", " ", urllib.parse.unquote(slug)).strip()
    if not slug or re.fullmatch(r"[\d ]+", slug) or _DAG_SLUG.match(slug.replace(" ", "-")):
        return ""
    return " ".join(w if w.isupper() else w.capitalize() for w in slug.split())


def _jsonld_artiesten(p, jaar):
    """Namen uit JSON-LD: een Event van dit jaar met een lijst 'performer'."""
    uit = []

    def loop(x):
        if isinstance(x, list):
            for y in x:
                loop(y)
        elif isinstance(x, dict):
            if "performer" in x and str(x.get("startDate", jaar))[:4] == jaar:
                perf = x["performer"] if isinstance(x["performer"], list) else [x["performer"]]
                for q in perf:
                    naam = q.get("name") if isinstance(q, dict) else q
                    if isinstance(naam, str) and naam.strip():
                        uit.append(html.unescape(naam.strip()))
            for y in x.values():
                if isinstance(y, (list, dict)):
                    loop(y)

    for blok in re.findall(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", p, re.S | re.I):
        try:
            loop(json.loads(blok))
        except ValueError:
            continue
    return uit


def _kop_met_datum(p, dagen):
    """Koppen (h2-h5) die meteen gevolgd worden door een dag van deze editie ('Samedi 3 juillet')."""
    eerste, laatste = date.fromisoformat(dagen[0]), date.fromisoformat(dagen[1])
    if (laatste - eerste).days > 21:
        return []
    uit = []
    for m in re.finditer(r"<h([2-5])[^>]*>(.*?)</h\1>", p, re.S | re.I):
        na = tekst(TAG_RE.sub(" ", p[m.end():m.end() + 400]))
        d = re.search(rf"\b(\d{{1,2}})(?:er|e)?\s+({_MND})\b", na, re.I)
        if not d or d.start() > 60:
            continue
        dag = _maak_dag(d.group(1), d.group(2), str(eerste.year), str(eerste))
        if dag and eerste <= dag <= laatste:
            naam = re.sub(r"\s+", " ", tekst(TAG_RE.sub(" ", m.group(2)))).strip()
            if not re.search(rf"20\d\d|\d\s*({_MND})\b", naam, re.I):  # geen kop met de festivaldata zelf
                uit.append(naam)
    return uit if len(uit) >= 3 else []


def festival_namen(start, website, dagen, haal_functie):
    """Artiesten van de line-up-pagina's (kaartjes met een link naar /bands/naam, /artists/naam ...).
    Dagpagina's (/line-up/mercredi, /line-up/day-1) worden ook gelezen."""
    jaar = dagen[0][:4]
    te_lezen = [(website, start)]
    gezien = {website}

    def bijvoegen(u):
        pad = urllib.parse.urlsplit(u).path
        if u in gezien or len(te_lezen) >= 9 or (re.search(r"20\d\d", pad) and jaar not in pad):
            return  # al bekend, genoeg, of bv. /programma/sfinks-mixed-2026/ (vorige editie)
        gezien.add(u)
        te_lezen.append((u, None))

    for u, lt in links(start, website):
        if re.search(r"20\d\d", lt) and jaar not in lt:
            continue  # 'line-up 2026': de vorige editie
        if _LINEUP_LINK.search(urllib.parse.urlsplit(u).path + " " + lt):
            delen = urllib.parse.urlsplit(u).path.strip("/").split("/")
            if len(delen) >= 2 and _ACT_PAD.match(delen[-2]) and not _DAG_SLUG.match(delen[-1]):
                continue  # een artiestenpagina, geen lijst
            bijvoegen(u)
        if len(te_lezen) >= 4:
            break
    namen = []
    i = 0
    while i < len(te_lezen):
        u, p = te_lezen[i]
        i += 1
        p = p if p is not None else haal_functie(u)
        if not p:
            continue
        titel = re.search(r"<title[^>]*>(.*?)</title>", p, re.S | re.I)
        titel = re.split(r"\s[|–-]\s", html.unescape(titel.group(1)).strip())[0] if titel else ""
        if re.search(r"20\d\d", titel) and jaar not in titel:
            continue  # pagina-titel noemt een vorige editie
        t = tekst(p)
        if t.count(str(int(jaar) - 1)) >= 5 and jaar not in t:
            continue  # pagina over de vorige editie (bv. 'Les artistes' vol met 2026)
        if u != website and _LINEUP_LINK.search(urllib.parse.urlsplit(u).path):
            for naam in _kop_met_datum(p, dagen):  # kaartje zonder link: <h4>BEDRY</h4> <span>Samedi 3 juillet</span>
                if 2 <= len(naam) <= 50 and not _GEEN_NAAM.match(naam) and norm(naam) not in {norm(x) for x in namen}:
                    namen.append(naam)
        for naam in _jsonld_artiesten(p, jaar):  # <script type="application/ld+json"> met "performer": [...]
            if 2 <= len(naam) <= 50 and norm(naam) not in {norm(x) for x in namen}:
                namen.append(naam)
        for m in re.finditer(r"<a\s[^>]*?href\s*=\s*[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", p, re.S | re.I):
            href = urllib.parse.urljoin(u, html.unescape(m.group(1)))
            delen = urllib.parse.urlsplit(href).path.strip("/").split("/")
            if _domein(href) != _domein(u) or len(delen) < 2 or not _ACT_PAD.match(delen[-2]):
                continue
            if _DAG_SLUG.match(delen[-1]):
                bijvoegen(href.split("?")[0])  # dagpagina: straks ook lezen
                continue
            binnen = m.group(2)
            if re.search(r"\b20\d\d\b", tekst(binnen)) and jaar not in tekst(binnen):
                continue  # kaartje van een vorige editie
            kop = re.search(r"<h[1-6][^>]*>(.*?)</h[1-6]>", binnen, re.S | re.I)
            if kop:
                naam = tekst(TAG_RE.sub(" ", kop.group(1))).strip()
            else:  # geen kop: het eerste stukje tekst dat geen podium, dag of uur is
                stukjes = [tekst(x).strip() for x in re.split(r"<[^>]+>", binnen)]
                stukjes = [x for x in stukjes if re.search(r"\w\w", x) and not _GEEN_NAAM.match(x) and not _PODIUM.search(x)
                           and not re.fullmatch(r"[\d\s:./h-]+", x)]
                naam = stukjes[0] if stukjes else ""
            if not naam:  # alleen een foto: de alt-tekst, anders het adres (/lineup/kill-your-idols)
                alt = re.search(r'<img[^>]+alt="([^"]{2,60})"', binnen)
                naam = html.unescape(alt.group(1)).strip() if alt else _naam_uit_slug(delen[-1])
            naam = re.sub(r"\s+", " ", naam)
            naam = re.sub(r"\s*\((?:[A-Z]{2,3}|[A-Z]{2}/[A-Z]{2})\)\s*$", "", naam)  # 'Ahab (DE)' -> 'Ahab'
            if (2 <= len(naam) <= 50 and not _GEEN_NAAM.match(naam) and not re.search(r"\d{1,2}[./]\d{1,2}", naam)
                    and norm(naam) not in {norm(x) for x in namen}):
                namen.append(naam)
    return namen if len(namen) >= 2 else []


# --------------------------------------------------------------------------
# festivalinfo.nl: per festival en per jaar een pagina met data, prijzen en bevestigde namen (schema.org).
# Daarmee vullen we aan wat de eigen site van een festival (nog) niet toont: de data van de volgende
# editie, de namen, en anders een schatting op basis van de vorige editie (zelfde weekend, 52 weken later)
# en de prijs van de vorige editie. robots.txt laat dit toe (crawl-delay 1 seconde: die respecteren we).
# --------------------------------------------------------------------------
FI_CACHE = "festivalinfo_cache.json"
FESTIVAL_GESCHAT = {}  # festivalnaam -> jaar van de vorige editie waarop de geschatte data gebaseerd zijn
FESTIVAL_PRIJS = {}    # festivalnaam -> (min, max, jaar van de vorige editie of None)
FESTIVAL_VORIG = {}    # festivalnaam -> (eerste, laatste dag) van de vorige editie
_FI_RUIS = {"festival", "fest", "the", "de", "le", "la", "les"}


def _fi_kern(naam):
    return [w for w in _woorden(re.sub(r"\(.*?\)", "", naam)) if w not in _FI_RUIS]


def _fi_lees(p):
    """Gegevens van een festivalinfo-editiepagina: data, land, status, prijzen, namen."""
    if not p:
        return None
    for blok in re.findall(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", p, re.S | re.I):
        try:
            d = json.loads(blok)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("@type") != "Festival":
            continue
        land = (((d.get("location") or {}).get("address") or {}).get("addressCountry") or "")
        prijzen = []
        for bedrag in re.findall(r'class="ticket_td3[^"]*">([^<]*)<', p):
            prijzen += [float(x.replace(".", "").replace(",", ".")) for x in re.findall(r"\d[\d.]*,\d\d", bedrag)]
        for o in d.get("offers") or []:
            try:
                prijzen.append(float(o.get("price")))
            except (TypeError, ValueError):
                pass
        prijzen = [x for x in prijzen if x > 0]
        return {"start": d.get("startDate", "")[:10], "einde": (d.get("endDate") or d.get("startDate") or "")[:10],
                "land": land, "geannuleerd": "Cancelled" in (d.get("eventStatus") or ""),
                "prijs": [min(prijzen), max(prijzen)] if prijzen else None,
                "namen": [html.unescape(x.get("name", "")).strip() for x in d.get("performer") or []
                          if isinstance(x, dict) and x.get("name")]}
    return None


def festivalinfo(zalen, vandaag):
    """Vult FESTIVAL_DATA, FESTIVAL_NAMEN, FESTIVAL_GESCHAT en FESTIVAL_PRIJS aan. Geeft een korte samenvatting."""
    pad = os.path.join(MAP, FI_CACHE)
    try:
        with open(pad, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    kaart = haal("https://www.festivalinfo.nl/sitemaps/festival1.txt") or ""
    per_kern = {}
    for fid, slug, jaar in re.findall(r"https://www\.festivalinfo\.nl/festival/(\d+)/([^/\s<]+)/(\d{4})/", kaart):
        kern = tuple(w for w in _woorden(slug.replace("-", " ")) if w not in _FI_RUIS)
        per_kern.setdefault(kern, []).append((int(jaar), f"https://www.festivalinfo.nl/festival/{fid}/{slug}/{jaar}/"))
    v = str(vandaag)
    telling = {"data": 0, "geschat": 0, "namen": 0, "prijs": 0}
    for z in zalen:
        if z["Type"] != "Festival":
            continue
        naam = z["Name"]
        edities = {}
        for jaar, url in sorted(per_kern.get(tuple(_fi_kern(naam)), []), reverse=True):
            if jaar < vandaag.year - 1 or jaar in edities:
                continue
            c = cache.get(url)
            houdbaar = 60 if jaar < vandaag.year else 3  # oude edities veranderen niet meer
            if not c or (date.fromisoformat(v) - date.fromisoformat(c["t"])).days >= houdbaar:
                time.sleep(0.4)  # samen met de gewone wachttijd: minstens 1 seconde (crawl-delay)
                c = {"t": v, "d": _fi_lees(haal(url))}
                cache[url] = c
            if c["d"] and c["d"]["land"] == "BE" and c["d"]["start"]:
                edities[jaar] = c["d"]
        if not edities:
            continue
        komend = [d for d in edities.values() if d["einde"] >= v and not d["geannuleerd"]]
        voorbij = sorted([d for d in edities.values() if d["einde"] < v], key=lambda d: d["start"])
        komend = min(komend, key=lambda d: d["start"]) if komend else None
        vorig = voorbij[-1] if voorbij else None
        if vorig:
            FESTIVAL_VORIG[naam] = (vorig["start"], vorig["einde"])
        if naam not in FESTIVAL_DATA:
            if komend:
                FESTIVAL_DATA[naam] = (max(komend["start"], v), komend["einde"])
                telling["data"] += 1
            elif vorig and not vorig["geannuleerd"] and int(vorig["start"][:4]) >= vandaag.year - 1:
                a = date.fromisoformat(vorig["start"]) + timedelta(days=364)  # zelfde weekdag, een jaar later
                b = date.fromisoformat(vorig["einde"]) + timedelta(days=364)
                if b >= vandaag and (b - a).days <= 21:
                    FESTIVAL_DATA[naam] = (str(max(a, vandaag)), str(b))
                    FESTIVAL_GESCHAT[naam] = int(vorig["start"][:4])
                    telling["geschat"] += 1
        if naam in FESTIVAL_DATA and naam not in FESTIVAL_NAMEN and komend and len(komend["namen"]) >= 2 \
                and komend["start"][:4] == FESTIVAL_DATA[naam][0][:4]:
            FESTIVAL_NAMEN[naam] = komend["namen"]
            telling["namen"] += 1
        if komend and komend["prijs"]:
            FESTIVAL_PRIJS[naam] = (komend["prijs"][0], komend["prijs"][1], None)
            telling["prijs"] += 1
        elif vorig and vorig["prijs"]:
            FESTIVAL_PRIJS[naam] = (vorig["prijs"][0], vorig["prijs"][1], int(vorig["start"][:4]))
            telling["prijs"] += 1
    grens = str(date.fromisoformat(v) - timedelta(days=800))
    cache = {u: c for u, c in cache.items() if c.get("t", "") >= grens}
    with open(pad, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    return telling


def festival_namen_toevoegen(alle, zalen):
    """Vóór het opzoeken van bekendheid: de namen van de line-up-pagina als (tijdelijk) item, zodat ze
    ook foto, fans en genres krijgen."""
    per_naam = {z["Name"]: z for z in zalen}
    for naam, namen in FESTIVAL_NAMEN.items():
        if naam not in FESTIVAL_DATA or naam not in per_naam:
            continue
        a, b = FESTIVAL_DATA[naam]
        z = per_naam[naam]
        alle.append({"titel": naam, "datum": a, "einde": None, "uur": None, "zaal": naam, "stad": z["City"],
                     "postcode": "", "prijs_min": None, "prijs_max": None, "uitverkocht": False, "url": "",
                     "ticket_url": "", "artiesten": namen, "festival": True, "bron": "website", "geschat": False,
                     "muziek": True, "_herkomst": naam, "_lineup_zonder_dag": a != b})
    return alle


def festivals_aanvullen(alle, zalen, vandaag):
    """Elke dag van een festival met gekende data krijgt een item (ook zonder line-up), en elk
    festivalitem krijgt een notitie: line-up nog niet bekend / er volgen nog namen."""
    per_naam = {z["Name"]: z for z in zalen}
    v = str(vandaag)
    aangekondigd = {}
    for e in [e for e in alle if e.get("_lineup_zonder_dag")]:
        aangekondigd[e["_herkomst"]] = e["artiesten"]  # meerdaags festival: namen zonder dag
        alle.remove(e)
    # een item van een festival ver buiten zijn festivaldagen (bv. een los concert in september): weg
    def _buiten(e):
        naam = e.get("_herkomst")
        if not e.get("festival") or naam not in FESTIVAL_DATA or naam in FESTIVAL_GESCHAT:
            return False
        a, b = FESTIVAL_DATA[naam]
        return not (str(date.fromisoformat(a) - timedelta(days=1)) <= e["datum"] <= str(date.fromisoformat(b) + timedelta(days=1)))
    alle[:] = [e for e in alle if not _buiten(e)]
    for naam in list(FESTIVAL_GESCHAT):  # de eigen site toont al iets op een andere datum: dan niet gokken
        a, b = FESTIVAL_DATA[naam]
        if any(e.get("festival") and e.get("_herkomst") == naam and not (a <= e["datum"] <= b) for e in alle):
            del FESTIVAL_DATA[naam], FESTIVAL_GESCHAT[naam]
    for naam, (a, b) in FESTIVAL_DATA.items():
        z = per_naam.get(naam)
        if not z:
            continue
        d0, d1 = date.fromisoformat(a), date.fromisoformat(b)
        bestaand = {}
        for e in alle:
            if e.get("festival") and naam in (e.get("_herkomst"), e.get("zaal"), e.get("titel")):
                bestaand.setdefault(e["datum"], e)
        website = (z.get("Website") or "").strip()
        lang = (d1 - d0).days + 1 > 5
        for i in range((d1 - d0).days + 1):
            dag = str(d0 + timedelta(days=i))
            if dag < v:
                continue
            e = bestaand.get(dag)
            if e is None and lang and bestaand:
                continue  # lang festival (bv. Gent Jazz) met al een programma: niet elke lege dag tonen
            if e is None:
                e = {"titel": naam, "datum": dag, "einde": None, "uur": None, "zaal": naam, "stad": z["City"],
                     "postcode": "", "prijs_min": None, "prijs_max": None, "uitverkocht": False,
                     "url": website if website.startswith("http") else ("https://" + website if website else ""),
                     "ticket_url": "", "artiesten": [], "festival": True, "bron": "website", "geschat": False,
                     "_herkomst": naam}
                alle.append(e)
            e["festival_dagen"] = [a, b]
            if naam in FESTIVAL_GESCHAT:  # data nog niet aangekondigd: geschat op basis van de vorige editie
                e["datum_geschat"] = FESTIVAL_GESCHAT[naam]
                e["vorige_editie"] = list(FESTIVAL_VORIG.get(naam, ()))
            if e.get("prijs_min") is None and naam in FESTIVAL_PRIJS:
                e["prijs_min"], e["prijs_max"], jaar = FESTIVAL_PRIJS[naam]
                if e["prijs_max"] == e["prijs_min"]:
                    e["prijs_max"] = None
                if jaar:
                    e["prijs_jaar"] = jaar  # prijs van de vorige editie
            if aangekondigd.get(naam) and not e.get("artiesten"):
                e["aangekondigd"] = aangekondigd[naam]
    grens = str(vandaag + timedelta(days=120))
    meer = set(FESTIVAL_MEER)
    for e in alle:  # nog ver weg en weinig namen op een dag: er volgen er nog (voor het hele festival)
        if e.get("festival") and e.get("artiesten") and e["datum"] > grens and len(e["artiesten"]) < 10:
            meer.add(e.get("_herkomst") or e.get("zaal"))
    for e in alle:
        if not e.get("festival"):
            continue
        if not e.get("artiesten") and e.get("aangekondigd"):
            e["lineup"] = "more"
        elif not e.get("artiesten"):
            e["lineup"] = "tba"
        elif (e.get("_herkomst") or e.get("zaal")) in meer and e["datum"] > str(vandaag + timedelta(days=30)):
            e["lineup"] = "more"
    return alle


def _datum_en_uur_in_knoop(knoop, vandaag):
    for k in [knoop] + list(knoop.knopen()):
        dt = (k.attrs.get("datetime") or k.attrs.get("data-date") or k.attrs.get("content")) if k.tag in ("time", "meta", "span", "div") else None
        if dt:
            d, u = lees_datum(dt)
            if d:
                return d, u
    return zoek_datum(knoop.tekst(), vandaag), None


def _datum_in_knoop(knoop, vandaag):
    return _datum_en_uur_in_knoop(knoop, vandaag)[0]


WEEKDAGEN = re.compile(r"^(maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag|lundi|mardi|mercredi|jeudi|"
                       r"vendredi|samedi|dimanche|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
                       r"ma|di|wo|do|vr|za|zo|lun|mar|mer|jeu|ven|sam|dim|mon|tue|wed|thu|fri|sat|sun)\.?$", re.I)
ROMMEL_TITELS = {"concerts", "concert", "concerten", "soirées", "soirée", "soirees", "agenda", "programma", "programme",
                 "program", "events", "event", "evenementen", "tickets", "ticket", "info", "muziek", "music", "musique",
                 "line-up", "lineup", "nieuw", "new", "gratis", "free", "uitverkocht", "sold out", "complet", "te gast",
                 "être ensemble", "marchés & expos", "speciale tarieven", "tickets now available", "upcoming festivals & events",
                 "festival", "festivals", "shows", "show", "spectacles", "activiteiten", "activités", "kalender", "calendar",
                 "réservation", "reservation", "réservations", "reservations", "réserver", "reserveren", "spectacle",
                 "agenda page", "derniers", "toutes les infos des artistes", "php info (php )", "php info",
                 "facebook", "instagram", "twitter", "youtube", "spotify", "tiktok", "share", "partager", "delen",
                 "concert", "evenement", "event"}
LABEL_KLASSE = re.compile(r"genre|tag|categor|label|badge|status|sticker|type|meta|price|prijs|prix|date|datum|time|venue|location", re.I)
STATUS_WOORDEN = r"(uitverkocht|sold[ -]?out|complet|tickets?|billets?|nieuwe datum|new date|nouvelle date|extra show|" \
                 r"extra concert|verplaatst|reporté|postponed|laatste tickets|last tickets|derniers billets|gratis|free|" \
                 r"nieuw|new|annul[ée]|geannuleerd|cancelled|canceled|meer info|more info|final tickets|few tickets|" \
                 r"bijna uitverkocht|réservations?|reservations?)"
GENRES = {"rock", "pop", "alternative", "alternatief", "indie", "metal", "punk", "hardcore", "americana", "folk", "jazz",
          "blues", "soul", "funk", "rap", "hip-hop", "hiphop", "electronic", "electro", "elektronisch", "techno", "house",
          "dance", "independent", "world", "singer-songwriter", "chanson", "r&b", "rnb", "reggae", "klassiek",
          "classique", "classical", "experimental", "experimenteel", "noise", "post-rock", "stoner", "doom", "grunge",
          "garage", "psych", "psychedelic", "shoegaze", "ambient", "urban", "latin", "afro", "country", "gospel", "/"}


def is_rommel_titel(t):
    t = (t or "").strip()
    if len(t) < 2 or len(t) > 160 or "@" in t or re.match(r"^(www\.|https?:)", t, re.I):
        return True
    if not re.search(r"[A-Za-zÀ-ÿ]", t) or WEEKDAGEN.match(t) or GENERIEKE_LINK.match(t):
        return True
    if re.search(r"\s(and|en|et|&|\+|with|met|avec)$", t, re.I) or re.search(r"openingsuren|opening hours|horaires", t, re.I):
        return True
    if re.match(r"^(php info|agenda page|brochure en ligne|toutes les infos)", t, re.I):
        return True
    # alleen labels, bv. 'GRATIS GRATIS GRATIS' of 'FINAL TICKETS FINAL TICKETS'
    zonder_labels = re.sub(rf"\b{STATUS_WOORDEN}\b", " ", t, flags=re.I)
    if zonder_labels != t and not re.search(r"[A-Za-zÀ-ÿ]{2,}", zonder_labels):
        return True
    return t.lower().strip(" !.:") in ROMMEL_TITELS


def schoon_titel(t):
    t = " ".join((t or "").split())
    t = re.sub(r"\s*(/\s*)?\bism\b.*$", "", t, flags=re.I)                       # '... / Ism BodyBeats'
    for _ in range(3):                                                            # '[NEW DATE] ...', '... Uitverkocht'
        t = re.sub(rf"^[\[(]?\s*{STATUS_WOORDEN}\s*[\])]?\s*[:!\-–|]*\s+", "", t, flags=re.I)
        t = re.sub(rf"\s*[-–|:·]?\s*[\[(]?{STATUS_WOORDEN}[\])!]?\s*$", "", t, flags=re.I)
    woorden = t.split()
    while len(woorden) > 2 and woorden[-1].lower().strip(",") in GENRES:          # '... Alternative rock Pop'
        woorden.pop()
    t = " ".join(woorden)
    if t.count("(") > t.count(")"):
        t += ")"
    if t.count("[") > t.count("]"):
        t = t.replace("[", "", 1)
    if t.count("]") > t.count("["):
        t = t.replace("]", "", 1)
    return t.strip(" -–|:·")


def _tekst_zonder_labels(knoop):
    """Tekst van een titel-element, zonder kindjes die een genre/label/datum zijn."""
    delen = []
    for k in knoop.kinderen:
        if isinstance(k, str):
            delen.append(k)
        elif not LABEL_KLASSE.search(k.attrs.get("class") or "") and k.tag not in ("time", "small", "sup", "sub"):
            delen.append(_tekst_zonder_labels(k))
    return " ".join(" ".join(delen).split())


def titel_uit_url(url):
    pad = urllib.parse.urlsplit(url).path.rstrip("/")
    stuk = pad.split("/")[-1] if pad else ""
    stuk = re.sub(r"\.(html?|php|aspx?)$", "", stuk)
    stuk = re.sub(r"(-|_)(\d{1,4}|[0-9a-f]{6,}|20\d\d(-\d\d)*)$", "", stuk)   # '-2', '-2026', '-30cbbea1'
    stuk = re.sub(r"^(\d{6,8}|20\d\d-\d\d-\d\d)[-_]?", "", stuk)            # '20261204-...'
    stuk = re.sub(r"[-_]?\d{6,}[-_]?", " ", stuk)                            # 'spectacle_202612012000'
    t = re.sub(r"[-_+]+", " ", urllib.parse.unquote(stuk)).strip()
    if not t or t.isdigit():
        return None
    return t.title() if t == t.lower() else t


def _is_zaalnaam(t, zaalnaam):
    """'L'Entrepôt Arlon!' of 'Le Forum de Liège' is de naam van de zaal, geen concert."""
    zn, tn = norm(zaalnaam), norm(t)
    return bool(zn and tn and (tn == zn or (zn in tn and len(tn) <= len(zn) + 8)))


PRESENTATOR = re.compile(r"(présente|presente|presents?|presenteert|en accord avec|in samenwerking met|i\.s\.m\.)", re.I)


def _tekststukken(knoop):
    for k in knoop.kinderen:
        if isinstance(k, str):
            yield " ".join(k.split())
        elif k.tag not in ("time", "button") and not LABEL_KLASSE.search(k.attrs.get("class") or ""):
            yield from _tekststukken(k)


def _titel_uit_kaarttekst(knoop, zaalnaam):
    """Laatste redmiddel: een losse tekst in het kaartje die geen datum, label of 'X présente' is."""
    vandaag = str(date.today())
    for t in _tekststukken(knoop):
        if not (2 <= len(t) <= 120) or PRESENTATOR.search(t) or zoek_datum(t, vandaag) or UUR.search(t):
            continue
        t2 = schoon_titel(t)
        if not is_rommel_titel(t2) and not _is_zaalnaam(t2, zaalnaam) and re.search(r"[A-Za-zÀ-ÿ]{2,}", t2):
            return t2
    return None


def _titel_in_knoop(knoop, links_naar_url, url, zaalnaam=""):
    kandidaten = []
    zn = norm(zaalnaam)
    for k in knoop.knopen():
        if k.tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            kandidaten.append(_tekst_zonder_labels(k))
    for k in knoop.knopen():
        if re.search(r"title|titel|titre|name|artist|heading", (k.attrs.get("class") or ""), re.I):
            kandidaten.append(_tekst_zonder_labels(k))
    for l in links_naar_url:
        kandidaten.append(_tekst_zonder_labels(l))
        if l.attrs.get("title"):
            kandidaten.append(l.attrs["title"])
    for k in kandidaten:
        if is_rommel_titel(k) or re.search(r"now available|available now|on sale|en vente|in verkoop", k, re.I):
            continue
        t = schoon_titel(zonder_datum(k))
        if not is_rommel_titel(t) and not _is_zaalnaam(t, zaalnaam):
            return t
    t = titel_uit_url(url)
    if t and not is_rommel_titel(t) and not _is_zaalnaam(t, zaalnaam):
        return t
    return _titel_uit_kaarttekst(knoop, zaalnaam)


def titel_uit_detailpagina(pagina, zaalnaam=""):
    """De titel van een concertpagina zelf: og:title, de eerste h1, of <title>."""
    kandidaten = []
    boom = maak_boom(pagina)
    hoofd = next((k for k in boom.knopen() if k.tag in ("main", "article")), None)
    if hoofd is not None:
        h1 = next((k for k in hoofd.knopen() if k.tag == "h1"), None)
        if h1 is not None:
            kandidaten.append(_tekst_zonder_labels(h1))
    m = re.search(r"<meta[^>]+property\s*=\s*[\"']og:title[\"'][^>]*>", pagina, re.I)
    if m:
        c = re.search(r"content\s*=\s*[\"']([^\"']*)[\"']", m.group(0), re.I)
        if c:
            kandidaten.append(html.unescape(c.group(1)).split("|")[0])
    for k in boom.knopen():
        if k.tag == "h1" and not _in_navigatie(k):
            kandidaten.append(_tekst_zonder_labels(k))
            break
    m = re.search(r"<title[^>]*>(.*?)</title>", pagina, re.I | re.S)
    if m:
        kandidaten.append(html.unescape(tekst(m.group(1))).split("|")[0])
    zn = norm(zaalnaam)
    for k in kandidaten:
        t = schoon_titel(zonder_datum(" ".join(k.split())))
        if not is_rommel_titel(t) and not _is_zaalnaam(t, zaalnaam):
            return t
    return None


def _in_navigatie(k):
    while k is not None:
        if k.tag in ("nav", "header", "footer"):
            return True
        k = k.ouder
    return False


def _detail_links(boom, basis_url, agenda_pad):
    """Alle links in de pagina die naar een concertpagina op dezelfde site lijken te gaan."""
    uit = {}
    for k in boom.knopen():
        if k.tag != "a" or not k.attrs.get("href") or _in_navigatie(k):
            continue
        u = urllib.parse.urljoin(basis_url, html.unescape(k.attrs["href"])).split("#")[0]
        pad = urllib.parse.urlsplit(u).path.rstrip("/")
        if (_domein(u) != _domein(basis_url) or GEEN_PAGINA.search(u) or GEEN_AGENDA_PAD.search(pad)
                or pad in ("", agenda_pad) or pad.count("/") < 1 or len(pad) < 3
                or pad.split("/")[-1].lower() in AGENDA_WOORDEN + ("nl", "fr", "en", "de", "free", "gratis", "all", "alle",
                                                                    "tous", "muziek", "music", "musique", "jazz", "klassiek")):
            continue
        uit.setdefault(u, []).append(k)
    return uit


def _hrefs_onder(knoop, basis_url):
    if knoop._links is not None:
        return knoop._links
    s = set()
    for k in [knoop] + list(knoop.knopen()):
        if k.tag == "a" and k.attrs.get("href"):
            s.add(urllib.parse.urljoin(basis_url, html.unescape(k.attrs["href"])).split("#")[0])
    knoop._links = s
    return s


def _zelfde_soort(a, b):
    """Twee links van hetzelfde soort (bv. /agenda/x en /agenda/y), niet een concert en een categorie-link."""
    pa = urllib.parse.urlsplit(a).path.strip("/").split("/")
    pb = urllib.parse.urlsplit(b).path.strip("/").split("/")
    return len(pa) == len(pb) and pa[:-1] == pb[:-1]


def lees_agenda_slim(pagina, pagina_url, zaal, vandaag, tot):
    """Geeft evenementen terug die uit een gewone agendapagina gelezen zijn."""
    boom = maak_boom(pagina)
    agenda_pad = urllib.parse.urlsplit(pagina_url).path.rstrip("/")
    links = _detail_links(boom, pagina_url, agenda_pad)
    if len(links) > 400:
        return []
    alle_detail = set(links)
    uit = []
    for url, knopen in links.items():
        link = knopen[0]
        kaart, k = None, link
        for _ in range(8):  # klim naar boven tot het kaartje een datum bevat
            if k.ouder is None or k.ouder.tag == "root":
                break
            ouder = k.ouder
            if any(h != url and _zelfde_soort(h, url) for h in _hrefs_onder(ouder, pagina_url) & alle_detail):
                break  # hoger bevat ook andere concerten: dit is niet meer een kaartje
            k = ouder
            if _datum_in_knoop(k, vandaag):
                kaart = k
                break
        if kaart is None:
            if _datum_in_knoop(link, vandaag):
                kaart = link
            else:
                continue
        tekst_kaart = kaart.tekst()
        if len(tekst_kaart) > 1500:
            continue
        datum, uur_attr = _datum_en_uur_in_knoop(kaart, vandaag)
        if not datum or not (vandaag <= datum <= tot):
            continue
        if GEANNULEERD.search(tekst_kaart[:300]):
            continue
        titel = _titel_in_knoop(kaart, knopen, url, zaal["Name"])
        titel_nodig = not titel
        if titel_nodig:
            titel = "?" + url  # tijdelijk: de titel wordt straks van de concertpagina zelf gelezen
        if zaal["Type"] != "Festival" and not titel_nodig and (
                (NIET_MUZIEK.search(tekst_kaart) and not MUZIEK.search(tekst_kaart))
                or (NIET_MUZIEK.search(titel + " " + url) and not MUZIEK.search(titel))):
            continue
        uur = uur_attr or zoek_uur(tekst_kaart if titel_nodig else tekst_kaart.replace(titel, " "))
        prijzen = [naar_getal(a or b) for a, b in PRIJS.findall(tekst_kaart)]
        prijzen = [p for p in prijzen if p is not None and 3 <= p < 1000]
        if not prijzen and GRATIS.search(tekst_kaart):
            prijzen = [0.0]
        uit.append({
            "titel": titel, "datum": datum, "einde": None, "uur": uur,
            "zaal": zaal["Name"], "stad": zaal["City"], "postcode": "",
            "prijs_min": min(prijzen) if prijzen else None, "prijs_max": max(prijzen) if prijzen else None,
            "uitverkocht": bool(UITVERKOCHT.search(tekst_kaart)),
            "url": url, "ticket_url": "", "artiesten": [] if titel_nodig else artiesten_uit_titel(titel),
            "festival": zaal["Type"] == "Festival" or bool(re.search(r"festival", titel, re.I)),
            "bron": "website", "geschat": True, "titel_nodig": titel_nodig,
            "muziek": bool(MUZIEK_KAART.search(tekst_kaart) or (not titel_nodig and MUZIEK.search(titel))),
        })
    return uit


def verrijk_uit_detailpagina(ev, max_tekst=4000, uitverkocht_lezen=True):
    """Prijs (en uitverkocht) van de concertpagina zelf, alleen uit het hoofdstuk (main/article)."""
    pagina = haal(ev["url"])
    if not pagina:
        return
    boom = maak_boom(pagina)
    hoofd = next((k for k in boom.knopen() if k.tag in ("main", "article")), None)
    if hoofd is None:
        return
    t = hoofd.tekst()[:max_tekst]
    if ev["prijs_min"] is None:
        prijzen = [naar_getal(a or b) for a, b in PRIJS.findall(t)]
        prijzen = [p for p in prijzen if p is not None and 3 <= p < 1000]
        if prijzen:
            ev["prijs_min"], ev["prijs_max"] = min(prijzen), max(prijzen)
        elif GRATIS.search(t):
            ev["prijs_min"] = ev["prijs_max"] = 0.0
    if uitverkocht_lezen and not ev["uitverkocht"] and UITVERKOCHT.search(t[:1500]):
        ev["uitverkocht"] = True


# --------------------------------------------------------------------------
# Een website doorzoeken
# --------------------------------------------------------------------------
def _domein(u):
    n = urllib.parse.urlsplit(u).netloc.lower()
    return n[4:] if n.startswith("www.") else n


def links(pagina, basis_url):
    for m in LINK_RE.finditer(pagina):
        href = html.unescape(m.group(1).strip())
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        u = urllib.parse.urljoin(basis_url, href).split("#")[0]
        if _domein(u) != _domein(basis_url) or GEEN_PAGINA.search(u):
            continue
        yield u, tekst(m.group(2)).lower()


def _echte_site(pagina, website):
    """Een oud domein dat de pagina van een nieuw domein toont (bv. handelsbeurs.be met alle links naar
    haconcerts.be): dan is het nieuwe domein de echte site."""
    eigen, ander = 0, {}
    for m in LINK_RE.finditer(pagina):
        u = urllib.parse.urljoin(website, html.unescape(m.group(1).strip()))
        if not u.startswith("http") or GEEN_PAGINA.search(u):
            continue
        d = _domein(u)
        if d == _domein(website):
            eigen += 1
        else:
            ander.setdefault(d, []).append(u)
    if eigen <= 2 and ander:
        d, lijst = max(ander.items(), key=lambda x: len(x[1]))
        if len(lijst) >= 5:
            return min(lijst, key=len)
    return website


PAGINA_QUERY = re.compile(r"([?&](?:[a-z0-9]+_)?(?:page|pagina|p|pg|paged)=)(\d+)", re.I)
PAGINA_PAD = re.compile(r"(/(?:page|pagina)/)(\d+)/?$", re.I)


def _zonder_paginanummer(u):
    # alleen het pad telt: '/nl/agenda?type[0]=event&page=2' hoort bij '/nl/agenda'
    return PAGINA_PAD.sub("", urllib.parse.urlsplit(u).path).rstrip("/").lower()


def volgende_paginas(pagina, url):
    """De andere pagina's van dezelfde agenda: '?page=2' ... '?page=22' of '/page/2/'."""
    url = EINDADRES.get(url, url)  # /agenda dat doorstuurt naar /nl/agenda: de links gaan uit van /nl/agenda
    basis = _zonder_paginanummer(url)
    sjablonen = {}
    for u, _ in links(pagina, url):
        m = PAGINA_QUERY.search(u) or PAGINA_PAD.search(urllib.parse.urlsplit(u).path)
        if m and _zonder_paginanummer(u) == basis:
            sjablonen[int(m.group(2))] = u
    if not sjablonen:
        return []
    hoogste = max(sjablonen)
    sjabloon = sjablonen[hoogste]
    # een keuzelijst 'ga naar pagina' (<select name="p54_page"> met <option>1..N</option>) kent het echte aantal
    m = PAGINA_QUERY.search(sjabloon)
    if m:
        naam = m.group(1)[1:-1]
        keuze = re.search(r'<select[^>]+name="%s"[^>]*>(.*?)</select>' % re.escape(naam), pagina, re.S)
        if keuze:
            nrs = [int(x) for x in re.findall(r'<option[^>]*value="(\d+)"', keuze.group(1))]
            hoogste = max([hoogste] + nrs)
    uit = []
    begin = 1 if 0 in sjablonen else 2  # Drupal telt vanaf 0: ?page=0 is de eerste pagina, ?page=1 de tweede
    for n in range(begin, min(hoogste, MAX_AGENDAPAGINAS) + 1):
        u = sjablonen.get(n)
        if not u:
            if PAGINA_QUERY.search(sjabloon):
                u = PAGINA_QUERY.sub(lambda m: m.group(1) + str(n), sjabloon, count=1)
            else:
                d = urllib.parse.urlsplit(sjabloon)
                u = urllib.parse.urlunsplit(d._replace(path=PAGINA_PAD.sub(lambda m: m.group(1) + str(n) + "/", d.path)))
        uit.append(u)
    return uit


def is_agenda_link(u, linktekst):
    pad = urllib.parse.urlsplit(u).path.lower()
    return any(w in pad for w in AGENDA_WOORDEN) or any(w in linktekst for w in AGENDA_WOORDEN)


GOK_PADEN = ("agenda", "programma", "concerten", "concerts", "nl/agenda", "fr/agenda", "en/agenda",
             "agenda-fr", "programme", "fr/programme", "events", "en/events", "kalender", "calendar",
             "line-up", "lineup", "nl/programma", "fr/concerts")


def doorzoek_site(zaal, vandaag, tot, browser=False):
    website = (zaal.get("Website") or "").strip()
    if not website:
        return [], "geen website in zalen.csv"
    if not website.startswith("http"):
        website = "https://" + website
    # In browsermodus worden de homepage en de agendapagina's door Chromium geladen;
    # de pagina's van de concerten zelf gewoon (die hebben meestal wel hun gegevens in de HTML).
    lijst_haal = haal_render if browser else haal

    # Een eigen lezer voor deze site (zie lezers.py)?
    import lezers
    eigen = lezers.lezer_voor(sys.modules[__name__], website)
    if eigen:
        functie, browser_nodig = eigen
        if browser_nodig and not browser:
            return [], "geen gegevens: de agenda wordt met JavaScript geladen"  # -> straks in browsermodus
        try:
            evs = [e for e in functie(sys.modules[__name__], zaal, vandaag, tot) if not weg_te_laten(e)]
        except Exception as e:
            print(f"     {zaal['Name']}: eigen lezer mislukt ({type(e).__name__}: {e})")
            evs = []
        if zaal["Type"] != "Festival":
            evs = [e for e in evs if not (NIET_MUZIEK.search(e["titel"]) and not MUZIEK.search(e["titel"]))]
        if evs:
            for e in evs:
                e["_herkomst"] = zaal["Name"]
            return evs, f"{len(evs)} gevonden (via eigen lezer" + (", browsermodus)" if browser else ")")

    start = lijst_haal(website)
    if start is None:
        return [], "website niet bereikbaar: " + FOUT.get(website, "onbekende fout")
    # Stuurt de site door naar een ander adres (bv. handelsbeurs.be -> haconcerts.be)? Dan verder vanaf daar.
    if website in EINDADRES and EINDADRES[website].startswith("http"):
        website = EINDADRES[website]
    website = _echte_site(start, website)
    if zaal["Type"] == "Festival":
        dagen = festival_dagen(festival_teksten([start]), vandaag)
        if not dagen:  # niet op de homepage: kijk op de pagina's tickets, info, line-up
            extra = []
            for u, lt in links(start, website):
                if re.search(r"(ticket|info|praktisch|pratique|practical|line-?up|festival|editie|edition)", urllib.parse.urlsplit(u).path + " " + lt, re.I) and u not in extra:
                    extra.append(u)
            # nieuwsberichten over de volgende editie ('/nieuws/ticketverkoop-voor-gmm-2027') eerst
            jaar_nu = int(vandaag[:4])
            extra.sort(key=lambda u: not any(int(j) > jaar_nu for j in re.findall(r"20\d\d", urllib.parse.urlsplit(u).path)))
            extra = extra[:4]
            dagen = festival_dagen(festival_teksten([start] + [lijst_haal(u) for u in extra]), vandaag)
        if dagen:
            FESTIVAL_DATA[zaal["Name"]] = dagen
        if MEER_NAMEN.search(tekst(start)):
            FESTIVAL_MEER.add(zaal["Name"])
        if dagen and _domein(website) not in GEDEELDE_DOMEINEN:
            namen = festival_namen(start, website, dagen, lijst_haal)
            if namen:
                FESTIVAL_NAMEN[zaal["Name"]] = namen

    gevonden = {}

    def neem(pagina, url, detail=False):
        n = 0
        evs = [d for d in json_ld(pagina) if is_evenement(d)]
        if not evs:
            evs = [d for d in microdata(pagina) if is_evenement(d)]
        for d in evs:
            ev = maak_evenement(d, url, "website", zaal)
            if not ev or not (vandaag <= (ev["einde"] or ev["datum"]) and ev["datum"] <= tot):
                continue
            if detail and len(evs) == 1 and not ev["uitverkocht"] and tekst_zegt_uitverkocht(pagina):
                ev["uitverkocht"] = True
            sleutel = (ev["datum"], ev["titel"].lower())
            oud = gevonden.get(sleutel)
            nieuw = voeg_samen(oud, ev) if oud else ev
            if detail:
                nieuw["url"] = ev["url"]  # de pagina van het concert zelf, niet de agenda
            gevonden[sleutel] = nieuw
            n += 1
        return n

    neem(start, website)
    agenda = []
    for u, lt in links(start, website):
        if is_agenda_link(u, lt) and u.rstrip("/") != website.rstrip("/") and u not in agenda:
            agenda.append(u)
    agenda.sort(key=lambda u: len(urllib.parse.urlsplit(u).path))
    agenda = agenda[:4]
    for u in reversed(lezers.AGENDA.get(_domein(website), [])):  # vast agenda-adres voor deze site
        if u in agenda:
            agenda.remove(u)
        agenda.insert(0, u)
    if not agenda:
        # Menu in JavaScript? Probeer de gebruikelijke adressen.
        for pad in GOK_PADEN:
            u = urllib.parse.urljoin(website.rstrip("/") + "/", pad)
            if lijst_haal(u):
                agenda.append(u)
                if len(agenda) >= 2:
                    break

    # Agenda's met meerdere pagina's: ook pagina 2, 3, ... (tot er geen hogere nummers meer opduiken)
    extra = []
    for a in list(agenda):
        pagina = lijst_haal(a)
        te_bekijken = [pagina] if pagina else []
        while te_bekijken and len(extra) < MAX_AGENDAPAGINAS * 2:
            p = te_bekijken.pop()
            nieuw = [u for u in volgende_paginas(p, a) if u not in agenda and u not in extra]
            if not nieuw:
                break
            extra.extend(nieuw)
            laatste = lijst_haal(nieuw[-1])  # de laatste pagina toont soms nog hogere nummers
            if laatste:
                te_bekijken.append(laatste)
    agenda += extra

    detail = []
    for a in agenda:
        pagina = lijst_haal(a)
        if not pagina:
            continue
        neem(pagina, a)
        a_pad = urllib.parse.urlsplit(a).path.rstrip("/")
        for u, lt in links(pagina, a):
            pad = urllib.parse.urlsplit(u).path.rstrip("/")
            dieper = a_pad and pad.startswith(a_pad + "/") and pad != a_pad
            lijkt_event = re.search(r"/(event|events|concert|concerts|agenda|programma|show|shows|spectacle|evenement)[s]?/[^/]+", pad, re.I)
            if (dieper or lijkt_event) and u not in detail and u not in agenda and u.rstrip("/") != website.rstrip("/"):
                detail.append(u)
    al_gekend = {e["url"].rstrip("/") for e in gevonden.values()}
    for u in [u for u in detail if u.rstrip("/") not in al_gekend][:MAX_DETAILPAGINAS]:
        pagina = haal(u)
        if pagina:
            neem(pagina, u, detail=True)

    manier = "schema.org-gegevens"
    pagina_urls = [(website, start)] + [(a, x) for a, x in ((a, lijst_haal(a)) for a in agenda) if x]
    paginas = [x for _, x in pagina_urls]

    def voeg_toe(lijst):
        for ev in lijst:
            if vandaag <= (ev["einde"] or ev["datum"]) and ev["datum"] <= tot:
                k = (ev["datum"], ev["titel"].lower())
                gevonden[k] = voeg_samen(gevonden[k], ev) if k in gevonden else ev

    # Niets gevonden? Probeer een iCal-agenda die op de site gelinkt staat.
    if not gevonden:
        icsen = []
        for x in paginas:
            for u in ics_links(x, website):
                if u not in icsen:
                    icsen.append(u)
        for u in icsen[:3]:
            t = haal(u)
            if t and "BEGIN:VCALENDAR" in t:
                voeg_toe(lees_ics(t, zaal, website))
        if gevonden:
            manier = "iCal-agenda"

    # Nog niets? WordPress-sites met de plugin 'The Events Calendar'.
    if not gevonden and re.search(r"wp-content|wp-json", start):
        voeg_toe(wordpress_agenda(website, zaal, vandaag, tot))
        if gevonden:
            manier = "WordPress-agenda"

    # Nog altijd niets? De slimme agendalezer (eerst de agendapagina's, dan de homepage).
    if not gevonden:
        for u, x in pagina_urls[1:] + pagina_urls[:1]:
            voeg_toe(lees_agenda_slim(x, u, zaal, vandaag, tot))
        if gevonden:
            manier = "agendalezer, automatisch gelezen"
            geopend = 0
            for k, e in list(gevonden.items()):
                if e.pop("titel_nodig", False):
                    pagina = haal(e["url"]) if geopend < MAX_TITELPAGINAS else None
                    geopend += 1
                    t = titel_uit_detailpagina(pagina, zaal["Name"]) if pagina else None
                    if not t:
                        del gevonden[k]
                        continue
                    e["titel"], e["artiesten"] = t, artiesten_uit_titel(t)
                    e["muziek"] = e.get("muziek") or bool(MUZIEK.search(t))
                    if zaal["Type"] != "Festival" and NIET_MUZIEK.search(t) and not MUZIEK.search(t):
                        del gevonden[k]
            if zaal["Type"] != "Festival":
                # Zelfde titel bij 4+ verschillende pagina's (bv. 'Bosbar' = naam van de zaal):
                # dan is het een label, en staat de echte naam in het webadres.
                tel = {}
                for e in gevonden.values():
                    tel[norm(e["titel"])] = tel.get(norm(e["titel"]), 0) + 1
                for k, e in list(gevonden.items()):
                    if tel.get(norm(e["titel"]), 0) >= 4:
                        t = titel_uit_url(e["url"])
                        if t and not is_rommel_titel(t) and norm(t) != norm(e["titel"]):
                            e["titel"], e["artiesten"] = t, artiesten_uit_titel(t)
                            if NIET_MUZIEK.search(t) and not MUZIEK.search(t):
                                del gevonden[k]
            zonder_prijs = [e for e in gevonden.values() if e["prijs_min"] is None]
            for e in zonder_prijs[:MAX_DETAILPAGINAS]:
                verrijk_uit_detailpagina(e, uitverkocht_lezen=zaal["Type"] != "Festival")
            lijst = list(gevonden.values())
            if len(lijst) >= 5 and sum(e["uitverkocht"] for e in lijst) >= 0.8 * len(lijst):
                for e in lijst:  # staat overal: waarschijnlijk een algemeen label, niet per concert
                    e["uitverkocht"] = False

    evs = [e for e in gevonden.values() if not weg_te_laten(e)]
    for e in evs:
        e["_herkomst"] = zaal["Name"]
    if browser:
        manier += ", browsermodus"
    if evs:
        status = f"{len(evs)} gevonden (via {manier})"
    elif any(lijkt_javascript_site(x) for x in paginas):
        status = "geen gegevens: de agenda wordt met JavaScript geladen"
    elif not agenda:
        status = "geen gegevens: geen agenda-pagina gevonden op de homepage"
    else:
        status = "geen gegevens: agenda gevonden, maar niet in een leesbare vorm (eigen lezer nodig)"
    return evs, status


# --------------------------------------------------------------------------
# Ticketmaster en UiTdatabank (alleen met sleutel)
# --------------------------------------------------------------------------
def maanden(vandaag, tot):
    a = vandaag
    while a <= tot:
        b = min(tot, (a.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1))
        yield a, b
        a = b + timedelta(days=1)


def ticketmaster(sleutel, vandaag, tot):
    uit = []
    for a, b in maanden(vandaag, tot):
        for pagina in range(5):  # Ticketmaster geeft max 1000 per zoekopdracht
            q = urllib.parse.urlencode({
                "apikey": sleutel, "countryCode": "BE", "classificationName": "music",
                "size": 200, "page": pagina, "sort": "date,asc",
                "startDateTime": f"{a}T00:00:00Z", "endDateTime": f"{b}T23:59:59Z"})
            data = haal_json("https://app.ticketmaster.com/discovery/v2/events.json?" + q, cache=True)
            time.sleep(0.25)
            if not data:
                break
            for e in data.get("_embedded", {}).get("events", []):
                ev = tm_evenement(e)
                if ev:
                    uit.append(ev)
            if pagina + 1 >= data.get("page", {}).get("totalPages", 0):
                break
    return uit


def tm_evenement(e):
    start = e.get("dates", {}).get("start", {})
    datum = start.get("localDate")
    if not datum:
        return None
    if e.get("dates", {}).get("status", {}).get("code") in ("cancelled", "postponed"):
        return None
    venue = (e.get("_embedded", {}).get("venues") or [{}])[0]
    prijzen = [p.get(k) for p in e.get("priceRanges", []) for k in ("min", "max") if p.get(k) is not None]
    artiesten = [a.get("name") for a in e.get("_embedded", {}).get("attractions", []) if a.get("name")]
    klassen = json.dumps(e.get("classifications", []))
    return {
        "titel": e.get("name", ""), "datum": datum, "einde": None,
        "uur": (start.get("localTime") or "")[:5] or None,
        "zaal": venue.get("name", ""), "stad": venue.get("city", {}).get("name", ""),
        "postcode": venue.get("postalCode", ""),
        "prijs_min": min(prijzen) if prijzen else None, "prijs_max": max(prijzen) if prijzen else None,
        "uitverkocht": False, "url": e.get("url", ""), "ticket_url": e.get("url", ""),
        "artiesten": artiesten or artiesten_uit_titel(e.get("name", "")),
        "festival": "festival" in (e.get("name", "") + klassen).lower(), "bron": "ticketmaster",
        "muziek": True,
    }


UIT_CONCERT = "0.50.4.0.0"   # UiT-type 'Concert'
UIT_FESTIVAL = "0.5.0.0.0"   # UiT-type 'Festival'


def uitdatabank(client_id, vandaag, tot):
    uit = []
    for term in (UIT_CONCERT, UIT_FESTIVAL):
        for a, b in maanden(vandaag, tot):
            begin = 0
            while True:
                q = urllib.parse.urlencode([
                    ("embed", "true"), ("limit", 50), ("start", begin), ("termIds[]", term),
                    ("dateFrom", f"{a}T00:00:00+01:00"), ("dateTo", f"{b}T23:59:59+01:00")])
                data = haal_json("https://search.uitdatabank.be/events/?" + q, headers={"x-client-id": client_id})
                if not data:
                    break
                leden = data.get("member", [])
                for d in leden:
                    uit.extend(uit_evenementen(d, term == UIT_FESTIVAL, a, b))
                begin += 50
                if not leden or begin >= min(data.get("totalItems", 0), 10000):
                    break
    return uit


def uit_evenementen(d, is_festival, a, b):
    titel = tekst(d.get("name"))
    vnaam, stad, post = lees_plaats(d.get("location"))
    prijzen = [naar_getal(p.get("price")) for p in d.get("priceInfo", []) if isinstance(p, dict)]
    prijzen = [p for p in prijzen if p is not None]
    beschikbaar = (d.get("bookingAvailability") or {}).get("type", "")
    uid = str(d.get("@id", "")).rstrip("/").split("/")[-1]
    url = tekst((d.get("bookingInfo") or {}).get("url")) or (f"https://www.uitinvlaanderen.be/agenda/e/-/{uid}" if uid else "")
    termen = " ".join(tekst(t.get("label")) for t in d.get("terms", []) if isinstance(t, dict))
    momenten = [(s.get("startDate"), s.get("endDate")) for s in d.get("subEvent", []) if isinstance(s, dict)]
    if not momenten or is_festival:
        momenten = [(d.get("startDate"), d.get("endDate"))]
    uit = []
    for s, e in momenten:
        datum, uur = lees_datum(s)
        eind, _ = lees_datum(e)
        if not datum or not (str(a) <= datum <= str(b) or (is_festival and eind and eind >= str(a) and datum <= str(b))):
            continue
        uit.append({
            "titel": titel, "datum": datum, "einde": eind if is_festival and eind and eind > datum else None,
            "uur": uur, "zaal": vnaam, "stad": stad, "postcode": post,
            "prijs_min": min(prijzen) if prijzen else None, "prijs_max": max(prijzen) if prijzen else None,
            "uitverkocht": beschikbaar == "Unavailable", "url": url, "ticket_url": url,
            "artiesten": lees_artiesten(d) or artiesten_uit_titel(titel),
            "festival": is_festival or "festival" in termen.lower(), "bron": "uitdatabank",
        })
    return uit


# --------------------------------------------------------------------------
# visit.brussels: de officiële Brusselse agenda. De lijst van events staat in hun sitemap; elke
# eventpagina bevat alle gegevens (data, zaal, prijzen). Hun API (verboden in robots.txt) gebruiken we niet.
# We nemen alleen concerten in zalen die we zelf nog niet lezen, zodat er niets dubbel komt.
# --------------------------------------------------------------------------
VB_CACHE = "visitbrussels_cache.json"
VB_MAX_NIEUW = 500  # zoveel eventpagina's per nacht maximaal opnieuw ophalen
VB_CONCERT = 1      # hoofdcategorie 'Concert'


def _vb_lees(pagina):
    m = re.search(r':event="([^"]+)"', pagina or "")
    if not m:
        return None
    try:
        e = json.loads(html.unescape(m.group(1)))
    except ValueError:
        return None
    if ((e.get("categories") or {}).get("main") or {}).get("id") != VB_CONCERT or e.get("is_canceled"):
        return {"concert": False}
    tr = e.get("translations") or {}
    t = tr.get("nl") or tr.get("fr") or tr.get("en") or {}
    plaats = e.get("place") or {}
    ptr = (plaats.get("translations") or {})
    p = ptr.get("nl") or ptr.get("fr") or ptr.get("en") or {}
    prijzen = [x.get("value") for x in e.get("prices") or [] if isinstance(x.get("value"), (int, float))]
    momenten = [(d.get("day"), (d.get("start") or "")[:5] or None, bool(d.get("is_soldout")))
                for d in e.get("dates") or [] if d.get("day") and not d.get("is_canceled")]
    return {"concert": True, "titel": t.get("name") or "", "website": t.get("website") or "",
            "zaal": p.get("name") or "", "zaal_website": p.get("website") or "",
            "stad": p.get("address_city") or p.get("city") or "Brussel",
            "postcode": str(p.get("address_zip") or p.get("zip") or p.get("address_postcode") or ""),
            "prijzen": prijzen, "gratis": bool(e.get("is_free")), "momenten": momenten[:40]}


def _woorden(x):
    x = unicodedata.normalize("NFKD", (x or "").lower())
    x = "".join(c for c in x if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", x)


def zaal_gekend(zalen):
    """Een test 'lezen we deze zaal al zelf?' op basis van website of naam (zodat er niets dubbel komt)."""
    eigen_dom = {_domein(z["Website"] if z["Website"].startswith("http") else "https://" + z["Website"])
                 for z in zalen if z.get("Website", "").strip()}
    eigen = [_woorden(re.sub(r"\(.*?\)", "", n)) for z in zalen for n in z["Name"].split("/")]
    eigen = [w for w in eigen if w]

    def test(naam, *websites):
        for w in websites:
            if w and _domein(w if w.startswith("http") else "https://" + w) in eigen_dom:
                return True
        zw = _woorden(naam)
        if not zw:
            return False
        for nw in eigen:
            if nw == zw:
                return True
            # 'De Vaartkapoen / Vk* concerts' bevat 'Vaartkapoen'; 'Palais des Beaux-Arts - Bozar' bevat 'Bozar'
            belangrijk = [w for w in nw if len(w) > 2 and w not in ("het", "les", "the", "des", "centre", "culturel", "cultuurcentrum")]
            if belangrijk and any(len(w) > 3 for w in belangrijk) and all(w in zw for w in belangrijk):
                return True
        return False
    return test


def visitbrussels(vandaag, tot, zalen):
    pad = os.path.join(MAP, VB_CACHE)
    try:
        with open(pad, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    kaart = haal("https://www.visit.brussels/nl/sitemap.0.xml") or ""
    grens = str(vandaag - timedelta(days=150))
    links = [(u, d) for u, d in re.findall(r"<loc>([^<]*/event-details?\.[^<]*)</loc>\s*<lastmod>([^<]+)", kaart)
             if d[:10] >= grens]
    nieuw = 0
    for u, d in links:
        if cache.get(u, {}).get("lastmod") == d:
            continue
        if nieuw >= VB_MAX_NIEUW:
            break  # de rest volgende nacht
        nieuw += 1
        cache[u] = {"lastmod": d, "ev": _vb_lees(haal(u))}
    geldig = {u for u, _ in links}
    cache = {u: c for u, c in cache.items() if u in geldig}
    try:
        with open(pad, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except OSError:
        pass
    gekend = zaal_gekend(zalen)

    def al_gekend(ev):
        return gekend(ev["zaal"], ev["zaal_website"], ev["website"])

    uit = []
    for u, c in cache.items():
        ev = c.get("ev") or {}
        if not ev.get("concert") or not ev.get("titel") or al_gekend(ev):
            continue
        prijzen = ev["prijzen"] or ([0.0] if ev["gratis"] else [])
        for dag, uur, vol in ev["momenten"]:
            if not (str(vandaag) <= dag <= str(tot)):
                continue
            uit.append({"titel": tekst(ev["titel"]), "datum": dag, "einde": None, "uur": uur,
                        "zaal": ev["zaal"] or "Brussel", "stad": ev["stad"], "postcode": ev["postcode"],
                        "prijs_min": min(prijzen) if prijzen else None, "prijs_max": max(prijzen) if prijzen else None,
                        "uitverkocht": vol, "url": ev["website"] or u, "ticket_url": "",
                        "artiesten": artiesten_uit_titel(tekst(ev["titel"])), "festival": False,
                        "bron": "visit.brussels", "geschat": False, "muziek": True})
    return uit, nieuw, len(links)


# --------------------------------------------------------------------------
# out.be: grote agenda voor Brussel en Wallonië. Lijst van events uit hun sitemap; elke eventpagina heeft
# schema.org-gegevens. Hun lijstpagina's met '?offset=' zijn verboden in robots.txt: die gebruiken we niet.
# --------------------------------------------------------------------------
OUT_CACHE = "outbe_cache.json"
OUT_MAX_NIEUW = 600


def _out_lees(pagina, url):
    ld = list(json_ld(pagina or ""))
    kruimel = [d for d in ld if isinstance(d, dict) and d.get("@type") == "BreadcrumbList"]
    concert = any("/c/concerts/" in str(((i.get("item") or {}).get("@id") or "")) for k in kruimel
                  for i in (k.get("itemListElement") or [])[:1] if isinstance(i, dict))
    if not concert:
        return {"concert": False}
    evs = [d for d in ld if isinstance(d, dict) and is_evenement(d)]
    if not evs:
        return {"concert": False}
    e = maak_evenement(evs[0], url, "out.be")
    if not e:
        return {"concert": False}
    e["muziek"] = True
    return {"concert": True, "ev": e}


def outbe(vandaag, tot, zalen):
    pad = os.path.join(MAP, OUT_CACHE)
    try:
        with open(pad, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    links = []
    for nr in range(1, 6):  # sitemap-events-1-4999.xml, -5000-9999.xml ...
        a = (nr - 1) * 5000 + (0 if nr > 1 else 1)
        b = nr * 5000 - 1
        kaart = haal(f"https://www.out.be/fr/sitemap-events-{a}-{b}.xml?v=2025.01")
        if not kaart:
            break
        links += re.findall(r"<loc>([^<]+)</loc>\s*<lastmod>([^<]+)", kaart)
    nieuw = 0
    for u, d in links:
        if cache.get(u, {}).get("lastmod") == d:
            continue
        if nieuw >= OUT_MAX_NIEUW:
            break
        nieuw += 1
        cache[u] = {"lastmod": d, **_out_lees(haal(u), u)}
    geldig = {u for u, _ in links}
    cache = {u: c for u, c in cache.items() if u in geldig}
    try:
        with open(pad, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except OSError:
        pass
    gekend = zaal_gekend(zalen)
    uit = []
    for c in cache.values():
        e = c.get("ev")
        if not c.get("concert") or not e or gekend(e.get("zaal", "")):
            continue
        if not (str(vandaag) <= e["datum"] <= str(tot)):
            continue
        if e.get("einde") and (date.fromisoformat(e["einde"]) - date.fromisoformat(e["datum"])).days > 3:
            continue  # een reeks over weken (elke vrijdag jazz ...): de echte data kennen we niet
        if re.search(r"\b(report[ée]|annul[ée]|uitgesteld|geannuleerd|cancell?ed|postponed)\b", e["titel"], re.I):
            continue
        uit.append(dict(e))
    return uit, nieuw, len(links)


# --------------------------------------------------------------------------
# Samenvoegen, nabijheid, bekendheid
# --------------------------------------------------------------------------
def norm(s):
    s = (s or "").lower()
    s = re.sub(r"[̀-ͯ]", "", unicodedata.normalize("NFKD", s))
    return re.sub(r"[^a-z0-9]+", "", s)


def voeg_samen(a, b):
    """Twee keer hetzelfde concert uit verschillende bronnen -> een."""
    c = dict(a)
    for k in ("uur", "zaal", "stad", "postcode", "einde", "ticket_url"):
        c[k] = a.get(k) or b.get(k)
    if a.get("prijs_min") is None:
        c["prijs_min"], c["prijs_max"] = b.get("prijs_min"), b.get("prijs_max")
    c["uitverkocht"] = a.get("uitverkocht") or b.get("uitverkocht")
    c["festival"] = a.get("festival") or b.get("festival")
    namen = list(a.get("artiesten") or [])
    for n in b.get("artiesten") or []:
        if norm(n) not in {norm(x) for x in namen}:
            namen.append(n)
    c["artiesten"] = namen
    if a.get("bron") != "website" and b.get("bron") == "website":
        c["url"] = b["url"]  # liefst de eigen site van de zaal
    c["bron"] = ", ".join(sorted(set(a["bron"].split(", ")) | set(b["bron"].split(", "))))
    c["geschat"] = bool(a.get("geschat") and b.get("geschat"))
    return c


def ontdubbel(evs):
    uit = {}
    for e in evs:
        plaats = norm(e.get("zaal"))[:10] or norm(e.get("stad"))[:10]
        eerste = norm((e.get("artiesten") or [e["titel"]])[0])[:16]
        k = (e["datum"], plaats, eerste)
        uit[k] = voeg_samen(uit[k], e) if k in uit else e
    per_url = {}
    for e in uit.values():
        u = (e.get("url") or "").rstrip("/")
        k = (e["datum"], u) if u else (e["datum"], id(e))
        per_url[k] = voeg_samen(per_url[k], e) if k in per_url else e
    return list(per_url.values())


BRUSSEL = {"brussel", "bruxelles", "brussels", "sintjoosttennode", "saintjossetennoode", "elsene", "ixelles",
           "vorst", "forest", "molenbeek", "sintjansmolenbeek", "molenbeeksaintjean", "schaerbeek", "schaarbeek",
           "etterbeek", "anderlecht", "sintgillis", "saintgilles", "jette", "laken", "laeken", "ukkel", "uccle",
           "oudergem", "auderghem", "evere", "ganshoren", "koekelberg", "watermaal", "watermaalbosvoorde",
           "sintlambrechtswoluwe", "woluwesaintlambert", "sintpieterswoluwe", "woluwesaintpierre",
           "neder-over-heembeek", "nederoverheembeek", "haren", "berchemsainteagathe", "sintagathaberchem"}
LEUVEN = {"leuven", "louvain", "heverlee", "kessello", "wilsele", "wijgmaal"}
ANTWERPEN = {"antwerpen", "antwerp", "anvers", "borgerhout", "merksem", "deurne", "berchem", "wilrijk",
             "hoboken", "ekeren", "berendrecht", "zandvliet"}
GENT = {"gent", "ghent", "gand", "ledeberg", "gentbrugge", "sintamandsberg", "mariakerke", "drongen",
        "wondelgem", "oostakker", "zwijnaarde", "sintdenijswestrem", "afsnee"}


def nabijheid(stad, postcode):
    """1 = Brussel, 2 = Leuven, 3 = Antwerpen, 4 = Gent, 5 = de rest."""
    try:
        p = int(re.sub(r"\D", "", str(postcode or ""))[:4])
    except ValueError:
        p = 0
    if 1000 <= p <= 1299:
        return 1
    if 3000 <= p <= 3012 or p == 3018:
        return 2
    if 2000 <= p <= 2180 or p in (2600, 2610, 2660):
        return 3
    if 9000 <= p <= 9052:
        return 4
    s = norm(re.split(r"[(,]", stad or "")[0])
    for groep, n in ((BRUSSEL, 1), (LEUVEN, 2), (ANTWERPEN, 3), (GENT, 4)):
        if s in groep or any(s.startswith(g) for g in groep if len(g) > 4):
            return n
    return 5


def lees_bekendheid_cache():
    pad = os.path.join(MAP, "bekendheid_cache.json")
    if os.path.exists(pad):
        with open(pad, encoding="utf-8") as f:
            return json.load(f)
    return {}


def bewaar_bekendheid_cache(c):
    with open(os.path.join(MAP, "bekendheid_cache.json"), "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=0)


def gelijk(a, b):
    a, b = norm(a), norm(b)
    return a == b or (min(len(a), len(b)) >= 5 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.88)


def deezer_info(naam):
    """Fans, foto en populairste nummer van een artiest op Deezer (geen sleutel nodig)."""
    data = haal_json("https://api.deezer.com/search/artist?limit=5&q=" + urllib.parse.quote(naam), cache=False)
    time.sleep(0.12)  # Deezer staat ~50 opvragingen per 5 seconden toe
    for a in (data or {}).get("data", []):
        if gelijk(a.get("name"), naam):
            info = {"fans": int(a.get("nb_fan") or 0), "foto": a.get("picture_medium") or None, "nummer": None,
                    "dz_id": a.get("id"), "dz_album": None}
            if info["foto"] and "/artist//" in info["foto"]:
                info["foto"] = None  # Deezer heeft geen foto, alleen een lege standaardafbeelding
            if a.get("id"):
                top = haal_json(f"https://api.deezer.com/artist/{a['id']}/top?limit=1", cache=False)
                time.sleep(0.12)
                nummers = (top or {}).get("data") or []
                if nummers:
                    info["nummer"] = nummers[0].get("title_short") or nummers[0].get("title")
                    info["dz_album"] = (nummers[0].get("album") or {}).get("id")
            return info
    return None


def lastfm_luisteraars(naam, sleutel):
    q = urllib.parse.urlencode({"method": "artist.getinfo", "artist": naam, "api_key": sleutel,
                                "format": "json", "autocorrect": 1})
    data = haal_json("https://ws.audioscrobbler.com/2.0/?" + q, cache=False)
    time.sleep(0.2)
    a = (data or {}).get("artist")
    if a and gelijk(a.get("name"), naam):
        return int(a.get("stats", {}).get("listeners") or 0)
    return None


def bekendheid(namen, sleutels):
    cache = lees_bekendheid_cache()
    nu = time.time()
    lastfm = sleutels.get("lastfm_api_key", "").strip()
    def verouderd(c):
        # ouder dan 30 dagen, of gekend op Deezer maar nog zonder foto/nummer (van voor die functie bestond)
        return nu - c.get("t", 0) > 30 * 86400 or (c.get("bron") == "Deezer" and "foto" not in c)
    te_doen = [n for n in namen if norm(n) and (norm(n) not in cache or verouderd(cache[norm(n)]))]
    print(f"  bekendheid opzoeken voor {len(te_doen)} artiesten ({len(namen) - len(te_doen)} al gekend)")
    for i, n in enumerate(te_doen, 1):
        info = deezer_info(n) or {}
        fans, bron = info.get("fans"), "Deezer"
        if fans is None and lastfm:
            fans, bron = lastfm_luisteraars(n, lastfm), "Last.fm"
        oud = cache.get(norm(n), {})
        cache[norm(n)] = {"fans": fans, "bron": bron if fans is not None else None, "t": nu,
                          "foto": info.get("foto"), "nummer": info.get("nummer"), "dz_album": info.get("dz_album")}
        if "genres" in oud and nu - oud.get("tg", 0) < 90 * 86400:
            cache[norm(n)].update(genres=oud["genres"], tg=oud["tg"], komiek=oud.get("komiek", False))
        if i % 50 == 0:
            print(f"    {i}/{len(te_doen)}")
            bewaar_bekendheid_cache(cache)
    bewaar_bekendheid_cache(cache)
    return cache


# --------------------------------------------------------------------------
# Genres: MusicBrainz (geen sleutel), anders het genre van het album op Deezer
# --------------------------------------------------------------------------
GEEN_GENRE = re.compile(r"^(belg|french|fran[cç]ais|british|english|american|usa|uk|german|dutch|nederland|flemish|vlaams|"
                        r"wallon|europe|seen live|male vocal|female vocal|vocalist|singer$|\d|favou?rite|awesome|"
                        r"spotify|deezer|under \d)", re.I)
KOMIEK = re.compile(r"comedy|comédie|humou?r|stand-?up|spoken word|cabaret|humoriste|theatre|théâtre|podcast|audiobook", re.I)


def musicbrainz_genres(naam):
    q = urllib.parse.urlencode({"query": f'artist:"{naam}"', "fmt": "json", "limit": 5})
    for poging in range(2):
        data = haal_json("https://musicbrainz.org/ws/2/artist/?" + q, headers={"User-Agent": MB_UA,
                         "Accept": "application/json"}, cache=False)
        time.sleep(1.1)  # MusicBrainz: maximaal 1 opvraging per seconde
        if data is not None:
            break
        time.sleep(2)
    for a in (data or {}).get("artists", []):
        if int(a.get("score", 0)) >= 90 and gelijk(a.get("name"), naam):
            tags = sorted((t for t in a.get("tags", []) if int(t.get("count", 0)) > 0),
                          key=lambda t: -int(t.get("count", 0)))
            namen = [t["name"].lower() for t in tags if not GEEN_GENRE.search(t["name"])]
            return namen[:4], any(KOMIEK.search(t["name"]) for t in tags[:3])
    return [], False


def deezer_genre(album_id):
    if not album_id:
        return []
    data = haal_json(f"https://api.deezer.com/album/{album_id}", cache=False)
    time.sleep(0.12)
    return [g.get("name", "").lower() for g in ((data or {}).get("genres") or {}).get("data", []) if g.get("name")][:2]


def genres(namen, cache):
    nu = time.time()
    te_doen = [n for n in namen if norm(n) in cache and "genres" not in cache[norm(n)]]
    if te_doen:
        print(f"  genres opzoeken voor {len(te_doen)} artiesten (MusicBrainz: ~1 per seconde)")
    for i, n in enumerate(te_doen, 1):
        c = cache[norm(n)]
        g, komiek = musicbrainz_genres(n)
        if not g and c.get("dz_album"):
            g = deezer_genre(c["dz_album"])
            komiek = komiek or any(KOMIEK.search(x) for x in g)
        c.update(genres=g, komiek=komiek, tg=nu)
        if i % 50 == 0:
            print(f"    {i}/{len(te_doen)}")
            bewaar_bekendheid_cache(cache)
    bewaar_bekendheid_cache(cache)


WIKI_MUZIEK = re.compile(r"band|group|groupe|groep|musician|singer|rapper|songwriter|DJ|disc jockey|composer|"
                        r"orchestra|ensemble|duo|trio|quartet|choir|musical|music|chanteu|musicien|zanger|"
                        r"rock|pop|jazz|hip hop|electronic|producer|pianist|guitarist|violinist|cellist", re.I)


def wikipedia_talen(namen, cache):
    """In hoeveel talen bestaat er een Wikipedia-pagina over de artiest? (Wikidata, geen sleutel)"""
    nu = time.time()
    te_doen = [n for n in namen if norm(n) in cache and nu - cache[norm(n)].get("tw", 0) > 120 * 86400]
    if te_doen:
        print(f"  Wikipedia opzoeken voor {len(te_doen)} artiesten (bekendheid)")
    kop = {"User-Agent": MB_UA, "Accept": "application/json"}
    for i, n in enumerate(te_doen, 1):
        q = urllib.parse.urlencode({"action": "wbsearchentities", "search": n, "language": "en", "type": "item",
                                    "limit": 7, "format": "json"})
        zoek = haal_json("https://www.wikidata.org/w/api.php?" + q, headers=kop, cache=False) or {}
        time.sleep(0.25)
        ids = [r["id"] for r in zoek.get("search", [])
               if gelijk(r.get("label") or (r.get("match") or {}).get("text"), n)
               and WIKI_MUZIEK.search(r.get("description") or "")][:3]
        talen = 0
        if ids:
            q = urllib.parse.urlencode({"action": "wbgetentities", "ids": "|".join(ids), "props": "sitelinks",
                                        "format": "json"})
            ent = haal_json("https://www.wikidata.org/w/api.php?" + q, headers=kop, cache=False) or {}
            time.sleep(0.25)
            for e in (ent.get("entities") or {}).values():
                links = e.get("sitelinks") or {}
                talen = max(talen, sum(1 for k in links if k.endswith("wiki") and k not in ("commonswiki", "specieswiki", "wikidatawiki", "metawiki")))
        cache[norm(n)].update(wiki=talen, tw=nu)
        if i % 100 == 0:
            print(f"    {i}/{len(te_doen)}")
            bewaar_bekendheid_cache(cache)
    bewaar_bekendheid_cache(cache)


def is_muziek(e):
    """Concert of niet: de site zegt het zelf, of een artiest is als muzikant gekend."""
    artiesten = e["artiesten"]
    if any(a.get("komiek") for a in artiesten) and not any(a.get("genres") and not a.get("komiek") for a in artiesten):
        return False
    if e.get("muziek") or e.get("bron") == "ticketmaster":
        return True
    for a in artiesten:
        if a.get("genres"):
            return True
        if a.get("bron") == "Deezer" and (a.get("fans") or 0) >= 100:
            return True
        if (a.get("wiki") or 0) >= 1:
            return True
    return False


# --------------------------------------------------------------------------
# Plaats: postcode of gemeente -> coördinaten (postcodes.json)
# --------------------------------------------------------------------------
STAD_ALIAS = {
    "brussels": "1000", "brussel": "1000", "bruxelles": "1000", "antwerp": "2000", "antwerpen": "2000", "anvers": "2000",
    "ghent": "9000", "gent": "9000", "gand": "9000", "liege": "4000", "luik": "4000", "luttich": "4000",
    "bruges": "8000", "brugge": "8000", "louvain": "3000", "leuven": "3000", "namen": "5000", "namur": "5000",
    "mons": "7000", "bergen": "7000", "mechelen": "2800", "malines": "2800", "ostend": "8400", "oostende": "8400",
    "ostende": "8400", "courtrai": "8500", "kortrijk": "8500", "hasselt": "3500", "charleroi": "6000",
    "sintjoosttennode": "1210", "saintjossetennoode": "1210", "molenbeek": "1080", "sintjansmolenbeek": "1080",
    "molenbeeksaintjean": "1080", "elsene": "1050", "ixelles": "1050", "schaarbeek": "1030", "schaerbeek": "1030",
    "vorst": "1190", "forest": "1190", "ukkel": "1180", "uccle": "1180", "etterbeek": "1040", "anderlecht": "1070",
    "sintgillis": "1060", "saintgilles": "1060", "oudergem": "1160", "auderghem": "1160", "jette": "1090",
    "laken": "1020", "laeken": "1020", "evere": "1140", "koekelberg": "1081", "ganshoren": "1083",
    "sintlambrechtswoluwe": "1200", "woluwesaintlambert": "1200", "sintpieterswoluwe": "1150",
    "woluwesaintpierre": "1150", "watermaalbosvoorde": "1170", "watermaelboitsfort": "1170",
    "sintagathaberchem": "1082", "berchemsainteagathe": "1082", "louvainlaneuve": "1348", "ottignies": "1340",
    "braineialleud": "1420", "brainelalleud": "1420", "arlon": "6700", "aarlen": "6700", "eupen": "4700",
    "verviers": "4800", "spa": "4900", "dour": "7370", "werchter": "3118", "dessel": "2480", "kiewit": "3500",
    "boom": "2850", "sintniklaas": "9100", "aalst": "9300", "genk": "3600", "turnhout": "2300", "lokeren": "9160",
    "dranouter": "8951", "lievegem": "9930", "ieper": "8900", "ypres": "8900", "roeselare": "8800", "tienen": "3300", "geel": "2440",
}
_POSTCODES = None


def postcodes():
    global _POSTCODES
    if _POSTCODES is None:
        _POSTCODES = {"pc": {}, "naam": {}}
        try:
            with open(os.path.join(MAP, "postcodes.js"), encoding="utf-8") as f:
                ruw = f.read()
                for pc, naam, lat, lon in json.loads(ruw[ruw.index("["):ruw.rindex("]") + 1]):
                    _POSTCODES["pc"].setdefault(pc, (lat, lon, naam))
                    _POSTCODES["naam"].setdefault(norm(naam), pc)
        except OSError:
            pass
    return _POSTCODES


def coordinaten(stad, postcode):
    """(lat, lon) voor een concert, of (None, None)."""
    p = postcodes()
    pc = re.sub(r"\D", "", str(postcode or ""))[:4]
    if pc in p["pc"]:
        return p["pc"][pc][:2]
    kandidaten = [stad or ""] + re.findall(r"\(([^)]+)\)", stad or "") + re.split(r"[,/(]", stad or "")
    kandidaten += [k.split()[0] for k in kandidaten if k.split()]
    for k in kandidaten:
        n = norm(k)
        pc = STAD_ALIAS.get(n) or p["naam"].get(n)
        if pc and pc in p["pc"]:
            return p["pc"][pc][:2]
    return None, None


# --------------------------------------------------------------------------
# Browsermodus: sites die hun agenda met JavaScript laden (Playwright + Chromium)
# --------------------------------------------------------------------------
_PW = {}


def browser_beschikbaar():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


MEER_KNOP = re.compile(r"^\s*(meer|toon meer|laad meer|meer laden|meer tonen|bekijk meer|load more|show more|see more|"
                       r"view more|more|voir plus|afficher plus|charger plus|plus)(?!\s+(info|infos|d.infos?|details|détails|lezen|over|about))(\s+[\w'’-]+){0,3}\s*[+↓…]?\s*$", re.I)


def haal_render(url):
    """De pagina zoals een browser ze toont (na JavaScript). Alleen vanuit de hoofdthread."""
    sleutel = "render:" + url
    pad = _cache_pad(sleutel)
    if os.path.exists(pad) and time.time() - os.path.getmtime(pad) < CACHE_UREN * 3600:
        with open(pad, encoding="utf-8", errors="replace") as f:
            return f.read()
    if not mag_ophalen(url):
        FOUT[url] = "robots.txt van de site verbiedt automatisch ophalen"
        return None
    if "browser" not in _PW:
        from playwright.sync_api import sync_playwright
        _PW["pw"] = sync_playwright().start()
        _PW["browser"] = _PW["pw"].chromium.launch(executable_path=os.environ.get("CHROME_PAD") or None)
        _PW["context"] = _PW["browser"].new_context(user_agent=UA, locale="nl-BE")
    pagina = _PW["context"].new_page()
    try:
        antwoord = pagina.goto(url, wait_until="domcontentloaded", timeout=30000)
        if antwoord is not None and antwoord.status >= 400:
            FOUT[url] = f"de site weigert met foutcode {antwoord.status}"
            return None
        try:
            pagina.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass
        hoogte = 0
        for _ in range(12):  # naar beneden scrollen: sommige agenda's laden dan meer
            pagina.mouse.wheel(0, 5000)
            pagina.wait_for_timeout(900)
            nieuw = pagina.evaluate("document.body.scrollHeight")
            if nieuw == hoogte:
                break
            hoogte = nieuw
        for _ in range(15):  # knoppen 'meer laden', 'toon meer voorstellingen', 'voir plus d'événements' ...
            knop = pagina.locator("button, [role=button], a[href='#'], a:not([href])").filter(has_text=MEER_KNOP).first
            if knop.count() == 0 or not knop.is_visible():
                break
            knop.click(timeout=3000)
            pagina.wait_for_timeout(1500)
        inhoud = pagina.content()
        if pagina.url and pagina.url.rstrip("/") != url.rstrip("/"):
            EINDADRES[url] = pagina.url
    except Exception as e:
        FOUT[url] = f"browsermodus mislukt ({type(e).__name__})"
        inhoud = None
    finally:
        pagina.close()
        time.sleep(WACHTTIJD)
    if inhoud:
        os.makedirs(CACHE_MAP, exist_ok=True)
        with open(pad, "w", encoding="utf-8") as f:
            f.write(inhoud)
    return inhoud


def sluit_browser():
    if "browser" in _PW:
        _PW["browser"].close()
        _PW["pw"].stop()
        _PW.clear()


# --------------------------------------------------------------------------
# Hoofdprogramma
# --------------------------------------------------------------------------
def groepeer_festivals(alle, zalen):
    """Een festival dat elke artiest als apart item geeft -> een item per festivaldag met alle artiesten."""
    per_naam = {z["Name"]: z for z in zalen}
    groepen, rest = {}, []
    for e in alle:
        z = per_naam.get(e.get("_herkomst"))
        if z and z["Type"] == "Festival" and not e.get("_lineup_zonder_dag"):
            groepen.setdefault((z["Name"], e["datum"]), []).append(e)
        else:
            rest.append(e)
    per_festival = {}
    for (naam, _), lijst in groepen.items():
        per_festival[naam] = per_festival.get(naam, 0) + len(lijst)
    for (naam, dag), lijst in groepen.items():
        if per_festival[naam] == 1:
            rest.append(lijst[0])
            continue
        z = per_naam[naam]
        artiesten, gezien = [], set()
        for e in lijst:
            for a in e["artiesten"]:
                if norm(a["naam"]) and norm(a["naam"]) not in gezien:
                    gezien.add(norm(a["naam"]))
                    artiesten.append(a)
        artiesten.sort(key=lambda a: -(a["fans"] or 0))
        mins = [e["prijs_min"] for e in lijst if e["prijs_min"] is not None]
        maxs = [e["prijs_max"] for e in lijst if e["prijs_max"] is not None]
        uren = sorted(e["uur"] for e in lijst if e.get("uur"))
        eerste = next((e for e in lijst if e.get("postcode")), lijst[0])
        website = (z.get("Website") or "").strip()
        rest.append({
            "titel": naam, "datum": dag, "einde": max((e["einde"] for e in lijst if e.get("einde")), default=None),
            "uur": uren[0] if uren else None,
            "zaal": naam, "stad": eerste.get("stad") or z["City"], "postcode": eerste.get("postcode") or "",
            "prijs_min": min(mins) if mins else None, "prijs_max": max(maxs) if maxs else None,
            "uitverkocht": all(e["uitverkocht"] for e in lijst),
            "url": website if website.startswith("http") else "https://" + website if website else lijst[0]["url"],
            "ticket_url": "", "artiesten": artiesten, "festival": True,
            "bron": ", ".join(sorted({b for e in lijst for b in e["bron"].split(", ")})),
            "geschat": any(e.get("geschat") for e in lijst), "_herkomst": naam,
        })
    return rest


def lees_sleutels():
    pad = os.path.join(MAP, "sleutels.json")
    if not os.path.exists(pad):
        return {}
    with open(pad, encoding="utf-8") as f:
        return {k: v for k, v in json.load(f).items() if isinstance(v, str)}


GEDEELDE_DOMEINEN = set()  # sites van een zaal die ook een festival organiseert (botanique.be): geen line-up raden


def lees_zalen():
    with open(os.path.join(MAP, "zalen.csv"), encoding="utf-8-sig") as f:
        zalen = [r for r in csv.DictReader(f) if r.get("Name")]
    soort = {}
    for z in zalen:
        if z.get("Website"):
            w = z["Website"] if z["Website"].startswith("http") else "https://" + z["Website"]
            soort.setdefault(_domein(w), set()).add(z["Type"] == "Festival")
    GEDEELDE_DOMEINEN.update(d for d, s in soort.items() if len(s) == 2)
    return zalen


BEWAAR_DAGEN = 7  # zo lang tonen we de laatst gevonden concerten van een site die tijdelijk niets geeft


def laatst_gevonden_aanvullen(alle, statussen, vandaag):
    """Ligt een site vandaag plat (of geeft ze niets), maar vonden we de voorbije 7 dagen wel concerten?
    Dan tonen we die nog, zodat ze niet even van de website verdwijnen. Bewaard in laatst_gevonden.json."""
    pad = os.path.join(MAP, "laatst_gevonden.json")
    try:
        with open(pad, encoding="utf-8") as f:
            bewaard = json.load(f)
    except (OSError, ValueError):
        bewaard = {}
    v = str(vandaag)
    per_site = {}
    for e in alle:
        per_site.setdefault(e.get("_herkomst"), []).append(e)
    for naam, st in list(statussen.items()):
        lijst = per_site.get(naam)
        if lijst:
            bewaard[naam] = {"run": v, "items": lijst}
            continue
        oud = bewaard.get(naam)
        if not oud or (vandaag - date.fromisoformat(oud["run"])).days > BEWAAR_DAGEN:
            continue
        nog = [e for e in oud["items"] if e.get("datum", "") >= v]
        if nog:
            alle.extend(nog)
            statussen[naam] = f"{st} — {len(nog)} concerten van {oud['run']} bewaard"
    # wat ouder is dan een maand mag weg
    bewaard = {n: b for n, b in bewaard.items() if (vandaag - date.fromisoformat(b["run"])).days <= 30}
    try:
        with open(pad, "w", encoding="utf-8") as f:
            json.dump(bewaard, f, ensure_ascii=False, default=str)
    except OSError:
        pass
    return alle


def main():
    vandaag = date.today()
    tot = vandaag + timedelta(days=DAGEN_VOORUIT)
    v, t = str(vandaag), str(tot)
    sleutels = lees_sleutels()
    zalen = lees_zalen()
    alle, rapport, statussen = [], [], {}
    per_naam = {z["Name"]: z for z in zalen}

    print(f"1/4  {len(zalen)} zalen en festivals uit zalen.csv doorzoeken (dit duurt even)...")
    met_site, gezien = [], {}
    for z in zalen:
        w = (z.get("Website") or "").strip()
        if not w:
            continue
        sleutel_w = _domein(w if w.startswith("http") else "https://" + w) + urllib.parse.urlsplit(w).path.rstrip("/")
        if sleutel_w in gezien:
            rapport.append(f"{z['Name']}: zelfde website als {gezien[sleutel_w]}, al meegeteld daar")
            print(f"     {z['Name']}: zelfde website als {gezien[sleutel_w]}, al meegeteld daar")
            continue
        gezien[sleutel_w] = z["Name"]
        met_site.append(z)
    with ThreadPoolExecutor(PARALLEL) as pool:
        for z, (evs, status) in zip(met_site, pool.map(lambda z: doorzoek_site(z, v, t), met_site)):
            alle.extend(evs)
            statussen[z["Name"]] = status
            print(f"     {z['Name']}: {status}")
    for z in zalen:
        if not (z.get("Website") or "").strip():
            rapport.append(f"{z['Name']}: geen website in zalen.csv")

    # Tweede ronde: lege sites opnieuw, nu in een echte (onzichtbare) browser
    def weinig(st):
        m = re.match(r"(\d+) gevonden", st)
        return st.startswith("geen gegevens") or (m and int(m.group(1)) <= 3)
    laatste = {}
    for e in alle:
        h = e.get("_herkomst")
        if h and e.get("datum", "") > laatste.get(h, ""):
            laatste[h] = e["datum"]
    grens = str(vandaag + timedelta(days=42))
    kort = [n for n, d in laatste.items() if d < grens and per_naam.get(n, {}).get("Type") != "Festival"]
    leeg = [z for z, st in statussen.items() if weinig(st)] + [n for n in kort if n in statussen and not weinig(statussen[n])]
    if leeg and browser_beschikbaar():
        print(f"     browsermodus: {len(leeg)} lege, bijna lege of te vroeg stoppende sites opnieuw proberen in Chromium...")
        for naam in leeg:
            z = per_naam[naam]
            try:
                evs, status = doorzoek_site(z, v, t, browser=True)
            except Exception as e:
                evs, status = [], f"browsermodus mislukt ({type(e).__name__})"
            oud = re.match(r"(\d+) gevonden", statussen[naam])
            if evs and len(evs) > (int(oud.group(1)) if oud else 0):
                alle.extend(evs)  # dubbels met de eerste ronde worden later samengevoegd
                statussen[naam] = status
                print(f"     {naam}: {status}")
        sluit_browser()
    elif leeg:
        print("     browsermodus overgeslagen (Playwright niet geïnstalleerd)")
    alle = laatst_gevonden_aanvullen(alle, statussen, vandaag)
    for naam, st in statussen.items():
        rapport.append(f"{naam}: {st}")

    print("2/4  Ticketmaster en UiTdatabank...")
    tm_sleutel = os.environ.get("TICKETMASTER_API_KEY", "").strip() or sleutels.get("ticketmaster_api_key", "").strip()
    if tm_sleutel:
        tm = ticketmaster(tm_sleutel, vandaag, tot)
        print(f"     Ticketmaster: {len(tm)}")
        rapport.append(f"[Ticketmaster]: {len(tm)} gevonden")
        alle.extend(tm)
    else:
        print("     Ticketmaster overgeslagen (geen sleutel)")
    uit_id = os.environ.get("UITDATABANK_CLIENT_ID", "").strip() or sleutels.get("uitdatabank_client_id", "").strip()
    if uit_id:
        ui = uitdatabank(uit_id, vandaag, tot)
        print(f"     UiTdatabank: {len(ui)}")
        rapport.append(f"[UiTdatabank]: {len(ui)} gevonden")
        alle.extend(ui)
    else:
        print("     UiTdatabank overgeslagen (geen client-id: secret UITDATABANK_CLIENT_ID of sleutels.json)")

    gelukt = {n for n, st in statussen.items() if re.match(r"\d+ gevonden", st)}
    try:
        vb, opgehaald, totaal = visitbrussels(vandaag, tot, [z for z in zalen if z["Name"] in gelukt])
        print(f"     visit.brussels: {len(vb)} concerten in andere zalen ({opgehaald} van {totaal} eventpagina's opnieuw gelezen)")
        rapport.append(f"[visit.brussels]: {len(vb)} concerten in zalen die we nog niet lazen")
        alle.extend(vb)
    except Exception as e:
        print(f"     visit.brussels mislukt ({type(e).__name__}: {e})")
    try:
        ob, opgehaald, totaal = outbe(vandaag, tot, [z for z in zalen if z["Name"] in gelukt])
        print(f"     out.be: {len(ob)} concerten in andere zalen ({opgehaald} van {totaal} eventpagina's opnieuw gelezen)")
        rapport.append(f"[out.be]: {len(ob)} concerten in zalen die we nog niet lazen")
        alle.extend(ob)
    except Exception as e:
        print(f"     out.be mislukt ({type(e).__name__}: {e})")
    try:
        fi = festivalinfo(zalen, vandaag)
        print(f"     festivalinfo.nl: data voor {fi['data']} festivals, {fi['geschat']} geschat op basis van vorig jaar, "
              f"namen voor {fi['namen']}, prijzen voor {fi['prijs']}")
        rapport.append(f"[festivalinfo.nl]: data {fi['data']}, geschat {fi['geschat']}, namen {fi['namen']}, prijzen {fi['prijs']}")
    except Exception as e:
        print(f"     festivalinfo.nl mislukt ({type(e).__name__}: {e})")
    alle = festival_namen_toevoegen(alle, zalen)
    alle = ontdubbel(alle)
    print(f"3/4  {len(alle)} concerten en festivals na ontdubbelen")
    namen = sorted({n for e in alle for n in e["artiesten"]})
    cache = bekendheid(namen, sleutels)
    genres(namen, cache)
    wikipedia_talen(namen, cache)

    for e in alle:
        e["artiesten"] = [{"naam": n, "fans": cache.get(norm(n), {}).get("fans"),
                           "bron": cache.get(norm(n), {}).get("bron"),
                           "foto": cache.get(norm(n), {}).get("foto"),
                           "nummer": cache.get(norm(n), {}).get("nummer"),
                           "genres": cache.get(norm(n), {}).get("genres") or [],
                           "wiki": cache.get(norm(n), {}).get("wiki") or 0,
                           "komiek": cache.get(norm(n), {}).get("komiek", False)} for n in e["artiesten"]]
    voor = len(alle)
    alle = [e for e in alle if is_muziek(e)]
    print(f"     geen muziek (comedy, theater, lezingen, ...): {voor - len(alle)} weggelaten")
    voor = len(alle)
    alle = groepeer_festivals(alle, zalen)
    if len(alle) < voor:
        print(f"     festival-line-ups samengevoegd: {voor} -> {len(alle)} items (een per festivaldag)")
    voor = len(alle)
    alle = festivals_aanvullen(alle, zalen, vandaag)
    print(f"     festivals: data gevonden voor {len(FESTIVAL_DATA)}, {len(alle) - voor} festivaldagen zonder line-up toegevoegd")
    for i, e in enumerate(sorted(alle, key=lambda e: (e["datum"], e["titel"]))):
        e["id"] = i
        e["lat"], e["lon"] = coordinaten(e.get("stad"), e.get("postcode"))
        if e["lat"] is None and e.get("_herkomst") in per_naam:
            e["lat"], e["lon"] = coordinaten(per_naam[e["_herkomst"]]["City"], "")
        e.pop("_herkomst", None)
        e.pop("muziek", None)
        for a in e["artiesten"]:
            a.pop("komiek", None)

    # festivals uit de lijst waarvoor geen datum gevonden werd: toch tonen
    gevonden_fest = {norm(e.get("zaal")) for e in alle if e["festival"]} | {norm(e["titel"]) for e in alle if e["festival"]}
    zonder_datum = []
    for z in zalen:
        if z["Type"] == "Festival" and not any(norm(z["Name"])[:10] in g for g in gevonden_fest if g):
            lat, lon = coordinaten(z["City"], "")
            zonder_datum.append({"titel": z["Name"], "stad": z["City"], "genre": z["Genre"],
                                 "url": z.get("Website", ""), "lat": lat, "lon": lon})

    # Controle: lijkt een agenda afgekapt? (laatste concert binnen 6 weken)
    laatste = {}
    for e in alle:
        if not e["festival"]:
            laatste.setdefault(e["zaal"], []).append(e["datum"])
    grens = str(vandaag + timedelta(days=42))
    controle = []
    for naam, st in sorted(statussen.items()):
        m = re.match(r"(\d+) gevonden", st)
        if m and per_naam[naam]["Type"] != "Festival" and int(m.group(1)) >= 5:
            data_z = [d for zaal_n, ds in laatste.items() if norm(naam)[:6] in norm(zaal_n) for d in ds]
            if data_z and max(data_z) < grens:
                controle.append(f"{naam}: agenda stopt al op {max(data_z)}, mogelijk niet alles gelezen")
    tm_alleen = sum(1 for e in alle if e.get("bron") == "ticketmaster")
    if tm_alleen:
        controle.append(f"{tm_alleen} concerten alleen via Ticketmaster gevonden (niet op de site van de zaal)")
    rapport += ["", "--- CONTROLE ---"] + (controle or ["niets verdachts"])

    try:
        from zoneinfo import ZoneInfo
        nu_be = datetime.now(ZoneInfo("Europe/Brussels"))
    except Exception:
        nu_be = datetime.now()
    data = {"gemaakt": nu_be.strftime("%Y-%m-%d %H:%M"), "evenementen": alle,
            "festivals_zonder_datum": zonder_datum,
            "bronnen": {"sites": len(met_site), "met_gegevens": sum(1 for st in statussen.values() if "gevonden" in st)}}
    with open(os.path.join(MAP, "data.js"), "w", encoding="utf-8") as f:
        f.write("window.CONCERTDATA = " + json.dumps(data, ensure_ascii=False) + ";\n")
    with open(os.path.join(MAP, "rapport.txt"), "w", encoding="utf-8") as f:
        f.write(f"Gemaakt: {data['gemaakt']}\n\n" + "\n".join(sorted(r for r in rapport[:rapport.index("--- CONTROLE ---") - 1]))
                + "\n\n" + "\n".join(rapport[rapport.index("--- CONTROLE ---"):]) + "\n")
    print(f"4/4  Klaar: {len(alle)} items in data.js. Open nu index.html.")
    print("     Per site wat er gevonden werd staat in rapport.txt.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nGestopt.")
