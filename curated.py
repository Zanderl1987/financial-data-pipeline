"""
Curated layer — deduplicated, compacted snapshots of every raw table.

Why this exists
---------------
Every pipeline writes a *new* dated Parquet file on each run, and the query
layer (query.py) globs **all** of them with union_by_name=True. Because the
incremental pipelines re-fetch overlapping windows, the same logical row is
written many times. Measured example: `fundamentals_annual` carried 41.5%
redundant rows across just two files. Any COUNT/AVG/SUM/return calc in
analytics/ silently computed over those duplicates.

This module collapses each raw table down to one row per natural key (keeping
the most recently fetched version) and writes a single compacted file to
`storage/curated/<table>/<table>.parquet`. query.py prefers the curated file
when it exists (see query._register_views), so the whole analytics stack reads
clean data with no API changes.

Usage
-----
    python curated.py                 # compact every table that has raw data
    python curated.py --table prices  # compact one table
    python curated.py --summary       # show row reduction per table, no writes
    python curated.py --check         # exit 1 if any table has >5% duplication

    import curated
    curated.compact("fundamentals_annual")   # -> path written
    curated.compact_all()                     # -> summary DataFrame
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import query as q

CURATED_ROOT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "storage", "curated"
)

# Columns that are pipeline bookkeeping, never part of a natural key, and not
# meaningful for "is this the same row" comparisons.
_BOOKKEEPING = {"fetched_at", "year", "month"}

# Tables whose natural key contains `period_end` — a date that raw snapshots
# store inconsistently: the 2026-06-15 fundamentals file has it as a bare
# "2017-09-30" string while later snapshots write timestamp[us]
# ("2017-09-30 00:00:00"). union_by_name=True coerces the union to strings, so
# the SAME fact survives as two rows and the natural-key dedup (which sees
# period_end as a string) never collapses them. Normalize to a canonical
# date-only string BEFORE dedup so one row per fact survives (newest fetched_at
# wins) and downstream order-sensitive picks (ASOF joins, yoy drop_duplicates)
# stop depending on physical file order. Discovered 2026-08-04 during iceberg
# pilot verification: fundamentals_annual carried 1,228,766 such duplicates
# (47% of its rows).
_PERIOD_END_TABLES = {"fundamentals_annual", "fundamentals_quarterly"}


def _normalize_period_end(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """Canonicalize period_end to date-only before dedup (see _PERIOD_END_TABLES)."""
    if table in _PERIOD_END_TABLES and "period_end" in df.columns:
        df = df.copy()
        df["period_end"] = pd.to_datetime(
            df["period_end"], errors="coerce", format="mixed"
        ).dt.strftime("%Y-%m-%d")
    return df


# (earlier, later) date columns that cannot be out of order: a filing cannot
# report a period that has not ended, a trade cannot be disclosed before it
# happens, and nothing is disclosed after we fetched it. A row where earlier >
# later carries a typo in one of the two dates, and there is no telling which
# one, so curated drops it (raw keeps it).
_DATE_ORDER = {
    "fundamentals_annual":    [("period_end", "filed")],
    "fundamentals_quarterly": [("period_end", "filed")],
    # 2026-10-29: 131 of 54,966 PTR rows, both directions of typo -- trades
    # dated 3031/2220/2202 on 2021-22 filings, and filings dated 1935-03-28
    # (a 2025 trade) and 2001-11-30 (a 2019 AAPL trade). The second kind is
    # look-ahead: the disclosure event study keys on disclosure_date, so the
    # AAPL trade surfaced as public news 18 years before it was made. Plus one
    # 2024 filing dated 2204-06-22, after the fetch that downloaded it.
    "congressional_trades":   [("transaction_date", "disclosure_date"),
                               ("disclosure_date", "fetched_at")],
}


def _drop_out_of_order_dates(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """Drop rows where any _DATE_ORDER pair is out of order.

    fundamentals: ``period_end > filed`` is a filer's XBRL typo, not data:
    2026-10-26 found 302 such rows in fundamentals_quarterly and 72 in
    fundamentals_annual, including periods ending 2201-06-30 and 2215-09-30 on
    2015 10-Qs (a 2015 typed as 2201) and near misses like a Q3 dated
    2011-09-30 on a 10-Q filed 2011-09-12. The value is bound to a period it
    does not describe, so a point-in-time join would hand it to the wrong
    quarter. Rows where either date does not parse are kept -- they cannot be
    judged.
    """
    impossible = pd.Series(False, index=df.index)
    for pair in _DATE_ORDER.get(table, []):
        if set(pair).issubset(df.columns):
            earlier, later = (_iso_day(df[c]) for c in pair)
            impossible |= (earlier > later).fillna(False).astype(bool)
    return df[~impossible] if impossible.any() else df


def _iso_day(values: pd.Series) -> pd.Series:
    """Each value as a YYYY-MM-DD string, NA where it does not parse.

    Strings, not Timestamps: pandas cannot hold years past 2262, so a 3031 typo
    would coerce to NaT and escape the check. ISO day strings order correctly
    at any year; the string prefix is the fallback for what to_datetime drops.
    """
    parsed = pd.to_datetime(values, errors="coerce", format="mixed").dt.strftime("%Y-%m-%d")
    prefix = values.astype("string").str.slice(0, 10)
    prefix = prefix.where(prefix.str.fullmatch(r"\d{4}-\d{2}-\d{2}"))
    return parsed.astype("string").fillna(prefix)


# Tables whose snapshot_date was introduced after data had already accumulated.
# Raw parquet is append-only history and never gets rewritten, so those earlier
# files stay on the old schema forever. Derive the column from fetched_at when
# it is missing, otherwise _dedup_subset() would see an incomplete key on every
# rebuild and silently drop back to full-row dedup for the whole table.
_SNAPSHOT_DATE_FROM_FETCHED_AT = {"schwab_options"}


def _backfill_snapshot_date(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """
    Fill snapshot_date from fetched_at for rows written before the column existed.

    Safe for the schwab_options backfill specifically: every pre-existing
    snapshot was taken by the 09:00 ET scheduled job (13:00 UTC), so the UTC
    date and the market date are the same day. That equivalence does NOT hold
    in general -- a post-20:00 ET fetch is already tomorrow in UTC -- which is
    why the pipeline stamps market time at write time rather than relying on
    this. This only ever repairs history that is already on disk.
    """
    if table not in _SNAPSHOT_DATE_FROM_FETCHED_AT or "fetched_at" not in df.columns:
        return df
    if "contract_symbol" not in df.columns:
        # Same late-column problem for the 2026-10-01 key addition: NULL keeps
        # the key complete, and pandas treats NULLs as equal, matching DuckDB.
        df = df.copy()
        df["contract_symbol"] = None
    if "snapshot_date" in df.columns and df["snapshot_date"].notna().all():
        return df

    df = df.copy()
    derived = pd.to_datetime(
        df["fetched_at"], errors="coerce", format="mixed"
    ).dt.strftime("%Y-%m-%d")
    if "snapshot_date" in df.columns:
        df["snapshot_date"] = df["snapshot_date"].fillna(derived)
    else:
        df["snapshot_date"] = derived
    return df


# N-PORT holdings are quarterly, but their pipelines stamped snapshot_date with
# the fetch day until 2026-12-19, so one quarter sits in raw once per night it
# was fetched (VOO's 09-30 quarter 17 times, ROBO's 07-31 quarter 60). Dated by
# reporting period, the copies share one batch key and the newest fetch wins.
# The pipelines now write this date themselves (iceberg_utils.prepare_nport_rows);
# this dates the copies already on disk. table -> source prefix.
_SNAPSHOT_DATE_FROM_PERIOD = {"fund_holdings": "edgar_nport:"}


def _date_by_reporting_period(table: str, df: pd.DataFrame) -> pd.DataFrame:
    prefix = _SNAPSHOT_DATE_FROM_PERIOD.get(table)
    if not prefix or not {"source", "reporting_period_end", "snapshot_date"} <= set(df.columns):
        return df
    mask = (df["source"].astype(str).str.startswith(prefix)
            & df["reporting_period_end"].notna())
    if not mask.any():
        return df
    df = df.copy()
    df.loc[mask, "snapshot_date"] = df.loc[mask, "reporting_period_end"]
    return df


# ---------------------------------------------------------------------------
# Natural-key registry
# ---------------------------------------------------------------------------
# For a table listed here, dedup keeps one row per key tuple — the row with the
# newest `fetched_at` (a later fetch reflects a restatement/correction). Tables
# absent from this map fall back to FULL-ROW dedup: identical rows re-fetched on
# later runs collapse to one, which already removes the bulk of the redundancy
# without risking data loss from a wrong key guess.
KEYS: dict[str, list[str]] = {
    # CBOE strategy benchmark indices — one level per index per day
    "cboe_strategy_indices":  ["date", "index_name"],
    # BIS policy rates — the same country is published at both daily and
    # monthly frequency, so frequency is part of the key or the monthly row
    # would collide with the daily one on month starts.
    "policy_rates":           ["date", "ref_area", "frequency"],
    # Sharadar security master — permaticker is the stable company id and the
    # ticker is NOT (WM was Washington Mutual, now Waste Management). The price
    # table is part of the key because SEP (equities) and SFP (funds) are
    # fetched as separate universes.
    "delisting_reference":    ["permaticker", "price_table"],
    # Fed SOMA holdings — one row per security per weekly report
    "fed_soma":               ["as_of_date", "cusip"],
    # USDA NASS — one value per commodity/series/date/period, some series
    # further split by sub-domain (e.g. corn-for-fuel-alcohol dry vs wet mill)
    "usda_crops":             ["commodity", "description", "date", "period", "domaincat_desc"],
    "usda_fertilizers":       ["commodity", "description", "date", "period", "domaincat_desc"],
    # SEC 8-K Item 2.02 -- one row per ticker per filing
    "earnings_announcements": ["symbol", "accession_number"],
    # USDA AMS LMR beef -- newest fetch wins, which is how a corrected
    # (re-published) report replaces the original
    "beef_cutout":            ["date"],
    "beef_primal_values":     ["date", "primal"],
    "cattle_cash_weekly":     ["report_date", "class", "selling_basis", "grade"],
    # Equity / ETF prices — one bar per symbol per day
    "prices":                 ["symbol", "date"],
    # Keyed 2026-12-16 (was full-row): one bar per symbol per day, so a
    # re-fetched bar replaces the old one instead of sitting beside it.
    # Raw had no (symbol, date) repeats then, so no row changed.
    "yfinance_universe_prices": ["symbol", "date"],
    "tiingo_prices":          ["symbol", "date"],
    "sector_etfs":            ["symbol", "date"],
    "schwab_quotes":          ["symbol"],            # snapshot table
    # One bar per symbol per timestamp per bar size. Keyed 2026-11-14: the
    # full-row fallback kept both versions whenever Schwab revised a bar on a
    # later fetch (volume off by 100, e.g. A 2026-08-11 13:45: 38,472 then
    # 38,372), so 11,394 bars were in curated twice. Newest fetch wins.
    "schwab_intraday":        ["symbol", "datetime", "freq_min"],
    "company_profile":        ["symbol"],            # snapshot table
    "yfinance_overview":      ["symbol", "snapshot_date"],  # one row per symbol per day: keeps history
    "futures":                ["symbol", "date"],
    # Backtester AgProvider (external repo) — one OHLCV bar per symbol per day
    "agriculture":            ["symbol", "date"],
    # FRED-style series — one value per series per date
    "macro":                  ["series_id", "date"],
    "commodities":            ["series_id", "date"],
    "imf_commodities":        ["series_id", "date"],
    "metals_spot":            ["series_id", "date"],
    # Omkar Cloud commodity spot (one row per commodity per fetch)
    # Unwired 2026-07-26 (not in CATALOG): requires OMKAR_API_KEY, never set.
    # "omkar_commodity":      ["commodity"],
    # EIA gas tables are wide (one row per region/product/price_type per date)
    "gas_spot":               ["date", "series", "price_type", "product"],
    "gas_retail":             ["date", "duoarea", "product", "price_type"],
    # Fundamentals — one fact per company/metric/period/form/unit
    "fundamentals_annual":    ["cik", "metric", "period_end", "fiscal_period", "form", "unit"],
    "fundamentals_quarterly": ["cik", "metric", "period_end", "fiscal_period", "form", "unit"],
    # Events / disclosures
    "earnings_calendar":      ["symbol", "date"],
    "ibkr_borrow_fee":       ["symbol", "date"],
    "insider_transactions":   ["id"],
    # One row per 13F info-table line. (cik, cusip, filed_date, put_call) kept one
    # of the lines a filing lists a CUSIP on (Berkshire's AAPL: 12). Raw rows from
    # before 2026-12-14 have no accession/line_no; that history was rebuilt then.
    "institutional_holdings": ["cik", "accession", "line_no"],
    # One value per series per period; a revision replaces the old value
    # (before 2026-12-14 there was no key, so both versions would have been kept).
    "ecb_rates":              ["series_id", "date"],
    "finnhub_recommendations":["symbol", "period"],
    "sec_ftd":                ["settlement_date", "cusip"],
    "finra_short_interest":   ["symbol", "settlement_date"],
    "cot":                    ["market", "date"],
    # Options — one contract quote per symbol/expiry/strike/type/date
    "options_history":        ["symbol", "expiration_date", "strike_price", "contract_type", "date"],
    "synthetic_options":      ["symbol", "expiration_date", "strike_price", "contract_type", "vol_method", "model", "date"],
    # Dividends
    # Fed sentiment — one doc per RSS link
    # Unwired 2026-07-26 (not in CATALOG): requires ANTHROPIC_API_KEY, never set.
    # "fed_speeches":         ["doc_id"],
    # "fed_sentiment":        ["doc_id"],
    # Real estate
    "fhfa_hpi":               ["hpi_type", "hpi_flavor", "frequency", "level", "place_id", "date"],
    "zillow_zhvi":            ["region_id", "date"],
    "zillow_zori":            ["region_id", "date"],
    # Shipping / logistics (Iceberg-backed raw store — same duplication as any
    # other raw table since query.py globs the underlying data files directly
    # rather than doing a snapshot-aware Iceberg read; needs dedup like everything else)
    "shipping_gscpi":         ["date"],
    "shipping_freight_ppi":   ["date", "series_id"],
    # Piracy incidents. IMB markers reappear on multiple year-maps; incident_id
    # ("004-24" or "marker_<id>") collapses cross-map duplicates within a
    # snapshot. Wikipedia rows are keyed positionally within their year section:
    # same-ship repeat attacks in one year stay distinct, and any mid-list edit
    # by editors simply re-dedupes to the newest snapshot.
    "piracy_incidents":        ["incident_id"],
    "somali_hijackings":       ["section_year", "row_num"],
    # JMIC: doc_id is the issuer's own document GUID, stable across runs.
    # Incidents have no natural id -- ukmto_reference is unique per real-world
    # event, but null for the small number of rows the table parser mis-reads;
    # doc_id+vessel_name as a fallback keeps those from colliding across docs.
    "jmic_documents":          ["doc_id"],
    "jmic_incidents":          ["doc_id", "ukmto_reference", "vessel_name"],
    # Finviz Form 4 insider filings. The insider-trading page shows the most
    # RECENT filings, so every daily fetch re-reads the same filings for as long
    # as they stay on the page -- raw is 75.9% duplicate rows (97,733 raw vs
    # 11,925 real filings). There is no filing id in the scraped schema, so the
    # whole payload tuple is the key: every one of those columns is part of what
    # makes a row a distinct filing, and this exact key reproduces the historical
    # curated snapshot row-for-row (11,925), so it is verified rather than guessed.
    # Deliberately EXCLUDES snapshot_date/fetched_date -- a filing first seen on
    # 2026-09-01 and still on the page on 09-05 is ONE filing, and keying on the
    # observation date would keep five copies of it.
    "finviz_insider":          ["ticker", "owner", "relationship", "transaction",
                                 "date", "shares", "value", "shares_total",
                                 "cost", "sec_form_4"],
    # Index constituents (Iceberg-backed raw store, same caveat as above)
    "index_members":          ["index_code", "ticker", "snapshot_date"],
    "securities":             ["symbol"],
    # Full reconstruction re-derived fresh every run -- (symbol, start_date,
    # end_date) is the natural key; identical intervals across runs collapse
    # to one row, a real reconstitution shows up as a genuinely new interval.
    "sp500_membership":       ["symbol", "start_date", "end_date"],
    # fund_holdings is NOT row-keyed: see _BATCH_KEYS below.
    "etf_holdings":           ["fund_ticker", "holding_ticker", "snapshot_date"],
    "identifier_map":         ["ticker"],
    # EIA refinery activity / crude trade
    "eia_refinery_activity":  ["series_id", "date"],
    "eia_crude_trade":        ["series_id", "date"],
    "eia_petroleum_demand":   ["series_id", "date"],
    # USGS helium tables. MCS releases restate earlier stat years (the 2023
    # release re-covers 2018-2022), so the newest fetched snapshot per key
    # wins; country is part of the key because world production/reserves rows
    # differ only by it.
    "usgs_mcs_helium":         ["obs_year", "series", "commodity", "country"],
    "usgs_ds140_helium":       ["obs_year", "metric"],
    # GEM biannual releases restate the same by-year/by-stage series; newest
    # fetch wins per sheet/indicator/row/column.
    "gem_coal_summary":        ["tracker_sheet", "indicator", "country_or_region", "column_label"],
    "gem_coal_mine_summary":   ["tracker_sheet", "indicator", "country_or_region", "column_label"],
    "gem_steel_summary":       ["tracker_sheet", "indicator", "country_or_region", "column_label"],
    "gem_cement_summary":      ["tracker_sheet", "indicator", "country_or_region", "column_label"],
    "gem_oilgas_summary":      ["tracker_sheet", "indicator", "country_or_region", "column_label"],
    "gem_lng_summary":         ["tracker_sheet", "indicator", "country_or_region", "column_label"],
    # TSA checkpoint travel volumes
    "tsa_checkpoint":         ["date"],
    # Daily weather — one observation per location per day. Without this entry
    # the table fell back to full-row dedup, which only drops byte-identical
    # re-fetches: the 2-year incremental window re-pulls the same days every
    # run, and Open-Meteo revises recent values (ERA5T preliminary data is
    # restated within ~5 days), so a revised day survived as a second row.
    # Found 2026-08-09 (2026-08-02 held 50 rows for 25 locations).
    "open_meteo_weather":     ["location", "date"],
    "fred_macro_housing":     ['series_id', 'date'],
    "fred_macro_sentiment":   ['series_id', 'date'],
    "fred_macro_industrial":  ['series_id', 'date'],
    "fred_macro_consumer":    ['series_id', 'date'],
    "fred_macro_trade":       ['series_id', 'date'],
    "fred_credit":            ['series_id', 'date'],
    "fred_rates_gdp_interest_rates":  ['series_id', 'date'],
    "fred_rates_gdp_money_supply":    ['series_id', 'date'],
    "fred_rates_gdp_gdp":             ['series_id', 'date'],
    "fred_rates_gdp_inflation":       ['series_id', 'date'],
    "fred_rates_gdp_mortgage":        ['series_id', 'date'],
    "fred_rates_gdp_commodities":     ['series_id', 'date'],
    "fred_rates_gdp_exchange_rates":  ['series_id', 'date'],
    "fred_rates_gdp_markets":         ['series_id', 'date'],
    "fred_rates_gdp_federal_debt":    ['series_id', 'date'],
    "fred_rates_gdp_labor":           ['series_id', 'date'],
    "shiller_cape":                   ['date'],
    "alpha_vantage_overview":              ['Symbol', 'fetched_at'],
    "alpha_vantage_income_statement":      ['ticker', 'fiscalDateEnding', 'report_type'],
    "alpha_vantage_balance_sheet":         ['ticker', 'fiscalDateEnding', 'report_type'],
    "alpha_vantage_cash_flow":             ['ticker', 'fiscalDateEnding', 'report_type'],
    "alpha_vantage_earnings":              ['ticker', 'fiscalDateEnding', 'report_type'],
    "alpha_vantage_earnings_calendar":     ['symbol', 'reportDate', 'fiscalDateEnding'],
    "alpha_vantage_dividends":             ['ticker', 'ex_dividend_date'],
    "alpha_vantage_insider_transactions":  ['ticker', 'transaction_date', 'executive', 'shares'],
    "alpha_vantage_news_sentiment":        ['url'],
    "alpha_vantage_top_gainers_losers":    ['category', 'ticker', 'fetched_at'],
    "coingecko_global_market":   ['snapshot_date'],
    "coingecko_coins_markets":   ['coin_id', 'snapshot_date'],
    "coingecko_trending":        ['type', 'coin_id', 'name', 'snapshot_date'],
    "coingecko_categories":      ['category_id', 'snapshot_date'],
    "coingecko_derivatives":     ['symbol', 'exchange_name', 'snapshot_date'],
    "coingecko_exchange_rates":  ['currency', 'snapshot_date'],
    "sec_edgar_submissions":        ['cik', 'accession_number'],
    "sec_edgar_xbrl_fundamentals":  ['cik', 'concept', 'end_date', 'accession_number'],
    "sec_edgar_efts_search":        ['search_query', 'accession_number'],
    "bls_import_export_prices":  ['series_id', 'date'],
    "bls_eci":                   ['series_id', 'date'],
    "bls_productivity":          ['series_id', 'date'],
    "bls_oes":               ['series_id', 'date'],
    "bls_qcew":              ['series_id', 'date'],
    "bls_ecec":              ['series_id', 'date'],
    "bls_cps_demographics":  ['series_id', 'date'],
    "eia_electricity_generation":  ['date', 'fuel_code', 'state'],
    "eia_electricity_sales":       ['date', 'stateid', 'sector_code'],
    "eia_nuclear_outages":         ['date'],
    "eia_coal_production":         ['date', 'rank_code', 'mine_type', 'state'],
    "eia_coal_trade":              ['date', 'flow_type', 'country', 'coal_rank'],
    "eia_international":           ['date', 'activity_code', 'product_code', 'country_code'],
    "eia_seds":                    ['date', 'state_code', 'series_id'],
    "eia_petroleum_spot_prices":    ['date', 'product_code', 'location_code'],
    "eia_petroleum_futures":        ['date', 'product_code'],
    "eia_refiner_margins":          ['date', 'series_code'],
    "eia_petroleum_supply_demand":  ['date', 'process_code', 'product_code'],
    "eia_natural_gas_consumption":  ['date', 'sector_code'],
    "eia_natural_gas_prices":       ['date', 'series_code'],
    "eia_natural_gas_production":   ['date', 'series_code'],
    "eia_lng_flows":                ['date', 'region_code'],
    "eia_hourly_grid":              ['region_code', 'metric_type', 'timestamp_utc'],
    "epa_ghg_energy":                 ['date', 'gas', 'source'],
    "epa_rfs_rin":                    ['date', 'fuel_code'],
    "defillama_protocols":            ['protocol_id', 'fetched_at'],
    "defillama_fees":                 ['protocol_id', 'fetched_at'],
    "defillama_stablecoins":          ['stablecoin_id', 'fetched_at'],
    # Unwired 2026-08-28: free-tier 403, superseded by congressional_trades
    # "finnhub_congressional_trading":  ['symbol', 'member_name', 'transaction_date', 'asset_description', 'amount'],
    "finnhub_insider_sentiment":      ['symbol', 'obs_year', 'obs_month'],
    "finnhub_sec_filings":            ['symbol', 'filing_date', 'form_type', 'url'],
    # One row per Senate LDA filing. The old key named columns the feed never
    # had, so it fell back to full-row dedup (fixed 2026-12-17).
    "finnhub_lobbying":               ['symbol', 'document_url'],
    "finnhub_usa_spending":           ['symbol', 'start_date', 'awarding_agency', 'awardee_name', 'amount'],
    "finnhub_uspto_patents":          ['symbol', 'fetched_at'],
    # One row per DOL case; the newest fetch carries the current caseStatus.
    # The old key (symbol, fetched_at) kept one case per symbol per fetch:
    # 15,120 raw rows -> 245 curated (fixed 2026-12-17).
    "finnhub_visa_applications":      ['symbol', 'caseNumber'],
    "finnhub_earnings_history":        ['symbol', 'obs_year', 'quarter', 'period'],
    "finnhub_peers":                   ['symbol', 'peer'],
    "tiingo_corporate_actions_dividends":  ['symbol', 'ex_date', 'amount'],
    "tiingo_corporate_actions_splits":     ['symbol', 'ex_date', 'split_factor'],
    "tiingo_corporate_actions_yield":      ['symbol', 'date'],
    "tiingo_fundamentals_daily":       ['symbol', 'date'],
    "tiingo_fundamentals_statements":  ['symbol', 'date', 'statement_type', 'data_code', 'as_reported'],
    "treasury_debt_to_penny":          ['record_date'],
    "usaspending_award_counts":        ['window_start', 'award_type_code'],
    "usaspending_top_awards":          ['award_id'],
    "lda_lobbying_filings":            ['filing_uuid'],
    # Congressional PTRs: (chamber, doc_id, row_index) is an exact key --
    # a filing can legitimately repeat the same ticker/date/amount twice.
    "congressional_trades":            ['chamber', 'doc_id', 'row_index'],
    # California Form 700 Schedule A-1: (index_id, row_index) mirrors the
    # congressional_trades key -- a filing's own natural key plus the
    # investment slot's position within it.
    "california_disclosures":          ['index_id', 'row_index'],
    "california_disclosures_property": ['index_id', 'row_index'],
    "california_disclosures_business": ['index_id', 'row_index'],
    "california_disclosures_income_loans": ['index_id', 'row_index'],
    "california_disclosures_gifts":    ['index_id', 'row_index'],
    "california_disclosures_travel_gifts": ['index_id', 'row_index'],
    "treasury_yield_curve":            ['date'],
    "treasury_avg_interest_rates":     ['record_date', 'security_desc'],
    "treasury_interest_expense":       ['record_date', 'expense_catg_desc', 'expense_type_desc'],
    "treasury_auctions_detail":        ['cusip', 'auction_date'],
    "treasury_exchange_rates":         ['record_date', 'country', 'currency'],
    "treasury_savings_bonds":          ['record_date', 'series_cd'],
    "treasury_mts_receipts_outlays":   ['record_date', 'line_code_nbr'],
    "treasury_mts_outlays_by_agency":  ['record_date', 'line_code_nbr'],
    "treasury_dts_operating_cash":     ['record_date', 'src_line_nbr'],
    "treasury_mts_budget_comparison":  ['record_date', 'line_code_nbr'],
    "retail_sentiment":                ['message_id'],
    "retail_sentiment_daily":          ['date', 'symbol'],
    "insider_sentiment":               ['accession_number'],
    # dark_pool_volume omitted — schema verified live 2026-08-01 (rewritten pipeline,
    # see dark_pool_pipeline.py), but (trade_date, MPID, tierIdentifier,
    # summaryTypeCode, issueSymbolIdentifier) still isn't fully unique (~12% residual
    # dupes, likely revised/re-reported weeks with no distinguishing revision column
    # in the response). Falls back to safe full-row dedup rather than risking a
    # wrong natural-key guess.
    "indeed_job_postings_national":    ['date', 'variable'],
    "indeed_job_postings_sector":      ['date', 'sector', 'variable'],
    "indeed_job_postings_state":       ['date', 'state'],
    # Schwab serves NO options history -- this table's entire history exists
    # because the daily job appends one snapshot per session, so snapshot_date
    # is not decoration, it is what makes each day a distinct fact. Without it
    # in the key the four contract identifiers alone would collapse every day
    # ever captured into a single row per contract.
    #
    # Before 2026-08-11 there was no key here at all and the full-row fallback
    # was carrying this table. It worked -- verified zero collapsed contracts
    # across the 7 snapshots taken 08-02..08-08 -- but only because
    # days_to_expiration and the quote fields happen to move daily. That is an
    # accident, not a guarantee, and the fallback path is also unsupported by
    # _compact_large_table(), which this table will need: ~93k rows/day is
    # ~23M/year. Keyed now, while it is small enough that the transition is free.
    #
    # contract_symbol joined the key 2026-10-01: adjusted (non-standard)
    # contracts share symbol/expiration/strike/put_call with the regular one
    # (FDX vs FDX1 after a spinoff), and ~6k such pairs per rebuild were being
    # collapsed to an arbitrary survivor. Older raw files lack the column; it
    # reads back NULL, so those rows dedup exactly as they did before.
    "schwab_options":                  ['symbol', 'expiration_date', 'strike',
                                        'put_call', 'snapshot_date',
                                        'contract_symbol'],
    # One call report per bank (cert) per quarter (repdte); id is
    # "<cert>_<repdte>". Keyed 2026-12-16: unkeyed, full-row dedup kept both the
    # original and the amended figures when a bank refiled, so 484
    # bank-quarters held 2-3 rows (assets, net income, ROA differed).
    "fdic_financials":                 ['cert', 'repdte'],
    # Raw holds the newest full CFPB snapshot plus cfpb_complaints_removed_*
    # files (complaints CFPB has since dropped, their last version), so
    # complaint_id alone is the key and the newest fetched_at wins.
    "cfpb_complaints":                 ['complaint_id'],
    "cfpb_complaint_narratives":       ['complaint_id'],
    # Strike-introduction study (spec 2026-10-01): lossless daily listing diffs
    # from Massive as_of. A chunk re-processed after a crash rewrites the same
    # rows; the key collapses them.
    "option_listing_changes":          ['symbol', 'date', 'contract_ticker', 'change'],
    "option_chain_summary":            ['symbol', 'date'],
}
# NOTE: tables that share a storage directory (treasury_tic_*, google_trends_*,
# reddit_*) are split by filename-prefix globs in query.CATALOG, so each raw
# view — and therefore each curated snapshot — already sees only its own files.


def _curated_path(table: str) -> str:
    return os.path.join(CURATED_ROOT, table, f"{table}.parquet").replace("\\", "/")


def _partial_path(out_path: str) -> str:
    # Not *.parquet, so neither query.py nor the HF upload glob can pick up a
    # half-written file left behind by a kill.
    return out_path + ".partial"


def _publish_partial(out_path: str) -> None:
    os.replace(_partial_path(out_path), out_path)


def _discard_partial(out_path: str) -> None:
    try:
        os.remove(_partial_path(out_path))
    except FileNotFoundError:
        pass


def _write_snapshot(df: pd.DataFrame, out_path: str) -> None:
    """Write a curated snapshot so a crash part-way leaves the old one intact.

    Writing straight over the live file meant a PC shutdown or kill mid-write
    left a truncated snapshot for query.py and the HF upload (the overnight
    shutdowns of 2026-12-14/15 killed compaction runs)."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    try:
        df.to_parquet(_partial_path(out_path), index=False, compression="snappy")
        _publish_partial(out_path)
    except BaseException:
        _discard_partial(out_path)
        raise


