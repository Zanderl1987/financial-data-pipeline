"""Build the point-in-time company-quarter panel.

Reads the RAW fundamentals files, not curated: curated keeps one value per
(company, period), and when a company restates or changes revenue tag that value can
be the later one (MSFT FY2016 is stored as filed 2018-08-03, $91.2bn, not the original
$85.3bn). Raw keeps every filing.

One row per (cik, period end) with the filing date the numbers became public (`asof`).
Growth is like-for-like: a quarter and its year-ago comparison come from the same
filing whenever the filing gives both.
"""
from __future__ import annotations

import glob
import os

import duckdb
import numpy as np
import pandas as pd

METRICS = ("revenue", "net_income", "operating_income", "total_assets", "total_liabilities")
MAX_LAG = 130        # days from period end to filing; later than this is a comparative or a late filer
MIN_REVENUE = 5e6    # applied to the quarter we forecast FROM, never to the quarter forecast
CLIP = 1.5           # log growth


# The one pull that kept every filing's version of every period (comparisons, stated Q4s).
# Later weekly pulls keep fewer versions, so this file must stay in the read set.
ALL_VERSIONS_PULL = "20260806"


def raw_files(storage: str) -> list[str]:
    """The all-versions pull, the newest full pull, and any daily files since.

    The folder is ~147M rows of weekly re-pulls; these files hold the same facts.
    """
    out = []
    for kind in ("annual", "quarterly"):
        files = glob.glob(os.path.join(storage, "raw", "fundamentals", kind, "**", "*.parquet"), recursive=True)
        day = {f: os.path.basename(f)[-16:-8] for f in files}
        full = sorted((f for f in files if "_full_" in os.path.basename(f)), key=day.get)
        every = [f for f in full if day[f] == ALL_VERSIONS_PULL]
        if not every:
            raise FileNotFoundError(f"all-versions {kind} pull {ALL_VERSIONS_PULL} missing under {storage}")
        out += sorted({*every, full[-1], *(f for f in files if day[f] > day[full[-1]])})
    return out


def load_facts(storage: str, memory: str = "5GB") -> pd.DataFrame:
    """Every distinct fact with a known duration, as filed."""
    files = raw_files(storage)
    con = duckdb.connect()
    con.execute(f"SET memory_limit='{memory}'; SET threads=6; SET enable_progress_bar=false")
    flow = "metric IN ('revenue','net_income','operating_income') AND (duration_days BETWEEN 75 AND 120 OR duration_days BETWEEN 350 AND 380)"
    stock = "metric IN ('total_assets','total_liabilities')"
    return con.execute(f"""
        SELECT cik::BIGINT AS cik, metric, concept, period_end::DATE::TIMESTAMP_NS AS pe,
               filed::DATE::TIMESTAMP_NS AS fd,
               CASE WHEN metric IN ('total_assets','total_liabilities') THEN 0
                    WHEN duration_days <= 120 THEN 3 ELSE 12 END AS months,
               max(value)::DOUBLE AS value, max(entity_name) AS name, max(symbol) AS symbol
        FROM read_parquet(?, union_by_name=true)
        WHERE unit = 'USD' AND form IN ('10-Q','10-K','10-Q/A','10-K/A','10-KT','10-QT')
          AND value IS NOT NULL AND TRY_CAST(period_end AS DATE) <= TRY_CAST(filed AS DATE)
          AND (({flow}) OR ({stock}))
        GROUP BY ALL""", [files]).df()


