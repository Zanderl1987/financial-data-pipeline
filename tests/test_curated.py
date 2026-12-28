"""
test_curated.py — deduplication correctness for the curated layer.

Pure-logic tests on synthetic DataFrames (no disk data required), plus a
data-guarded integrity check that curated reads carry no duplicate keys.
"""

import os
import sys

import pandas as pd
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import curated
import query as q


class TestKeyedDedup:
    def test_keeps_latest_fetched_per_key(self):
        # prices key = [symbol, date]; two fetches of the same bar, newer wins
        df = pd.DataFrame({
            "symbol": ["AAPL", "AAPL", "MSFT"],
            "date":   ["2024-01-02", "2024-01-02", "2024-01-02"],
            "close":  [100.0, 101.5, 50.0],      # 101.5 is the corrected value
            "fetched_at": ["2024-01-02T00:00Z", "2024-01-03T00:00Z", "2024-01-02T00:00Z"],
        })
        out = curated.dedup("prices", df)
        assert len(out) == 2
        aapl = out[out["symbol"] == "AAPL"].iloc[0]
        assert aapl["close"] == 101.5  # kept the later-fetched correction

    def test_blank_fetched_at_loses_to_a_dated_row(self):
        # pandas sorts NaN last, so keep='last' used to keep the row with NO
        # fetched_at over a dated one: treasury_dts_operating_cash curated kept
        # 10,000 blank rows from one bad file (found 2026-12-15).
        df = pd.DataFrame({
            "symbol": ["AAPL", "AAPL", "AAPL", "MSFT"],
            "date":   ["2024-01-02"] * 4,
            "close":  [100.0, 101.5, None, 50.0],
            "fetched_at": ["2024-01-02T00:00Z", "2024-01-03T00:00Z", None, None],
        })
        out = curated.dedup("prices", df)
        got = dict(zip(out["symbol"], out["close"]))
        assert got["AAPL"] == 101.5
        assert got["MSFT"] == 50.0  # a key with only blank fetches still keeps a row

    def test_blank_secondary_recency_column_counts_as_oldest(self):
        # Same fetch, one copy without a filing date: the dated copy wins.
        df = pd.DataFrame({
            "symbol": ["AAPL", "AAPL"],
            "date":   ["2024-01-02"] * 2,
            "close":  [101.5, 100.0],
            "filed":  ["2024-02-01", None],
            "fetched_at": ["2024-01-03T00:00Z"] * 2,
        })
        assert curated.dedup("prices", df)["close"].tolist() == [101.5]

    def test_amended_call_report_replaces_the_original(self):
        # Banks amend call reports; FDIC serves the amended figures. Full-row
        # dedup kept both versions, so 484 bank-quarters were counted twice
        # (found 2026-12-16; e.g. 10004_20260331 net income 239 -> -110).
        df = pd.DataFrame({
            "cert": [10004, 10004, 10168],
            "repdte": ["20260331", "20260331", "20241231"],
            "id": ["10004_20260331", "10004_20260331", "10168_20241231"],
            "netinc": [239.0, -110.0, 3669.0],
            "fetched_at": ["2026-08-25T08:15:07", "2026-12-16T09:08:32", "2026-12-16T09:08:32"],
        })
        out = curated.dedup("fdic_financials", df)
        assert len(out) == 2
        assert dict(zip(out["id"], out["netinc"])) == {"10004_20260331": -110.0, "10168_20241231": 3669.0}

    def test_refetched_universe_bar_replaces_the_old_one(self):
        # One bar per symbol per day. Unkeyed, a re-fetch with a revised close
        # (or adj_close after a dividend) would keep both rows.
        df = pd.DataFrame({
            "symbol": ["AAPL", "AAPL", "MSFT"],
            "date": ["2026-12-14"] * 3,
            "close": [100.0, 100.5, 50.0],
            "adj_close": [99.0, 99.6, 50.0],
            "fetched_at": ["2026-12-14T22:00:00", "2026-12-15T22:00:00", "2026-12-14T22:00:00"],
        })
        out = curated.dedup("yfinance_universe_prices", df)
        assert len(out) == 2
        assert out.loc[out["symbol"] == "AAPL", "close"].tolist() == [100.5]

    def test_no_duplicate_keys_remain(self):
        df = pd.DataFrame({
            "symbol": ["A"] * 5,
            "date":   ["2024-01-02"] * 5,
            "close":  [1, 2, 3, 4, 5],
            "fetched_at": pd.date_range("2024-01-02", periods=5, freq="D").astype(str),
        })
        out = curated.dedup("prices", df)
        assert len(out) == 1
        assert out.iloc[0]["close"] == 5


