"""
Nasdaq Baltic obligāciju pārskats un brīdinājumi uz Gmail.

  python bonds_alert.py --report   -> rīta pārskats: katras obligācijas pēdējā cena
  python bonds_alert.py --alert    -> e-pasts tikai tad, ja cena kritusies vai ir ziņas
  (+ --dry-run: neko nesūta un nesaglabā, tikai parāda)

Cena = pēdējās tirdzniecības dienas VWAP (ar apjomu svērtā vidējā), tīrā cena
bez uzkrātajiem procentiem. Salīdzina ar iepriekšējo 10 tirdzniecības dienu mediānu.
Obligāciju saraksts: bonds.txt
"""

import json
import os
import re
import smtplib
import sys
import time
import unicodedata
import zlib
from datetime import datetime, timedelta
from email.message import EmailMessage
from html import escape
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

import requests

# ---------- SETTINGS ----------
DROP_PCT = 3.0         # brīdina, ja cena ir par tik % zem 10 dienu mediānas
                       # (IUTE 11.12.2026: -4.3%; parastas svārstības: ap 1%)
MEDIAN_DAYS = 10       # cik tirdzniecības dienas mediānā
MIN_DAYS = 3           # mazāk dienu ar darījumiem -> mediānu nerēķina
LOOKBACK = 45          # cik kalendāra dienas atpakaļ skatās
THIN_EUR = 500         # mazāks dienas apgrozījums -> atzīme * un bez brīdinājuma
NEWS_DAYS = 4          # cik vecas ziņas vēl sūta
# ------------------------------

HERE = Path(__file__).parent
BONDS_FILE = HERE / "bonds.txt"
PRICES_FILE = HERE / "bond_prices.json"
STATE_FILE = HERE / "seen_bonds.json"
TZ = ZoneInfo("Europe/Riga")
SITE = "https://nasdaqbaltic.com/statistics/en/instrument"
NEWS_API = "https://api.news.eu.nasdaq.com/news/query.action"

# Emitentu nosaukumi Nasdaq ziņu sadaļā, ja tie atšķiras no obligācijas nosaukuma.
# Kreisā puse = obligācijas nosaukuma sākums.
ISSUERS = {
    "IuteCredit Finance": "IuteCredit Finance S.a r.l",
    "Sun Finance": "Sun Finance Treasury Limited",
    "Eleving": "Eleving Group",
    "Kaita Living": "UAB Kaita Living",
    "Hotrema": "UAB Hotrema",
    "REFI Green": "UAB REFI Green",
    "Urban Hub Investments": "UAB Urban Hub Investments",
    "Urbo": "UAB Urbo bankas",
    "L. J. LINEN": "L.J. LINEN",
    "Summus Capital": "Summus Capital OÜ",
    "Amber Beverage Group": "Amber Beverage Group Holding S.à r.l.",
    "AST": "Augstsprieguma tīkls",
    "Altum": "Attīstības finanšu institūcija Altum",
    "Atsin.energ.investicijos": "Atsinaujinancios energetikos investicijos",
    "Valst. inv. kap.": "Valstybes investicinis kapitalas",
    "Ignitis grupe": "Ignitis grupė",
    "Baltic Horizon Fund": "Baltic Horizon Fund / Baltic Horizon Capital",
    "Akropolis Group": "AKROPOLIS GROUP",
    "Maxima Grupe": "MAXIMA GRUPE",
    "Bigbank": "Bigbank AS",
    "Citadele": "Citadele banka",
    "KRS": "UAB „KRS“",
    "YOOK": "Yook",
    "Agathum": "AGATHUM",
    "RATO BANKAS": "RATO bankas",
    "Elko Grupa": "ELKO Grupa",
    "Liet. Centr. Kred. Un.": "LIETUVOS CENTRINE KREDITO UNIJA",
}

session = requests.Session()
session.headers["User-Agent"] = "Mozilla/5.0"


def norm(s):
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c)).strip()


def load_bonds():
    bonds = []
    for line in BONDS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        isin, ticker, nominal, name = [x.strip() for x in line.split(";", 3)]
        bonds.append({"isin": isin, "ticker": ticker,
                      "nominal": float(nominal), "name": name})
    if not bonds:
        sys.exit("bonds.txt ir tukšs")
    return bonds


