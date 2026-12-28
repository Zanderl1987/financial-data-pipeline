"""treasury_cash: which statement lines count, the payment calendar, and no look-ahead."""
import numpy as np
import pandas as pd
import pytest

from treasury_cash import model as M
from treasury_cash.data import business_days, load_daily
from treasury_cash.features import FEATURES, calendar, history, pairs

T = pd.Timestamp


def line(d, acct, tt, catg, amt, n=1):
    return dict(record_date=T(d), account_type=acct, transaction_type=tt, transaction_catg=catg,
                src_line_nbr=n, transaction_today_amt=amt)


def test_only_real_flows_count(tmp_path):
    tga, fed, ttl = "Treasury General Account (TGA)", "Federal Reserve Account", "Tax and Loan Note Accounts"
    rows = [
        line("2024-03-01", tga, "Deposits", "Taxes - Withheld Individual/FICA", 9000),
        line("2024-03-01", tga, "Deposits", "Public Debt Cash Issues (Table IIIB)", 500000, 2),
        line("2024-03-01", tga, "Deposits", "Sub-Total Deposits", 9000, 3),
        line("2024-03-01", "Treasury General Account Total Deposits", "Deposits", None, 509000, 4),
        line("2024-03-01", tga, "Withdrawals", "SSA - Benefits Payments", 4000, 5),
        line("2024-03-01", tga, "Withdrawals", "Public Debt Cash Redemp. (Table IIIB)", 450000, 6),
        line("2024-03-01", "Short-Term Cash Investments", "Withdrawals", "Transfers to TGA (Table V)", 7000, 7),
        line("2011-05-02", ttl, "Deposits", "FTD's Received (Table IV)", 3000),
        line("2011-05-02", ttl, "Withdrawals", "Transfers to Federal Reserve Account (Table V)", 3000, 2),
        line("2011-05-02", fed, "Deposits", "Transfers from Depositaries", 3000, 3),
        line("2011-05-02", fed, "Withdrawals", "Medicare", 1000, 4),
    ]
    f = pd.DataFrame(rows + rows[:1])                     # an exact duplicate row counts once
    (tmp_path / "curated" / "treasury_dts_operating_cash").mkdir(parents=True)
    f.to_parquet(tmp_path / "curated" / "treasury_dts_operating_cash" / "x.parquet")
    d = load_daily(str(tmp_path).replace("\\", "/")).set_index("d")
    assert d.loc[T("2024-03-01"), ["dep", "wd", "net"]].tolist() == [9.0, 4.0, 5.0]
    assert d.loc[T("2011-05-02"), ["dep", "wd", "net"]].tolist() == [3.0, 1.0, 2.0]


def test_business_days_follow_the_fed_not_the_office_calendar():
    b = set(business_days("2021-06-01", "2026-12-31"))
    assert T("2026-07-03") in b          # July 4 on a Saturday: the Fed is open on Friday
    assert T("2022-12-26") not in b      # Christmas on a Sunday: closed Monday
    assert T("2025-06-19") not in b and T("2025-11-27") not in b
    assert T("2026-12-25") not in b and T("2027-01-01") not in b   # holidays that ARE on a Friday
    assert T("2025-07-04") not in b and T("2020-12-25") not in b
    assert T("2021-12-31") in b and T("2021-06-18") in b          # stand-ins for Saturday holidays


def test_payment_and_tax_days():
    c = calendar("2024-01-01", "2025-12-31").set_index("d")
    assert c.loc[T("2025-01-31"), "pay1"] == 1          # 1 Feb 2025 is a Saturday: paid the day before
    assert c.loc[T("2025-02-03"), "pay1"] == 0
    assert c.loc[T("2025-03-03"), "pay3"] == 1          # 3 Mar 2025 is a Monday
    assert c.loc[T("2025-03-12"), "wed2"] == 1 and c.loc[T("2025-03-05"), "wed2"] == 0
    assert c.loc[T("2024-06-17"), "tax_est"] == 0       # 15 Jun 2024 is a Saturday: due Monday
    assert c.loc[T("2024-06-14"), "tax_est"] == -1
    assert c.loc[T("2024-06-18"), "tax_est"] == 1
    assert c.loc[T("2025-04-15"), "tax_apr"] == 0 and c.loc[T("2025-04-15"), "bdom"] == 11


def synthetic(seed=0, start="2014-01-01", end="2019-12-31"):
    days = business_days(start, end)
    r = np.random.default_rng(seed)
    dep = 10 + 3 * (days.day == 15) + r.gamma(2, 1, len(days))
    wd = 12 + 20 * (days.day <= 3) + r.gamma(2, 1, len(days))
    return pd.DataFrame({"d": days, "dep": dep, "wd": wd, "net": dep - wd})


