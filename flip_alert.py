"""
ss.com dzīvokļu flipa alerts.
Skrāpē mērķa rajonus, novērtē katru sludinājumu pret savu segmentu (sērija x rajons),
aprēķina aptuvenu flipa peļņu un sūta e-pastu ar jaunajiem leadiem.
Balstīts uz "Rīgas dzīvokļu tirgus analīze" (P. kara segmenti, -20..-40% atlikuma zona).
"""
import json, os, re, smtplib, statistics, time
from email.mime.text import MIMEText
import requests
from bs4 import BeautifulSoup

# ---------------- KONFIGURĀCIJA ----------------
DISTRICTS = {                       # ss.com slug -> nosaukums
    "agenskalns": "Āgenskalns",
    "teika": "Teika",
    "tornjakalns": "Torņakalns",
    "maskavas-priekshpilseta": "Latgales priekšpilsēta",
    "centre": "Centrs",
}
# Mērķa segmenti = pētījuma top segmenti (STUDY zemāk), nekas cits
ROOMS = (2, 4)                      # min, max istabas (5+ krīt cena/m2)
SKIP_FIRST_FLOOR = True             # "Nekad nepērciet pirmo stāvu"
MAX_PRICE = 150_000

# Flipa pieņēmumi
NEGOTIATION = 0.07      # atlaide pirkšanā (pārdevēji pārcenojas 5-15%)
BUY_DUTY = 0.02         # valsts nodeva zemesgrāmatā
BUY_FIXED = 400         # notārs, zemesgrāmata u.c.
RENO_M2 = 550           # pilns remonts pirmskara dzīvoklim (elektrība, caurules, apkure) €/m2
HOLD_MONTHS = 6
HOLD_MONTHLY = 150      # komunālie + apsaimniekošana tukšam dzīvoklim
RENO_PREMIUM = 0.25     # izremontēts dzīvoklis = segmenta mediāna +25% ...
EXIT_DISCOUNT = 0.05    # prasītā cena -> darījuma cena
SALE_FEE = 0.03         # aģents pārdodot
TAX = 0.20              # IIN no kapitāla pieauguma (<5 gadi)

# Alerta sliekšņi
MIN_PROFIT = 5_000      # pēc nodokļiem
MIN_ROI = 0.10
MAX_RESIDUAL = -0.25    # alerts tikai, ja cena/m2 vismaz 25% zem segmenta mediānas
MIN_COMPS = 8           # min sludinājumu segmentā, lai lietotu live statistiku
PRICE_DROP = 0.05       # alerts arī par cenas kritumu >= 5%

# Pētījuma p25/p75 (€/m2) - rezerve, ja live segmentā par maz sludinājumu
STUDY = {
    ("P. kara", "Latgales priekšpilsēta"): (720, 1525),
    ("P. kara", "Teika"): (802, 1670),
    ("P. kara", "Torņakalns"): (546, 1103),
    ("P. kara", "Āgenskalns"): (910, 1740),
    ("P. kara", "Centrs"): (1307, 2069),
    ("Staļina", "Centrs"): (1330, 2066),
}

# Atslēgvārdi sludinājuma tekstā
SKIP_WORDS = ["domājamā daļa", "dom. daļ", "daļa no dzīvokļa", "koka mājā", "koka māja"]
FLAG_WORDS = ["krāsn", "malkas", "bez ērtībām", "kopīgā", "kopējā tualete", "avārij", "koka"]

STATE_FILE = "seen_flats.json"
HEADERS = {"User-Agent": "Mozilla/5.0"}
BASE = "https://www.ss.com/lv/real-estate/flats/riga/{}/sell/"


# ---------------- SKRĀPĒŠANA ----------------
def num(s):
    s = re.sub(r"[^\d]", "", s)
    return int(s) if s else None


