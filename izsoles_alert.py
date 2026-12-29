"""
E-izsoļu (izsoles.ta.gov.lv) dzīvokļu alerts.
Vērtība: VZD darījumu modelis (flat_model.py). Īre: ss.com, rezervē Latio. Lēmums: IRR ar kredītu, cenām nemainoties.
"""
import csv, json, os, re, statistics, subprocess, tempfile, time
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from flat_model import get_model, stem, value
from flip_alert import eur, n0, num, send_email

# ---------------- KONFIGURĀCIJA ----------------
TARGET_IRR = 0.20       # alerts, ja IRR ar kredītu un nemainīgām cenām ir vismaz tik
MIN_NET_YIELD = 0.0412  # neto ienesīgumam jāpārsniedz kredīta likme
MAX_PRICE = 120_000
REPORT_MIN_IRR = 0.10   # vērtējuma PDF atver, ja IRR ir vismaz tik
MIN_DAYS = 1            # vismaz tik dienas līdz pieteikšanās beigām

LOAN_RATE, LOAN_SHARE, LOAN_YEARS = 0.0412, 0.70, 20
MIN_LOAN_PRICE = 10_000 # lētākam dzīvoklim kredītu nerēķina: tik mazu hipotēku reāli nedabūs
MAX_RENT_YIELD = 0.15   # īre gadā ne vairāk kā 15% no tirgus vērtības (Daugavpilī faktiski ap 14%)
HOLD_YEARS = 5
GROWTH_BASE = 0.043     # Latvijas Bankas 2027. g. inflācijas prognoze
BUY_DUTY, BUY_FIXED = 0.015, 200
SALE_FEE, GAIN_TAX = 0.03, 0.255
VACANCY_MONTHS, RENT_TAX, OWNER_COST_M2 = 1, 0.10, 0.5
LIGHT_REPAIR_M2 = 225   # kosmētiskais remonts, 150-300 €/m2 vidus
FULL_REPAIR_M2 = 550    # kapitālais, 400-700 €/m2 vidus; lieto, ja tekstā teikts, ka vajag remontu

SIZE_BAND, MIN_RENT_ADS = 0.30, 4
SKIP_SERIES = {"jaun.", "renov."}       # padomju laika dzīvoklim nesalīdzina ar jaunajiem projektiem
LATIO_RENT = {"Rīga": 380, "Jūrmala": 360, "Ogre": 360, "Jelgava": 330, "Cēsis": 330, "Kuldīga": 310, "Liepāja": 290,
              "Valmiera": 270, "Bauska": 260, "Rēzekne": 250, "Jēkabpils": 250, "Ventspils": 230, "Daugavpils": 210}
# ^ €/mēn. 48 m2 sērijveida dzīvoklim, Latio 11.2026

FLAGS = {
    "izīrēts": r"\bizīrēt", "īres līgums": r"īres līgum", "deklarētas personas": r"deklarē",
    "krāsns/malka": r"krāsn|malk", "koka ēka": r"\bkoka\b", "avārijas stāvoklis": r"avārij",
    "vajag remontu": r"nav derīg|veicams remonts|nepieciešams\s+\w*\s*remonts",
}

STATE_FILE, LOG_FILE = "seen_izsoles.json", "izsoles_log.csv"
LOG_COLS = ["id", "checked", "town", "m2", "round", "start", "bid", "appraisal", "report_market", "report_forced", "low", "mid", "high", "rent", "net_yield",
            "irr", "max_bid", "miss", "passed", "end", "final_bid"]
IZS, SS, SS_FLATS = "https://izsoles.ta.gov.lv", "https://www.ss.com", "/lv/real-estate/flats/"
TZ = ZoneInfo("Europe/Riga")
session = requests.Session()
session.headers["User-Agent"] = "Mozilla/5.0"


def get(url):
    for i in range(4):
        try:
            r = session.get(url, timeout=40)
            r.raise_for_status()
            time.sleep(0.4)
            return r.text
        except requests.RequestException:
            if i == 3:
                raise
            time.sleep(5 * (i + 1))


def clean(s):
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def money(s):
    m = re.search(r"\d[\d ]*(?:[.,]\d{2})?", clean(s))
    return float(m.group().replace(" ", "").replace(",", ".")) if m else None