class TestSchwabOptionsSnapshotDate:
    """
    Schwab serves no options history, so schwab_options' entire history exists
    only because the daily job appends one snapshot per session. snapshot_date
    is the column that makes each session a distinct fact; drop it from the key
    and every day ever captured collapses into one row per contract.

    Added 2026-08-11 together with the column. Before that this table had no
    KEYS entry and the full-row fallback happened to preserve history because
    days_to_expiration and the quote fields move daily -- an accident, not a
    guarantee, and one the _compact_large_table() path (which this table's
    ~93k rows/day will require) does not support at all.
    """

    def _chain(self, snapshot_dates, bid=1.0):
        n = len(snapshot_dates)
        return pd.DataFrame({
            "symbol":          ["AAPL"] * n,
            "expiration_date": ["2026-09-18"] * n,
            "strike":          [200.0] * n,
            "put_call":        ["CALL"] * n,
            "snapshot_date":   list(snapshot_dates),
            "bid":             [bid] * n,
            "fetched_at":      [f"{d}T13:00:00" for d in snapshot_dates],
        })

    def test_separate_sessions_are_kept(self):
        # Identical quote on three days -- without snapshot_date in the key these
        # would collapse to one row and two sessions of history would vanish.
        out = curated.dedup("schwab_options", self._chain(
            ["2026-08-05", "2026-08-06", "2026-08-07"]
        ))
        assert len(out) == 3
        assert sorted(out["snapshot_date"]) == ["2026-08-05", "2026-08-06", "2026-08-07"]

    def test_intraday_refetch_collapses_to_the_latest(self):
        # A 429 retry re-fetches the same contract the same session. That is one
        # fact, not two, and the newest fetch wins.
        df = self._chain(["2026-08-05", "2026-08-05"])
        df.loc[0, "bid"] = 1.0
        df.loc[1, "bid"] = 1.25
        df.loc[0, "fetched_at"] = "2026-08-05T13:00:00"
        df.loc[1, "fetched_at"] = "2026-08-05T13:04:00"
        out = curated.dedup("schwab_options", df)
        assert len(out) == 1
        assert out.iloc[0]["bid"] == 1.25

    def test_snapshot_date_is_backfilled_from_fetched_at(self):
        # Raw parquet written before the column existed is never rewritten, so
        # dedup has to derive it -- otherwise the key is incomplete and the whole
        # table silently reverts to the full-row fallback on every rebuild.
        df = self._chain(["2026-08-05", "2026-08-06"]).drop(columns=["snapshot_date"])
        out = curated.dedup("schwab_options", df)
        assert len(out) == 2
        assert sorted(out["snapshot_date"]) == ["2026-08-05", "2026-08-06"]

    def test_key_is_used_not_the_full_row_fallback(self):
        df = self._chain(["2026-08-05"]).assign(contract_symbol="AAPL  260918C00200000")
        assert curated._dedup_subset("schwab_options", df) == curated.KEYS["schwab_options"]

    def test_adjusted_contract_at_same_strike_is_kept(self):
        # FDX and FDX1 (post-spinoff adjusted contract) share symbol/expiration/
        # strike/put_call in the same snapshot; only contract_symbol tells them
        # apart. Before 2026-10-01 one of the pair was dropped arbitrarily.
        df = self._chain(["2026-10-01", "2026-10-01"])
        df["contract_symbol"] = ["FDX   261016C00195000", "FDX1  261016C00195000"]
        assert len(curated.dedup("schwab_options", df)) == 2

    def test_rows_without_contract_symbol_dedup_as_before(self):
        # Raw files written before the column existed: the key stays complete
        # (column backfilled as NULL), so this is a keyed dedup, not full-row.
        df = self._chain(["2026-08-05", "2026-08-05"])
        df.loc[1, "bid"] = 1.25
        df.loc[1, "fetched_at"] = "2026-08-05T13:04:00"
        out = curated.dedup("schwab_options", df)
        assert len(out) == 1
        assert out.iloc[0]["bid"] == 1.25

    def test_large_table_path_mixes_old_and_new_raw_files(self, tmp_path, monkeypatch):
        # The DuckDB path (schwab_options joined _LARGE_TABLES 2026-10-01) must
        # backfill snapshot_date for pre-08-11 files, read contract_symbol as NULL
        # for pre-10-01 files, and keep adjusted contracts apart in new ones.
        raw = tmp_path / "raw"
        raw.mkdir()
        old = self._chain(["2026-08-05"]).drop(columns=["snapshot_date"])
        old.to_parquet(raw / "schwab_options_incremental_20260805.parquet")
        new = self._chain(["2026-10-01", "2026-10-01"])
        new["contract_symbol"] = ["FDX   261016C00195000", "FDX1  261016C00195000"]
        new.to_parquet(raw / "schwab_options_incremental_20261001.parquet")
        monkeypatch.setitem(q.CATALOG, "schwab_options",
                            str(raw / "*.parquet").replace("\\", "/"))
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))

        out_path, raw_rows, curated_rows = curated._compact_large_table("schwab_options")
        out = pd.read_parquet(out_path)
        assert (raw_rows, curated_rows) == (3, 3)
        assert sorted(out["snapshot_date"]) == ["2026-08-05", "2026-10-01", "2026-10-01"]

    def test_one_day_at_a_time_matches_the_single_pass(self, tmp_path, monkeypatch):
        # schwab_options outgrew one window over the whole table (2026-12-26).
        raw = tmp_path / "raw"
        raw.mkdir()
        for i, day in enumerate(["2026-10-01", "2026-10-02", "2026-10-02"]):
            df = self._chain([day]).assign(contract_symbol="AAPL  X", bid=float(i),
                                           fetched_at=f"{day}T1{i}:00:00")
            df.to_parquet(raw / f"schwab_options_incremental_{i}.parquet")
        monkeypatch.setitem(q.CATALOG, "schwab_options",
                            str(raw / "*.parquet").replace("\\", "/"))
        monkeypatch.setattr(curated, "_DUCKDB_TEMP_DIR", str(tmp_path / "spill"))
        got = {}
        for mode in ("sliced", "single"):
            if mode == "single":
                monkeypatch.setattr(curated, "_DEDUP_ONE_AT_A_TIME", {})
            monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / mode))
            out_path, raw_rows, curated_rows = curated._compact_large_table("schwab_options")
            assert (raw_rows, curated_rows) == (3, 2)
            out = pd.read_parquet(out_path)
            got[mode] = out[sorted(out.columns)].sort_values("snapshot_date").reset_index(drop=True)
        assert got["sliced"]["bid"].tolist() == [0.0, 2.0]  # the newest fetch of each day
        pd.testing.assert_frame_equal(got["sliced"], got["single"])
        assert not list((tmp_path / "spill").glob("schwab_options_*"))  # parts are cleaned up

    def test_sliced_tables_slice_on_a_key_column(self):
        # Otherwise two copies of one row could sit in different slices and both survive.
        for table, col in curated._DEDUP_ONE_AT_A_TIME.items():
            assert table in curated._LARGE_TABLES and col in curated.KEYS[table]
            assert table not in curated._BATCH_KEYS and table not in curated._TWO_PASS_TABLES