# DuckDB's default memory limit is 80% of RAM. On 2026-12-15 a prices
# compaction (in a process already holding pandas memory from earlier tables)
# committed 52 GB on a 31 GB PC and froze the desktop. With a cap it spills to
# the temp directory instead. The cap does not cover everything: the process
# runs 2-5 GB above it. Measured 2026-12-15 (process peaks in brackets):
# prices runs out at 4GB, finishes at 8GB (11.5 GB); fundamentals_quarterly
# finishes at 8GB (12.8 GB) but passed 16 GB at 12GB; schwab_options no longer
# fits in one window at all: see _DEDUP_ONE_AT_A_TIME (0.9 GB peak, 2026-12-27).
# The spill cap keeps a failing table from filling the disk: the
# cfpb_complaints attempt wrote ~60 GB of spill before failing.
_DUCKDB_MEMORY_LIMIT = os.environ.get("FDP_DUCKDB_MEMORY_LIMIT", "8GB")
_DUCKDB_MEMORY_BY_TABLE: "dict[str, str]" = {}
_DUCKDB_MAX_SPILL = os.environ.get("FDP_DUCKDB_MAX_SPILL", "25GB")
_DUCKDB_THREADS = int(os.environ.get("FDP_DUCKDB_THREADS", "16"))

# Tables compaction leaves alone, with the reason printed each run.
# Empty since 2026-12-16. cfpb_complaints was here while raw held ~106 full
# copies of the CFPB database (57 GB): its dedup failed every night from
# 2026-09-08 and filled the disk with spill. The pipeline now keeps one
# snapshot (one snapshot compacts in ~11 s, 4 GiB peak).
_COMPACTION_SKIPPED: "dict[str, str]" = {}

