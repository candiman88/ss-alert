"""
Zemes alerts: divi atsevišķi meklējumi mājas būvei.
  KURZEME - līdz 10 km no jūras, līdz 20 000 €
  RĪGA    - iezīmētā teritorija (Berģi, Langstiņi, Baltezers, Sunīši, Ādažu dienvidi), līdz 40 000 €
Avoti: ss.com sludinājumi + izsoles.ta.gov.lv. Apbūves iespēja: VZD saraksts pēc kadastra numura.
"""
import csv, io, json, math, os, re, statistics, time
from datetime import datetime
import requests
from bs4 import BeautifulSoup
import izsoles_alert as iz
from flip_alert import eur, n0, send_email

# ---------------- KONFIGURĀCIJA ----------------
KURZEME_MAX, KURZEME_KM = 20_000, 10
RIGA_MAX = 40_000
RIGA_NEAR_MAX = 55_000      # "tuvu mērķim": teritorijā, bet nedaudz dārgāk
RIGA_NEAR_KM = 6            # "tuvu mērķim": budžetā, bet līdz 6 km ārpus teritorijas
MIN_M2 = 500                # mazākus (mazdārziņus) neņem
MIN_BUILD_M2 = 500          # tik m2 jābūt dzīvojamā apbūves zonā
PRICE_DROP = 0.10           # par to pašu zemi raksta vēlreiz, ja cena krīt vismaz par 10%

KURZEME_SS = ["liepaja-and-reg", "ventspils-and-reg", "talsi-and-reg", "tukums-and-reg"]
RIGA_SS = ["riga-region", "riga"]
RIGA_PLACES = ["garkalne", "ādaž", "ropaž", "stopiņ", "berģi", "bukult", "brekši", "jugla", "mārkalne"]   # tikai šos vērts atvērt

# Iezīmētā teritorija no kartes (platums, garums)
RIGA_AREA = [
    (57.07222, 24.36415), (57.07018, 24.37079), (57.06767, 24.37396), (57.06186, 24.37598), (57.05715, 24.3806), (57.04788, 24.38147),
    (57.04206, 24.37743), (57.03122, 24.35751), (57.02163, 24.35145), (57.00669, 24.36935), (57.00197, 24.38291), (56.99033, 24.39619),
    (56.98278, 24.39532), (56.97664, 24.38666), (56.97192, 24.37108), (56.96672, 24.36473), (56.96641, 24.35116), (56.96216, 24.31739),
    (56.96782, 24.29806), (56.979, 24.2995), (56.98766, 24.2943), (56.99175, 24.26717), (56.99694, 24.25649), (57.01094, 24.25476),
    (57.01707, 24.24668), (57.02147, 24.24581), (57.02933, 24.26082), (57.04474, 24.27843), (57.05212, 24.30065), (57.05903, 24.30094),
    (57.06468, 24.2969), (57.07144, 24.29806), (57.07332, 24.30873), (57.07332, 24.31941), (57.07081, 24.33096), (57.07254, 24.34452),
    (57.07144, 24.35232)]