class TestCompactionSafety:
    """A compaction cut off part-way (PC shut down, process killed, out of
    memory) must leave the previous curated snapshot readable, and the DuckDB
    path must run under a memory cap. On 2026-12-15 an uncapped prices
    compaction committed 52 GB on a 31 GB machine and froze the desktop."""

    def _raw_prices(self, tmp_path, monkeypatch):
        raw = tmp_path / "raw"
        raw.mkdir()
        pd.DataFrame({
            "symbol": ["AAPL", "AAPL"], "date": ["2026-12-14", "2026-12-14"],
            "open": [1.0, 1.0], "high": [1.0, 1.0], "low": [1.0, 1.0],
            "close": [1.0, 2.0], "volume": [10, 10],
            "fetched_at": ["2026-12-14T01:00:00", "2026-12-14T02:00:00"],
        }).to_parquet(raw / "prices_incremental_20261214.parquet")
        monkeypatch.setitem(q.CATALOG, "prices", str(raw / "*.parquet").replace("\\", "/"))
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))
        monkeypatch.setattr(curated, "_backadjust_sql", lambda table, inner, con: None)

    def _existing_snapshot(self, table):
        path = curated._curated_path(table)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pd.DataFrame({"marker": ["previous"]}).to_parquet(path)
        return path

    def test_failed_large_table_write_keeps_previous_snapshot(self, tmp_path, monkeypatch):
        self._raw_prices(tmp_path, monkeypatch)
        path = self._existing_snapshot("prices")
        # error() throws while COPY is streaming rows, after the target is opened.
        monkeypatch.setattr(curated, "_backadjust_sql",
                            lambda table, inner, con: f"SELECT *, error('boom') AS x FROM ({inner})")
        with pytest.raises(Exception, match="boom"):
            curated._compact_large_table("prices")
        assert pd.read_parquet(path)["marker"].tolist() == ["previous"]
        assert os.listdir(os.path.dirname(path)) == ["prices.parquet"]

    def test_failed_pandas_write_keeps_previous_snapshot(self, tmp_path, monkeypatch):
        raw = tmp_path / "raw"
        raw.mkdir()
        pd.DataFrame({"headline": ["x"], "url": ["u"], "fetched_at": ["t"]}).to_parquet(
            raw / "finnhub_news_20261214.parquet")
        monkeypatch.setitem(q.CATALOG, "finnhub_news", str(raw / "*.parquet").replace("\\", "/"))
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))
        path = self._existing_snapshot("finnhub_news")

        def half_write(self, target, *args, **kwargs):
            with open(target, "wb") as fh:
                fh.write(b"PAR1 truncated")
            raise OSError("killed mid-write")

        monkeypatch.setattr(pd.DataFrame, "to_parquet", half_write)
        with pytest.raises(OSError):
            curated.compact("finnhub_news")
        curated.compact_all(tables=["finnhub_news"], verbose=False)  # reports, keeps going
        monkeypatch.undo()
        assert pd.read_parquet(path)["marker"].tolist() == ["previous"]
        assert os.listdir(os.path.dirname(path)) == ["finnhub_news.parquet"]

    def test_one_table_failing_does_not_stop_the_rest(self, tmp_path, monkeypatch, capsys):
        # 2026-12-10: fund_holdings ran out of memory in dedup() and the
        # exception ended compact_all, so every later table stayed stale.
        raw = tmp_path / "raw"
        raw.mkdir()
        pd.DataFrame({"headline": ["x"], "url": ["u"], "fetched_at": ["t"]}).to_parquet(
            raw / "finnhub_news_20261214.parquet")
        pd.DataFrame({"series_id": ["DGS10"], "date": ["2026-12-14"], "value": [4.1],
                      "fetched_at": ["t"]}).to_parquet(raw / "macro_20261214.parquet")
        monkeypatch.setitem(q.CATALOG, "finnhub_news", (raw / "finnhub_*.parquet").as_posix())
        monkeypatch.setitem(q.CATALOG, "macro", (raw / "macro_*.parquet").as_posix())
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))
        real_dedup = curated.dedup

        def dedup(table, df):
            if table == "finnhub_news":
                raise MemoryError("Unable to allocate 1.62 GiB")
            return real_dedup(table, df)

        monkeypatch.setattr(curated, "dedup", dedup)
        out = curated.compact_all(tables=["finnhub_news", "macro"])
        assert out["table"].tolist() == ["macro"]
        assert os.path.exists(curated._curated_path("macro"))
        assert "finnhub_news" in capsys.readouterr().out

    @pytest.mark.parametrize("two_pass", [False, True])
    def test_large_table_keeps_latest_per_key_with_null_keys_and_times(self, tmp_path, monkeypatch, two_pass):
        # The two-pass dedup must match the single ROW_NUMBER: newest
        # fetched_at wins, a NULL key value is its own group, and a key whose
        # rows have no fetched_at still yields one row.
        self._raw_prices(tmp_path, monkeypatch)
        monkeypatch.setattr(curated, "_TWO_PASS_TABLES", {"prices"} if two_pass else set())
        raw = tmp_path / "raw"
        pd.DataFrame({
            "symbol": ["MSFT", "MSFT", None, None, "IBM", "IBM"],
            "date": ["2026-12-14"] * 6,
            "open": [1.0] * 6, "high": [1.0] * 6, "low": [1.0] * 6,
            "close": [5.0, 6.0, 7.0, 8.0, 9.0, 9.5], "volume": [10] * 6,
            "fetched_at": ["2026-12-14T01:00:00", "2026-12-14T03:00:00",
                           "2026-12-14T05:00:00", "2026-12-14T04:00:00", None, None],
        }).to_parquet(raw / "prices_incremental_20261215.parquet")
        out_path, raw_rows, curated_rows = curated._compact_large_table("prices")
        out = pd.read_parquet(out_path)
        assert (raw_rows, curated_rows) == (8, 4)
        got = {(s if isinstance(s, str) else None): c for s, c in zip(out["symbol"], out["close"])}
        assert got["AAPL"] == 2.0 and got["MSFT"] == 6.0 and got[None] == 7.0
        assert got["IBM"] in (9.0, 9.5)

    @pytest.mark.parametrize("two_pass", [False, True])
    def test_large_table_blank_fetched_at_loses_to_a_dated_row(self, tmp_path, monkeypatch, two_pass):
        # A row without fetched_at is the OLDEST version, whatever DuckDB's
        # default_null_order says.
        self._raw_prices(tmp_path, monkeypatch)
        monkeypatch.setattr(curated, "_TWO_PASS_TABLES", {"prices"} if two_pass else set())
        real_connect = curated._duckdb_connect

        def nulls_first(*args):
            con = real_connect(*args)
            con.execute("SET default_null_order = 'nulls_first'")
            return con

        monkeypatch.setattr(curated, "_duckdb_connect", nulls_first)
        pd.DataFrame({
            "symbol": ["MSFT", "MSFT"], "date": ["2026-12-14"] * 2,
            "open": [1.0] * 2, "high": [1.0] * 2, "low": [1.0] * 2,
            "close": [6.0, None], "volume": [10] * 2,
            "fetched_at": ["2026-12-14T03:00:00", None],
        }).to_parquet(tmp_path / "raw" / "prices_incremental_20261215.parquet")
        out = pd.read_parquet(curated._compact_large_table("prices")[0])
        assert out.loc[out["symbol"] == "MSFT", "close"].tolist() == [6.0]

    def test_large_table_runs_under_memory_cap(self, tmp_path, monkeypatch):
        self._raw_prices(tmp_path, monkeypatch)
        seen = []
        real_connect = curated._duckdb_connect

        def spy(*args):
            con = real_connect(*args)
            seen.append(con.execute("SELECT current_setting('memory_limit')").fetchone()[0])
            return con

        monkeypatch.setattr(curated, "_duckdb_connect", spy)
        out_path, raw_rows, curated_rows = curated._compact_large_table("prices")
        assert (raw_rows, curated_rows) == (2, 1)
        assert pd.read_parquet(out_path)["close"].tolist() == [2.0]
        assert len(seen) == 1
        # DuckDB reports the cap in its own units (e.g. "11.1 GiB"); default is 80% of RAM.
        value, unit = seen[0].split()
        gib = float(value) * {"KiB": 2**-20, "MiB": 2**-10, "GiB": 1, "TiB": 1024}[unit]
        assert gib <= 8
        for table, limit in curated._DUCKDB_MEMORY_BY_TABLE.items():
            assert int(limit.removesuffix("GB")) <= 12, table

    def test_skipped_table_is_never_compacted(self, tmp_path, monkeypatch, capsys):
        # cfpb_complaints filled the disk with spill every night until
        # 2026-12-16; a skipped table must not even start, and must say so.
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))
        monkeypatch.setitem(curated._COMPACTION_SKIPPED, "cfpb_complaints", "skipped: test")
        path = self._existing_snapshot("cfpb_complaints")
        monkeypatch.setattr(curated, "_compact_large_table",
                            lambda table: pytest.fail("compaction started on a skipped table"))
        out = curated.compact_all(tables=["cfpb_complaints"], verbose=True)
        assert out.empty
        assert curated.compact("cfpb_complaints") is None
        assert "skipped" in capsys.readouterr().out
        assert pd.read_parquet(path)["marker"].tolist() == ["previous"]