# Large tables that are mostly duplicates, deduped in two passes (see
# _compact_large_table). Measured 2026-12-15 under an 8GB cap: one ROW_NUMBER
# over every raw row and column needed >41 GB of spill for fundamentals_quarterly
# (95.8M raw -> 3.7M, 96% duplicates); two passes finish in ~6 min. For a table
# with few duplicates the first pass is nearly as big as the table and the two
# passes run out of memory where one does (prices: 56.7M -> 48.5M).
_TWO_PASS_TABLES = {"fundamentals_quarterly", "fundamentals_annual",
                    # Daily full re-downloads, ~99% duplicates (2026-12-15).
                    "policy_rates", "zillow_zhvi", "indeed_job_postings_sector",
                    "fhfa_hpi", "treasury_dts_operating_cash",
                    # Re-downloads all quarters since 1992 every run: 12.3M raw
                    # -> 1.1M (91%), 13.4 GB through pandas (2026-12-15).
                    "fdic_financials",
                    # Each run re-reads SEC's recent FTD files: 11.8M raw
                    # -> 834k (93%), 9.2 GB through pandas (2026-12-15).
                    "sec_ftd",
                    # Full re-download every run, like the sector table:
                    # 11.1M raw -> 127k (98.8%), 6.0 GB through pandas.
                    "indeed_job_postings_state"}

