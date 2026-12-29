"""
Zeme pārdošanai tālāk: raksta, ja gabals ir tik lēts, ka pēc izmaksām un nodokļa var nopelnīt ~20% gadā.
Avoti: ss.com + izsoles.ta.gov.lv. Vērtība: VZD reģistrētie darījumi (land_model.py).
"""
import json, os, re
from datetime import datetime
import requests
import izsoles_alert as iz
import land_alert as L
import land_model
from flip_alert import eur, n0, send_email

# ---------------- KONFIGURĀCIJA ----------------
MIN_PRICE, MAX_PRICE = 3_000, 60_000
MIN_M2, MAX_M2 = land_model.MIN_M2, land_model.MAX_M2
TARGET = 0.20               # peļņa gadā pēc izmaksām un nodokļa
HOLD = 1.0                  # gadi līdz pārdošanai
RESALE = {True: 0.84, False: 0.65}      # par kādu daļu no vērtējuma lēti gabali reāli pārdoti tālāk (drošs / nedrošs vērtējums)
DUTY, FEES, SELL, TAX, PROP_TAX = 0.015, 200, 0.03, 0.255, 0.0075       # nodeva, notārs, pārdošana, kapitāla pieaugums, NĪN no pārd. cenas
TOO_CHEAP = 0.20            # lētāk par 20% no vērtības parasti ir kļūda cenā vai domājamā daļa
MISSES = 10

MUNIS = {"Salaspils nov.", "Ķekavas nov.", "Mārupes nov.", "Olaines nov.", "Ogres nov."}
SS_PLACES = {"riga-region": ["salaspils", "salaspils-l-t", "kekavas-pag", "balozi", "baldone", "baldones-l-t", "daugmales-pag",
                             "marupes-pag", "babites-pag", "salas-pag", "olaine", "olaines-pag"],
             "ogre-and-reg": ["ogre", "ogresgala-pag", "ikskile", "ikskiles-l-t"]}
RED_FLAGS = {"domājamā daļa": r"domājam\w+ daļ", "noma": r"\bnom[aāu]s?\b|iznomā", "mitrs/purvains": r"mitr[asu]|purv|applū|appludin",
             "dārziņš/kooperatīvs": r"dārzkop|mazdārziņ|dārziņ|kooperatīv|vasarnīc", "elektrolīnija/gāzesvads": r"elektrolīnij|augstsprieg|gāzes ?vad",
             "servitūts/apgrūtinājums": r"servitūt|apgrūtināj|aizsargjosl", "komunikācijas par papildu maksu": r"(?:komunikāc|pieslēg|izbūv)[^.]{0,80}(?:nav iekļaut|neietver|papildus|atsevišķ)|(?:nav iekļaut|neietver)[^.]{0,60}(?:komunikāc|pieslēg|izbūv)",
             "nav ceļa": r"nav (?:piebrau|ceļ)", "ķīla/parāds": r"hipotēk|ķīl[aā]\b|parād"}
STATE_FILE = "seen_landflip.json"


# ---------------- PEĻŅA ----------------
def profit(price, sale):
    """-> (peļņa €, atdeve gadā)"""
    cost = price * (1 + DUTY) + FEES
    gain = sale * (1 - SELL) - cost
    p = gain - max(gain, 0) * TAX - PROP_TAX * sale * HOLD
    return p, (max(1 + p / cost, 0)) ** (1 / HOLD) - 1


def max_price(sale):
    """Augstākā cena, pie kuras atdeve vēl ir TARGET."""
    k = (1 + TARGET) ** HOLD - 1
    cost = sale * ((1 - TAX) * (1 - SELL) - PROP_TAX * HOLD) / (k + 1 - TAX)
    return max(0, (cost - FEES) / (1 + DUTY))


# ---------------- VĒRTĒŠANA ----------------
def locate(parts, cache):
    """Pilsētu sludinājumos nav ciema ('Salaspils, Meiju iela'), tāpēc tad ielu meklē pilsētā vai pagastā."""
    street, village, parish = (x.replace("l. t.", "pagasts") for x in parts)
    if village:
        return L.geocode((street, village, parish), cache)
    pos, level = L.geocode((street, parish, ""), cache)
    rural = re.search(r"pag|nov", parish)
    return pos, "pagasts" if level == "ciems" and rural else level        # pagasta centrs vērtēšanai neder