class TestFullRowFallback:
    def test_unkeyed_table_drops_exact_duplicates(self):
        # 'finnhub_news' is not in KEYS -> full-row dedup
        df = pd.DataFrame({
            "headline": ["x", "x", "y"],
            "url":      ["u1", "u1", "u2"],
            "fetched_at": ["t1", "t2", "t1"],   # bookkeeping ignored in comparison
        })
        out = curated.dedup("finnhub_news", df)
        assert len(out) == 2  # the two identical x/u1 rows collapse

    def test_partial_key_falls_back_to_full_row(self):
        # gas_retail key needs duoarea/product/price_type; omit them entirely.
        # A too-coarse partial key (date only) would wrongly merge distinct rows,
        # so the safe behaviour is full-row dedup => all 3 distinct rows survive.
        df = pd.DataFrame({
            "date": ["2024-01-02"] * 3,
            "price_usd_gallon": [3.10, 3.45, 3.90],
            "fetched_at": ["t1", "t1", "t1"],
        })
        out = curated.dedup("gas_retail", df)
        assert len(out) == 3


class TestDedupSubset:
    def test_full_key_used_when_all_present(self):
        df = pd.DataFrame({"symbol": ["A"], "date": ["2024-01-02"], "close": [1.0]})
        assert curated._dedup_subset("prices", df) == ["symbol", "date"]

    def test_bookkeeping_excluded_in_fallback(self):
        df = pd.DataFrame({"a": [1], "b": [2], "fetched_at": ["t"], "year": [2024], "month": [1]})
        subset = curated._dedup_subset("finnhub_news", df)
        assert "fetched_at" not in subset and "year" not in subset and "month" not in subset
        assert set(subset) == {"a", "b"}

    def test_empty_frame_returns_unchanged(self):
        assert curated.dedup("prices", pd.DataFrame()).empty


class TestIdempotentOutput:
    def test_dedup_is_idempotent(self):
        df = pd.DataFrame({
            "symbol": ["A", "A", "B"],
            "date":   ["2024-01-02", "2024-01-02", "2024-01-02"],
            "close":  [1.0, 2.0, 3.0],
            "fetched_at": ["t1", "t2", "t1"],
        })
        once = curated.dedup("prices", df)
        twice = curated.dedup("prices", once)
        pd.testing.assert_frame_equal(once.reset_index(drop=True), twice.reset_index(drop=True))