# Tables deduped one value of this key column at a time, so memory follows the biggest
# single day, not the whole table. schwab_options gains ~530k rows a day: one window over
# all of it ran out at 12GB on 2026-12-26 (26M rows) and crashed DuckDB on 12-27.
# Must be a KEYS column: rows with different values can then never be duplicates.
_DEDUP_ONE_AT_A_TIME = {"schwab_options": "snapshot_date"}
_DUCKDB_TEMP_DIR = os.path.join(tempfile.gettempdir(), "fdp_duckdb_spill")


def _duckdb_connect(table: "str | None" = None):
    import duckdb

    os.makedirs(_DUCKDB_TEMP_DIR, exist_ok=True)
    return duckdb.connect(config={
        "memory_limit": _DUCKDB_MEMORY_BY_TABLE.get(table, _DUCKDB_MEMORY_LIMIT),
        "threads": _DUCKDB_THREADS,
        "temp_directory": _DUCKDB_TEMP_DIR,
        "max_temp_directory_size": _DUCKDB_MAX_SPILL,
        "preserve_insertion_order": False,
    })


# Tables too large to materialize as a pandas DataFrame (q.load() + drop_duplicates)
# without risking OOM. `prices` hit this once the full symbol-universe backfill
# pushed it to 47M+ raw rows -- these use a DuckDB-native window-function dedup
# instead, which streams/spills instead of holding everything in memory at once.
# Requires a fully-specified KEYS entry (no full-row-fallback support) and a
# `fetched_at` column to order by. `fed_soma` added 2026-08-01: its 30.8M raw
# rows live in just 2 parquet files, so the plain pandas path was fully
# materializing + drop_duplicates-ing the whole thing in memory every run --
# minutes of dead time on every `curated.py` invocation, not just the rare
# full-backfill case `prices` was added for.
# `schwab_options` added 2026-10-01, the day the pipeline widened from 40
# strikes / 4 weeks to full chains: ~580k rows/day (measured on a 40-symbol
# sample), so the pandas path would be holding 100M+ rows within the year.
# fundamentals_* added 2026-10-26: 62M / 29M raw rows. The pandas path for
# fundamentals_quarterly committed 86 GB on a 32 GB machine and never finished,
# so the period_end rules below have SQL twins in _compact_large_table().
# schwab_intraday added 2026-11-14: 7.1M raw rows peaked at 5.7 GB through
# pandas, enough for the 8 AM job to get other processes killed for memory.
# fund_holdings added 2026-12-15: 34M raw rows through pandas; the 12-10
# nightly died allocating 1.62 GiB in it, and the exception ended the whole
# compaction (every table after it went stale that night). Its batch rule has
# a SQL twin, _batch_dedup_sql().
# cfpb_complaint_narratives stays on pandas: frozen at 3.85M rows (~5 GB of
# text), 6.0 GiB peak there, while DuckDB's ROW_NUMBER window over the full
# rows ran out of memory under the 8GB cap (2026-12-16).
_LARGE_TABLES = {"prices", "fed_soma", "cfpb_complaints",
                 "schwab_options",
                 "fundamentals_annual", "fundamentals_quarterly", "schwab_intraday",
                 "fund_holdings",
                 # Added 2026-12-15: each re-downloads its full history every run
                 # (96-99% duplicate raw rows, growing daily). Through pandas,
                 # policy_rates (48.6M raw rows) and zillow_zhvi (25.8M) each
                 # passed 16 GB within ~70 s.
                 "policy_rates", "zillow_zhvi", "indeed_job_postings_sector",
                 "fhfa_hpi", "treasury_dts_operating_cash", "fdic_financials",
                 # 14.8M raw rows, no duplicates: 11.2 GB through pandas
                 # (2026-12-15). Single pass: two passes suit only tables
                 # that are mostly duplicates.
                 "yfinance_universe_prices", "sec_ftd", "indeed_job_postings_state"}

