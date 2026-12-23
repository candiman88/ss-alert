"""
Rēķinu atgādinājumi uz Gmail.

Katru rītu izlasa rēķinus no Gmail (tikai lasa, neko nemaina) un atsūta e-pastu, ja:
  - pēc DAYS_BEFORE dienām jāmaksā rēķins, kas nav automātisks
  - gaidītais rēķins šomēnes nav atnācis
  - rēķins ir pieaudzis
  - atnācis neregulārs rēķins

Repo ir publisks, tāpēc summas un vārdi NEKAD netiek rakstīti logā, tikai e-pastā.
Jau nosūtītais tiek pārbaudīts pēc koda iepriekšējo e-pastu beigās.

  python bills_alert.py           -> ikdienas pārbaude
  python bills_alert.py --report  -> pārskats par visiem rēķiniem
"""

import email
import email.policy
import html
import imaplib
import os
import re
import smtplib
import subprocess
import sys
import tempfile
import traceback
from datetime import date, datetime, timedelta
from email.mime.text import MIMEText
from email.utils import parseaddr
from zoneinfo import ZoneInfo

# ---------- IESTATĪJUMI ----------
# auto: True = maksājas automātiski, atgādinājumu nesūta
# by:   līdz kuram mēneša datumam rēķinam jābūt atnākušam
BILLS = {
    "utilities": {"name": "Komunālie", "auto": False, "by": 18},
    "myfitness": {"name": "MyFitness", "auto": False, "by": 5},
    "parking": {"name": "Stāvvieta (EuroPark)", "auto": False, "by": 4},
    "tele2": {"name": "Tele2", "auto": False, "by": 8},
    "tele2_fwd": {"name": "Tele2 (pārsūtītais)", "auto": False, "by": 8},
}
DAYS_BEFORE = 3          # cik dienas pirms termiņa atgādināt
UTILITIES_LIMIT = 15     # komunālie: brīdina, ja par tik % vairāk nekā pirms gada
IGNORE = ("airbnb.com", "apple.com", "bolt.eu", "github.com")  # čeki, jau samaksāti
# ---------------------------------

TZ = ZoneInfo("Europe/Riga")
SUBJECT = "💶 Rēķini"
MONTHS = ["janvār", "februār", "mart", "aprīl", "maij", "jūnij",
          "jūlij", "august", "septembr", "oktobr", "novembr", "decembr"]
# dažos PDF burti "i" un "t" ir sabojāti ("bzvešana"), tāpēc šabloni ir vaļīgi
ITEMS = [
    ("Pārvaldīšana", r"^Pārvald"), ("Remontdarbu iemaksas", r"^Iemaksas"),
    ("Apdrošināšana", r"^Kopīpaš"), ("Apsardze", r"^Apsard"),
    ("Atkritumi", r"^A[tn]kr"), ("Apkure dzīvoklī", r"^Apkure dz"),
    ("Ūdens uzsildīšana", r"^Ūdens uzs"),
    ("Koplietošanas apkure un cirkulācija", r"^(Kopl\S+ apkure|Kars\S+ ūdens c)"),
    ("Koplietošanas elektrība", r"^Kopl\S+ ele"), ("Elektrība dzīvoklī", r"^Ele"),
    ("Aukstais ūdens", r"^Auks"), ("Koplietošanas ūdens", r"^Kopl\S+ ūdens"),
]


# ---------- lasīšana ----------

def num(s):
    s = s.replace("\xa0", "").replace(" ", "")
    if "," in s and "." in s:
        s = s.replace("." if s.rfind(",") > s.rfind(".") else ",", "")
    return float(s.replace(",", "."))


def find_date(s):
    m = re.search(r"(\d{1,2})\.\s?(\d{1,2})\.\s?(20\d\d)", s)
    if m:
        d, mo, y = map(int, m.groups())
    else:
        m = re.search(r"(20\d\d)\. gada (\d{1,2})\. (\w+)", s)
        if m:
            mo = next((i for i, n in enumerate(MONTHS, 1) if m[3].lower().startswith(n)), 0)
            y, d = int(m[1]), int(m[2])
        else:
            m = re.search(r"(20\d\d)-(\d\d)-(\d\d)", s)
            if not m:
                return None
            y, mo, d = map(int, m.groups())
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def pdf_text(data):
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        r = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, timeout=60)
    return r.stdout.decode("utf-8", "replace")


def body_text(msg):
    plain, rich = "", ""
    for p in msg.walk():
        if p.is_multipart() or p.get_filename():
            continue
        if p.get_content_type() in ("text/plain", "text/html"):
            raw = p.get_payload(decode=True) or b""
            t = raw.decode(p.get_content_charset() or "utf-8", "replace")
            if p.get_content_type() == "text/plain":
                plain += t
            else:
                t = re.sub(r"(?s)<(style|script).*?</\1>", " ", t)
                rich += html.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"\s+", " ", plain + " " + rich)


