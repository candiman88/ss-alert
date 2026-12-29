"""
Apbūves zemes vērtība pēc VZD reģistrētiem darījumiem.
Vērtība = tuvāko pārdoto mājas gabalu mediāna, svērta pēc attāluma, vecuma un platības, pārrēķināta uz šodienas cenām.
"""
import os, pickle, re
import numpy as np
import pandas as pd
import requests
from scipy.spatial import cKDTree

API = "https://data.gov.lv/dati/api/3/action/package_show?id=c6cadef0-248a-4ac7-8ab6-bc6a49e7a807"
CACHE, VERSION = "cache/land_model.pkl", 1
UA = {"User-Agent": "Mozilla/5.0"}
MIN_M2, MAX_M2 = 500, 6000
RELIABLE_SPREAD = 0.65      # log(augšējā/apakšējā kvartile); šaurākiem tipiskā kļūda ~15-22%, platākiem ~40%


def xy(lat, lon):
    return np.column_stack([np.atleast_1d(lon) * 111_320 * np.cos(np.radians(56.95)), np.atleast_1d(lat) * 111_340])


def wq(v, w, q):
    o = np.argsort(v)
    c = np.cumsum(w[o])
    return v[o][min(np.searchsorted(c, q * c[-1]), len(v) - 1)]


def years(dates):
    return dates.dt.year + dates.dt.dayofyear / 366


def train(sales_csv, coord_csv):
    d = pd.read_csv(sales_csv, dtype=str, encoding="utf-8-sig")
    k = pd.read_csv(coord_csv, dtype=str, encoding="utf-8-sig", usecols=["ParCadNr", "DeaId", "DdN", "DdE"])
    pos = k.dropna().assign(cad=k.ParCadNr.str.zfill(11)).drop_duplicates("cad").set_index("cad")[["DdN", "DdE"]].astype(float)
    d = d.merge(k.drop_duplicates("DeaId")[["DeaId", "DdN", "DdE"]], on="DeaId", how="left")
    f = lambda c: pd.to_numeric(d[c], errors="coerce")
    d = pd.DataFrame({
        "cad": d.ParCadNrList.str.zfill(11), "date": pd.to_datetime(d.DeaDate), "price": f("DeaAmount"), "m2": f("ParTotalArea"),
        "lat": f("DdN"), "lon": f("DdE"), "one": (f("ParCount") == 1) & (d.ParShareParts == d.ParNrOfShares), "pur": d.PurCode,
        "pub": d.CuprPersType.isin(["Pašvaldība", "Valsts"]), "muni": d.ArDistrict.fillna(d.ArCity),
        "town": np.where(d.ArCity.notna(), d.ArCity, d.ArParish.fillna("") + ", " + d.ArDistrict.fillna(""))})
    d = d[d.one & (d.price > 0)]
    last = d.sort_values("date").groupby("cad")[["date", "price"]].last()          # kad šī pati zeme pārdota pēdējoreiz
    s = d[d.pur.isin(["0600", "0601"]) & d.m2.between(MIN_M2, MAX_M2) & d.lat.notna() & ~d["pub"]].copy()   # privātmāju apbūve
    s["pm2"] = s.price / s.m2
    s = s[s.pm2.between(.2, 400)].sort_values("date").reset_index(drop=True)
    s["ly"], s["t"], s["yr"] = np.log(s.pm2), years(s.date), s.date.dt.year
    # cenu indekss: gada mediāna, atskaitot katras vietas cenu līmeni
    n = s.yr.value_counts()
    ys = sorted(n[n >= 300].index)
    mkt = s.town.where(s.town.map(s.town.value_counts()) >= 150, "cits: " + s.muni.fillna(""))
    ix = pd.Series(0., index=ys)
    q = s[s.yr.isin(ys)]
    for _ in range(30):
        fe = (q.ly - q.yr.map(ix)).groupby(mkt[q.index]).median()
        ix = (q.ly - mkt[q.index].map(fe)).groupby(q.yr).median()
        ix -= ix.iloc[0]
    b = {"version": VERSION, "ts": np.array(ys) + .5, "ix": ix.values, "pos": pos, "last": last}
    s = s[s.pm2 > .5].copy()
    s["adj"] = s.ly - np.interp(s.t, b["ts"], b["ix"])
    a, l = s.adj - s.groupby("town").adj.transform("median"), np.log(s.m2) - np.log(s.m2).groupby(s.town).transform("median")
    b["el"] = float(np.polyfit(l[a.abs() < 1], a[a.abs() < 1], 1)[0])              # lielākam gabalam zemāka m2 cena
    b["s"] = s[["cad", "date", "t", "price", "m2", "pm2", "adj", "lat", "lon", "town", "muni"]].reset_index(drop=True)
    return b