class TestBatchDedup:
    """fund_holdings keeps the newest fetch of each (fund, date, source) WHOLE.
    Positions can't be keyed: N-PORT leaves par_value empty, look-through sheets
    carry no maturity/coupon, and a fund can hold the same name in two lots."""

    def _df(self):
        return pd.DataFrame({
            "fund_ticker":   ["BND"] * 5 + ["AOA"] * 2,
            "snapshot_date": ["2026-11-13"] * 7,
            "source":        ["edgar_nport:BND"] * 5 + ["blackrock:AOA"] * 2,
            # Two Ally bonds: same issuer/maturity/coupon, different CUSIPs.
            "holding_name":  ["Ally", "Ally", "Ally", "Ally", "Apollo", "APPLE", "APPLE"],
            "holding_ticker": [None] * 5 + ["AAPL", "AAPL"],
            "maturity_date": ["2031-11-01"] * 4 + ["2032-03-15", None, None],
            "coupon_pct":    [8.0] * 4 + [6.55, None, None],
            "par_value":     [None] * 7,
            "cusip":         ["36186CBY8", "370425RZ5", "36186CBY8", "370425RZ5", "03770DAE3", None, None],
            "weight_pct":    [0.1, 0.2, 0.1, 0.2, 0.3, 0.0005, 0.0005],
            # BND fetched twice the same day; the AOA rows are two identical
            # look-through lines from ONE fetch.
            "fetched_at":    ["t1", "t1", "t2", "t2", "t2", "t1", "t1"],
        })

    def test_keeps_latest_batch_whole(self):
        out = curated.dedup("fund_holdings", self._df())
        bnd = out[out.fund_ticker == "BND"]
        assert len(bnd) == 3 and set(bnd.fetched_at) == {"t2"}
        assert set(bnd.cusip) == {"36186CBY8", "370425RZ5", "03770DAE3"}

    def test_identical_rows_within_one_fetch_are_kept(self):
        out = curated.dedup("fund_holdings", self._df())
        assert len(out[out.fund_ticker == "AOA"]) == 2

    def test_older_batch_dropped_even_if_it_had_more_rows(self):
        df = self._df()
        df.loc[4, "fetched_at"] = "t1"   # Apollo only in the older fetch
        out = curated.dedup("fund_holdings", df)
        assert "Apollo" not in set(out.holding_name)

    def test_sources_and_dates_are_separate_batches(self):
        df = self._df()
        extra = df.iloc[[0]].assign(source="other:BND", fetched_at="t0")
        older = df.iloc[[0]].assign(snapshot_date="2026-11-12", fetched_at="t0")
        out = curated.dedup("fund_holdings", pd.concat([df, extra, older]))
        assert len(out[out.source == "other:BND"]) == 1
        assert len(out[out.snapshot_date == "2026-11-12"]) == 1

    def test_idempotent(self):
        once = curated.dedup("fund_holdings", self._df())
        twice = curated.dedup("fund_holdings", once)
        pd.testing.assert_frame_equal(once, twice)

    def test_iceberg_rewrite_copy_of_a_fetch_is_dropped(self):
        # An overwrite that matches part of a file makes Iceberg copy the rest
        # into a new file with the same fetched_at (USO, 2026-11-13). The
        # identical AOA lines still both survive: they share one file.
        df = self._df().assign(_source_file="a.parquet")
        copy = df[df.fund_ticker == "BND"].assign(_source_file="b.parquet")
        out = curated.dedup("fund_holdings", pd.concat([df, copy], ignore_index=True))
        assert len(out[out.fund_ticker == "BND"]) == 3
        assert len(out[out.fund_ticker == "AOA"]) == 2
        assert "_source_file" not in out.columns

    def test_load_raw_tags_batch_rows_with_their_file(self, tmp_path, monkeypatch):
        d = tmp_path / "fund_holdings"
        d.mkdir()
        self._df().to_parquet(d / "a.parquet")
        self._df().to_parquet(d / "b.parquet")
        monkeypatch.setitem(curated.q.CATALOG, "fund_holdings",
                            (d / "*.parquet").as_posix())
        raw = curated._load_raw("fund_holdings")
        assert raw["_source_file"].nunique() == 2
        assert len(curated.dedup("fund_holdings", raw)) == 5

    def test_fund_holdings_compacts_on_the_memory_capped_path(self):
        # 34M raw rows through pandas died allocating 1.62 GiB on 2026-12-10.
        assert "fund_holdings" in curated._LARGE_TABLES

    def test_duckdb_path_matches_pandas_rule(self, tmp_path, monkeypatch):
        # _batch_dedup_sql() must keep exactly what _keep_latest_batch() keeps:
        # the newest fetch whole (identical rows too), one file per fetch, NULL
        # batch keys grouped together, rows without fetched_at dropped, and
        # DATE columns written as TIMESTAMP, as the pandas path wrote them.
        d = tmp_path / "raw"
        d.mkdir()
        day = pd.Timestamp("2026-11-13").date()
        df = self._df().assign(snapshot_date=day)
        df.to_parquet(d / "a.parquet", index=False)
        df[df.fund_ticker == "BND"].to_parquet(d / "b.parquet", index=False)   # Iceberg rewrite copy
        pd.DataFrame({
            "fund_ticker": [None, None, None, "XYZ"],
            "snapshot_date": [day] * 4,
            "source": ["s"] * 4,
            "holding_name": ["n1", "n2", "n3", "n4"],
            "fetched_at": ["t1", "t2", "t2", None],
        }).to_parquet(d / "c.parquet", index=False)
        monkeypatch.setitem(curated.q.CATALOG, "fund_holdings", (d / "*.parquet").as_posix())
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))

        expected = curated.dedup("fund_holdings", curated._load_raw("fund_holdings"))
        out_path, raw_rows, curated_rows = curated._compact_large_table("fund_holdings")
        got = pd.read_parquet(out_path)

        assert raw_rows == 7 + 5 + 4 and curated_rows == len(got) == len(expected) == 7
        assert set(got.columns) == set(expected.columns)
        cols = sorted(expected.columns)

        def rows(frame):
            return sorted(map(repr, frame[cols].astype(object).where(frame[cols].notna(), None)
                              .itertuples(index=False)))

        assert rows(got) == rows(expected)
        assert got["snapshot_date"].dtype.kind == expected["snapshot_date"].dtype.kind == "M"



class TestNportCopiesCollapse:
    """Nightly copies of one N-PORT quarter (each stamped with its fetch day
    until 2026-12-19) are one filing: dated by reporting period, the newest
    fetch wins. Issuer feeds keep every day."""

    def _df(self):
        q3, q2 = pd.Timestamp("2026-09-30").date(), pd.Timestamp("2026-06-30").date()
        rows = []
        for day, t, period in [("2026-11-25", "t1", q2), ("2026-12-17", "t2", q3), ("2026-12-18", "t3", q3)]:
            for h, v in [("a", 1.0), ("b", 2.0)]:
                rows.append({"fund_ticker": "VOO", "snapshot_date": pd.Timestamp(day).date(),
                             "source": "edgar_nport:VOO", "reporting_period_end": period,
                             "holding_name": h, "market_value_usd": v, "fetched_at": t})
        for day, t in [("2026-12-17", "t2"), ("2026-12-18", "t3")]:
            rows.append({"fund_ticker": "AGG", "snapshot_date": pd.Timestamp(day).date(),
                         "source": "blackrock:AGG", "reporting_period_end": None,
                         "holding_name": "x", "market_value_usd": 5.0, "fetched_at": t})
        return pd.DataFrame(rows)

    def test_one_copy_per_quarter_newest_fetch(self):
        out = curated.dedup("fund_holdings", self._df())
        voo = out[out.fund_ticker == "VOO"]
        assert len(voo) == 4
        assert sorted(map(str, voo.snapshot_date.unique())) == ["2026-06-30", "2026-09-30"]
        assert set(voo[voo.snapshot_date.astype(str) == "2026-09-30"].fetched_at) == {"t3"}

    def test_issuer_feed_days_are_kept(self):
        out = curated.dedup("fund_holdings", self._df())
        assert len(out[out.fund_ticker == "AGG"]) == 2

    def test_duckdb_path_matches_pandas_rule(self, tmp_path, monkeypatch):
        d = tmp_path / "raw"
        d.mkdir()
        df = self._df()
        for i, (_, part) in enumerate(df.groupby("fetched_at")):
            part.to_parquet(d / f"f{i}.parquet", index=False)
        monkeypatch.setitem(curated.q.CATALOG, "fund_holdings", (d / "*.parquet").as_posix())
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))

        expected = curated.dedup("fund_holdings", curated._load_raw("fund_holdings"))
        out_path, raw_rows, curated_rows = curated._compact_large_table("fund_holdings")
        got = pd.read_parquet(out_path)
        assert raw_rows == 8 and curated_rows == len(expected) == 6
        key = lambda f: sorted(zip(f.fund_ticker, pd.to_datetime(f.snapshot_date).dt.date.astype(str),
                                   f.holding_name, f.fetched_at))
        assert key(got) == key(expected)