# ---------------- IZSOLES ----------------
def parse_list(html):
    soup, out = BeautifulSoup(html, "html.parser"), []
    for tr in soup.find_all("tr"):
        links = [a for a in tr.find_all("a", href=re.compile(r"/izsole/[0-9a-f-]{36}")) if a.get_text(strip=True)]
        if not links:
            continue
        title = clean(links[0].get_text(" "))
        text = clean(tr.get_text(" ")).replace(title, "", 1)
        amounts = re.findall(r"€\s*[\d ]+[.,]\d{2}", text)
        out.append({"id": re.search(r"/izsole/([0-9a-f-]{36})", links[0]["href"]).group(1), "title": title,
                    "real_estate": "Nekustam" in text, "appraisal": money(amounts[0]) if len(amounts) > 1 else None})
    pages = [int(m.group(1)) for a in soup.find_all("a", href=True)
             if (m := re.search(r"^(?:https://izsoles\.ta\.gov\.lv)?/(\d+)$", a["href"]))]
    return out, max(pages, default=1)


def scrape_auctions():
    rows, last = parse_list(get(IZS + "/"))
    for p in range(2, last + 1):
        rows += parse_list(get(f"{IZS}/{p}"))[0]
    if not rows:
        raise RuntimeError("izsoles.ta.gov.lv: 0 rindu - mainījies lapas izkārtojums vai bloķēta piekļuve")
    return list({r["id"]: r for r in rows}.values())


ROOM_WORDS = {"vien": 1, "div": 2, "trīs": 3, "trij": 3, "četr": 4, "piec": 5}
NUM = r"(\d{1,3}(?:[.,]\d{1,2})?)"
EUR = r"(€\s*[\d ]+[.,]\d{2})"


def parse_detail(html, row):
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    text = clean(soup.get_text(" "))
    low = text.lower()

    def field(label, pat):
        m = re.search(label + r"\s*:\s*" + pat, text)
        return m.group(1) if m else None

    d = dict(row, url=f"{IZS}/izsole/{row['id']}")
    d["start"] = money(field("Sākumcena", EUR) or "")
    d["bid"] = money(field("(?:Aktuālais solījums|Nosolītā cena)", EUR) or "")      # otrais - pēc izsoles beigām
    d["round"] = field("Izsoles kārta", r"(\d+)")
    dl = field("Pieteikties var līdz", r"(\d\d\.\d\d\.\d{4} \d\d:\d\d)")
    d["deadline"] = datetime.strptime(dl, "%d.%m.%Y %H:%M").replace(tzinfo=TZ) if dl else None
    d["end"] = field("Izsoles noslēgums", r"(\d\d\.\d\d\.\d{4} \d\d:\d\d)")
    d["prop"] = re.sub(r"\D", "", field("Kadastra numurs", r"(\d{4} ?\d{3} ?\d{4})(?!\d)") or "")
    d["buildings"] = [re.sub(r"\D", "", x) for x in re.findall(r"(?<!\d)\d{4} ?\d{3} ?\d{4} ?\d{3}(?!\d)", text)]
    rep = next((a["href"] for a in soup.find_all("a", href=re.compile("/attachments/"))
                if re.search(r"novērtēj|vērtēj", a.get_text() + a["href"], re.I)), None)
    d["report"] = (IZS + rep if rep.startswith("/") else rep) if rep else None

    d["is_flat"] = bool(re.search(r"\bdzīvoklis\b|\bdzīvokli\b|\bdzīvokļa (?:īpašum|nr)", low))
    share = re.search(r"domājamās daļas no īpašuma\s*:\s*(\d+)/(\d+)", low)
    d["partial"] = bool(share and share.group(1) != share.group(2)) or any(
        int(a) < int(b) for a, b in re.findall(r"(?<![\d/])(\d{1,2})/(\d{1,2})\s+dom", low))

    d["m2"] = None
    m = (re.search(r"platīb\w*\s*(?:ir\s*)?[-–:]?\s*" + NUM + r"\s*(?:kv|m)", low)
         or re.search(NUM + r"\s*(?:m²|m2|kv\.? ?m)", low))
    if m:
        d["m2"] = float(m.group(1).replace(",", "."))
    else:       # 448/19069 kopīpašuma daļas -> 44,8 m2
        m = re.search(r"(\d{3,5})/(\d{4,7})\s+dom", low)
        d["m2"] = next((int(m.group(1)) / k for k in (10, 100) if 12 <= int(m.group(1)) / k <= 150), None) if m else None
    if d["m2"] and not 10 <= d["m2"] <= 250:
        d["m2"] = None
    m = re.search(r"(\d|vien|div|trīs|trij|četr|piec)\w*[\s-]*istab", low)
    d["rooms"] = (int(m.group(1)) if m.group(1).isdigit() else ROOM_WORDS[m.group(1)]) if m else None
    m = re.search(r"(\d{1,2})\.?\s*stāvā", low) or re.search(r"(\d{1,2})\.\s*stāv", low)
    d["floor"] = int(m.group(1)) if m else None
    d["flags"] = [k for k, pat in FLAGS.items() if re.search(pat, low)]
    return d