# ── Batch dedup (whole-snapshot tables) ───────────────────────────────────────
# Some tables are lists of positions with no natural per-row key. For these,
# a re-fetch replaces the earlier fetch WHOLE: within each batch group, only
# rows carrying the group's newest fetched_at are kept, and every one of them
# is kept, including rows identical to each other.
#
# fund_holdings, changed 2026-11-13. Its old row key (fund_ticker,
# holding_ticker, holding_name, maturity_date, coupon_pct, par_value,
# snapshot_date) dropped 5.6M of 20.9M real positions (27%):
#   - N-PORT bonds: par_value is empty, so two bonds of one issuer with the same
#     maturity and coupon but different CUSIPs collapsed (BND 17,408 -> 13,719).
#   - BlackRock look-through sheets (AOA/AOR/AOK/AOM): bonds carry no maturity
#     or coupon, so every bond of an issuer collapsed; some lines are identical
#     in every column (rounded weights) yet are separate positions.
#   - Same security in two lots, and two companies sharing a ticker string
#     (EQT, RIO TINTO in ACWI).
# Adding cusip/isin to the key still lost 84k live rows. Pipelines write one
# fetched_at per fund per run, so (fund, date, source, fetched_at) identifies a
# fetch. Verified on all raw files: no file mixes timestamps within a batch;
# only one re-fetch ever shrank (FAN 2026-08-31, 52 -> 47, the issuer's file).
#
# One fetch, one file (added 2026-11-14). These tables are Iceberg, and raw
# reads glob every data file, including files an overwrite has retired: that
# is where fund_holdings' history lives (each run overwrites a fund's whole
# partition, so the live snapshot holds ~2% of the rows). But an overwrite
# whose filter matches only PART of a file makes Iceberg copy the rest of that
# file into a new one, keeping its fetched_at. Both copies then look like the
# newest fetch. uso_10q's backfill wrote eight quarters in one file, the next
# run overwrote one quarter, and seven quarters were curated twice (weights
# summed to ~350%). So within a fetch, rows from one file only.
_SOURCE_FILE = "_source_file"
_BATCH_KEYS: dict[str, list[str]] = {
    "fund_holdings": ["fund_ticker", "snapshot_date", "source"],
}


def _keep_latest_batch(table: str, df: pd.DataFrame) -> pd.DataFrame:
    keys = [c for c in _BATCH_KEYS[table] if c in df.columns]
    newest = df.groupby(keys, dropna=False)["fetched_at"].transform("max")
    df = df[df["fetched_at"] == newest]
    if _SOURCE_FILE in df.columns:
        # Copies are identical, so which file wins doesn't matter; max() is
        # just deterministic.
        one = df.groupby(keys + ["fetched_at"], dropna=False)[_SOURCE_FILE].transform("max")
        df = df[df[_SOURCE_FILE] == one]
    return df


def _batch_dedup_sql(source: str, keys: list[str]) -> str:
    """SQL twin of _keep_latest_batch(), for the DuckDB path.

    Each batch's newest fetched_at, then the newest file among that fetch's
    files, then every raw row of that (fetch, file): identical rows included.
    The two aggregates read only the key, fetched_at and file columns, so they
    spill cheaply. IS NOT DISTINCT FROM groups NULL keys together, as pandas'
    groupby(dropna=False) does; '=' on fetched_at drops rows without one, as
    pandas' == does.
    """
    cols = ", ".join(keys)
    s_cols = ", ".join(f"s.{c}" for c in keys)

    def match(alias):
        return " AND ".join(f"s.{c} IS NOT DISTINCT FROM {alias}.{c}" for c in keys)

    return f"""
        SELECT s.* EXCLUDE ({_SOURCE_FILE}) FROM {source} s
        SEMI JOIN (
            SELECT {s_cols}, s.fetched_at AS _latest, max(s.{_SOURCE_FILE}) AS _file
            FROM {source} s
            SEMI JOIN (
                SELECT {cols}, max(fetched_at) AS _latest FROM {source} GROUP BY ALL
            ) l
            ON {match('l')} AND s.fetched_at = l._latest
            GROUP BY ALL
        ) p
        ON {match('p')} AND s.fetched_at = p._latest AND s.{_SOURCE_FILE} = p._file
    """


def _load_raw(table: str) -> pd.DataFrame:
    """Raw rows for compaction. Batch tables also get each row's file path."""
    if table not in _BATCH_KEYS:
        return q.load(table)
    import glob as glob_mod

    glob_path = q.CATALOG[table]
    if not glob_mod.glob(glob_path.replace("/", os.sep), recursive=True):
        return pd.DataFrame()
    return q.sql(
        f"SELECT * EXCLUDE (filename), filename AS {_SOURCE_FILE} "
        f"FROM read_parquet('{glob_path}', union_by_name=True, "
        f"hive_partitioning=True, filename=True)"
    )