def load_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=0, sort_keys=True),
                    encoding="utf-8")


class NotFound(Exception):
    pass


def get_json(url, params):
    for attempt in range(3):
        try:
            r = session.get(url, params=params, timeout=30)
            if r.status_code == 404:
                raise NotFound(r.url)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError):
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


# ---------- CENAS ----------
def day_summary(bond, day):
    """Dienas [VWAP, apgrozījums EUR, darījumu skaits, kontrolsumma] vai None, ja nav darījumu."""
    data = get_json(f"{SITE}/{bond['isin']}/trading/trades_json", {"date": day})
    if data.get("status") != "OK":
        raise ValueError(f"negaidīta atbilde: {str(data)[:100]}")
    qty = clean = dirty = 0.0
    for t in data["data"]:
        q = float(t["Quantity"].replace(",", ""))
        p = float(t["Price"].replace(",", ""))
        # kupona dienā uzkrāto procentu nav un Nasdaq tīrās cenas vietā rāda "-"
        c = t["Price_clean"].replace(",", "")
        qty += q
        clean += q * (p if c in ("-", "") else float(c))
        dirty += q * p
    if not qty:
        return None
    return [round(clean / qty, 3), round(dirty / 100 * bond["nominal"]), len(data["data"]),
            zlib.crc32(json.dumps(data["data"]).encode())]


def last_closed_day(now):
    """Šodienu ņem vērā tikai pēc biržas slēgšanas."""
    closed = (now.hour, now.minute) >= (16, 30)
    return now.date() if closed else now.date() - timedelta(days=1)


def update_prices(bond, prices, now):
    days = prices.setdefault(bond["isin"], {})
    for d in [d for d, v in days.items() if v and len(v) < 4]:   # vecais formāts -> nolasa no jauna
        del days[d]
    end = last_closed_day(now)
    for back in range(LOOKBACK, -1, -1):
        d = end - timedelta(days=back)
        if d.weekday() >= 5 or d.isoformat() in days:
            continue
        try:
            days[d.isoformat()] = day_summary(bond, d.isoformat())
        except NotFound:
            if back == 0:          # arī jaunākā diena nav atrasta -> īsta kļūda
                raise
            days[d.isoformat()] = None   # obligācija toreiz vēl nebija biržā
        time.sleep(0.3)
    oldest = (end - timedelta(days=LOOKBACK)).isoformat()
    for d in [d for d in days if d < oldest]:
        del days[d]


def stats(days):
    traded = []
    for d, v in sorted(days.items()):
        # svētkos Nasdaq atkārto iepriekšējās dienas darījumus -> tādas dienas izlaiž
        if v and not (traded and traded[-1][4] == v[3]):
            traded.append((d, *v))
    if not traded:
        return None
    date, price, turnover, trades, _ = traded[-1]
    prev = [x[1] for x in traded[:-1]][-MEDIAN_DAYS:]
    med = median(prev) if len(prev) >= MIN_DAYS else None
    return {"date": date, "price": price, "turnover": turnover, "trades": trades,
            "median": med, "diff": (price / med - 1) * 100 if med else None}


def collect(bonds, prices, now):
    out, errors = [], []
    for b in bonds:
        try:
            update_prices(b, prices, now)
        except Exception as e:
            errors.append(f"{b['ticker']}: {e}")
            print("KĻŪDA", errors[-1])
        out.append((b, stats(prices.get(b["isin"], {}))))
    if len(errors) == len(bonds):
        sys.exit("Neizdevās nolasīt nevienu obligāciju no nasdaqbaltic.com")
    return out, errors


def with_today(items, prices, now):
    """Biržas laikā pieliek arī šodienas darījumus (nesaglabā, jo diena nav beigusies)."""
    today = now.date().isoformat()
    if now.weekday() >= 5 or now.hour < 10 or last_closed_day(now) == now.date():
        return items
    out = []
    for b, s in items:
        try:
            live = day_summary(b, today)
            new = stats({**prices.get(b["isin"], {}), today: live})
            if new and new["date"] == today and new["turnover"] >= THIN_EUR:
                s = new
        except Exception as e:
            print("KĻŪDA šodienas cenām", b["ticker"], e)
        out.append((b, s))
    return out


