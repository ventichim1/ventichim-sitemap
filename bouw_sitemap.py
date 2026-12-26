"""Bouwt een hreflang-sitemap voor ventichim.be (Belgie) en ventichim.nl (Nederland).

Bron: de sitemap die Vendisto zelf maakt (https://www.ventichim.be/Sitemap/Google). Die koppelt elke
Nederlandstalige pagina al aan de Franse en Engelse versie, maar zet alles op www.ventichim.nl en zegt
niet voor welk land een adres bedoeld is. Dit script maakt daar per pagina een groep van vier adressen van:

    www.ventichim.be/nl/...  nl-BE   (ook x-default)
    www.ventichim.be/fr/...  fr      (alle Franstaligen: Belgie, Frankrijk, Luxemburg)
    www.ventichim.be/en/...  en
    www.ventichim.nl/nl/...  nl-NL

Elk adres in de groep noemt alle andere (zo wil Google het). Pagina's die niet (meer) bestaan, worden
eruit gelaten: Vendisto stuurt die met een 302 naar /Error/404. Elke taal wordt apart nagekeken: werkt de
Franse of Engelse versie niet (bv. adres langer dan 260 tekens, dan crasht de shop), dan valt alleen die
taal weg en blijft de rest van de groep staan (Search Console "Soft 404", 26-10-2026).

Gebruik:
    python bouw_sitemap.py            sitemap bouwen in .\\site, status van nieuwe adressen nakijken
    python bouw_sitemap.py --alles    status van alle adressen opnieuw nakijken
    python bouw_sitemap.py --geen-controle   niets nakijken (sneller, alleen om te testen)
"""

import argparse
import concurrent.futures
import datetime as dt
import json
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

BRON = "https://www.ventichim.be/Sitemap/Google"
BE = "https://www.ventichim.be"
NL = "https://www.ventichim.nl"
BASIS_URL = "https://sitemap.ventichim.be"
HIER = pathlib.Path(__file__).resolve().parent
UIT = HIER / "site"
STATUS = HIER / "status.json"
UA = "Mozilla/5.0 (compatible; VentichimSitemap/1.0; +https://www.ventichim.be)"
HERCONTROLE_NA_DAGEN = 7

# (host, taal) -> hreflang-code
CODES = {
    (BE, "nl"): "nl-BE",
    (BE, "fr"): "fr",
    (BE, "en"): "en",
    (NL, "nl"): "nl-NL",
}
TALEN = ("nl", "fr", "en")
# 07-11-2026: steekproef Search Console, .nl in het Frans 1 van 40 en in het Engels 0 van 40 geindexeerd. Die 12.600 adressen
# kosten Google alleen crawlwerk. www.ventichim.nl blijft de Nederlandse versie voor Nederland; FR en EN alleen nog op .be.
HOST_TALEN = {BE: ("nl", "fr", "en"), NL: ("nl",)}
# De home ontbreekt in de Vendisto-sitemap (nl) of staat er zonder vertaalkoppeling (fr, en).
HOME = {"lastmod": None, "nl": "/nl/home", "fr": "/fr/home", "en": "/en/home"}
WEG = re.compile(r"^/kennisbank-voorbeeld-")  # proefpagina's zonder taal, horen niet in Google