# ---------------- VĒRTĒJUMA ATSKAITE (PDF) ----------------
def pdf_text(data):
    """Teksts no PDF; ja tas ir skenēts, OCR latviešu valodā."""
    with tempfile.TemporaryDirectory() as t:
        f = os.path.join(t, "a.pdf")
        open(f, "wb").write(data)
        text = subprocess.run(["pdftotext", "-layout", f, "-"], capture_output=True, timeout=60).stdout.decode("utf-8", "ignore")
        if len(re.sub(r"\s", "", text)) > 500:
            return clean(text), False
        subprocess.run(["pdftoppm", "-r", "170", "-gray", "-l", "15", f, os.path.join(t, "p")], timeout=180, check=True)
        pages = sorted(x for x in os.listdir(t) if x.startswith("p"))
        return clean(" ".join(subprocess.run(["tesseract", os.path.join(t, x), "-", "-l", "lav"], capture_output=True, timeout=120)
                              .stdout.decode("utf-8", "ignore") for x in pages)), True


def parse_report(text):
    low = text.lower()

    def amount(label):          # "Tirgus vērtība ... EUR 5 000" / "5 000 EUR" / "5 000,00 euro"
        for m in re.finditer(label, low):
            part = low[m.end():m.end() + 160]
            a = re.search(r"(?:eur|€)\s*(\d{1,3}(?:[ .]\d{3})+|\d{3,6})(?!\d)", part) or \
                re.search(r"(?<!\d)(\d{1,3}(?:[ .]\d{3})+|\d{3,6})(?:,\d\d|,-)?\s*(?:eur|€)", part)
            if a and 300 <= (v := int(re.sub(r"\D", "", a.group(1)))) <= 500_000:
                return v
        return None

    rep = {"market": amount(r"(?<!\w)tirgus vērtība\w*"), "forced": amount(r"piespiedu pārdošanas vērtība\w*")}
    if rep["market"] and rep["forced"] and rep["forced"] > rep["market"]:
        rep["market"] = None                    # nolasīts nepareizi
    if re.search(r"(?:netika|nav|nebija)\s+(?:\w+\s+){0,2}(?:nodrošināt|iespēj|pieejam|apskat|apsekot)\w*[^.]{0,60}(?:iekštelp|apskat|dzīvok|telp)", low):
        rep["inside"] = "vērtētājs iekšā nav bijis"
    m = re.search(r"(?<!\w)stāvs\s*:?\s*(\d{1,2})\s*/\s*\d{1,2}", low)
    rep["floor"] = int(m.group(1)) if m else None
    m = re.search(r"tehniskais stāvoklis\s*:?\s*[-–]?\s*([^.;]{4,60})", low)
    rep["condition"] = m.group(1).strip() if m else None
    rep["occupied"] = "neapdzīvots" if "neapdzīvots" in low else "apdzīvots" if re.search(r"(?<!ne)apdzīvots", low) else None
    return rep


def read_report(url):
    """Kļūda atskaitē nekad neaptur alertu."""
    try:
        for wait in (15, 45, 90, None):         # lapa pēc daudziem pieprasījumiem mēdz neatbildēt
            try:
                r = requests.get(url, headers=session.headers, timeout=(20, 90))
                r.raise_for_status()
                break
            except (requests.ConnectionError, requests.Timeout):
                if wait is None:
                    raise
                time.sleep(wait)
        text, scanned = pdf_text(r.content)
        return dict(parse_report(text), scanned=scanned)
    except Exception as e:
        print("Atskaite nav nolasāma:", type(e).__name__, url[-60:])
        return None


