"""Daily non-borrowing cash flows from the Daily Treasury Statement, and the Fed business-day calendar.

Net flow = deposits minus withdrawals of the operating cash accounts, leaving out new borrowing and
debt repayment (public debt cash issues/redemptions), moves between Treasury's own accounts
(transfers, short-term investments) and the statement's own subtotal lines. The definition holds
across the statement's format changes (2012, 2021, 2022, 2023) because it never names an item.
"""
from __future__ import annotations

import duckdb
import pandas as pd
from pandas.tseries.holiday import USFederalHolidayCalendar

ACCOUNTS = ("Federal Reserve Account", "Treasury General Account (TGA)", "Tax and Loan Note Accounts")
EXCLUDE = "total|transfer|public debt"
FIXED_DATE_HOLIDAYS = [(1, 1), (6, 19), (7, 4), (11, 11), (12, 25)]


def load_daily(storage: str) -> pd.DataFrame:
    """One row per statement day: deposits, withdrawals and net, in $ billions."""
    con = duckdb.connect()
    con.execute("SET memory_limit='3GB'; SET threads=4")
    src = f"read_parquet('{storage}/curated/treasury_dts_operating_cash/**/*.parquet', union_by_name=true)"
    d = con.execute(f"""
        SELECT record_date::DATE AS d,
               sum(CASE WHEN transaction_type = 'Deposits' THEN transaction_today_amt ELSE 0 END) / 1000.0 AS dep,
               sum(CASE WHEN transaction_type = 'Withdrawals' THEN transaction_today_amt ELSE 0 END) / 1000.0 AS wd
        FROM (SELECT DISTINCT record_date, account_type, transaction_type, transaction_catg,
                              src_line_nbr, transaction_today_amt FROM {src})
        WHERE account_type IN {ACCOUNTS} AND transaction_catg IS NOT NULL
          AND NOT regexp_matches(lower(transaction_catg), '{EXCLUDE}')
        GROUP BY 1 ORDER BY 1""").df()
    d["d"] = pd.to_datetime(d.d)
    d["net"] = d.dep - d.wd
    return d


def business_days(start, end) -> pd.DatetimeIndex:
    """Days the Fed settles payments: weekdays less federal holidays. A holiday whose date is a
    Saturday is NOT moved to Friday (the statement is published that Friday); one whose date is a
    Friday is still a holiday."""
    h = USFederalHolidayCalendar().holidays(pd.Timestamp(start) - pd.Timedelta(days=10),
                                            pd.Timestamp(end) + pd.Timedelta(days=10))
    sat = h + pd.Timedelta(days=1)
    stand_in = (h.dayofweek == 4) & pd.Index(list(zip(sat.month, sat.day))).isin(FIXED_DATE_HOLIDAYS)
    h = h[~stand_in]
    return pd.bdate_range(start, end, freq="C", holidays=h)