def pdfs(msg):
    return "\n".join(pdf_text(p.get_payload(decode=True) or b"") for p in msg.walk()
                     if (p.get_filename() or "").lower().endswith(".pdf"))


def parse_items(text):
    items = {}
    for line in text.splitlines():
        m = re.search(r"\s(?:0|12|21)\s+([\d.]+)\s+([\d.]+) (?:m²|m³|kWh|MWh|dz\.|mēn\.)\s+([\d.]+)\s*$", line)
        if m:
            for label, pat in ITEMS:
                if re.search(pat, line.strip()):
                    items[label] = tuple(float(x) for x in m.groups())  # cena, daudzums, summa
                    break
    return items


def parse_mail(msg):
    """E-pasts -> regulārs rēķins, neregulārs rēķins, cenas maiņa vai None."""
    sender = parseaddr(str(msg["From"]))[1].lower()
    domain = sender.split("@")[-1]
    subj = str(msg["Subject"] or "")
    low = subj.lower()
    got = email.utils.parsedate_to_datetime(str(msg["Date"])).astimezone(TZ).date()
    out = {"got": got, "sender": sender, "subject": subj}

    def bill(kind, month, amount, due, **extra):
        if not (month and amount and due):
            return dict(out, kind="broken", bill=kind)
        return dict(out, kind=kind, month=month, amount=num(amount[1]), due=due, **extra)

    if domain.endswith("spotify.com") or domain.endswith("netflix.com"):
        if re.search(r"price|cena|changes to your .*(subscription|plan)", low):
            t = body_text(msg)
            prices = re.findall(r"€\s?\d+[.,]\d\d|\d+[.,]\d\d\s?€", t)
            return dict(out, kind="price", service="Spotify" if "spotify" in domain else "Netflix",
                        prices=prices[:2])
        return None

    if "tele2 rēķins" in low:
        t = body_text(msg)
        nr = re.search(r"numurs: \d+-(\d\d)(\d\d)", t)
        m = re.search(r"Samaksāt līdz\s+([\d.,]+) €\s+\d+\s+([\d.]+)", t)
        kind = "tele2" if domain.endswith("manstele2.lv") else "tele2_fwd"
        return bill(kind, nr and f"20{nr[1]}-{nr[2]}", m, m and find_date(m[2]))

    if "apsaimniekošanu un komunālajiem" in low:
        t = pdfs(msg)
        nr = re.search(r"RĒĶINS Nr\. \d+/(\d\d)(\d\d)", t)
        due = re.search(r"Apmaksas termiņš:\s+(.+)", t)
        return bill("utilities", nr and f"20{nr[2]}-{nr[1]}",
                    re.search(r"Kopā apmaksai:\s+([\d.,]+)", t),
                    due and find_date(due[1]), items=parse_items(t),
                    total=(lambda m: num(m[1]) if m else None)(re.search(r"Rēķina summa:\s+([\d.,]+)", t)))

    if domain.endswith("myfitness.lv") and "rēķins" in low:
        t = pdfs(msg)
        due = re.search(r"Termiņš:\s+([\d.]+)", t)
        due = due and find_date(due[1])
        return bill("myfitness", due and due.strftime("%Y-%m"),
                    re.search(r"Kopā apmaksai\s+([\d.,]+)", t), due)

    if domain.endswith("europark.lv") and "rekins" in low:
        t = pdfs(msg)
        # mēneša nosaukums PDF failā mēdz būt sabojāts, tāpēc mēnesi ņem no rēķina numura (MMGG/...)
        nr = re.search(r"Nr\. (\d\d)(\d\d)/", t)
        # dažos rēķinos termiņa rinda ir pilnībā sabojāta; visos nolasāmajos tas ir 10. datums
        d = re.search(r"Apmaksas datums\s+20\d\d\. gada (\d{1,2})\.", t)
        due = nr and find_date(f"{d[1] if d else 10}.{nr[1]}.20{nr[2]}")
        return bill("parking", due and due.strftime("%Y-%m"),
                    re.search(r"apmaksai EUR\s+([\d.,]+)", t), due)

    # neregulārie
    if (re.search(r"rēķin|rekin|invoice|pavadzīme", low) and "apmaksāts" not in low
            and not any(domain == d or domain.endswith("." + d) for d in IGNORE)):
        t = body_text(msg) + "\n" + pdfs(msg)
        a = re.search(r"(?i)(?:apmaksai|kopā|total|amount due|summa)[^\d\n]{0,40}?(\d[\d ]*[.,]\d\d)(?!\d)", t)
        d = re.search(r"(?i)(?:termiņ\w*|samaksāt līdz|apmaksas datums|due date|due)[^\d\n]{0,30}(.{0,40})", t)
        return dict(out, kind="irregular", amount=num(a[1]) if a else None, due=find_date(d[1]) if d else None)
    return None