# ---------------- ĪRE ----------------
def load_towns():
    """ss.com pilsētu/pagastu saraksts: celms -> ceļš."""
    towns, soup = {}, BeautifulSoup(get(SS + SS_FLATS), "html.parser")
    regions = {m.group(1) for a in soup.find_all("a", href=True)
               if (m := re.search(re.escape(SS_FLATS) + r"([a-z-]+(?:-reg|-region))/$", a["href"]))}
    for reg in sorted(regions):
        for a in BeautifulSoup(get(f"{SS}{SS_FLATS}{reg}/"), "html.parser").find_all(
                "a", href=re.compile(rf"/flats/{reg}/[a-z0-9-]+/$")):
            name, slug = clean(a.get_text(" ")), a["href"].rstrip("/").split("/")[-1]
            if name and slug not in ("search", "rss", "all"):
                towns.setdefault(stem(name), f"{reg}/{slug}")
    return towns


def street_key(s):
    """'Aleksandra Čaka iela 133-5' / 'Čaka 133A' -> ('čaka', 133)"""
    s = re.sub(r"^(\d+)\.\s*", "", clean(s.split(",")[0]).lower())
    s = re.sub(r"\b(iela|ielā|ielas|prospekts|prospektā|bulvāris|bulvārī|gatve|gatvē|šoseja|šosejā|laukums|laukumā)\b", " ", s)
    m = re.match(r"\D*", s)
    words, house = re.findall(r"[^\W\d_]+", m.group()), re.search(r"\d+", s[m.end():])
    return (words[-1] if words else ""), (int(house.group()) if house else None)


def parse_rents(html):
    ads = []
    for tr in BeautifulSoup(html, "html.parser").find_all("tr", id=re.compile(r"^tr_\d+$")):
        tds = tr.find_all("td")
        txt = [clean(td.get_text(" ")) for td in tds]
        i = next((k for k, t in enumerate(txt) if k >= 3 and re.match(r"^\d+/\d+", t)), None)
        if i is None or i + 1 >= len(txt):
            continue
        m2, price = num(txt[i - 1]), txt[-1]
        ad = {"id": tr["id"]}
        if m2 and 10 <= m2 <= 250 and "€/mēn" in price and num(price):
            loc = [clean(x) for x in tds[i - 3].get_text("|").split("|") if x.strip()]
            key, house = street_key(loc[-1]) if loc else ("", None)
            ad.update(district=loc[0].lower() if len(loc) > 1 else "", street=key, house=house, m2=m2,
                      series=txt[i + 1].lower(), eur_m2=num(price) / m2)
        ads.append(ad)
    return ads


_cache = {}


def rent_ads(path):
    if path not in _cache:
        ads = {}
        for page in range(1, 120):
            rows = parse_rents(get(f"{SS}{SS_FLATS}{path}/hand_over/" + ("" if page == 1 else f"page{page}.html")))
            if not [a for a in rows if a["id"] not in ads]:     # aiz pēdējās lapas ss.com atgriež 1. lapu
                break
            ads.update((a["id"], a) for a in rows)
        _cache[path] = [a for a in ads.values() if "eur_m2" in a]
        print(f"ss.com {path}: {len(_cache[path])} īres sludinājumi")
    return _cache[path]


def rent_estimate(d, v, towns):
    """-> (€/mēn., avots)"""
    town, m2 = v["town"].split(",")[0], v["m2"]
    path = "riga/all" if town == "Rīga" else "jurmala/all" if town == "Jūrmala" else towns.get(stem(town))
    if path:
        ads = rent_ads(path)
        if v["cls"] in ("soviet", "prewar"):
            ads = [a for a in ads if a["series"] not in SKIP_SERIES]
        label = town
        if path.endswith("/all"):
            key, house = street_key(d["title"])
            same = sorted((a for a in ads if key and a["street"] == key and a["district"]),
                          key=lambda a: abs((a["house"] or 9999) - (house or 0)))[:5]
            if same:
                dist = Counter(a["district"] for a in same).most_common(1)[0][0]
                near = [a for a in ads if a["district"] == dist]
                if len(near) >= MIN_RENT_ADS:
                    ads, label = near, dist.capitalize()
        size = [a for a in ads if abs(a["m2"] / m2 - 1) <= SIZE_BAND]
        if len(size) >= MIN_RENT_ADS:
            return statistics.median(a["eur_m2"] for a in size) * m2, f"ss.com, {label}, {len(size)} sludin."
        if not path.endswith("/all") and town not in LATIO_RENT:       # maza vieta -> viss bijušais rajons
            size = [a for a in rent_ads(path.split("/")[0] + "/all")
                    if abs(a["m2"] / m2 - 1) <= SIZE_BAND and a["series"] not in SKIP_SERIES]
            if len(size) >= MIN_RENT_ADS:
                return statistics.median(a["eur_m2"] for a in size) * m2, f"ss.com, viss rajons, {len(size)} sludin., aptuveni"
    if town in LATIO_RENT:
        return LATIO_RENT[town] / 48 * m2, "Latio vidējā"
    return None, None


