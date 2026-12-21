# Treasury cash flow forecast

Forecasts the federal government's net cash flow (money in less money out, leaving out borrowing
and debt repayment) for each of the next 20 business days, from the Daily Treasury Statement. The
running total is how far the Treasury's cash balance moves before any borrowing. A forecast is made
from the statement for day t, which is published the next business day afternoon.

## Result

Forecasts made on 1,242 days from January 2022 to December 2026 (24,650 daily forecasts, $ billions).
The main measure is the error in the projected change of the cash balance, averaged over 1-20 days.

| Forecast | Balance error | Daily error |
|---|---|---|
| No net flow | 104.5 | 18.6 |
| Same business day last year | 51.2 | 18.4 |
| Calendar + last year (linear) | 45.7 | 9.7 |
| Calendar: paydays, tax dates, month and weekday (linear) | 42.1 | 9.4 |
| **Gradient boosting** | **40.7** | **8.8** |

- Against the calendar model the gain is small and NOT proven: 3.3% (1.40, 95% range -2.58 to 5.46).
  It is clear against last year (21%) and calendar + last year (11%). Most of what can be forecast
  is the calendar: which day the 1st-of-month payments, Social Security Wednesdays and tax deadlines
  land on.
- The model was better than the calendar model in 3 of 5 years (worse in 2022 and 2023). 5-day
  totals: error 23.7 vs 26.5.
- 80% ranges come from the previous 3 years' forecast errors. They held 78-96% of outcomes in
  2017-2019 and 2023-2026, but only 25-70% in 2020-2022, when pandemic payments came with no
  warning in the data. The quantile model's own ranges held only 58%, so they are not used.

## How it was kept honest

- **What counts.** Deposits less withdrawals of the operating cash accounts, minus public-debt
  issues and redemptions, transfers between Treasury's own accounts and subtotal lines. The rule
  names no item, so it holds across the statement's format changes in 2012, 2021, 2022 and 2023.
  Daily line items match the statement's own totals within $9M; yearly sums are within $150bn of
  the official deficit in most years (cash and budget timing differ, e.g. 2020, 2024).
- **No look-ahead.** Rebuilding with every statement after 2016-09-30 or 2023-04-17 deleted changed
  none of the 2.7M earlier input values. Training uses only days published before the test year.
- **Calendar.** Fed business days: federal holidays, but a Saturday holiday's Friday stand-in is a
  working day for the Fed. Matches all 4,260 statement days since 2010.
- **Fair baselines.** Every model is fitted for the average (squared error), because a running
  total of daily medians is biased; the daily error is reported too.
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