def fetch(user, pwd):
    """Atgriež (rēķinu e-pasti, agrāk nosūtīto kodu kopa). Pastkaste atvērta tikai lasīšanai."""
    query = ("newer_than:400d {subject:rēķins subject:rēķinu subject:rekins subject:invoice "
             "subject:pavadzīme from:spotify.com from:netflix.com}")
    with imaplib.IMAP4_SSL("imap.gmail.com", timeout=60) as im:
        im.login(user, pwd)
        box = "INBOX"
        for line in im.list()[1]:
            if b"\\All" in line:   # "All Mail" nosaukums atkarīgs no Gmail valodas
                box = re.search(rb'"([^"]+)"\s*$', line)[1].decode()
        if im.select(f'"{box}"', readonly=True)[0] != "OK":
            raise RuntimeError("mailbox")

        def search(q):
            im.literal = q.encode("utf-8")
            typ, data = im.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
            if typ != "OK":
                raise RuntimeError("search")
            return data[0].split() if data and data[0] else []

        def get(uid):
            data = im.uid("FETCH", uid, "(BODY.PEEK[])")[1]
            raw = next(p[1] for p in data if isinstance(p, tuple))
            return email.message_from_bytes(raw, policy=email.policy.default)

        mails, sent = [], set()
        for uid in search(query):
            m = get(uid)
            if parseaddr(str(m["From"]))[1].lower() == user.lower() and SUBJECT in str(m["Subject"]):
                continue
            mails.append(m)
        for uid in search(f'newer_than:60d from:{user} subject:"Rēķini"'):
            m = get(uid)
            if (parseaddr(str(m["From"]))[1].lower() == user.lower()
                    and str(m["Subject"]).startswith(SUBJECT)):
                sent |= set(re.findall(r"\[([\w:.@-]+)\]", body_text(m)))
    return mails, sent


# ---------- loģika ----------

def eur(x):
    return f"{x:.2f} €".replace(".", ",")


def day(d):
    return f"{d:%d.%m.}"


def month_name(m, shift=0):
    """'2026-12' -> 'dec. 2026'; shift=-1 -> iepriekšējais mēnesis."""
    n = int(m[:4]) * 12 + int(m[5:]) - 1 + shift
    names = ["janv.", "febr.", "marts", "apr.", "maijs", "jūn.",
             "jūl.", "aug.", "sept.", "okt.", "nov.", "dec."]
    return f"{names[n % 12]} {n // 12}"


def change(a, m_a, b, m_b):
    return f"{eur(a)} ({month_name(m_a)}) → {eur(b)} ({month_name(m_b)}), {100 * (b / a - 1):+.0f}%"


def explain(new, old):
    """Trīs lielākie iemesli, kāpēc komunālie pieauga (bez PVN)."""
    diff = []
    for label in set(new) | set(old):
        p1, q1, s1 = new.get(label, (0, 0, 0))
        p0, q0, s0 = old.get(label, (0, 0, 0))
        if s1 - s0 >= 0.5:
            why = ""
            if p0 and q0 and label in ("Apkure dzīvoklī", "Elektrība dzīvoklī", "Aukstais ūdens", "Ūdens uzsildīšana"):
                why = f" (cena {100 * (p1 / p0 - 1):+.0f}%, patēriņš {100 * (q1 / q0 - 1):+.0f}%)"
            diff.append((s1 - s0, f"      {label}: +{eur(s1 - s0)}{why}"))
    return [t for _, t in sorted(diff, reverse=True)[:3]]


def organise(parsed):
    bills = {k: {} for k in BILLS}
    for p in sorted((p for p in parsed if p and p["kind"] in BILLS), key=lambda p: p["got"]):
        bills[p["kind"]][p["month"]] = p   # dublikāti: paliek jaunākais
    return bills


