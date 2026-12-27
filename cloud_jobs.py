"""
Pipelines that run in GitHub Actions instead of on the PC, and where their files land.

Why: the PC only collects when it is on. For snapshot-only sources a night with the PC off
is a permanent hole, so these run in the cloud (.github/workflows/cloud-collect.yml, via
scripts/cloud_collect.py) and upload their raw Parquet to a public Hugging Face dataset, the
landing area. On the PC, the `cloud_landing` pipeline (cloud_landing_pipeline.py) copies new
files into storage/raw/ and run_all rebuilds their curated tables.

Moving a pipeline here: it must not read the local store or the local Iceberg tables, must
not need Schwab, and its keys must be repo secrets passed in the workflow (a test checks
this). Take it off the PC's job lists in the same change (a test checks that too).
Started 2026-12-09.

The one Schwab job in the cloud is the universe price catch-up (UNIVERSE_* below), with its
own workflow (.github/workflows/universe-prices.yml, scripts/cloud_universe_prices.py). It
replaced the PC's SchwabUniverseIncrementalPrices task on 2026-12-14, which held the PC busy
for ~7 hours every evening. Its Schwab token comes from the SCHWAB_TOKENS_DB secret, which
scripts/schwab_reauth.py refreshes after every weekly login.
"""

import datetime
import math
import re

LANDING_REPO = "ZanderL1337/fdp-cloud-landing"

# First scheduled upload to raw/. Until then the PC's cloud_landing doesn't treat an empty
# raw/ as a broken cloud job.
FIRST_RUN = datetime.datetime(2026, 12, 10, 11, 0, tzinfo=datetime.timezone.utc)

# Run in the cloud; their files are pulled into the PC's store.
CLOUD_PIPELINES = ["tradingview", "defillama", "finnhub_events", "ibkr_borrow_fee"]

# Run in the cloud only to see whether the source blocks GitHub's servers. Their output is
# discarded; they keep running on the PC.
TRIAL_PIPELINES = [
    "finviz", "short_interest", "retail_sentiment",
    # Added 2026-12-27: stage 1, no key, no reads of the local store.
    "futures", "treasury", "world_bank", "worldbank_pink_sheet", "imf_commodities", "metals",
    "noaa_climate", "usda_beef", "stockanalysis", "coingecko", "forex", "oecd", "ecb",
    "usgs_minerals", "usgs_helium_mcs", "gem_trackers", "epa_fuel", "fama_french", "shiller",
    "cboe", "cboe_strategy", "policy_rates", "fdic", "fear_greed", "treasury_curve",
    "usaspending", "wikipedia", "treasury_tic", "google_trends", "yfinance", "tsa",
    "coingecko_expansion", "sp500_membership", "treasury_fiscal", "dark_pool", "indeed_hiringlab",
]

# Second trial set: need a key (repo secrets), still no reads of the local store. Left out for
# now: Tiingo, SimFin and Finnhub, whose quotas the PC's nightly run is using.
KEYED_TRIAL_PIPELINES = [
    "commodity_macro", "fred_macro_extended", "fred_credit", "fred_rates_gdp", "bea",
    "gas_prices", "eia", "eia_expansion", "eia_petng_prices", "delisting_reference",
    "institutional", "sec_filings", "sec_edgar_expansion", "insider_sentiment",
    "openfda", "bls", "plastics", "fao",
]

# The trial job runs in this many parallel groups (the workflow's matrix; a test checks it).
TRIAL_SHARDS = 4


def trial_shard(k: int, n: int = TRIAL_SHARDS, keyed: bool = False) -> list[str]:
    """Trial pipelines of group k (1-based) of n."""
    if not 1 <= k <= n:
        raise ValueError(f"shard {k} of {n}")
    return (KEYED_TRIAL_PIPELINES if keyed else TRIAL_PIPELINES)[k - 1::n]


# -- universe price catch-up (Schwab, ~27.7k symbols) -------------------------------------------

# One pass over the universe took ~7 h on the PC; a GitHub job stops at 6 h. The shards run one
# after another (Schwab allows ~120 requests a minute per app, so in parallel they'd only queue).
UNIVERSE_SHARDS = 3

# Each shard writes runs/universe_prices/<prefix>/<stamp>/shard<k>of<n>-<ok|fail>.json to the
# landing dataset. A run is complete when every shard of it wrote -ok.
UNIVERSE_RUNS_DIR = "runs/universe_prices"

# Last run the PC completed before the job moved (2026-12-13 started, finished 12-14 02:03 ET).
# The fetch window is measured from here until the first complete cloud run.
UNIVERSE_PC_LAST_OK = datetime.datetime(2026, 12, 13, tzinfo=datetime.timezone.utc)

# First scheduled cloud run (Mon-Fri 22:30 UTC). Until then the PC's cloud_landing doesn't
# report the universe job as quiet.
UNIVERSE_FIRST_RUN = datetime.datetime(2026, 12, 15, 22, 30, tzinfo=datetime.timezone.utc)

# The job skips weekends, so Friday's run to Monday's is ~3 days: quiet for 4 means broken.
UNIVERSE_STALE_AFTER = datetime.timedelta(days=4)

# Windows used by the PC script: refetch a week of overlap, never less than 14 days.
UNIVERSE_OVERLAP_DAYS = 7
UNIVERSE_MIN_DAYS = 14

_SHARD_FILE = re.compile(
    rf"^{UNIVERSE_RUNS_DIR}/(?P<prefix>[\w-]+)/(?P<stamp>\d{{4}}-\d\d-\d\dT\d{{6}}Z)/"
    r"shard(?P<k>\d+)of(?P<n>\d+)-(?P<result>ok|fail)\.json$"
)


def universe_stamp(when: datetime.datetime) -> str:
    return when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


def parse_universe_stamp(stamp: str) -> datetime.datetime:
    return datetime.datetime.strptime(stamp, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)


def last_complete_universe_run(repo_files: list[str], prefix: str = "raw") -> datetime.datetime | None:
    """Start time of the newest run whose every shard reported ok, from landing file names."""
    shards: dict[str, tuple[int, set[int]]] = {}
    for f in repo_files:
        m = _SHARD_FILE.match(f)
        if not m or m["prefix"] != prefix or m["result"] != "ok":
            continue
        n, ok = shards.setdefault(m["stamp"], (int(m["n"]), set()))
        ok.add(int(m["k"]))
    done = [s for s, (n, ok) in shards.items() if ok >= set(range(1, n + 1))]
    return parse_universe_stamp(max(done)) if done else None


def universe_window_days(last_ok: datetime.datetime | None, now: datetime.datetime) -> int:
    """Days of bars to fetch: back to the last complete run plus a week, at least 14.

    Measured from the last run that COMPLETED, as the PC script did: a run that died halfway
    leaves some symbols unfetched, and the next window must still reach back over them.
    """
    last_ok = last_ok or UNIVERSE_PC_LAST_OK
    days = math.ceil((now - last_ok).total_seconds() / 86400) + UNIVERSE_OVERLAP_DAYS
    return max(days, UNIVERSE_MIN_DAYS)