def _pairs(f: pd.DataFrame, months: int, every_tag: bool = False) -> pd.DataFrame:
    """On-time first report of each period, with the year-ago figure from the same filing.

    `every_tag` keeps one row per revenue tag instead of picking one per period.
    """
    f = f[f.months == months]
    cur = f[(f.fd - f.pe).dt.days <= MAX_LAG]
    first = cur.groupby(["cik", "pe"]).fd.transform("min")
    cur = cur[cur.fd == first][["cik", "pe", "fd", "concept", "value"]]
    prior = f[["cik", "fd", "concept", "pe", "value"]].rename(columns={"pe": "pe0", "value": "comp"})
    m = cur.merge(prior, on=["cik", "fd", "concept"], how="left")
    m.loc[~(m.pe - m.pe0).dt.days.between(350, 380), "comp"] = np.nan
    m = m.sort_values("comp", na_position="last").drop_duplicates(["cik", "pe", "concept"])
    # Several revenue tags in one filing: take one with a comparison, then the largest (the total).
    m["has"] = m.comp.notna()
    if every_tag:
        return m[["cik", "pe", "fd", "concept", "value", "comp"]]
    m = m.sort_values(["has", "value"], ascending=False).drop_duplicates(["cik", "pe"])
    # No comparison in the filing: fall back to the latest year-ago value public by then.
    old = f[["cik", "pe", "fd", "value"]].rename(columns={"pe": "pe0", "fd": "fd0", "value": "v0"})
    old = old.drop_duplicates()
    # join on calendar month +-1, not on cik alone: that pairs every filing with every other
    month = old.pe0.dt.year * 12 + old.pe0.dt.month + 12
    old = pd.concat([old.assign(mk=month + k) for k in (-1, 0, 1)])
    miss = m[~m.has][["cik", "pe", "fd"]]
    miss = miss.assign(mk=miss.pe.dt.year * 12 + miss.pe.dt.month).merge(old, on=["cik", "mk"])
    miss = miss[(miss.pe - miss.pe0).dt.days.between(350, 380) & (miss.fd0 <= miss.fd)]
    miss = miss.sort_values(["fd0", "v0"]).drop_duplicates(["cik", "pe"], keep="last")
    m = m.merge(miss[["cik", "pe", "v0"]], on=["cik", "pe"], how="left")
    m["comp"] = m.comp.fillna(m.v0)
    return m[["cik", "pe", "fd", "concept", "value", "comp"]]


def quarters(facts: pd.DataFrame, metric: str = "revenue") -> pd.DataFrame:
    """Q1-Q3 as reported; Q4 as stated in the 10-K, else full year minus Q1-Q3."""
    f = facts[facts.metric == metric]
    q = _pairs(f, 3).assign(derived=False)
    # Subtract quarters of the SAME tag: a full year of "Revenues" less quarters of
    # contract revenue is not a fourth quarter.
    y = _pairs(f, 12, every_tag=True)
    y = y.merge(q[["cik", "pe"]].assign(stated=True), on=["cik", "pe"], how="left")
    y = y[y.stated.isna()]
    qt = _pairs(f, 3, every_tag=True)[["cik", "concept", "pe", "fd", "value", "comp"]]
    p = y[["cik", "concept", "pe", "fd"]].merge(qt, on=["cik", "concept"], suffixes=("", "_q"))
    back = (p.pe - p.pe_q).dt.days
    p = p[back.between(70, 300) & (p.fd_q <= p.fd)]
    s = p.groupby(["cik", "concept", "pe"]).agg(n=("value", "size"), s=("value", "sum"),
                                     nc=("comp", "count"), sc=("comp", "sum")).reset_index()
    s["sc"] = s.sc.where(s.nc == 3)
    y = y.merge(s[s.n == 3], on=["cik", "concept", "pe"])
    y["has"] = (y.comp - y.sc).notna()
    y = y.sort_values(["has", "value"], ascending=False).drop_duplicates(["cik", "pe"])
    y["value"], y["comp"] = y.value - y.s, y.comp - y.sc
    y["derived"] = True
    out = pd.concat([q, y[["cik", "pe", "fd", "concept", "value", "comp", "derived"]]])
    return out.sort_values(["cik", "pe"]).reset_index(drop=True)


def _asof_value(facts: pd.DataFrame, keys: pd.DataFrame, metric: str) -> pd.Series:
    """Balance-sheet value for the same period, as public on the row's filing date."""
    f = facts[(facts.metric == metric) & (facts.months == 0)][["cik", "pe", "fd", "value"]]
    m = keys[["cik", "pe", "fd"]].reset_index().merge(f, on=["cik", "pe"], suffixes=("", "_f"))
    m = m[m.fd_f <= m.fd].sort_values("fd_f").drop_duplicates("index", keep="last")
    return m.set_index("index").value.reindex(keys.index)


FEATURES = ["g0", "g1", "g2", "g3", "g_ly", "accel", "seq", "flat_next", "nm0", "nm_chg", "om0", "lev", "turn", "size",
            "file_lag", "peers", "peers_accel", "vol", "bank", "fq_next", "month_next", "derived"]