@pytest.mark.parametrize("table", ["prices", "macro", "fundamentals_annual", "schwab_intraday"])
def test_curated_views_have_no_duplicate_keys(table):
    """If a curated snapshot exists, its natural key must be unique (NULL-safe)."""
    key = curated.KEYS.get(table)
    if not key or q.load(table, limit=1).empty:
        pytest.skip(f"{table}: no data or no key")
    cols = q.schema(table)["column_name"].tolist()
    if not all(c in cols for c in key):
        pytest.skip(f"{table}: key columns absent")
    keycsv = ",".join(key)
    dups = q.sql(
        f"SELECT COUNT(*) c FROM (SELECT {keycsv}, COUNT(*) n "
        f"FROM {table} GROUP BY {keycsv} HAVING COUNT(*) > 1)"
    ).iloc[0, 0]
    assert dups == 0, f"{table} has {dups} duplicated keys after curation"


class TestPeriodEndNormalization:
    """period_end is a natural-key column stored inconsistently across snapshots
    (some write bare '2017-09-30', others timestamp '2017-09-30 00:00:00'), which
    used to create phantom duplicates that made downstream drop_duplicates/ASOF
    joins order-sensitive. curated must normalize to date-only before dedup."""

    def _frame(self):
        # same fact (cik/metric/period_end/form/unit) fetched in two snapshots
        return pd.DataFrame({
            "cik":           ["123", "123", "123", "123"],
            "metric":        ["revenue"] * 4,
            "period_end":    ["2017-09-30", "2017-09-30 00:00:00",
                              "2018-09-29", "2018-09-29 00:00:00"],
            "fiscal_period": ["FY"] * 4,
            "form":          ["10-K"] * 4,
            "unit":          ["USD"] * 4,
            "value":         [100.0, 101.5, 200.0, 202.0],  # later fetch is correction
            "fetched_at":    ["2026-06-15T00:00:00", "2026-08-04T00:00:00",
                              "2026-06-15T00:00:00", "2026-08-04T00:00:00"],
        })

    def test_normalizes_period_end_format_before_dedup(self):
        out = curated.dedup("fundamentals_annual", self._frame())
        # both format variants of the same date must collapse to ONE fact
        assert len(out) == 2
        assert sorted(out["value"].tolist()) == [101.5, 202.0]  # newest fetch wins

    def test_output_period_end_is_date_only(self):
        out = curated.dedup("fundamentals_annual", self._frame())
        assert not out["period_end"].astype(str).str.contains(" ").any()

    def test_non_fundamentals_table_untouched(self):
        # prices' natural key has no period_end — normalization is a no-op
        df = pd.DataFrame({
            "symbol": ["AAPL"], "date": ["2024-01-02"], "close": [1.0],
            "fetched_at": ["t"],
        })
        out = curated.dedup("prices", df)
        assert out.iloc[0]["close"] == 1.0


# -- zero-bar filter (added 2026-08-29, SCOPE NARROWED 2026-08-30) ------------

class TestImpossiblePeriods:
    """A filing cannot report a period that has not ended. Found 2026-10-26:
    2015 10-Qs reporting periods ending 2201-06-30 / 2215-09-30 (XBRL typos)."""

    def _frame(self, period_end, filed):
        n = len(period_end)
        return pd.DataFrame({
            "cik": [str(i) for i in range(n)], "metric": ["revenue"] * n,
            "period_end": period_end, "filed": filed, "fiscal_period": ["Q2"] * n,
            "form": ["10-Q"] * n, "unit": ["USD"] * n, "value": [1.0] * n,
            "fetched_at": ["2026-08-06T00:00:00"] * n,
        })

    def test_drops_period_ending_after_filing(self):
        df = self._frame(["2015-06-30", "2201-06-30", "2011-09-30"],
                         ["2015-08-10", "2015-08-10", "2011-09-12"])
        out = curated.dedup("fundamentals_quarterly", df)
        assert out["period_end"].tolist() == ["2015-06-30"]

    def test_period_ending_on_the_filing_date_is_kept(self):
        df = self._frame(["2020-03-31 00:00:00"], ["2020-03-31"])
        assert len(curated.dedup("fundamentals_annual", df)) == 1

    def test_unparseable_or_missing_filed_is_kept(self):
        df = self._frame(["2201-06-30", "2201-06-30"], [None, "not a date"])
        assert len(curated.dedup("fundamentals_quarterly", df)) == 2

    def test_frames_without_filed_are_untouched(self):
        df = self._frame(["2201-06-30"], ["x"]).drop(columns="filed")
        assert len(curated.dedup("fundamentals_quarterly", df)) == 1

    def test_only_fundamentals_tables(self):
        df = self._frame(["2201-06-30"], ["2015-08-10"])
        assert len(curated._drop_out_of_order_dates("macro", df)) == 1

    def test_duckdb_path_matches_pandas_path(self, tmp_path, monkeypatch):
        # fundamentals_* compact through DuckDB (too big for pandas); the SQL
        # twins of _normalize_period_end and _drop_out_of_order_dates must give
        # the same rows as dedup().
        assert "fundamentals_quarterly" in curated._LARGE_TABLES
        raw = tmp_path / "raw"
        raw.mkdir()
        old = pd.DataFrame({
            "cik": ["1", "2", "3", "4"], "metric": ["revenue"] * 4,
            "period_end": ["2015-06-30", "2201-06-30 00:00:00", "2201-06-30", "2020-03-31"],
            "filed": ["2015-08-10", "2015-08-10", None, "2020-05-01"],
            "fiscal_period": ["Q2"] * 4, "form": ["10-Q"] * 4, "unit": ["USD"] * 4,
            "value": [1.0, 2.0, 3.0, 4.0], "fetched_at": ["2026-08-06T00:00:00"] * 4,
        })
        old.to_parquet(raw / "fundamentals_quarterly_20260806.parquet")
        # a later fetch of cik 4 in timestamp form: must collapse onto the same key
        new = old.iloc[[3]].assign(period_end=pd.Timestamp("2020-03-31"), value=4.5,
                                   fetched_at="2026-10-26T00:00:00")
        new.to_parquet(raw / "fundamentals_quarterly_20261026.parquet")
        monkeypatch.setitem(q.CATALOG, "fundamentals_quarterly",
                            str(raw / "*.parquet").replace("\\", "/"))
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))

        out_path, raw_rows, curated_rows = curated._compact_large_table("fundamentals_quarterly")
        sql_out = pd.read_parquet(out_path).sort_values("cik").reset_index(drop=True)
        pandas_out = curated.dedup("fundamentals_quarterly", pd.concat(
            [old, new.assign(period_end="2020-03-31")])).sort_values("cik").reset_index(drop=True)
        assert (raw_rows, curated_rows) == (5, 3)
        assert sql_out["cik"].tolist() == pandas_out["cik"].tolist() == ["1", "3", "4"]
        assert sql_out["period_end"].tolist() == pandas_out["period_end"].tolist()
        assert sql_out["value"].tolist() == pandas_out["value"].tolist() == [1.0, 3.0, 4.5]