def prepare(b):
    s = b["s"]
    b["tree"] = cKDTree(xy(s.lat.values, s.lon.values))
    b["a"] = {"t": s.t.values, "adj": s.adj.values - b["el"] * np.log(s.m2.values), "lm": np.log(s.m2.values), "cad": s.cad.values}
    return b


def value(b, lat, lon, m2, cad="", when=None):
    """-> {'low','mid','high' (€), 'n', 'radius', 'reliable', 'comps', 'muni', 'town', 'sales12'} vai None"""
    when = pd.Timestamp(when or pd.Timestamp.now()).normalize()
    t, a, p = when.year + when.dayofyear / 366, b["a"], xy(lat, lon)[0]
    for r in (600, 1500, 3500, 8000):
        i = np.array(b["tree"].query_ball_point(p, r), int)
        if len(i):
            i = i[(a["t"][i] < t - .03) & (a["t"][i] > t - 5) & (a["cad"][i] != cad)]
        if len(i) >= 8:
            break
    if len(i) < 5:
        return None
    dist = np.hypot(*(b["tree"].data[i] - p).T)
    w = np.exp(-dist / (r / 2)) * .5 ** ((t - a["t"][i]) / 2) * np.exp(-np.abs(a["lm"][i] - np.log(m2)) / .5) + 1e-9
    base = b["el"] * np.log(m2) + np.interp(t, b["ts"], b["ix"])
    lo, mid, hi = (float(np.exp(wq(a["adj"][i], w, q) + base) * m2) for q in (.25, .5, .75))
    s, top = b["s"], i[np.argsort(-w)[:5]]
    near = int(b["tree"].query(p)[1])
    j = np.array(b["tree"].query_ball_point(p, 3000), int)
    end = min(when, s.date.max())
    n12 = int(((s.date.values[j] > (end - pd.DateOffset(years=1)).to_datetime64()) & (s.date.values[j] <= end.to_datetime64())).sum()) if len(j) else 0
    comps = s.loc[top, ["date", "m2", "price", "pm2"]].assign(km=np.round(np.hypot(*(b["tree"].data[top] - p).T) / 1000, 1))
    return {"low": lo, "mid": mid, "high": hi, "n": len(i), "radius": r, "reliable": bool(np.log(hi / lo) <= RELIABLE_SPREAD),
            "comps": comps.sort_values("date", ascending=False).to_dict("records"), "muni": s.muni[near], "town": s.town[near], "sales12": n12}


def get_model():
    """Lejupielādē un pārrēķina tikai tad, kad VZD publicējis jaunas datnes (reizi mēnesī)."""
    r = requests.get(API, headers=UA, timeout=60)
    r.raise_for_status()
    urls = [x["url"] for x in r.json()["result"]["resources"]]
    pick = lambda pat: sorted(u for u in urls if re.search(pat, u, re.I))[-1:]
    src = pick(r"/zv_darijumi_[^/]*\.csv$") + pick(r"/zv_vertibu_zonas[^/]*\.csv$")
    if len(src) != 2:
        raise RuntimeError("data.gov.lv: neatradu zemes darījumu datnes")
    if os.path.exists(CACHE):
        try:
            with open(CACHE, "rb") as f:
                b = pickle.load(f)
            if b.get("src") == src and b.get("version") == VERSION:
                return prepare(b)
        except Exception as e:
            print("Kešs nav lasāms, rēķinu no jauna:", e)
    os.makedirs("cache", exist_ok=True)
    tmp = ["cache/zv.csv", "cache/zk.csv"]
    for u, p in zip(src, tmp):
        with requests.get(u, headers=UA, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(p, "wb") as f:
                for c in r.iter_content(1 << 20):
                    f.write(c)
    b = train(*tmp)
    b["src"] = src
    for p in tmp:
        os.remove(p)
    with open(CACHE, "wb") as f:
        pickle.dump(b, f)
    print(f"Zemes modelis gatavs: {src[0].split('/')[-1]}, {len(b['s'])} mājas gabalu darījumi")
    return prepare(b)