# ---------------- IRR ----------------
def irr(cf):
    lo, hi = -0.95, 5.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if sum(c / (1 + mid) ** t for t, c in enumerate(cf)) > 0:
            lo = mid
        else:
            hi = mid
    return lo


def deal(price, val, rent, m2, growth=0.0, loan=True, repair=0.0):
    """5 gadu naudas plūsma vienam pirkumam."""
    total = price * (1 + BUY_DUTY) + BUY_FIXED + repair
    noi = rent * (12 - VACANCY_MONTHS) * (1 - RENT_TAX) - OWNER_COST_M2 * m2 * 12
    debt, i, n = (price * LOAN_SHARE if loan else 0), LOAN_RATE / 12, LOAN_YEARS * 12
    pay = debt * i / (1 - (1 + i) ** -n)
    k = HOLD_YEARS * 12
    left = debt * (1 + i) ** k - pay * ((1 + i) ** k - 1) / i
    sale = val * (1 + growth) ** HOLD_YEARS * (1 - SALE_FEE)
    cf = [-(total - debt)] + [noi - pay * 12] * HOLD_YEARS
    cf[-1] += sale - max(0, sale - total) * GAIN_TAX - left
    return {"total": total, "net": noi / total, "month": (noi / 12 - pay), "irr": irr(cf)}


def uses_loan(price):
    return price >= MIN_LOAN_PRICE


def max_bid(val, rent, m2, repair):
    """Lielākā cena ar vajadzīgo IRR; nekad ne vairāk par tirgus vērtību, lai cik laba izskatītos īre."""
    cap = max(0.0, (val - BUY_FIXED - repair) / (1 + BUY_DUTY))

    def good(p):
        x = deal(p, val, rent, m2, repair=repair, loan=uses_loan(p))
        return x["irr"] >= TARGET_IRR and x["net"] >= MIN_NET_YIELD

    if cap >= MIN_LOAN_PRICE and good(MIN_LOAN_PRICE):
        lo, hi = MIN_LOAN_PRICE, cap            # ar kredītu
    else:
        lo, hi = 0.0, min(cap, MIN_LOAN_PRICE - 1)      # bez kredīta
    if good(hi):
        return hi
    for _ in range(60):
        p = (lo + hi) / 2
        lo, hi = (p, hi) if good(p) else (lo, p)
    return lo


def evaluate(d, v, rent):
    price, m2 = max(d["start"], d["bid"] or 0), v["m2"]
    must = "vajag remontu" in d["flags"]
    rep, val = (FULL_REPAIR_M2 * m2, v["high"]) if must else (0.0, v["mid"])     # pēc kapitālā remonta - augšējā vērtība
    mb = max_bid(val, rent, m2, rep)
    loan, loan_max = uses_loan(price), uses_loan(mb)
    main = deal(price, val, rent, m2, repair=rep, loan=loan)
    at = lambda **k: deal(mb, val, rent, m2, **{"repair": rep, "loan": loan_max, **k})
    return {"price": price, "val": val, "rep": rep, "main": main, "max_bid": mb, "at_max": at(),
            "base": deal(price, val, rent, m2, GROWTH_BASE, repair=rep, loan=loan)["irr"], "base_max": at(growth=GROWTH_BASE)["irr"],
            "cash": deal(price, val, rent, m2, loan=False, repair=rep)["irr"], "cash_max": at(loan=False)["irr"],
            "light": deal(price, val, rent, m2, repair=rep or LIGHT_REPAIR_M2 * m2, loan=loan), "loan": loan,
            "light_max": at(repair=rep or LIGHT_REPAIR_M2 * m2),
            "ok": main["irr"] >= TARGET_IRR and main["net"] >= MIN_NET_YIELD and main["total"] <= val}


# ---------------- E-PASTS ----------------
def confidence(miss):
    return "augsta" if miss <= .18 else "vidēja" if miss <= .25 else "zema"


def p0(x):
    return f"{x * 100:.0f}%"