def build_panel(facts: pd.DataFrame) -> pd.DataFrame:
    d = quarters(facts)
    ok = (d.value > 0) & (d.comp > 0)
    d["g0"] = np.log(d.value.where(ok) / d.comp.where(ok)).clip(-CLIP, CLIP)
    for metric, col in (("net_income", "ni"), ("operating_income", "oi")):
        x = quarters(facts, metric)[["cik", "pe", "fd", "value", "comp"]]
        x = x.rename(columns={"fd": "fdx", "value": col, "comp": col + "c"})
        d = d.merge(x, on=["cik", "pe"], how="left")
        late = d.fdx > d.fd
        d.loc[late, [col, col + "c"]] = np.nan
        d = d.drop(columns="fdx")
    d["ta"], d["tl"] = _asof_value(facts, d, "total_assets"), _asof_value(facts, d, "total_liabilities")
    d = d.sort_values(["cik", "pe"]).reset_index(drop=True)
    g = d.groupby("cik")
    for k in (1, 2, 3, 4):       # lags count only if k quarters back and already public
        good = (d.pe - g.pe.shift(k)).dt.days.between(91 * k - 25, 91 * k + 25) & (g.fd.shift(k) <= d.fd)
        d[f"g{k}"] = g.g0.shift(k).where(good)
        d[f"v{k}"] = g.value.shift(k).where(good)
    d["g_ly"] = d.g3             # growth in the quarter next quarter will be compared against
    d["accel"] = d.g0 - d.g1
    pos = d[["value", "v1", "v3"]].where(d[["value", "v1", "v3"]] > 0)
    d["seq"] = np.log(pos.value / pos.v1).clip(-CLIP, CLIP)         # vs the previous quarter
    d["flat_next"] = np.log(pos.value / pos.v3).clip(-CLIP, CLIP)   # next growth if sales just hold level
    d["vol"] = d[["g0", "g1", "g2", "g3", "g4"]].std(axis=1)
    d["nm0"] = (d.ni / d.value).clip(-3, 1)
    d["nm_chg"] = d.nm0 - (d.nic / d.comp).clip(-3, 1)
    d["om0"] = (d.oi / d.value).clip(-3, 1)
    d["lev"] = (d.tl / d.ta).clip(0, 3)
    d["turn"] = (d.value / d.ta).clip(0, 3)
    d["size"] = np.log(d.value.clip(lower=1))
    d["file_lag"] = (d.fd - d.pe).dt.days
    d["bank"] = d.concept.isin(["InterestAndDividendIncomeOperating", "RevenuesNetOfInterestExpense"]).astype(int)
    d["month_next"] = (d.pe + pd.Timedelta(days=91)).dt.month
    d["derived"] = d.derived.astype(int)
    fy = facts[(facts.metric == "revenue") & (facts.months == 12)]
    fy = fy[(fy.fd - fy.pe).dt.days <= MAX_LAG][["cik", "pe", "fd"]].sort_values(["fd", "pe"]).drop_duplicates(["cik", "pe"])
    d["fq_next"] = _next_fiscal_quarter(d, fy)
    # target: growth in the immediately following quarter, as first reported
    step = (g.pe.shift(-1) - d.pe).dt.days.between(66, 116)
    d["y"] = g.g0.shift(-1).where(step)
    d["y_public"] = g.fd.shift(-1).where(step)
    d["y_derived"] = g.derived.shift(-1).where(step)
    d["eligible"] = (d.value >= MIN_REVENUE) & (d.comp >= MIN_REVENUE) & d.g0.notna()
    return add_names(_peer_growth(d), facts)


def add_names(d: pd.DataFrame, facts: pd.DataFrame) -> pd.DataFrame:
    """Latest company name and ticker, for display only (never a model input)."""
    n = facts.sort_values("fd")[["cik", "name", "symbol"]]
    n = n.where(n != "").groupby("cik").last()
    return d.merge(n, left_on="cik", right_index=True, how="left")


def _next_fiscal_quarter(d: pd.DataFrame, fy: pd.DataFrame) -> pd.Series:
    """1-4, from the latest fiscal year end already filed; NaN if none yet."""
    a = d[["cik", "pe", "fd"]].reset_index().sort_values("fd")
    b = fy.rename(columns={"pe": "fye"}).sort_values(["fd", "fye"])
    m = pd.merge_asof(a, b, on="fd", by="cik").set_index("index").reindex(d.index)
    since = ((d.pe - m.fye).dt.days / 91.3).round()
    return (since % 4 + 1).where(since.between(0, 8))


def _peer_growth(d: pd.DataFrame, days: int = 60, min_n: int = 30) -> pd.DataFrame:
    """Median growth in filings of the previous `days`, strictly before this one."""
    e = d[d.eligible][["fd", "bank", "g0", "accel"]].sort_values("fd")
    out = []
    for b, x in e.groupby("bank"):
        r = x.set_index("fd")[["g0", "accel"]].rolling(f"{days}D", closed="left", min_periods=min_n).median()
        r = r.groupby(level=0).first().reset_index()     # same-day filings all see the day before
        out.append(r.rename(columns={"g0": "peers", "accel": "peers_accel"}).assign(bank=b))
    return d.merge(pd.concat(out), on=["fd", "bank"], how="left") if out else d.assign(peers=np.nan, peers_accel=np.nan)
