# Treasury cash flow forecast

Forecasts the federal government's net cash flow (money in less money out, leaving out borrowing
and debt repayment) for each of the next 20 business days, from the Daily Treasury Statement. The
running total is how far the Treasury's cash balance moves before any borrowing. A forecast is made
from the statement for day t, which is published the next business day afternoon.

## Result

Forecasts made on 1,242 days from January 2022 to December 2026 (24,650 daily forecasts, $ billions).
The main measure is the error in the projected change of the cash balance, averaged over 1-20 days.
p-values allow for consecutive forecasts sharing most of their 20-day window (resampling whole
months; Newey-West with a 60-day lag).

| Forecast | Balance error | Daily error |
|---|---|---|
| No net flow | 104.5 | 18.6 |
| Same business day last year | 51.2 | 18.4 |
| Calendar + last year (linear) | 45.7 | 9.7 |
| Calendar: paydays, tax dates, month and weekday (linear) | 42.1 | 9.4 |
| Gradient boosting alone | 39.8 | 9.3 |
| **Published: average of gradient boosting and calendar** | **36.2** | **8.5** |

Trained on statements from 2005-10-03 (backfilled 2026-12-21; before that, from 2010). The table
above is from `run test` on the longer history.

- Published forecast vs calendar model: 14.0% lower (5.88, 95% range 2.93 to 8.76, p<0.001,
  Newey-West p=0.003). Better in 4 of 5 years (2022 worse). Vs last year 29% (p=0.004),
  vs calendar + last year 20% (p<0.001).
- **Caveat: the average was chosen after seeing 2022-2026.** It was one of 9 options tried in
  `tune.py`; the p-value survives a correction for 9 tries (0.009), but the clean test is new data.
  The rule fixed BEFORE that run (each year, use the option with the lowest error over the previous
  6 years) gave only 5.9% (p=0.16-0.27, not significant); it picks the average for 2027.
- Gradient boosting alone is NOT significantly better than the calendar model (5.5%, p=0.38).
- With 5 years of data the smallest gain that can be detected reliably is about 9%; one year of new
  data detects about 19%, three years about 11%.
- 80% ranges come from the previous 3 years' errors. Day ranges held 74-84% outside 2020-2022;
  running-total ranges 59-94%, and only 23-39% in 2020 and 2022 when pandemic payments came with no
  warning in the data. The quantile model's own ranges held only 58%, so they are not used.

### Options tried (`python -m treasury_cash.tune`)

Balance-path error 2022-2026 (calendar model 42.09), each trained only on earlier years:
average with calendar 36.60; extra calendar inputs (days since/until a business day, quarter end)
39.61; boosting on top of the calendar model 39.75; slower learning 39.75; 2020-21 down-weighted
40.24; smaller trees 40.39; recent years weighted 40.53; base 40.69; deposits and withdrawals
forecast apart 43.05. Over 2014-2021 boosting on the calendar model was best (30.14 vs 32.41 base).

## Longer history and other models (`python -m treasury_cash.compare`)

Fixed before the run: does the published forecast beat the calendar model on 2007-2013, years no
model had been scored on? **Yes: 24.2 vs 28.8, 15.8% lower (4.56 $bn, 95% range 2.72 to 6.41), Newey-West +
Harvey-Leybourne-Newbold p=0.0001, Holm-corrected p=0.001 across 11 models, 1,760 forecast days.**

Balance error, each model trained only on earlier years (% lower than the calendar model):