# Kurzemes krasta līnija: Lietuvas robeža - Kolka - Tukuma puse (Natural Earth, precizitāte ap 0,5 km)
COAST = [
    (56.0731, 21.0548), (56.0782, 21.0512), (56.1154, 21.044), (56.1474, 21.0296), (56.2099, 20.9828), (56.2319, 20.972),
    (56.2538, 20.9684), (56.2589, 20.972), (56.2791, 20.9792), (56.291, 20.9828), (56.3011, 20.9828), (56.3112, 20.9828),
    (56.3501, 20.972), (56.3703, 20.9684), (56.3889, 20.972), (56.4041, 20.9792), (56.4176, 20.9936), (56.4261, 20.9972),
    (56.4345, 21.0044), (56.4463, 21.0044), (56.4649, 21.0044), (56.475, 21.0116), (56.4919, 21.0044), (56.5105, 21.0008),
    (56.5206, 21.008), (56.5105, 21.026), (56.5004, 21.0296), (56.4733, 21.0368), (56.4615, 21.044), (56.448, 21.0296),
    (56.4446, 21.0368), (56.4429, 21.044), (56.4277, 21.044), (56.421, 21.044), (56.4075, 21.0296), (56.3906, 21.0548),
    (56.3872, 21.062), (56.3889, 21.0692), (56.3957, 21.0764), (56.4024, 21.08), (56.4244, 21.0692), (56.4413, 21.0656),
    (56.4581, 21.0692), (56.47, 21.0728), (56.4767, 21.0692), (56.4936, 21.062), (56.5037, 21.0584), (56.5105, 21.0512),
    (56.5155, 21.0476), (56.524, 21.0296), (56.5274, 21.0188), (56.5274, 21.0116), (56.5307, 21.0044), (56.5375, 20.9972),
    (56.5493, 20.9936), (56.5527, 20.9936), (56.5578, 21.0008), (56.5983, 21.0116), (56.6557, 21.0476), (56.6895, 21.0584),
    (56.7739, 21.0656), (56.7942, 21.062), (56.8127, 21.0548), (56.8296, 21.0512), (56.8465, 21.0656), (56.8769, 21.1484),
    (56.8853, 21.1556), (56.9073, 21.224), (56.9191, 21.242), (56.9495, 21.278), (56.9563, 21.2888), (56.9596, 21.2996),
    (56.9732, 21.3284), (56.99, 21.3608), (57.0086, 21.3824), (57.0373, 21.4004), (57.0728, 21.4148), (57.1133, 21.4148),
    (57.1251, 21.4112), (57.1521, 21.4004), (57.1623, 21.404), (57.1758, 21.4112), (57.1842, 21.4148), (57.2501, 21.4112),
    (57.2703, 21.4148), (57.2889, 21.422), (57.3058, 21.4328), (57.3193, 21.4508), (57.3261, 21.4652), (57.3328, 21.4796),
    (57.3869, 21.5192), (57.4392, 21.5876), (57.5557, 21.6992), (57.5743, 21.728), (57.5861, 21.7712), (57.5929, 21.9548),
    (57.5996, 21.998), (57.657, 22.196), (57.7431, 22.484), (57.7499, 22.5272), (57.7499, 22.5488), (57.7533, 22.5596),
    (57.7567, 22.574), (57.76, 22.5848), (57.7583, 22.5992), (57.755, 22.61), (57.7533, 22.61), (57.7516, 22.6064),
    (57.7431, 22.5992), (57.706, 22.592), (57.6655, 22.5884), (57.6452, 22.592), (57.63, 22.5992), (57.5861, 22.6568),
    (57.4814, 22.88), (57.4324, 22.952), (57.3953, 23.0312), (57.3784, 23.0816), (57.3733, 23.1176), (57.37, 23.1284),
    (57.3632, 23.132), (57.3531, 23.132), (57.343, 23.1392), (57.3193, 23.1608), (57.3142, 23.1644), (57.2974, 23.1752),
    (57.2771, 23.1824), (57.2433, 23.1896), (57.2248, 23.2004), (57.2163, 23.2148), (57.2062, 23.222), (57.115, 23.2508),
    (57.0981, 23.2616), (57.093, 23.276), (57.0897, 23.294), (57.0593, 23.3408), (57.0407, 23.4236), (57.0306, 23.51),
    (57.0255, 23.5208), (56.9867, 23.5712), (56.9816, 23.5784), (56.9799, 23.5856), (56.9715, 23.6324)]

RESIDENTIAL = {"DzS": "savrupmājas", "DzM": "mazstāvu dzīvojamā", "DzD": "daudzstāvu dzīvojamā", "JC": "jaukta centra"}
OTHER = {"L": "lauksaimniecības", "M": "meža", "R": "ražošanas", "P": "publiskā", "TR": "transporta", "TA": "tehniskā",
         "DA": "dabas un apstādījumu", "Ū": "ūdeņu"}