def parse_page(html, district):
    soup = BeautifulSoup(html, "html.parser")
    ads = []
    for tr in soup.find_all("tr", id=re.compile(r"^tr_\d+$")):
        link = tr.find("a", class_="am")
        tds = tr.find_all("td")
        if not link or len(tds) < 7:
            continue
        street, rooms, m2, floor, series, _, price = [td.get_text(" ", strip=True) for td in tds[-7:]]
        f = re.match(r"(\d+)/(\d+)", floor)
        ad = {
            "id": tr["id"][3:],
            "url": "https://www.ss.com" + link["href"],
            "title": link.get_text(" ", strip=True)[:160],
            "district": district,
            "street": street,
            "rooms": num(rooms),
            "m2": num(m2),
            "floor": int(f.group(1)) if f else None,
            "floors": int(f.group(2)) if f else None,
            "series": series,
            "price": num(price),
        }
        if ad["m2"] and ad["price"]:
            ad["eur_m2"] = ad["price"] / ad["m2"]
            ads.append(ad)
    return ads


def scrape_district(slug, name):
    ads, seen = [], set()
    for page in range(1, 60):
        url = BASE.format(slug) + ("" if page == 1 else f"page{page}.html")
        r = requests.get(url, headers=HEADERS, timeout=30)
        new = [a for a in parse_page(r.text, name) if a["id"] not in seen]
        if not new:              # ss.com aiz pēdējās lapas atgriež 1. lapu
            break
        seen.update(a["id"] for a in new)
        ads += new
        time.sleep(1)
    return ads


# ---------------- NOVĒRTĒJUMS ----------------
def segment_stats(all_ads):
    groups = {}
    for a in all_ads:
        groups.setdefault((a["series"], a["district"]), []).append(a["eur_m2"])
    stats = {}
    for key in set(groups) | set(STUDY):
        vals = groups.get(key, [])
        if len(vals) >= MIN_COMPS:
            q = statistics.quantiles(vals, n=4)
            stats[key] = {"p25": q[0], "med": q[1], "p75": q[2], "n": len(vals), "src": "live"}
        elif key in STUDY:
            p25, p75 = STUDY[key]
            stats[key] = {"p25": p25, "med": (p25 + p75) / 2, "p75": p75, "n": len(vals), "src": "pētījums"}
    return stats


def flip_calc(ad, s):
    buy = ad["price"] * (1 - NEGOTIATION)
    buy_costs = buy * BUY_DUTY + BUY_FIXED
    reno = ad["m2"] * RENO_M2
    hold = HOLD_MONTHS * HOLD_MONTHLY
    exit_m2 = min(s["med"] * (1 + RENO_PREMIUM), s["p75"])   # ... bet ne vairāk kā p75
    exit_value = ad["m2"] * exit_m2 * (1 - EXIT_DISCOUNT)
    sale_costs = exit_value * SALE_FEE
    invested = buy + buy_costs + reno + hold
    profit_pre = exit_value - sale_costs - invested
    tax = max(0, profit_pre) * TAX
    profit = profit_pre - tax
    return {
        "exit_m2": exit_m2, "buy": buy, "buy_costs": buy_costs, "reno": reno, "hold": hold,
        "exit_value": exit_value, "sale_costs": sale_costs, "invested": invested,
        "profit_pre": profit_pre, "tax": tax, "profit": profit,
        "roi": profit / invested,
        "margin": profit / exit_value,            # peļņa no pārdošanas cenas
        "breakeven_m2": (invested / (1 - SALE_FEE)) / ad["m2"],  # min pārdošanas €/m2 bez nodokļa
        "residual": ad["eur_m2"] / s["med"] - 1,  # pret segmenta mediānu
        "spread": s["p75"] / s["p25"] - 1,
    }


def verdict(c):
    r = c["residual"]
    if r < -0.60:
        return "⚠️ Aizdomīgi lēts (<-60%) — pārbaudi juridiku, daļas, konstrukcijas"
    if -0.40 <= r <= -0.25:
        return "✅ Pirkšanas zona (-25..-40%)"
    if r < -0.40:
        return "🟡 Ļoti lēts (-40..-60%) — apskati rūpīgi"
    return "🟡 Virs pirkšanas zonas — peļņa atkarīga no kaulēšanās"


