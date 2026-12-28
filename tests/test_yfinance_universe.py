"""yfinance_universe_backfill --incremental (added 2026-12-18).

adj_close is adjusted backwards: a new dividend or split changes it for every
earlier date. So the refresh may only append new days when the stored prices it
overlaps still match; otherwise it must fetch the symbol's full history again.
"""

import numpy as np
import pandas as pd
import pytest

import yfinance_universe_backfill as yfu


def _frame(symbol, dates, close, adj=None):
    adj = close if adj is None else adj
    return pd.DataFrame({"symbol": symbol, "date": dates, "open": close, "high": close,
                         "low": close, "close": close, "adj_close": adj, "volume": 100})


DATES = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]


def _stored(close, adj=None, dates=DATES[:2]):
    adj = close if adj is None else adj
    return pd.DataFrame({"date": dates, "close": close, "adj_close": adj})


# -- the decision rule -----------------------------------------------------------

def test_unchanged_overlap_appends():
    fresh = _frame("A", DATES, [10.0, 11.0, 12.0, 13.0])
    assert yfu.full_refetch_reason(_stored([10.0, 11.0]), fresh) is None


def test_float32_storage_rounding_is_not_a_change():
    fresh = _frame("A", DATES, [332.27, 11.0, 12.0, 13.0])
    stored = _stored(np.array([332.27, 11.0], dtype=np.float32).astype(float))
    assert yfu.full_refetch_reason(stored, fresh) is None


def test_dividend_rebase_forces_full_history():
    # AAPL's 2026-09-11 adj_close: 332.27 stored, 332.0177 after the 11-12 dividend.
    fresh = _frame("A", DATES, [332.27, 11.0, 12.0, 13.0], adj=[332.0177, 10.99, 12.0, 13.0])
    stored = _stored([332.27, 11.0], adj=[332.27, 11.0])
    assert yfu.full_refetch_reason(stored, fresh) == "adj_close re-based"


def test_split_forces_full_history():
    fresh = _frame("A", DATES, [5.0, 5.5, 6.0, 6.5])
    assert yfu.full_refetch_reason(_stored([10.0, 11.0]), fresh) == "close changed (split?)"


def test_no_overlap_or_new_symbol_forces_full_history():
    fresh = _frame("A", DATES, [10.0, 11.0, 12.0, 13.0])
    empty = pd.DataFrame(columns=["date", "close", "adj_close"])
    assert yfu.full_refetch_reason(empty, fresh) == "no overlap"
    assert yfu.full_refetch_reason(None, fresh) == "new symbol"


# -- the whole run ----------------------------------------------------------------

@pytest.fixture
def fake_world(monkeypatch, tmp_path):
    """Russell 3000 = A,B,C,D; stored = A,B,C,E,F.

    A unchanged (append), B re-based by a dividend, C stored but stale (no rows in
    the window), D new, E stored but Yahoo returns nothing (delisted), F re-based but
    Yahoo's full history is a stub that starts after the stored one (ticker reused).
    """
    window = {
        "A": _frame("A", DATES, [10.0, 11.0, 12.0, 13.0]),
        "B": _frame("B", DATES, [20.0, 21.0, 22.0, 23.0], adj=[19.8, 20.8, 22.0, 23.0]),
        "C": _frame("C", DATES, [30.0, 31.0, 32.0, 33.0]),
        "D": _frame("D", DATES, [40.0, 41.0, 42.0, 43.0]),
        "F": _frame("F", DATES, [60.0, 61.0, 62.0, 63.0]),
    }
    full = {s: _frame(s, ["1990-01-02"] + DATES, [1.0, 2.0, 3.0, 4.0, 5.0]) for s in "ABCD"}
    full["F"] = _frame("F", DATES[2:], [62.0, 63.0])
    span = {"A": ("1990-01-02", DATES[1]), "B": ("1990-01-02", DATES[1]),
            "C": ("1990-01-02", "2026-08-07"), "E": ("1990-01-02", DATES[1]),
            "F": ("1990-01-02", DATES[1])}
    tail = {"A": _stored([10.0, 11.0]), "B": _stored([20.0, 21.0]),
            "E": _stored([50.0, 51.0]), "F": _stored([1.0, 2.0])}
    calls, written = [], []

    def fake_fetch(symbols, start=None):
        calls.append((tuple(symbols), start))
        src = window if start else full
        return {s: src[s] for s in symbols if s in src}

    monkeypatch.setattr(yfu, "fetch_batch", fake_fetch)
    monkeypatch.setattr(yfu, "stored_state", lambda since: (span, tail))
    monkeypatch.setattr(yfu, "russell3000_symbols", lambda: ["A", "B", "C", "D"])
    monkeypatch.setattr(yfu, "write_partitioned",
                        lambda df, d, name: written.append((name, df)) or name)
    monkeypatch.setattr(yfu.time, "sleep", lambda s: None)
    monkeypatch.setattr(yfu, "OUTPUT_DIR", str(tmp_path))
    return {"calls": calls, "written": written, "window": window}


def test_incremental_appends_clean_symbols_and_refetches_the_rest(fake_world, capsys):
    assert yfu.incremental(batch_size=50) == 0
    files = {name.split("_")[2][:4]: df for name, df in fake_world["written"]}
    # A: only the two days after its last stored date are appended.
    incr = files["incr"]
    assert sorted(incr["symbol"].unique()) == ["A"]
    assert list(incr["date"]) == DATES[2:]
    # B (re-based), C (stale), D (new) get their full history; E is left alone.
    # F's re-fetch starts after its stored history, so it is not written.
    full = files["full"]
    assert sorted(full["symbol"].unique()) == ["B", "C", "D"]
    assert full["date"].min() == "1990-01-02"
    assert incr["fetched_at"].notna().all() and full["fetched_at"].notna().all()
    out = capsys.readouterr().out
    assert "adj_close re-based 1" in out and "new symbol 1" in out and "no overlap 1" in out
    assert "(E)" in out
    assert "kept stored history for 1" in out and "F from 2026-12-10" in out


def test_incremental_fails_when_yahoo_returns_almost_nothing(fake_world, monkeypatch, capsys):
    monkeypatch.setattr(yfu, "fetch_batch", lambda symbols, start=None: {})
    # A, B, C, E, F all stored and all empty: 1 of 6 symbols covered (D, sent to full).
    assert yfu.incremental(batch_size=50) == 1
    assert "FAIL: only 1 of 6" in capsys.readouterr().out