FZ_API = "https://data.gov.lv/dati/api/3/action/package_show?id=fz-skelumi"
STATE_FILE = "seen_land.json"
SS = "https://www.ss.com"
clean = iz.clean


# ---------------- ĢEOGRĀFIJA ----------------
def km(p, q):
    return math.hypot((p[1] - q[1]) * 111.32 * math.cos(math.radians(p[0])), (p[0] - q[0]) * 110.57)


def line_km(p, line):
    k, best = 111.32 * math.cos(math.radians(p[0])), 1e9
    for (a, o), (a2, o2) in zip(line, line[1:]):
        x, y, dx, dy = (o - p[1]) * k, (a - p[0]) * 110.57, (o2 - o) * k, (a2 - a) * 110.57
        t = 0 if dx == dy == 0 else max(0, min(1, -(x * dx + y * dy) / (dx * dx + dy * dy)))
        best = min(best, math.hypot(x + t * dx, y + t * dy))
    return best


def inside(p, poly):
    r = False
    for (a, o), (a2, o2) in zip(poly, poly[1:] + poly[:1]):
        if (a > p[0]) != (a2 > p[0]) and p[1] < (o2 - o) * (p[0] - a) / (a2 - a) + o:
            r = not r
    return r


def area_km(p):
    return 0.0 if inside(p, RIGA_AREA) else line_km(p, RIGA_AREA + RIGA_AREA[:1])


def geocode(parts, cache):
    """OpenStreetMap: iela -> ciems -> pagasts. Atgriež (koordinātas, precizitāte)."""
    street, village, parish = parts
    tries = [(f"{street}, {village}, Latvia", "iela")] if street and village else []
    tries += [(f"{village}, {parish}, Latvia", "ciems")] if village else []
    tries += [(f"{village}, Latvia", "ciems")] if village else []
    tries += [(f"{parish}, Latvia", "pagasts")] if parish else []
    for q, level in tries:
        q = q.replace("pag.", "pagasts").replace("nov.", "novads")
        if q not in cache:
            time.sleep(1.2)
            try:
                r = requests.get("https://nominatim.openstreetmap.org/search", timeout=30,
                                 params={"q": q, "format": "json", "limit": 1, "countrycodes": "lv"},
                                 headers={"User-Agent": "ss-alert personal land search"})
                r.raise_for_status()
                j = r.json()
                cache[q] = [float(j[0]["lat"]), float(j[0]["lon"])] if j else None
            except (requests.RequestException, ValueError, KeyError):
                continue            # neieraksta kešā, mēģinās citreiz
        if cache[q]:
            return tuple(cache[q]), level
    return None, None


# ---------------- APBŪVES ZONAS (VZD) ----------------
def load_zones(text=None):
    if text is None:
        res = requests.get(FZ_API, headers={"User-Agent": "Mozilla/5.0"}, timeout=60).json()["result"]["resources"]
        urls = [x["url"] for x in res if re.search(r"apbuves_funkcionala_zona_\d+\.csv$", x["url"])]
        r = requests.get(sorted(urls, key=lambda u: re.search(r"(\d\d)(\d\d)(\d{4})\.csv$", u).group(3, 2, 1))[-1],
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=180)
        r.raise_for_status()
        text = r.content.decode("utf-8-sig")
    zones, covered = {}, {}
    for x in csv.DictReader(io.StringIO(text)):
        cad = x["ZvKadApz"].zfill(11)       # Rīgai datnē pazūd sākuma nulle
        z = zones.setdefault(cad, {})
        z[x["Fz"]] = z.get(x["Fz"], 0) + float(x["FzPlat"])
        if x["Fz"] in RESIDENTIAL:
            covered.setdefault(cad[:4], set()).add(cad)
    if len(zones) < 50_000:
        raise RuntimeError("VZD apbūves zonu saraksts ir aizdomīgi mazs")
    return zones, {k for k, v in covered.items() if len(v) >= 50}     # pagasti ar īstu digitālo plānu