def card(d, v, rent, src, c):
    row = lambda k, *a: (f'<tr><td style="padding:4px 0;color:#555">{k}</td>'
                         + "".join(f'<td style="text-align:right">{x}</td>' for x in a) + "</tr>")
    warn = list(d["flags"])
    rep = d.get("rep") or {}
    if rep.get("market") and rep["market"] < v["mid"] * .7:
        warn.append(f"vērtētāja tirgus vērtība {eur(rep['market'])} ir krietni zem mūsējās")
    elif not rep.get("market") and d["appraisal"] and d["appraisal"] < v["mid"] / 2:
        warn.append(f"vērtētāja cena {eur(d['appraisal'])} ir zem puses no mūsu vērtības")
    if rep.get("inside"):
        warn.append(rep["inside"])
    if rep.get("occupied") == "apdzīvots":
        warn.append("dzīvoklis ir apdzīvots")
    warn += v["notes"]
    kr = "ar kredītu" if c["loan"] else "bez kredīta"
    conf = confidence(v["miss"])
    if conf == "zema":
        warn.append("maz datu šajā vietā, vērtība aptuvena")
    warn = (f'<div style="background:#fff8c5;padding:8px 10px;border-radius:6px;font-size:13px;margin:10px 0">⚠️ {"; ".join(warn)}</div>'
            if warn else "")
    year = f" · {int(v['year'])}. g." if v["year"] == v["year"] and v["year"] else ""
    report = f' &nbsp; <a href="{d["report"]}">Vērtējuma atskaite</a>' if d["report"] else ""
    tbl = 'style="width:100%;border-collapse:collapse;font-size:13px;margin-top:8px"'
    th = 'style="text-align:right;color:#888;font-weight:normal"'
    return f"""
<div style="border:1px solid #ddd;border-radius:8px;padding:16px;margin:0 0 18px;font-family:Arial,sans-serif;font-size:14px;max-width:620px">
  <div style="font-size:12px;color:#777">{d['round'] or '?'}. izsole · pieteikties līdz <b>{d['deadline']:%d.%m.%Y %H:%M}</b> · izsole beidzas {d['end'] or '?'}</div>
  <div style="font-size:17px;font-weight:bold;margin:4px 0">{d['title']}</div>
  <div>{v['rooms']} ist. · {v['m2']:g} m² · {v['floor']}. stāvs{year} · {"solījums" if d["bid"] else "sākumcena"} <b>{eur(c['price'])}</b></div>
  <div style="margin:12px 0;padding:12px;background:#f6f8fa;border-radius:6px">
    <span style="font-size:22px;font-weight:bold;color:#1a7f37">Soli līdz {eur(c['max_bid'])}</span><br>
    <span style="color:#555">Tad IRR ir {p0(c['at_max']['irr'])} gadā {"ar kredītu" if uses_loan(c['max_bid']) else "bez kredīta"}, cenām nemainoties</span>
  </div>
  <table {tbl}>
    {row("Tirgus vērtība: zema / <b>vidēja</b> / augsta", f"{eur(v['low'])} / <b>{eur(v['mid'])}</b> / {eur(v['high'])}")}
    {row("Vērtētājs: tirgus / piespiedu pārdošanas", f"{eur(rep['market'])} / {eur(rep['forced']) if rep.get('forced') else '?'}") if rep.get("market")
     else row("Vērtētāja cena (piespiedu pārdošana)", eur(d['appraisal']) if d['appraisal'] else "nav")}
    {row("Stāvoklis pēc atskaites", rep['condition'] + (" (OCR)" if rep.get('scanned') else "")) if rep.get("condition") else ""}
    {row(f"Īre ({src})", eur(rent) + "/mēn.")}
    {row("Kapitālais remonts iekļauts", eur(c['rep'])) if c['rep'] else ""}
    {row("Ticamība", f"{conf}, tipiskā kļūda {p0(v['miss'])}")}
  </table>
  <table {tbl}>
    <tr><td></td><td {th}>pie tagadējās cenas</td><td {th}>pie max solījuma</td></tr>
    {row("Kopējās izmaksas", eur(c['main']['total']), eur(c['at_max']['total']))}
    {row(f"<b>IRR {kr}, cenas nemainās</b>", f"<b>{p0(c['main']['irr'])}</b>", f"<b>{p0(c['at_max']['irr'])}</b>")}
    {row(f"IRR {kr}, cenas +{GROWTH_BASE*100:.1f}% gadā", p0(c['base']), p0(c['base_max']))}
    {row("IRR bez kredīta", p0(c['cash']), p0(c['cash_max']))}
    {"" if c['rep'] else row(f"IRR {kr}, ja vajag remontu {LIGHT_REPAIR_M2} €/m²", p0(c['light']['irr']), p0(c['light_max']['irr']))}
    {row("Neto ienesīgums", f"{c['main']['net']*100:.1f}%", f"{c['at_max']['net']*100:.1f}%")}
    {row("Paliek mēnesī pēc kredīta", eur(c['main']['month']), eur(c['at_max']['month']))}
  </table>
  {warn}
  <a href="{d['url']}" style="display:inline-block;background:#0969da;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none;margin-top:8px">Atvērt izsoli →</a>{report}
</div>"""


