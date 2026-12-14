"""agriculture_pipeline: merge, guards and incremental window, with yfinance faked."""

import os
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agriculture_pipeline as ag  # noqa: E402

TODAY = "2026-12-14"


def _bars(dates, close):
    """A yfinance-shaped history frame (DatetimeIndex named Date)."""
    idx = pd.DatetimeIndex(pd.to_datetime(dates), name="Date")
    n = len(dates)
    return pd.DataFrame(
        {"Open": [close] * n, "High": [close + 1] * n, "Low": [close - 1] * n,
         "Close": [close] * n, "Volume": [100.0] * n},
        index=idx,
    )


def _fake_fetch(frames, failing=()):
    """frames: {ticker: DataFrame}; any other ticker returns a mid-range bar."""
    def fetch(ticker, start, end):
        if ticker in failing:
            raise RuntimeError("boom")
        if ticker in frames:
            return frames[ticker]
        name = next(k for k, v in ag.AG_SYMBOLS.items() if v == ticker)
        lo, hi = ag.AG_PRICE_RANGES[name]
        return _bars(["2026-12-10", "2026-12-11"], (lo + hi) / 2)
    return fetch


def _store(tmp_path, rows):
    df = pd.DataFrame(rows, columns=["symbol", "date", "open", "high", "low", "close", "volume", "fetched_at"])
    df.to_parquet(tmp_path / "agriculture.parquet", index=False)
    for ym, grp in df.groupby(df["date"].str[:7]):
        grp.to_parquet(tmp_path / f"agriculture_{ym}.parquet", index=False)
    return df


def test_fresh_rows_win_and_old_rows_are_kept(tmp_path):
    _store(tmp_path, [
        ["corn", "2026-10-01", 400, 401, 399, 400.0, 5, "2026-10-02T00:00:00+00:00"],
        ["corn", "2026-12-10", 400, 401, 399, 400.0, 5, "2026-12-11T00:00:00+00:00"],
    ])
    fetch = _fake_fetch({"ZC=F": _bars(["2026-12-10", "2026-12-11"], 450.0)})

    report = ag.refresh("2026-12-01", TODAY, tmp_path, fetch=fetch, today=TODAY)

    combined = pd.read_parquet(tmp_path / "agriculture.parquet")
    corn = combined[combined.symbol == "corn"].set_index("date")["close"]
    assert corn.to_dict() == {"2026-10-01": 400.0, "2026-12-10": 450.0, "2026-12-11": 450.0}
    assert report["written_months"] == ["2026-12"]
    # The untouched October month file is left as it was.
    assert len(pd.read_parquet(tmp_path / "agriculture_2026-10.parquet")) == 1
    dec = pd.read_parquet(tmp_path / "agriculture_2026-12.parquet")
    assert set(dec.symbol) == set(ag.AG_SYMBOLS)


def test_todays_unfinished_bar_is_not_stored(tmp_path):
    fetch = _fake_fetch({"ZC=F": _bars(["2026-12-11", TODAY], 450.0)})
    ag.refresh("2026-12-01", TODAY, tmp_path, fetch=fetch, today=TODAY)
    combined = pd.read_parquet(tmp_path / "agriculture.parquet")
    assert TODAY not in set(combined["date"])


def test_out_of_range_close_refuses_to_write_anything(tmp_path):
    # Cocoa-sized prices under "corn" is the 2026-09 mislabeled-ticker failure.
    fetch = _fake_fetch({"ZC=F": _bars(["2026-12-10"], 9000.0)})
    with pytest.raises(ValueError, match="corn"):
        ag.refresh("2026-12-01", TODAY, tmp_path, fetch=fetch, today=TODAY)
    assert not any(tmp_path.iterdir())


def test_failed_symbol_is_reported_and_others_still_written(tmp_path):
    fetch = _fake_fetch({}, failing={"KC=F"})
    report = ag.refresh("2026-12-01", TODAY, tmp_path, fetch=fetch, today=TODAY)
    assert "error" in report["symbols"]["coffee"]
    assert ag.problems(report) == ["coffee"]
    combined = pd.read_parquet(tmp_path / "agriculture.parquet")
    assert "coffee" not in set(combined.symbol)
    assert "corn" in set(combined.symbol)


def test_empty_symbol_counts_as_a_problem(tmp_path):
    fetch = _fake_fetch({"ZC=F": _bars([], 450.0)})
    report = ag.refresh("2026-12-01", TODAY, tmp_path, fetch=fetch, today=TODAY)
    assert ag.problems(report) == ["corn"]


def test_incremental_start_overlaps_the_newest_stored_day(tmp_path):
    assert ag.incremental_start(tmp_path) == ag.START_DEFAULT
    _store(tmp_path, [["corn", "2026-10-23", 400, 401, 399, 400.0, 5, "2026-10-26T00:00:00+00:00"]])
    assert ag.incremental_start(tmp_path) == "2026-10-09"


def test_main_exits_nonzero_when_a_symbol_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(ag, "RAW_DIR", tmp_path)
    monkeypatch.setattr(ag, "fetch_ticker", _fake_fetch({}, failing={"KC=F"}))
    assert ag.main([]) == 1
    monkeypatch.setattr(ag, "fetch_ticker", _fake_fetch({}))
    assert ag.main([]) == 0