def buildability(cads, zones, covered):
    """-> (kārta, simbols, paskaidrojums); mazāka kārta = labāk"""
    if not cads:
        return 3, "⚪", "sludinājumā nav kadastra numura, prasi pārdevējam"
    hit = next((c for c in cads if c in zones), None)
    if hit:
        z = zones[hit]
        res = {k: v for k, v in z.items() if k in RESIDENTIAL}
        names = ", ".join(f"{RESIDENTIAL.get(k) or OTHER.get(k, k)} ({k}) {n0(v)} m²" for k, v in sorted(z.items(), key=lambda t: -t[1]))
        if sum(res.values()) >= MIN_BUILD_M2:
            return 0, "🟢", f"dzīvojamās apbūves zona, būvju nav: {names}"
        return 2, "🟡", f"dzīvojamās zonas nav vai ir par maz: {names}. Lauku zemē dažkārt atļauj viensētu"
    if any(c[:4] in covered for c in cads):
        return 4, "🟠", "nav neapbūvēto apbūves zemju sarakstā: vai nu tur jau ir būve, vai zona māju neparedz"
    return 1, "🟡", "šim pagastam zonu dati nav pieejami, jāskatās geolatvija.lv"


# ---------------- SS.COM ----------------
def parse_area(t):
    m = re.search(r"(\d[\d ]*(?:[.,]\d+)?)\s*(m²|m2|ha)", t)
    if not m:
        return None
    v = m.group(1).replace(" ", "")
    if m.group(2) == "ha":
        return float(v.replace(",", ".")) * 10_000
    return float(re.sub(r"[.,](?=\d{3}\b)", "", v).replace(",", "."))


def parse_price(t):
    m = re.search(r"(\d[\d ,.]*)\s*€", t)
    if not m or re.search(r"€\s*/", t):          # īre u.c.
        return None
    return int(re.sub(r"\D", "", re.sub(r"[.,]\d{2}$", "", m.group(1).strip())) or 0) or None


def parse_ss_list(html):
    out = []
    for tr in BeautifulSoup(html, "html.parser").find_all("tr", id=re.compile(r"^tr_\d+$")):
        a = tr.find("a", href=re.compile(r"/msg/.+\.html"))
        txt = [clean(td.get_text(" ")) for td in tr.find_all("td")]
        if a and txt:
            out.append({"id": tr["id"][3:], "url": SS + a["href"] if a["href"].startswith("/") else a["href"],
                        "price": parse_price(txt[-1]), "row": " ".join(txt[1:]).lower()})
    return out


def scrape_ss(region):
    ads, base = {}, f"{SS}/lv/real-estate/plots-and-lands/{region}/all/sell/"
    for page in range(1, 80):
        rows = parse_ss_list(iz.get(base + ("" if page == 1 else f"page{page}.html")))
        if not [r for r in rows if r["id"] not in ads]:
            break
        ads.update((r["id"], r) for r in rows)
    print(f"ss.com {region}: {len(ads)} sludinājumi")
    if not ads:
        raise RuntimeError(f"ss.com {region}: 0 sludinājumu - mainījies lapas izkārtojums?")
    return list(ads.values())


def find_cads(text):
    c = re.findall(r"(?<!\d)(\d{4}[ -]?\d{3}[ -]?\d{4})(?!\d)", text)
    c = [re.sub(r"\D", "", x) for x in c]
    return list(dict.fromkeys(x for x in c if re.match(r"0[1-9]|[1-9]\d", x) and not re.match(r"371", x)))


