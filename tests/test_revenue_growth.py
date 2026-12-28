"""revenue_growth: as-filed values only, Q4 reconstruction, no look-ahead."""
import numpy as np
import pandas as pd
import pytest

from revenue_growth import model as M
from revenue_growth.panel import FEATURES, build_panel, quarters

T = pd.Timestamp
REV = "RevenueFromContractWithCustomerExcludingAssessedTax"


def fact(cik, pe, fd, value, months=3, metric="revenue", concept=REV):
    return dict(cik=cik, metric=metric, concept=concept, pe=T(pe), fd=T(fd), months=months,
                value=float(value), name=f"Co {cik}", symbol="")


def company(cik=1, years=range(2015, 2021), base=100e6, growth=0.1, season=(1, 1, 1, 1.5)):
    """10-Qs carry the quarter and its year-ago figure; the 10-K carries full years only."""
    rev = lambda y, q: base * (1 + growth) ** (y - 2015) * season[q]
    ends = ("03-31", "06-30", "09-30", "12-31")
    out = []
    for y in years:
        for q in range(3):
            fd = T(f"{y}-{ends[q]}") + pd.Timedelta(days=35)
            out += [fact(cik, f"{y}-{ends[q]}", fd, rev(y, q)), fact(cik, f"{y-1}-{ends[q]}", fd, rev(y - 1, q))]
        fd = T(f"{y}-12-31") + pd.Timedelta(days=55)
        out += [fact(cik, f"{k}-12-31", fd, sum(rev(k, q) for q in range(4)), 12) for k in (y, y - 1)]
    return pd.DataFrame(out)


def test_q4_is_full_year_minus_quarters():
    q = quarters(company())
    q4 = q[q.derived]
    assert len(q4) == 6
    row = q4[q4.pe == T("2016-12-31")].iloc[0]
    assert row.value == pytest.approx(100e6 * 1.1 * 1.5)
    assert row.comp == pytest.approx(100e6 * 1.5)


def test_stated_q4_wins_over_derived():
    f = pd.concat([company(), pd.DataFrame([fact(1, "2016-12-31", T("2016-12-31") + pd.Timedelta(days=55), 123e6)])])
    row = quarters(f).pipe(lambda x: x[x.pe == T("2016-12-31")]).iloc[0]
    assert not row.derived and row.value == 123e6


def test_q4_never_mixes_revenue_tags():
    f = company()
    f.loc[f.months == 12, "concept"] = "Revenues"
    assert not quarters(f).derived.any()


def test_later_restatement_does_not_replace_the_original():
    late = pd.DataFrame([fact(1, "2016-06-30", "2018-08-03", 999e6)])
    q = quarters(pd.concat([company(), late]))
    row = q[q.pe == T("2016-06-30")].iloc[0]
    assert row.value == pytest.approx(110e6) and row.fd == T("2016-08-04")


def test_period_seen_only_as_a_later_comparison_is_not_a_forecast_origin():
    q = quarters(company(years=range(2016, 2019)))
    assert q.pe.min() == T("2016-03-31")


def test_growth_uses_the_comparison_in_the_same_filing():
    f = company()
    fd = T("2017-06-30") + pd.Timedelta(days=35)
    f.loc[(f.pe == T("2016-06-30")) & (f.fd == fd), "value"] = 80e6      # business sold, year-ago recast
    d = build_panel(f)
    assert d[d.pe == T("2017-06-30")].g0.iloc[0] == pytest.approx(np.log(121 / 80))


def test_target_is_the_very_next_quarter():
    f = company()
    d = build_panel(f)
    a = d[d.pe == T("2017-09-30")].iloc[0]
    assert a.y_public == T("2017-12-31") + pd.Timedelta(days=55) and a.y == pytest.approx(np.log(1.1))
    gone = f[~((f.pe == T("2017-12-31")) & (f.months == 12))]
    d = build_panel(gone)
    assert d[d.pe == T("2017-09-30")].y.isna().all()                    # skipping a quarter is not "next"


def test_flat_next_is_growth_if_sales_hold_level():
    d = build_panel(company())
    a = d[d.pe == T("2017-09-30")].iloc[0]
    assert a.flat_next == pytest.approx(np.log(121e6 / 165e6))           # Q3 2017 over Q4 2016


def test_features_do_not_change_when_the_future_is_deleted():
    rng = np.random.default_rng(0)
    f = pd.concat([company(c, growth=g, base=b) for c, (g, b) in
                   enumerate(zip(rng.normal(0.05, 0.2, 60), rng.uniform(20e6, 900e6, 60)))])
    late = f[(f.pe == T("2017-06-30"))].drop_duplicates("cik").assign(fd=T("2019-08-01"), value=lambda x: x.value * 3)
    f = pd.concat([f, late])
    cut = T("2018-05-10")
    full, past = build_panel(f), build_panel(f[f.fd <= cut])
    a = full[full.fd <= cut].set_index(["cik", "pe"])[FEATURES].astype(float)
    b = past.set_index(["cik", "pe"])[FEATURES].astype(float)
    assert len(a) == len(b) > 500
    pd.testing.assert_frame_equal(a, b.loc[a.index])


def test_training_rows_have_outcomes_public_before_the_test_year():
    d = build_panel(company())
    tr, te = M.split(d, 2018)
    assert len(tr) and len(te)
    assert tr.y_public.max() < T("2018-01-01") <= te.fd.min()


def test_lad_line_ignores_outliers():
    x = np.linspace(-1, 1, 400)[:, None]
    y = 0.2 + 0.7 * x[:, 0]
    y[::10] += 50
    assert M.lad_fit(x, y) == pytest.approx([0.2, 0.7], abs=0.01)


def test_quick_amendment_does_not_replace_the_original():
    f = pd.concat([company(), pd.DataFrame([fact(1, "2016-06-30", "2016-09-15", 999e6)])])
    row = quarters(f).pipe(lambda x: x[x.pe == T("2016-06-30")]).iloc[0]
    assert row.value == pytest.approx(110e6) and row.fd == T("2016-08-04")


def test_missing_comparison_is_filled_only_from_what_was_public():
    f = company()
    q = T("2017-06-30")
    fd = q + pd.Timedelta(days=35)
    f = f[~((f.pe == T("2016-06-30")) & (f.fd == fd))]                  # filing omits its comparison
    f = pd.concat([f, pd.DataFrame([fact(1, "2016-06-30", "2019-03-01", 999e6)])])
    row = quarters(f).pipe(lambda x: x[x.pe == q]).iloc[0]
    assert row.comp == pytest.approx(110e6)                             # the 2016 original, not 2019's
