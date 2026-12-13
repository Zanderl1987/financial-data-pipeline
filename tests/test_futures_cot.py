"""COT fetch in futures_pipeline: parses CFTC zips in memory and fails loudly.

COT went unrefreshed from 2026-06-16 to 2026-12-13 while run_all reported PASS,
because every fetch failure was printed and swallowed with exit 0.
"""
import io
import zipfile

import pandas as pd
import pytest
import requests

import futures_pipeline as fp

HEADER = ("Market and Exchange Names,As of Date in Form YYYY-MM-DD,Open Interest (All),"
          "Noncommercial Positions-Long (All),Noncommercial Positions-Short (All)\n")


def _zip_bytes(rows: str, member: str = "annualof.txt") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(member, HEADER + rows)
    return buf.getvalue()


class _Resp:
    def __init__(self, status: int, content: bytes = b""):
        self.status_code = status
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


def _fake_get(table: dict):
    def get(url, timeout=None):
        name = url.rsplit("/", 1)[-1]
        return table.get(name, _Resp(404))
    return get


Y = fp.datetime.datetime.utcnow().year
PREV, CUR = f"deahistfo{Y - 1}.zip", f"deahistfo{Y}.zip"


def test_incremental_parses_both_years(monkeypatch):
    monkeypatch.setattr(fp.requests, "get", _fake_get({
        PREV: _Resp(200, _zip_bytes("GOLD - COMEX,2025-12-30,100,60,40\n")),
        CUR: _Resp(200, _zip_bytes("GOLD - COMEX,2026-12-08,110,70,30\n")),
    }))
    df = fp.fetch_cot(backfill=False)
    assert len(df) == 2
    assert df["date"].max() == pd.Timestamp("2026-12-08")
    assert list(df["net_noncomm"]) == [20, 40]
    assert "fetched_at" in df.columns


def test_missing_current_year_is_tolerated(monkeypatch):
    monkeypatch.setattr(fp.requests, "get", _fake_get({
        PREV: _Resp(200, _zip_bytes("GOLD - COMEX,2025-12-30,100,60,40\n")),
    }))
    assert len(fp.fetch_cot(backfill=False)) == 1


def test_missing_previous_year_raises(monkeypatch):
    monkeypatch.setattr(fp.requests, "get", _fake_get({
        CUR: _Resp(200, _zip_bytes("GOLD - COMEX,2026-12-08,110,70,30\n")),
    }))
    with pytest.raises(requests.HTTPError):
        fp.fetch_cot(backfill=False)


def test_changed_columns_raise(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("annualof.txt", "Renamed Market,Renamed Date\nGOLD,2026-12-08\n")
    monkeypatch.setattr(fp.requests, "get", _fake_get({
        PREV: _Resp(200, buf.getvalue()),
        CUR: _Resp(200, buf.getvalue()),
    }))
    with pytest.raises(RuntimeError, match="columns changed"):
        fp.fetch_cot(backfill=False)


def test_main_exits_nonzero_when_cot_fails(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fp.requests, "get", _fake_get({}))
    assert fp.main(skip_futures=True) == 1


def test_main_writes_and_exits_zero(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fp.requests, "get", _fake_get({
        PREV: _Resp(200, _zip_bytes("GOLD - COMEX,2025-12-30,100,60,40\n")),
        CUR: _Resp(200, _zip_bytes("GOLD - COMEX,2026-12-08,110,70,30\n")),
    }))
    assert fp.main(skip_futures=True) == 0
    assert list(tmp_path.rglob("cot_incremental_*.parquet"))