def parse_ss_ad(html, ad):
    soup = BeautifulSoup(html, "html.parser")
    f, tds = {}, soup.find_all("td")
    for a, b in zip(tds, tds[1:]):
        k = clean(a.get_text(" "))
        if k.endswith(":") and len(k) < 40:
            f.setdefault(k[:-1].lower(), re.sub(r"\s*\[.*$|\s*Karte\s*$", "", clean(b.get_text(" "))).strip(" -"))
    m = re.search(r"[?&;]c=\s*(5[5-8]\.\d+)[,%C2 ]+\s*(2[0-8]\.\d+)", html)      # kartes saite sludinājumā
    msg = soup.find(id="msg_div_msg")
    if msg:
        for t in msg.find_all(["table", "script"]):
            t.extract()
    text = clean((msg or soup).get_text(" "))
    kad = next((v for k, v in f.items() if "kadastr" in k), "")
    return dict(ad, src="ss.com", m2=parse_area(f.get("platība", "")) or parse_area(ad["row"]),
                use=f.get("pielietojums", ""), cads=find_cads(kad + " " + text), text=text,
                parts=(f.get("iela", ""), f.get("ciems", ""), f.get("pilsēta/pagasts") or f.get("rajons") or f.get("pilsēta, rajons", "")),
                pos=(float(m.group(1)), float(m.group(2))) if m else None, level="karte" if m else None)


# ---------------- IZSOLES ----------------
def scrape_iz(seen, now):
    out = []
    for r in iz.scrape_auctions():
        t = r["title"].lower()
        if not r["real_estate"] or "iz" + r["id"] in seen or re.search(r"nomas ties|dzīvok|\d+\w? ?- ?\d+\w?,", t):
            continue
        html = iz.get(f"{iz.IZS}/izsole/{r['id']}")
        d = iz.parse_detail(html, r)
        text = clean(BeautifulSoup(html, "html.parser").get_text(" "))
        low, price = text.lower(), max(d["start"] or 0, d["bid"] or 0)
        land = re.search(r"zemes (?:gabal|vienīb|īpašum)|neapbūvēt|kas sastāv no zemes", low)
        if (d["is_flat"] or d["partial"] or not land or not price or "nomas ties" in low
                or not d["deadline"] or d["deadline"] < now):
            out.append({"id": "iz" + r["id"], "skip": True})
            continue
        m = re.search(r"(5[5-8]\.\d{3,})\s*,\s*(2[0-8]\.\d{3,})", text)
        a = re.search(r"platīb\w*[^\d]{0,25}(\d[\d ]*(?:[.,]\d+)?\s*(?:m²|m2|ha))", low)
        built = bool(re.search(r"dzīvojam\w+ (?:māj|ēk)|(?:un|ar) (?:\w+ )?(?:būv|ēk)\w+", low))
        out.append({"id": "iz" + r["id"], "url": d["url"], "price": round(price), "src": "izsole", "m2": parse_area(a.group(1)) if a else None,
                    "use": "ar ēkām" if built else "", "cads": find_cads(text), "text": text, "row": "", "title": r["title"],
                    "parts": ("", "", r["title"].split(",")[-1].strip()), "pos": (float(m.group(1)), float(m.group(2))) if m else None,
                    "level": "karte" if m else None, "deadline": d["deadline"]})
    return out


# ---------------- ATLASE ----------------
def dune_note(dist, level):
    if dist < 0.8 and level in ("karte", "iela"):
        return "🔴", f"ap {dist:.1f} km no jūras: var būt krasta kāpu aizsargjoslā, kur jaunas mājas pārsvarā aizliegtas"
    if dist < 1.5 or (dist < 3 and level != "karte"):
        return "⚠️", "tuvu jūrai, pārbaudi, vai nav krasta kāpu aizsargjoslā"
    return "", ""


def features(text):
    low = text.lower()
    pats = {"elektrība": r"elektr", "ūdens": r"ūdensvad|ūdens|aka\b|urbum|dziļurb", "kanalizācija": r"kanaliz|septi", "gāze": r"\bgāz",
            "piebraucamais ceļš": r"piebrau|ceļš|asfalt", "mežs/priedes": r"priež|priedes|mežs|mež[aā]"}
    return [k for k, p in pats.items() if re.search(p, low)]