class TestTradesDisclosedBeforeMade:
    """A trade cannot be disclosed before it happens. Found 2026-10-29: 131 PTR
    rows, with the typo on either side -- trades dated 3031 on 2021 filings,
    filings dated 1935 for 2025 trades and 2001 for a 2019 AAPL trade (a look-
    ahead leak for anything keyed on disclosure_date)."""

    def _frame(self, transaction_date, disclosure_date):
        n = len(transaction_date)
        return pd.DataFrame({
            "chamber": ["house"] * n, "doc_id": [str(20018672 + i) for i in range(n)],
            "row_index": [0] * n, "member_name": ["A Member"] * n,
            "ticker": ["IBM"] * n, "transaction_type": ["P"] * n,
            "transaction_date": transaction_date, "disclosure_date": disclosure_date,
            "fetched_at": ["2026-08-28T21:17:46"] * n,
        })

    def test_drops_both_directions_of_typo(self):
        df = self._frame(["2021-04-01", "3031-04-30", "2019-11-18", "2025-03-13"],
                         ["2021-04-30", "2021-04-30", "2001-11-30", "1935-03-28"])
        out = curated.dedup("congressional_trades", df)
        assert out["transaction_date"].tolist() == ["2021-04-01"]

    def test_year_past_pandas_timestamp_limit_is_still_caught(self):
        # pd.to_datetime coerces 3031 to NaT; a Timestamp comparison would keep it.
        df = self._frame(["2220-04-07", "2202-09-19"], ["2022-04-07", "2022-09-19"])
        assert curated.dedup("congressional_trades", df).empty

    def test_disclosure_dated_after_the_fetch_is_dropped(self):
        # 2024 filing typed as 2204: in order against the trade, impossible
        # against fetched_at (2026-08-28).
        df = self._frame(["2024-06-22", "2024-06-22"], ["2204-06-22", "2024-07-01"])
        out = curated.dedup("congressional_trades", df)
        assert out["disclosure_date"].tolist() == ["2024-07-01"]

    def test_same_day_disclosure_and_missing_dates_are_kept(self):
        df = self._frame(["2023-03-16", None, "2023-03-16"],
                         ["2023-03-16", "2023-03-15", None])
        assert len(curated.dedup("congressional_trades", df)) == 3

    def test_duckdb_path_matches_pandas_path(self, tmp_path, monkeypatch):
        raw = tmp_path / "raw"
        raw.mkdir()
        df = self._frame(["2021-04-01", "3031-04-30", "2019-11-18", None, "2024-06-22"],
                         ["2021-04-30", "2021-04-30", "2001-11-30", "2021-01-01", "2204-06-22"])
        df.to_parquet(raw / "congressional_house_backfill_2021.parquet")
        monkeypatch.setitem(q.CATALOG, "congressional_trades",
                            str(raw / "*.parquet").replace("\\", "/"))
        monkeypatch.setattr(curated, "CURATED_ROOT", str(tmp_path / "curated"))

        out_path, raw_rows, curated_rows = curated._compact_large_table("congressional_trades")
        sql_ids = sorted(pd.read_parquet(out_path)["doc_id"])
        pandas_ids = sorted(curated.dedup("congressional_trades", df)["doc_id"])
        assert (raw_rows, curated_rows) == (5, 2)
        assert sql_ids == pandas_ids == ["20018672", "20018675"]

class TestZeroBars:
    """
    Originally this dropped every non-positive price. That was wrong: the
    negatives are legitimate Schwab back-adjusted prices (see TestBackadjust),
    and the blanket rule deleted 172,608 rows of real history. Only all-zero
    OHLCV bars -- Schwab's padding for market holidays -- are dropped now.
    """

    def _df(self):
        return pd.DataFrame({
            "symbol": ["holiday", "backadj", "normal", "partial"],
            "open":   [0.0, -28.3125, 10.0, 0.0],
            "high":   [0.0, -27.9375, 11.0, 1.0],
            "low":    [0.0, -28.4375,  9.0, 0.0],
            "close":  [0.0, -28.0000, 10.5, 1.0],
        })

    def test_drops_only_the_all_zero_bar(self):
        out = curated._drop_zero_bars("prices", self._df())
        assert list(out["symbol"]) == ["backadj", "normal", "partial"]

    def test_negative_prices_are_preserved(self):
        # COST 1986-07-09 really is -28.31 with 1.1M shares traded; it becomes
        # 10.69 once the +39 offset is added back. Dropping it loses real history.
        out = curated._drop_zero_bars("prices", self._df())
        assert "backadj" in set(out["symbol"])

    def test_untouched_when_table_not_listed(self):
        df = self._df()
        assert len(curated._drop_zero_bars("some_other_table", df)) == len(df)

    def test_instruments_that_can_go_negative_are_excluded(self):
        # WTI settled at -$37.63 on 2020-04-20 and that print is really in both
        # tables; options expire worthless at 0.
        for table in ("futures", "market_history", "options_history"):
            assert table not in curated._ZERO_BAR_TABLES

    def test_sql_predicate_matches_the_pandas_filter(self):
        pred = curated._sanity_sql_predicate("prices")
        for col in curated._ZERO_BAR_TABLES["prices"]:
            assert f"{col} = 0" in pred
        assert pred.startswith("NOT (")
        assert curated._sanity_sql_predicate("futures") == ""

    def test_dedup_applies_the_filter(self):
        df = self._df()
        df["fetched_at"] = "2026-08-30T00:00:00"
        out = curated.dedup("sector_etfs", df)
        assert "holiday" not in set(out["symbol"])