def check(parsed, sent, today):
    """Atgriež (sadaļas, kodi)."""
    bills = organise(parsed)
    pay, up, irregular, missing, keys = [], [], [], [], []

    def add(lst, key, *lines):
        if key not in sent and key not in keys:
            keys.append(key)
            lst.extend(lines)

    this = today.strftime("%Y-%m")
    for k, cfg in BILLS.items():
        months = sorted(bills[k])
        for m in months:
            b = bills[k][m]
            if not cfg["auto"] and b["due"] - timedelta(days=DAYS_BEFORE) <= today <= b["due"]:
                add(pay, f"pay:{k}:{m}", f"  • {cfg['name']}: {eur(b['amount'])}, līdz {day(b['due'])}")
        if months and today.day > cfg["by"] and this not in bills[k]:
            add(missing, f"miss:{k}:{this}", f"  • {cfg['name']}: parasti atnāk līdz {cfg['by']}. datumam")
        if not months or (today - bills[k][months[-1]]["got"]).days > 25:
            continue
        m = months[-1]
        new = bills[k][m]
        if k == "utilities":
            m_old = f"{int(m[:4]) - 1}{m[4:]}"
            old = bills[k].get(m_old)
            a, b = new["total"], old and old["total"]
            if a and b and a > b * (1 + UTILITIES_LIMIT / 100):
                add(up, f"up:{k}:{m}", f"  • {cfg['name']}: {change(b, m_old, a, m)}",
                    f"      Patēriņš {month_name(m_old, -1)} → {month_name(m, -1)}, bez PVN:",
                    *explain(new["items"], old["items"]))
        elif len(months) > 1:
            old = bills[k][months[-2]]
            if new["amount"] > old["amount"] + 0.005:
                add(up, f"up:{k}:{m}", f"  • {cfg['name']}: {change(old['amount'], months[-2], new['amount'], m)}")

    for p in parsed:
        if not p:
            continue
        ref = f"{p['got']:%Y%m%d}-{re.sub(r'[^a-z0-9.-]', '', p['sender'].split('@')[-1])}"
        age = (today - p["got"]).days
        if p["kind"] == "price" and age <= 10:
            add(up, f"price:{ref}", f"  • {p['service']}: mainās cena {' → '.join(p['prices'])}".rstrip())
        elif p["kind"] == "broken" and age <= 10:
            add(irregular, f"broken:{p['bill']}:{ref}",
                f"  • {BILLS[p['bill']]['name']}: rēķins atnāca, bet summu neizdevās nolasīt. Atver e-pastu.")
        elif p["kind"] == "irregular":
            tag = f"{ref}-{sum(map(ord, p['subject'])) % 10000}"
            line = (f"  • {p['subject'][:80]}\n      no {p['sender']}, "
                    f"{eur(p['amount']) if p['amount'] else 'summa nav atrasta'}, "
                    f"{'līdz ' + day(p['due']) if p['due'] else 'termiņš nav atrasts'}")
            if age <= 10:
                add(irregular, f"new:{tag}", line)
            if p["due"] and p["got"] < p["due"] - timedelta(days=DAYS_BEFORE) <= today <= p["due"]:
                add(pay, f"pay:{tag}", line)

    parts = [("Drīz jāmaksā", pay), ("Pieaudzis", up), ("Neregulāri rēķini", irregular),
             ("Nav atnācis", missing)]
    return [(t, l) for t, l in parts if l], keys


def report(parsed, today):
    bills = organise(parsed)
    lines = []
    for k, cfg in BILLS.items():
        lines.append(f"{cfg['name']}{' (automātisks)' if cfg['auto'] else ''}")
        rows = sorted(bills[k].items())[-13:]
        for m, b in rows:
            lines.append(f"  {m}: {eur(b['amount'])}")
        if rows:
            lines.append(f"  vidēji: {eur(sum(b['amount'] for _, b in rows) / len(rows))}")
        else:
            lines.append("  nav atrasts neviens rēķins")
        lines.append("")
    totals = {}
    for k in BILLS:
        for m, b in bills[k].items():
            totals.setdefault(m, []).append(b["amount"])
    lines.append("Kopā mēnesī (tikai atrastie rēķini, bez Spotify un Netflix)")
    lines += [f"  {m}: {eur(sum(v))} ({len(v)} no {len(BILLS)})" for m, v in sorted(totals.items())[-13:]]
    return "\n".join(lines)


def send_mail(user, pwd, subject, body):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, user, user
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pwd)
        s.sendmail(user, [user], msg.as_string())


def main():
    user, pwd = os.environ["GMAIL_ADDRESS"].strip(), os.environ["GMAIL_APP_PASSWORD"]
    today = datetime.now(TZ).date()
    mails, sent = fetch(user, pwd)
    parsed = [parse_mail(m) for m in mails]
    if "--report" in sys.argv:
        send_mail(user, pwd, f"{SUBJECT}: pārskats {today:%d.%m.%Y}", report(parsed, today))
        print("Pārskats nosūtīts.")
        return
    parts, keys = check(parsed, sent, today)
    if not parts:
        print("Nav nekā jauna.")
        return
    body = "\n\n".join(t + ":\n" + "\n".join(l) for t, l in parts)
    body += "\n\n" + " ".join(f"[{k}]" for k in keys)
    send_mail(user, pwd, f"{SUBJECT}: " + ", ".join(t.lower() for t, _ in parts), body)
    print("E-pasts nosūtīts.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:   # logs ir publisks: tikai kļūdas tips un rinda, bez satura
        print("KĻŪDA:", type(e).__name__, "rindas", [f.lineno for f in traceback.extract_tb(e.__traceback__)])
        sys.exit(1)
