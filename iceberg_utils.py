"""Shared Iceberg table maintenance helpers.

Root-level utility, same tier as storage_utils.py / logging_utils.py.
"""

import datetime
import logging


# Keep one night of snapshots (enough to roll back the last run). Not 30: pyiceberg 0.11.1
# deep-copies the whole table metadata, every snapshot included, dozens of times per staged
# overwrite, so each write slows in step with the snapshot count. fund_holdings gains ~400
# snapshots a night; at 7,537 one fund's overwrite took 26 s (0.37 s with 50), and
# nport_series_holdings / schwab_holdings hit their timeouts every night from 2026-11-21.
# Nothing reads old snapshots: history comes from globbing the data files, which expiry keeps.
RETAIN_DAYS = 1


def expire_old_snapshots(table, retain_days: int = RETAIN_DAYS, log: logging.Logger | None = None) -> int:
    """Expire snapshots older than retain_days, always keeping the current snapshot.

    This trims the logical snapshot history recorded in the table's metadata.json
    (bounds read overhead and the length of the snapshot log). pyiceberg's Python
    client (0.11.1) does not delete the now-orphaned manifest/data files from disk
    on expiry -- there is no GC/remove-orphan-files support yet -- so this does not
    shrink on-disk file count, only future snapshot-log growth.
    """
    table.refresh()
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=retain_days)
    before = len(list(table.snapshots()))
    table.maintenance.expire_snapshots().older_than(cutoff).commit()
    table.refresh()
    after = len(list(table.snapshots()))
    expired = before - after
    if log and expired:
        log.info(
            "[Iceberg] Expired %d snapshots older than %d days (%d -> %d)",
            expired, retain_days, before, after,
        )
    return expired


# ── N-PORT rows: one stored copy per filing ──────────────────────────────────
# N-PORT holdings are quarterly with a ~60-day public lag, but four pipelines
# fetch them nightly. Each run used to write the same quarter again under that
# night's snapshot_date, and every overwrite leaves its old data file on disk
# (that is where fund_holdings' history lives), so curated kept one full copy
# per night: on 2026-12-18, 12.6M of fund_holdings' 34.7M curated rows were 221
# fund-quarters stored 5,820 times. Now an N-PORT row is dated by the quarter it
# reports (as uso_10q_holdings already does), and a fund whose filing is already
# the live one is not written again. curated.py dates older copies the same way.
NPORT_SOURCE_PREFIX = "edgar_nport:"


def _nport_mask(df):
    return (df["source"].astype(str).str.startswith(NPORT_SOURCE_PREFIX)
            & df["reporting_period_end"].notna())


def _filing_fingerprint(rows) -> tuple:
    """What identifies one fund's filing: source, period, row count and the
    sorted values and share counts. A refiled (amended) report changes some."""
    import numpy as np
    import pandas as pd

    def sorted_floats(col):
        return tuple(np.sort(pd.to_numeric(rows[col], errors="coerce").to_numpy(dtype=float)).tolist())

    return (
        tuple(sorted(rows["source"].astype(str).unique())),
        tuple(sorted(str(pd.Timestamp(d).date()) for d in rows["reporting_period_end"].dropna().unique())),
        len(rows),
        sorted_floats("market_value_usd"),
        sorted_floats("shares_held"),
    )


def _same_fingerprint(a: tuple, b: tuple) -> bool:
    import numpy as np
    if a[:3] != b[:3]:
        return False
    return all(np.array_equal(np.array(x), np.array(y), equal_nan=True) for x, y in zip(a[3:], b[3:]))


def prepare_nport_rows(table, df, log: logging.Logger | None = None):
    """Date N-PORT rows by reporting period, then drop every N-PORT fund whose
    live rows in `table` already hold the same filing.

    Returns (rows still to write, number of rows skipped as already stored).
    Rows from other sources pass through untouched. If the live rows cannot be
    read, nothing is skipped: the old behaviour (write it again) is safe.
    """
    import pandas as pd

    if df.empty or not {"source", "reporting_period_end", "snapshot_date"} <= set(df.columns):
        return df, 0
    df = df.copy()
    nport = _nport_mask(df)
    if not nport.any():
        return df, 0
    df.loc[nport, "snapshot_date"] = df.loc[nport, "reporting_period_end"]

    tickers = sorted(df.loc[nport, "fund_ticker"].astype(str).unique())
    try:
        from pyiceberg.expressions import In
        live = table.scan(
            row_filter=In("fund_ticker", tickers),
            selected_fields=("fund_ticker", "source", "reporting_period_end",
                             "market_value_usd", "shares_held"),
        ).to_pandas()
    except Exception as e:
        if log:
            log.warning("[Iceberg] Could not read live N-PORT rows, writing all funds: %s", e)
        return df, 0

    unchanged = []
    for t in tickers:
        stored = live[live["fund_ticker"] == t]
        if stored.empty:
            continue
        new = df[nport & (df["fund_ticker"] == t)]
        if _same_fingerprint(_filing_fingerprint(new), _filing_fingerprint(stored)):
            unchanged.append(t)
    if not unchanged:
        return df, 0
    skip = nport & df["fund_ticker"].isin(unchanged)
    if log:
        log.info("[Iceberg] %d N-PORT funds already hold this filing, not rewritten (%d rows): %s",
                 len(unchanged), int(skip.sum()), ", ".join(unchanged))
    return df[~skip], int(skip.sum())
