"""
Events analytics: earnings calendar, insider transactions, EPS surprise,
dividends.

Requires earnings_calendar and insider_transactions (finnhub_events_pipeline.py)
and alpha_vantage_dividends (alpha_vantage_fundamentals_pipeline.py).
"""

import os
import re
import sys
import datetime
import duckdb
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import query as q


def upcoming_earnings(days_ahead: int = 30, days_back: int = 7) -> pd.DataFrame:
    """
    Earnings calendar for the window [today - days_back, today + days_ahead].

    Returns rows sorted by date ascending with EPS estimates where available.
    """
    today = datetime.date.today()
    start = (today - datetime.timedelta(days=days_back)).isoformat()
    end = (today + datetime.timedelta(days=days_ahead)).isoformat()
    df = q.load("earnings_calendar", start=start, end=end)
    if df.empty:
        return df
    return df.sort_values("date").reset_index(drop=True)


def insider_sentiment(
    symbol: "str | list[str] | None" = None,
    days: int = 90,
) -> pd.DataFrame:
    """
    Net insider buy/sell sentiment over the past N days.

    Parameters
    ----------
    symbol : ticker or list (default: all)
    days   : lookback window in calendar days

    Returns DataFrame with:
        symbol | buy_txns | sell_txns | net_shares | sentiment
    Sentiment is 'bullish' (net buy), 'bearish' (net sell), or 'neutral'.
    """
    start = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    df = q.load("insider_transactions", symbol=symbol, start=start)
    if df.empty:
        return df

    df = df.copy()
    txn_lower = df["transactionType"].str.lower().fillna("")
    df["is_buy"]  = txn_lower.str.contains("buy|purchase", regex=True)
    df["is_sell"] = txn_lower.str.contains("sell|sale", regex=True)

    agg = (df.groupby("symbol")
             .agg(
                 buy_txns=("is_buy", "sum"),
                 sell_txns=("is_sell", "sum"),
                 net_shares=("change", "sum"),
             )
             .reset_index())

    agg["buy_txns"]  = agg["buy_txns"].astype(int)
    agg["sell_txns"] = agg["sell_txns"].astype(int)
    agg["sentiment"] = agg["net_shares"].apply(
        lambda x: "bullish" if x > 0 else ("bearish" if x < 0 else "neutral")
    )
    return agg.sort_values("net_shares", ascending=False).reset_index(drop=True)


# Dividends come from Alpha Vantage. The Finnhub `dividends` table these
# functions used to read never held a row: /stock/dividend2 has 403'd for every
# symbol on the free plan since before 2026-08-01, while its step showed PASS.
# Removed from the catalog 2026-12-17. AV writes the string 'None' for unknown
# dates (most rows before ~2010 lack pay/declaration dates).
_TICKER_RE = re.compile(r"^[A-Za-z0-9.\-]{1,12}$")


def _dividends(where: "list[str]") -> pd.DataFrame:
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    try:
        return q.sql(f"""
            SELECT ticker                               AS symbol,
                   ex_dividend_date                     AS ex_date,
                   NULLIF(payment_date, 'None')         AS pay_date,
                   NULLIF(record_date, 'None')          AS record_date,
                   NULLIF(declaration_date, 'None')     AS declaration_date,
                   TRY_CAST(NULLIF(amount, 'None') AS DOUBLE) AS amount
            FROM alpha_vantage_dividends
            {clause}
            QUALIFY row_number() OVER (
                PARTITION BY ticker, ex_dividend_date ORDER BY fetched_at DESC) = 1
        """)
    except duckdb.CatalogException:
        return pd.DataFrame()  # no files on disk yet


def _symbol_clause(symbols: "list[str] | str") -> str:
    if isinstance(symbols, str):
        symbols = [symbols]
    bad = [s for s in symbols if not _TICKER_RE.match(s)]
    if bad:
        raise ValueError(f"Not a ticker: {bad}")
    return "ticker IN (" + ", ".join(f"'{s.upper()}'" for s in symbols) + ")"