def evaluate(a, b, zones, covered, cache):
    """Papildina a; atgriež 'hit' | 'doubt' | 'miss' | None un iemeslu."""
    if not a.get("m2") or not MIN_M2 <= a["m2"] <= MAX_M2:
        return None, "platība"
    known = next((c for c in a["cads"] if c in b["pos"].index), None)
    if known:                                       # precīzākā vieta: pēc kadastra numura
        a["pos"], a["level"] = tuple(b["pos"].loc[known]), "kadastrs"
    if not a["pos"]:
        a["pos"], a["level"] = locate(a["parts"], cache)
    if not a["pos"] or a["level"] == "pagasts":
        return None, "nezināma vieta"
    v = land_model.value(b, *a["pos"], a["m2"], a["cads"][0] if a["cads"] else "")
    if not v or v["muni"] not in MUNIS:
        return None, "cita vieta"
    exact = a["level"] in ("kadastrs", "karte", "iela")
    a["v"], a["reliable"] = v, v["reliable"] and exact
    a["sale"] = v["mid"] * RESALE[a["reliable"]]
    a["max"] = round(max_price(a["sale"]), -1)
    a["profit"], a["ret"] = profit(a["price"], a["sale"])
    a["below"] = 1 - a["price"] / v["mid"]
    a["build"] = L.buildability(a["cads"], zones, covered)
    a["flags"] = [k for k, p in RED_FLAGS.items() if re.search(p, a["text"].lower())]
    own = next((c for c in a["cads"] if c in b["last"].index), None)
    a["own"] = b["last"].loc[own].to_dict() if own else None
    if a["price"] > a["max"]:
        return "miss", ""
    use = a["use"].lower()
    why = ("apbūve apšaubāma" if a["build"][0] in (2, 4) else
           "nav apbūves zeme" if a["build"][0] and re.search(r"lauksaimn|mež|dārz", use) else
           "uz zemes ir ēkas" if a["use"] == "ar ēkām" else
           "aizdomīgi zema cena" if a["src"] == "ss.com" and a["price"] < TOO_CHEAP * v["mid"] else
           "domājamā daļa vai noma" if {"domājamā daļa", "noma"} & set(a["flags"]) else "")
    return ("doubt", why) if why else ("hit", "")


# ---------------- E-PASTS ----------------
def place(a):
    return a.get("title") or ", ".join(x for x in a["parts"] if x)