def haal(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8-sig")


def pad_van(url):
    return urllib.parse.urlsplit(url).path


def codeer(pad):
    """Pad URL-veilig maken (o.a. de ø in maten); bestaande %-codes blijven staan."""
    return urllib.parse.quote(pad, safe="/%-._~!$&'()*+,;=:@")


# Pagina's zonder menulink: Vendisto zet die niet in zijn eigen sitemap (22-12-2026).
MERKGIDSEN = [f"/nl/{m}-rookkanaal" for m in (
    "raab", "jeremias", "metaloterm", "ubbink", "burgerhout", "roccheggiani", "opsinox", "poujoulat")] + ["/nl/hvac-pro-shop-of-ventichim"] + [f"/nl/rookgasafvoer-{m}" for m in (
    "vaillant", "viessmann", "buderus", "bosch", "remeha", "atag", "bulex", "intergas", "de-dietrich", "acv", "nefit")]


def lees_bron(xml):
    """Geeft (groepen, losse) terug. groep = {taal: pad}, los = (pad, lastmod)."""
    groepen, losse = [], []
    for blok in re.findall(r"<url>.*?</url>", xml, flags=re.S):
        loc = re.search(r"<loc>([^<]+)</loc>", blok).group(1).strip()
        lm = re.search(r"<lastmod>([^<]+)</lastmod>", blok)
        lastmod = lm.group(1).strip() if lm else None
        alt = dict(re.findall(r'hreflang="([a-z]{2})"\s+href="([^"]+)"', blok))
        pad = pad_van(loc)
        if WEG.match(pad) or pad in (HOME["nl"], HOME["fr"], HOME["en"]):
            continue
        if all(t in alt for t in TALEN):
            groepen.append({"lastmod": lastmod, **{t: pad_van(alt[t]) for t in TALEN}})
        else:
            losse.append((pad, lastmod))
    groepen.insert(0, dict(HOME))
    return groepen, losse


def vraag(pad):
    """(statuscode, pad waarnaar doorverwezen wordt of None)."""

    class GeenVolgen(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(GeenVolgen)
    req = urllib.request.Request(BE + codeer(pad), headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=60) as r:
            return r.status, None
    except urllib.error.HTTPError as e:
        naar = e.headers.get("Location")
        return e.code, pad_van(urllib.parse.urljoin(req.full_url, naar)) if naar else None
    except Exception:
        return 0, None  # netwerkfout: later opnieuw proberen


def status_van(pad):
    """(code, nieuw pad of None). Vendisto stuurt een onbestaande pagina met 302 naar /Error/404, maar een verhuisde
    pagina met 302 naar haar nieuwe adres, terwijl de Vendisto-sitemap het oude adres blijft noemen (22-12-2026)."""
    code, naar = vraag(pad)
    if code in (301, 302) and naar and naar[:4] == pad[:4] and vraag(naar)[0] == 200:
        return 200, naar
    return code, None


def controleer(paden, alles):
    oud = json.loads(STATUS.read_text(encoding="utf-8")) if STATUS.exists() else {}
    nu = dt.datetime.now(dt.timezone.utc)
    te_doen = []
    for p in paden:
        r = oud.get(p)
        verlopen = r is None or alles or r["code"] == 0 or (
            nu - dt.datetime.fromisoformat(r["op"])).days >= HERCONTROLE_NA_DAGEN
        if verlopen:
            te_doen.append(p)
    print(f"status nakijken: {len(te_doen)} van {len(paden)} adressen", flush=True)
    # Een verbinding tegelijk: de webshop verdraagt geen parallelle crawl (07-11-2026).
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        for i, (p, (code, naar)) in enumerate(zip(te_doen, pool.map(status_van, te_doen)), 1):
            oud[p] = {"code": code, "op": nu.isoformat(timespec="seconds"), **({"naar": naar} if naar else {})}
            if i % 500 == 0:
                print(f"  {i}/{len(te_doen)}", flush=True)
    bewaard = {p: oud[p] for p in paden if p in oud}
    STATUS.write_text(json.dumps(bewaard, ensure_ascii=False, indent=0), encoding="utf-8")
    return {p: v["code"] for p, v in bewaard.items()}, {p: v["naar"] for p, v in bewaard.items() if v.get("naar")}


def verhuis(groepen, losse, naar):
    """Oude adressen door de nieuwe vervangen; elk adres hoogstens een keer, een pagina die niet verhuisde gaat voor."""
    gezien, g2, l2 = set(), [], []
    nieuw = lambda p: naar.get(p, p)
    eerst = lambda p: not (urllib.parse.unquote(p) in gezien or gezien.add(urllib.parse.unquote(p)))
    for g in sorted(groepen, key=lambda g: g["nl"] in naar):
        if eerst(nieuw(g["nl"])):
            g2.append({**g, **{t: nieuw(g[t]) for t in TALEN}})
    for p, lm in sorted(losse, key=lambda x: x[0] in naar):
        if eerst(nieuw(p)):
            l2.append((nieuw(p), lm))
    return g2, l2


_g = lambda nl: {"nl": nl, "fr": "/fr/" + nl[4:], "en": "/en/" + nl[4:]}
assert [g["nl"] for g in verhuis([_g("/nl/oud/a"), _g("/nl/b"), _g("/nl/oud/b"), _g("/nl/ouder/a")], [], {"/nl/oud/a": "/nl/a", "/nl/oud/b": "/nl/b", "/nl/ouder/a": "/nl/a"})[0]] == ["/nl/b", "/nl/a"]


def url_blok(loc, lastmod, links):
    regels = [f"<url><loc>{escape(loc)}</loc>"]
    if lastmod:
        regels.append(f"<lastmod>{escape(lastmod)}</lastmod>")
    for code, href in links:
        regels.append(f'<xhtml:link rel="alternate" hreflang="{code}" href="{escape(href)}"/>')
    regels.append("</url>")
    return "".join(regels)


KOP = ('<?xml version="1.0" encoding="UTF-8"?>\n'
       '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
       'xmlns:xhtml="http://www.w3.org/1999/xhtml">\n')


def bouw(groepen, losse):
    bestanden = {k: [] for k in CODES}
    for g in groepen:
        talen = g.get("talen", TALEN)
        paren = [(h, t) for h in (BE, NL) for t in talen if t in HOST_TALEN[h]]
        links = [(CODES[(h, t)], h + codeer(g[t])) for h, t in paren]
        links.append(("x-default", BE + codeer(g["nl"])))
        for h, t in paren:
            bestanden[(h, t)].append(url_blok(h + codeer(g[t]), g["lastmod"], links))
    # pagina's zonder vertaalkoppeling (vaste pagina's): alleen het paar Belgie/Nederland
    for pad, lastmod in losse:
        taal = pad.strip("/").split("/")[0] if pad.strip("/") else "nl"
        if taal not in TALEN:
            continue
        hosts = [h for h in (BE, NL) if taal in HOST_TALEN[h]]
        links = [(CODES[(h, taal)], h + codeer(pad)) for h in hosts]
        for h in hosts:
            bestanden[(h, taal)].append(url_blok(h + codeer(pad), lastmod, links))

    UIT.mkdir(exist_ok=True)
    namen = []
    for (h, t), blokken in bestanden.items():
        naam = f"sitemap-{'be' if h == BE else 'nl'}-{t}.xml"
        (UIT / naam).write_text(KOP + "\n".join(blokken) + "\n</urlset>\n", encoding="utf-8")
        namen.append((naam, len(blokken)))
    vandaag = dt.date.today().isoformat()
    index = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    index += [f"<sitemap><loc>{BASIS_URL}/{n}</loc><lastmod>{vandaag}</lastmod></sitemap>"
              for n, _ in namen]
    index.append("</sitemapindex>")
    (UIT / "sitemap_index.xml").write_text("\n".join(index) + "\n", encoding="utf-8")
    (UIT / "CNAME").write_text("sitemap.ventichim.be\n", encoding="utf-8")
    (UIT / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {BASIS_URL}/sitemap_index.xml\n",
                                    encoding="utf-8")
    (UIT / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>Ventichim sitemap</title>'
        '<p>Sitemap van <a href="https://www.ventichim.be">www.ventichim.be</a> en '
        '<a href="https://www.ventichim.nl">www.ventichim.nl</a>: '
        '<a href="sitemap_index.xml">sitemap_index.xml</a></p>\n', encoding="utf-8")
    (UIT / ".nojekyll").write_text("", encoding="utf-8")
    return namen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--alles", action="store_true", help="status van alle adressen opnieuw nakijken")
    ap.add_argument("--geen-controle", action="store_true", help="geen statuscontrole (test)")
    a = ap.parse_args()

    xml = haal(BRON)
    groepen, losse = lees_bron(xml)
    losse += [(p, "2026-12-22") for p in MERKGIDSEN if p not in {q for q, _ in losse}]
    print(f"bron: {len(groepen)} vertaalde pagina's, {len(losse)} losse pagina's")
    if len(groepen) < 1000:
        sys.exit("Te weinig pagina's in de Vendisto-sitemap; vorige versie blijft staan.")

    if not a.geen_controle:
        codes, naar = controleer([g[t] for g in groepen for t in TALEN] + [p for p, _ in losse], a.alles)
        voor = len(groepen)
        groepen = [g for g in groepen if codes.get(g["nl"]) == 200]
        losse = [(p, lm) for p, lm in losse if codes.get(p) == 200]
        print(f"weggelaten (bestaan niet meer): {voor - len(groepen)} vertaalde pagina's")
        kapot = []
        for g in groepen:
            g["talen"] = tuple(t for t in TALEN if codes.get(g[t]) == 200)
            kapot += [g[t] for t in TALEN if t not in g["talen"]]
        print(f"weggelaten vertalingen die niet werken: {len(kapot)}")
        for p in kapot:
            print(f"  {codes.get(p)} {p}")
        groepen, losse = verhuis(groepen, losse, naar)
        print(f"verhuisde adressen gevolgd: {len(naar)}")

    for naam, n in bouw(groepen, losse):
        print(f"{naam}: {n} adressen")


if __name__ == "__main__":
    main()