def passes_filters(a):
    text = a["title"].lower()
    return ((a["series"], a["district"]) in STUDY
            and not any(w in text for w in SKIP_WORDS)
            and a["rooms"] and ROOMS[0] <= a["rooms"] <= ROOMS[1]
            and not (SKIP_FIRST_FLOOR and a["floor"] == 1)
            and a["price"] <= MAX_PRICE)


# ---------------- E-PASTS ----------------
def n0(x):
    return f"{x:,.0f}".replace(",", " ")


def eur(x):
    return "€" + n0(x)


def pct(x):
    return f"{x * 100:+.0f}%"


def flags_html(ad):
    found = [w for w in FLAG_WORDS if w in ad["title"].lower()]
    if not found:
        return ""
    return (f'<div style="background:#fff8c5;padding:6px 10px;border-radius:6px;font-size:12px">'
            f'⚠️ Sludinājumā minēts: {", ".join(found)} — iespējams ēkas līmeņa problēma, remonts dārgāks</div>')


def lead_html(ad, s, c, reason):
    color = "#1a7f37" if c["profit"] > 0 else "#cf222e"
    floor = f'{ad["floor"]}/{ad["floors"]}' if ad["floor"] else "?"
    rows = [
        ("Pirkšanas cena (pēc kaulēšanās −{:.0f}%)".format(NEGOTIATION * 100), "−" + eur(c["buy"])),
        ("Valsts nodeva + notārs", "−" + eur(c["buy_costs"])),
        (f"Remonts ({RENO_M2} €/m² × {ad['m2']} m²)", "−" + eur(c["reno"])),
        (f"Turēšana ({HOLD_MONTHS} mēn.)", "−" + eur(c["hold"])),
        (f"Pārdošanas cena ({n0(c['exit_m2'])} €/m² = mediāna +{RENO_PREMIUM*100:.0f}%, max p75, −{EXIT_DISCOUNT*100:.0f}%)", "+" + eur(c["exit_value"])),
        (f"Aģents ({SALE_FEE*100:.0f}%)", "−" + eur(c["sale_costs"])),
        ("Peļņa pirms nodokļa", eur(c["profit_pre"])),
        (f"IIN ({TAX*100:.0f}%)", "−" + eur(c["tax"])),
    ]
    calc = "".join(f'<tr><td style="padding:3px 0;color:#555">{k}</td><td style="text-align:right">{v}</td></tr>' for k, v in rows)
    return f"""
<div style="border:1px solid #ddd;border-radius:8px;padding:16px;margin:0 0 18px;font-family:Arial,sans-serif;font-size:14px;max-width:620px">
  <div style="font-size:12px;color:#888">{reason}</div>
  <div style="font-size:17px;font-weight:bold;margin:4px 0">{ad['series']} · {ad['district']} · {ad['street']}</div>
  <div style="color:#333">{ad['rooms']} ist. · {ad['m2']} m² · {floor}. stāvs · <b>{eur(ad['price'])}</b> ({n0(ad['eur_m2'])} €/m²)</div>
  <div style="margin:12px 0;padding:10px;background:#f6f8fa;border-radius:6px">
    <span style="font-size:22px;font-weight:bold;color:{color}">{eur(c['profit'])}</span>
    <span style="color:#555"> peļņa pēc nodokļiem · ROI {c['roi']*100:.0f}% · marža {c['margin']*100:.0f}%</span><br>
    <span style="font-size:13px">{verdict(c)}</span>
  </div>
  <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:10px">
    <tr><td style="color:#555">Atlikums pret segmenta mediānu ({n0(s['med'])} €/m²)</td><td style="text-align:right"><b>{pct(c['residual'])}</b></td></tr>
    <tr><td style="color:#555">Segmenta p25 / p75</td><td style="text-align:right">{n0(s['p25'])} / {n0(s['p75'])} €/m²</td></tr>
    <tr><td style="color:#555">Relatīvā starpība (p75/p25)</td><td style="text-align:right">{c['spread']*100:.0f}%</td></tr>
    <tr><td style="color:#555">Salīdzināmie</td><td style="text-align:right">{s['n']} sludin. ({s['src']})</td></tr>
    <tr><td style="color:#555">Break-even pārdošana</td><td style="text-align:right">{n0(c['breakeven_m2'])} €/m²</td></tr>
  </table>
  <table style="width:100%;border-collapse:collapse;font-size:13px;border-top:1px solid #eee">{calc}
    <tr style="border-top:1px solid #ccc;font-weight:bold"><td style="padding-top:5px">Peļņa pēc nodokļiem</td><td style="text-align:right;color:{color}">{eur(c['profit'])}</td></tr>
  </table>
  {flags_html(ad)}
  <div style="font-size:12px;color:#777;margin:8px 0">{ad['title']}</div>
  <a href="{ad['url']}" style="display:inline-block;background:#0969da;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none">Atvērt ss.com →</a>
</div>"""


