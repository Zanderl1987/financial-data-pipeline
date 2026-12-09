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
"""

import datetime

LANDING_REPO = "ZanderL1337/fdp-cloud-landing"

# First scheduled upload to raw/. Until then the PC's cloud_landing doesn't treat an empty
# raw/ as a broken cloud job.
FIRST_RUN = datetime.datetime(2026, 12, 10, 11, 0, tzinfo=datetime.timezone.utc)

# Run in the cloud; their files are pulled into the PC's store.
CLOUD_PIPELINES = ["tradingview", "defillama", "finnhub_events", "ibkr_borrow_fee"]

# Run in the cloud only to see whether the source blocks GitHub's servers. Their output is
# discarded; they keep running on the PC.
TRIAL_PIPELINES = ["finviz", "short_interest", "retail_sentiment"]