def classify(a):
    """-> 'kurzeme' | 'riga' | 'riga_near' | None"""
    if not a["price"] or (a["m2"] and a["m2"] < MIN_M2) or not a["pos"]:
        return None
    if a["pos"][1] < 23.65:
        a["dist"] = line_km(a["pos"], COAST)
        return "kurzeme" if a["price"] <= KURZEME_MAX and a["dist"] <= KURZEME_KM else None
    a["dist"] = area_km(a["pos"])
    # ja zināms tikai ciems, tā centrs var būt nedaudz ārpus līnijas
    if a["dist"] <= (0.1 if a["level"] in ("karte", "iela") else 0.7):
        return "riga" if a["price"] <= RIGA_MAX else "riga_near" if a["price"] <= RIGA_NEAR_MAX else None
    return "riga_near" if a["price"] <= RIGA_MAX and a["dist"] <= RIGA_NEAR_KM else None


# ---------------- E-PASTS ----------------
def card(a, group):
    order, sym, why = a["build"]
    row = lambda k, v: f'<tr><td style="padding:3px 0;color:#555;vertical-align:top;width:34%">{k}</td><td>{v}</td></tr>' if v else ""
    place = a.get("title") or ", ".join(x for x in a["parts"] if x)
    rough = "" if a["level"] in ("karte", "iela") else f" (aptuveni, zināms tikai {a['level']})"
    if group == "kurzeme":
        s, note = dune_note(a["dist"], a["level"])
        where = f"{a['dist']:.1f} km līdz jūrai{rough}"
        warn = f"{s} {note}" if note else ""
    else:
        where = ("iezīmētajā teritorijā" if a["dist"] < .8 else f"{a['dist']:.1f} km ārpus teritorijas") + rough
        warn = ""
    old = f' <span style="color:#1a7f37">(bija {eur(a["old"])})</span>' if a.get("old") else ""
    m2 = f'{n0(a["m2"])} m² · {a["price"] / a["m2"]:.1f} €/m²' if a["m2"] else "platība nav norādīta"
    dl = f'pieteikties līdz <b>{a["deadline"]:%d.%m.%Y %H:%M}</b>, cena var kāpt' if a.get("deadline") else ""
    lat, lon = a["pos"]
    return f"""
<div style="border:1px solid #ddd;border-radius:8px;padding:14px 16px;margin:0 0 14px;font-family:Arial,sans-serif;font-size:14px;max-width:620px">
  <div style="font-size:12px;color:#777">{a['src']}{' · ' + dl if dl else ''}</div>
  <div style="font-size:17px;font-weight:bold;margin:3px 0">{place}</div>
  <div><b>{eur(a['price'])}</b>{old} · {m2}</div>
  <div style="background:#f6f8fa;border-radius:6px;padding:9px 11px;margin:10px 0">{sym} <b>Apbūve:</b> {why}{'<br>' + warn if warn else ''}</div>
  <table style="width:100%;border-collapse:collapse;font-size:13px">
    {row("Vieta", where)}
    {row("Pielietojums", a['use'])}
    {row("Tekstā minēts", ", ".join(features(a['text'])))}
    {row("Kadastra nr.", ", ".join(a['cads'][:3]))}
  </table>
  <div style="margin-top:10px"><a href="{a['url']}">Sludinājums</a> · <a href="https://www.google.com/maps?q={lat:.5f},{lon:.5f}">Karte</a>
  · <a href="https://geolatvija.lv">Zonējums</a> · <a href="https://www.kadastrs.lv">Kadastrs</a></div>
</div>"""


FOOT = ('<p style="font-family:Arial;font-size:11px;color:#888;max-width:620px">🟢 dzīvojamā zona · 🟡 jāpārbauda · ⚪ nav kadastra numura · 🟠 visticamāk neder. '
        'Zonējums ir norāde, nevis atļauja: pirms pirkšanas jautā pašvaldības būvvaldei par māju, piekļuvi un pieslēgumiem. '
        'Dati: Valsts zemes dienests (CC BY 4.0), ss.com, izsoles.ta.gov.lv, OpenStreetMap.</p>')


