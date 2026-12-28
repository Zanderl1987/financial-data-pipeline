"""
Shared "broad universe" symbol list for pipelines against sources with no
per-symbol daily quota (currently: Schwab, 120 req/min hard cap only).

Sourced from IVV's S&P 500 holdings (already fetched by
fund_holdings_pipeline.py) rather than a hardcoded or re-scraped list, so it
tracks real index membership and stays in sync with data already on disk.

Where there is no local store (GitHub Actions) it uses today's members from the
published sp500_membership table instead. With neither it raises: it used to fall
back to 30 Dow stocks, so on 2026-12-27 the Schwab jobs "passed" in the cloud with
a sixth of the options they should have saved.
"""

from analytics.portfolio import top_holdings

MEMBERSHIP_URL = ("https://huggingface.co/datasets/ZanderL1337/financial-data-pipeline/"
                  "resolve/main/sp500_membership/sp500_membership.parquet")
MIN_MEMBERS = 480


def published_members() -> list[str]:
    """Current S&P 500 members from the published table, spelled as IVV does ("BRK B")."""
    import io

    import pandas as pd
    import requests

    r = requests.get(MEMBERSHIP_URL, timeout=60)
    r.raise_for_status()
    df = pd.read_parquet(io.BytesIO(r.content))
    current = df.loc[df["end_date"].isna(), "symbol"].dropna()
    return sorted(set(current.str.replace(".", " ", regex=False).str.replace("-", " ", regex=False)))


def get_broad_universe(extra: list[str] | None = None) -> list[str]:
    """S&P 500 constituents plus any extra symbols, deduped and sorted."""
    df = top_holdings("IVV", n=600)
    if not df.empty:
        symbols = sorted(df["holding_ticker"].dropna().unique().tolist())
    else:
        symbols = published_members()
        if len(symbols) < MIN_MEMBERS:
            raise RuntimeError(f"only {len(symbols)} S&P 500 members found; refusing a partial universe")
        print(f"Universe: {len(symbols)} S&P 500 members from the published sp500_membership table.")
    if extra:
        symbols = sorted(set(symbols) | set(extra))
    return symbols
