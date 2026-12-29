"""
Dzīvokļa tirgus vērtības modelis no VZD reģistrētajiem darījumiem (data.gov.lv, CC BY 4.0).
1) hedoniskā regresija  2) korekcija pēc pārdevumiem tajā pašā ēkā/kvartālā  3) gradient boosting + kvantiles
train() -> modelis;  value() -> zema / vidēja / augsta vērtība vienam dzīvoklim
"""
import os, pickle, re, warnings
import numpy as np
import pandas as pd
import requests
from scipy import sparse
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.preprocessing import OneHotEncoder

warnings.filterwarnings("ignore")
API = "https://data.gov.lv/dati/api/3/action/package_show?id=darijumi-ar-telpu-grupam"
CACHE = "cache/flat_model.pkl"
VERSION = 1
CAT = ["mktq", "mkty", "cq", "town", "era_r", "fl_r", "fls_r", "m_r", "wear_r", "rm"]
SCALE = {"mktq": .2, "mkty": .45}      # maz datu -> cena balstās uz plašāka reģiona tendenci
GCAT = ["mkt", "m", "wear", "cls", "fl"]
GNUM = ["p_h", "comp", "hw", "drift", "bui_med", "bui_n", "bui_sd", "block_med", "block_n", "block_sd",
        "own_r", "own_age", "m2", "floor", "floors", "rooms", "age_y", "outer"]
HALF_LIFE = 1.5                        # gadi, cik ātri noveco salīdzināmie pārdevumi


# ---------------- TEKSTA PALĪGI ----------------
def stem(s):
    s = s.lower()
    for a, b in (("pagasts", "pag"), ("pagastā", "pag"), ("novads", "nov"), ("novadā", "nov")):
        s = s.replace(a, b)
    s = re.sub(r"[^\w ]", "", s).strip()
    return " ".join(w if w in ("pag", "nov") else re.sub(r"[aāeēiīuūo]{0,2}s?$", "", w) for w in s.split())


def split_addr(s):
    """'Dobeles iela 17 - 33, Jelgava' -> ('dobelesiela17', ['Jelgava'])"""
    s = re.sub(r"[–—]", "-", s)
    parts = [p.strip() for p in s.split(",") if p.strip() and not re.match(r"\s*LV-", p)]
    i = next((k for k, p in enumerate(parts) if re.search(r"\d", p)), 0)
    street = parts[i].split(";")[-1].strip()
    m = re.match(r"^(.*\d.*?)\s*-\s*(\d+\w*)$", street)
    house = (m.group(1) if m else street).lower().replace("ielā", "iela").replace("prospektā", "prospekts")
    return re.sub(r"[^\w]", "", house), parts[i + 1:]