| Model | 2007-2013 | 2014-2021 | 2022-2026 | 2007-2026 |
|---|---|---|---|---|
| Average of six (boosting, XGBoost, CatBoost, forest, neural net, calendar) | 22.8 (21%) | 30.8 (26%) | 36.6 (13%) | 29.4 (21%) |
| CatBoost | 23.4 (19%) | 28.7 (30%) | 40.6 (3%) | 29.8 (20%) |
| Published average | 24.2 (16%) | 32.8 (21%) | 36.2 (14%) | 30.6 (17%) |
| XGBoost | 25.7 (11%) | 30.3 (27%) | 39.9 (5%) | 31.0 (16%) |
| Random forest | 25.0 (13%) | 32.6 (21%) | 37.6 (11%) | 31.2 (16%) |
| Gradient boosting (initial) | 26.5 (8%) | 30.1 (27%) | 39.8 (6%) | 31.2 (16%) |
| Calendar + AR(5) on its misses | 27.1 (6%) | 38.7 (6%) | 41.5 (2%) | 35.3 (5%) |
| Neural network (MLP) | 29.5 (-2%) | 38.6 (7%) | 44.7 (-6%) | 36.9 (1%) |
| Calendar | 28.8 | 41.3 | 42.1 | 37.1 |

- Tree models gain in every period, but after Holm correction only in 2014-2021 and 2007-2026
  overall. The neural network never beats the calendar model.
- Model confidence set (10%): no model can be ruled out in 2007-2013 or 2022-2026; over 2007-2026
  the set is the four tree models and the two averages; the calendar, calendar + last year, AR, neural-net and
  last-year models are out.
- Initial model, trained from 2005 vs from 2010 (same code and test days, 2014-2026): balance error
  35.5 -> 33.8 (5.0% lower, p=0.11, not significant); daily error 2022-2026 rose 9.02 -> 9.33.

## How it was kept honest

- **What counts.** Deposits less withdrawals of the operating cash accounts, minus public-debt
  issues and redemptions, transfers between Treasury's own accounts and subtotal lines. The rule
  names no item, so it holds across the statement's format changes in 2012, 2021, 2022 and 2023.
  Daily line items match the statement's own totals within $9M; yearly sums are within $150bn of
  the official deficit in most years (cash and budget timing differ, e.g. 2020, 2024).
- **No look-ahead.** Rebuilding with every statement after 2016-09-30 or 2023-04-17 deleted changed
  none of the 2.7M earlier input values. Training uses only days published before the test year.
- **Calendar.** Fed business days: federal holidays, but a Saturday holiday's Friday stand-in is a
  working day for the Fed. Matches all 5,327 statement days since 2005-10-03.
- **Fair baselines.** Every model is fitted for the average (squared error), because a running
  total of daily medians is biased; the daily error is reported too.
- **Tests that are not fooled by overlap.** Consecutive forecast days share 19 of 20 days, so treating
  them as independent would overstate significance; `compare` resamples whole months and quarters.
- **Settings chosen on 2014-2021.** Inputs for the recent deficit rate were tried and dropped (worse
  overall, very poor in 2021). 2022-2026 was scored twice: the first run had a calendar bug that
  treated Friday holidays (Christmas 2020, July 4 2025) as working days. The fix changed no setting.
  An earlier rough pilot (daily error only) had looked at 2018-2026.

## Limits

- No cash balance: the store has the flows (`deposits_withdrawals_operating_cash`) but not the
  statement's balance table, and no borrowing forecast, so this is not a debt-limit date forecast.
- One-off payments (stimulus, bank failures, court settlements) are not forecastable from this data.
- A true test starts now: `forecast` keeps each run in `forecasts/` to grade once the days are out.

## Run

    set FDP_STORAGE=C:\path\to\financial-data-pipeline\storage     (if not this checkout's)
    python -m treasury_cash.run build       # seconds
    python -m treasury_cash.run test        # a few minutes: walk forward 2014-2026
    python -m treasury_cash.run forecast    # writes storage/ml/treasury_cash/forecast.csv
    python -m treasury_cash.tune            # about 2 min: the options above, with p-values
    python -m treasury_cash.compare fit --models core --jobs 2   # one process per group, ~5-10 min
    python -m treasury_cash.compare summary # tests; then `compare longer` (2010 vs 2005 start)
    python -m treasury_cash.report_data     # JSON files behind the interactive report