def build_email(leads):
    leads.sort(key=lambda x: -x[2]["profit"])
    best = leads[0]
    subject = (f"🏠 {len(leads)} flipa lead{'s' if len(leads) > 1 else ''} · labākais "
               f"{best[0]['series']} {best[0]['district']} → {eur(best[2]['profit'])} ({best[2]['roi']*100:.0f}% ROI)")
    body = "".join(lead_html(*l) for l in leads)
    footer = ('<p style="font-family:Arial;font-size:11px;color:#999;max-width:620px">Aptuvens novērtējums no prasītajām cenām. '
              'Modelis nezina, KĀPĒC dzīvoklis ir lēts — apskate un būvnieka tāme obligāta.</p>')
    return subject, body + footer


def send_email(subject, html):
    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, os.environ["EMAIL_USER"], os.environ["EMAIL_TO"]
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(os.environ["EMAIL_USER"], os.environ["EMAIL_PASS"])
        s.send_message(msg)


# ---------------- MAIN ----------------
def main():
    first_run = not os.path.exists(STATE_FILE)
    state = {} if first_run else json.load(open(STATE_FILE))

    all_ads = []
    for slug, name in DISTRICTS.items():
        all_ads += scrape_district(slug, name)
    print(f"Sludinājumi: {len(all_ads)}")
    stats = segment_stats(all_ads)

    leads = []
    for ad in all_ads:
        old = state.get(ad["id"])
        state[ad["id"]] = ad["price"]
        if not passes_filters(ad) or (ad["series"], ad["district"]) not in stats:
            continue
        if first_run:
            reason = "SĀKUMA PĀRSKATS"
        elif old is None:
            reason = "JAUNS SLUDINĀJUMS"
        elif ad["price"] <= old * (1 - PRICE_DROP):
            reason = f"CENA SAMAZINĀTA: {eur(old)} → {eur(ad['price'])}"
        else:
            continue
        s = stats[(ad["series"], ad["district"])]
        c = flip_calc(ad, s)
        if c["residual"] <= MAX_RESIDUAL and c["profit"] >= MIN_PROFIT and c["roi"] >= MIN_ROI:
            leads.append((ad, s, c, reason))

    if first_run:                     # pirmajā reizē tikai top 10 esošie
        leads = sorted(leads, key=lambda x: -x[2]["profit"])[:10]

    print(f"Leadi: {len(leads)}")
    if leads:
        subject, html = build_email(leads)
        if os.environ.get("EMAIL_USER"):
            send_email(subject, html)
        else:
            open("preview.html", "w", encoding="utf-8").write(html)
            print("Nav EMAIL_USER -> saglabāts preview.html")

    json.dump(state, open(STATE_FILE, "w"))


if __name__ == "__main__":
    main()