# ---------- ZIŅAS ----------
def issuer_name(bond):
    n = norm(bond["name"])
    for start, issuer in ISSUERS.items():
        if n == norm(start) or n.startswith(norm(start) + " "):
            return issuer
    # "Storent Europe 10% 3.5Y bond" -> "Storent Europe"
    return re.split(r"\s+(?=\d+(?:[.,]\d+)?(?:%|Y\b))", bond["name"])[0].strip()


def get_news(issuer, limit=20):
    data = get_json(NEWS_API, {
        "type": "json", "company": issuer, "showAttachments": "false",
        "showCnsSpecific": "true", "showCompany": "true", "countResults": "false",
        "displayLanguage": "en", "timeZone": "EET",
        "dateMask": "yyyy-MM-dd HH:mm:ss", "limit": limit, "start": 0, "dir": "DESC"})
    return data["results"]["item"]


# ---------- E-PASTS ----------
def link(b):
    return f"{SITE}/{b['isin']}/trading"


def table(head, rows):
    td = 'style="padding:6px 10px;border-bottom:1px solid #ddd;{}"'
    align = lambda i: "text-align:left" if i == 0 else "text-align:right;white-space:nowrap"
    h = "".join(f"<th {td.format(align(i))}>{c}</th>" for i, c in enumerate(head))
    body = "".join("<tr>" + "".join(f"<td {td.format(align(i))}>{c}</td>"
                                    for i, c in enumerate(r)) + "</tr>" for r in rows)
    return (f'<table style="border-collapse:collapse;font:14px Arial">'
            f"<tr>{h}</tr>{body}</table>")


def price_rows(items):
    rows, text = [], []
    for b, s in items:
        name = f'<a href="{link(b)}">{escape(b["name"])}</a><br><small>{escape(b["ticker"])}</small>'
        if not s:
            rows.append([name, f"nav darījumu {LOOKBACK} dienās", "", "", "", ""])
            text.append(f"{b['name']} ({b['ticker']}): nav darījumu {LOOKBACK} dienās")
            continue
        med = f"{s['median']:.2f}" if s["median"] else "–"
        diff = f"{s['diff']:+.1f}%" if s["diff"] is not None else "–"
        color = "#c00" if (s["diff"] or 0) <= -DROP_PCT else "#222"
        thin = "*" if s["turnover"] < THIN_EUR else ""
        date = datetime.fromisoformat(s["date"]).strftime("%d.%m.")
        eur = f"{s['turnover']:,} €{thin}".replace(",", " ")
        rows.append([name, f"<b>{s['price']:.2f}</b>", med,
                     f'<span style="color:{color}">{diff}</span>', date, eur])
        text.append(f"{b['name']} ({b['ticker']}): {s['price']:.2f} | 10d mediāna {med} | "
                    f"{diff} | {date} | {eur}")
    return table(["Obligācija", "Cena", "10d mediāna", "Starpība", "Datums", "Apgrozījums"],
                 rows), "\n".join(text)


NOTE = (f"Cena = pēdējās tirdzniecības dienas vidējā svērtā tīrā cena, % no nomināla. "
        f"* = apgrozījums zem {THIN_EUR} €, cena var būt nejauša.")


def send_mail(subject, html, text):
    print(subject + "\n\n" + text)
    if "--dry-run" in sys.argv:
        return
    user = os.environ["GMAIL_ADDRESS"]
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, user
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, os.environ["GMAIL_APP_PASSWORD"])
        s.send_message(msg)


# ---------- REŽĪMI ----------
def report(bonds, items, errors, now):
    # lielākais kritums augšā
    items = sorted(items, key=lambda x: x[1]["diff"] if x[1] and x[1]["diff"] is not None else 999)
    html, text = price_rows(items)
    notes = [NOTE]
    if errors:
        notes.append("Neizdevās atjaunot: " + "; ".join(errors))
    missing = []
    for issuer in dict.fromkeys(issuer_name(b) for b in bonds):
        try:
            if not get_news(issuer, 1):
                missing.append(issuer)
        except Exception as e:
            print("Ziņu pārbaude neizdevās:", issuer, e)
    if missing:
        notes.append("Ziņas netiek sekotas (emitents nav atrasts): " + ", ".join(missing))
    html += "".join(f'<p style="font:12px Arial;color:#666">{escape(n)}</p>' for n in notes)
    send_mail(f"📊 Obligācijas {now:%d.%m.%Y}", html, text + "\n\n" + "\n".join(notes))


