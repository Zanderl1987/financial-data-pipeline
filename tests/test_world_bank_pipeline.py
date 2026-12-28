"""
world_bank_pipeline: retries, the run's time budget, and an honest exit code.

world_bank timed out in run_all (900s) on 11-16, 11-17, 11-22, 12-15 and 12-17
while the API threw 502s and read timeouts, and every kill lost the whole run.
A 502 was not retried, so that indicator silently got no rows, and a run that
fetched nothing exited 0 (PASS). No network here: requests.get is faked.
"""

import os
import sys

import pandas as pd
import pytest
import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import world_bank_pipeline as wb  # noqa: E402


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.text = "" if payload is None else str(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _page(indicator, value=1.0):
    return [{"page": 1, "pages": 1},
            [{"countryiso3code": "USA", "country": {"id": "US", "value": "United States"},
              "date": "2025", "value": value, "indicator": {"id": indicator}}]]


def _indicator_of(url):
    return url.rsplit("/indicator/", 1)[1]


@pytest.fixture
def fake_api(monkeypatch, tmp_path):
    """Script the API per indicator: a list of responses (or exceptions), used in
    order; the last one repeats. Unscripted indicators answer 200 with one row."""
    script = {}
    calls = []

    def _get(url, params=None, timeout=None):
        ind = _indicator_of(url)
        calls.append(ind)
        seq = script.get(ind)
        if not seq:
            return _Resp(200, _page(ind))
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(wb.requests, "get", _get)
    monkeypatch.setattr(wb.time, "sleep", lambda s: None)
    monkeypatch.setattr(wb, "INDICATORS", [("A", "Ind A", "x"), ("B", "Ind B", "x"),
                                           ("C", "Ind C", "x")])
    written = {}

    def _write(df, base_dir, filename):
        written["df"] = df
        return os.path.join(str(tmp_path), filename)

    monkeypatch.setattr(wb, "write_partitioned", _write)
    return script, calls, written


def test_502_is_retried_and_the_data_kept(fake_api):
    script, calls, written = fake_api
    script["B"] = [_Resp(502, "<html>"), _Resp(200, _page("B", 7.0))]

    assert wb.main([]) == 0
    assert calls.count("B") == 2
    df = written["df"]
    assert set(df["indicator"]) == {"A", "B", "C"}
    assert df.loc[df["indicator"] == "B", "value"].tolist() == [7.0]


def test_read_timeout_is_retried(fake_api):
    script, calls, written = fake_api
    script["A"] = [requests.ReadTimeout("slow"), _Resp(200, _page("A"))]

    assert wb.main([]) == 0
    assert calls.count("A") == 2


def test_indicator_that_never_answers_fails_the_run_but_keeps_the_rest(fake_api):
    script, calls, written = fake_api
    script["B"] = [_Resp(502, "<html>")]

    assert wb.main([]) == 1
    assert calls.count("B") == wb.MAX_RETRIES
    assert set(written["df"]["indicator"]) == {"A", "C"}


def test_client_error_is_not_retried(fake_api):
    script, calls, written = fake_api
    script["C"] = [_Resp(404, "not found")]

    assert wb.main([]) == 1
    assert calls.count("C") == 1


def test_error_message_body_counts_as_a_failure(fake_api):
    script, calls, written = fake_api
    script["A"] = [_Resp(200, [{"message": [{"id": "175", "value": "Invalid format"}]}])]

    assert wb.main([]) == 1
    assert set(written["df"]["indicator"]) == {"B", "C"}


def test_indicator_with_no_data_is_not_a_failure(fake_api):
    script, calls, written = fake_api
    script["C"] = [_Resp(200, [{"page": 1, "pages": 0}, None])]

    assert wb.main([]) == 0
    assert set(written["df"]["indicator"]) == {"A", "B"}


def test_nothing_fetched_exits_nonzero(fake_api):
    script, calls, written = fake_api
    for ind in "ABC":
        script[ind] = [_Resp(503, "down")]

    assert wb.main([]) == 1
    assert "df" not in written


def test_time_budget_stops_new_requests_and_saves_what_it_has(fake_api, monkeypatch):
    script, calls, written = fake_api
    clock = {"t": 0.0}
    monkeypatch.setattr(wb.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(wb, "TIME_BUDGET_S", 100)

    real_get = wb.requests.get

    def _slow_get(url, params=None, timeout=None):
        clock["t"] += 60  # each request takes a minute
        return real_get(url, params=params, timeout=timeout)

    monkeypatch.setattr(wb.requests, "get", _slow_get)

    assert wb.main([]) == 1
    # A and B fit (t=60, t=120); C starts past the 100s budget and is skipped.
    assert calls == ["A", "B"]
    assert set(written["df"]["indicator"]) == {"A", "B"}


def test_retry_wait_never_runs_past_the_deadline(fake_api, monkeypatch):
    script, calls, written = fake_api
    clock = {"t": 0.0}
    monkeypatch.setattr(wb.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(wb.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    monkeypatch.setattr(wb, "TIME_BUDGET_S", 15)
    script["A"] = [_Resp(502, "<html>")]

    assert wb.main([]) == 1
    # The first retry waits 10s (t=10); the second would wait 20s, past the 15s
    # budget, so A gives up after two attempts instead of sleeping through it.
    assert calls.count("A") == 2
    assert clock["t"] < 15
    assert set(written["df"]["indicator"]) == {"B", "C"}


def test_output_is_a_frame_with_expected_columns(fake_api):
    script, calls, written = fake_api
    assert wb.main([]) == 0
    df = written["df"]
    assert isinstance(df, pd.DataFrame)
    for col in ("country_code", "country_name", "indicator", "date", "value",
                "indicator_name", "category", "fetched_at"):
        assert col in df.columns