def test_scale_uses_only_earlier_days():
    d = synthetic()
    a = history(d)
    d.loc[d.d == T("2017-05-10"), ["dep", "net"]] += 5000
    b = history(d)
    row = lambda h: h[h.d == T("2017-05-10")].iloc[0]
    assert row(a).unit == row(b).unit                   # the day's own deposits are not in its scale
    assert row(a).unit_close != row(b).unit_close


def test_inputs_do_not_change_when_the_future_is_deleted():
    d = synthetic()
    cut = T("2018-03-14")
    full, past = pairs(d), pairs(d[d.d <= cut])
    key = ["origin", "target"]
    a = full[full.origin <= cut].set_index(key)[FEATURES + ["unit"]].sort_index()
    b = past.set_index(key)[FEATURES + ["unit"]].sort_index()
    assert len(b) > 10000
    pd.testing.assert_frame_equal(a.loc[b.index], b)


def test_last_month_is_used_only_once_public():
    p = pairs(synthetic(), horizon=30)                       # long enough for last month to be unpublished
    one = p[(p.origin == T("2018-03-14"))].set_index("target")
    assert np.isnan(one.loc[T("2018-04-20"), "lm_bd"])      # its match, 21 Mar, is after the origin
    assert not np.isnan(one.loc[T("2018-04-10"), "lm_bd"])  # its match, 9 Mar, was already public


def test_targets_are_the_next_business_days():
    p = pairs(synthetic())
    one = p[p.origin == T("2018-03-29")].sort_values("h")
    assert one.target.iloc[0] == T("2018-03-30") and one.target.iloc[1] == T("2018-04-02")
    assert len(one) == 20 and one.target.is_unique


def test_training_targets_were_public_before_the_test_year():
    p = pairs(synthetic())
    tr, te = M.split(p, 2018)
    assert tr.target.max() < T("2017-12-29") and te.origin.min() >= T("2018-01-01")


def test_published_forecast_is_the_average_of_model_and_calendar():
    p = pairs(synthetic(end="2018-12-31"))
    r = M.predict_year(p, 2018)
    assert np.allclose(r.blend, (r.model + r.calendar) / 2)


def test_path_error_compares_running_totals():
    p = pd.DataFrame({"origin": T("2020-01-02"), "h": [1, 2], "actual": [1.0, 1.0], "model": [2.0, 0.0]})
    assert M.path_error(p, ["model"])["model"] == pytest.approx(0.5)     # |1-2|, |2-2|


def test_newey_west_widens_for_overlapping_windows():
    r = np.random.default_rng(1)
    shocks = r.normal(0, 1, 3020)
    overlapping = np.convolve(shocks, np.ones(20) / 20, mode="valid") + 0.05   # like 20-day windows
    t0, _ = M.hac_test(overlapping, 0)
    t20, p20 = M.hac_test(overlapping, 20)
    assert abs(t20) < abs(t0) / 3                 # ignoring the overlap overstates significance
    assert M.hac_test(np.zeros(100) + r.normal(0, 1e-9, 100), 5)[1] > 0.01


def test_nested_pick_uses_only_earlier_years():
    from treasury_cash.tune import nested
    idx = pd.bdate_range("2015-01-01", "2019-12-31")
    loss = pd.DataFrame({"a": 1.0, "b": 2.0}, index=idx)
    loss.loc[idx.year == 2019, "a"] = 100.0       # a is terrible only in the year being scored
    picked, choice = nested(loss, ["a", "b"])
    assert choice[2019] == "a" and picked[picked.index.year == 2019].mean() == 100.0


def test_mcs_drops_a_clearly_worse_model_and_keeps_equals():
    from treasury_cash.compare import mcs
    r = np.random.default_rng(0)
    base = r.gamma(2, 10, 1500)
    loss = pd.DataFrame({"good": base + r.normal(0, 1, 1500), "same": base + r.normal(0, 1, 1500),
                         "bad": base + 5 + r.normal(0, 1, 1500)})
    p = mcs(loss, reps=500)
    assert p["bad"] < 0.10 and p["good"] >= 0.10 and p["same"] >= 0.10
    # every model gets its own p-value: the last one left has 1, the other equal one less
    assert p.max() == 1.0 and (p == 1.0).sum() == 1


def test_calendar_ar_adds_nothing_when_misses_are_noise():
    from treasury_cash.compare import _calendar_ar
    p = pairs(synthetic(end="2018-12-31"))
    tr, te = M.split(p, 2018)
    te = te.reset_index(drop=True)
    gap = _calendar_ar(p, tr, te) - M.Calendar(loss="squared_error").fit(tr).predict(te)
    assert np.abs(gap).mean() < 0.05                 # white-noise misses: AR correction ~ 0