def build_email(leads, rejected, unvalued, first_run):
    leads.sort(key=lambda x: -x[4]["main"]["irr"])
    if leads:
        d, _, _, _, c = leads[0]
        more = f" (+{len(leads) - 1})" if len(leads) > 1 else ""
        subject = f"🔨 {d['title'][:55]}: IRR {p0(c['main']['irr'])}, soli līdz {eur(c['max_bid'])}{more}"
    else:
        subject = "🔨 Izsoļu alerts darbojas: šobrīd neviens dzīvoklis neizpilda 20% IRR"
    html = "".join(card(*x) for x in leads[:12])
    td = 'style="padding:3px 10px 3px 0;border-bottom:1px solid #eee"'
    if first_run and rejected:
        rejected.sort(key=lambda x: -x[4]["main"]["irr"])
        html += ('<h3 style="font-family:Arial">Tuvākie, kas neizpilda</h3><table style="font-family:Arial;font-size:13px;border-collapse:collapse">'
                 f'<tr><td {td}>Dzīvoklis</td><td {td}>Cena</td><td {td}>Vērtība</td><td {td}>IRR</td><td {td}>Max solījums</td></tr>'
                 + "".join(f'<tr><td {td}><a href="{d["url"]}">{d["title"][:60]}</a></td><td {td}>{eur(c["price"])}</td><td {td}>{eur(v["mid"])}</td>'
                           f'<td {td}>{p0(c["main"]["irr"])}</td><td {td}>{eur(c["max_bid"])}</td></tr>' for d, v, _, _, c in rejected[:10]) + "</table>")
    if unvalued:
        html += ('<p style="font-family:Arial;font-size:13px;max-width:620px"><b>Jauni, bet nevar novērtēt</b><br>'
                 + "<br>".join(f'<a href="{d["url"]}">{d["title"]}</a> · {eur(d["start"])} · {why}' for d, why in unvalued[:20]) + "</p>")
    return subject, html + (
        f'<p style="font-family:Arial;font-size:11px;color:#888;max-width:620px">Pieņēmumi: kredīts {p0(LOAN_SHARE)} uz {LOAN_YEARS} gadiem ar {LOAN_RATE*100:.2f}%, '
        f'turēšana {HOLD_YEARS} gadi, {VACANCY_MONTHS} tukšs mēnesis gadā, IIN no īres {p0(RENT_TAX)}, no peļņas {GAIN_TAX*100:.1f}%. '
        'Iekštelpas nav redzētas: pārbaudi stāvokli, iemītniekus, parādus un zemesgrāmatu. '
        'Dati: Valsts zemes dienests (CC BY 4.0), Tiesu administrācija (izsoles.ta.gov.lv), ss.com, Latio.</p>')