def alert(bonds, items, state, now):
    alerted = state.setdefault("alerted", {})
    seen = state.setdefault("news", [])

    drops, new_alerted = [], dict(alerted)
    fresh = (now.date() - timedelta(days=5)).isoformat()
    for b, s in items:
        if not s or s["diff"] is None:
            continue
        old = alerted.get(b["isin"])
        if s["date"] < fresh or s["turnover"] < THIN_EUR:
            continue
        if old is None:
            hit = s["diff"] <= -DROP_PCT
        else:
            # jau brīdināts: raksta vēlreiz tikai, ja nokrīt vēl par DROP_PCT
            hit = s["price"] <= old * (1 - DROP_PCT / 100)
            if s["price"] >= old * (1 + DROP_PCT / 100) and s["diff"] > -DROP_PCT:
                new_alerted.pop(b["isin"], None)   # cena atguvusies
        if hit:
            drops.append((b, s))
            new_alerted[b["isin"]] = s["price"]

    news, failed = [], []
    since = (now - timedelta(days=NEWS_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    issuers = list(dict.fromkeys(issuer_name(b) for b in bonds))
    for issuer in issuers:
        try:
            for n in get_news(issuer):
                if n["published"] >= since and n["disclosureId"] not in seen:
                    news.append(n)
                    seen.append(n["disclosureId"])
        except Exception as e:
            failed.append(issuer)
            print("KĻŪDA ziņām", issuer, e)
    if failed and len(failed) == len(issuers):
        print("::warning::Neizdevās nolasīt nevienu ziņu")
    news.sort(key=lambda n: n["published"], reverse=True)

    if not drops and not news:
        print("Nekā jauna.")
    else:
        html, text, subj = "", "", []
        if drops:
            t_html, t_text = price_rows(drops)
            html += f"<h3 style='font-family:Arial'>Cena kritusies</h3>{t_html}<p style='font:12px Arial;color:#666'>{escape(NOTE)}</p>"
            text += "CENA KRITUSIES\n" + t_text + "\n\n"
            subj.append("🔻 " + ", ".join(f"{b['ticker']} {s['price']:.2f} ({s['diff']:+.1f}% pret 10d)" for b, s in drops))
        if news:
            html += "<h3 style='font-family:Arial'>Ziņas</h3>" + "".join(
                f'<p style="font:14px Arial"><b>{escape(n["company"])}</b> · {n["published"][:16]} · '
                f'{escape(n.get("cnsCategory") or "")}<br>'
                f'<a href="{escape(n["messageUrl"])}">{escape(n["headline"].strip())}</a></p>' for n in news)
            text += "ZIŅAS\n" + "\n".join(
                f"{n['published'][:16]} {n['company']}: {n['headline'].strip()}\n{n['messageUrl']}" for n in news)
            subj.append("📰 " + ", ".join(dict.fromkeys(n["company"] for n in news)))
        send_mail(" | ".join(subj)[:200], html, text)

    state["alerted"] = new_alerted
    state["news"] = seen[-500:]


def main():
    if "--report" not in sys.argv and "--alert" not in sys.argv:
        sys.exit(__doc__)
    now = datetime.now(TZ)
    bonds = load_bonds()
    prices = load_json(PRICES_FILE, {})
    state = load_json(STATE_FILE, {})
    items, errors = collect(bonds, prices, now)
    dry = "--dry-run" in sys.argv
    if not dry:
        save_json(PRICES_FILE, prices)
    if "--report" in sys.argv:
        report(bonds, items, errors, now)
    if "--alert" in sys.argv:
        alert(bonds, with_today(items, prices, now), state, now)
        if not dry:
            save_json(STATE_FILE, state)


if __name__ == "__main__":
    main()