# ── Price sanity filter ───────────────────────────────────────────────────────
# SCOPE NARROWED 2026-08-30. This originally dropped every non-positive price.
# That was WRONG: cross-validation against yfinance proved the negatives are
# legitimate. Schwab BACK-ADJUSTS deep history for special dividends
# SUBTRACTIVELY, so `schwab_close = raw_close - (sum of future special
# dividends)`. Verified exactly on COST: the offset is 32 after 2015-06
# (= the 7 + 10 + 15 specials still to come) and 0 after 2024-06 (none left).
# A price goes negative wherever those future specials exceed the old nominal
# price -- real data in an unusual convention, not corruption. Blanket-dropping
# it deleted 172,608 rows of genuine history for ~729 high-special-dividend
# names (COST, PCAR, AFG, DDS, TPL...). See backadjust.py for the correction.
#
# What IS still dropped: all-zero OHLCV bars. Schwab pads NON-TRADING DAYS with
# them -- the dates are market holidays (1970-02-23 Washington's Birthday, Good
# Friday, Labor Day, Thanksgiving, Christmas) and volume is 0. Those are not
# bars at all, in any adjustment convention.
#
# NULLs are preserved. futures/market_history/options_history are untouched
# (WTI really settled at -$37.63 on 2020-04-20; options expire worthless).
_ZERO_BAR_TABLES: dict[str, list[str]] = {
    "prices":          ["open", "high", "low", "close"],
    "sector_etfs":     ["open", "high", "low", "close"],
    "schwab_intraday": ["open", "high", "low", "close"],
}


# ── Schwab back-adjustment correction ─────────────────────────────────────────
# See backadjust.py. Schwab subtracts future special dividends from historical
# prices, so `raw = stored + offset(t)` where offset is a per-symbol step
# function derived empirically against yfinance. Applying it here (rather than
# rewriting raw) keeps storage/raw/ as the record of what the API returned and
# makes the correction reproducible from the offset table.
_BACKADJUST_TABLE = "price_backadjust"
_BACKADJUST_COLS = ["open", "high", "low", "close"]


_BACKADJUST_GLOB = os.path.join(
    "storage", "raw", "price_backadjust", "**", "price_backadjust_*.parquet")

_CLOSE_CORRECTIONS_PATH = os.path.join(
    "storage", "raw", "price_backadjust", "close_corrections.parquet")


def load_close_corrections() -> pd.DataFrame:
    """
    Per-date close replacements for symbols whose Schwab data contains
    negative prices (split-adjustment went too far back). On affected
    dates the Schwab close is replaced wholesale with the yfinance close.

    Returns DataFrame with columns: symbol, date, corrected_close, factor
    (factor is informational only -- OHLC are left untouched because
    scaling negative bars by a positive ratio makes them more negative).
    Empty when the file doesn't exist.
    """
    if not os.path.exists(_CLOSE_CORRECTIONS_PATH):
        return pd.DataFrame()
    df = pd.read_parquet(_CLOSE_CORRECTIONS_PATH)
    if df.empty or not {"symbol", "date", "corrected_close"}.issubset(df.columns):
        return pd.DataFrame()
    return df


def load_backadjust_offsets() -> pd.DataFrame:
    """
    The offset step table, or empty when backadjust.py has never run.

    Read straight off disk rather than through query.py: this is correction
    metadata, not an analytical table, and putting it in CATALOG would trip
    the no-orphaned-tables guard (which requires a run_all.py PipelineSpec).

    The first step's start and the last step's end are stretched to open
    bounds. The offset only moves on a special-dividend date, so any date
    outside the reference window carries the nearest observed value: earlier
    dates inherit the earliest offset, later dates the latest.
    """
    import glob as _g
    files = _g.glob(_BACKADJUST_GLOB, recursive=True)
    if not files:
        return pd.DataFrame()
    off = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    need = {"symbol", "start_date", "end_date", "offset"}
    if off.empty or not need.issubset(off.columns):
        return pd.DataFrame()
    # Each backadjust.py run writes a new dated file. A symbol recomputed in a
    # later run must use ONLY that run's steps: stacking both generations gives
    # overlapping ranges, and the range join in _backadjust_sql then emits a
    # price row once per matching step. Found 2026-09-29 as 2,505 duplicated
    # (symbol, date) keys in curated prices (AACB, OPTBF).
    if "fetched_at" in off.columns:
        newest = off.groupby("symbol")["fetched_at"].transform("max")
        off = off[off["fetched_at"] == newest]
    off = off.drop_duplicates()
    off = off.sort_values(["symbol", "start_date"]).reset_index(drop=True)
    first = off.groupby("symbol")["start_date"].transform("min")
    last = off.groupby("symbol")["end_date"].transform("max")
    off.loc[off["start_date"] == first, "start_date"] = "0000-01-01"
    off.loc[off["end_date"] == last, "end_date"] = "9999-12-31"
    return off


