"""Streamlit dashboard (layout only; logic in dashboard_data). Reads the private
ledger repo; no brokerage is involved and nothing here can change a record."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from paper import dashboard_data as dd
from paper.accounts import ACCOUNTS, LOSS_LIMIT_USD
from paper.sessions import NY
from paper.store import GitHubStore

st.set_page_config(page_title="Paper trading", layout="centered")
RANGES = dd.load_ranges()["accounts"]


@st.cache_data(ttl=300)
def ledger(repo: str, _token: str) -> dict:
    return GitHubStore(repo, _token).load()


@st.cache_data(ttl=300)
def last_prices(symbols: tuple) -> dict:
    import yfinance as yf
    df = yf.download(list(symbols), period="1d", interval="1m", auto_adjust=False,
                     group_by="column", progress=False)["Close"]
    if isinstance(df, pd.Series):
        df = df.to_frame(symbols[0])
    row = df.ffill().iloc[-1].dropna()
    return {str(s): float(v) for s, v in row.items()}


def table(rows, caption):
    st.caption(caption)
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


st.title("Paper trading")
try:
    repo, token = st.secrets["PAPER_LOG_REPO"], st.secrets["PAPER_LOG_TOKEN"]
except Exception:
    st.error("Missing secrets PAPER_LOG_REPO / PAPER_LOG_TOKEN.")
    st.stop()
try:
    files = ledger(repo, token)
except Exception as e:
    st.error(f"Could not read the ledger ({type(e).__name__}).")
    st.stop()

now = datetime.now(NY)
launch = dd.launch_of(files)
if launch is None:
    st.info("Not launched yet: no launch date is on record.")
for p in dd.problems(files, now):
    st.error(p)

views = {a.key: dd.account_view(files, a) for a in ACCOUNTS}
symbols = sorted({p["symbol"] for v in views.values() for p in v["positions"]})
last = {}
if symbols:
    try:
        last = last_prices(tuple(symbols))
    except Exception as e:
        st.caption(f"Latest prices unavailable ({type(e).__name__}); showing last closes.")

summary, cards = st.container(), st.container()
rows = []
for a in ACCOUNTS:
    v, band = views[a.key], RANGES[a.key]["band"]
    days = v["days"]
    eq = v["equity"][-1] if days else a.start_equity
    ret = (eq - a.start_equity) / a.start_equity
    stopped = bool(v["stop_dates"])
    result = dd.final_verdict(days, days, v["equity"], a.start_equity, band, v["stop_dates"])
    rows.append({"account": a.key, "return": f"{ret:+.2%}",
                 "status": dd.account_status(len(days), ret, band, stopped)
                 if days else "waiting for the first close",
                 "missed days": len(v["missed"]),
                 "verdict": result["verdict"] if result else f"pending (day {len(days)} of 63)",
                 "verdict detail": dd.describe_verdict(result)})
    with cards:
        st.subheader(f"{a.key}  ({a.slug})")
        if stopped:
            st.error(f"Stopped: hit the ${LOSS_LIMIT_USD:,.0f} loss limit "
                     f"({v['stop_dates'][0]}). No new trades.")
        c1, c2 = st.columns(2)
        c1.metric("Equity at last close", f"${eq:,.2f}", f"{ret:+.2%}")
        c2.metric(f"Room before ${LOSS_LIMIT_USD:,.0f} limit",
                  f"${dd.limit_distance(a.start_equity, eq):,.2f}")
        if days:
            fig = go.Figure()
            xs = days[:dd.HORIZON]
            for name, ys in dd.scale_band(band, a.start_equity, len(xs)).items():
                fig.add_scatter(x=xs, y=ys, name=name, line=dict(dash="dot", width=1))
            fig.add_scatter(x=days, y=v["equity"], name="equity")
            fig.update_layout(height=280, margin=dict(l=0, r=0, t=10, b=0),
                              legend=dict(orientation="h"))
            st.plotly_chart(fig, width="stretch", key=f"chart_{a.key}")
        if v["positions"]:
            table(dd.live_positions(v["positions"], last, now.date()),
                  "Open positions at the latest price (delayed; short P&L is net of the borrow fee)")
        else:
            st.caption("No open positions.")
        pend = dd.pending_orders(files, a)
        if pend and pend[1]:
            table([{k: o[k] for k in ("symbol", "action", "side", "qty")} for o in pend[1]],
                  f"Orders on record for the {pend[0]} close")
        if days:
            latest = [f for f in v["fills"] if f["date"] == days[-1]]
            if latest:
                table(latest, f"Fills at the {days[-1]} close")
        if v["trades"]:
            with st.expander(f"Closed trades ({len(v['trades'])})"):
                table(v["trades"][::-1], "Newest first; net of modelled costs")
        if v["missed"]:
            with st.expander(f"Missed days ({len(v['missed'])})"):
                table([{"date": d} for d in v["missed"]], "No orders were recorded in time")
        if v["notes"]:
            with st.expander(f"Notes ({len(v['notes'])})"):
                table([{"date": d, "note": n} for d, n in v["notes"][::-1]], "Newest first")

with summary:
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    st.caption("Fills are at the official close with the backtest's costs. "
               "This does not test real order execution or whether shares can be borrowed.")
