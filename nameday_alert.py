"""
Vārda dienu atgādinājumi uz Gmail.

Katru rītu pārbauda, vai kādam no taviem cilvēkiem ir vārda diena
šodien vai pēc DAYS_AHEAD dienām, un atsūta e-pastu.

Cilvēku saraksts (viena rinda = viens cilvēks, "Vārds;piezīme"):
  - no GitHub secret PEOPLE (ieteicams, jo repo ir publisks), vai
  - no faila people.txt blakus šim skriptam.

Lokāla pārbaude (bez e-pasta):
  python nameday_alert.py --list     -> parāda katra cilvēka datumu
  python nameday_alert.py --dry-run  -> parāda, ko šodien sūtītu
"""

import json
import os
import smtplib
import sys
import unicodedata
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).parent
DAYS_AHEAD = [0, 3]  # 0 = šodien, 3 = brīdinājums 3 dienas iepriekš
TZ = ZoneInfo("Europe/Riga")

MONTHS = ["janvāris", "februāris", "marts", "aprīlis", "maijs", "jūnijs",
          "jūlijs", "augusts", "septembris", "oktobris", "novembris", "decembris"]


def norm(s):
    """Mazie burti, bez garumzīmēm: 'Voldemārs' -> 'voldemars'."""
    s = unicodedata.normalize("NFKD", s.strip().lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def load_people():
    raw = os.environ.get("PEOPLE", "").strip()
    if not raw and (HERE / "people.txt").exists():
        raw = (HERE / "people.txt").read_text(encoding="utf-8")
    people = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, note = line.partition(";")
        people.append((name.strip(), note.strip()))
    return people


def build_index(cal):
    """vārds -> saraksts ar datumiem 'MM-DD'. Oficiālais kalendārs pirmajā vietā."""
    exact, loose = {}, {}
    for kind in ("official", "extended"):
        for day, lists in cal.items():
            for n in lists[kind]:
                exact.setdefault(n.lower(), []).append(day)
                loose.setdefault(norm(n), []).append(day)
    return exact, loose


def find_days(name, exact, loose):
    days = exact.get(name.lower()) or loose.get(norm(name)) or []
    return list(dict.fromkeys(days))  # bez dublikātiem, secība saglabāta


def fmt(day):
    m, d = day.split("-")
    return f"{int(d)}. {MONTHS[int(m) - 1]}"


def send_mail(subject, body):
    user = os.environ["GMAIL_USER"]
    pwd = os.environ["GMAIL_APP_PASSWORD"]
    to = os.environ.get("MAIL_TO", user)
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pwd)
        s.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())


def main():
    cal = json.loads((HERE / "namedays_lv.json").read_text(encoding="utf-8"))
    exact, loose = build_index(cal)
    people = load_people()
    if not people:
        sys.exit("Nav neviena cilvēka (PEOPLE secret vai people.txt ir tukšs).")

    # vārds nav kalendārā -> brīdinājums logā
    for name, _ in people:
        if not find_days(name, exact, loose):
            print(f"BRĪDINĀJUMS: '{name}' nav atrasts vārda dienu kalendārā")

    if "--list" in sys.argv:
        rows = []
        for name, note in people:
            for day in find_days(name, exact, loose):
                rows.append((day, name, note))
        for day, name, note in sorted(rows):
            print(f"{fmt(day):>16}  {name}" + (f" ({note})" if note else ""))
        return

    today = datetime.now(TZ).date()
    lines_today, lines_soon = [], []
    for ahead in DAYS_AHEAD:
        date = today + timedelta(days=ahead)
        key = date.strftime("%m-%d")
        for name, note in people:
            if key in find_days(name, exact, loose):
                who = name + (f" ({note})" if note else "")
                if ahead == 0:
                    lines_today.append(who)
                else:
                    lines_soon.append(f"{who} – {fmt(key)}, pēc {ahead} dienām")

    if not lines_today and not lines_soon:
        print(f"{today}: nevienam no taviem cilvēkiem nav vārda dienas.")
        return

    if lines_today:
        subject = "🎉 Šodien vārda diena: " + ", ".join(lines_today)
    else:
        subject = "📅 Drīz vārda diena: " + ", ".join(l.split(" – ")[0] for l in lines_soon)

    body = []
    if lines_today:
        body += ["Šodien vārda diena:"] + [f"  • {l}" for l in lines_today] + [""]
    if lines_soon:
        body += ["Drīzumā:"] + [f"  • {l}" for l in lines_soon] + [""]
    all_today = cal[today.strftime("%m-%d")]["official"]
    body.append(f"Šodienas vārdi kalendārā: {', '.join(all_today) or '–'}")
    body = "\n".join(body)

    if "--dry-run" in sys.argv:
        print(subject + "\n\n" + body)
        return
    send_mail(subject, body)
    print("Nosūtīts:", subject)


if __name__ == "__main__":
    main()