def dividend_history(
    symbols: "list[str] | str | None" = None,
    start: "str | None" = None,
) -> pd.DataFrame:
    """
    Cash dividend history per symbol, sorted by ex-date descending.

    Parameters
    ----------
    symbols : ticker or list (default: all)
    start   : 'YYYY-MM-DD' earliest ex-date to include

    Returns DataFrame with:
        symbol | ex_date | pay_date | record_date | declaration_date | amount
    """
    where = []
    if symbols is not None:
        where.append(_symbol_clause(symbols))
    if start is not None:
        where.append(f"ex_dividend_date >= '{datetime.date.fromisoformat(start)}'")
    df = _dividends(where)
    if df.empty:
        return df
    return df.sort_values(["ex_date", "symbol"], ascending=[False, True]).reset_index(drop=True)


def dividend_calendar(days_ahead: int = 60, days_back: int = 7) -> pd.DataFrame:
    """
    Upcoming (and very recent) dividend ex-dates within the given window.
    Alpha Vantage includes declared future ex-dates.

    Parameters
    ----------
    days_ahead : how many calendar days forward to look
    days_back  : how many calendar days back to include (catches recent ex-dates)

    Returns DataFrame sorted by ex_date ascending:
        symbol | ex_date | pay_date | amount
    """
    today  = datetime.date.today()
    start  = today - datetime.timedelta(days=int(days_back))
    end    = today + datetime.timedelta(days=int(days_ahead))
    df = _dividends([f"ex_dividend_date BETWEEN '{start}' AND '{end}'"])
    if df.empty:
        return df
    return (df[["symbol", "ex_date", "pay_date", "amount"]]
            .sort_values(["ex_date", "symbol"]).reset_index(drop=True))


def news_sentiment(
    symbols: "list[str] | str | None" = None,
    days: int = 7,
) -> pd.DataFrame:
    """
    Claude-scored news sentiment for one or more symbols.

    Parameters
    ----------
    symbols : ticker or list (default: all)
    days    : lookback window in calendar days (default: 7)

    Returns DataFrame sorted by date descending:
        symbol | date | headline | sentiment | score | confidence | key_topics

    sentiment: "bullish" | "bearish" | "neutral"
    score    : -1.0 (very bearish) to +1.0 (very bullish)
    """
    start = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    df = q.load("news_sentiment", symbol=symbols, start=start)
    if df.empty:
        return df
    return df.sort_values("date", ascending=False).reset_index(drop=True)


def sentiment_summary(
    symbols: "list[str] | str | None" = None,
    days: int = 7,
) -> pd.DataFrame:
    """
    Aggregate sentiment score per symbol over the lookback window.

    Returns DataFrame sorted by avg_score descending:
        symbol | articles | bullish | neutral | bearish | avg_score | net_sentiment
    """
    df = news_sentiment(symbols=symbols, days=days)
    if df.empty:
        return df

    agg = (
        df.groupby("symbol")
          .agg(
              articles=("headline", "count"),
              bullish=("sentiment", lambda s: (s == "bullish").sum()),
              neutral=("sentiment", lambda s: (s == "neutral").sum()),
              bearish=("sentiment", lambda s: (s == "bearish").sum()),
              avg_score=("score", "mean"),
          )
          .reset_index()
    )
    agg["avg_score"]     = agg["avg_score"].round(3)
    agg["net_sentiment"] = agg["avg_score"].apply(
        lambda x: "bullish" if x > 0.1 else ("bearish" if x < -0.1 else "neutral")
    )
    return agg.sort_values("avg_score", ascending=False).reset_index(drop=True)


def earnings_surprise(
    symbols: "list[str] | str | None" = None,
    n_quarters: int = 4,
) -> pd.DataFrame:
    """
    EPS actual vs estimate for the most recent N quarters per symbol.

    Positive surprise_pct = beat, negative = miss.

    Returns DataFrame with:
        symbol | date | epsEstimate | epsActual | surprise_pct
    """
    df = q.load("earnings_calendar", symbol=symbols)
    if df.empty:
        return df

    df = df.dropna(subset=["eps_actual", "eps_estimate"]).copy()
    df["surprise_pct"] = (
        (df["eps_actual"] - df["eps_estimate"]) / df["eps_estimate"].abs() * 100
    ).round(1)

    return (df.sort_values("date", ascending=False)
              .groupby("symbol")
              .head(n_quarters)
              [["symbol", "date", "eps_estimate", "eps_actual", "surprise_pct"]]
              .sort_values(["symbol", "date"])
              .reset_index(drop=True))