def apply_backadjust(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """
    Add the back-adjustment offset back onto price columns.

    Two correction paths applied in order:
    1. Close corrections (per-date) — replaces Schwab close with yfinance close
       on dates where Schwab returned negative prices.
    2. Additive offsets (piecewise-constant) — reverses special-dividend
       back-adjustment on remaining symbols (excludes close-corrected ones).

    Dates before a symbol's earliest observed step inherit that step: the
    offset only changes on a special-dividend date, so any such date earlier
    than the reference history is already baked into the earliest value.
    """
    if table != "prices" or df.empty:
        return df
    cols = [c for c in _BACKADJUST_COLS if c in df.columns]
    if not cols or "symbol" not in df.columns or "date" not in df.columns:
        return df

    df = df.copy()

    # --- Path 1: Close corrections (negative-Schwab symbols) ---
    cc = load_close_corrections()
    corrected_syms = set()
    if not cc.empty:
        corrected_syms = set(cc["symbol"].unique())
        cc["date_key"] = cc["date"]

        # Only merge on rows that could be affected (corrected symbols)
        sym_mask = df["symbol"].isin(corrected_syms)
        df_sub = df.loc[sym_mask].copy()
        df_sub["date_key"] = pd.to_datetime(df_sub["date"]).dt.strftime("%Y-%m-%d")

        merged = df_sub.merge(
            cc[["symbol", "date_key", "corrected_close"]],
            on=["symbol", "date_key"],
            how="inner",
        )
        if not merged.empty:
            df.loc[merged.index, "close"] = merged["corrected_close"].values
        df = df.drop(columns=["date_key"], errors="ignore")

    # --- Path 2: Additive offsets (exclude close-corrected symbols) ---
    off = load_backadjust_offsets()
    if not off.empty:
        if corrected_syms:
            off = off[~off["symbol"].isin(corrected_syms)]
        if not off.empty:
            off = off.sort_values(["symbol", "start_date"])
            df["_adj"] = 0.0
            for sym, steps in off.groupby("symbol", sort=False):
                mask = df["symbol"] == sym
                if not mask.any():
                    continue
                dates = df.loc[mask, "date"].astype(str)
                adj = pd.Series(float(steps["offset"].iloc[0]), index=dates.index)
                for _, st in steps.iterrows():
                    adj[dates >= str(st["start_date"])] = float(st["offset"])
                df.loc[mask, "_adj"] = adj.values
            for c in cols:
                df[c] = pd.to_numeric(df[c], errors="coerce") + df["_adj"]
            df = df.drop(columns=["_adj"])

    return df


def _drop_zero_bars(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """Drop padding bars where EVERY price field is exactly 0 (see above)."""
    cols = [c for c in _ZERO_BAR_TABLES.get(table, []) if c in df.columns]
    if not cols:
        return df
    allzero = pd.Series(True, index=df.index)
    for c in cols:
        numeric = pd.to_numeric(df[c], errors="coerce")
        allzero &= numeric.notna() & (numeric == 0)
    return df[~allzero] if allzero.any() else df


def _sanity_sql_predicate(table: str) -> str:
    """The same filter as SQL, for the DuckDB path in _compact_large_table()."""
    cols = _ZERO_BAR_TABLES.get(table, [])
    if not cols:
        return ""
    allzero = " AND ".join(f"{c} = 0" for c in cols)
    return f"NOT ({allzero})"




def _backadjust_sql(table: str, inner: str, con) -> "str | None":
    """
    Wrap `inner` so back-adjustment corrections are applied to price columns.

    Two correction paths:
    1. Close corrections (per-date, for 66 symbols whose Schwab data contains
       negative prices): on affected dates the close is replaced wholesale with
       the yfinance close.
    2. Additive offsets (piecewise-constant, for 142 symbols with special-dividend
       back-adjustment).

    Close corrections are applied FIRST (close replacement), then additive
    (corrected + offset → dividend-adjusted). A symbol corrected via
    close-corrections is excluded from the additive path to avoid double
    correction.

    Done in SQL because `prices` is compacted by DuckDB (46M rows -- pulling it
    through pandas to apply the correction is not viable). Returns None when
    there is nothing to correct.
    """
    if table != "prices":
        return None

    cc = load_close_corrections()
    off = load_backadjust_offsets()

    if cc.empty and off.empty:
        return None

    price_cols = ", ".join(_BACKADJUST_COLS)
    corrected_syms = set(cc["symbol"].unique()) if not cc.empty else set()

    # --- Path 1: Close-correction (per-date close replacement) ---
    if not cc.empty:
        con.register("_close_corrections", cc)
        close_expr = (
            "CASE WHEN x.corrected_close IS NOT NULL "
            "THEN x.corrected_close ELSE p.close END"
        )
        # OHLC untouched -- scaling negative bars by a positive factor makes
        # them more negative, so the correction is limited to close.
        corrected_select = ", ".join(
            f"p.{c} AS {c}" for c in _BACKADJUST_COLS[:-1]) + ", " + close_expr + " AS close"
        cc_join = f"""
            LEFT JOIN _close_corrections x
              ON p.symbol = x.symbol
             AND CAST(p.date AS VARCHAR) = x.date
        """
        cc_query = f"""
            SELECT p.* EXCLUDE ({price_cols}), {corrected_select}
            FROM ({inner}) p
            {cc_join}
        """
        inner_stage = cc_query
    else:
        inner_stage = inner

    # --- Path 2: Additive offsets (exclude close-corrected symbols) ---
    if not off.empty:
        off_filtered = off
        if corrected_syms:
            off_filtered = off[~off["symbol"].isin(corrected_syms)]
        if not off_filtered.empty:
            con.register("_backadjust_offsets", off_filtered)
            add_apply = ", ".join(
                f"m.{c} + COALESCE(o.offset, 0) AS {c}" for c in _BACKADJUST_COLS)
            return f"""
                SELECT m.* EXCLUDE ({price_cols}), {add_apply}
                FROM ({inner_stage}) m
                LEFT JOIN _backadjust_offsets o
                  ON m.symbol = o.symbol
                 AND CAST(m.date AS VARCHAR) >= o.start_date
                 AND CAST(m.date AS VARCHAR) <= o.end_date
            """

    # Only close-corrections applied
    if not cc.empty:
        return inner_stage

    return None


def _compact_large_table(table: str) -> "tuple[str, int, int] | None":
    """DuckDB-native equivalent of compact() for oversized tables — returns
    (out_path, raw_rows, curated_rows), or None if there's no raw data."""
    import glob as glob_mod

    batch = table in _BATCH_KEYS
    key = list(_BATCH_KEYS[table]) if batch else KEYS[table]
    glob_path = q.CATALOG[table]
    if not glob_mod.glob(glob_path, recursive=True):
        return None

    out_path = _curated_path(table)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    raw_scan = f"read_parquet('{glob_path}', union_by_name=True, hive_partitioning=True)"
    if batch:
        # As _load_raw(): each row's file, for the one-fetch-one-file rule.
        raw_scan = (f"(SELECT * EXCLUDE (filename), filename AS {_SOURCE_FILE} "
                    f"FROM read_parquet('{glob_path}', union_by_name=True, "
                    f"hive_partitioning=True, filename=True))")
    if table in _SNAPSHOT_DATE_FROM_FETCHED_AT:
        # SQL twin of _backfill_snapshot_date(): pre-column raw files read back
        # as NULL snapshot_date under union_by_name, and a NULL in the PARTITION
        # BY key would collapse every one of those days into a single snapshot.
        raw_scan = f"""(
            SELECT * REPLACE (COALESCE(
                snapshot_date,
                strftime(TRY_CAST(fetched_at AS TIMESTAMP), '%Y-%m-%d')
            ) AS snapshot_date)
            FROM {raw_scan}
        )"""
    predicates = [p for p in [_sanity_sql_predicate(table)] if p]

    parts_dir = None
    con = _duckdb_connect(table)
    try:
        # A key column added after data accumulated (schwab_options'
        # contract_symbol) is absent from every raw file until the first run
        # that writes it -- PARTITION BY would be a binder error. Read it as NULL.
        described = con.execute(f"DESCRIBE SELECT * FROM {raw_scan}").fetchall()
        present = {r[0] for r in described}
        missing = [c for c in key if c not in present]
        if batch:
            # _keep_latest_batch() groups by the batch columns that exist.
            key = [c for c in key if c in present]
        elif missing:
            nulls = ", ".join(f"NULL::VARCHAR AS {c}" for c in missing)
            raw_scan = f"(SELECT *, {nulls} FROM {raw_scan})"
        if (table in _SNAPSHOT_DATE_FROM_PERIOD
                and {"source", "reporting_period_end", "snapshot_date"} <= present):
            # SQL twin of _date_by_reporting_period(), before the batch keys
            # are read.
            prefix = _SNAPSHOT_DATE_FROM_PERIOD[table]
            raw_scan = f"""(
                SELECT * REPLACE (CASE
                    WHEN starts_with(source, '{prefix}') AND reporting_period_end IS NOT NULL
                    THEN reporting_period_end ELSE snapshot_date END AS snapshot_date)
                FROM {raw_scan}
            )"""
        if table in _PERIOD_END_TABLES and "period_end" in present:
            # SQL twin of _normalize_period_end(): date-only string before dedup.
            raw_scan = f"""(
                SELECT * REPLACE (
                    strftime(TRY_CAST(period_end AS TIMESTAMP), '%Y-%m-%d') AS period_end)
                FROM {raw_scan}
            )"""
        for earlier, later in _DATE_ORDER.get(table, []):
            if {earlier, later} <= present:
                # SQL twin of _drop_out_of_order_dates(). COALESCE keeps rows
                # whose dates do not parse: NOT/<= on NULL would drop them.
                predicates.append(f"COALESCE(TRY_CAST({earlier} AS DATE) "
                                  f"<= TRY_CAST({later} AS DATE), TRUE)")
        where_sanity = f"WHERE {' AND '.join(predicates)}" if predicates else ""
        raw_rows = con.execute(f"SELECT count(*) FROM {raw_scan}").fetchone()[0]
        source = f"(SELECT * FROM {raw_scan} {where_sanity})"
        partition_cols = ", ".join(key)
        if batch:
            deduped = _batch_dedup_sql(source, key)
            # The pandas path wrote DATE columns as TIMESTAMP (datetime64).
            # Keep that schema: readers and the published dataset expect it.
            # Verified 2026-12-15: with this cast, all 33,094,600 fund_holdings
            # rows from unchanged fetches hash identical to the pandas snapshot.
            dates = [r[0] for r in described if r[1] == "DATE" and r[0] != _SOURCE_FILE]
            if dates:
                casts = ", ".join(f"CAST({c} AS TIMESTAMP) AS {c}" for c in dates)
                deduped = f"SELECT * REPLACE ({casts}) FROM ({deduped})"
        elif table in _TWO_PASS_TABLES:
            # Two passes, so the window never sees the full-width raw table:
            # each key's newest fetched_at from the key columns alone (a narrow
            # GROUP BY that spills cheaply), then only the raw rows at that
            # time. IS NOT DISTINCT FROM keeps NULL key values grouped, as
            # PARTITION BY does; a key whose rows all lack fetched_at keeps them
            # all. The ROW_NUMBER below then only breaks same-time ties.
            match = " AND ".join(f"s.{c} IS NOT DISTINCT FROM l.{c}" for c in key)
            source = f"""(
                SELECT s.* FROM {source} s
                SEMI JOIN (
                    SELECT {partition_cols}, max(fetched_at) AS _latest
                    FROM {source} GROUP BY ALL
                ) l
                ON {match} AND s.fetched_at IS NOT DISTINCT FROM l._latest
            )"""
        if not batch:
            deduped = f"""
                SELECT * EXCLUDE (_rn) FROM (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY {partition_cols} ORDER BY fetched_at DESC NULLS LAST
                    ) AS _rn
                    FROM {source}
                )
                WHERE _rn = 1
            """
        select_sql = _backadjust_sql(table, deduped, con) or deduped
        partial = _partial_path(out_path)
        slice_col = _DEDUP_ONE_AT_A_TIME.get(table)
        if slice_col:
            parts_dir = tempfile.mkdtemp(prefix=f"{table}_", dir=_DUCKDB_TEMP_DIR)
            values = [r[0] for r in con.execute(
                f"SELECT DISTINCT {slice_col} FROM {source} ORDER BY 1").fetchall()]
            for i, value in enumerate(values):
                part_sql = f"""
                    SELECT * EXCLUDE (_rn) FROM (
                        SELECT *, ROW_NUMBER() OVER (
                            PARTITION BY {partition_cols} ORDER BY fetched_at DESC NULLS LAST
                        ) AS _rn
                        FROM {source} WHERE {slice_col} IS NOT DISTINCT FROM $value
                    ) WHERE _rn = 1"""
                con.execute(f"COPY ({part_sql}) TO '{parts_dir}/{i:05d}.parquet' "
                            "(FORMAT PARQUET, COMPRESSION SNAPPY)", {"value": value})
            if values:
                select_sql = f"SELECT * FROM read_parquet('{parts_dir}/*.parquet')"
        try:
            con.execute(f"""
                COPY ({select_sql}) TO '{partial}'
                     (FORMAT PARQUET, COMPRESSION SNAPPY)
            """)
            curated_rows = con.execute(
                f"SELECT count(*) FROM read_parquet('{partial}')"
            ).fetchone()[0]
            _publish_partial(out_path)
        except BaseException:
            _discard_partial(out_path)
            raise
    finally:
        con.close()
        if parts_dir:
            shutil.rmtree(parts_dir, ignore_errors=True)
    return out_path, raw_rows, curated_rows


class _raw_reads:
    """
    Context manager that forces query.py to read the RAW dated-file globs.

    Compaction must always source from raw — never from a (possibly stale or
    previously mis-keyed) curated snapshot — so that re-running curated.py
    rebuilds cleanly from the ground truth and is genuinely idempotent.
    """

    def __enter__(self):
        self._prev = q.USE_CURATED
        q.USE_CURATED = False
        q.reload()
        return self

    def __exit__(self, *exc):
        q.USE_CURATED = self._prev
        q.reload()
        return False


def _dedup_subset(table: str, df: pd.DataFrame) -> list[str]:
    """
    Return the column list to dedup on.

    A configured natural key is used only when EVERY one of its columns is
    present — a partial key (e.g. dropping price_type from a wide EIA table)
    would be too coarse and silently merge distinct rows. When the key doesn't
    fully match the data, fall back to full-row dedup, which only removes exact
    re-fetched duplicates and can never lose a genuinely distinct row.
    """
    key = KEYS.get(table)
    if key and all(c in df.columns for c in key):
        return key
    return [c for c in df.columns if c not in _BOOKKEEPING]


def _sort_recency(df: pd.DataFrame) -> pd.DataFrame:
    """Sort so the freshest version of a key sorts last (kept by keep='last').

    A blank recency value counts as the OLDEST. pandas puts NaN last by default,
    which made keep='last' prefer a row with no fetched_at over a dated one:
    treasury_dts_operating_cash curated kept 10,000 blank rows that way.
    """
    order = [c for c in ("fetched_at", "filed", "filing_date", "filed_date", "last_refreshed") if c in df.columns]
    if not order:
        return df
    return df.sort_values(order, kind="stable", na_position="first")


def dedup(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """Deduplicate a raw DataFrame on its natural key, keeping the latest version."""
    if df.empty:
        return df
    df = _normalize_period_end(table, df)
    df = _drop_out_of_order_dates(table, df)
    df = _backfill_snapshot_date(table, df)
    df = _date_by_reporting_period(table, df)
    df = _drop_zero_bars(table, df)
    if table in _BATCH_KEYS and "fetched_at" in df.columns:
        df = _keep_latest_batch(table, df)
        return df.drop(columns=[_SOURCE_FILE], errors="ignore").reset_index(drop=True)
    df = df.drop(columns=[_SOURCE_FILE], errors="ignore")
    subset = _dedup_subset(table, df)
    out = _sort_recency(df).drop_duplicates(subset=subset, keep="last")
    return out.reset_index(drop=True)


def compact(table: str) -> "str | None":
    """
    Read all raw files for `table`, dedup, and write the curated snapshot.

    Returns the curated file path, or None if the table has no raw data.
    """
    if table not in q.CATALOG:
        raise ValueError(f"Unknown table '{table}'. Available: {sorted(q.CATALOG)}")
    if table in _COMPACTION_SKIPPED:
        print(f"  {table}: {_COMPACTION_SKIPPED[table]}")
        return None

    if table in _LARGE_TABLES:
        with _raw_reads():
            result = _compact_large_table(table)
        if result is None:
            return None
        q.reload()
        return result[0]

    with _raw_reads():
        raw = _load_raw(table)
    if raw.empty:
        return None

    clean = dedup(table, raw)
    out_path = _curated_path(table)
    _write_snapshot(clean, out_path)
    q.reload()
    return out_path


def compact_all(tables: "list[str] | None" = None, verbose: bool = True) -> pd.DataFrame:
    """
    Compact every table (or a given subset) that has raw data.

    Returns a summary DataFrame: table | raw_rows | curated_rows | removed | pct_removed.
    """
    names = tables if tables is not None else list(q.CATALOG)
    rows = []
    with _raw_reads():
        for name in names:
            if name in _COMPACTION_SKIPPED:
                if verbose:
                    print(f"  {name:28s} {_COMPACTION_SKIPPED[name]}")
                continue
            if name in _LARGE_TABLES:
                try:
                    result = _compact_large_table(name)
                except Exception as e:  # noqa: BLE001 — surface, keep going
                    if verbose:
                        print(f"  {name:28s} ERROR {str(e)[:50]}")
                    continue
                if result is None:
                    continue
                out_path, raw_n, curated_n = result
                removed = raw_n - curated_n
                pct = round(100 * removed / raw_n, 1) if raw_n else 0.0
                rows.append({
                    "table": name,
                    "raw_rows": raw_n,
                    "curated_rows": curated_n,
                    "removed": removed,
                    "pct_removed": pct,
                })
                if verbose:
                    flag = "  <-- dupes" if pct >= 5 else ""
                    print(f"  {name:28s} {raw_n:>10,} -> {curated_n:>10,}  (-{pct:>4.1f}%){flag}")
                continue

            try:
                raw = _load_raw(name)
            except Exception as e:  # noqa: BLE001 — surface, keep going
                if verbose:
                    print(f"  {name:28s} ERROR {str(e)[:50]}")
                continue
            if raw.empty:
                continue
            try:
                clean = dedup(name, raw)
                _write_snapshot(clean, _curated_path(name))
            except Exception as e:  # noqa: BLE001 — one table's failure must not end the run
                # 2026-12-10: a MemoryError here ended the whole compaction,
                # so every table after fund_holdings stayed stale that night.
                if verbose:
                    print(f"  {name:28s} ERROR {str(e)[:50]}")
                continue

            removed = len(raw) - len(clean)
            pct = round(100 * removed / len(raw), 1) if len(raw) else 0.0
            rows.append({
                "table": name,
                "raw_rows": len(raw),
                "curated_rows": len(clean),
                "removed": removed,
                "pct_removed": pct,
            })
            if verbose:
                flag = "  <-- dupes" if pct >= 5 else ""
                print(f"  {name:28s} {len(raw):>10,} -> {len(clean):>10,}  (-{pct:>4.1f}%){flag}")

    # _raw_reads.__exit__ reloads views; curated files now take precedence
    return pd.DataFrame(rows)


def summary(tables: "list[str] | None" = None) -> pd.DataFrame:
    """Dry-run: report duplication per table without writing curated files."""
    names = tables if tables is not None else list(q.CATALOG)
    rows = []
    with _raw_reads():
        loaded = {}
        for name in names:
            try:
                df = _load_raw(name)
            except Exception:
                continue
            if not df.empty:
                loaded[name] = df
    for name, raw in loaded.items():
        clean = dedup(name, raw)
        removed = len(raw) - len(clean)
        rows.append({
            "table": name,
            "raw_rows": len(raw),
            "curated_rows": len(clean),
            "removed": removed,
            "pct_removed": round(100 * removed / len(raw), 1) if len(raw) else 0.0,
            "keyed": name in KEYS or name in _BATCH_KEYS,
        })
    df = pd.DataFrame(rows)
    return df.sort_values("pct_removed", ascending=False).reset_index(drop=True) if not df.empty else df


def main() -> int:
    ap = argparse.ArgumentParser(description="Compact raw tables into deduplicated curated snapshots.")
    ap.add_argument("--table", help="compact a single table")
    ap.add_argument("--summary", action="store_true", help="report duplication, write nothing")
    ap.add_argument("--check", action="store_true", help="exit 1 if any table has >5%% duplication")
    args = ap.parse_args()

    if args.summary or args.check:
        df = summary([args.table] if args.table else None)
        if df.empty:
            print("No tables with raw data found.")
            return 0
        print(df.to_string(index=False))
        if args.check:
            bad = df[df["pct_removed"] > 5.0]
            if not bad.empty:
                print(f"\n{len(bad)} table(s) exceed 5% duplication. Run `python curated.py` to compact.")
                return 1
        return 0

    if args.table:
        path = compact(args.table)
        print(f"Wrote {path}" if path else f"No raw data for '{args.table}'.")
        return 0

    print("Compacting all tables with raw data...\n")
    df = compact_all()
    if df.empty:
        print("No tables with raw data found.")
        return 0
    total_removed = int(df["removed"].sum())
    total_raw = int(df["raw_rows"].sum())
    print(f"\nDone. {len(df)} tables compacted, {total_removed:,} duplicate rows removed "
          f"({100*total_removed/total_raw:.1f}% of {total_raw:,}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
