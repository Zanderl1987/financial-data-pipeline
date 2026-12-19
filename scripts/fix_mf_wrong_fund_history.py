#!/usr/bin/env python3
"""
One-off repair (2026-12-19): mutual-fund N-PORT rows stored under the wrong fund.

Until 2026-12-19, fund_holdings_pipeline.py took each mutual fund's holdings from
EdgarTools' Fund(ticker).get_latest_report(), which returns the newest NPORT-P of
the whole trust, whichever fund filed it. 44 of the 53 funds stored a sibling's
portfolio for at least part of their history (38 still did on 2026-12-18).

For each fund in MUTUAL_FUND_UNIVERSE this:
  1. lists the fund's OWN N-PORT filings (matched on SEC series ID) and parses
     those whose period falls in the stored history;
  2. classifies every stored raw data file of that fund: correct when its period,
     row count and total value equal the fund's own filing for that period. A
     file that fails this is "another fund" when its fund name differs from the
     fund's own, else "older parse of this fund" (e.g. AGTHX 2026-05-31 stored at
     307 rows beside the correct 310; VTIAX 2026-04-30 at 190 of 8,756);
  3. with --apply, writes the fund's own filing for every stored period that has
     no correct file (oldest first, newest last so it ends up live), then moves
     each wrong file to storage/quarantine/fund_holdings_wrong_fund_2026-12-19/,
     keeping its path, and lists it in manifest.csv there. Nothing is deleted:
     moving a file back restores it. A file the live table still reads is never
     moved.

Run curated.py afterwards.

    python scripts/fix_mf_wrong_fund_history.py              # dry run: report only
    python scripts/fix_mf_wrong_fund_history.py --apply
    python scripts/fix_mf_wrong_fund_history.py --tickers FXAIX SWPPX
"""

import argparse
import csv
import math
import shutil
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fund_holdings_pipeline as fh  # noqa: E402

QUARANTINE_NAME = "fund_holdings_wrong_fund_2026-12-19"


def _fingerprint(rows: pd.DataFrame) -> tuple:
    periods = pd.to_datetime(rows["reporting_period_end"]).dt.date.dropna().unique()
    period = periods[0] if len(periods) == 1 else None
    return period, len(rows), float(pd.to_numeric(rows["market_value_usd"], errors="coerce").sum())


def _norm(name: str) -> str:
    return " ".join(str(name).upper().split())


def _same(a: tuple, b: tuple) -> bool:
    return a[0] == b[0] and a[1] == b[1] and math.isclose(a[2], b[2], rel_tol=1e-9, abs_tol=0.01)


def stored_files(warehouse: Path, ticker: str) -> list[tuple[Path, tuple, str]]:
    """(file, fingerprint, stored fund_name) of each raw file of this fund's N-PORT rows."""
    out = []
    part = warehouse / "constituents" / "fund_holdings" / "data" / f"fund_ticker={ticker}"
    for f in sorted(part.glob("*.parquet")):
        rows = pd.read_parquet(f, columns=["source", "fund_name", "reporting_period_end",
                                           "market_value_usd"])
        rows = rows[rows["source"] == f"edgar_nport:{ticker}"]
        if rows.empty:
            continue
        out.append((f, _fingerprint(rows), str(rows["fund_name"].iloc[0])))
    return out


def own_filings(ticker: str, series_id: str, oldest) -> dict:
    """{period: frame} of the fund's own original filings back to `oldest`."""
    own = {}
    for form, acc in fh.series_filings(series_id):
        if form != "NPORT-P":
            continue
        report = fh.series_report(ticker, series_id, acc)
        frame = fh.mf_holdings_frame(ticker, report)
        period = _fingerprint(frame)[0]
        own.setdefault(period, frame)
        time.sleep(fh.EDGAR_SLEEP)
        if period is not None and oldest is not None and period <= oldest:
            break
    return own