def card(a):
    v = a["v"]
    row = lambda k, x: f'<tr><td style="padding:3px 0;color:#555;vertical-align:top;width:36%">{k}</td><td>{x}</td></tr>' if x else ""
    conf = "drošs, kaimiņu cenas līdzīgas" if a["reliable"] else "<b>nedrošs</b>, " + (
        "kaimiņu cenas ļoti dažādas" if not v["reliable"] else "zināms tikai ciems")
    old = f' <span style="color:#1a7f37">(bija {eur(a["old"])})</span>' if a.get("old") else ""
    dl = f' · pieteikties līdz <b>{a["deadline"]:%d.%m.%Y %H:%M}</b>, cena var kāpt' if a.get("deadline") else ""
    comps = "".join(f'<tr><td style="padding:2px 8px 2px 0">{c["date"]:%m.%Y}</td><td style="padding-right:8px">{c["km"]:.1f} km</td><td style="padding-right:8px">{n0(c["m2"])} m²</td>'
                    f'<td style="padding-right:8px">{eur(c["price"])}</td><td>{c["pm2"]:.0f} €/m²</td></tr>' for c in v["comps"])
    lat, lon = a["pos"]
    ok = a["price"] <= a["max"]
    return f"""
<div style="border:1px solid #ddd;border-radius:8px;padding:14px 16px;margin:0 0 14px;font-family:Arial,sans-serif;font-size:14px;max-width:620px">
  <div style="font-size:12px;color:#777">{a['src']}{dl}</div>
  <div style="font-size:17px;font-weight:bold;margin:3px 0">{place(a)}</div>
  <div><b>{eur(a['price'])}</b>{old} · {n0(a['m2'])} m² · {a['price'] / a['m2']:.0f} €/m²</div>
  <div style="background:{'#eaf6ec' if ok else '#f6f8fa'};border-radius:6px;padding:9px 11px;margin:10px 0">
    <b>Maksā ne vairāk kā {eur(a['max'])}</b><br>
    Par {'pašreizējo izsoles' if a.get('deadline') else 'prasīto'} cenu: peļņa ap {eur(a['profit'])} ({a['ret'] * 100:.0f}%), ja pārdod gada laikā par {eur(a['sale'])}</div>
  <table style="width:100%;border-collapse:collapse;font-size:13px">
    {row("Tirgus vērtība", f"ap {eur(v['mid'])} (parasti {eur(v['low'])} – {eur(v['high'])}), cena {abs(a['below']) * 100:.0f}% {'zem' if a['below'] >= 0 else 'virs'} tās")}
    {row("Vērtējums", conf)}
    {row("Pārdošanas ātrums", f"{v['sales12']} mājas gabali pārdoti gadā 3 km rādiusā")}
    {row("Apbūve", f"{a['build'][1]} {a['build'][2]}")}
    {row("⚠️ Tekstā minēts", ", ".join(a['flags']))}
    {row("Komunikācijas tekstā", ", ".join(L.features(a['text'])))}
    {row("Šī zeme pēdējoreiz pārdota", f"{a['own']['date']:%m.%Y} par {eur(a['own']['price'])}" if a['own'] else "")}
    {row("Kadastra nr.", ", ".join(a['cads'][:3]))}
  </table>
  <div style="font-size:12px;color:#555;margin-top:10px">Tuvākie reālie darījumi</div>
  <table style="font-size:12px;border-collapse:collapse">{comps}</table>
  <div style="margin-top:10px"><a href="{a['url']}">Sludinājums</a> · <a href="https://www.google.com/maps?q={lat:.5f},{lon:.5f}">Karte</a>
  · <a href="https://geolatvija.lv">Zonējums</a> · <a href="https://www.kadastrs.lv">Kadastrs</a></div>
</div>"""


FOOT = ('<p style="font-family:Arial;font-size:11px;color:#888;max-width:620px">Tas ir saraksts pārbaudei, nevis ieteikums pirkt. Vērtējums neredz mitrumu, piekļuvi un pieslēgumus: '
        'pirms pirkšanas pārbaudi ceļu, elektrību, plūdu risku un zonējumu. Lēti gabali agrāk pārdoti tālāk par 84% no vērtējuma (nedrošiem 65%), to jau ietver maksimālā cena. '
        'Dati: Valsts zemes dienests (CC BY 4.0), ss.com, izsoles.ta.gov.lv, OpenStreetMap.</p>')


def build_email(hits, doubts, misses, first):
    head = '<h3 style="font-family:Arial;margin:18px 0 8px">{}</h3>'
    hits.sort(key=lambda a: (not a["reliable"], -a["ret"]))
    html = "".join(card(a) for a in hits[:40]) or '<p style="font-family:Arial">Šobrīd neviens gabals nav pietiekami lēts.</p>'
    line = lambda a, x: (f'<li style="margin:0 0 5px"><a href="{a["url"]}">{place(a)}</a>: {eur(a["price"])}, {n0(a["m2"])} m², '
                         f'vērtība ap {eur(a["v"]["mid"])}, maks. {eur(a["max"])}{x}</li>')
    ul = '<ul style="font-family:Arial;font-size:13px;max-width:620px;padding-left:18px">{}</ul>'
    if doubts:
        html += head.format("Lēti, bet ar jautājumu") + ul.format("".join(line(a, f" · {a['why']}") for a in doubts[:20]))
    if first and misses:
        misses.sort(key=lambda a: a["price"] / max(a["max"], 1))
        html += head.format("Tuvākie, kas neder (var kaulēties)") + ul.format("".join(
            line(a, f" · jānokaulē {100 * (1 - a['max'] / a['price']):.0f}%" + ("" if a["reliable"] else " · nedrošs vērtējums")) for a in misses[:MISSES]))
    return f"💰 Zeme pārdošanai tālāk: {len(hits)} {'atrasti' if first else 'jauni'}" + (f" + {len(doubts)} ar jautājumu" if doubts else ""), html + FOOT