# -- Schwab back-adjustment correction (added 2026-08-30) ---------------------

class TestBackadjust:
    """
    Schwab subtracts future special dividends from historical prices, so
    `raw = stored + offset(t)`. Proven on COST: offsets 39/32/25/15/0 with the
    step boundaries landing exactly on its special-dividend ex-dates and the
    drops equal to the payouts (7, 7, 10, 15).
    """

    def test_offsets_get_open_bounds(self, monkeypatch, tmp_path):
        # The offset only moves on a special-dividend date, so dates outside
        # the reference window must inherit the nearest observed value rather
        # than falling through to zero.
        f = tmp_path / "price_backadjust_test.parquet"
        pd.DataFrame({
            "symbol": ["ZZZ", "ZZZ"],
            "start_date": ["2000-01-01", "2010-01-01"],
            "end_date": ["2009-12-31", "2020-12-31"],
            "offset": [10.0, 5.0],
        }).to_parquet(f, index=False)
        monkeypatch.setattr(curated, "_BACKADJUST_GLOB", str(tmp_path / "*.parquet"))
        off = curated.load_backadjust_offsets()
        assert off.loc[off["offset"] == 10.0, "start_date"].iloc[0] == "0000-01-01"
        assert off.loc[off["offset"] == 5.0, "end_date"].iloc[0] == "9999-12-31"

    def test_recomputed_symbol_uses_only_newest_run(self, monkeypatch, tmp_path):
        # 2026-09-29: OPTBF's 08-30 steps and its 09-12 recompute were stacked,
        # and AACB's single step appeared in two files. Overlapping ranges made
        # the range join emit each price row twice (2,505 duplicated keys).
        old_run = pd.DataFrame({
            "symbol": ["OPT", "OPT", "KEEP"],
            "start_date": ["2000-01-01", "2010-01-01", "2000-01-01"],
            "end_date": ["2009-12-31", "2020-12-31", "2020-12-31"],
            "offset": [0.9, 0.2, 3.0],
            "fetched_at": ["2026-08-30T05:15"] * 3,
        })
        new_run = pd.DataFrame({
            "symbol": ["OPT", "DUP"],
            "start_date": ["2000-01-01", "2000-01-01"],
            "end_date": ["2020-12-31", "2020-12-31"],
            "offset": [0.0, -0.02],
            "fetched_at": ["2026-09-12T04:30", "2026-09-11T22:38"],
        })
        old_run.to_parquet(tmp_path / "price_backadjust_20260830.parquet", index=False)
        new_run.to_parquet(tmp_path / "price_backadjust_20260912.parquet", index=False)
        new_run[new_run.symbol == "DUP"].to_parquet(
            tmp_path / "price_backadjust_20260911.parquet", index=False)
        monkeypatch.setattr(curated, "_BACKADJUST_GLOB", str(tmp_path / "*.parquet"))

        off = curated.load_backadjust_offsets()
        assert off.groupby("symbol").size().to_dict() == {"DUP": 1, "KEEP": 1, "OPT": 1}
        assert off.loc[off.symbol == "OPT", "offset"].iloc[0] == 0.0

    def test_missing_table_is_a_no_op(self, monkeypatch, tmp_path):
        monkeypatch.setattr(curated, "_BACKADJUST_GLOB", str(tmp_path / "none*.parquet"))
        assert curated.load_backadjust_offsets().empty

    def test_sql_only_applies_to_prices(self):
        # Every other table must be left alone -- a subtractive correction is
        # specific to Schwab's daily price history.
        assert curated._backadjust_sql("futures", "SELECT 1", None) is None
        assert curated._backadjust_sql("tiingo_prices", "SELECT 1", None) is None

    def test_prices_is_on_the_duckdb_path(self):
        # The correction is implemented in SQL because prices is compacted by
        # DuckDB; dedup() is never called for a _LARGE_TABLES entry. If prices
        # ever leaves that set the correction silently stops being applied.
        assert "prices" in curated._LARGE_TABLES

    def test_zero_bars_still_dropped_but_negatives_kept(self):
        # Negatives are legitimate back-adjusted prices and must survive;
        # all-zero bars are Schwab's market-holiday padding and must not.
        df = pd.DataFrame({
            "symbol": ["A", "B", "C"],
            "open":  [0.0, -28.31, 10.0],
            "high":  [0.0, -27.94, 11.0],
            "low":   [0.0, -28.44,  9.0],
            "close": [0.0, -28.00, 10.5],
        })
        out = curated._drop_zero_bars("prices", df)
        assert list(out["symbol"]) == ["B", "C"]



class TestInstitutionalHoldingsKey:
    """A 13F filing can list one CUSIP on many lines (Berkshire's AAPL: 12, one per
    sub-manager). The old key (cik, cusip, filed_date, put_call) kept one of them."""

    @staticmethod
    def _lines(fetched_at, values):
        return pd.DataFrame({
            "institution": "Berkshire Hathaway", "cik": "0001067983",
            "filed_date": "2026-11-16", "accession": "0001193125-26-463399",
            "line_no": list(range(len(values))), "cusip": "037833100",
            "put_call": None, "value_usd": values, "fetched_at": fetched_at,
        })

    def test_repeated_cusip_lines_are_all_kept(self):
        out = curated.dedup("institutional_holdings", self._lines("2026-12-14T03:00", [1.0, 2.0, 3.0]))
        assert len(out) == 3

    def test_refetched_filing_keeps_the_latest_version_of_each_line(self):
        df = pd.concat([self._lines("2026-12-13T03:00", [1.0, 2.0]),
                        self._lines("2026-12-14T03:00", [10.0, 20.0])])
        out = curated.dedup("institutional_holdings", df)
        assert sorted(out["value_usd"]) == [10.0, 20.0]


class TestEcbRatesKey:
    """ecb_rates had no key, so curated fell back to whole-row dedup: a revised
    value (Euribor monthly averages, HICP) would have kept both versions."""

    def test_revised_value_replaces_the_old_one(self):
        df = pd.DataFrame({
            "series_id": ["HICP/M.U2.N.000000.4D0.ANR"] * 2, "series_name": "HICP All Items YoY",
            "flow": "HICP", "key": "M.U2.N.000000.4D0.ANR", "date": "2026-11-01",
            "value": [3.6, 3.7], "unit": "Percent change",
            "fetched_at": ["2026-12-02T03:00", "2026-12-17T03:00"],
        })
        out = curated.dedup("ecb_rates", df)
        assert list(out["value"]) == [3.7]
