# Revenue growth forecast

Forecasts a US-listed company's year-over-year revenue growth for its next fiscal quarter, made
the day its latest 10-Q or 10-K is filed. Data: SEC filings already in the fundamentals store.

## Result

Held-out filings from 2022 to December 2026: 57,833 forecasts, 4,228 companies. Mean absolute error
in points of log growth (close to percentage points when growth is small).

| Forecast | Error |
|---|---|
| No growth | 18.64 |
| Same growth as last quarter | 12.05 |
| Trend line on last quarter's growth | 11.34 |
| Linear model, all inputs | 10.63 |
| **Gradient boosting, all inputs** | **9.67** |

- 14.7% less error than the trend line (1.67 points, 95% range 1.55 to 1.79) and 9.0% less than
  the linear model (0.96 points, 0.88 to 1.03). Better in every year and every company-size group.
- The 80% range held the outcome 79.3% of the time (75.8% in 2022, 76.2% in 2026).
- Larger companies are easier: 6.66 points above $1B of quarterly revenue, 15.65 below $50M.

## How it was kept honest

- **As-filed numbers.** Built from the raw pulls, not curated: curated keeps one value per period, which
  can be a later restatement (MSFT FY2016 is stored as filed in 2018). Raw file selection is in
  `panel.raw_files`; the 2026-08-06 full pull is the only one with every version and must be kept.
- **No look-ahead.** Deleting every filing after 2017-06-30 or 2021-11-05 and rebuilding changed none
  of the 7.2M earlier input values. Training uses only outcomes public before the test year.
- **Fair baselines.** Every model is fitted for the error it is scored on.
- **Settings chosen on 2014-2021.** 2022-2026 was scored once with settings frozen. An earlier rough
  pilot had already looked at 2017-2026 with a simpler input set.
- **Failed companies are included** (about 10,000 of 16,000 filers no longer have a ticker).

## Limits

- Not compared with analyst estimates, which this store does not have.
- It predicts revenue, not stock returns.
- Most companies state no Q4, so it is the full year minus three quarters. Checked against 18,637
  stated Q4s: 93% within 1%, 3% off by more than 20%.
- Growth is as reported, so acquisitions and divestitures count.
- Only quarters with at least $5M revenue now and a year ago; USD filers of 10-Q/10-K.

## Run

    set FDP_STORAGE=C:\path\to\financial-data-pipeline\storage     (if not this checkout's)
    python -m revenue_growth.run build       # about 40 s
    python -m revenue_growth.run test        # about 2 min
    python -m revenue_growth.run forecast    # writes storage/ml/revenue_growth/forecast.csv