def row_area(t):
    """Platība no saraksta rindas; 'Mežkalnu 22 1603 m²' -> 1603, nevis 221603."""
    m = re.findall(r"(\d+(?:[.,]\d+)?)\s*(m²|m2|ha)", t)
    return float(m[-1][0].replace(",", ".")) * (10_000 if m[-1][1] == "ha" else 1) if m else None


# ---------------- MAIN ----------------
def main():
    st = json.load(open(STATE_FILE, encoding="utf-8")) if os.path.exists(STATE_FILE) else {}
    first, seen, cache = not st, st.get("seen", {}), st.get("geo", {})
    b = land_model.get_model()
    new, active = [], {}
    for region, places in SS_PLACES.items():
        for a in L.scrape_ss(region):
            slug = a["url"].split(f"/{region}/")[-1].split("/")[0]
            old = seen.get(a["id"])
            active[a["id"]] = a["price"] or 0
            if slug not in places or not a["price"] or not MIN_PRICE <= a["price"] <= MAX_PRICE:
                continue
            if old is None or not old or a["price"] < old:           # jauns vai kļuvis lētāks
                m2 = row_area(a["row"])
                if m2 and not MIN_M2 <= m2 <= MAX_M2:
                    continue
                try:
                    ad = L.parse_ss_ad(iz.get(a["url"]), a)
                except requests.RequestException as e:
                    print("Neizdevās atvērt, mēģinās rīt:", a["url"][-40:], type(e).__name__)
                    active.pop(a["id"])
                    if old is not None:
                        active[a["id"]] = old
                    continue
                ad["m2"] = m2 or ad["m2"]
                if old:
                    ad["old"] = old
                new.append(ad)
    active.update({k: v for k, v in seen.items() if k.startswith("iz")})
    try:
        for a in L.scrape_iz(seen, datetime.now(iz.TZ)):
            active[a["id"]] = a.get("price", 0)
            if not a.get("skip") and MIN_PRICE <= a["price"] <= MAX_PRICE:
                new.append(a)
    except (requests.RequestException, RuntimeError) as e:
        print("Izsoles šoreiz izlaistas:", e)
    print(f"Jauni gabali, ko vērtēt: {len(new)}")

    out, why, dup = {"hit": [], "doubt": [], "miss": []}, {}, set()
    zones, covered = L.load_zones() if new else ({}, set())
    for a in new:
        kind, reason = evaluate(a, b, zones, covered, cache)
        if not kind:
            why[reason] = why.get(reason, 0) + 1
            continue
        key = (round(a["pos"][0], 3), round(a["pos"][1], 3), a["price"], round(a["m2"]))      # viens gabals vairākos sludinājumos
        if key in dup:
            why["dublikāts"] = why.get("dublikāts", 0) + 1
            continue
        dup.add(key)
        a["why"] = reason
        out[kind].append(a)
        if kind != "miss":
            print(f"{kind:5} {eur(a['price']):>8} vērt. {eur(a['v']['mid']):>8} maks. {eur(a['max']):>8} {a['ret'] * 100:4.0f}% {'drošs' if a['reliable'] else 'nedrošs':7} {a['build'][1]} | {place(a)} {reason}")
    print({k: len(v) for k, v in out.items()}, "izlaisti:", why)

    if out["hit"] or out["doubt"] or first:
        subject, html = build_email(out["hit"], out["doubt"], out["miss"], first)
        if os.environ.get("EMAIL_USER"):
            send_email(subject, html)
        else:
            open("preview_landflip.html", "w", encoding="utf-8").write(html)
            print(subject)
    json.dump({"seen": active, "geo": cache}, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


if __name__ == "__main__":
    main()
