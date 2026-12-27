"""symbol_universe: a missing local store must never shrink the universe quietly."""

import pandas as pd
import pytest

import symbol_universe as su


@pytest.fixture(autouse=True)
def no_local_store(monkeypatch):
    monkeypatch.setattr(su, "top_holdings", lambda *a, **k: pd.DataFrame())


def test_uses_published_members_without_a_local_store(monkeypatch):
    members = [f"S{i}" for i in range(500)]
    monkeypatch.setattr(su, "published_members", lambda: members)
    assert set(su.get_broad_universe(extra=["SPY"])) == {*members, "SPY"}


def test_a_short_list_raises_instead_of_shrinking(monkeypatch):
    monkeypatch.setattr(su, "published_members", lambda: ["AAPL"])
    with pytest.raises(RuntimeError, match="partial universe"):
        su.get_broad_universe()


def test_published_members_are_current_and_spelled_like_ivv(monkeypatch):
    import io

    import requests

    buf = io.BytesIO()
    pd.DataFrame({"symbol": ["BRK.B", "OLD", "AAPL", "AAPL"],
                  "end_date": pd.to_datetime([None, "2020-01-01", None, None])}).to_parquet(buf)

    class Reply:
        content = buf.getvalue()
        def raise_for_status(self): pass

    monkeypatch.setattr(requests, "get", lambda *a, **k: Reply())
    assert su.published_members() == ["AAPL", "BRK B"]