# ---------------- DATI ----------------
def csv_url():
    r = requests.get(API, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    r.raise_for_status()
    urls = [x["url"] for x in r.json()["result"]["resources"] if re.search(r"tg_darijumi.*\.csv$", x["url"], re.I)]
    if not urls:
        raise RuntimeError("data.gov.lv: neatradu tg_darijumi CSV")
    return sorted(urls)[-1]


def load(path):
    d = pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    d = d[d.groupby("DeaId").DeaId.transform("size") == 1]
    d = d[(d.ObjType == "Dz") & d.PregUtCode.isin(["1122", "1121"]) & (d.FlatCount == "1")
          & (d.PregShareParts == d.PregNrOfShares)]
    f = lambda c: pd.to_numeric(d[c], errors="coerce")
    o = pd.DataFrame({
        "prop": d.ProCadNr.str.zfill(11), "addr": d.Std, "date": pd.to_datetime(d.DeaDate), "price": f("DeaAmount"),
        "m2": f("PregTotalArea").fillna(f("FlatTotalArea")), "floor": f("PregFloorMin"), "floors": f("BuiGroundFloor"),
        "rooms": f("PreCount"), "outer": f("FlatOuterArea").fillna(0), "bui": d.BuiCadNr.str.zfill(14),
        "mat": d.MaterialKind.fillna("").str[:3], "dep": d.Deprecation.fillna(""),
        "pub": d.CuprPersType.isin(["Pašvaldība", "Valsts"]),
        "year": d.BuiExploitYear.fillna("").str.extract(r"(\d{4})")[0].astype(float),
        "town": np.where(d.ArCity.notna(), d.ArCity, d.ArParish.fillna("") + ", " + d.ArDistrict.fillna("")),
        "muni": d.ArDistrict.fillna(d.ArCity)})
    o = o[(o.price > 0) & o.m2.between(10, 250) & o.floor.notna()]
    o["pm2"] = o.price / o.m2
    return o[o.pm2.between(20, 8000)].sort_values("date").reset_index(drop=True)


def enrich(o, ref=None):
    """Kategorijas. ref = apmācībā fiksētie tirgi un materiāli."""
    o = o.copy()
    if ref is None:
        pr = o[~o["pub"]]
        big = set(pr.town.value_counts().loc[lambda s: s >= 1500].index)
        small = pr[~pr.town.isin(big)].muni.value_counts()
        mats = o["mat"].value_counts()
        ref = {"big": big, "muni": set(small[small >= 600].index), "mats": set(mats[mats > 500].index)}
    o["mkt"] = np.where(o.town.isin(ref["big"]), o.town,
                        np.where(o.muni.isin(ref["muni"]), "mazie: " + o.muni.fillna(""), "mazie: citi"))
    o["era"] = pd.cut(o.year.fillna(0), [-1, 1, 1918, 1945, 1959, 1969, 1979, 1992, 2003, 2012, 2020, 2100]).astype(str)
    o["fl"] = np.select([o.floor <= 1, (o.floor == o.floors) & (o.floors > 1), (o.floor >= 4) & (o.floors <= 5)],
                        ["1", "top", "4bezlifta"], "vid")
    o["fls"] = pd.cut(o.floors, [0, 1, 2, 3, 4, 5, 9, 12, 60]).astype(str)
    o["m"] = o["mat"].where(o["mat"].isin(ref["mats"]), "cits")
    o["cls"] = np.select([o.year >= 2013, o.year >= 2000, o.year < 1945], ["new13", "new00", "prewar"], "soviet")
    v = o.dep.str.extract(r"V(\d)")[0]
    p = pd.to_numeric(o.dep, errors="coerce")
    o["wear"] = np.where(v.notna(), "V" + v.fillna(""), pd.cut(p, [-1, 0, 10, 20, 30, 40, 60, 100]).astype(str))
    o["rv"] = o.mkt.where(o.mkt.isin(["Rīga", "Jūrmala"]), "reg")
    for c in ["era", "fl", "fls", "m", "wear"]:
        o[c + "_r"] = o.rv + "|" + o[c]
    o["rm"] = o.rooms.clip(0, 5).fillna(2).astype(int).astype(str)
    o["block"] = o.bui.str[:7]
    o["age_y"] = o.year.where(o.year > 1800)
    return set_q(o, o.date.dt.year * 4 + o.date.dt.quarter - 1), ref


def set_q(o, q):
    o = o.copy()
    o["q"] = q
    s = o.q.astype(str)
    o["mktq"], o["mkty"], o["cq"] = o.mkt + "|" + s, o.mkt + "|" + (o.q // 4).astype(str), o.cls + "|" + o.rv + "|" + s
    return o


# ---------------- 1. HEDONISKĀ REGRESIJA ----------------
def design(e, d):
    A = e.transform(d[CAT]).tocsc()
    A = A @ sparse.diags(np.concatenate([np.full(len(c), SCALE.get(k, 1.)) for k, c in zip(CAT, e.categories_)]))
    l = np.log(d.m2.values) - 3.9
    num = np.c_[l, l ** 2, l * (d.mkt == "Rīga").values, l * (d.cls == "prewar").values, l * (d.year >= 2000).values,
                np.minimum(d.outer, 15) / 10, np.abs(np.where(d.year > 0, d.year, 1970) - 1970) / 50]
    return sparse.hstack([A, sparse.csr_matrix(num.astype(float))]).tocsr()


def fit_hedonic(tr):
    for i in range(3):
        y = np.log(tr.pm2)
        e = OneHotEncoder(handle_unknown="ignore").fit(tr[CAT])
        m = Ridge(alpha=2.0, solver="sparse_cg", max_iter=800).fit(design(e, tr), y)
        r = y - m.predict(design(e, tr))
        s = 1.4826 * np.median(np.abs(r - r.median()))
        if i < 2:
            tr = tr[r.abs() < 3 * s]       # izmet ne-tirgus darījumus
    return {"e": e, "m": m, "lastq": tr.q.max()}


def hed(h, d):
    return h["m"].predict(design(h["e"], set_q(d, d.q.clip(upper=h["lastq"]))))


# ---------------- 2. SALĪDZINĀMIE PĀRDEVUMI ----------------
def shrunk(keys, r, w, k):
    g = pd.DataFrame({"k": keys.values, "wr": r * w, "w": w}).groupby("k").sum()
    return g.wr / (g.w + k), g.w


def add_comps(te, H, when):
    """H = vēsture ar atlikumiem r (log), tikai pirms 'when'."""
    te, h = te.copy(), H[(H.date < when) & (H.r.abs() < 1)]
    w = .5 ** ((when - h.date).dt.days.values / 365.25 / HALF_LIFE)
    r = h.r.clip(-.9, .9).values
    b, _ = shrunk(h.block, r, w, 8)
    u, uw = shrunk(h.bui, r - h.block.map(b).values, w, 1.5)
    te["comp"] = te.block.map(b).fillna(0) + te.bui.map(u).fillna(0)
    te["hw"] = te.bui.map(uw).fillna(0)
    rc = h[h.date >= when - pd.DateOffset(months=6)]
    dm, _ = shrunk(rc.mkt, rc.r.values, np.ones(len(rc)), 50)
    te["drift"] = te.mkt.map(dm).fillna(0)
    rec = h[h.date >= when - pd.DateOffset(years=3)]
    for k in ("bui", "block"):
        g = rec.groupby(k).r
        te[k + "_med"], te[k + "_n"], te[k + "_sd"] = te[k].map(g.median()), te[k].map(g.size()).fillna(0), te[k].map(g.std())
    own = h[h.date < when - pd.DateOffset(days=20)].groupby("prop").tail(1).set_index("prop")
    te["own_r"], te["own_age"] = te.prop.map(own.r), (when - te.prop.map(own.date)).dt.days / 365.25
    return te


def history(pr, h, end):
    H = pr[(pr.date < end) & (pr.date >= end - pd.DateOffset(years=7))].copy()
    H["r"] = (np.log(H.pm2) - hed(h, H)).clip(-1.2, 1.2)
    return H


# ---------------- 3. BOOSTING ----------------
def gx(d, codes):
    X = d[GNUM].astype(float).copy()
    for c in GCAT:
        X[c] = d[c].map(codes[c]).astype(float)
    return X


def fit_gbm(tr):
    codes = {c: {v: i for i, v in enumerate(sorted(tr[c].unique()))} for c in GCAT}
    X, r = gx(tr, codes), np.log(tr.pm2) - tr.p_h - tr.comp
    k = r.abs() < 1.05
    mk = lambda **a: HistGradientBoostingRegressor(max_iter=300, learning_rate=.05, max_leaf_nodes=31, min_samples_leaf=40,
                                                   l2_regularization=5, categorical_features=GCAT, random_state=0, **a).fit(X[k], r[k])
    return {"codes": codes, "mid": mk(loss="absolute_error"), "low": mk(loss="quantile", quantile=.25),
            "high": mk(loss="quantile", quantile=.75)}


def predict(g, d):
    X, b = gx(d, g["codes"]), d.p_h + d.comp
    return pd.DataFrame({k: b + g[k].predict(X) for k in ("low", "mid", "high")}, index=d.index)


def train(path):
    raw = load(path)
    o, ref = enrich(raw)
    pr = o[~o["pub"]]
    last = pr.date.max().normalize() + pd.offsets.MonthBegin(1)          # pirmais mēnesis bez datiem
    feats = []
    for qs in pd.date_range(last - pd.DateOffset(months=36), last, freq="3MS")[:-1]:
        h = fit_hedonic(pr[(pr.date < qs) & (pr.date >= qs - pd.DateOffset(years=7))])
        H = history(pr, h, qs + pd.DateOffset(months=3))
        for ms in pd.date_range(qs, periods=3, freq="MS"):
            te = pr[(pr.date >= ms) & (pr.date < ms + pd.DateOffset(months=1))].copy()
            if len(te):
                te["p_h"] = hed(h, te)
                feats.append(add_comps(te, H, ms))
    F = pd.concat(feats)
    # godīgs tests: pēdējie 12 mēneši, modelis tos nav redzējis
    cut = last - pd.DateOffset(months=12)
    T = F[F.date >= cut]
    P = predict(fit_gbm(F[F.date < cut]), T)
    y = np.log(T.pm2)
    ok = (y - P["mid"]) > np.log(.35)
    err = pd.DataFrame({"mkt": T.mkt, "cls": T.cls, "a": np.abs(np.exp(P["mid"] - y) - 1)})[ok]
    miss = err.groupby("mkt").a.agg(["median", "size"])
    h = fit_hedonic(pr[pr.date >= last - pd.DateOffset(years=7)])
    b = o.drop_duplicates("bui", keep="last").set_index("bui")
    attr = b[["town", "muni", "floors", "year", "mat", "dep"]].copy()
    attr["floors"] = attr["floors"].astype(float)
    a = b.addr.map(split_addr)
    addr = {}
    for bui, (house, _), town in zip(b.index, a, b.town):
        addr[(house, stem(town.split(",")[0]))] = bui
    return {"version": VERSION, "ref": ref, "hed": h, "hist": history(pr, h, last)[["prop", "bui", "block", "mkt", "date", "r"]],
            "gbm": fit_gbm(F[F.date >= last - pd.DateOffset(months=24)]), "miss": miss, "miss_all": float(err.a.median()),
            "attr": attr, "addr": addr, "last": last,
            "own": o.drop_duplicates("prop", keep="last").set_index("prop")[["bui", "m2", "floor", "rooms", "outer"]]}


def get_model():
    """Lejupielādē un apmāca tikai tad, kad VZD publicējis jaunu datni (reizi mēnesī)."""
    url = csv_url()
    if os.path.exists(CACHE):
        try:
            with open(CACHE, "rb") as f:
                b = pickle.load(f)
            if b.get("url") == url and b.get("version") == VERSION:
                return b
        except Exception as e:             # cita bibliotēkas versija u.c. -> apmāca no jauna
            print("Kešs nav lasāms, apmācu no jauna:", e)
    os.makedirs("cache", exist_ok=True)
    tmp = "cache/vzd.csv"
    with requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for c in r.iter_content(1 << 20):
                f.write(c)
    b = train(tmp)
    os.remove(tmp)
    b["url"] = url
    with open(CACHE, "wb") as f:
        pickle.dump(b, f)
    print("Modelis apmācīts:", url.split("/")[-1], f"tipiskā kļūda {b['miss_all']*100:.0f}%")
    return b


# ---------------- VIENS DZĪVOKLIS ----------------
def find_building(b, title, bui_numbers, prop):
    """Ēka pēc: dzīvokļa kadastra nr. -> ēkas kadastra apzīmējuma -> adreses."""
    if prop in b["own"].index:
        return b["own"].loc[prop, "bui"]
    for n in bui_numbers:
        if n in b["attr"].index:
            return n
    house, places = split_addr(title)
    for p in places:
        if (house, stem(p)) in b["addr"]:
            return b["addr"][(house, stem(p))]
    return None


def value(b, title, m2, rooms, floor, bui_numbers=(), prop="", when=None):
    notes, bui = [], find_building(b, title, bui_numbers, prop)
    if bui is None:
        return None
    own = b["own"].loc[prop] if prop in b["own"].index else None
    if own is not None:
        m2, rooms, floor = m2 or own.m2, rooms or own.rooms, floor or own.floor
    if not m2:
        return None
    a = b["attr"].loc[bui]
    if not floor:
        floor = min(2, a.floors)
        notes.append("stāvs nav zināms, pieņemts 2.")
    if not rooms:
        rooms = 1 if m2 < 36 else 2 if m2 < 56 else 3 if m2 < 75 else 4
        notes.append(f"istabu skaits pieņemts pēc platības ({rooms})")
    when = pd.Timestamp(when or pd.Timestamp.now().normalize())
    d = pd.DataFrame([{"prop": prop, "date": when, "m2": float(m2), "floor": float(floor), "floors": a.floors, "rooms": float(rooms),
                       "outer": 0. if own is None else own.outer, "bui": bui, "mat": a["mat"], "dep": a.dep, "year": a.year,
                       "town": a.town, "muni": a.muni, "pub": False}])
    d, _ = enrich(d, b["ref"])
    d["p_h"] = hed(b["hed"], d)
    d = add_comps(d, b["hist"], when)
    p = np.exp(predict(b["gbm"], d).iloc[0]) * float(m2)
    mkt = d.mkt.iloc[0]
    miss = float(b["miss"]["median"].get(mkt, .32)) if b["miss"]["size"].get(mkt, 0) >= 40 else .32
    return {"low": min(p["low"], p["mid"]), "mid": p["mid"], "high": max(p["high"], p["mid"]), "miss": miss, "town": a.town,
            "m2": float(m2), "rooms": int(rooms), "floor": int(floor), "year": a.year, "cls": d.cls.iloc[0],
            "bui_sales": int(d.bui_n.iloc[0]), "notes": notes}