def live_files(ticker: str) -> set[str]:
    from pyiceberg.catalog import load_catalog
    from pyiceberg.expressions import EqualTo

    cat = load_catalog("constituents", type="sql",
                       uri=f"sqlite:///{fh.CATALOG_DB.as_posix()}",
                       warehouse=f"file://{fh.ICEBERG_WAREHOUSE.as_posix()}")
    table = cat.load_table("constituents.fund_holdings")
    return {Path(t.file.file_path.replace("file://", "")).name
            for t in table.scan(row_filter=EqualTo("fund_ticker", ticker)).plan_files()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--apply", action="store_true", help="write and move (default: report only)")
    ap.add_argument("--tickers", nargs="+", default=list(fh.MUTUAL_FUND_UNIVERSE))
    args = ap.parse_args()

    warehouse = fh.ICEBERG_WAREHOUSE
    quarantine = fh.STORAGE_ROOT / "quarantine" / QUARANTINE_NAME
    manifest = []
    totals = {"wrong_files": 0, "other_fund_files": 0, "wrong_rows": 0, "writes": 0, "failed": []}

    for t in args.tickers:
        try:
            sid = fh._series_id(t)
            files = stored_files(warehouse, t)
            periods = [fp[0] for _, fp, _ in files if fp[0] is not None]
            own = own_filings(t, sid, min(periods) if periods else None)
        except Exception as e:
            print(f"{t}: FAILED, left as is: {e}")
            totals["failed"].append(t)
            continue
        own_fp = {p: _fingerprint(fr) for p, fr in own.items()}
        newest = max(own) if own else None
        wrong = [(f, fp, name) for f, fp, name in files
                 if not (fp[0] in own_fp and _same(fp, own_fp[fp[0]]))]
        correct_periods = {fp[0] for f, fp, name in files if (f, fp, name) not in wrong}
        oldest_stored = min(periods) if periods else newest
        to_write = sorted(p for p in own if p is not None and oldest_stored is not None
                          and p >= oldest_stored and p not in correct_periods)
        live = live_files(t)
        if (to_write or any(f.name in live for f, _, _ in wrong)) and newest is not None \
                and (not to_write or to_write[-1] != newest):
            to_write.append(newest)   # the newest filing must end up live
        own_names = {_norm(fr["fund_name"].iloc[0]) for fr in own.values()}
        reason = {f: ("older parse of this fund" if _norm(name) in own_names else "another fund")
                  for f, _, name in wrong}
        n_other = sum(r == "another fund" for r in reason.values())
        names = sorted({name for f, _, name in wrong if reason[f] == "another fund"})
        print(f"{t}: {len(files)} files, {len(wrong)} wrong ({sum(fp[1] for _, fp, _ in wrong):,} rows; "
              f"{n_other} another fund, {len(wrong) - n_other} older parse)"
              f"{' e.g. ' + names[0][:60] if names else ''}; write periods {[str(p) for p in to_write]}")
        totals["other_fund_files"] += n_other
        totals["wrong_files"] += len(wrong)
        totals["wrong_rows"] += sum(fp[1] for _, fp, _ in wrong)
        if not args.apply:
            continue

        for p in to_write:
            if fh.write_to_iceberg([own[p]]) == 0:
                print(f"{t}: write of {p} FAILED; nothing moved for this fund")
                totals["failed"].append(t)
                break
            totals["writes"] += 1
        else:
            live = live_files(t)   # after the writes above
            for f, fp, name in wrong:
                if f.name in live:
                    print(f"{t}: {f.name} is still live, not moved")
                    continue
                dest = quarantine / f.relative_to(warehouse)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(dest))
                manifest.append({"fund_ticker": t, "file": str(f.relative_to(warehouse)),
                                 "reason": reason[f], "stored_fund_name": name, "reporting_period_end": fp[0],
                                 "rows": fp[1], "market_value_usd": fp[2]})

    if manifest:
        quarantine.mkdir(parents=True, exist_ok=True)
        path = quarantine / "manifest.csv"
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as fh_out:
            w = csv.DictWriter(fh_out, fieldnames=list(manifest[0]))
            if new:
                w.writeheader()
            w.writerows(manifest)
    print(f"\n{'APPLIED' if args.apply else 'DRY RUN'}: {totals['wrong_files']} wrong files "
          f"({totals['other_fund_files']} another fund) "
          f"({totals['wrong_rows']:,} rows), {len(manifest)} moved, {totals['writes']} filings written, "
          f"failed: {totals['failed'] or 'none'}")
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
