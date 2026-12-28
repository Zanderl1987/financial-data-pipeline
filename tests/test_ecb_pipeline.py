"""Tests for ecb_pipeline.

Found 2026-12-14: the ECB key-rate and Euribor 12M keys had 404'd on every run
("Skipped (no data)", never stored), the HICP series froze at 2025-12 when the
ECB moved HICP to a new dataflow (the old keys still answer 200 with old data),
and "HICP Energy YoY" was item 050000, which is furnishings. The step showed
PASS throughout.
"""
import datetime

import pandas as pd

import ecb_pipeline as ecb

TODAY = datetime.date(2026, 12, 14)


def _series(last_date, n=3):
    dates = pd.date_range(end=last_date, periods=n, freq="MS" if last_date.endswith("01") else "D")
    return pd.DataFrame({"date": dates.strftime("%Y-%m-%d"), "value": 1.0})


class TestStaleness:
    def test_monthly_series_frozen_for_a_year_is_flagged(self):
        # The old ICP keys kept answering 200 with data ending 2025-12.
        assert ecb.stale_reason("M", _series("2025-12-01"), TODAY)

    def test_recent_monthly_series_is_fine(self):
        assert ecb.stale_reason("M", _series("2026-11-01"), TODAY) is None

    def test_daily_series_a_month_old_is_flagged(self):
        assert ecb.stale_reason("D", _series("2026-11-10"), TODAY)

    def test_business_daily_series_over_a_weekend_is_fine(self):
        assert ecb.stale_reason("B", _series("2026-12-11"), TODAY) is None


def _csv(last_date):
    return "KEY,TIME_PERIOD,OBS_VALUE\nX,{d},2.5\n".format(d=last_date[:7] if last_date.endswith("-01") else last_date)


class TestExitCode:
    def _run(self, monkeypatch, tmp_path, answers):
        monkeypatch.setattr(ecb, "SERIES", [
            ("FM", "D.U2.EUR.4F.KR.DFR.LEV", "ECB Deposit Facility Rate", "Percent per annum"),
            ("HICP", "M.U2.N.000000.4D0.ANR", "HICP All Items YoY", "Percent change"),
        ])
        monkeypatch.setattr(ecb, "_get_csv", lambda flow, key, start: answers[flow])
        monkeypatch.setattr(ecb, "ECB_DIR", str(tmp_path))
        monkeypatch.setattr(ecb, "REQUEST_INTERVAL", 0)
        monkeypatch.setattr(ecb, "_today", lambda: TODAY)
        return ecb.main([])

    def test_all_series_fresh_exits_0(self, monkeypatch, tmp_path):
        assert self._run(monkeypatch, tmp_path,
                         {"FM": _csv("2026-12-14"), "HICP": _csv("2026-11-01")}) == 0

    def test_missing_series_exits_1_and_keeps_the_rest(self, monkeypatch, tmp_path):
        # A 404 used to print "Skipped (no data)" and still exit 0.
        code = self._run(monkeypatch, tmp_path, {"FM": None, "HICP": _csv("2026-11-01")})
        assert code == 1
        written = pd.concat(pd.read_parquet(f) for f in tmp_path.rglob("*.parquet"))
        assert set(written["series_name"]) == {"HICP All Items YoY"}

    def test_stale_series_exits_1(self, monkeypatch, tmp_path):
        assert self._run(monkeypatch, tmp_path,
                         {"FM": _csv("2026-12-14"), "HICP": _csv("2025-12-01")}) == 1


class TestSeriesList:
    def test_no_series_reads_the_frozen_icp_dataflow(self):
        assert not [s for s in ecb.SERIES if s[0] == "ICP"]

    def test_energy_label_is_the_energy_item(self):
        energy = [s for s in ecb.SERIES if s[2].startswith("HICP Energy")]
        assert energy and all(".NRGY00." in s[1] for s in energy)