# ---------------- ŽURNĀLS ----------------
def read_log():
    if not os.path.exists(LOG_FILE):
        return []
    with open(LOG_FILE, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_log(rows):
    with open(LOG_FILE, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, LOG_COLS)
        w.writeheader()
        w.writerows(rows)


def update_finals(rows, now):
    """Beigušajām izsolēm pieraksta pēdējo solījumu."""
    for r in rows:
        if r["final_bid"] or not r["end"] or datetime.strptime(r["end"], "%d.%m.%Y %H:%M").replace(tzinfo=TZ) > now:
            continue
        try:
            d = parse_detail(get(f"{IZS}/izsole/{r['id']}"), {"id": r["id"], "title": "", "appraisal": None})
            r["final_bid"] = round(d["bid"]) if d["bid"] else "nav"
        except requests.RequestException:
            r["final_bid"] = "nezināms"


# ---------------- MAIN ----------------
def main():
    state = json.load(open(STATE_FILE, encoding="utf-8")) if os.path.exists(STATE_FILE) else {}
    first_run = state.get("v") != 3
    if first_run:
        state = {"v": 3, "seen": {}, "towns": state.get("towns", {})}
    now, log = datetime.now(TZ), read_log()
    update_finals(log, now)

    rows = scrape_auctions()
    new = [r for r in rows if r["real_estate"] and r["id"] not in state["seen"]]
    print(f"Izsoles: {len(rows)}, jauni nekustamie īpašumi: {len(new)}")
    flats, unread = [], 0
    for r in new:
        d = parse_detail(get(f"{IZS}/izsole/{r['id']}"), r)
        unread += d["start"] is None
        if (d["start"] and d["is_flat"] and not d["partial"] and d["start"] <= MAX_PRICE
                and d["deadline"] and (d["deadline"] - now).days >= MIN_DAYS):
            flats.append(d)
    if new and unread > len(new) / 2:
        raise RuntimeError(f"Neizdevās nolasīt {unread} no {len(new)} sludinājumiem - mainījies lapas izkārtojums")
    print(f"Dzīvokļi ar atvērtu pieteikšanos: {len(flats)}")

    leads, rejected, unvalued = [], [], []
    if flats:
        model = get_model()
        state["towns"] = state["towns"] or load_towns()
    for d in flats:
        v = value(model, d["title"], d["m2"], d["rooms"], d["floor"], d["buildings"], d["prop"], now.date())
        if not v:
            unvalued.append((d, "ēka nav VZD darījumos" if d["m2"] else "nav platības"))
            continue
        rent, src = rent_estimate(d, v, state["towns"])
        cap = v["mid"] * MAX_RENT_YIELD / 12
        if rent and rent > cap:
            rent, src = cap, "griesti 15% no vērtības, sludinājumi šeit neder"
        if not rent:
            unvalued.append((d, f"vērtība ap {eur(v['mid'])}, nav īres datu"))
            continue
        c = evaluate(d, v, rent)
        if d["report"] and c["main"]["irr"] >= REPORT_MIN_IRR:       # PDF lasa tikai tuvākajiem kandidātiem
            d["rep"] = read_report(d["report"])
            if d["rep"] and d["rep"]["floor"] and not d["floor"]:
                v = value(model, d["title"], d["m2"], d["rooms"], d["rep"]["floor"], d["buildings"], d["prop"], now.date())
                c = evaluate(d, v, rent)
        rep = d.get("rep") or {}
        (leads if c["ok"] else rejected).append((d, v, rent, src, c))
        print(f"{'+' if c['ok'] else ' '} IRR {p0(c['main']['irr']):>5} | {eur(c['price'])} no {eur(v['mid'])} | max {eur(c['max_bid'])} | {d['title']}")
        log.append({"id": d["id"], "checked": f"{now:%Y-%m-%d}", "town": v["town"], "m2": v["m2"], "round": d["round"],
                    "start": round(d["start"]), "bid": round(d["bid"]) if d["bid"] else "", "appraisal": round(d["appraisal"] or 0),
                    "report_market": rep.get("market") or "", "report_forced": rep.get("forced") or "",
                    "low": round(v["low"]), "mid": round(v["mid"]), "high": round(v["high"]), "rent": round(rent),
                    "net_yield": round(c["main"]["net"], 4), "irr": round(c["main"]["irr"], 4), "max_bid": round(c["max_bid"]),
                    "miss": round(v["miss"], 3), "passed": int(c["ok"]), "end": d["end"] or "", "final_bid": ""})

    print(f"Iziet: {len(leads)}, neiziet: {len(rejected)}, nevar novērtēt: {len(unvalued)}")
    if leads or first_run:
        subject, html = build_email(leads, rejected, unvalued, first_run)
        if os.environ.get("EMAIL_USER"):
            send_email(subject, html)
        else:
            open("preview.html", "w", encoding="utf-8").write(html)
            print("Nav EMAIL_USER -> preview.html |", subject)
    write_log(list({r["id"]: r for r in log}.values()))      # viena rinda katrai izsolei
    state["seen"] = {r["id"]: 1 for r in rows}      # tikai aktīvo izsoļu id
    json.dump(state, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


if __name__ == "__main__":
    main()