def send(subject, html, name):
    if os.environ.get("EMAIL_USER"):
        send_email(subject, html + FOOT)
    else:
        open(f"preview_{name}.html", "w", encoding="utf-8").write(html + FOOT)
        print(f"preview_{name}.html |", subject)


def order(a):
    shore = a["pos"][1] < 23.65 and a["dist"] < 0.8 and a["level"] in ("karte", "iela")
    return a["build"][0] + (1.5 if shore else 0), a["price"]


def email_group(name, title, main, near, first):
    main.sort(key=order)
    near.sort(key=order)
    if not main and not near and not first:
        return
    green = sum(order(a)[0] == 0 for a in main)
    head = '<h3 style="font-family:Arial;margin:18px 0 8px">{}</h3>'
    html = "".join(card(a, name) for a in main[:40]) or f'<p style="font-family:Arial">Šobrīd nekas neatbilst visiem kritērijiem.</p>'
    if near:
        html += head.format(f"Tuvu mērķim: teritorijā līdz {eur(RIGA_NEAR_MAX)} vai budžetā līdz {RIGA_NEAR_KM} km ārpus tās")
        html += "".join(card(a, name) for a in near[:20])
    extra = f", {green} apbūves zonā" if green else ""
    send(f"{title}: {len(main)} {'atrasti' if first else 'jauni'}{extra}" + (f" + {len(near)} tuvu mērķim" if near else ""), html, name)


# ---------------- MAIN ----------------
def main():
    st = json.load(open(STATE_FILE, encoding="utf-8")) if os.path.exists(STATE_FILE) else {}
    first, seen, cache = not st, st.get("seen", {}), st.get("geo", {})
    now, new, active = datetime.now(iz.TZ), [], {}

    for region in KURZEME_SS + RIGA_SS:
        limit = KURZEME_MAX if region in KURZEME_SS else RIGA_NEAR_MAX
        for a in scrape_ss(region):
            old = seen.get(a["id"])
            active[a["id"]] = a["price"] or 0
            if not a["price"] or a["price"] > limit or (region in RIGA_SS and not any(p in a["row"] + a["url"].lower() for p in
                                                        RIGA_PLACES + ["garkaln", "adazu", "ropazu", "stopinu", "bergi", "bukulti", "breksi"])):
                continue
            if old is None or old > limit or a["price"] <= old * (1 - PRICE_DROP):
                ad = parse_ss_ad(iz.get(a["url"]), a)
                if old and a["price"] < old:
                    ad["old"] = old
                new.append(ad)
    try:
        for a in scrape_iz(seen, now):
            active[a["id"]] = a.get("price", 0)
            if not a.get("skip"):
                new.append(a)
        active.update({k: v for k, v in seen.items() if k.startswith("iz")})
    except (requests.RequestException, RuntimeError) as e:
        print("Izsoles šoreiz izlaistas:", e)          # ss.com daļa strādā tālāk
        active.update({k: v for k, v in seen.items() if k.startswith("iz")})
    print(f"Jauni kandidāti pēc cenas: {len(new)}")

    groups = {"kurzeme": [], "riga": [], "riga_near": []}
    if new:
        zones, covered = load_zones()
        for a in new:
            if not a["pos"]:
                a["pos"], a["level"] = geocode(a["parts"], cache)
            g = classify(a)
            if g:
                a["build"] = buildability(a["cads"], zones, covered)
                groups[g].append(a)
                print(f"{g:10} {a['build'][1]} {eur(a['price']):>8} {n0(a['m2'] or 0):>7} m² {a['dist']:5.1f} km | {a.get('title') or ', '.join(a['parts'])}")
        lost = [a for a in new if not a["pos"]]
        if lost:
            print(f"Nezināma vieta: {len(lost)}:", [a["url"][-40:] for a in lost[:10]])

    email_group("kurzeme", "🌊 Zeme Kurzemē", groups["kurzeme"], [], first)
    email_group("riga", "🏡 Zeme pie Rīgas", groups["riga"], groups["riga_near"], first)
    json.dump({"seen": active, "geo": cache}, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


if __name__ == "__main__":
    main()
