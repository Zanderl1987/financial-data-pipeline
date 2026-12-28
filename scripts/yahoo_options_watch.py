"""
yahoo_options_watch.py -- early warning for the nightly yahoo_options step.

yahoo_options_pipeline.py appends one JSON line per run to
storage/logs/yahoo_options_runs.jsonl. This reads the newest run and raises
YAHOO_OPTIONS_WATCH.txt (repo root) when any of these hold:

  - no run record since --since: the step was killed at run_all's timeout, crashed
    before finishing, or did not run;
  - the run stopped at its time budget (contracts or whole symbols left unfetched);
  - it used more than 75% of its budget: one bad night away from stopping early;
  - more than 2% of its chart requests failed (network trouble or Yahoo refusing);
  - it planned 25%+ more contracts than the median of the previous 7 full runs
    (the step's load grew, as it did on 2026-12-10).

The flag is deleted when the newest run is clean, and every change is logged to
storage/quality_reports/yahoo_options_watch_log.txt. scripts/daily_pipelines.ps1 runs
this after run_all.py, passing the time the nightly run started as --since.

Usage
  python scripts/yahoo_options_watch.py                      # newest run in the last 36 h
  python scripts/yahoo_options_watch.py --since 2026-12-19T03:00:00Z

Exit 0 when clean, 1 when the flag is raised.
"""

import argparse
import datetime
import json
import os
import statistics
import sys
from typing import Optional

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_LOG = os.path.join(REPO, "storage", "logs", "yahoo_options_runs.jsonl")
FLAG = os.path.join(REPO, "YAHOO_OPTIONS_WATCH.txt")
WATCH_LOG = os.path.join(REPO, "storage", "quality_reports", "yahoo_options_watch_log.txt")

BUDGET_WARN = 0.75    # share of the time budget that counts as "close"
ERROR_WARN = 0.02     # share of attempted contracts whose request failed
GROWTH_WARN = 1.25    # planned contracts vs the median of recent full runs
BASELINE_RUNS = 7


def _parse_ts(s: str) -> datetime.datetime:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    ts = datetime.datetime.fromisoformat(s)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return ts


def load_runs(path: str = RUN_LOG) -> list[dict]:
    """Run records oldest first; unreadable lines are skipped."""
    runs = []
    if not os.path.exists(path):
        return runs
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
                r["_started"] = _parse_ts(r["started_at"])
                runs.append(r)
            except (ValueError, KeyError, TypeError):
                continue
    runs.sort(key=lambda r: r["_started"])
    return runs


def check(runs: list[dict], since: datetime.datetime) -> list[str]:
    """Problems with the newest run started at or after `since`; [] when clean."""
    recent = [r for r in runs if r["_started"] >= since]
    if not recent:
        return [f"No yahoo_options run record since {since:%Y-%m-%d %H:%M} UTC: the step "
                "was killed at run_all's timeout, crashed before finishing, or did not run. "
                "Check storage/logs/failures/yahoo_options_*.log and the daily report."]
    r = recent[-1]
    problems = []
    budget = r.get("time_budget_s")
    awake = r.get("awake_s") or 0.0

    if r.get("stopped_early"):
        cut = [f"{s['symbol']} {s['attempted']}/{s['planned']}"
               for s in r.get("symbols", []) if s.get("stopped_early")]
        problems.append(
            f"Stopped at its time budget after {awake / 60:.0f} awake min. "
            f"Cut short: {', '.join(cut) or 'none'}; not reached: "
            f"{', '.join(r.get('skipped_symbols', [])) or 'none'}. Fetched contracts were "
            "saved and the 5d window covers the rest next run, but a second night running "
            "means the step no longer fits.")
    elif budget and awake > BUDGET_WARN * budget:
        problems.append(
            f"Used {awake / budget:.0%} of its time budget ({awake / 60:.0f} of "
            f"{budget / 60:.0f} awake min). One slow night from stopping early.")

    attempted = r.get("contracts_attempted") or 0
    errors = r.get("request_errors") or 0
    if attempted and errors / attempted > ERROR_WARN:
        problems.append(
            f"{errors} of {attempted} chart requests failed ({errors / attempted:.1%}). "
            "Each failure costs up to 20 s and loses that contract's bars for the night.")

    earlier = [x for x in runs if x["_started"] < r["_started"]
               and not x.get("stopped_early") and x.get("contracts_planned")]
    earlier = earlier[-BASELINE_RUNS:]
    planned = r.get("contracts_planned") or 0
    if earlier and not r.get("skipped_symbols"):
        base = statistics.median(x["contracts_planned"] for x in earlier)
        if base and planned > GROWTH_WARN * base:
            problems.append(
                f"Planned {planned:,} contracts, {planned / base:.0%} of the recent median "
                f"({base:,.0f}). The step's run time grows with it.")
    if r.get("no_chain"):
        problems.append(f"No option chain for {', '.join(r['no_chain'])}.")
    return problems


def trend(runs: list[dict], n: int = 7) -> list[str]:
    lines = ["started (UTC)      awake  budget  planned  attempted  errors  status"]
    for r in runs[-n:]:
        budget = r.get("time_budget_s")
        share = f"{(r.get('awake_s') or 0) / budget:.0%}" if budget else "-"
        lines.append(
            f"{r['_started']:%Y-%m-%d %H:%M}  {(r.get('awake_s') or 0) / 60:4.0f}m  "
            f"{share:>6}  {r.get('contracts_planned', 0):7,}  "
            f"{r.get('contracts_attempted', 0):9,}  {r.get('request_errors', 0):6}  "
            f"{'STOPPED EARLY' if r.get('stopped_early') else 'ok'}")
    return lines


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--since", help="ISO time; only runs started at or after it count "
                                   "(default: 36 hours ago)")
    p.add_argument("--runs", default=RUN_LOG)
    p.add_argument("--flag", default=FLAG)
    p.add_argument("--log", default=WATCH_LOG)
    args = p.parse_args(argv)

    now = datetime.datetime.now(datetime.timezone.utc)
    since = _parse_ts(args.since) if args.since else now - datetime.timedelta(hours=36)
    runs = load_runs(args.runs)
    problems = check(runs, since)
    table = trend(runs)

    stamp = now.strftime("%Y-%m-%d %H:%M UTC")
    previous = ""
    if os.path.exists(args.flag):
        with open(args.flag, encoding="utf-8") as f:
            previous = f.read()
    if os.path.dirname(args.log):
        os.makedirs(os.path.dirname(args.log), exist_ok=True)

    print("yahoo_options watch:")
    for line in table:
        print("  " + line)
    if problems:
        body = "\n".join(
            [f"yahoo_options watch raised this at {stamp}. It clears after a clean run.", ""]
            + [f"- {x}" for x in problems]
            + ["", "Recent runs:"] + ["  " + x for x in table]
            + ["", "Budget and timeout: run_all.py yahoo_options PipelineSpec.",
               f"Run log: {args.runs}"])
        with open(args.flag, "w", encoding="utf-8") as f:
            f.write(body + "\n")
        old = [l for l in previous.splitlines() if l.startswith("- ")]
        if old != [f"- {x}" for x in problems]:
            with open(args.log, "a", encoding="utf-8") as f:
                f.write(f"{stamp} | WARN | {' || '.join(problems)}\n")
        for x in problems:
            print(f"  ! {x}")
        return 1
    if previous:
        os.remove(args.flag)
        with open(args.log, "a", encoding="utf-8") as f:
            f.write(f"{stamp} | OK | clean run, flag cleared\n")
    print("  OK: no warnings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
